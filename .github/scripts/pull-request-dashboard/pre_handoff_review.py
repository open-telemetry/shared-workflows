"""Dashboard review commands, completion markers, and one-time dispatch."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

from dashboard_override import (
    REVIEW_SUBCOMMAND,
    can_request_dashboard_review,
    parse_dashboard_command,
)
from github_cli import GhCommandError, GhNotFoundError, run_gh_json
from pull_request_source import IssueComment, PullRequestSource
from routing_snapshot import fetch_routing_snapshot
from state import (
    PRE_HANDOFF_REVIEW_STATE_VERSION,
    load_dashboard_state_cache,
    save_state_file,
    state_dir,
)
from utils import DASHBOARD_REVIEW_BOT_LOGIN, format_ts, parse_ts, utc_now


REVIEW_EVENT = "pull-request-dashboard-review"
REVIEW_STATE_FILE = "dashboard-review-dispatches.json"
AUTO_REVIEW_MARKER = "<!-- pull-request-dashboard-review:auto -->"


def authorized_review_commands(
    comments: tuple[IssueComment, ...], approvers: frozenset[str]
) -> tuple[str, ...]:
    return tuple(
        str(comment.database_id)
        for comment in comments
        if comment.database_id > 0
        and parse_dashboard_command(comment) == REVIEW_SUBCOMMAND
        and can_request_dashboard_review(comment, approvers)
    )


def automatic_review_reported(source: PullRequestSource) -> bool:
    reviews = [
        review for review in source.reviews
        if review.actor.login == DASHBOARD_REVIEW_BOT_LOGIN and review.submitted_at
        and review.body.rstrip().endswith(AUTO_REVIEW_MARKER)
    ]
    if not reviews:
        return any(
            comment.actor.is_bot and comment.actor.login == DASHBOARD_REVIEW_BOT_LOGIN
            and comment.body.rstrip().endswith(AUTO_REVIEW_MARKER)
            for comment in source.issue_comments
        )
    # Reviews and threads are fetched concurrently. Don't hand off from a
    # snapshot that saw the review but missed its inline findings.
    return any(
        review.state == "DISMISSED" or (
            review.finding_count > 0
            and len({
                comment.node_id
                for thread in source.review_threads
                for comment in thread.comments
                if comment.review_id == review.database_id and comment.node_id
            }) >= review.finding_count
        )
        for review in reviews
    )


def load_review_dispatches(repo_dir: Path) -> dict[str, str]:
    path = repo_dir / REVIEW_STATE_FILE
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or value.get("version") != PRE_HANDOFF_REVIEW_STATE_VERSION
        or not isinstance(dispatches := value.get("dispatches"), dict)
        or any(
            not re.fullmatch(r"[1-9][0-9]*:(auto|[1-9][0-9]*)", key)
            or not isinstance(started, str)
            or (started != "failed" and parse_ts(started) is None)
            for key, started in dispatches.items()
        )
    ):
        raise ValueError(f"Incompatible dashboard review dispatch state: {path}")
    return dispatches


def dispatch_reviews(
    repo: str, pr_number: int | None, commit_state: Callable[[Callable[[], int]], None]
) -> list[str]:
    accepted = load_dashboard_state_cache()
    if accepted is None:
        return []
    errors: list[str] = []
    dispatches = load_review_dispatches(state_dir())
    targets = {
        result.pr_number: (
            result.facts.head_sha, result.facts.routing_input_fingerprint,
            (("auto",) if result.facts.pre_handoff_review_pending else ()) + result.facts.manual_review_commands,
        )
        for result in accepted.results
        if pr_number is None or pr_number == result.pr_number
    }
    targets.update(
        (number, (intent.head_sha, intent.routing_input_fingerprint, intent.commands))
        for number, intent in accepted.draft_review_intents.items()
        if pr_number is None or pr_number == number
    )
    for number, (head_sha, fingerprint, requests) in targets.items():
        requests = tuple(request for request in requests if f"{number}:{request}" not in dispatches)
        if not requests:
            continue
        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            errors.append(f"PR #{number}: central Actions token is missing")
            continue
        try:
            patterns = tuple(json.loads(os.environ.get("NON_BLOCKING_CHECK_PATTERNS_JSON", "[]")))
            snapshot = fetch_routing_snapshot(
                repo, number, non_blocking_check_patterns=patterns,
                include_draft_comments=any(request != "auto" for request in requests),
            )
        except Exception as error:
            errors.append(f"PR #{number}: {error}")
            continue
        if (
            snapshot.state != "OPEN" or not snapshot.head_sha
            or snapshot.head_sha != head_sha
            or snapshot.routing_input_fingerprint != fingerprint
        ):
            print(f"Skipping stale dashboard review intent for PR #{number}", file=sys.stderr)
            continue
        if not re.fullmatch(r"[a-f0-9]{40}", snapshot.base_sha):
            errors.append(f"PR #{number}: cannot dispatch a review without a full base SHA")
            continue
        for request in requests:
            if request == "auto" and snapshot.is_draft:
                continue
            key = f"{number}:{request}"
            reserved = False
            started = format_ts(utc_now())

            def reserve() -> int:
                nonlocal reserved
                current = load_review_dispatches(state_dir())
                reserved = key not in current
                if reserved:
                    current[key] = started
                    save_state_file(state_dir() / REVIEW_STATE_FILE, {"dispatches": current}, PRE_HANDOFF_REVIEW_STATE_VERSION)
                return 0

            try:
                commit_state(reserve)
                if not reserved:
                    continue
                payload = {
                    "event_type": REVIEW_EVENT,
                    "client_payload": {
                        "pr_url": f"https://github.com/{repo}/pull/{number}",
                        "head": head_sha,
                        "base": snapshot.base_sha,
                        "request": "auto" if request == "auto" else f"comment-{request}",
                    },
                }
                run_gh_json(
                    ["gh", "api", "--method", "POST",
                     "repos/open-telemetry/shared-workflows/dispatches",
                     "--input", "-"],
                    token=token, input_text=json.dumps(payload), retry=False,
                )
                print(f"Dispatched dashboard review {request} for PR #{number} at {head_sha}")
            except (GhCommandError, GhNotFoundError) as error:
                # A rejected request cannot start a workflow. An uncertain send
                # keeps its reservation and is never dispatched a second time.
                if isinstance(error, GhNotFoundError) or re.search(r"\(HTTP (400|401|403|422)\)", error.stderr):
                    def fail() -> int:
                        current = load_review_dispatches(state_dir())
                        if current.get(key) == started:
                            current[key] = "failed"
                            save_state_file(state_dir() / REVIEW_STATE_FILE, {"dispatches": current}, PRE_HANDOFF_REVIEW_STATE_VERSION)
                        return 0

                    commit_state(fail)
                errors.append(f"PR #{number}: {error}")
            except Exception as error:
                errors.append(f"PR #{number}: {error}")
    return errors
