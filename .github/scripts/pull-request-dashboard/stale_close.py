"""Confirm and recover stale pull request closures."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from dashboard_contracts import DashboardRoute, StoredDashboardResult
from dashboard_status import (
    is_dashboard_app_comment,
    stale_close_marker,
    stale_close_pending_comment,
    stale_close_pending_marker,
)
from github_cli import gh_api, run_gh_json
from routing_snapshot import fetch_routing_snapshot
from stale_policy import has_never_stale_label, live_timestamp
from utils import format_ts


def matching_live_state(
    repo: str, number: int, pr: dict[str, Any],
    mode: str, result: StoredDashboardResult | None,
) -> bool:
    if (
        pr.get("state") != "open"
        or pr.get("draft") is not (mode == "draft")
        or (pr.get("user") or {}).get("type") == "Bot"
        or has_never_stale_label(pr)
    ):
        return False
    head = (pr.get("head") or {}).get("sha")
    if not head:
        return False
    snapshot = fetch_routing_snapshot(repo, number)
    if (
        snapshot.state != "OPEN"
        or snapshot.is_draft != (mode == "draft")
        or snapshot.head_sha != head
    ):
        return False
    if mode == "draft":
        return True
    return bool(
        result is not None
        and result.route is (
            DashboardRoute.AUTHOR if mode == "author" else DashboardRoute.APPROVER
        )
        and result.facts.head_sha == head
        and result.facts.routing_input_fingerprint
        and snapshot.routing_input_fingerprint == result.facts.routing_input_fingerprint
        and snapshot.checks is not None
    )


def post_comment(repo: str, number: int, body: str) -> dict[str, Any]:
    comment = run_gh_json([
        "gh", "api", "--method", "POST",
        f"repos/{repo}/issues/{number}/comments", "-f", f"body={body}",
    ])
    if not comment.get("id") or live_timestamp(comment.get("created_at")) is None:
        raise RuntimeError(f"PR #{number}: comment delivery could not be confirmed")
    return comment


def closed_since(repo: str, number: int, since: str) -> bool:
    since_at = live_timestamp(since)
    if since_at is None:
        raise RuntimeError(f"PR #{number}: close explanation timestamp is unavailable")
    events = gh_api(f"/repos/{repo}/issues/{number}/events?per_page=100", paginate=True) or []
    return any(
        event.get("event") == "closed"
        and (event_at := live_timestamp(event.get("created_at"))) is not None
        and event_at >= since_at
        for event in events
    )


def close_receipt(
    number: int, episode_id: str, comments: list[dict[str, Any]],
    *, since: datetime | None = None,
) -> dict[str, Any] | None:
    confirmed = next((
        comment for comment in reversed(comments)
        if is_dashboard_app_comment(comment)
        and stale_close_marker(episode_id) in (comment.get("body") or "")
    ), None)
    if confirmed is not None:
        return confirmed
    pending = stale_close_pending_comment(list(reversed(comments)), episode_id)
    if pending is None:
        return None
    pending_at = live_timestamp(pending.get("created_at"))
    if pending_at is None:
        raise RuntimeError(f"PR #{number}: close explanation timestamp is unavailable")
    return None if since is not None and pending_at < since else pending


def confirm_close(
    repo: str, number: int, entry: dict[str, Any], receipt: dict[str, Any],
) -> None:
    episode_id = entry["episode_id"]
    marker = stale_close_marker(episode_id)
    body = receipt["body"].replace(stale_close_pending_marker(episode_id), marker)
    nudge_id = entry.get("author_nudge_episode_id")
    if nudge_id and stale_close_marker(nudge_id) not in body:
        body += "\n" + stale_close_marker(nudge_id)
    if body == receipt["body"]:
        return
    confirmed = run_gh_json([
        "gh", "api", "--method", "PATCH",
        f"repos/{repo}/issues/comments/{receipt['id']}", "-f", f"body={body}",
    ])
    if confirmed.get("body") != body:
        raise RuntimeError(f"PR #{number}: stale close receipt could not be confirmed")


def recover_close(
    repo: str, number: int, entry: dict[str, Any],
    *, comments: list[dict[str, Any]] | None = None,
    since: datetime | None = None,
) -> bool:
    if comments is None:
        comments = gh_api(f"/repos/{repo}/issues/{number}/comments?per_page=100", paginate=True) or []
    receipt = close_receipt(number, entry["episode_id"], comments, since=since)
    if receipt is None:
        if entry.get("closed"):
            raise RuntimeError(f"PR #{number}: confirmed close explanation is unavailable")
        return False
    if (
        entry.get("closed")
        or stale_close_marker(entry["episode_id"]) in receipt["body"]
        or closed_since(repo, number, receipt["created_at"])
    ):
        entry["closed"] = True
        confirm_close(repo, number, entry, receipt)
        return True
    return False


def close_pull_request(
    repo: str, number: int, pr: dict[str, Any],
    result: StoredDashboardResult | None, entry: dict[str, Any], body: str,
    *, comments: list[dict[str, Any]], since: datetime,
) -> bool:
    if recover_close(repo, number, entry, comments=comments, since=since):
        return True
    mode = entry["mode"]
    if not matching_live_state(repo, number, pr, mode, result):
        return False
    episode_id = entry["episode_id"]
    pending = close_receipt(number, episode_id, comments, since=since)
    if pending is None:
        marker = stale_close_pending_marker(episode_id)
        pending = post_comment(
            repo, number, body if marker in body else marker + "\n" + body,
        )
    pending_at = live_timestamp(pending.get("created_at"))
    if pending_at is None:
        raise RuntimeError(f"PR #{number}: close explanation timestamp is unavailable")
    entry["pending_at"] = format_ts(pending_at)
    # The explanation must be the only update before the closing request.
    live = gh_api(f"/repos/{repo}/pulls/{number}") or {}
    if (
        live_timestamp(live.get("updated_at")) != pending_at
        or not matching_live_state(repo, number, live, mode, result)
    ):
        return False
    closed = run_gh_json([
        "gh", "api", "--method", "PATCH", f"repos/{repo}/pulls/{number}",
        "-f", "state=closed",
    ])
    if closed.get("state") != "closed":
        raise RuntimeError(f"PR #{number}: stale closure could not be confirmed")
    entry["closed"] = True
    confirm_close(repo, number, entry, pending)
    return True
