from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from datetime import timezone
from pathlib import Path
from typing import Any, cast

from copilot_review import confirm_copilot_request
from dashboard_contracts import (
    CopilotReviewCycle,
    CopilotReviewCycleUpdate,
    CopilotReviewLimit,
    CopilotReviewPhase,
    CopilotReviewRequester,
    DashboardCommandReply,
    DashboardFacts,
    DashboardRoute,
    DashboardState,
    DraftReviewIntent,
    EvaluationSuccess,
    ReviewerSummary,
    StoredDashboardResult,
    HandoffTarget,
    RoutingHandoff,
    freeze_json_object,
    thaw_json,
)
from github_cli import detect_repo, normalize_repo, repo_state_key
import state_branch
from utils import is_unattended_author_login, parse_ts
from telemetry import session as telemetry_session


DASHBOARD_MARKDOWN_FILE = "pull-request-dashboard.md"
BACKFILL_STATE_FILE = "backfill-state.json"
BACKFILL_PENDING_STATE_FILE = "backfill-quota-pending.json"
AUTHOR_NUDGE_STATE_FILE = "author-nudge-state.json"
STALE_POLICY_STATE_FILE = "stale-policy-state.json"
# Legacy request receipts used to seed the dispatch journal.
COPILOT_REVIEW_REQUEST_STATE_FILE = "copilot-review-request-state.json"
COPILOT_REVIEW_FALLBACK_STATE_FILE = "copilot-review-fallback-state.json"
COPILOT_REVIEW_DISPATCH_STATE_FILE = "copilot-review-dispatch-state.json"
STATUS_COMMENT_ROLLOUT_STATE_FILE = "status-comment-rollout-state.json"
DELIVERY_VERSIONS_FILE = "delivery-versions.json"
DELIVERY_STATE_FILE = "delivery-state.json"
FULL_PUBLISH_NEEDED_FILE = "full-publish-needed.json"
FULL_PUBLISH_DELIVERED_FILE = "full-publish-delivered.json"

# These monotonic versions jointly order delivery compatibility. Increment the
# relevant version whenever its stored shape, meaning, or delivered behavior
# changes. A worker lower in any component skips delivery; after claiming the
# current vector, ordinary state loaders may regenerate mismatched disposable
# caches. Every constant ending in _STATE_VERSION or _REVISION is included.
# dashboard-routing-state.json: accepted PR routing results and backfill readiness.
# Routing facts carry conditional before/after Copilot cycle updates.
# Routing facts record the base branch of a confirmed merge conflict.
# Draft review intents are tracked separately from routed PRs.
DASHBOARD_STATE_VERSION = 35
FIRST_APPROVER_AUTHORIZED_COMMAND_VERSION = 34
DASHBOARD_STATE_COMPATIBLE_VERSIONS = (20, 21, 23)
# Rendering of the repository-wide dashboard issue.
DASHBOARD_RENDER_REVISION = 5
# display-cache.json: disposable dashboard display facts.
DISPLAY_CACHE_STATE_VERSION = 1
# backfill-state.json: round-robin cursor used by full dashboard refreshes.
BACKFILL_STATE_VERSION = 4
# notification-state.json: pending and delivered Slack notification records.
NOTIFICATION_STATE_VERSION = 3
# author-nudge-state.json: waiting episodes and delivered author reminders.
AUTHOR_NUDGE_STATE_VERSION = 9
# stale-policy-state.json: author/reviewer/draft warnings and close receipts.
STALE_POLICY_STATE_VERSION = 11
# Delivery version for Copilot request intents in the accepted routing snapshot.
COPILOT_REVIEW_REQUEST_STATE_VERSION = 17
# copilot-review-dispatch-state.json: dispatch journal, with a shared delivery
# version key for both the journal and the legacy fallback state.
COPILOT_REVIEW_FALLBACK_STATE_VERSION = 12
# status-comment-rollout-state.json: target/completed renderer revisions and queue.
STATUS_COMMENT_ROLLOUT_STATE_VERSION = 3
# Status-comment rendering and delivery behavior. Hourly runs check all open
# PRs when the revision changes.
STATUS_COMMENT_REVISION = 28
PRE_HANDOFF_REVIEW_STATE_VERSION = 1
FULL_PUBLISH_STATE_VERSION = 1
INITIAL_BACKFILL_COMPLETE_KEY = "initial_backfill_complete"
_state_dir: Path | None = None
_accepted_state_dir: Path | None = None
_using_delivery_state = False


def set_state_dir(path: Path) -> None:
    global _accepted_state_dir, _state_dir, _using_delivery_state
    _state_dir = path
    _accepted_state_dir = path
    _using_delivery_state = False


def set_delivery_state_dirs(delivery_path: Path, accepted_path: Path) -> None:
    global _accepted_state_dir, _state_dir, _using_delivery_state
    _state_dir = delivery_path
    _accepted_state_dir = accepted_path
    _using_delivery_state = True


def state_dir() -> Path:
    if _state_dir is None:
        raise RuntimeError("state directory has not been initialized")
    return _state_dir


def accepted_state_dir() -> Path:
    if not _using_delivery_state:
        return state_dir()
    if _accepted_state_dir is None:
        raise RuntimeError("accepted state directory has not been initialized")
    return _accepted_state_dir


def using_delivery_state() -> bool:
    return _using_delivery_state


def dashboard_state_path() -> Path:
    return accepted_state_dir() / "dashboard-routing-state.json"


def notification_state_path() -> Path:
    return state_dir() / "notification-state.json"


def author_nudge_state_path() -> Path:
    return state_dir() / AUTHOR_NUDGE_STATE_FILE


def copilot_review_dispatch_state_path() -> Path:
    return state_dir() / COPILOT_REVIEW_DISPATCH_STATE_FILE


def backfill_state_path() -> Path:
    return state_dir() / BACKFILL_STATE_FILE


def status_comment_rollout_state_path() -> Path:
    return state_dir() / STATUS_COMMENT_ROLLOUT_STATE_FILE


def delivery_versions_path() -> Path:
    return state_dir() / DELIVERY_VERSIONS_FILE


def full_publish_needed_path() -> Path:
    return accepted_state_dir() / FULL_PUBLISH_NEEDED_FILE


def full_publish_delivered_path() -> Path:
    return state_dir() / FULL_PUBLISH_DELIVERED_FILE


def full_publish_generation(data: Any, source: str) -> int:
    if (
        not isinstance(data, dict)
        or data.get("version") != FULL_PUBLISH_STATE_VERSION
        or not isinstance(data.get("generation"), int)
        or isinstance(data["generation"], bool)
        or data["generation"] < 1
    ):
        raise RuntimeError(f"incompatible full publish state {source}")
    return data["generation"]


def read_full_publish_generation(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"unreadable full publish state {path}: {error}") from error
    return full_publish_generation(data, str(path))


