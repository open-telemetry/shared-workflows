#!/usr/bin/env python3
"""Track and post reminders for pull requests waiting on authors."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from dashboard_contracts import (
    DashboardRoute,
    DashboardState,
    EvaluationFailure,
    StoredDashboardResult,
)
from github_cli import (
    GhGraphQLNodeNotFoundError,
    GhReadOnlyConversationError,
    gh_api,
    gh_graphql,
    run_gh,
    run_gh_json,
)
from dashboard_override import DASHBOARD_COMMAND_PREFIX
from dashboard_status import (
    stale_close_marker,
    stale_close_pending_comment,
    stale_close_pending_marker,
    stale_close_recorded,
)
from pr_status_comment import (
    DASHBOARD_APP_SLUG,
    managed_status_comments,
    publish_pr_status,
)
from state import (
    load_author_nudges,
    load_dashboard_state_cache,
    save_author_nudges,
    using_delivery_state,
)
from routing_snapshot import fetch_routing_snapshot
from stale_policy import live_timestamp
from utils import format_ts, parse_ts


AUTHOR_REMINDER_AFTER_BUSINESS_DAYS_ENV = "AUTHOR_REMINDER_AFTER_BUSINESS_DAYS"
LEGACY_NUDGE_RECOVERY_WINDOW = timedelta(days=1)
NUDGE_MARKER_PREFIX = "<!-- pull-request-dashboard-author-nudge:"
COMPLETED_NUDGE_MARKER_PREFIX = (
    "<!-- pull-request-dashboard-author-nudge-completed:"
)
NUDGE_MARKER_RE = re.compile(
    r"<!-- pull-request-dashboard-author-nudge:([^ ]+) -->"
)
LEGACY_EPISODE_PREFIX = "legacy-nudge:"
CLOSE_STALE_AFTER_DAYS_ENV = "CLOSE_STALE_AFTER_DAYS"
CLOSE_STALE_EXEMPT_LABELS_ENV = "CLOSE_STALE_EXEMPT_LABELS_JSON"
COMMENT_MINIMIZATION_STATE_QUERY = """
query($id: ID!) {
    node(id: $id) {
        ... on IssueComment {
            isMinimized
            minimizedReason
        }
    }
}
"""
MINIMIZE_COMMENT_MUTATION = """
mutation($id: ID!) {
    minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) {
        minimizedComment {
            isMinimized
        }
    }
}
"""
UNMINIMIZE_COMMENT_MUTATION = """
mutation($id: ID!) {
    unminimizeComment(input: {subjectId: $id}) {
        unminimizedComment {
            isMinimized
        }
    }
}
"""


def nudge_marker(episode_id: str) -> str:
    return f"{NUDGE_MARKER_PREFIX}{episode_id} -->"


def completed_nudge_marker(episode_id: str) -> str:
    return f"{COMPLETED_NUDGE_MARKER_PREFIX}{episode_id} -->"


def legacy_episode_id(nudged_at: str) -> str:
    return f"{LEGACY_EPISODE_PREFIX}{nudged_at}"


def display_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def completion_only(entry: dict[str, Any]) -> dict[str, Any] | None:
    completions = list(entry.get("completions") or [])
    delivered_completion_ids = list(entry.get("delivered_completion_ids") or [])
    state: dict[str, Any] = {}
    if completions:
        state["completions"] = completions
    if delivered_completion_ids:
        state["delivered_completion_ids"] = delivered_completion_ids
    return state or None


def queue_completion(
    completions: list[dict[str, Any]],
    episode_id: str,
    completed_at: datetime,
    kind: str,
) -> None:
    if not any(item.get("episode_id") == episode_id for item in completions):
        completions.append({
            "episode_id": episode_id,
            "completed_at": format_ts(completed_at),
            "kind": kind,
        })


def waiting_on_author(
    result: StoredDashboardResult | EvaluationFailure | None,
) -> bool:
    return (
        isinstance(result, StoredDashboardResult)
        and result.route is DashboardRoute.AUTHOR
    )


def author_reminder_after() -> timedelta:
    days = int(os.environ.get(AUTHOR_REMINDER_AFTER_BUSINESS_DAYS_ENV, "5"))
    if days <= 0:
        raise ValueError(f"{AUTHOR_REMINDER_AFTER_BUSINESS_DAYS_ENV} must be positive")
    return timedelta(days=days)


def business_wait_elapsed(waiting_since: datetime, now: datetime) -> timedelta:
    waiting_since = waiting_since.astimezone(timezone.utc)
    now = now.astimezone(timezone.utc)
    elapsed = now - waiting_since
    if elapsed <= timedelta(0):
        return elapsed
    # Each full week contributes five weekdays, regardless of its start time.
    weeks = elapsed.days // 7
    business_elapsed = timedelta(days=weeks * 5)
    cursor = waiting_since + timedelta(weeks=weeks)
    while cursor < now:
        midnight = cursor.replace(hour=0, minute=0, second=0, microsecond=0)
        end = min(midnight + timedelta(days=1), now)
        if cursor.weekday() < 5:
            business_elapsed += end - cursor
        cursor = end
    return business_elapsed


def plan_nudge(
    result: StoredDashboardResult | EvaluationFailure | None,
    previous: dict[str, Any] | None,
    now: datetime,
) -> tuple[bool, dict[str, Any] | None]:
    entry = dict(previous or {})
    nudged_at = entry.get("nudged_at") or ""
    if isinstance(result, EvaluationFailure):
        return False, entry or None
    if result is None:
        if nudged_at:
            completions = list(entry.get("completions") or [])
            episode_id = (
                entry.get("episode_id")
                or legacy_episode_id(nudged_at)
            )
            queue_completion(
                completions,
                episode_id,
                now,
                "routing_changed",
            )
            new_entry = completion_only(entry)
            if new_entry is None:
                new_entry = {}
            new_entry["completions"] = completions
            return False, new_entry
        return False, completion_only(entry)
    facts = result.facts
    current_episode_id = facts.author_nudge_episode_id or ""
    if not waiting_on_author(result):
        if result.route in (
            DashboardRoute.APPROVER,
            DashboardRoute.MAINTAINER,
        ):
            completion_kind = "left_author"
        else:
            return False, completion_only(entry)
        if nudged_at:
            episode_id = (
                entry.get("episode_id")
                or legacy_episode_id(nudged_at)
            )
            completions = list(entry.get("completions") or [])
            queue_completion(completions, episode_id, now, completion_kind)
            new_entry = completion_only(entry)
            if new_entry is None:
                new_entry = {}
            new_entry["completions"] = completions
            return False, new_entry
        return False, completion_only(entry)
    completions = list(entry.get("completions") or [])
    previous_episode_id = entry.get("episode_id") or ""
    if current_episode_id and previous_episode_id and (
        current_episode_id != previous_episode_id
    ):
        if nudged_at:
            queue_completion(
                completions,
                previous_episode_id,
                now,
                "routing_changed",
            )
        new_entry = completion_only(entry)
        if new_entry is None:
            new_entry = {}
        new_entry["waiting_since"] = format_ts(now)
        new_entry["nudged_at"] = ""
        new_entry["episode_id"] = current_episode_id
        if completions:
            new_entry["completions"] = completions
        return False, new_entry
    if current_episode_id:
        entry["episode_id"] = current_episode_id
    if nudged_at:
        return False, entry

    waiting_since = parse_ts(entry.get("waiting_since") or "")
    if waiting_since is None:
        new_entry = completion_only(entry)
        if new_entry is None:
            new_entry = {}
        new_entry["waiting_since"] = format_ts(now)
        new_entry["nudged_at"] = ""
        if current_episode_id:
            new_entry["episode_id"] = current_episode_id
        if completions:
            new_entry["completions"] = completions
        return False, new_entry
    return business_wait_elapsed(waiting_since, now) >= author_reminder_after(), entry


def existing_nudge_comment(
    repo: str,
    pr_number: int,
    episode_id: str,
) -> dict[str, Any] | None:
    marker = nudge_marker(episode_id)
    comments = gh_api(
        f"/repos/{repo}/issues/{pr_number}/comments?per_page=100",
        paginate=True,
    )
    return next(
        (
            comment
            for comment in comments or []
            if (comment.get("performed_via_github_app") or {}).get("slug")
            == DASHBOARD_APP_SLUG
            and marker in (comment.get("body") or "")
        ),
        None,
    )


def recover_legacy_nudge_episode_id(
    repo: str,
    pr_number: int,
    legacy_id: str,
) -> str:
    if not legacy_id.startswith(LEGACY_EPISODE_PREFIX):
        return ""
    expected_created_at = parse_ts(legacy_id.removeprefix(LEGACY_EPISODE_PREFIX))
    if expected_created_at is None:
        return ""
    comments = gh_api(
        f"/repos/{repo}/issues/{pr_number}/comments?per_page=100",
        paginate=True,
    )
    best_match: tuple[timedelta, str] | None = None
    for comment in comments or []:
        if (comment.get("performed_via_github_app") or {}).get("slug") != (
            DASHBOARD_APP_SLUG
        ):
            continue
        created_at = parse_ts(comment.get("created_at") or "")
        match = NUDGE_MARKER_RE.search(comment.get("body") or "")
        if created_at is None or match is None:
            continue
        distance = abs(created_at - expected_created_at)
        if distance > LEGACY_NUDGE_RECOVERY_WINDOW:
            continue
        candidate = (distance, match.group(1))
        if best_match is None or candidate[0] < best_match[0]:
            best_match = candidate
    return best_match[1] if best_match else ""


def render_nudge(
    author: str,
    status_url: str,
    episode_id: str,
) -> str:
    return "\n".join([
        nudge_marker(episode_id),
        f"Hi @{author} — just a friendly reminder that this pull request is "
        f"waiting on you. The [dashboard status comment]({status_url}) has the "
        "open items and is kept current.",
        "",
        "- Replying is enough to hand it off — answer, explain why no change is "
        "needed, or ask a follow-up. The dashboard rechecks who needs to act "
        "once nothing on the list is waiting on you.",
        "- To hand it back for any other reason, including the dashboard getting "
        f"this wrong, comment `{DASHBOARD_COMMAND_PREFIX} route:reviewers`.",
        "",
    ])


def render_completed_nudge(
    original_body: str,
    status_url: str,
    episode_id: str,
    completed_at: datetime,
    kind: str = "left_author",
) -> str:
    if kind == "left_author":
        note = (
            f"_Outdated as of {display_time(completed_at)}: this pull request is "
            "no longer waiting on you. See the "
            f"[dashboard status comment]({status_url}) for its current routing._"
        )
    else:
        note = (
            f"_Outdated as of {display_time(completed_at)}: this reminder no "
            "longer reflects the current dashboard state. Check the "
            f"[dashboard status comment]({status_url}) to see whether action is "
            "needed._"
        )
    return "\n\n".join([
        original_body.rstrip(),
        completed_nudge_marker(episode_id),
        note,
    ]) + "\n"


def close_stale_after() -> timedelta | None:
    """Return how long after a reminder a silent PR is closed, if enabled."""
    raw = os.environ.get(CLOSE_STALE_AFTER_DAYS_ENV, "").strip()
    if not raw or raw == "0":
        return None
    days = int(raw)
    if days < 0:
        raise ValueError(f"{CLOSE_STALE_AFTER_DAYS_ENV} must not be negative")
    return timedelta(days=days)


def close_stale_exempt_labels() -> frozenset[str]:
    raw = os.environ.get(CLOSE_STALE_EXEMPT_LABELS_ENV, "").strip()
    return frozenset(json.loads(raw)) if raw else frozenset()


def render_stale_close(
    author: str,
    status_url: str,
    episode_id: str,
    close_after: timedelta,
) -> str:
    return "\n".join([
        stale_close_pending_marker(episode_id),
        f"Closing this pull request because it has been waiting on @{author} "
        f"for {close_after.days} days since the reminder above, with no "
        "activity. The [dashboard status comment]"
        f"({status_url}) lists what was outstanding.",
        "",
    ])


def closed_since(repo: str, pr_number: int, since: str) -> bool:
    """Whether the PR was closed at or after `since`, even if open again now."""
    since_ts = parse_ts(since)
    if since_ts is None:
        return False
    events = gh_api(
        f"/repos/{repo}/issues/{pr_number}/events?per_page=100",
        paginate=True,
    )
    return any(
        event.get("event") == "closed"
        and (event_ts := parse_ts(event.get("created_at") or "")) is not None
        and event_ts >= since_ts
        for event in events or []
    )


def close_stale_pull_request(
    repo: str,
    pr_number: int,
    result: StoredDashboardResult,
    entry: dict[str, Any],
    now: datetime,
    close_after: timedelta,
    exempt_labels: frozenset[str],
) -> bool:
    """Close a PR whose author ignored the reminder; return whether it closed.

    Also returns True when an earlier close of this episode is found in the
    event history and only needed its marker confirmed, so the reminder is
    retired and a reopened PR starts a fresh episode.
    """
    nudged_at = live_timestamp(entry.get("nudged_at"))
    if nudged_at is None:
        return False
    if now - nudged_at < close_after:
        return False
    episode_id = result.facts.author_nudge_episode_id or ""
    if not episode_id or episode_id != (entry.get("episode_id") or ""):
        return False
    # The reminder being on the PR is what tells the author the clock is
    # running, so never close on a nudge that cannot be found.
    reminder = existing_nudge_comment(repo, pr_number, episode_id)
    if reminder is None:
        return False
    delivered_at = live_timestamp(reminder.get("created_at"))
    if delivered_at is None:
        print(
            f"PR #{pr_number}: missing or invalid delivered reminder timestamp; "
            "skipping stale close",
            file=sys.stderr,
        )
        return False
    nudged_at = max(nudged_at, delivered_at)

    snapshot = fetch_routing_snapshot(repo, pr_number)
    if (
        snapshot.state != "OPEN"
        or snapshot.is_draft
        or snapshot.head_sha != result.facts.head_sha
        or snapshot.routing_input_fingerprint
        != result.facts.routing_input_fingerprint
    ):
        return False
    pr = gh_api(f"/repos/{repo}/pulls/{pr_number}") or {}
    if (
        pr.get("state") != "open"
        or pr.get("draft")
        or (pr.get("user") or {}).get("type") == "Bot"
    ):
        return False
    activity_at = live_timestamp(pr.get("updated_at"))
    if activity_at is None:
        print(
            f"PR #{pr_number}: missing or invalid live updated_at; skipping stale close",
            file=sys.stderr,
        )
        return False
    if now - max(nudged_at, activity_at) < close_after:
        return False
    labels = {label.get("name") for label in pr.get("labels") or []}
    if labels & exempt_labels:
        return False

    comments = gh_api(
        f"/repos/{repo}/issues/{pr_number}/comments?per_page=100",
        paginate=True,
    )
    # The marker is written after a successful close, so finding it means this
    # episode was already closed once and then reopened.
    if stale_close_recorded(comments, episode_id):
        return False

    status_comments = managed_status_comments(repo, pr_number)
    if not status_comments or not status_comments[0].get("html_url"):
        raise RuntimeError(f"dashboard status comment not found for PR #{pr_number}")
    author = result.facts.author.strip()
    author = author or str((pr.get("user") or {}).get("login") or "").strip()
    if not author:
        raise RuntimeError(f"author not found for PR #{pr_number}")
    body = render_stale_close(
        author,
        status_comments[0]["html_url"],
        episode_id,
        close_after,
    )
    # The explanation goes up first, carrying a pending marker, so a failure
    # to post leaves the PR open and the close is retried whole. The marker is
    # only confirmed once the close request succeeds, so an interrupted close
    # is finished by the retry rather than mistaken for a reopened PR.
    pending = stale_close_pending_comment(comments, episode_id)
    # A pending marker on an open PR is either an interrupted close or a
    # close whose confirmation never landed before the PR was reopened. GitHub's
    # event history tells them apart.
    already_closed = pending is not None and closed_since(
        repo, pr_number, pending.get("created_at") or ""
    )
    if pending is None:
        pending = run_gh_json([
            "gh", "api", "--method", "POST",
            f"repos/{repo}/issues/{pr_number}/comments",
            "-f", f"body={body}",
        ])
    if not already_closed:
        run_gh([
            "gh", "api", "--method", "PATCH",
            f"repos/{repo}/pulls/{pr_number}",
            "-f", "state=closed",
        ])
    confirmed = (pending.get("body") or body).replace(
        stale_close_pending_marker(episode_id),
        stale_close_marker(episode_id),
    )
    for attempt in range(3):
        try:
            run_gh([
                "gh", "api", "--method", "PATCH",
                f"repos/{repo}/issues/comments/{pending['id']}",
                "-f", f"body={confirmed}",
            ])
            break
        except Exception as e:
            if attempt == 2:
                # The PR is closed, so this must not be retried as a second
                # close; only the reopen guard is weakened.
                print(
                    f"PR #{pr_number}: closed as stale but the close marker "
                    f"could not be confirmed: {e}",
                    file=sys.stderr,
                )
    return True


def comment_minimization_reason(node_id: str) -> str:
    data = gh_graphql(COMMENT_MINIMIZATION_STATE_QUERY, {"id": node_id})
    node = (data.get("data") or {}).get("node")
    if not isinstance(node, dict) or "isMinimized" not in node:
        raise RuntimeError("author nudge minimization state not found")
    if not node["isMinimized"]:
        return ""
    reason = node.get("minimizedReason")
    if not isinstance(reason, str) or not reason:
        raise RuntimeError("author nudge minimization reason not found")
    return reason.upper().replace("-", "_")


def unminimize_comment(node_id: str) -> None:
    data = gh_graphql(UNMINIMIZE_COMMENT_MUTATION, {"id": node_id})
    unminimized = (
        ((data.get("data") or {}).get("unminimizeComment") or {})
        .get("unminimizedComment")
        or {}
    )
    if unminimized.get("isMinimized") is not False:
        raise RuntimeError("author nudge was not unminimized")


def minimize_comment(node_id: str) -> None:
    data = gh_graphql(MINIMIZE_COMMENT_MUTATION, {"id": node_id})
    minimized = (
        ((data.get("data") or {}).get("minimizeComment") or {})
        .get("minimizedComment")
        or {}
    )
    if not minimized.get("isMinimized"):
        raise RuntimeError("author nudge was not marked outdated")


def ensure_nudge(
    repo: str,
    pr_number: int,
    result: StoredDashboardResult,
    dashboard_state: DashboardState,
    waiting_since: str,
    now: datetime,
) -> str | None:
    episode_id = result.facts.author_nudge_episode_id or ""
    if not episode_id:
        raise RuntimeError(f"author nudge episode not found for PR #{pr_number}")
    existing = existing_nudge_comment(repo, pr_number, episode_id)
    if existing:
        return existing.get("created_at") or format_ts(now)

    waiting_at = parse_ts(waiting_since)
    if waiting_at is None:
        raise RuntimeError(f"author nudge waiting timestamp not found for PR #{pr_number}")
    if business_wait_elapsed(waiting_at, now) < author_reminder_after():
        return None

    pr = gh_api(f"/repos/{repo}/pulls/{pr_number}") or {}
    if (
        pr.get("state") != "open"
        or pr.get("draft")
        or (pr.get("user") or {}).get("type") == "Bot"
    ):
        return None

    publish_pr_status(repo, pr_number, dashboard_state)
    status_comments = managed_status_comments(repo, pr_number)
    if not status_comments or not status_comments[0].get("html_url"):
        raise RuntimeError(f"dashboard status comment not found for PR #{pr_number}")
    author = result.facts.author.strip()
    author = author or str((pr.get("user") or {}).get("login") or "").strip()
    if not author:
        raise RuntimeError(f"author not found for PR #{pr_number}")
    run_gh([
        "gh", "api", "--method", "POST",
        f"repos/{repo}/issues/{pr_number}/comments",
        "-f",
        f"body={render_nudge(author, status_comments[0]['html_url'], episode_id)}",
    ])
    return format_ts(now)


def ensure_nudge_completed(
    repo: str,
    pr_number: int,
    episode_id: str,
    dashboard_state: DashboardState,
    completed_at: datetime,
    kind: str = "left_author",
) -> None:
    comment = existing_nudge_comment(repo, pr_number, episode_id)
    if comment is None:
        return
    original_body = comment.get("body") or ""
    comment_id = comment.get("id")
    node_id = comment.get("node_id") or ""
    if not comment_id:
        raise RuntimeError(f"author nudge comment id not found for PR #{pr_number}")
    if not node_id:
        raise RuntimeError(f"author nudge comment node id not found for PR #{pr_number}")

    if completed_nudge_marker(episode_id) not in original_body:
        status_comments = managed_status_comments(repo, pr_number)
        if not status_comments:
            publish_pr_status(repo, pr_number, dashboard_state)
            status_comments = managed_status_comments(repo, pr_number)
        if not status_comments or not status_comments[0].get("html_url"):
            raise RuntimeError(f"dashboard status comment not found for PR #{pr_number}")
        body = render_completed_nudge(
            original_body,
            status_comments[0]["html_url"],
            episode_id,
            completed_at,
            kind,
        )
        run_gh([
            "gh", "api", "--method", "PATCH",
            f"repos/{repo}/issues/comments/{comment_id}",
            "-f",
            f"body={body}",
        ])

    try:
        minimized_reason = comment_minimization_reason(node_id)
        if minimized_reason != "OUTDATED":
            if minimized_reason:
                unminimize_comment(node_id)
            minimize_comment(node_id)
    except GhGraphQLNodeNotFoundError as error:
        if error.node_id != node_id:
            raise
        print(
            f"PR #{pr_number}: completion note recorded but reminder node "
            f"{node_id} is unavailable; skipping outdated collapse",
            file=sys.stderr,
        )


def record_author_nudge_observation(
    pr_number: int,
    result: StoredDashboardResult | None,
    now: datetime,
    *,
    prepare_due: bool = False,
) -> None:
    updated = dict(load_author_nudges())
    key = str(pr_number)
    due, entry = plan_nudge(result, updated.get(key), now)
    if due and prepare_due and entry is not None:
        facts = result.facts if result is not None else None
        head_sha = facts.head_sha if facts is not None else ""
        routing_fingerprint = (
            facts.routing_input_fingerprint
            if facts is not None
            else ""
        )
        if head_sha and routing_fingerprint:
            episode_id = facts.author_nudge_episode_id or ""
            entry = {
                **entry,
                "pending_at": format_ts(now),
                "head_sha": head_sha,
                "routing_input_fingerprint": routing_fingerprint,
            }
            if episode_id:
                entry["episode_id"] = episode_id
    if entry is None:
        updated.pop(key, None)
    else:
        updated[key] = entry
    save_author_nudges(updated)


def deliver_prepared_author_nudges(
    repo: str,
    now: datetime,
    retry_snapshot_path: Path | None = None,
    excluded_pr_numbers: set[int] | None = None,
) -> list[str]:
    dashboard_state = load_dashboard_state_cache()
    if dashboard_state is None:
        print("dashboard state not found; skipping author nudges", file=sys.stderr)
        return []
    excluded_pr_numbers = excluded_pr_numbers or set()
    updated = dict(load_author_nudges(retry_snapshot_path))
    errors: list[str] = []
    close_after = close_stale_after()
    exempt_labels = close_stale_exempt_labels()
    for key, entry in sorted(updated.items(), key=lambda item: int(item[0])):
        pr_number = int(key)
        if pr_number in excluded_pr_numbers:
            continue
        result = dashboard_state.result_for(pr_number)
        completions = list((entry or {}).get("completions") or [])
        delivered_completion_ids = list(
            dict.fromkeys((entry or {}).get("delivered_completion_ids") or [])
        )
        remaining_completions: list[dict[str, Any]] = []
        for completion in completions:
            completion_id = completion.get("episode_id") or ""
            if completion_id in delivered_completion_ids:
                continue
            completed_at = parse_ts(completion.get("completed_at") or "")
            kind = completion.get("kind") or "left_author"
            if (
                not completion_id
                or completed_at is None
                or kind not in ("left_author", "routing_changed")
            ):
                errors.append(f"PR #{pr_number}: invalid pending nudge completion")
                remaining_completions.append(completion)
                continue
            episode_id = completion_id
            try:
                if episode_id.startswith(LEGACY_EPISODE_PREFIX):
                    episode_id = recover_legacy_nudge_episode_id(
                        repo, pr_number, episode_id,
                    )
                    if not episode_id:
                        print(
                            f"PR #{pr_number}: legacy author nudge comment not found; "
                            "discarding completion",
                            file=sys.stderr,
                        )
                if episode_id and episode_id not in delivered_completion_ids:
                    ensure_nudge_completed(
                        repo, pr_number, episode_id, dashboard_state, completed_at, kind,
                    )
            except GhReadOnlyConversationError:
                print(
                    f"PR #{pr_number}: conversation is archived and read-only; "
                    f"retiring author nudge cleanup for episode {episode_id}",
                    file=sys.stderr,
                )
            except Exception as e:
                errors.append(f"PR #{pr_number}: {e}")
                remaining_completions.append(completion)
                continue
            if using_delivery_state():
                for delivered_id in (completion_id, episode_id):
                    if delivered_id and delivered_id not in delivered_completion_ids:
                        delivered_completion_ids.append(delivered_id)
        entry = dict(entry or {})
        if remaining_completions:
            entry["completions"] = remaining_completions
        else:
            entry.pop("completions", None)
        if delivered_completion_ids:
            entry["delivered_completion_ids"] = delivered_completion_ids
        updated[key] = entry
        if (
            close_after is not None
            and entry.get("nudged_at")
            and not entry.get("pending_at")
            and isinstance(result, StoredDashboardResult)
            and waiting_on_author(result)
        ):
            try:
                closed = close_stale_pull_request(
                    repo,
                    pr_number,
                    result,
                    entry,
                    now,
                    close_after,
                    exempt_labels,
                )
            except Exception as e:
                errors.append(f"PR #{pr_number}: {e}")
            else:
                if closed:
                    # Retire the reminder and drop the clock, so nothing here
                    # can close the PR again if it is reopened before the next
                    # refresh observes the closed state.
                    completions = list(entry.get("completions") or [])
                    queue_completion(
                        completions,
                        str(entry.get("episode_id") or ""),
                        now,
                        "routing_changed",
                    )
                    entry = {"completions": completions}
                    if delivered_completion_ids:
                        entry["delivered_completion_ids"] = delivered_completion_ids
                    updated[key] = entry
                    continue
        if not entry.get("waiting_since") and not entry.get("pending_at"):
            if entry:
                updated[key] = entry
            else:
                updated.pop(key, None)
            continue
        if not (entry or {}).get("pending_at"):
            updated[key] = entry
            continue
        if not waiting_on_author(result):
            _due, reset_entry = plan_nudge(result, entry, now)
            if reset_entry is None:
                updated.pop(key, None)
            else:
                updated[key] = reset_entry
            continue
        try:
            snapshot = fetch_routing_snapshot(
                repo,
                pr_number,
            )
            expected_head = entry.get("head_sha") or ""
            expected_routing_fingerprint = entry.get("routing_input_fingerprint") or ""
            if snapshot.state != "OPEN" or snapshot.is_draft:
                completion_entry = completion_only(entry)
                if completion_entry is None:
                    updated.pop(key, None)
                else:
                    updated[key] = completion_entry
                continue
            if (
                not expected_head
                or snapshot.head_sha != expected_head
                or not expected_routing_fingerprint
                or snapshot.routing_input_fingerprint
                != expected_routing_fingerprint
            ):
                updated[key] = {
                    name: value
                    for name, value in entry.items()
                    if name not in (
                        "pending_at",
                        "head_sha",
                        "routing_input_fingerprint",
                    )
                }
                continue
            nudged_at = ensure_nudge(
                repo,
                pr_number,
                result,
                dashboard_state,
                entry.get("waiting_since") or "",
                now,
            )
        except Exception as e:
            errors.append(f"PR #{pr_number}: {e}")
            continue
        if nudged_at:
            episode_id = str(
                (
                    result.facts.author_nudge_episode_id
                    if result is not None
                    else ""
                )
                or entry.get("episode_id")
                or ""
            )
            new_entry = completion_only(entry)
            if new_entry is None:
                new_entry = {}
            new_entry["waiting_since"] = entry.get("waiting_since") or ""
            new_entry["nudged_at"] = nudged_at
            if episode_id:
                new_entry["episode_id"] = episode_id
            updated[key] = new_entry
    save_author_nudges(updated)
    return errors
