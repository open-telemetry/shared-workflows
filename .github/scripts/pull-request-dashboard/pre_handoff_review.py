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
    is_authorized_commander,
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
from utils import format_ts, parse_ts, utc_now


REVIEW_EVENT = "pull-request-dashboard-review"
REVIEW_BOT = "otelbot[bot]"
REVIEW_STATE_FILE = "dashboard-review-dispatches.json"
AUTO_REVIEW_MARKER = "<!-- pull-request-dashboard-review:auto -->"


def authorized_review_commands(
    comments: tuple[IssueComment, ...], author: str, approvers: frozenset[str]
) -> tuple[str, ...]:
    return tuple(
        str(comment.database_id)
        for comment in comments
        if comment.database_id > 0
        and not comment.actor.is_bot
        and parse_dashboard_command(comment) == REVIEW_SUBCOMMAND
        and is_authorized_commander(comment.actor.login, author, approvers)
    )


def automatic_review_reported(source: PullRequestSource) -> bool:
    reviews = [
        review for review in source.reviews
        if review.actor.login == REVIEW_BOT and review.submitted_at
        and review.body.rstrip().endswith(AUTO_REVIEW_MARKER)
    ]
    if not reviews:
        return any(
            comment.actor.is_bot and comment.actor.login == REVIEW_BOT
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
    for result in accepted.results:
        number = result.pr_number
        if pr_number is not None and pr_number != number:
            continue
        facts = result.facts
        requests = (
            (("auto",) if facts.pre_handoff_review_pending else ()) + facts.manual_review_commands
        )
        requests = tuple(request for request in requests if f"{number}:{request}" not in dispatches)
        if not requests:
            continue
        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            errors.append(f"PR #{number}: central Actions token is missing")
            continue
        try:
            patterns = tuple(json.loads(os.environ.get("NON_BLOCKING_CHECK_PATTERNS_JSON", "[]")))
            snapshot = fetch_routing_snapshot(repo, number, non_blocking_check_patterns=patterns)
        except Exception as error:
            errors.append(f"PR #{number}: {error}")
            continue
        if (
            snapshot.state != "OPEN" or snapshot.is_draft or not snapshot.head_sha
            or snapshot.head_sha != facts.head_sha
            or snapshot.routing_input_fingerprint != facts.routing_input_fingerprint
        ):
            print(f"Skipping stale dashboard review intent for PR #{number}", file=sys.stderr)
            continue
        for request in requests:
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
                        "head": facts.head_sha,
                        "request": request,
                    },
                }
                run_gh_json(
                    ["gh", "api", "--method", "POST",
                     "repos/open-telemetry/shared-workflows/dispatches",
                     "--input", "-"],
                    token=token, input_text=json.dumps(payload), retry=False,
                )
                print(f"Dispatched dashboard review {request} for PR #{number} at {facts.head_sha}")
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
