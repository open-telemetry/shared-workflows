"""Deliver opt-in inactivity warnings and closure for pull requests."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

from author_nudge import (
    existing_nudge_comment,
    retire_author_nudge,
)
from dashboard_contracts import DashboardRoute, StoredDashboardResult
from dashboard_status import stale_close_pending_marker
from github_cli import gh_api, gh_graphql
from pr_status_comment import is_dashboard_app_comment
from stale_close import close_pull_request, matching_live_state, post_comment, recover_close
from stale_policy import configured_inactivity_policies, days, has_never_stale_label, live_timestamp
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
WARNING_EPISODE_FIELDS = (
    "mode", "activity_at", "since", "fingerprint", "episode_id", "author_nudge_episode_id",
)
RECEIPT_ACTIVITY_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $since: DateTime!) {
    rateLimit { cost }
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            updatedAt
            lastEditedAt
            timelineItems(first: 2, since: $since) {
                pageInfo { hasNextPage }
                nodes { ... on IssueComment { fullDatabaseId createdAt updatedAt } }
            }
        }
    }
}
"""


def stale_policy_state_path() -> Path:
    return state_dir() / STALE_POLICY_STATE_FILE


def warning_marker(episode_id: str) -> str:
    return f"<!-- pull-request-dashboard-stale-warning:{episode_id} -->"


def warning_context(comment: dict[str, Any]) -> dict[str, Any] | None:
    match = WARNING_CONTEXT_RE.search(comment.get("body") or "")
    if match is None:
        return None
    context = json.loads(match.group(1))
    if not isinstance(context, dict):
        raise ValueError("invalid inactivity warning context")
    return context


def confirms_receipt_activity(
    repo: str, number: int, activity: datetime, receipt_at: datetime,
    receipt: dict[str, Any], comments: list[dict[str, Any]],
) -> bool:
    receipt_id = receipt.get("id")
    if not receipt_id:
        return False
    for comment in comments:
        if comment.get("id") != receipt_id and any(
            (timestamp := live_timestamp(comment.get(field))) is not None and timestamp >= receipt_at
            for field in ("created_at", "updated_at")
        ):
            return False
    owner, name = repo.split("/", 1)
    response = gh_graphql(
        RECEIPT_ACTIVITY_QUERY,
        {
            "owner": owner, "name": name, "number": number,
            # The timeline's lower bound is exclusive.
            "since": format_ts(receipt_at - timedelta(seconds=1)),
        },
        operation="stale_receipt_activity",
    )
    pr = response["data"]["repository"]["pullRequest"]
    timeline = pr["timelineItems"]
    nodes = timeline["nodes"]
    last_edit = pr["lastEditedAt"]
    return (
        live_timestamp(pr["updatedAt"]) == activity
        and (last_edit is None or (
            (edited_at := live_timestamp(last_edit)) is not None and edited_at < receipt_at
        ))
        and timeline["pageInfo"]["hasNextPage"] is False
        and len(nodes) == 1
        and str(nodes[0].get("fullDatabaseId")) == str(receipt_id)
        and live_timestamp(nodes[0].get("createdAt")) == receipt_at
        and live_timestamp(nodes[0].get("updatedAt")) == receipt_at
    )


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
) -> bool:
    key = str(number)
    nudge = dict(nudges.get(key) or {})
    nudge_id = entry.get("author_nudge_episode_id") or ""
    if not nudge_id:
        candidate = nudge.get("episode_id") or ""
        if candidate and entry["fingerprint"].endswith(f":{candidate}"):
            nudge_id = candidate
    if not nudge_id:
        raise RuntimeError(f"PR #{number}: closed author reminder episode is unavailable")
    entry["author_nudge_episode_id"] = nudge_id
    if not recover_close(repo, number, entry):
        return False
    nudges[key] = retire_author_nudge(nudge, nudge_id, now)
    save_author_nudges(nudges)
    return True


