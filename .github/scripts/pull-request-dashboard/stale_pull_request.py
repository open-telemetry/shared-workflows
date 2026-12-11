"""Deliver opt-in inactivity warnings and closure for pull requests."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from author_nudge import (
    closed_since,
    completion_only,
    existing_nudge_comment,
    queue_completion,
)
from dashboard_contracts import DashboardRoute, StoredDashboardResult
from dashboard_status import (
    stale_close_marker,
    stale_close_pending_comment,
    stale_close_pending_marker,
    stale_close_recorded,
)
from github_cli import gh_api, run_gh_json
from pr_status_comment import is_dashboard_app_comment
from routing_snapshot import fetch_routing_snapshot
from stale_policy import configured_inactivity_policies, has_never_stale_label, live_timestamp
from state import (
    BACKFILL_STATE_FILE,
    BACKFILL_STATE_VERSION,
    STALE_POLICY_STATE_FILE,
    STALE_POLICY_STATE_VERSION,
    accepted_state_dir,
    load_author_nudges,
    load_dashboard_state_cache,
    load_state_file,
    save_author_nudges,
    save_state_file,
    state_dir,
)
from utils import format_ts


WARNING_CONTEXT_RE = re.compile(r"<!-- pull-request-dashboard-stale-context:(.+) -->")


def stale_policy_state_path() -> Path:
    return state_dir() / STALE_POLICY_STATE_FILE


def warning_marker(episode_id: str) -> str:
    return f"<!-- pull-request-dashboard-stale-warning:{episode_id} -->"


def render_message(policy: dict[str, Any], mode: str, *, closing: bool = False) -> str:
    if closing:
        return policy.get(
            "close_message",
            f"Closing this {'draft ' if mode == 'draft' else ''}pull request "
            f"because it has had no activity for {policy['close_after_days']} "
            "days since the inactivity warning.",
        )
    subject = "This draft pull request" if mode == "draft" else "This pull request"
    if mode == "author":
        subject += " is still waiting on its author. It"
    return policy.get(
        "warning_message",
        f"{subject} has had no "
        f"activity for {policy['warn_after_days']} days and will close in "
        f"{policy['close_after_days']} days if there is no further activity.",
    )


def matching_live_state(
    repo: str, number: int, pr: dict[str, Any],
    mode: str, result: StoredDashboardResult | None,
) -> bool:
    if (
        pr.get("state") != "open"
        or pr.get("draft") is not (mode == "draft")
        or (pr.get("user") or {}).get("type") == "Bot"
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


def new_episode(
    mode: str, activity: datetime, since: datetime, fingerprint: str,
) -> dict[str, Any]:
    seed = f"{mode}:{format_ts(activity)}:{format_ts(since)}:{fingerprint}"
    return {
        "mode": mode,
        "activity_at": format_ts(activity),
        "since": format_ts(since),
        "fingerprint": fingerprint,
        "episode_id": f"inactivity-{mode}-{hashlib.sha256(seed.encode()).hexdigest()[:24]}",
    }


def complete_author_close(
    repo: str, number: int, entry: dict[str, Any],
    nudges: dict[str, Any], now: datetime,
) -> None:
    key = str(number)
    nudge = dict(nudges.get(key) or {})
    nudge_id = entry.get("author_nudge_episode_id") or ""
    if not nudge_id:
        candidate = nudge.get("episode_id") or ""
        if candidate and entry["fingerprint"].endswith(f":{candidate}"):
            nudge_id = candidate
    if not nudge_id:
        raise RuntimeError(f"PR #{number}: closed author reminder episode is unavailable")
    episode_id = entry["episode_id"]
    comments = gh_api(f"/repos/{repo}/issues/{number}/comments?per_page=100", paginate=True) or []
    receipt = next((
        comment for comment in reversed(comments)
        if is_dashboard_app_comment(comment)
        and any(marker in (comment.get("body") or "") for marker in (
            stale_close_marker(episode_id), stale_close_pending_marker(episode_id),
        ))
    ), None)
    if receipt is None:
        raise RuntimeError(f"PR #{number}: confirmed author close explanation is unavailable")
    body = receipt["body"].replace(
        stale_close_pending_marker(episode_id), stale_close_marker(episode_id),
    )
    reminder_marker = stale_close_marker(nudge_id)
    if reminder_marker not in body:
        body += "\n" + reminder_marker
    if body != receipt["body"]:
        confirmed = run_gh_json([
            "gh", "api", "--method", "PATCH",
            f"repos/{repo}/issues/comments/{receipt['id']}", "-f", f"body={body}",
        ])
        if reminder_marker not in (confirmed.get("body") or ""):
            raise RuntimeError(f"PR #{number}: author close receipt could not be confirmed")

    completions = list(nudge.get("completions") or [])
    if nudge_id not in (nudge.get("delivered_completion_ids") or []):
        queue_completion(completions, nudge_id, now, "routing_changed")
    if nudge.get("episode_id") == nudge_id:
        nudge = completion_only(nudge) or {}
    if completions:
        nudge["completions"] = completions
    nudges[key] = nudge
    save_author_nudges(nudges)


def deliver_episode(
    repo: str, number: int, pr: dict[str, Any],
    result: StoredDashboardResult | None, entry: dict[str, Any],
    policy: dict[str, Any], now: datetime,
    *, activity: datetime,
) -> None:
    mode = entry["mode"]
    episode_id = entry["episode_id"]
    since = live_timestamp(entry.get("since"))
    if since is None or now - since < timedelta(days=policy["warn_after_days"]):
        return
    comments = gh_api(f"/repos/{repo}/issues/{number}/comments?per_page=100", paginate=True) or []
    warning = next((
        comment for comment in comments
        if is_dashboard_app_comment(comment)
        and warning_marker(episode_id) in (comment.get("body") or "")
    ), None)
    warned_at = None
    if warning is not None:
        warned_at = live_timestamp(warning.get("created_at"))
        if warned_at is None:
            raise RuntimeError(f"PR #{number}: warning timestamp is unavailable")
        entry["warned_at"] = format_ts(warned_at)
        if now - warned_at < timedelta(days=policy["close_after_days"]):
            return
    # A stored route is usable only while its live inputs still match.
    if not matching_live_state(repo, number, pr, mode, result):
        replacement = new_episode(mode, activity, now, entry["fingerprint"])
        entry.clear()
        entry.update(replacement)
        entry["observed_at"] = format_ts(now)
        return
    if warned_at is None:
        # A deleted warning cannot authorize a close.
        entry.pop("warned_at", None)
        warning = post_comment(
            repo, number,
            warning_marker(episode_id) + "\n"
            + "<!-- pull-request-dashboard-stale-context:"
            + json.dumps({
                key: entry[key] for key in
                (
                    "mode", "activity_at", "since", "fingerprint",
                    "episode_id", "author_nudge_episode_id",
                )
                if key in entry
            }, sort_keys=True) + " -->\n"
            + render_message(policy, mode),
        )
        entry["warned_at"] = warning["created_at"]
        return
    if stale_close_recorded(comments, episode_id):
        entry["closed"] = True
        return
    pending = stale_close_pending_comment(list(reversed(comments)), episode_id)
    if pending is not None:
        pending_at = live_timestamp(pending.get("created_at"))
        if pending_at is None:
            raise RuntimeError(f"PR #{number}: close explanation timestamp is unavailable")
        if pending_at < warned_at:
            pending = None
    if pending is not None and closed_since(repo, number, pending.get("created_at") or ""):
        entry["closed"] = True
        return
    if not matching_live_state(repo, number, pr, mode, result):
        return
    if pending is None:
        pending = post_comment(
            repo, number,
            stale_close_pending_marker(episode_id) + "\n" + render_message(policy, mode, closing=True),
        )
    pending_at = live_timestamp(pending.get("created_at"))
    if pending_at is None:
        raise RuntimeError(f"PR #{number}: close explanation timestamp is unavailable")
    entry["pending_at"] = format_ts(pending_at)
    # Only the explanation's own update is allowed between the quiet-period
    # check and closure. Recheck routing after posting it as well.
    live = gh_api(f"/repos/{repo}/pulls/{number}") or {}
    if (
        live_timestamp(live.get("updated_at")) != pending_at
        or has_never_stale_label(live)
        or not matching_live_state(repo, number, live, mode, result)
    ):
        return
    closed = run_gh_json([
        "gh", "api", "--method", "PATCH", f"repos/{repo}/pulls/{number}",
        "-f", "state=closed",
    ])
    if closed.get("state") != "closed":
        raise RuntimeError(f"PR #{number}: stale closure could not be confirmed")
    entry["closed"] = True
    if mode == "author":
        return
    run_gh_json([
        "gh", "api", "--method", "PATCH", f"repos/{repo}/issues/comments/{pending['id']}",
        "-f", "body=" + (pending["body"]).replace(
            stale_close_pending_marker(episode_id), stale_close_marker(episode_id),
        ),
    ])


def deliver_stale_pull_requests(
    repo: str, now: datetime, open_prs: list[dict[str, Any]],
    excluded_pr_numbers: set[int], retry_snapshot_path: Path | None = None,
) -> list[str]:
    policies = configured_inactivity_policies()
    if not policies:
        return []
    dashboard = load_dashboard_state_cache()
    if dashboard is None:
        raise RuntimeError("dashboard state not found; skipping inactivity policies")
    backfill = load_state_file(
        accepted_state_dir() / BACKFILL_STATE_FILE, BACKFILL_STATE_VERSION,
    ) or {}
    failed = set(backfill.get("failed_pr_numbers") or [])
    nudges = load_author_nudges()
    stored = load_state_file(
        stale_policy_state_path(), STALE_POLICY_STATE_VERSION, compatible_versions=(2, 3),
    ) or {}
    entries = stored.get("prs") or {}
    if retry_snapshot_path is not None:
        retry = load_state_file(
            retry_snapshot_path, STALE_POLICY_STATE_VERSION, compatible_versions=(2, 3),
        ) or {}
        for key, entry in (retry.get("prs") or {}).items():
            if entry.get("observed_at", "") >= entries.get(key, {}).get("observed_at", ""):
                entries[key] = entry
    errors = []
    for pull in open_prs:
        number = int(pull["number"])
        if number in excluded_pr_numbers:
            continue
        key = str(number)
        entry = dict(entries.get(key) or {})
        try:
            if entry.get("mode") == "author" and (
                entry.get("closed")
                or (
                    entry.get("pending_at")
                    and closed_since(repo, number, entry["pending_at"])
                )
            ):
                entry["closed"] = True
                complete_author_close(repo, number, entry, nudges, now)
                entries.pop(key, None)
                entry = {}
            pr = gh_api(f"/repos/{repo}/pulls/{number}") or {}
            if (pr.get("user") or {}).get("type") == "Bot":
                entries.pop(key, None)
                entry = {}
                continue
            result = dashboard.result_for(number)
            route_modes = {
                DashboardRoute.AUTHOR: "author",
                DashboardRoute.APPROVER: "reviewer",
            }
            mode = "draft" if pr.get("draft") is True else (
                route_modes.get(result.route, "")
                if number not in failed and result is not None else ""
            )
            policy = policies.get(mode)
            activity = live_timestamp(pr.get("updated_at"))
            if activity is None:
                raise RuntimeError("missing or invalid live updated_at; skipping inactivity policy")
            fingerprint = (
                str((pr.get("head") or {}).get("sha") or "") if mode == "draft"
                else result.facts.routing_input_fingerprint if result is not None else ""
            )
            since = activity
            if mode == "author" and policy is not None and result is not None:
                nudge = nudges.get(key) or {}
                nudge_id = result.facts.author_nudge_episode_id or ""
                nudged_at = live_timestamp(nudge.get("nudged_at"))
                if (
                    not nudge_id or nudge_id != nudge.get("episode_id")
                    or nudged_at is None or nudge.get("pending_at")
                ):
                    entries.pop(key, None)
                    entry = {}
                    continue
                reminder = existing_nudge_comment(repo, number, nudge_id)
                delivered_at = live_timestamp((reminder or {}).get("created_at"))
                if delivered_at is None:
                    raise RuntimeError("delivered author reminder timestamp is unavailable")
                since = max(activity, nudged_at, delivered_at)
                fingerprint = f"{fingerprint}:{nudge_id}"
            if not entry and mode in policies:
                # The warning itself is a receipt if the process stopped
                # before its state push. Only recover the latest live write.
                comments = gh_api(
                    f"/repos/{repo}/issues/{number}/comments?per_page=100", paginate=True,
                ) or []
                for comment in reversed(comments):
                    if (
                        not is_dashboard_app_comment(comment)
                        or live_timestamp(comment.get("created_at")) != activity
                    ):
                        continue
                    match = WARNING_CONTEXT_RE.search(comment.get("body") or "")
                    if match is None:
                        continue
                    recovered = json.loads(match.group(1))
                    if (
                        isinstance(recovered, dict)
                        and recovered.get("mode") == mode
                        and recovered.get("fingerprint") == fingerprint
                        and live_timestamp(recovered.get("activity_at")) is not None
                        and live_timestamp(recovered.get("since")) is not None
                        and isinstance(recovered.get("episode_id"), str)
                        and warning_marker(recovered["episode_id"]) in comment["body"]
                    ):
                        entry = recovered
                        entry["warned_at"] = format_ts(activity)
                        break
            own_updates = {
                live_timestamp(entry.get("warned_at")),
                live_timestamp(entry.get("pending_at")),
            } - {None}
            old_activity = live_timestamp(entry.get("activity_at"))
            changed_mode = bool(entry and entry.get("mode") != mode)
            changed_inputs = bool(entry and entry.get("fingerprint") != fingerprint)
            if (
                entry and not changed_mode and not changed_inputs
                and activity != old_activity and activity not in own_updates
            ):
                # Recover a delivered write whose response or receipt was lost.
                comments = gh_api(
                    f"/repos/{repo}/issues/{number}/comments?per_page=100", paginate=True,
                ) or []
                for comment in comments:
                    body = comment.get("body") or ""
                    if not is_dashboard_app_comment(comment):
                        continue
                    if live_timestamp(comment.get("created_at")) != activity:
                        continue
                    if warning_marker(entry["episode_id"]) in body:
                        entry["warned_at"] = format_ts(activity)
                        own_updates.add(activity)
                    if stale_close_pending_marker(entry["episode_id"]) in body:
                        entry["pending_at"] = format_ts(activity)
                        own_updates.add(activity)
            if (
                not entry or changed_mode
                or changed_inputs
                or (activity != old_activity and activity not in own_updates)
            ):
                entry = new_episode(
                    mode, activity,
                    max(since, now) if changed_mode or changed_inputs else since,
                    fingerprint,
                )
            entries[key] = entry
            entry["observed_at"] = format_ts(now)
            if mode == "author" and result is not None:
                entry["author_nudge_episode_id"] = result.facts.author_nudge_episode_id
            if (
                policy is None or pr.get("state") != "open"
                or entry.get("closed")
                or has_never_stale_label(pr)
            ):
                continue
            deliver_episode(repo, number, pr, result, entry, policy, now, activity=activity)
            if mode == "author" and entry.get("closed"):
                complete_author_close(repo, number, entry, nudges, now)
        except Exception as error:
            errors.append(f"PR #{number}: {error}")
        finally:
            if entry:
                entries[key] = entry
    save_state_file(stale_policy_state_path(), {"prs": entries}, STALE_POLICY_STATE_VERSION)
    return errors