def write_full_publish_generation(path: Path, generation: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": FULL_PUBLISH_STATE_VERSION, "generation": generation}
    path.write_text(
        json.dumps(data, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def mark_full_publish_needed() -> None:
    path = full_publish_needed_path()
    write_full_publish_generation(
        path,
        read_full_publish_generation(path) + 1,
    )


def record_full_publish_delivered(generation: int) -> None:
    if generation < 1:
        raise ValueError("full publish generation must be positive")
    path = full_publish_delivered_path()
    if generation > read_full_publish_generation(path):
        write_full_publish_generation(path, generation)


def dashboard_markdown_path() -> Path:
    return state_dir() / DASHBOARD_MARKDOWN_FILE


def empty_state() -> DashboardState:
    return DashboardState()


def initial_backfill_complete(state: DashboardState | None) -> bool:
    return bool(state and state.initial_backfill_complete)


def empty_backfill_state() -> dict[str, Any]:
    return {"version": BACKFILL_STATE_VERSION, "cursor": {}}


def empty_status_comment_rollout_state() -> dict[str, Any]:
    result = {
        "version": STATUS_COMMENT_ROLLOUT_STATE_VERSION,
        "target_revision": 0,
        "completed_revision": 0,
        "pending_pr_numbers": [],
        "draft_reconciliation_cursor": 0,
        "intent_revisions": {},
        "delivered_intent_revisions": {},
    }
    return result


def current_delivery_versions() -> dict[str, int]:
    return {
        name: value
        for name, value in globals().items()
        if name.endswith(("_STATE_VERSION", "_REVISION"))
    }


def load_state_file(
    path: Path,
    current_version: int,
    *,
    compatible_versions: tuple[int, ...] = (),
    preserve_version: bool = False,
) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(
            f"warning: ignoring unreadable state file {path}: {e!r}",
            file=sys.stderr,
        )
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") not in (current_version, *compatible_versions):
        print(
            f"state version changed; regenerating {path}",
            file=sys.stderr,
        )
        return None
    data = {k: v for k, v in data.items() if not str(k).startswith("_")}
    if not preserve_version:
        data["version"] = current_version
    return data


def save_state_file(path: Path, state: dict[str, Any], version: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stored = {k: v for k, v in state.items() if not k.startswith("_")}
    stored["version"] = version
    path.write_text(json.dumps(stored, sort_keys=True, indent=2), encoding="utf-8")


def load_backfill_state() -> dict[str, Any]:
    pending_path = state_dir() / BACKFILL_PENDING_STATE_FILE
    # Older calculation writers can replace backfill-state.json before delivery
    # fencing, but do not touch this checkpoint.
    if pending_path.exists():
        state = load_state_file(pending_path, BACKFILL_STATE_VERSION)
        pending = state.get("quota_pending_pr_numbers") if state is not None else None
        if not isinstance(pending, list) or not pending or any(
            type(number) is not int or number <= 0 for number in pending
        ):
            raise RuntimeError(f"unreadable pending backfill state {pending_path}")
    else:
        state = load_state_file(
            backfill_state_path(), BACKFILL_STATE_VERSION, compatible_versions=(3,),
        )
    if state is None:
        return empty_backfill_state()
    cursor = state.get("cursor")
    if not isinstance(cursor, dict):
        state["cursor"] = {}
    state.pop("prs", None)
    return state


def save_backfill_state(state: dict[str, Any]) -> None:
    stored = {k: v for k, v in state.items() if k != "prs"}
    stored.setdefault("cursor", {})
    save_state_file(backfill_state_path(), stored, BACKFILL_STATE_VERSION)
    pending_path = state_dir() / BACKFILL_PENDING_STATE_FILE
    if isinstance(stored.get("quota_pending_pr_numbers"), list) and stored["quota_pending_pr_numbers"]:
        save_state_file(pending_path, stored, BACKFILL_STATE_VERSION)
    else:
        pending_path.unlink(missing_ok=True)


def load_status_comment_rollout_state_file(path: Path) -> dict[str, Any]:
    state = load_state_file(
        path,
        STATUS_COMMENT_ROLLOUT_STATE_VERSION,
        compatible_versions=(1, 2),
    )
    if state is None:
        return empty_status_comment_rollout_state()
    pending = state.get("pending_pr_numbers")
    try:
        target_revision = max(int(state.get("target_revision") or 0), 0)
        completed_revision = max(int(state.get("completed_revision") or 0), 0)
        draft_reconciliation_cursor = max(
            int(state.get("draft_reconciliation_cursor") or 0),
            0,
        )
    except (TypeError, ValueError):
        return empty_status_comment_rollout_state()
    intent_revisions = state.get("intent_revisions")
    delivered_intent_revisions = state.get("delivered_intent_revisions")
    result = {
        "version": STATUS_COMMENT_ROLLOUT_STATE_VERSION,
        "target_revision": target_revision,
        "completed_revision": completed_revision,
        "draft_reconciliation_cursor": draft_reconciliation_cursor,
        "pending_pr_numbers": (
            [
                number
                for number in pending
                if isinstance(number, int) and not isinstance(number, bool) and number > 0
            ]
            if isinstance(pending, list)
            else []
        ),
    }
    if isinstance(intent_revisions, dict) and intent_revisions:
        result["intent_revisions"] = {
            str(number): revision
            for number, revision in intent_revisions.items()
            if str(number).isdigit()
            and int(number) > 0
            and isinstance(revision, str)
            and revision
        }
    if isinstance(delivered_intent_revisions, dict) and delivered_intent_revisions:
        result["delivered_intent_revisions"] = {
            str(number): revision
            for number, revision in delivered_intent_revisions.items()
            if str(number).isdigit()
            and int(number) > 0
            and isinstance(revision, str)
            and revision
        }
    return result


def load_status_comment_rollout_state() -> dict[str, Any]:
    state = load_status_comment_rollout_state_file(status_comment_rollout_state_path())
    if not using_delivery_state():
        return state
    intent = load_status_comment_rollout_state_file(
        accepted_state_dir() / STATUS_COMMENT_ROLLOUT_STATE_FILE
    )
    desired = dict(intent.get("intent_revisions") or {})
    for number in intent["pending_pr_numbers"]:
        desired.setdefault(str(number), "legacy")
    delivered = dict(state.get("delivered_intent_revisions") or {})
    pending = list(dict.fromkeys(state["pending_pr_numbers"]))
    pending.extend(
        int(number)
        for number, revision in desired.items()
        if delivered.get(number) != revision and int(number) not in pending
    )
    state["pending_pr_numbers"] = pending
    state["_accepted_intent_revisions"] = desired
    return state


def save_status_comment_rollout_state(state: dict[str, Any]) -> None:
    if using_delivery_state():
        stored = {
            "target_revision": int(state.get("target_revision") or 0),
            "completed_revision": int(state.get("completed_revision") or 0),
            "draft_reconciliation_cursor": int(
                state.get("draft_reconciliation_cursor") or 0
            ),
            "pending_pr_numbers": list(
                dict.fromkeys(state.get("pending_pr_numbers") or [])
            ),
            "delivered_intent_revisions": dict(
                state.get("delivered_intent_revisions") or {}
            ),
        }
    else:
        stored = {
            "target_revision": int(state.get("target_revision") or 0),
            "completed_revision": int(state.get("completed_revision") or 0),
            "draft_reconciliation_cursor": int(
                state.get("draft_reconciliation_cursor") or 0
            ),
            "pending_pr_numbers": list(
                dict.fromkeys(state.get("pending_pr_numbers") or [])
            ),
            "intent_revisions": dict(state.get("intent_revisions") or {}),
        }
    save_state_file(
        status_comment_rollout_state_path(),
        stored,
        STATUS_COMMENT_ROLLOUT_STATE_VERSION,
    )


def load_delivery_versions() -> dict[str, int] | None:
    path = delivery_versions_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"warning: unreadable delivery versions {path}: {e!r}", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        return None
    if any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in data.values()
    ):
        return None
    return data


def save_delivery_versions(versions: dict[str, int]) -> None:
    path = delivery_versions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(versions, sort_keys=True, indent=2),
        encoding="utf-8",
    )


def claim_delivery_versions() -> bool:
    active_versions = load_delivery_versions()
    if active_versions is None:
        print("delivery versions are unreadable; skipping delivery", file=sys.stderr)
        return False
    current_versions = current_delivery_versions()
    if active_versions.keys() - current_versions.keys():
        return False
    if any(
        active_versions.get(name, 0) > version
        for name, version in current_versions.items()
    ):
        return False
    if active_versions != current_versions:
        save_delivery_versions(current_versions)
    return True


def status_comment_intent_revision(result: StoredDashboardResult | None) -> str:
    payload = {
        "renderer_revision": STATUS_COMMENT_REVISION,
        "result": encode_stored_result(result) if result is not None else None,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def enqueue_status_comment_update(
    pr_number: int,
    result: StoredDashboardResult | None = None,
) -> None:
    state = load_status_comment_rollout_state()
    pending = state["pending_pr_numbers"]
    if pr_number not in pending:
        pending.append(pr_number)
    state.setdefault("intent_revisions", {})[str(pr_number)] = (
        status_comment_intent_revision(result)
    )
    save_status_comment_rollout_state(state)


_MISSING = object()


def _string(value: Any, field_name: str, default: str = "") -> str:
    if value is _MISSING:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    return value


def _boolean(value: Any, field_name: str, default: bool = False) -> bool:
    if value is _MISSING:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _integer(value: Any, field_name: str, default: int = 0) -> int:
    if value is _MISSING:
        return default
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer")
    return value


def _optional_integer(value: Any, field_name: str) -> int | None:
    return None if value is None else _integer(value, field_name)


def _optional_string(value: Any, field_name: str) -> str | None:
    return None if value is None else _string(value, field_name)


def _string_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if value is _MISSING:
        return ()
    if not isinstance(value, list) or any(
        not isinstance(item, str)
        for item in value
    ):
        raise ValueError(f"{field_name} must be an array of strings")
    return tuple(value)


def _decode_reviewer(value: Any) -> ReviewerSummary:
    if not isinstance(value, dict):
        raise ValueError("facts.reviewers entries must be objects")
    return ReviewerSummary(
        login=_string(value.get("login", _MISSING), "facts.reviewers.login"),
        approved=_boolean(
            value.get("approved", _MISSING),
            "facts.reviewers.approved",
        ),
        approved_non_team=_boolean(
            value.get("approved_non_team", _MISSING),
            "facts.reviewers.approved_non_team",
        ),
        pending_review=_boolean(
            value.get("pending_review", _MISSING),
            "facts.reviewers.pending_review",
        ),
        changes_requested=_boolean(
            value.get("changes_requested", _MISSING),
            "facts.reviewers.changes_requested",
        ),
        open_thread=_boolean(
            value.get("open_thread", _MISSING),
            "facts.reviewers.open_thread",
        ),
        unresolved_thread=_boolean(
            value.get("unresolved_thread", _MISSING),
            "facts.reviewers.unresolved_thread",
        ),
        top_level_feedback=_boolean(
            value.get("top_level_feedback", _MISSING),
            "facts.reviewers.top_level_feedback",
        ),
    )


def _encode_reviewer(reviewer: ReviewerSummary) -> dict[str, Any]:
    return {
        "login": reviewer.login,
        "approved": reviewer.approved,
        "approved_non_team": reviewer.approved_non_team,
        "pending_review": reviewer.pending_review,
        "changes_requested": reviewer.changes_requested,
        "open_thread": reviewer.open_thread,
        "unresolved_thread": reviewer.unresolved_thread,
        "top_level_feedback": reviewer.top_level_feedback,
    }


def _decode_command_reply(value: Any) -> DashboardCommandReply:
    if not isinstance(value, dict):
        raise ValueError("facts.dashboard_command_replies entries must be objects")
    route_value = value.get("route")
    route = (
        DashboardRoute(_string(route_value, "facts.dashboard_command_replies.route"))
        if route_value is not None
        else None
    )
    return DashboardCommandReply(
        comment_id=_integer(
            value.get("comment_id", _MISSING),
            "facts.dashboard_command_replies.comment_id",
        ),
        kind=_string(
            value.get("kind", _MISSING),
            "facts.dashboard_command_replies.kind",
        ),
        user=_string(
            value.get("user", _MISSING),
            "facts.dashboard_command_replies.user",
        ),
        subcommand=_string(
            value.get("subcommand", _MISSING),
            "facts.dashboard_command_replies.subcommand",
        ),
        head_sha=_string(
            value.get("head_sha", _MISSING),
            "facts.dashboard_command_replies.head_sha",
        ),
        route=route,
        held_gates=_string(
            value.get("held_gates", _MISSING),
            "facts.dashboard_command_replies.held_gates",
        ),
        since=_string(
            value.get("since", _MISSING),
            "facts.dashboard_command_replies.since",
        ),
        top_level_feedback_cutoff=_string(
            value.get("top_level_feedback_cutoff", _MISSING),
            "facts.dashboard_command_replies.top_level_feedback_cutoff",
        ),
        persistent_handoff=_boolean(
            value.get("persistent_handoff", _MISSING),
            "facts.dashboard_command_replies.persistent_handoff",
        ),
    )


def _encode_command_reply(reply: DashboardCommandReply) -> dict[str, Any]:
    if reply.kind in ("routed", "cleared_by_feedback"):
        stored: dict[str, Any] = {
            "comment_id": reply.comment_id,
            "kind": reply.kind,
            "head_sha": reply.head_sha,
            "user": reply.user,
        }
        if reply.since:
            stored["since"] = reply.since
        if reply.top_level_feedback_cutoff:
            stored["top_level_feedback_cutoff"] = (
                reply.top_level_feedback_cutoff
            )
        if reply.persistent_handoff:
            stored["persistent_handoff"] = True
        if reply.kind == "routed":
            # DashboardCommandReply refuses a routed reply without a route.
            stored["route"] = reply.route.value
            stored["held_gates"] = reply.held_gates
            if reply.subcommand:
                stored["subcommand"] = reply.subcommand
        return stored
    return {
        "comment_id": reply.comment_id,
        "kind": reply.kind,
        "user": reply.user,
        "subcommand": reply.subcommand,
    }


def _copilot_review_limit(value: Any) -> CopilotReviewLimit:
    reason = _string(value, "facts.copilot_review_request_limit_reason")
    if reason not in ("", "quota", "errors", "requests", "timeout"):
        raise ValueError("invalid Copilot review request limit")
    return cast(CopilotReviewLimit, reason)


def _decode_handoff(value: Any) -> RoutingHandoff:
    if not isinstance(value, dict):
        raise ValueError("handoff must be an object")
    return RoutingHandoff(
        command_id=_integer(value.get("command_id", _MISSING), "handoff.command_id"),
        head_sha=_string(value.get("head_sha", _MISSING), "handoff.head_sha"),
        since=_string(value.get("since", _MISSING), "handoff.since"),
        target=HandoffTarget(value.get("target", HandoffTarget.REVIEWERS.value)),
        released=_boolean(value.get("released", _MISSING), "handoff.released"),
        persistent=_boolean(value.get("persistent", _MISSING), "handoff.persistent"),
    )


def _encode_handoff(handoff: RoutingHandoff) -> dict[str, Any]:
    return {
        "command_id": handoff.command_id,
        "head_sha": handoff.head_sha,
        "since": handoff.since,
        "target": handoff.target.value,
        "released": handoff.released,
        "persistent": handoff.persistent,
    }


def _decode_facts_handoff(value: dict[str, Any]) -> RoutingHandoff:
    if "handoff" in value:
        return _decode_handoff(value["handoff"])
    return RoutingHandoff(
        command_id=(
            _integer(value.get("dashboard_override_bound_command_id", _MISSING),
                     "facts.dashboard_override_bound_command_id")
            or _integer(value.get("dashboard_override_command_id", _MISSING),
                        "facts.dashboard_override_command_id")
        ),
        head_sha=_string(value.get("dashboard_override_head_sha", _MISSING),
                         "facts.dashboard_override_head_sha"),
        since=_string(value.get("dashboard_override_since", _MISSING),
                      "facts.dashboard_override_since"),
        released=_boolean(
            value.get("dashboard_override_cleared_by_feedback", _MISSING),
            "facts.dashboard_override_cleared_by_feedback",
        ),
        persistent=_boolean(
            value.get("dashboard_override_persistent", _MISSING),
            "facts.dashboard_override_persistent",
        ),
    )


def decode_dashboard_facts(value: Any) -> DashboardFacts:
    if not isinstance(value, dict):
        raise ValueError("dashboard result facts must be an object")
    raw_replies = value.get("dashboard_command_replies", _MISSING)
    if raw_replies is _MISSING:
        raw_replies = []
    if not isinstance(raw_replies, list):
        raise ValueError("facts.dashboard_command_replies must be an array")
    raw_reviewers = value.get("reviewers", _MISSING)
    if raw_reviewers is _MISSING:
        raw_reviewers = []
    if not isinstance(raw_reviewers, list):
        raise ValueError("facts.reviewers must be an array")
    raw_cycle_update = value.get("copilot_review_cycle_update")
    author = _string(value.get("author", _MISSING), "facts.author")
    return DashboardFacts(
        author=author,
        assignees=_string_tuple(
            value.get("assignees", _MISSING),
            "facts.assignees",
        ),
        head_sha=_string(value.get("head_sha", _MISSING), "facts.head_sha"),
        routing_input_fingerprint=_string(
            value.get("routing_input_fingerprint", _MISSING),
            "facts.routing_input_fingerprint",
        ),
        copilot_request_fingerprint=_string(
            value.get("copilot_request_fingerprint", _MISSING),
            "facts.copilot_request_fingerprint",
        ),
        dashboard_override_command_id=_integer(
            value.get("dashboard_override_command_id", _MISSING),
            "facts.dashboard_override_command_id",
        ),
        dashboard_override_command_user=_string(
            value.get("dashboard_override_command_user", _MISSING),
            "facts.dashboard_override_command_user",
        ),
        handoff=_decode_facts_handoff(value),
        dashboard_top_level_feedback_cutoff=_string(
            value.get("dashboard_top_level_feedback_cutoff", _MISSING),
            "facts.dashboard_top_level_feedback_cutoff",
        ),
        dashboard_command_replies=tuple(
            _decode_command_reply(reply)
            for reply in raw_replies
        ),
        copilot_review_requested=_boolean(
            value.get("copilot_review_requested", _MISSING),
            "facts.copilot_review_requested",
        ),
        copilot_review_quota_exhausted=_boolean(
            value.get("copilot_review_quota_exhausted", _MISSING),
            "facts.copilot_review_quota_exhausted",
        ),
        copilot_review_fallback_available=_boolean(
            value.get("copilot_review_fallback_available", _MISSING),
            "facts.copilot_review_fallback_available",
        ),
        copilot_review_request_in_flight=_boolean(
            value.get("copilot_review_request_in_flight", _MISSING),
            "facts.copilot_review_request_in_flight",
        ),
        copilot_review_request_limit_reason=_copilot_review_limit(
            value.get("copilot_review_request_limit_reason", _MISSING),
        ),
        copilot_review_cycle_update=(
            _decode_copilot_review_cycle_update(raw_cycle_update)
            if raw_cycle_update is not None else None
        ),
        copilot_review_error_count=_integer(
            value.get("copilot_review_error_count", _MISSING),
            "facts.copilot_review_error_count",
        ),
        copilot_review_exists=_boolean(
            value.get("copilot_review_exists", _MISSING),
            "facts.copilot_review_exists",
        ),
        copilot_review_stale=_boolean(
            value.get("copilot_review_stale", _MISSING),
            "facts.copilot_review_stale",
        ),
        copilot_review_needed=_boolean(
            value.get("copilot_review_needed", _MISSING),
            "facts.copilot_review_needed",
        ),
        is_maintenance_bot=_boolean(
            value.get("is_maintenance_bot", _MISSING),
            "facts.is_maintenance_bot",
        ),
        author_can_act=_boolean(
            value.get("author_can_act", _MISSING),
            "facts.author_can_act",
            not is_unattended_author_login(author),
        ),
        is_draft=_boolean(
            value.get("is_draft", _MISSING),
            "facts.is_draft",
        ),
        approval_count=_integer(
            value.get("approval_count", _MISSING),
            "facts.approval_count",
        ),
        conflicts=_string(
            value.get("conflicts", _MISSING),
            "facts.conflicts",
            "unknown",
        ),
        conflict_base_branch=_string(
            value.get("conflict_base_branch", _MISSING),
            "facts.conflict_base_branch",
        ),
        created_at=_string(
            value.get("created_at", _MISSING),
            "facts.created_at",
        ),
        last_activity_at=_string(
            value.get("last_activity_at", _MISSING),
            "facts.last_activity_at",
        ),
        last_author_activity_at=_string(
            value.get("last_author_activity_at", _MISSING),
            "facts.last_author_activity_at",
        ),
        last_approver_activity_at=_string(
            value.get("last_approver_activity_at", _MISSING),
            "facts.last_approver_activity_at",
        ),
        last_new_activity_at=_string(
            value.get("last_new_activity_at", _MISSING),
            "facts.last_new_activity_at",
            "",
        ),
        ci_failing_count=_optional_integer(
            value.get("ci_failing_count"),
            "facts.ci_failing_count",
        ),
        ci_failing_since=_optional_string(
            value.get("ci_failing_since"),
            "facts.ci_failing_since",
        ),
        ci_maintainer_action_required_count=_optional_integer(
            value.get("ci_maintainer_action_required_count"),
            "facts.ci_maintainer_action_required_count",
        ),
        ci_pending_count=_optional_integer(
            value.get("ci_pending_count"),
            "facts.ci_pending_count",
        ),
        non_blocking_check_failures=_string_tuple(
            value.get("non_blocking_check_failures", _MISSING),
            "facts.non_blocking_check_failures",
        ),
        copilot_review_outstanding=_boolean(
            value.get("copilot_review_outstanding", _MISSING),
            "facts.copilot_review_outstanding",
        ),
        copilot_review_unreported=_boolean(
            value.get("copilot_review_unreported", _MISSING),
            "facts.copilot_review_unreported",
        ),
        copilot_review_request_needed=_boolean(
            value.get("copilot_review_request_needed", _MISSING),
            "facts.copilot_review_request_needed",
        ),
        required_checks_settled=_boolean(
            value.get("required_checks_settled", _MISSING),
            "facts.required_checks_settled",
        ),
        route_held_since=_optional_string(
            value.get("route_held_since"),
            "facts.route_held_since",
        ),
        ci_gate_expired=_boolean(value.get("ci_gate_expired", _MISSING), "facts.ci_gate_expired"),
        copilot_gate_expired=_boolean(
            value.get("copilot_gate_expired", _MISSING), "facts.copilot_gate_expired",
        ),
        route_hold_expired=_boolean(
            value.get("route_hold_expired", _MISSING),
            "facts.route_hold_expired",
        ),
        route_held_for_gates=_boolean(
            value.get("route_held_for_gates", _MISSING),
            "facts.route_held_for_gates",
        ),
        pre_handoff_review_since=_string(
            value.get("pre_handoff_review_since", _MISSING), "facts.pre_handoff_review_since"
        ),
        pre_handoff_review_pending=_boolean(
            value.get("pre_handoff_review_pending", _MISSING), "facts.pre_handoff_review_pending"
        ),
        manual_review_commands=_string_tuple(
            value.get("manual_review_commands", _MISSING), "facts.manual_review_commands"
        ),
        waiting_since=_string(
            value.get("waiting_since", _MISSING),
            "facts.waiting_since",
        ),
        waiting_age_basis=_string(
            value.get("waiting_age_basis", _MISSING),
            "facts.waiting_age_basis",
        ),
        author_nudge_episode_id=_optional_string(
            value.get("author_nudge_episode_id"),
            "facts.author_nudge_episode_id",
        ),
        author_action_review_thread_urls=_string_tuple(
            value.get("author_action_review_thread_urls", _MISSING),
            "facts.author_action_review_thread_urls",
        ),
        author_action_top_level_feedback_urls=_string_tuple(
            value.get("author_action_top_level_feedback_urls", _MISSING),
            "facts.author_action_top_level_feedback_urls",
        ),
        reviewers=tuple(_decode_reviewer(reviewer) for reviewer in raw_reviewers),
    )


def encode_dashboard_facts(facts: DashboardFacts) -> dict[str, Any]:
    stored: dict[str, Any] = {
        "author": facts.author,
        "assignees": list(facts.assignees),
        "head_sha": facts.head_sha,
        "routing_input_fingerprint": facts.routing_input_fingerprint,
        "copilot_request_fingerprint": facts.copilot_request_fingerprint,
        "dashboard_override_command_id": facts.dashboard_override_command_id,
        "dashboard_override_command_user": facts.dashboard_override_command_user,
        "dashboard_command_replies": [
            _encode_command_reply(reply)
            for reply in facts.dashboard_command_replies
        ],
        "copilot_review_requested": facts.copilot_review_requested,
        "copilot_review_exists": facts.copilot_review_exists,
        "copilot_review_stale": facts.copilot_review_stale,
        "copilot_review_needed": facts.copilot_review_needed,
        "is_maintenance_bot": facts.is_maintenance_bot,
        "author_can_act": facts.author_can_act,
        "is_draft": facts.is_draft,
        "approval_count": facts.approval_count,
        "conflicts": facts.conflicts,
        "created_at": facts.created_at,
        "last_activity_at": facts.last_activity_at,
        "last_author_activity_at": facts.last_author_activity_at,
        "last_approver_activity_at": facts.last_approver_activity_at,
        "last_new_activity_at": facts.last_new_activity_at,
        "copilot_review_outstanding": facts.copilot_review_outstanding,
        "copilot_review_unreported": facts.copilot_review_unreported,
        "copilot_review_request_needed": facts.copilot_review_request_needed,
        "required_checks_settled": facts.required_checks_settled,
        "ci_gate_expired": facts.ci_gate_expired,
        "copilot_gate_expired": facts.copilot_gate_expired,
        "route_hold_expired": facts.route_hold_expired,
        "route_held_for_gates": facts.route_held_for_gates,
        "pre_handoff_review_since": facts.pre_handoff_review_since,
        "pre_handoff_review_pending": facts.pre_handoff_review_pending,
        "manual_review_commands": list(facts.manual_review_commands),
        "waiting_since": facts.waiting_since,
        "waiting_age_basis": facts.waiting_age_basis,
        "author_action_review_thread_urls": list(
            facts.author_action_review_thread_urls
        ),
        "author_action_top_level_feedback_urls": list(
            facts.author_action_top_level_feedback_urls
        ),
        "reviewers": [
            _encode_reviewer(reviewer)
            for reviewer in facts.reviewers
        ],
    }
    if facts.copilot_review_quota_exhausted:
        stored["copilot_review_quota_exhausted"] = True
    if facts.copilot_review_fallback_available:
        stored["copilot_review_fallback_available"] = True
    if facts.copilot_review_request_in_flight:
        stored["copilot_review_request_in_flight"] = True
    if facts.copilot_review_request_limit_reason:
        stored["copilot_review_request_limit_reason"] = facts.copilot_review_request_limit_reason
    if facts.copilot_review_cycle_update is not None:
        stored["copilot_review_cycle_update"] = _encode_copilot_review_cycle_update(
            facts.copilot_review_cycle_update,
        )
    if facts.copilot_review_error_count:
        stored["copilot_review_error_count"] = facts.copilot_review_error_count
    if facts.handoff != RoutingHandoff():
        stored["handoff"] = _encode_handoff(facts.handoff)
    if facts.dashboard_top_level_feedback_cutoff:
        stored["dashboard_top_level_feedback_cutoff"] = (
            facts.dashboard_top_level_feedback_cutoff
        )
    if facts.conflict_base_branch:
        stored["conflict_base_branch"] = facts.conflict_base_branch
    if facts.ci_failing_count is not None:
        stored["ci_failing_count"] = facts.ci_failing_count
    if facts.ci_failing_since is not None:
        stored["ci_failing_since"] = facts.ci_failing_since
    if facts.ci_maintainer_action_required_count is not None:
        stored["ci_maintainer_action_required_count"] = (
            facts.ci_maintainer_action_required_count
        )
    if facts.ci_pending_count is not None:
        stored["ci_pending_count"] = facts.ci_pending_count
    if facts.non_blocking_check_failures:
        stored["non_blocking_check_failures"] = list(
            facts.non_blocking_check_failures
        )
    if facts.route_held_since is not None:
        stored["route_held_since"] = facts.route_held_since
    if facts.author_nudge_episode_id is not None:
        stored["author_nudge_episode_id"] = facts.author_nudge_episode_id
    return stored


def decode_stored_result(
    value: Any,
    *,
    pr_number_hint: int | None = None,
) -> StoredDashboardResult:
    if not isinstance(value, dict):
        raise ValueError("dashboard result must be an object")
    if _boolean(value.get("failed", _MISSING), "dashboard result failed"):
        raise ValueError("failed dashboard results cannot be stored")
    pr_number = _integer(
        value.get("pr_number", _MISSING),
        "dashboard result pr_number",
        pr_number_hint or 0,
    )
    if pr_number_hint is not None and pr_number != pr_number_hint:
        raise ValueError("dashboard result pr_number does not match its state key")
    route = DashboardRoute(
        _string(
            value.get("route", _MISSING),
            "dashboard result route",
            "unknown",
        )
    )
    history = value.get("top_level_history", _MISSING)
    if history is _MISSING:
        history = {}
    if not isinstance(history, dict):
        raise ValueError("dashboard result top_level_history must be an object")
    facts = decode_dashboard_facts(
        value["facts"] if "facts" in value else {}
    )
    if route is DashboardRoute.AUTHOR and not facts.author_can_act:
        raise ValueError("dashboard result author route requires an actionable author")
    return StoredDashboardResult(
        pr_number=pr_number,
        pr_url=_string(
            value.get("pr_url", _MISSING),
            "dashboard result pr_url",
        ),
        route=route,
        facts=facts,
        top_level_history=freeze_json_object(history),
    )


def encode_stored_result(result: StoredDashboardResult) -> dict[str, Any]:
    return {
        "pr_number": result.pr_number,
        "pr_url": result.pr_url,
        "failed": False,
        "route": result.route.value,
        "facts": encode_dashboard_facts(result.facts),
        "top_level_history": thaw_json(result.top_level_history),
    }


def decode_dashboard_state(value: Mapping[str, Any]) -> DashboardState:
    version = value.get("version")
    commands_authorized = (
        type(version) is int and FIRST_APPROVER_AUTHORIZED_COMMAND_VERSION <= version <= DASHBOARD_STATE_VERSION
    )
    raw_prs = value.get("prs")
    if not isinstance(raw_prs, dict):
        raw_prs = {}
    results: list[StoredDashboardResult] = []
    decoded_pr_numbers: set[int] = set()
    for key, raw_result in raw_prs.items():
        try:
            pr_number = int(key)
            if pr_number <= 0:
                raise ValueError("PR number must be positive")
            if key != str(pr_number):
                raise ValueError("PR number key must use canonical decimal form")
            if pr_number in decoded_pr_numbers:
                raise ValueError("duplicate normalized PR number")
            result = decode_stored_result(
                raw_result,
                pr_number_hint=pr_number,
            )
            if not commands_authorized and result.facts.manual_review_commands:
                result = replace(result, facts=result.facts.with_changes(manual_review_commands=()))
            results.append(result)
            decoded_pr_numbers.add(pr_number)
        except (TypeError, ValueError) as error:
            print(
                f"warning: ignoring malformed dashboard result {key!r}: {error}",
                file=sys.stderr,
            )
    raw_draft_pr_numbers = value.get("draft_pr_numbers")
    draft_pr_numbers = frozenset(
        number
        for number in (
            raw_draft_pr_numbers
            if isinstance(raw_draft_pr_numbers, list)
            else []
        )
        if isinstance(number, int)
        and not isinstance(number, bool)
        and number > 0
        and number not in decoded_pr_numbers
    )
    raw_clearances = value.get("draft_conflict_clearances", {})
    if not isinstance(raw_clearances, dict):
        print("warning: ignoring malformed draft conflict clearances", file=sys.stderr)
        raw_clearances = {}
    draft_conflict_clearances = {}
    for number in draft_pr_numbers:
        revisions = raw_clearances.get(str(number), {})
        if not isinstance(revisions, dict) or any(
            not isinstance(revision, str) or not revision
            for revision in revisions.values()
        ):
            print(
                f"warning: ignoring malformed draft conflict clearances for PR #{number}",
                file=sys.stderr,
            )
        elif revisions:
            draft_conflict_clearances[number] = revisions
    raw_intents = value.get("draft_review_intents", {})
    if not isinstance(raw_intents, dict):
        raise ValueError("draft review intents must be an object")
    draft_review_intents = {}
    for number in draft_pr_numbers:
        raw_intent = raw_intents.get(str(number))
        if raw_intent is None:
            continue
        if not isinstance(raw_intent, dict):
            raise ValueError(f"draft review intent for PR #{number} must be an object")
        draft_review_intents[number] = DraftReviewIntent(
            head_sha=_string(raw_intent.get("head_sha", _MISSING), "draft review head_sha"),
            routing_input_fingerprint=_string(
                raw_intent.get("routing_input_fingerprint", _MISSING), "draft review routing_input_fingerprint"
            ),
            commands=_string_tuple(raw_intent.get("commands", _MISSING), "draft review commands"),
        )
    return DashboardState(
        initial_backfill_complete=(
            value.get(INITIAL_BACKFILL_COMPLETE_KEY) is True
        ),
        results=tuple(results),
        draft_pr_numbers=draft_pr_numbers,
        draft_conflict_clearances=draft_conflict_clearances,
        reviewer_handoffs=frozenset(_reviewer_handoff_numbers(value)),
        draft_review_intents=draft_review_intents,
    )


def _reviewer_handoff_numbers(value: Mapping[str, Any]) -> list[int]:
    numbers = value.get("reviewer_handoffs", [])
    if not isinstance(numbers, list) or any(type(number) is not int or number <= 0 for number in numbers):
        raise ValueError("reviewer handoffs must be a list of positive PR numbers")
    return numbers


def encode_dashboard_state(state: DashboardState) -> dict[str, Any]:
    value = {
        "version": DASHBOARD_STATE_VERSION,
        INITIAL_BACKFILL_COMPLETE_KEY: state.initial_backfill_complete,
        "draft_pr_numbers": sorted(state.draft_pr_numbers),
        "reviewer_handoffs": sorted(state.reviewer_handoffs),
        "prs": {
            str(result.pr_number): encode_stored_result(result)
            for result in state.results
        },
    }
    if state.draft_conflict_clearances:
        value["draft_conflict_clearances"] = {
            str(number): dict(revisions)
            for number, revisions in state.draft_conflict_clearances.items()
        }
    if state.draft_review_intents:
        value["draft_review_intents"] = {
            str(number): {
                "head_sha": intent.head_sha,
                "routing_input_fingerprint": intent.routing_input_fingerprint,
                "commands": list(intent.commands),
            }
            for number, intent in state.draft_review_intents.items()
        }
    return value


def load_dashboard_state_cache() -> DashboardState | None:
    path = dashboard_state_path()
    if path.exists():
        state = load_state_file(
            path, DASHBOARD_STATE_VERSION, compatible_versions=(27, 28, 29, 30, 31, 32, 33, 34),
            preserve_version=True,
        )
    else:
        state = load_state_file(
            path.with_name("dashboard-state.json"),
            DASHBOARD_STATE_VERSION,
            compatible_versions=DASHBOARD_STATE_COMPATIBLE_VERSIONS,
            preserve_version=True,
        )
    if state is None:
        return None
    return decode_dashboard_state(state)


def load_accepted_dashboard_state(
    repo: str,
    state_branch_name: str,
    *,
    required: bool = False,
) -> DashboardState | None:
    with state_branch.accepted_state_dir(state_branch_name, required=required) as checkout_dir:
        if checkout_dir is None:
            return None
        set_state_dir(checkout_dir / repo_state_key(repo))
        return load_dashboard_state_cache()


def save_dashboard_state_cache(state: DashboardState) -> None:
    save_state_file(
        dashboard_state_path(),
        encode_dashboard_state(state),
        DASHBOARD_STATE_VERSION,
    )


def load_notification_state_file(path: Path) -> dict[str, Any] | None:
    state = load_state_file(path, NOTIFICATION_STATE_VERSION)
    if state is not None and not isinstance(state.get("prs"), dict):
        state["prs"] = {}
    return state


def _save_notification_state_file(state: dict[str, Any]) -> None:
    save_state_file(notification_state_path(), state, NOTIFICATION_STATE_VERSION)


def load_notifications() -> dict[str, Any] | None:
    state = load_notification_state_file(notification_state_path())
    if state is None:
        return None
    return state["prs"]


def save_notifications(notifications: dict[str, Any]) -> None:
    _save_notification_state_file({"prs": notifications})


def load_author_nudge_state_file(path: Path) -> dict[str, Any]:
    state = load_state_file(
        path,
        AUTHOR_NUDGE_STATE_VERSION,
        compatible_versions=(2, 3, 4, 5, 6, 7, 8),
    )
    if state is None or not isinstance(state.get("prs"), dict):
        return {}
    return state["prs"]


def union_merge_author_nudges(
    baseline_nudges: dict[str, Any],
    retry_snapshot_nudges: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(baseline_nudges)
    for key, retry_entry in retry_snapshot_nudges.items():
        nudged_at = (retry_entry or {}).get("nudged_at") or ""
        waiting_since = (retry_entry or {}).get("waiting_since") or ""
        baseline_entry = dict(baseline_nudges.get(key) or {})
        baseline_waiting_since = baseline_entry.get("waiting_since") or ""
        if nudged_at and waiting_since and waiting_since == baseline_waiting_since:
            merged[key] = {
                "waiting_since": waiting_since,
                "nudged_at": nudged_at,
            }
            completions = list(baseline_entry.get("completions") or [])
            if completions:
                merged[key]["completions"] = completions
            episode_id = (
                (retry_entry or {}).get("episode_id")
                or baseline_entry.get("episode_id")
                or ""
            )
            if episode_id:
                merged[key]["episode_id"] = episode_id
        elif nudged_at:
            episode_id = (
                (retry_entry or {}).get("episode_id")
                or f"legacy-nudge:{nudged_at}"
            )
            completions = list(baseline_entry.get("completions") or [])
            if not any(
                completion.get("episode_id") == episode_id
                for completion in completions
            ):
                completions.append({
                    "episode_id": episode_id,
                    "completed_at": nudged_at,
                    "kind": "routing_changed",
                })
            baseline_entry["completions"] = completions
            merged[key] = baseline_entry
        delivered_completion_ids = list(dict.fromkeys([
            *((baseline_nudges.get(key) or {}).get("delivered_completion_ids") or []),
            *((retry_entry or {}).get("delivered_completion_ids") or []),
        ]))
        if delivered_completion_ids:
            entry = dict(merged.get(key) or {})
            entry["delivered_completion_ids"] = delivered_completion_ids
            completions = [
                completion
                for completion in entry.get("completions") or []
                if completion.get("episode_id") not in delivered_completion_ids
            ]
            if completions:
                entry["completions"] = completions
            else:
                entry.pop("completions", None)
            merged[key] = entry
    return merged


def reconcile_author_nudges(
    intents: dict[str, Any],
    receipts: dict[str, Any],
) -> dict[str, Any]:
    reconciled: dict[str, Any] = {}
    for key in intents.keys() | receipts.keys():
        intent = dict(intents.get(key) or {})
        receipt = dict(receipts.get(key) or {})
        delivered_completion_ids = list(
            dict.fromkeys(receipt.get("delivered_completion_ids") or [])
        )
        pending_completions = {
            completion.get("episode_id"): completion
            for completion in receipt.get("completions") or []
            if isinstance(completion, dict)
            and completion.get("episode_id")
            and completion["episode_id"] not in delivered_completion_ids
        }
        for completion in intent.get("completions") or []:
            if not isinstance(completion, dict):
                continue
            episode_id = completion.get("episode_id") or ""
            if episode_id and episode_id not in delivered_completion_ids:
                pending_completions[episode_id] = completion

        entry = intent
        intent_episode = entry.get("episode_id") or ""
        receipt_episode = receipt.get("episode_id") or ""
        same_episode = bool(
            receipt.get("nudged_at")
            and (
                (intent_episode and intent_episode == receipt_episode)
                or (
                    entry.get("waiting_since")
                    and entry.get("waiting_since") == receipt.get("waiting_since")
                )
            )
        )
        if same_episode:
            entry["nudged_at"] = receipt["nudged_at"]
            entry.pop("pending_at", None)
            entry.pop("head_sha", None)
            entry.pop("routing_input_fingerprint", None)
        elif receipt.get("nudged_at"):
            completed_episode = (
                receipt_episode
                or f"legacy-nudge:{receipt['nudged_at']}"
            )
            if completed_episode not in delivered_completion_ids:
                pending_completions.setdefault(
                    completed_episode,
                    {
                        "episode_id": completed_episode,
                        "completed_at": receipt["nudged_at"],
                        "kind": "routing_changed",
                    },
                )
        if pending_completions:
            entry["completions"] = list(pending_completions.values())
        else:
            entry.pop("completions", None)
        if delivered_completion_ids:
            entry["delivered_completion_ids"] = delivered_completion_ids
        if entry:
            reconciled[key] = entry
    return reconciled


def load_author_nudges(retry_snapshot_path: Path | None = None) -> dict[str, Any]:
    nudges = load_author_nudge_state_file(author_nudge_state_path())
    if retry_snapshot_path and retry_snapshot_path.exists():
        nudges = union_merge_author_nudges(
            nudges,
            load_author_nudge_state_file(retry_snapshot_path),
        )
    if using_delivery_state():
        nudges = reconcile_author_nudges(
            load_author_nudge_state_file(
                accepted_state_dir() / AUTHOR_NUDGE_STATE_FILE
            ),
            nudges,
        )
    return nudges


def save_author_nudges(nudges: dict[str, Any]) -> None:
    save_state_file(
        author_nudge_state_path(),
        {"prs": nudges},
        AUTHOR_NUDGE_STATE_VERSION,
    )


def _decode_copilot_review_cycle(entry: Any) -> CopilotReviewCycle:
    if not isinstance(entry, dict):
        raise ValueError("invalid Copilot review cycle")
    head = entry.get("head_sha")
    requester = entry.get("requester")
    phase = entry.get("phase")
    count = entry.get("request_count")
    dispatch_id = entry.get("dispatch_id")
    started_at = entry.get("started_at")
    reserved_at = entry.get("reserved_at", "")
    sent_at = entry.get("sent_at")
    confirmed_at = entry.get("confirmed_at", "")
    ids = entry.get("baseline_review_ids")
    reason = entry.get("limit_reason")
    if (
        not isinstance(head, str)
        or requester not in ("app", "fallback")
        or phase not in ("ready", "sending", "accepted", "unknown", "complete", "limited")
        or type(count) is not int or count < 0
        or not isinstance(dispatch_id, str)
        or not isinstance(started_at, str) or not isinstance(reserved_at, str)
        or not isinstance(sent_at, str)
        or not isinstance(confirmed_at, str)
        or (bool(confirmed_at) and not (sent_at or reserved_at))
        or not isinstance(ids, list)
        or any(type(value) is not int or value <= 0 for value in ids)
        or reason not in ("", "quota", "errors", "requests", "timeout")
        or (phase == "limited") != bool(reason)
        or (count > 0 and not started_at)
        or (phase in ("sending", "accepted", "unknown") and (not dispatch_id or count < 1))
        or (phase == "accepted" and (not head or not sent_at))
        or (phase == "sending" and bool(sent_at))
    ):
        raise ValueError("invalid Copilot review cycle")
    for value in (started_at, reserved_at, sent_at, confirmed_at):
        if value:
            timestamp = parse_ts(value)
            if timestamp is None or timestamp.tzinfo is None:
                raise ValueError("invalid Copilot review cycle timestamp")
    return CopilotReviewCycle(
        head_sha=head,
        requester=cast(CopilotReviewRequester, requester),
        phase=cast(CopilotReviewPhase, phase),
        request_count=count,
        dispatch_id=dispatch_id,
        started_at=started_at,
        reserved_at=reserved_at,
        sent_at=sent_at,
        confirmed_at=confirmed_at,
        baseline_review_ids=tuple(ids),
        limit_reason=cast(CopilotReviewLimit, reason),
    )


def _encode_copilot_review_cycle(cycle: CopilotReviewCycle) -> dict[str, Any]:
    return {
        "head_sha": cycle.head_sha,
        "requester": cycle.requester,
        "phase": cycle.phase,
        "request_count": cycle.request_count,
        "dispatch_id": cycle.dispatch_id,
        "started_at": cycle.started_at,
        "reserved_at": cycle.reserved_at,
        "sent_at": cycle.sent_at,
        "confirmed_at": cycle.confirmed_at,
        "baseline_review_ids": list(cycle.baseline_review_ids),
        "limit_reason": cycle.limit_reason,
    }


def _decode_copilot_review_cycle_update(entry: Any) -> CopilotReviewCycleUpdate:
    if not isinstance(entry, dict) or "before" not in entry or "after" not in entry:
        raise ValueError("invalid Copilot review cycle update")
    return CopilotReviewCycleUpdate(
        before=_decode_copilot_review_cycle(entry["before"]) if entry["before"] is not None else None,
        after=_decode_copilot_review_cycle(entry["after"]) if entry["after"] is not None else None,
    )


def _encode_copilot_review_cycle_update(update: CopilotReviewCycleUpdate) -> dict[str, Any]:
    return {
        "before": _encode_copilot_review_cycle(update.before) if update.before is not None else None,
        "after": _encode_copilot_review_cycle(update.after) if update.after is not None else None,
    }


def _legacy_copilot_review_cycle(entry: Any, version: int) -> CopilotReviewCycle:
    if not isinstance(entry, dict) or not isinstance(entry.get("exhausted", False), bool):
        raise ValueError("invalid legacy Copilot review record")
    attempts = [entry] if version < 3 else entry.get("attempts")
    if not isinstance(attempts, list):
        raise ValueError("invalid legacy Copilot review attempts")
    timestamps = []
    for attempt in attempts:
        if not isinstance(attempt, dict):
            raise ValueError("invalid legacy Copilot review attempt")
        ids = attempt.get("quota_failure_ids")
        value = attempt.get("attempted_at")
        timestamp = parse_ts(value) if isinstance(value, str) else None
        if (
            not isinstance(ids, list)
            or any(type(review_id) is not int or review_id <= 0 for review_id in ids)
            or timestamp is None or timestamp.tzinfo is None
        ):
            raise ValueError("invalid legacy Copilot review attempt")
        timestamps.append(timestamp)
    if not timestamps:
        return CopilotReviewCycle("", requester="fallback")
    return CopilotReviewCycle(
        "", requester="fallback", phase="unknown", request_count=1,
        dispatch_id=f"legacy-{max(timestamps).astimezone(timezone.utc).isoformat()}",
        started_at=max(timestamps).isoformat(),
    )


def _read_copilot_review_records(
    path: Path, versions: Collection[int],
) -> tuple[int, dict[str, Any]] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data["version"] not in versions
        or not isinstance(data.get("prs"), dict)
    ):
        raise ValueError(f"incompatible Copilot review state: {path}")
    return data["version"], data["prs"]


def load_copilot_review_cycles_from(repo_dir: Path) -> dict[str, CopilotReviewCycle]:
    journal = _read_copilot_review_records(
        repo_dir / COPILOT_REVIEW_DISPATCH_STATE_FILE,
        (11, COPILOT_REVIEW_FALLBACK_STATE_VERSION),
    )
    if journal is not None:
        _, entries = journal
        return {key: _decode_copilot_review_cycle(entry) for key, entry in entries.items()}
    return _load_legacy_copilot_review_cycles(repo_dir)


def _load_legacy_copilot_review_cycles(repo_dir: Path) -> dict[str, CopilotReviewCycle]:
    fallback = _read_copilot_review_records(
        repo_dir / COPILOT_REVIEW_FALLBACK_STATE_FILE, range(1, 11),
    )
    cycles: dict[str, CopilotReviewCycle] = {}
    if fallback is not None:
        version, entries = fallback
        if version >= 4:
            return {key: _decode_copilot_review_cycle(entry) for key, entry in entries.items()}
        cycles = {
            key: _legacy_copilot_review_cycle(entry, version)
            for key, entry in entries.items()
        }
    receipts = _read_copilot_review_records(
        repo_dir / COPILOT_REVIEW_REQUEST_STATE_FILE, range(6, 13),
    )
    if receipts is None:
        return cycles
    version, entries = receipts
    if version == 12:
        # These receipts mirror the dispatch journal, not independent sends.
        return cycles
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            raise ValueError("invalid legacy Copilot review receipt")
        value = entry.get("requested_at")
        if value is None or value == "":
            continue
        timestamp = parse_ts(value) if isinstance(value, str) else None
        if timestamp is None or timestamp.tzinfo is None:
            raise ValueError("invalid legacy Copilot review receipt timestamp")
        prior = cycles.get(key)
        prior_time = parse_ts(prior.started_at) if prior else None
        if prior_time is None or timestamp > prior_time:
            cycles[key] = CopilotReviewCycle(
                "", requester=prior.requester if prior else "app",
                phase="unknown", request_count=1,
                dispatch_id=f"legacy-{timestamp.astimezone(timezone.utc).isoformat()}",
                started_at=timestamp.isoformat(),
            )
    return cycles


def load_copilot_review_cycles() -> dict[str, CopilotReviewCycle]:
    return load_copilot_review_cycles_from(state_dir())


def save_copilot_review_cycles(cycles: dict[str, CopilotReviewCycle]) -> None:
    save_state_file(
        copilot_review_dispatch_state_path(),
        {"prs": {
            key: _encode_copilot_review_cycle(cycle)
            for key, cycle in cycles.items()
        }},
        COPILOT_REVIEW_FALLBACK_STATE_VERSION,
    )


def apply_copilot_review_cycle_update(
    cycles: dict[str, CopilotReviewCycle],
    key: str,
    update: CopilotReviewCycleUpdate,
    *,
    owns_reservation: bool = False,
) -> bool:
    current = cycles.get(key)
    before, after = update.before, update.after
    # CAS replay can observe the already-applied after-state.
    if current == after:
        return True
    # The sender can still release an unsent or rejected reservation if only
    # the pending timestamp changed. The observation does not belong to the rollback.
    if (
        owns_reservation and before is not None and before.phase == "sending"
        and current is not None and current.confirmed_at
        and (after is None or after.dispatch_id != before.dispatch_id or after.phase not in ("accepted", "unknown"))
    ):
        before = replace(before, confirmed_at=current.confirmed_at)
    if current != before:
        # A sender and a pending observation can race from the same reservation.
        # Only the sender knows the actual send time and the outcome.
        if (
            before is None or before.phase != "sending" or before.confirmed_at
            or current is None or after is None
        ):
            return False
        observation, outcome = (current, after) if current.phase == "sending" else (after, current)
        if (
            outcome.phase not in ("accepted", "unknown") or not outcome.sent_at
            or outcome.dispatch_id != before.dispatch_id or outcome.head_sha != before.head_sha
        ):
            return False
        if outcome.confirmed_at:
            # Either writer can replay its original update after the merge.
            return current == outcome and after in (
                replace(outcome, confirmed_at=""),
                replace(before, confirmed_at=outcome.confirmed_at),
            )
        if (
            not observation.confirmed_at
            or observation != replace(before, confirmed_at=observation.confirmed_at)
        ):
            return False
        after = confirm_copilot_request(outcome, observation.confirmed_at)
        # A pre-send observation is stale, but must not prevent saving the sender's result.
        if not after.confirmed_at and current == outcome:
            return False
    if after is None:
        cycles.pop(key, None)
    else:
        cycles[key] = after
    return True


def record_copilot_review_cycle_observations() -> None:
    cycles = load_copilot_review_cycles()
    accepted = load_dashboard_state_cache()
    for result in (accepted.results if accepted is not None else ()):
        key = str(result.pr_number)
        facts = result.facts
        update = facts.copilot_review_cycle_update
        if update is None or update.after is None or not facts.head_sha:
            continue
        before, after = update.before, update.after
        if before is not None:
            if before.phase == "sending":
                # Only the sender records the RPC outcome. Observations can
                # confirm a reservation or expire its wait.
                confirmed = replace(before, confirmed_at=before.confirmed_at or after.confirmed_at)
                if after not in (confirmed, replace(confirmed, phase="limited", limit_reason="timeout")):
                    continue
            if before.head_sha != after.head_sha and after.phase != "complete":
                continue
            if after.phase == "ready" and before.started_at != after.started_at:
                if (
                    before.phase != "limited" or before.limit_reason != "quota"
                    or after != replace(
                        before, requester="fallback", phase="ready", limit_reason="",
                        started_at=after.started_at,
                    )
                ):
                    continue
        apply_copilot_review_cycle_update(cycles, key, update)
    save_copilot_review_cycles(cycles)


def union_merge_notifications(
    baseline_notifications: dict[str, Any], retry_snapshot_notifications: dict[str, Any]
) -> dict[str, Any]:
    """Union-merge `retry_snapshot_notifications` into `baseline_notifications`.

    For each PR, the entry with the newer `last_notified_at` wins.
    Used by the workflow's CAS retry loop: an earlier attempt's
    just-sent notification state is carried into the next attempt so
    the cadence gate sees those pings as already-notified after a
    reset to the remote tip.
    """
    merged_notifications = dict(baseline_notifications)
    for pr_key, retry_entry in retry_snapshot_notifications.items():
        base_entry = merged_notifications.get(pr_key)
        if base_entry is None:
            merged_notifications[pr_key] = retry_entry
            continue
        retry_ts = (retry_entry or {}).get("last_notified_at") or ""
        base_ts = base_entry.get("last_notified_at") or ""
        if retry_ts > base_ts:
            merged_notifications[pr_key] = retry_entry
    return merged_notifications


def stored_result(result: EvaluationSuccess) -> StoredDashboardResult:
    return StoredDashboardResult.from_evaluation(result)


def results_from_dashboard_state(
    state: DashboardState,
    open_pr_numbers: set[int],
) -> tuple[StoredDashboardResult, ...]:
    return state.results_for(open_pr_numbers)


def dashboard_state_from_results(
    results: Iterable[EvaluationSuccess | StoredDashboardResult],
) -> DashboardState:
    stored = tuple(
        result
        if isinstance(result, StoredDashboardResult)
        else stored_result(result)
        for result in results
    )
    return DashboardState(results=stored)


def update_dashboard_state_for_pr(
    state: DashboardState,
    number: int,
    result: EvaluationSuccess | None,
) -> DashboardState:
    return state.with_result(
        number,
        stored_result(result) if result is not None else None,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Read accepted PR dashboard state.")
    parser.add_argument("--repo", help="target repository name, e.g. opentelemetry-java-instrumentation")
    parser.add_argument("--state-branch", required=True, help="git branch used for workflow state")
    args = parser.parse_args()

    repo = normalize_repo(args.repo) if args.repo else detect_repo()
    dashboard_state = load_accepted_dashboard_state(repo, args.state_branch)
    print("true" if initial_backfill_complete(dashboard_state) else "false")
    return 0


if __name__ == "__main__":
    with telemetry_session(name="state.py"):
        sys.exit(main())