def deliver_episode(
    repo: str, number: int, pr: dict[str, Any],
    result: StoredDashboardResult | None, entry: dict[str, Any],
    policy: dict[str, Any], now: datetime,
    *, activity: datetime,
) -> None:
    mode = entry["mode"]
    episode_id = entry["episode_id"]
    since = live_timestamp(entry.get("since"))
    if since is None:
        return
    warning_due = now - since >= timedelta(days=policy["warn_after_days"])
    if not entry.get("warned_at") and not warning_due:
        return
    comments = gh_api(f"/repos/{repo}/issues/{number}/comments?per_page=100", paginate=True) or []
    warning = next((
        comment for comment in comments
        if is_dashboard_app_comment(comment)
        and warning_marker(episode_id) in (comment.get("body") or "")
    ), None)
    if warning is not None:
        warned_at = live_timestamp(warning.get("created_at"))
        if warned_at is None:
            raise RuntimeError(f"PR #{number}: warning timestamp is unavailable")
        entry["warned_at"] = format_ts(warned_at)
        context = warning_context(warning)
        if context is not None and context.get("episode_id") != episode_id:
            raise RuntimeError(f"PR #{number}: warning context does not match its episode")
        if context is None or "close_after_days" not in context:
            print(
                f"PR #{number}: delivered warning has no recorded close interval; "
                "restarting the warning period",
                file=sys.stderr,
            )
        else:
            close_after_days = days(context["close_after_days"], "delivered warning close interval")
            if now - warned_at < timedelta(days=close_after_days):
                return
            if close_pull_request(
                repo, number, pr, result, entry,
                render_message(policy | {"close_after_days": close_after_days}, mode, closing=True),
                comments=comments, since=warned_at,
            ):
                return
    else:
        # A deleted warning cannot authorize a close.
        entry.pop("warned_at", None)
        if not warning_due:
            return
        if matching_live_state(repo, number, pr, mode, result):
            context = {key: entry[key] for key in WARNING_EPISODE_FIELDS if key in entry}
            context["close_after_days"] = policy["close_after_days"]
            warning = post_comment(
                repo, number,
                warning_marker(episode_id) + "\n"
                + "<!-- pull-request-dashboard-stale-context:"
                + json.dumps(context, sort_keys=True) + " -->\n"
                + render_message(policy, mode),
                retry=False,
            )
            entry["warned_at"] = warning["created_at"]
            return
    replacement = new_episode(mode, activity, now, entry["fingerprint"])
    entry.clear()
    entry.update(replacement)
    entry["observed_at"] = format_ts(now)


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
        stale_policy_state_path(), STALE_POLICY_STATE_VERSION,
        compatible_versions=(2, 3, 4, 5, 6, 7, 8, 9, 10),
    ) or {}
    entries = stored.get("prs") or {}
    if retry_snapshot_path is not None:
        retry = load_state_file(
            retry_snapshot_path, STALE_POLICY_STATE_VERSION,
            compatible_versions=(2, 3, 4, 5, 6, 7, 8, 9, 10),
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
            # Closure can succeed before its pending receipt is saved.
            if entry.get("warned_at") or entry.get("closed") or entry.get("pending_at"):
                recovered = (
                    complete_author_close(repo, number, entry, nudges, now)
                    if entry.get("mode") == "author"
                    else recover_close(repo, number, entry)
                )
                if recovered:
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
                if reminder is None:
                    continue
                delivered_at = live_timestamp(reminder.get("created_at"))
                if delivered_at is None:
                    raise RuntimeError("delivered author reminder timestamp is unavailable")
                since = max(activity, nudged_at, delivered_at)
                fingerprint = f"{fingerprint}:{nudge_id}"
            own_update = activity in {
                live_timestamp(entry.get("warned_at")),
                live_timestamp(entry.get("pending_at")),
            }
            old_activity = live_timestamp(entry.get("activity_at"))
            changed_mode = bool(entry and entry.get("mode") != mode)
            changed_inputs = bool(entry and entry.get("fingerprint") != fingerprint)
            if (
                (entry or policy is not None) and not changed_mode and not changed_inputs
                and activity != old_activity and not own_update
            ):
                comments = gh_api(
                    f"/repos/{repo}/issues/{number}/comments?per_page=100", paginate=True,
                ) or []
                for comment in reversed(comments):
                    receipt_at = live_timestamp(comment.get("created_at"))
                    if (
                        receipt_at is None
                        or not timedelta(0) <= activity - receipt_at <= timedelta(seconds=1)
                        or not is_dashboard_app_comment(comment)
                    ):
                        continue
                    body = comment.get("body") or ""
                    recovered = None
                    if not entry:
                        recovered = warning_context(comment)
                        if (
                            recovered is None
                            or recovered.get("mode") != mode
                            or recovered.get("fingerprint") != fingerprint
                            or live_timestamp(recovered.get("activity_at")) is None
                            or live_timestamp(recovered.get("since")) is None
                            or not isinstance(recovered.get("episode_id"), str)
                            or warning_marker(recovered["episode_id"]) not in body
                        ):
                            continue
                        receipt_field = "warned_at"
                    elif warning_marker(entry["episode_id"]) in body:
                        receipt_field = "warned_at"
                    elif stale_close_pending_marker(entry["episode_id"]) in body:
                        receipt_field = "pending_at"
                    else:
                        continue
                    if receipt_at != activity and not confirms_receipt_activity(
                        repo, number, activity, receipt_at, comment, comments,
                    ):
                        continue
                    if recovered is not None:
                        entry = {key: recovered[key] for key in WARNING_EPISODE_FIELDS if key in recovered}
                    entry[receipt_field] = format_ts(receipt_at)
                    own_update = True
                    break
            if (
                not entry or changed_mode
                or changed_inputs
                or (activity != old_activity and not own_update)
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
