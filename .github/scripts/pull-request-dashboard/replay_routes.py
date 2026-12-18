"""Compare dashboard routes with a fresh sample from the accepted state branch.

From the dashboard scripts directory, with gh authenticated for team reads:
    python replay_routes.py collect shared-workflows > .cache/routes.jsonl
    python replay_routes.py replay .cache/routes.jsonl

Create .cache first. Keep captured PR text local. Replay uses the configured
classifier (potentially billable) but never publishes dashboard updates.
This measures re-evaluation with the recorded state as history, not a
reconstruction of the events that originally produced that state.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from classification_execution import ClassificationService, CopilotSdkModelRunner, FileClassificationCacheStore
from dashboard import DEFAULT_MODEL
from dashboard_contracts import EvaluationSuccess
from github_cli import DEFAULT_OWNER, GhNotFoundError, load_reviewer_set, run_gh_json
from pre_handoff_review import REVIEW_STATE_FILE, load_review_dispatches
from pull_request_author import effective_author
from pull_request_evaluation import PullRequestEvaluationConfig, PullRequestEvaluationInput, evaluate_pull_request
import pull_request_source
from routing_snapshot import build_routing_snapshot
from state import (
    COPILOT_REVIEW_DISPATCH_STATE_FILE,
    COPILOT_REVIEW_FALLBACK_STATE_FILE,
    COPILOT_REVIEW_REQUEST_STATE_FILE,
    _decode_copilot_review_cycle,
    _encode_copilot_review_cycle,
    decode_stored_result,
    load_copilot_review_cycles_from,
)
from state_branch import STATE_BRANCH_PREFIX, delivery_state_branch
from utils import GATE_HOLD_LIMIT, parse_ts


def collect_delivery(name: str):
    repo = f"/repos/{DEFAULT_OWNER}/shared-workflows"
    branch = f"{STATE_BRANCH_PREFIX}/{name}"
    try:
        files = run_gh_json(["gh", "api", f"{repo}/contents/{name}?ref={delivery_state_branch(branch)}"])
    except GhNotFoundError:
        # Older repositories keep delivery records on the accepted state branch.
        files = run_gh_json(["gh", "api", f"{repo}/contents/{name}?ref={branch}"])

    # Fetch by blob SHA so a concurrent dispatch cannot mix journal revisions.
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        for entry in files:
            if entry["name"] not in {
                COPILOT_REVIEW_DISPATCH_STATE_FILE,
                COPILOT_REVIEW_FALLBACK_STATE_FILE,
                COPILOT_REVIEW_REQUEST_STATE_FILE,
                REVIEW_STATE_FILE,
            }:
                continue
            data = run_gh_json([
                "gh", "api", "-H", "Accept: application/vnd.github.raw+json",
                f"{repo}/git/blobs/{entry['sha']}",
            ])
            (directory / entry["name"]).write_text(json.dumps(data), encoding="utf-8")
        return load_copilot_review_cycles_from(directory), load_review_dispatches(directory)


def collect(name: str):
    configs = json.loads(Path(__file__).with_name("repositories.json").read_text(encoding="utf-8"))
    config = next((item for item in configs if item["name"] == name), None)
    if config is None:
        raise ValueError(f"Unknown dashboard repository: {name}")
    state = run_gh_json([
        "gh", "api", "-H", "Accept: application/vnd.github.raw+json",
        f"/repos/{DEFAULT_OWNER}/shared-workflows/contents/{name}/dashboard-routing-state.json"
        f"?ref={STATE_BRANCH_PREFIX}/{name}",
    ])
    cycles, dispatches = collect_delivery(name)
    reviewers = sorted(load_reviewer_set(DEFAULT_OWNER, config["approver_teams"]))
    for key, recorded in state["prs"].items():
        number = int(key)
        prefix = f"{number}:"
        cycle = cycles.get(key)
        # Capture the exact transport payload, including the dashboard's
        # derived required checks, before normalization drops transport fields.
        with patch.object(
            pull_request_source, "normalize_pull_request_source",
            wraps=pull_request_source.normalize_pull_request_source,
        ) as normalize:
            pull_request_source.fetch_pull_request_source(
                f"{DEFAULT_OWNER}/{name}", DEFAULT_OWNER, name, number,
                config.get("non_blocking_check_patterns", []),
            )
        yield {
            "number": number,
            "config": config,
            "reviewers": reviewers,
            "recorded": recorded,
            "review_cycle": _encode_copilot_review_cycle(cycle) if cycle else None,
            "dispatches": {
                key.removeprefix(prefix): started
                for key, started in dispatches.items() if key.startswith(prefix)
            },
            "handed_off": number in state.get("reviewer_handoffs", []),
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "source": normalize.call_args.args[0],
        }


async def compare(case, service, model: str) -> str:
    number = case["number"]
    recorded = decode_stored_result(case["recorded"], pr_number_hint=number)
    if recorded.route.is_failure:
        return "unavailable_baseline"
    raw = case["source"]
    source = pull_request_source.normalize_pull_request_source(raw, number=number)
    pr = source.pull_request
    if pr.state != "OPEN" or pr.is_draft:
        return "inactive"
    if (
        "review_cycle" not in case or "dispatches" not in case
        or not source.commits or source.checks is None
        or raw["pr"].get("mergeable") not in ("MERGEABLE", "CONFLICTING")
    ):
        return "incomplete"
    if (
        not pr.head_sha or pr.head_sha != recorded.facts.head_sha
        or source.commits[-1].sha != pr.head_sha
        or effective_author(pr, source.commits) != recorded.facts.author
        or build_routing_snapshot(source).routing_input_fingerprint
        != recorded.facts.routing_input_fingerprint
    ):
        return "changed_inputs"

    # Stored results have no evaluation timestamp. Exclude holds that
    # expired between the recorded decision and collection.
    now = datetime.fromisoformat(case["captured_at"])
    baseline = recorded.facts
    gate = parse_ts(baseline.route_held_since)
    review = parse_ts(baseline.pre_handoff_review_since)
    if review is None and baseline.pre_handoff_review_pending:
        review = parse_ts(case["dispatches"].get("auto"))
        if review is None:
            return "incomplete"
    if (
        (gate is not None and not baseline.route_hold_expired and now - gate >= GATE_HOLD_LIMIT)
        or (review is not None and now - review >= GATE_HOLD_LIMIT)
    ):
        return "timer_elapsed"

    config = case["config"]
    name = config["name"]
    settings = PullRequestEvaluationConfig(
        repo=f"{DEFAULT_OWNER}/{name}", owner=DEFAULT_OWNER, repo_name=name,
        approver_logins=frozenset(case["reviewers"]), classifier_model=model,
        required_approvals=config.get("required_approvals", 1),
        require_clean_copilot_review_branches=frozenset(config.get("require_clean_copilot_review_branches", [])),
        pre_handoff_review_branches=frozenset(config.get("pre_handoff_review_branches", [])),
        copilot_review_cycle=(
            _decode_copilot_review_cycle(case["review_cycle"])
            if case["review_cycle"] is not None else None
        ),
        copilot_review_fallback_available=recorded.facts.copilot_review_fallback_available,
    )
    inputs = PullRequestEvaluationInput(
        number, previous_result=recorded, already_handed_to_reviewers=case["handed_off"],
        automatic_review_started_at=case["dispatches"].get("auto", ""),
        dispatched_review_commands=frozenset(case["dispatches"]),
    )
    with (
        patch("pull_request_evaluation.fetch_pull_request_source", return_value=source),
        patch("pull_request_evaluation.utc_now", return_value=now),
        patch("routing_decision.utc_now", return_value=now),
    ):
        result = await evaluate_pull_request(settings, inputs, service)
    if not isinstance(result, EvaluationSuccess) or result.route.is_failure:
        return "failed"
    diagnostics = result.diagnostics
    if any(item.failed or item.deferred for item in (
        *diagnostics.reviewer_feedback_classifications,
        *diagnostics.review_thread_classifications,
        *diagnostics.top_level_classifications,
        *diagnostics.top_level_author_comment_classifications,
    )):
        return "failed"
    # The cycle evaluator chooses the applicable request window.
    if (
        result.facts.copilot_review_request_limit_reason == "timeout"
        and baseline.copilot_review_request_limit_reason != "timeout"
    ):
        return "timer_elapsed"
    return "unchanged" if result.route == recorded.route else result.route.value


async def replay(path: Path, model: str) -> None:
    counts = Counter(unchanged=0, changed=0)
    with path.open(encoding="utf-8") as stream, TemporaryDirectory() as tmp:
        async with CopilotSdkModelRunner() as runner:
            service = ClassificationService(runner, FileClassificationCacheStore(Path(tmp)))
            for line in stream:
                case = json.loads(line)
                outcome = await compare(case, service, model)
                if outcome == "unchanged":
                    counts["unchanged"] += 1
                    continue
                if outcome in {"author", "approver", "maintainer"}:
                    counts["changed"] += 1
                    outcome = f"{case['recorded']['route']} -> {outcome}"
                else:
                    counts[outcome] += 1
                print(f"{case['config']['name']}#{case['number']}: {outcome}")
    counts["compared"] = counts["unchanged"] + counts["changed"]
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    commands.add_parser("collect").add_argument("repository")
    replay_parser = commands.add_parser("replay")
    replay_parser.add_argument("path", type=Path)
    replay_parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args()
    if args.command == "collect":
        for row in collect(args.repository):
            print(json.dumps(row), flush=True)
    else:
        asyncio.run(replay(args.path, args.model))
