"""Resolve pull request routing and its durable clocks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
import sys
from typing import Any

from classification_policy import normalize_discussion_action
from copilot_review import (
    COPILOT_REVIEW_WAIT,
    copilot_review_cycle_active,
    copilot_review_outstanding,
    copilot_review_unreported,
    set_copilot_review_request_needed,
)
from dashboard_contracts import DashboardFacts, DashboardRoute, HandoffTarget
from utils import (
    GATE_HOLD_LIMIT,
    format_ts,
    parse_ts,
    required_checks_settled,
    required_checks_unreported,
    utc_now,
)


@dataclass(frozen=True)
class RoutingInput:
    facts: DashboardFacts
    pending_actions: Mapping[str, Any]
    previous_route: DashboardRoute | None
    previous_facts: DashboardFacts
    required_approvals: int
    require_clean_copilot_review: bool
    pending_human_reviewer_logins: frozenset[str]
    pending_review_requested_at: Mapping[str, str] = field(default_factory=dict)
    now: datetime | None = None
    pre_handoff_review_enabled: bool = False
    automatic_review_started_at: str = ""


@dataclass(frozen=True)
class RoutingOutcome:
    route: DashboardRoute
    facts: DashboardFacts


_ROUTE_DISCUSSION_ACTIONS = {
    "author": {"author"},
    "approver": {"reviewer"},
    "maintainer": {"reviewer"},
}
_REVIEWER_ROUTES = ("approver", "maintainer")
_ROUTE_PROGRESSION = ("author", "approver", "maintainer")


def reviewer_handoff_active(facts: DashboardFacts) -> bool:
    """Return whether the reviewer handoff remains active."""
    return (
        facts.handoff.target is HandoffTarget.REVIEWERS
        and facts.handoff.active_on(facts.head_sha)
    )


def author_handoff_active(facts: DashboardFacts) -> bool:
    return (
        facts.handoff.target is HandoffTarget.AUTHOR
        and facts.author_can_act
        and facts.handoff.active_on(facts.head_sha)
    )


def _action_counts(
    pending_actions: Mapping[str, Any],
) -> dict[str, int]:
    counts = {"author": 0, "reviewer": 0, "none": 0, "unclear": 0}
    for entry in pending_actions.values():
        counts[normalize_discussion_action(entry.get("action") or "").value] += 1
    return counts


def _base_route(
    facts: DashboardFacts,
    pending_actions: Mapping[str, Any],
    required_approvals: int,
    *,
    manual_reviewer_handoff: bool,
) -> DashboardRoute:
    counts = _action_counts(pending_actions)
    is_maintenance_bot = facts.is_maintenance_bot
    approval_threshold = 1 if is_maintenance_bot else required_approvals
    if (
        not manual_reviewer_handoff
        and facts.author_can_act
        and ((facts.ci_failing_count or 0) > 0 or counts["author"])
    ):
        return DashboardRoute.AUTHOR
    if facts.approval_count >= approval_threshold:
        return DashboardRoute.MAINTAINER
    return DashboardRoute.APPROVER


def _route_progress(route: DashboardRoute) -> int:
    return (
        _ROUTE_PROGRESSION.index(route.value)
        if route.value in _ROUTE_PROGRESSION
        else 0
    )


def _set_gate_hold_clock(
    facts: DashboardFacts,
    previous_facts: DashboardFacts,
    route: DashboardRoute,
    *,
    unreported_gates: bool,
    would_hold: bool,
    now: datetime,
) -> DashboardFacts:
    head_sha = facts.head_sha
    carried = (
        previous_facts.route_held_since or ""
        if head_sha and head_sha == previous_facts.head_sha
        else ""
    )
    if not (
        unreported_gates
        and (carried or (route.value in _REVIEWER_ROUTES and would_hold))
    ):
        return facts.with_changes(route_held_since=None)
    return facts.with_changes(route_held_since=carried or format_ts(now))


def _hold_route_until_gates_settle(
    facts: DashboardFacts,
    route: DashboardRoute,
    previous_route: DashboardRoute | None,
    previous_facts: DashboardFacts,
    *,
    require_clean_copilot_review: bool,
    now: datetime,
    bypass_gates: bool,
) -> tuple[DashboardRoute, DashboardFacts]:
    effective_previous_route = previous_route or DashboardRoute.AUTHOR
    if effective_previous_route.value not in _ROUTE_PROGRESSION or (
        not facts.author_can_act
        and effective_previous_route is DashboardRoute.AUTHOR
    ):
        effective_previous_route = (
            DashboardRoute.APPROVER
            if not facts.author_can_act
            else DashboardRoute.AUTHOR
        )
    gates_enabled = not bypass_gates
    copilot_review_gate_enabled = require_clean_copilot_review and gates_enabled
    facts = facts.with_changes(
        copilot_review_outstanding=copilot_review_outstanding(
            facts,
            enabled=copilot_review_gate_enabled,
        ),
        copilot_review_unreported=copilot_review_unreported(
            facts,
            enabled=copilot_review_gate_enabled,
        ),
        required_checks_settled=required_checks_settled(facts),
    )
    checks_unreported = required_checks_unreported(facts)
    unreported_gates = gates_enabled and (
        checks_unreported or facts.copilot_review_unreported
    )
    would_hold = _route_progress(route) > _route_progress(effective_previous_route)
    facts = _set_gate_hold_clock(
        facts,
        previous_facts,
        route,
        unreported_gates=unreported_gates and facts.conflicts != "yes",
        would_hold=would_hold,
        now=now,
    )
    held_since = parse_ts(facts.route_held_since)
    held_for = now - held_since if held_since is not None else None
    ci_expired = checks_unreported and held_for is not None and held_for >= GATE_HOLD_LIMIT
    copilot_expired = facts.copilot_review_unreported and held_for is not None and (
        facts.copilot_review_request_limit_reason == "timeout"
        or (not copilot_review_cycle_active(facts) and held_for >= COPILOT_REVIEW_WAIT)
    )
    gates_outstanding = gates_enabled and (
        (checks_unreported and not ci_expired)
        or (facts.copilot_review_outstanding and not copilot_expired)
    )
    held = would_hold and gates_outstanding
    facts = facts.with_changes(
        ci_gate_expired=ci_expired,
        copilot_gate_expired=copilot_expired,
        route_hold_expired=(ci_expired or copilot_expired) and not gates_outstanding,
        route_held_for_gates=held,
    )
    return (effective_previous_route if held else route), facts


def _oldest_pending_action_ts(
    pending_actions: Mapping[str, Any],
    actions: set[str],
) -> datetime | None:
    timestamps = [
        parse_ts(entry.get("since") or "")
        for entry in pending_actions.values()
        if normalize_discussion_action(entry.get("action") or "").value in actions
    ]
    timestamps = [timestamp for timestamp in timestamps if timestamp is not None]
    return min(timestamps) if timestamps else None


def _fallback_wait_ts(
    route: DashboardRoute,
    facts: DashboardFacts,
) -> tuple[datetime | None, str]:
    if route.value in _REVIEWER_ROUTES:
        return (
            parse_ts(facts.last_author_activity_at),
            "last_author_activity",
        )
    if route is DashboardRoute.AUTHOR:
        if facts.conflicts == "yes":
            return (
                parse_ts(facts.last_author_activity_at),
                "last_author_activity",
            )
        if (facts.ci_failing_count or 0) > 0:
            ci_failing_since = parse_ts(facts.ci_failing_since)
            if ci_failing_since is not None:
                return ci_failing_since, "ci_failure"
            return (
                parse_ts(facts.last_author_activity_at),
                "last_author_activity",
            )
        return (
            parse_ts(facts.last_approver_activity_at),
            "last_approver_activity",
        )
    return parse_ts(facts.last_activity_at), "last_activity"


def _add_wait_age_facts(
    facts: DashboardFacts,
    route: DashboardRoute,
    pending_actions: Mapping[str, Any],
    previous_route: DashboardRoute | None,
    previous_facts: DashboardFacts,
    now: datetime,
    pending_human_reviewer_logins: frozenset[str],
    pending_review_requested_at: Mapping[str, str],
) -> DashboardFacts:
    if route is DashboardRoute.AUTHOR and author_handoff_active(facts):
        handoff_ts = parse_ts(facts.handoff.since)
        if handoff_ts is not None:
            return facts.with_changes(
                waiting_since=format_ts(handoff_ts),
                waiting_age_basis="author_handoff",
            )
    handoff_ts = (
        parse_ts(facts.handoff.since)
        if route.value in _REVIEWER_ROUTES and reviewer_handoff_active(facts)
        else None
    )
    previous_wait_ts = parse_ts(previous_facts.waiting_since)
    request_times = [
        timestamp
        for login in pending_human_reviewer_logins
        if (timestamp := parse_ts(pending_review_requested_at.get(login))) is not None
    ]
    latest_request_ts = max(request_times, default=None)
    if handoff_ts is not None:
        wait_ts, basis = handoff_ts, "reviewer_handoff"
        if latest_request_ts is not None and latest_request_ts > wait_ts:
            wait_ts, basis = latest_request_ts, "review_rerequest"
        if (
            previous_route is not None
            and previous_route.value in _REVIEWER_ROUTES
            and previous_facts.waiting_age_basis == "review_rerequest"
            and parse_ts(previous_facts.handoff.since) == handoff_ts
            and previous_wait_ts is not None
            and previous_wait_ts > wait_ts
        ):
            wait_ts, basis = previous_wait_ts, "review_rerequest"
        return facts.with_changes(
            waiting_since=format_ts(wait_ts),
            waiting_age_basis=basis,
        )
    previous_pending_reviewers = {
        reviewer.login
        for reviewer in previous_facts.reviewers
        if reviewer.pending_review
    }
    if (
        route is DashboardRoute.APPROVER
        and previous_route is DashboardRoute.MAINTAINER
        and pending_human_reviewer_logins - previous_pending_reviewers
    ):
        return facts.with_changes(
            waiting_since=format_ts(latest_request_ts or now),
            waiting_age_basis="review_rerequest",
        )
    if facts.route_held_for_gates and previous_facts.waiting_since:
        return facts.with_changes(
            waiting_since=previous_facts.waiting_since,
            waiting_age_basis="gate_hold",
        )
    if (
        route.value in _REVIEWER_ROUTES
        and previous_facts.route_held_for_gates
        and previous_route is DashboardRoute.AUTHOR
    ):
        return facts.with_changes(
            waiting_since=format_ts(now),
            waiting_age_basis="gate_release",
        )
    if (
        route.value in _REVIEWER_ROUTES
        and previous_route is not None
        and previous_route.value in _REVIEWER_ROUTES
        and previous_facts.waiting_age_basis == "gate_release"
        and previous_facts.waiting_since
        and facts.head_sha
        and facts.head_sha == previous_facts.head_sha
    ):
        return facts.with_changes(
            waiting_since=previous_facts.waiting_since,
            waiting_age_basis="gate_release",
        )
    if (
        route.value in _REVIEWER_ROUTES
        and previous_route is not None
        and previous_route.value in _REVIEWER_ROUTES
        and previous_facts.waiting_age_basis == "review_rerequest"
        and previous_facts.waiting_since
        and pending_human_reviewer_logins & previous_pending_reviewers
    ):
        return facts.with_changes(
            waiting_since=previous_facts.waiting_since,
            waiting_age_basis="review_rerequest",
        )
    actions = _ROUTE_DISCUSSION_ACTIONS.get(route.value)
    wait_ts = (
        _oldest_pending_action_ts(pending_actions, actions) if actions else None
    )
    basis = "oldest_pending_thread" if wait_ts else ""
    fallback_ts, fallback_basis = _fallback_wait_ts(route, facts)
    if wait_ts is None or (
        fallback_basis == "ci_failure"
        and fallback_ts is not None
        and fallback_ts < wait_ts
    ):
        wait_ts, basis = fallback_ts, fallback_basis
    if wait_ts is None:
        wait_ts = parse_ts(facts.created_at)
        basis = "created"
    if (
        route.value in _REVIEWER_ROUTES
        and previous_route is not None
        and previous_route.value in _REVIEWER_ROUTES
        and previous_wait_ts is not None
        and wait_ts is not None
        and previous_wait_ts < wait_ts
    ):
        wait_ts = previous_wait_ts
        basis = previous_facts.waiting_age_basis
    return facts.with_changes(
        waiting_since=format_ts(wait_ts),
        waiting_age_basis=basis,
    )


def resolve_routing(routing_input: RoutingInput) -> RoutingOutcome:
    """Resolve the final route and return an enriched copy of the input facts."""
    facts = routing_input.facts
    now = routing_input.now or utc_now()
    manual_reviewer_handoff = reviewer_handoff_active(facts)
    route = (
        DashboardRoute.AUTHOR
        if author_handoff_active(facts)
        else _base_route(
            facts,
            routing_input.pending_actions,
            routing_input.required_approvals,
            manual_reviewer_handoff=manual_reviewer_handoff,
        )
    )
    copilot_review_request_enabled = (
        routing_input.require_clean_copilot_review and facts.conflicts != "yes"
    )
    facts = set_copilot_review_request_needed(
        facts,
        route.value,
        enabled=copilot_review_request_enabled,
    )
    route, facts = _hold_route_until_gates_settle(
        facts,
        route,
        routing_input.previous_route,
        routing_input.previous_facts,
        require_clean_copilot_review=routing_input.require_clean_copilot_review,
        bypass_gates=manual_reviewer_handoff,
        now=now,
    )
    if routing_input.pre_handoff_review_enabled:
        started = (
            routing_input.previous_facts.pre_handoff_review_since
            or routing_input.automatic_review_started_at
        )
        eligible = (
            not manual_reviewer_handoff
            and facts.author_can_act
            and route.value in _REVIEWER_ROUTES
            and facts.head_sha
            and facts.conflicts != "yes"
            and facts.required_checks_settled
            and not facts.ci_failing_count
            and (not facts.copilot_review_outstanding or facts.copilot_gate_expired)
        )
        started_at = parse_ts(started)
        if (eligible or started_at is not None) and (
            started_at is None or now - started_at < GATE_HOLD_LIMIT
        ):
            facts = facts.with_changes(
                pre_handoff_review_since=format_ts(started_at or now),
                pre_handoff_review_pending=bool(eligible),
            )
            if eligible:
                route = DashboardRoute.AUTHOR
                facts = facts.with_changes(route_held_for_gates=True)
        elif eligible:
            print(f"Dashboard review of {facts.head_sha} did not report before the hold expired", file=sys.stderr)
    facts = _add_wait_age_facts(
        facts,
        route,
        routing_input.pending_actions,
        routing_input.previous_route,
        routing_input.previous_facts,
        now,
        routing_input.pending_human_reviewer_logins,
        routing_input.pending_review_requested_at,
    )
    return RoutingOutcome(route=route, facts=facts)
