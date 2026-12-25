from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from copilot_review import (
    copilot_quota_issue,
    copilot_review_error_count,
    copilot_review_in_flight,
    copilot_review_outstanding,
    copilot_review_unreported,
    copilot_review_status,
    is_copilot_error,
    is_copilot_quota_failure,
    refresh_copilot_review_cycle,
    set_copilot_review_request_needed,
    stale_request_reason,
)
from copilot_review_delivery import deliver_copilot_review_requests
from dashboard_contracts import CopilotReviewCycleUpdate, DashboardFacts, DashboardRoute
from dashboard_test_support import (
    actor,
    copilot_review_cycle,
    dashboard_facts,
    dashboard_state,
    review_request,
    review_source,
    stored_dashboard_result,
)
from github_cli import CopilotReviewRequestRejected, TransientGhError, request_copilot_review
from routing_decision import RoutingInput, resolve_routing
from state import (
    COPILOT_REVIEW_REQUEST_STATE_FILE,
    copilot_review_dispatch_state_path,
    dashboard_state_path,
    load_copilot_review_cycles,
    record_copilot_review_cycle_observations,
    save_copilot_review_cycles,
    save_dashboard_state_cache,
)
from routing_snapshot import build_routing_snapshot
from pull_request_source import normalize_pull_request_source
from utils import format_ts


NOW = datetime(2026, 7, 20, 2, tzinfo=timezone.utc)
QUOTA_FAILURE_BODY = (
    "Copilot was unable to review this pull request because the user who "
    "requested the review has reached their quota limit."
)
INSUFFICIENT_QUOTA_FAILURE_BODY = (
    "Copilot was unable to review this pull request because the user who "
    "requested the review has insufficient remaining quota."
)
INSUFFICIENT_QUOTA_FAILURE_WITH_GUIDANCE_BODY = (
    f"{INSUFFICIENT_QUOTA_FAILURE_BODY} "
    "Try requesting a review at a lower effort level."
)
ERROR_BODY = (
    "Copilot encountered an error and was unable to review this pull request. "
    "You can try again by re-requesting a review."
)


def routing_snapshot(raw: dict | None = None, **changes):
    if raw is None:
        raw = {
            "checks": [],
            "pr": {
                "id": "PR_node",
                "state": "OPEN",
                "isDraft": False,
                "headRefOid": "current-head",
            },
        }
    return replace(
        build_routing_snapshot(normalize_pull_request_source(raw)),
        **changes,
    )


class CopilotReviewStatusTest(unittest.TestCase):
    def test_current_review_is_reported_regardless_of_finding_count(self) -> None:
        for finding_count in (0, 1):
            with self.subTest(finding_count=finding_count):
                self.assertEqual(
                    (True, False),
                    copilot_review_status(
                        (review_source(
                            actor=actor("copilot"),
                            commit_id="current-head",
                            finding_count=finding_count,
                        ),),
                        "current-head",
                    ),
                )

    def test_error_count_requires_current_head_copilot_notices(self) -> None:
        failure = review_source(
            actor=actor("copilot-pull-request-reviewer[bot]"),
            commit_id="current-head",
            body=ERROR_BODY,
        )
        cases = (
            ("exact", failure, True),
            ("whitespace", replace(failure, body=f"\n{ERROR_BODY}\n"), True),
            ("human", replace(failure, actor=actor("reviewer")), False),
            ("quota", replace(failure, body=QUOTA_FAILURE_BODY), False),
            ("quoted", replace(failure, body=f"Handle this:\n> {ERROR_BODY}"), False),
        )
        for name, review, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(expected, is_copilot_error(review))
                self.assertEqual(
                    1 if expected else 0,
                    copilot_review_error_count((review,), "current-head"),
                )
                self.assertEqual(0, copilot_review_error_count((review,), "next-head"))
                self.assertEqual(0, copilot_review_error_count((review,), ""))

        self.assertEqual(
            2,
            copilot_review_error_count(
                (failure, replace(failure, database_id=4)),
                "current-head",
            ),
        )

    def test_error_notices_do_not_count_as_completed_reviews(self) -> None:
        failure = review_source(
            actor=actor("copilot-pull-request-reviewer[bot]"),
            commit_id="current-head",
            state="COMMENTED",
            body=ERROR_BODY,
        )
        completed = replace(failure, body="No issues found.")
        self.assertFalse(is_copilot_quota_failure(failure))
        cases = (
            ("failure_only", (failure,), (False, False)),
            (
                "whitespace",
                (replace(failure, body=f"\n{ERROR_BODY}\n"),),
                (False, False),
            ),
            (
                "current_review_then_failure",
                (completed, failure),
                (True, False),
            ),
            (
                "failure_then_current_review",
                (failure, completed),
                (True, False),
            ),
            (
                "stale_review_then_failure",
                (replace(completed, commit_id="old-head"), failure),
                (True, True),
            ),
            (
                "review_discussing_errors",
                (replace(completed, body=f"Handle this failure:\n> {ERROR_BODY}"),),
                (True, False),
            ),
        )
        for name, reviews, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(
                    expected,
                    copilot_review_status(reviews, "current-head"),
                )

    def test_quota_failure_requires_the_copilot_actor_and_notice_prefix(self) -> None:
        for body in (QUOTA_FAILURE_BODY, INSUFFICIENT_QUOTA_FAILURE_BODY):
            for suffix in (
                "",
                " Try requesting a review at a lower effort level.",
                "\n\nTry again later.",
            ):
                with self.subTest(body=body, suffix=suffix):
                    notice = f"{body}{suffix}"
                    failure = review_source(
                        actor=actor("copilot"),
                        body=f"\n{notice}\n",
                    )
                    self.assertTrue(is_copilot_quota_failure(failure))
                    self.assertFalse(is_copilot_quota_failure(
                        replace(failure, actor=actor("reviewer"))
                    ))
                    self.assertFalse(is_copilot_quota_failure(
                        replace(failure, body=f"> {notice}")
                    ))
                    self.assertFalse(is_copilot_quota_failure(
                        replace(failure, body=f"Handle this failure:\n> {notice}")
                    ))

    def test_quota_failures_do_not_count_as_completed_reviews(self) -> None:
        quota_failure = review_source(
            actor=actor("copilot-pull-request-reviewer[bot]"),
            commit_id="current-head",
            state="COMMENTED",
            body=QUOTA_FAILURE_BODY,
        )
        completed_review = review_source(
            actor=actor("copilot"),
            commit_id="current-head",
            body="No issues found.",
        )
        cases = (
            ("failure_only", (quota_failure,), (False, False)),
            (
                "whitespace",
                (replace(quota_failure, body=f"\n{QUOTA_FAILURE_BODY}\n"),),
                (False, False),
            ),
            (
                "insufficient_quota",
                (replace(quota_failure, body=INSUFFICIENT_QUOTA_FAILURE_BODY),),
                (False, False),
            ),
            (
                "insufficient_quota_with_guidance",
                (replace(quota_failure, body=INSUFFICIENT_QUOTA_FAILURE_WITH_GUIDANCE_BODY),),
                (False, False),
            ),
            (
                "current_review_then_failure",
                (completed_review, quota_failure),
                (True, False),
            ),
            (
                "failure_then_current_review",
                (quota_failure, completed_review),
                (True, False),
            ),
            (
                "stale_review_then_failure",
                (replace(completed_review, commit_id="old-head"), quota_failure),
                (True, True),
            ),
            (
                "pending_review",
                (replace(completed_review, state="PENDING"),),
                (False, False),
            ),
            (
                "stale_review_then_insufficient_quota_with_guidance",
                (
                    replace(completed_review, commit_id="old-head"),
                    replace(quota_failure, body=INSUFFICIENT_QUOTA_FAILURE_WITH_GUIDANCE_BODY),
                ),
                (True, True),
            ),
            (
                "review_discussing_quotas",
                (replace(
                    completed_review,
                    body=f"Handle this failure:\n> {QUOTA_FAILURE_BODY}",
                ),),
                (True, False),
            ),
        )
        for name, reviews, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(
                    expected,
                    copilot_review_status(reviews, "current-head"),
                )


class CopilotFirstReviewRequestTest(unittest.TestCase):
    def base_facts(self, **overrides):
        values = {"ci_pending_count": 0}
        values.update(overrides)
        return dashboard_facts(**values)

    def test_requests_the_first_review_on_the_first_pass(self) -> None:
        for route in ("approver", "maintainer"):
            with self.subTest(route=route):
                facts = set_copilot_review_request_needed(
                    self.base_facts(), route, enabled=True
                )

                self.assertTrue(facts.copilot_review_request_needed)

    def test_pending_request_is_not_duplicated(self) -> None:
        facts = self.base_facts(
            copilot_review_requested=True,
        )

        facts = set_copilot_review_request_needed(
            facts, "approver", enabled=True
        )

        self.assertFalse(facts.copilot_review_request_needed)

    def test_quota_failure_disables_initial_requests_and_re_reviews(self) -> None:
        for exists in (False, True):
            with self.subTest(review_exists=exists):
                facts = set_copilot_review_request_needed(
                    self.base_facts(
                        copilot_review_quota_exhausted=True,
                        copilot_review_exists=exists,
                        copilot_review_stale=exists,
                        copilot_review_needed=exists,
                    ),
                    "approver",
                    enabled=True,
                )

                self.assertFalse(facts.copilot_review_request_needed)

    def test_available_fallback_keeps_gate_and_requests_enabled(self) -> None:
        for in_flight in (False, True):
            for exists in (False, True):
                with self.subTest(in_flight=in_flight, exists=exists):
                    facts = self.base_facts(
                        copilot_review_quota_exhausted=True,
                        copilot_review_fallback_available=True,
                        copilot_review_request_in_flight=in_flight,
                        copilot_review_exists=exists,
                        copilot_review_stale=exists,
                        copilot_review_needed=exists,
                    )
                    self.assertEqual(
                        not in_flight,
                        set_copilot_review_request_needed(
                            facts, "approver", enabled=True
                        ).copilot_review_request_needed,
                    )
                    self.assertEqual(
                        True, copilot_review_outstanding(facts, enabled=True)
                    )
                    self.assertEqual(
                        True, copilot_review_unreported(facts, enabled=True)
                    )

    def test_two_errors_stop_requests_and_release_only_the_copilot_gate(self) -> None:
        for error_count in (0, 1, 2, 3):
            for exists in (False, True):
                for fallback_available in (False, True):
                    with self.subTest(
                        error_count=error_count,
                        exists=exists,
                        fallback_available=fallback_available,
                    ):
                        facts = self.base_facts(
                            copilot_review_error_count=error_count,
                            copilot_review_exists=exists,
                            copilot_review_stale=exists,
                            copilot_review_needed=exists,
                            copilot_review_fallback_available=fallback_available,
                        )
                        self.assertEqual(
                            error_count < 2,
                            set_copilot_review_request_needed(
                                facts, "approver", enabled=True
                            ).copilot_review_request_needed,
                        )
                        self.assertEqual(
                            error_count < 2,
                            copilot_review_outstanding(facts, enabled=True),
                        )
                        self.assertEqual(
                            error_count < 2,
                            copilot_review_unreported(facts, enabled=True),
                        )

    def test_unsettled_checks_do_not_hold_the_first_review_request(self) -> None:
        facts = self.base_facts(
            ci_pending_count=1,
        )

        facts = set_copilot_review_request_needed(
            facts, "approver", enabled=True
        )

        self.assertTrue(facts.copilot_review_request_needed)

    def test_author_route_does_not_request(self) -> None:
        facts = self.base_facts()

        facts = set_copilot_review_request_needed(
            facts, "author", enabled=True
        )

        self.assertFalse(facts.copilot_review_request_needed)


class CopilotReviewCycleTest(unittest.TestCase):
    NOW = datetime(2026, 8, 16, 8, tzinfo=timezone.utc)

    def refresh(self, cycle, reviews=(), *, head="current-head", now=None, fallback=True, pending=None):
        return refresh_copilot_review_cycle(
            cycle, reviews, head, now or self.NOW, fallback_available=fallback, pending_request=pending,
        )

    def notice(self, review_id=11, *, body=ERROR_BODY, **changes):
        return review_source(
            database_id=review_id,
            actor=actor("copilot"),
            commit_id="current-head",
            body=body,
            submitted_at="2026-08-16T08:01:00Z",
            **changes,
        )

    def test_current_head_coverage_finishes_any_cycle_without_request_attribution(self) -> None:
        completed = replace(self.notice(10), body="One finding.", finding_count=1)
        for phase, head, reason, sent_at in (
            ("accepted", "current-head", "", "2026-08-16T08:00:00Z"),
            ("sending", "current-head", "", ""),
            ("unknown", "", "", ""),
            ("limited", "current-head", "quota", "2026-08-16T08:00:00Z"),
        ):
            with self.subTest(phase=phase):
                cycle = copilot_review_cycle(
                    head, phase=phase, limit_reason=reason,
                    sent_at=sent_at, baseline_review_ids=(10,),
                )
                result = self.refresh(cycle, (completed,))
                self.assertEqual("complete", result.phase)
                self.assertEqual("current-head", result.head_sha)
                self.assertEqual("", result.limit_reason)

    def test_uncertain_requests_ignore_failure_notices_even_after_a_push(self) -> None:
        for phase in ("sending", "unknown"):
            for head in ("current-head", "old-head", ""):
                with self.subTest(phase=phase, head=head):
                    cycle = copilot_review_cycle(head, phase=phase, sent_at="")
                    result = self.refresh(
                        cycle,
                        (
                            self.notice(body=QUOTA_FAILURE_BODY),
                            self.notice(12),
                            replace(self.notice(13), commit_id="other-head", body="No issues."),
                        ),
                        now=self.NOW + timedelta(minutes=14),
                    )
                    self.assertEqual(cycle, result)
                    self.assertTrue(copilot_review_in_flight(result))

    def test_only_fresh_known_head_notices_choose_fallback(self) -> None:
        cycle = copilot_review_cycle("current-head", baseline_review_ids=(10,))
        fresh = self.notice(body=QUOTA_FAILURE_BODY)
        for notice in (
            replace(fresh, database_id=10),
            replace(fresh, submitted_at="2026-08-16T07:59:59Z"),
            replace(fresh, commit_id="other-head"),
            replace(fresh, commit_id=""),
            replace(fresh, actor=actor("reviewer")),
        ):
            with self.subTest(notice=notice):
                self.assertEqual(cycle, self.refresh(cycle, (notice,)))
        ready = self.refresh(cycle, (fresh,))
        self.assertEqual("ready", ready.phase)
        self.assertEqual("fallback", ready.requester)
        self.assertEqual(1, ready.request_count)
        self.assertEqual(cycle.started_at, ready.started_at)

    def test_fallback_quota_does_not_end_a_request_or_trigger_another(self) -> None:
        cycle = copilot_review_cycle(
            "current-head", requester="fallback", request_count=2,
        )
        self.assertEqual(
            cycle, self.refresh(cycle, (self.notice(body=QUOTA_FAILURE_BODY),)),
        )
        limited = self.refresh(
            cycle, (self.notice(body=QUOTA_FAILURE_BODY),),
            now=self.NOW + timedelta(hours=4),
        )
        self.assertEqual("timeout", limited.limit_reason)

    def test_same_second_notices_allow_retries_without_reusing_baseline_reviews(self) -> None:
        for body, requester in ((QUOTA_FAILURE_BODY, "fallback"), (ERROR_BODY, "app")):
            with self.subTest(body=body):
                cycle = copilot_review_cycle(
                    "current-head", sent_at="2026-08-16T08:00:00.700000Z",
                    baseline_review_ids=(10,),
                )
                notice = replace(self.notice(body=body), submitted_at="2026-08-16T08:00:00Z")
                ready = self.refresh(cycle, (notice,), now=self.NOW + timedelta(seconds=1))
                self.assertEqual("ready", ready.phase)
                self.assertEqual(requester, ready.requester)
                for excluded in (
                    replace(notice, database_id=10),
                    replace(notice, submitted_at="2026-08-16T07:59:59Z"),
                ):
                    self.assertEqual(cycle, self.refresh(
                        cycle, (excluded,), now=self.NOW + timedelta(seconds=1),
                    ))

    def test_one_generic_error_retries_and_two_release_the_gate(self) -> None:
        cycle = copilot_review_cycle("current-head")
        first = self.notice()
        ready = self.refresh(cycle, (first,))
        self.assertEqual("ready", ready.phase)
        self.assertEqual("app", ready.requester)
        retry = replace(
            ready, phase="accepted", request_count=2,
            sent_at="2026-08-16T08:01:00Z", baseline_review_ids=(11,),
        )
        limited = self.refresh(retry, (first, self.notice(12)))
        self.assertEqual("limited", limited.phase)
        self.assertEqual("errors", limited.limit_reason)
        fresh = self.refresh(retry, (first, self.notice(12)), head="next-head")
        self.assertEqual("ready", fresh.phase)
        self.assertEqual(0, fresh.request_count)

    def test_request_cap_survives_incomplete_error_history(self) -> None:
        cycle = copilot_review_cycle(
            "current-head", requester="fallback", request_count=3,
        )
        result = self.refresh(cycle, (self.notice(),))
        self.assertEqual("limited", result.phase)
        self.assertEqual("requests", result.limit_reason)
        facts = dashboard_facts(
            copilot_review_request_limit_reason=result.limit_reason,
            copilot_review_fallback_available=True,
        )
        self.assertFalse(set_copilot_review_request_needed(
            facts, "approver", enabled=True,
        ).copilot_review_request_needed)
        self.assertTrue(copilot_review_unreported(facts, enabled=True))

    def test_unconfirmed_dispatch_expires_at_fifteen_minutes(self) -> None:
        for phase in ("sending", "accepted", "unknown"):
            with self.subTest(phase=phase):
                cycle = copilot_review_cycle(
                    "current-head", phase=phase,
                    sent_at="" if phase == "sending" else "2026-08-16T08:00:00Z",
                )
                before = self.NOW + timedelta(minutes=15, microseconds=-1)
                self.assertEqual(cycle, self.refresh(cycle, now=before))
                limited = self.refresh(cycle, now=self.NOW + timedelta(minutes=15))
                self.assertEqual("limited", limited.phase)
                self.assertEqual("timeout", limited.limit_reason)
                fresh = self.refresh(
                    cycle, head="next-head", now=self.NOW + timedelta(minutes=15),
                )
                self.assertEqual("ready", fresh.phase)
                self.assertEqual(0, fresh.request_count)

    def test_visible_request_gets_two_hours_from_first_confirmation(self) -> None:
        for phase in ("accepted", "unknown"):
            for requested_at in ("", "2026-08-16T07:45:00Z"):
                with self.subTest(phase=phase, requested_at=requested_at):
                    cycle = copilot_review_cycle("current-head", phase=phase)
                    observed = self.NOW + timedelta(minutes=5)
                    pending = review_request("copilot", requested_at=requested_at)
                    confirmed = self.refresh(cycle, now=observed, pending=pending)
                    self.assertEqual(format_ts(observed), confirmed.confirmed_at)
                    self.assertEqual(phase, confirmed.phase)
                    self.assertEqual(confirmed, self.refresh(
                        confirmed, now=self.NOW + timedelta(minutes=16), pending=pending,
                    ))
                    deadline = observed + timedelta(hours=2)
                    self.assertEqual(confirmed, self.refresh(
                        confirmed, now=deadline - timedelta(seconds=1),
                    ))
                    limited = self.refresh(confirmed, now=deadline, pending=pending)
                    self.assertEqual("timeout", limited.limit_reason)
                    self.assertEqual(limited, self.refresh(limited, now=deadline, pending=pending))

    def test_late_refresh_uses_the_event_time_for_both_deadlines(self) -> None:
        cycle = copilot_review_cycle("current-head")
        observed = self.NOW + timedelta(minutes=40)
        pending = review_request("copilot", requested_at="2026-08-16T08:05:00Z")
        confirmed = self.refresh(cycle, now=observed, pending=pending)
        self.assertEqual("2026-08-16T08:05:00+00:00", confirmed.confirmed_at)
        self.assertEqual("accepted", confirmed.phase)
        deadline = self.NOW + timedelta(hours=2, minutes=5)
        self.assertEqual("timeout", self.refresh(cycle, now=deadline, pending=pending).limit_reason)
        for timestamp in ("", "2026-08-16T07:59:59Z", "2026-08-16T08:15:00Z", "2026-08-16T08:40:00Z"):
            with self.subTest(timestamp=timestamp):
                late = self.refresh(cycle, now=observed, pending=replace(pending, requested_at=timestamp))
                self.assertEqual("timeout", late.limit_reason)
                self.assertFalse(late.confirmed_at)
                self.assertEqual(late, self.refresh(late, now=observed, pending=pending))

    def test_request_event_in_the_same_second_as_dispatch_counts(self) -> None:
        cycle = copilot_review_cycle("current-head", sent_at="2026-08-16T08:00:00.500Z")
        confirmed = self.refresh(
            cycle, now=self.NOW + timedelta(minutes=40),
            pending=review_request("copilot", requested_at="2026-08-16T08:00:00Z"),
        )
        self.assertEqual(format_ts(self.NOW), confirmed.confirmed_at)

    def test_old_head_coverage_closes_accepted_but_not_unknown_requests(self) -> None:
        completed = replace(self.notice(10), body="No issues.", submitted_at="2026-08-16T07:00:00Z")
        accepted = copilot_review_cycle("current-head", baseline_review_ids=(10,))
        ready = self.refresh(accepted, (completed,), head="next-head")
        self.assertEqual("next-head", ready.head_sha)
        self.assertEqual("ready", ready.phase)
        self.assertEqual(0, ready.request_count)
        unknown = replace(accepted, phase="unknown")
        self.assertEqual(unknown, self.refresh(unknown, (completed,), head="next-head"))
        confirmed = self.refresh(
            unknown, (completed,), head="next-head", pending=review_request("copilot"),
        )
        self.assertEqual(replace(unknown, confirmed_at=format_ts(self.NOW)), confirmed)

    def test_late_reservation_survives_original_cycle_deadline(self) -> None:
        reserved = self.NOW + timedelta(hours=1, minutes=59)
        cycle = copilot_review_cycle(
            "current-head", phase="sending", sent_at="", reserved_at=format_ts(reserved),
            request_count=2,
        )
        self.assertEqual(cycle, self.refresh(
            cycle, head="next-head", now=self.NOW + timedelta(hours=2),
        ))
        fresh = self.refresh(cycle, head="next-head", now=reserved + timedelta(minutes=15))
        self.assertEqual("next-head", fresh.head_sha)
        self.assertEqual("ready", fresh.phase)

    def test_notice_after_cycle_deadline_settles_without_allowing_same_head_retry(self) -> None:
        cycle = copilot_review_cycle(
            "current-head", sent_at="2026-08-16T09:59:00Z", request_count=2,
        )
        for body in (ERROR_BODY, QUOTA_FAILURE_BODY):
            with self.subTest(body=body):
                notice = replace(
                    self.notice(body=body), submitted_at="2026-08-16T10:01:00Z",
                )
                now = self.NOW + timedelta(hours=2, minutes=1)
                self.assertEqual(cycle, self.refresh(cycle, now=now))
                settled = self.refresh(cycle, (notice,), now=now)
                self.assertEqual("limited", settled.phase)
                self.assertEqual("timeout", settled.limit_reason)
                self.assertEqual(cycle.started_at, settled.started_at)
                self.assertEqual(2, settled.request_count)
                self.assertEqual("ready", self.refresh(
                    cycle, (notice,), head="next-head", now=now,
                ).phase)

    def test_enabling_fallback_renews_a_quota_limited_window_only_once(self) -> None:
        limited = copilot_review_cycle(
            "current-head", phase="limited", limit_reason="quota",
        )
        later = self.NOW + timedelta(hours=5)
        ready = self.refresh(limited, now=later)
        self.assertEqual("ready", ready.phase)
        self.assertEqual("fallback", ready.requester)
        self.assertEqual("2026-08-16T13:00:00+00:00", ready.started_at)
        self.assertEqual(ready, self.refresh(ready, now=later + timedelta(hours=1)))

    def test_missing_fallback_pauses_an_idle_quota_cycle_without_restarting_the_gate(self) -> None:
        cycle = copilot_review_cycle(
            "current-head", phase="ready", requester="fallback", request_count=2,
        )
        quota = self.notice(body=QUOTA_FAILURE_BODY)
        previous_route = DashboardRoute.AUTHOR
        previous_facts = dashboard_facts(
            head_sha="current-head", route_held_since=format_ts(self.NOW),
        )
        for hours, approvals, expected_route in (
            (1, 0, DashboardRoute.APPROVER),
            (5, 1, DashboardRoute.MAINTAINER),
        ):
            with self.subTest(hours=hours):
                now = self.NOW + timedelta(hours=hours)
                cycle = self.refresh(cycle, (quota,), now=now, fallback=False)
                self.assertEqual("limited", cycle.phase)
                self.assertEqual("quota", cycle.limit_reason)
                self.assertEqual(2, cycle.request_count)
                outcome = resolve_routing(RoutingInput(
                    facts=dashboard_facts(
                        head_sha="current-head", author_can_act=True,
                        approval_count=approvals, ci_pending_count=0,
                        ci_failing_count=0, ci_maintainer_action_required_count=0,
                        copilot_review_quota_exhausted=True,
                        copilot_review_fallback_available=False,
                        copilot_review_request_in_flight=copilot_review_in_flight(cycle),
                        copilot_review_request_limit_reason=cycle.limit_reason,
                    ),
                    pending_actions={}, previous_route=previous_route,
                    previous_facts=previous_facts, required_approvals=1,
                    require_clean_copilot_review=True,
                    pending_human_reviewer_logins=frozenset(), now=now,
                ))
                self.assertEqual(expected_route, outcome.route)
                self.assertFalse(outcome.facts.route_held_for_gates)
                self.assertIsNone(outcome.facts.route_held_since)
                self.assertFalse(outcome.facts.copilot_review_request_needed)
                previous_route, previous_facts = outcome.route, outcome.facts

    def test_generic_error_pauses_a_fallback_cycle_until_credentials_return(self) -> None:
        cycle = copilot_review_cycle(
            "current-head", requester="fallback", request_count=2, baseline_review_ids=(10,),
        )
        reviews = (self.notice(10, body=QUOTA_FAILURE_BODY), self.notice())
        paused = self.refresh(
            cycle, reviews, now=self.NOW + timedelta(hours=1), fallback=False,
        )
        self.assertEqual(replace(cycle, phase="limited", limit_reason="quota"), paused)
        still_paused = self.refresh(
            paused, reviews, now=self.NOW + timedelta(hours=5), fallback=False,
        )
        self.assertEqual(paused, still_paused)
        resumed = self.refresh(
            still_paused, reviews, now=self.NOW + timedelta(hours=6),
        )
        self.assertEqual("ready", resumed.phase)
        self.assertEqual("", resumed.limit_reason)
        self.assertEqual(2, resumed.request_count)
        self.assertEqual("2026-08-16T14:00:00+00:00", resumed.started_at)

    def test_generic_error_does_not_pause_without_current_head_quota(self) -> None:
        cycle = copilot_review_cycle(
            "current-head", requester="fallback", request_count=2, baseline_review_ids=(10,),
        )
        for reviews in (
            (self.notice(),),
            (
                replace(self.notice(10, body=QUOTA_FAILURE_BODY), commit_id="other-head"),
                self.notice(),
            ),
        ):
            with self.subTest(reviews=reviews):
                ready = self.refresh(
                    cycle, reviews, now=self.NOW + timedelta(hours=1), fallback=False,
                )
                self.assertEqual(replace(cycle, phase="ready"), ready)

    def test_restoring_fallback_preserves_the_remaining_request_budget(self) -> None:
        quota = self.notice(body=QUOTA_FAILURE_BODY)
        for count in (2, 3):
            with self.subTest(count=count):
                cycle = copilot_review_cycle(
                    "current-head", phase="ready", requester="fallback", request_count=count,
                )
                paused = self.refresh(
                    cycle, (quota,), now=self.NOW + timedelta(hours=5), fallback=False,
                )
                self.assertEqual("quota", paused.limit_reason)
                resumed = self.refresh(
                    paused, (quota,), now=self.NOW + timedelta(hours=6),
                )
                self.assertEqual(count, resumed.request_count)
                self.assertEqual("ready" if count == 2 else "limited", resumed.phase)
                self.assertEqual("" if count == 2 else "requests", resumed.limit_reason)
                self.assertEqual("2026-08-16T14:00:00+00:00", resumed.started_at)

    def test_missing_fallback_does_not_settle_active_requests(self) -> None:
        quota = self.notice(body=QUOTA_FAILURE_BODY)
        for phase in ("sending", "accepted", "unknown"):
            with self.subTest(phase=phase):
                cycle = copilot_review_cycle(
                    "current-head", phase=phase, requester="fallback",
                    sent_at="" if phase == "sending" else "2026-08-16T08:00:00Z",
                )
                self.assertEqual(cycle, self.refresh(
                    cycle, (quota,), now=self.NOW + timedelta(minutes=14), fallback=False,
                ))
                expired = self.refresh(
                    cycle, (quota,), now=self.NOW + timedelta(minutes=15), fallback=False,
                )
                self.assertEqual("timeout", expired.limit_reason)
                self.assertTrue(copilot_review_unreported(dashboard_facts(
                    copilot_review_quota_exhausted=True,
                    copilot_review_request_limit_reason=expired.limit_reason,
                ), enabled=True))

    def test_unknown_timeout_preserves_normal_gate_expiry_reporting(self) -> None:
        facts = dashboard_facts(
            copilot_review_quota_exhausted=True,
            copilot_review_request_limit_reason="timeout",
        )
        self.assertTrue(copilot_review_outstanding(facts, enabled=True))
        self.assertTrue(copilot_review_unreported(facts, enabled=True))
        self.assertFalse(set_copilot_review_request_needed(
            facts, "approver", enabled=True,
        ).copilot_review_request_needed)

    def test_quota_scope_is_current_head_only(self) -> None:
        notice = self.notice(body=QUOTA_FAILURE_BODY)
        self.assertTrue(copilot_quota_issue((notice,), "current-head"))
        self.assertFalse(copilot_quota_issue((notice,), "next-head"))
        self.assertFalse(copilot_quota_issue((replace(notice, state="PENDING"),), "current-head"))

    def test_invalid_clocks_and_notice_times_fail_explicitly(self) -> None:
        cycle = copilot_review_cycle("current-head")
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            self.refresh(cycle, now=self.NOW.replace(tzinfo=None))
        with self.assertRaisesRegex(RuntimeError, "valid timestamp"):
            self.refresh(cycle, (replace(self.notice(), submitted_at="invalid"),))


class CopilotReviewDeliveryTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch("state._state_dir", Path(directory.name)))
        self.enterContext(patch("state._using_delivery_state", False))
        self.enterContext(patch.dict(
            os.environ, {"COPILOT_REVIEW_FALLBACK_TOKEN": "request-token"},
        ))
        self.now = datetime(2026, 8, 16, 8, tzinfo=timezone.utc)
        self.enterContext(patch("copilot_review_delivery.utc_now", side_effect=lambda: self.now))
        self.snapshot = routing_snapshot(copilot_request_fingerprint="accepted-fingerprint")
        self.reviews = []
        self.fetch_snapshot = self.enterContext(patch(
            "copilot_review_delivery.fetch_routing_snapshot", side_effect=lambda *_: self.snapshot,
        ))
        self.fetch_reviews = self.enterContext(patch(
            "copilot_review_delivery.fetch_pr_reviews", side_effect=lambda *_: self.reviews,
        ))
        self.in_commit = False
        self.durable = {}
        self.tracked_paths = (
            dashboard_state_path(),
            copilot_review_dispatch_state_path(),
        )
        self.request_error = None
        self.requested_head = None
        self.request = self.enterContext(patch(
            "copilot_review_delivery.request_copilot_review", side_effect=self.request_review,
        ))
        self.enqueue()
        self.commit(lambda: 0)

    def enqueue(self, *, quota_exhausted=False) -> None:
        save_dashboard_state_cache(dashboard_state(stored_dashboard_result(
            7, facts=dashboard_facts(
                head_sha=self.snapshot.head_sha,
                copilot_review_request_needed=True,
                copilot_review_quota_exhausted=quota_exhausted,
                copilot_request_fingerprint="accepted-fingerprint",
            ),
        )))

    def commit(self, action) -> None:
        self.in_commit = True
        try:
            action()
            self.durable = {
                path: path.read_bytes()
                for path in self.tracked_paths
                if path.exists()
            }
        finally:
            self.in_commit = False

    def restore(self) -> None:
        for path in self.tracked_paths:
            if path in self.durable:
                path.write_bytes(self.durable[path])
            else:
                path.unlink(missing_ok=True)

    def request_review(self, _pull_request_id, **_kwargs) -> str:
        self.assertFalse(self.in_commit)
        durable = json.loads(self.durable[copilot_review_dispatch_state_path()])
        self.assertEqual("sending", durable["prs"]["7"]["phase"])
        if self.request_error is not None:
            raise self.request_error
        return self.requested_head or self.snapshot.head_sha

    def notice(self, review_id=10, *, body=QUOTA_FAILURE_BODY, head=None, submitted_at=None):
        return {
            "id": review_id,
            "user": {"login": "copilot"},
            "commit_id": head or self.snapshot.head_sha,
            "state": "COMMENTED",
            "body": body,
            "submitted_at": submitted_at or format_ts(self.now),
        }

    def deliver(self, commit=None) -> list[str]:
        return deliver_copilot_review_requests("open-telemetry/example", commit or self.commit)

    def retry_with_cycle(self, cycle):
        calls = 0

        def persist(action):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.in_commit = True
                try:
                    action()
                    self.restore()
                finally:
                    self.in_commit = False
                save_copilot_review_cycles({"7": cycle})
                self.commit(lambda: 0)
            self.commit(action)

        return persist

    def test_first_request_is_durable_and_not_repeated_without_confirmation(self) -> None:
        accepted = dashboard_state_path().read_bytes()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once_with("PR_node")
        cycle = load_copilot_review_cycles()["7"]
        self.assertEqual("accepted", cycle.phase)
        self.assertEqual(1, cycle.request_count)
        self.assertEqual(format_ts(self.now), cycle.sent_at)
        self.assertEqual(accepted, dashboard_state_path().read_bytes())
        for _ in range(3):
            self.enqueue()
            self.assertEqual([], self.deliver())
        self.request.assert_called_once()

    def test_only_accepted_results_with_a_complete_intent_can_dispatch(self) -> None:
        legacy = dashboard_state_path().with_name("copilot-review-intent-state.json")
        legacy.write_text(json.dumps({
            "version": 13, "prs": {"7": {
                "head_sha": self.snapshot.head_sha,
                "copilot_request_fingerprint": self.snapshot.copilot_request_fingerprint,
            }},
        }), encoding="utf-8")
        facts = dashboard_facts(
            copilot_review_request_needed=True,
            head_sha=self.snapshot.head_sha,
            copilot_request_fingerprint=self.snapshot.copilot_request_fingerprint,
        )
        for accepted in (
            dashboard_state(),
            dashboard_state().with_draft(7),
            dashboard_state(stored_dashboard_result(7, facts=replace(
                facts, copilot_review_request_needed=False,
            ))),
            dashboard_state(stored_dashboard_result(7, facts=replace(facts, head_sha=""))),
            dashboard_state(stored_dashboard_result(7, facts=replace(
                facts, copilot_request_fingerprint="",
            ))),
        ):
            with self.subTest(accepted=accepted):
                save_dashboard_state_cache(accepted)
                self.assertEqual([], self.deliver())
                self.fetch_snapshot.assert_not_called()
                self.request.assert_not_called()

    def test_expired_legacy_receipt_does_not_skip_matching_intent(self) -> None:
        accepted = self.tracked_paths[0].parent
        delivery = accepted / "delivery"
        delivery.mkdir()
        accepted_snapshot = dashboard_state_path().read_bytes()
        with (
            patch("state._state_dir", delivery),
            patch("state._accepted_state_dir", accepted),
            patch("state._using_delivery_state", True),
        ):
            receipt = delivery / COPILOT_REVIEW_REQUEST_STATE_FILE
            legacy = json.dumps({
                "version": 9,
                "prs": {"7": {
                    "head_sha": self.snapshot.head_sha,
                    "copilot_request_fingerprint": self.snapshot.copilot_request_fingerprint,
                    "requested_at": format_ts(self.now),
                }},
            })
            receipt.write_text(legacy, encoding="utf-8")
            self.tracked_paths = (self.tracked_paths[0], copilot_review_dispatch_state_path())

            self.assertEqual([], self.deliver())
            self.request.assert_not_called()
            self.assertEqual("unknown", load_copilot_review_cycles()["7"].phase)
            self.assertEqual(accepted_snapshot, dashboard_state_path().read_bytes())

            self.now += timedelta(hours=4)
            self.assertEqual([], self.deliver())
            self.request.assert_called_once_with("PR_node")
            self.assertEqual("accepted", load_copilot_review_cycles()["7"].phase)
            self.assertEqual(legacy, receipt.read_text(encoding="utf-8"))

    def test_app_quota_switches_once_and_fallback_quota_does_not_loop(self) -> None:
        self.assertEqual([], self.deliver())
        self.now += timedelta(minutes=1)
        self.reviews = [self.notice(10)]
        self.enqueue(quota_exhausted=True)
        self.assertEqual([], self.deliver())
        self.request.assert_called_with("PR_node", token="request-token")
        self.now += timedelta(minutes=1)
        self.reviews.append(self.notice(11))
        self.enqueue(quota_exhausted=True)
        self.assertEqual([], self.deliver())
        self.assertEqual(2, self.request.call_count)
        cycle = load_copilot_review_cycles()["7"]
        self.assertEqual("accepted", cycle.phase)
        self.assertEqual(2, cycle.request_count)
        self.assertEqual("2026-08-16T08:00:00+00:00", cycle.started_at)

    def test_later_head_gets_a_fresh_bounded_request_after_fallback_quota(self) -> None:
        self.reviews = [self.notice()]
        self.assertEqual([], self.deliver())
        self.now += timedelta(minutes=1)
        self.reviews.append(self.notice(11))
        self.snapshot = replace(self.snapshot, head_sha="next-head")
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()
        self.now = datetime(2026, 8, 16, 12, tzinfo=timezone.utc)
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.assertEqual(2, self.request.call_count)
        cycle = load_copilot_review_cycles()["7"]
        self.assertEqual("next-head", cycle.head_sha)
        self.assertEqual(1, cycle.request_count)
        self.assertEqual("fallback", cycle.requester)

    def test_three_dispatch_cap_survives_a_rebound_error_history(self) -> None:
        self.assertEqual([], self.deliver())
        self.now += timedelta(minutes=1)
        self.reviews = [self.notice()]
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.now += timedelta(minutes=1)
        self.reviews.append(self.notice(11, body=ERROR_BODY))
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.now += timedelta(minutes=1)
        self.reviews = [self.notice(12, body=ERROR_BODY)]
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.assertEqual(3, self.request.call_count)
        self.assertEqual("requests", load_copilot_review_cycles()["7"].limit_reason)

    def test_two_generic_errors_stop_retries_but_a_push_resets_the_budget(self) -> None:
        self.assertEqual([], self.deliver())
        self.now += timedelta(minutes=1)
        self.reviews = [self.notice(body=ERROR_BODY)]
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_with("PR_node")
        self.now += timedelta(minutes=1)
        self.reviews.append(self.notice(11, body=ERROR_BODY))
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.assertEqual(2, self.request.call_count)
        self.snapshot = replace(self.snapshot, head_sha="next-head")
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.assertEqual(3, self.request.call_count)
        self.assertEqual(1, load_copilot_review_cycles()["7"].request_count)

    def test_ambiguous_error_is_durable_and_ignores_later_quota_notices(self) -> None:
        self.request_error = TransientGhError("HTTP 503")
        self.assertIn("HTTP 503", self.deliver()[0])
        self.assertEqual("unknown", load_copilot_review_cycles()["7"].phase)
        self.restore()
        self.request_error = None
        self.now += timedelta(minutes=1)
        self.reviews = [self.notice()]
        self.snapshot = replace(self.snapshot, head_sha="next-head")
        self.enqueue(quota_exhausted=True)
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()
        self.assertEqual("current-head", load_copilot_review_cycles()["7"].head_sha)

    def test_delivery_checkpoints_completion_before_the_next_push(self) -> None:
        self.request_error = TransientGhError("HTTP 503")
        self.assertIn("HTTP 503", self.deliver()[0])
        self.restore()
        self.request_error = None
        self.now += timedelta(minutes=1)
        self.reviews = [self.notice(body="No issues found.")]
        self.assertEqual([], self.deliver())
        self.restore()
        self.assertEqual("complete", load_copilot_review_cycles()["7"].phase)

        self.snapshot = replace(self.snapshot, head_sha="next-head")
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.assertEqual(2, self.request.call_count)
        self.assertEqual("next-head", load_copilot_review_cycles()["7"].head_sha)
        self.assertEqual(1, load_copilot_review_cycles()["7"].request_count)

    def test_coverage_that_invalidates_the_intent_still_completes_the_cycle(self) -> None:
        prior = copilot_review_cycle("current-head", phase="unknown")
        save_copilot_review_cycles({"7": prior})
        self.snapshot = routing_snapshot({
            "checks": [],
            "pr": {"id": "PR_node", "state": "OPEN", "headRefOid": "current-head"},
            "reviews": [self.notice(body="No issues found.")],
        })

        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({"7": replace(prior, phase="complete")}, load_copilot_review_cycles())

    def test_coverage_on_new_head_settles_unknown_older_intent(self) -> None:
        prior = copilot_review_cycle("current-head", phase="unknown")
        save_copilot_review_cycles({"7": prior})
        review = self.notice(body="No issues found.", head="reviewed-head")
        self.snapshot = routing_snapshot({
            "checks": [],
            "pr": {"id": "PR_node", "state": "OPEN", "headRefOid": "reviewed-head"},
            "reviews": [review],
        })

        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.restore()
        completed = load_copilot_review_cycles()["7"]
        self.assertEqual("reviewed-head", completed.head_sha)
        self.assertEqual("complete", completed.phase)

        self.now += timedelta(minutes=1)
        self.snapshot = routing_snapshot(
            head_sha="next-head", copilot_request_fingerprint="accepted-fingerprint",
        )
        self.reviews = [review]
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once_with("PR_node")
        self.assertEqual("next-head", load_copilot_review_cycles()["7"].head_sha)

    def test_completion_does_not_clear_a_competing_reservation(self) -> None:
        prior = copilot_review_cycle("current-head", phase="unknown")
        save_copilot_review_cycles({"7": prior})
        self.commit(lambda: 0)
        self.reviews = [self.notice(body="No issues found.")]
        reservation = copilot_review_cycle("current-head", phase="sending", sent_at="")

        self.assertEqual([], self.deliver(self.retry_with_cycle(reservation)))
        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({"7": reservation}, load_copilot_review_cycles())

    def test_failed_process_start_releases_the_slot_and_allows_recovery(self) -> None:
        self.request.side_effect = request_copilot_review
        with patch("github_cli.subprocess.Popen", side_effect=FileNotFoundError("gh unavailable")):
            self.assertIn("gh unavailable", self.deliver()[0])
        self.restore()
        self.assertEqual({}, load_copilot_review_cycles())
        self.request.side_effect = self.request_review
        self.now += timedelta(minutes=1)
        self.assertEqual([], self.deliver())
        self.assertEqual(2, self.request.call_count)
        self.assertEqual(1, load_copilot_review_cycles()["7"].request_count)

    def test_failure_after_process_start_retains_uncertainty(self) -> None:
        self.request.side_effect = request_copilot_review
        with patch("github_cli.subprocess.Popen") as start:
            process = start.return_value
            process.__enter__.return_value = process
            process.communicate.side_effect = OSError("reply stream failed")
            self.assertIn("reply stream failed", self.deliver()[0])
            process.kill.assert_called_once()
        self.restore()
        cycle = load_copilot_review_cycles()["7"]
        self.assertEqual("unknown", cycle.phase)
        self.assertEqual(1, cycle.request_count)
        self.request.side_effect = self.request_review
        self.now += timedelta(minutes=1)
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()

    def test_failed_reservation_prevents_rpc(self) -> None:
        def fail(action):
            action()
            raise RuntimeError("reservation push failed")

        self.assertIn("reservation push failed", self.deliver(fail)[0])
        self.request.assert_not_called()
        self.restore()
        self.assertEqual({}, load_copilot_review_cycles())

    def test_failed_final_routing_read_refunds_the_reservation(self) -> None:
        self.fetch_snapshot.side_effect = [
            self.snapshot, TransientGhError("routing read failed"),
        ]
        self.assertIn("routing read failed", self.deliver()[0])
        self.request.assert_not_called()
        self.restore()
        self.assertEqual({}, load_copilot_review_cycles())
        self.fetch_snapshot.side_effect = lambda *_: self.snapshot
        self.now += timedelta(minutes=1)
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()
        self.assertEqual(1, load_copilot_review_cycles()["7"].request_count)

    def test_failed_final_review_read_restores_the_retry_budget(self) -> None:
        prior = copilot_review_cycle(
            "current-head", phase="ready", requester="fallback",
            request_count=2, started_at="2026-08-16T07:00:00Z",
        )
        save_copilot_review_cycles({"7": prior})
        self.commit(lambda: 0)
        self.fetch_reviews.side_effect = [[], TransientGhError("review read failed")]
        self.assertIn("review read failed", self.deliver()[0])
        self.request.assert_not_called()
        self.restore()
        self.assertEqual(prior, load_copilot_review_cycles()["7"])
        self.fetch_reviews.side_effect = lambda *_: self.reviews
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()
        accepted = load_copilot_review_cycles()["7"]
        self.assertEqual(3, accepted.request_count)
        self.assertEqual(prior.started_at, accepted.started_at)

    def test_failed_unsent_rollback_reports_both_errors_and_preserves_the_barrier(self) -> None:
        self.fetch_snapshot.side_effect = [
            self.snapshot, TransientGhError("routing read failed"),
        ]
        calls = 0

        def persist(action):
            nonlocal calls
            calls += 1
            if calls == 2:
                action()
                raise RuntimeError("rollback push failed")
            self.commit(action)

        error = self.deliver(persist)[0]
        self.assertIn("routing read failed", error)
        self.assertIn("unsent reservation could not be released: rollback push failed", error)
        self.request.assert_not_called()
        self.restore()
        self.assertEqual("sending", load_copilot_review_cycles()["7"].phase)
        self.fetch_snapshot.side_effect = lambda *_: self.snapshot
        self.assertEqual([], self.deliver())
        self.request.assert_not_called()

    def test_failed_outcome_write_leaves_sending_and_does_not_resend(self) -> None:
        calls = 0

        def persist(action):
            nonlocal calls
            calls += 1
            if calls == 3:
                action()
                raise RuntimeError("outcome push failed")
            self.commit(action)

        self.assertIn("outcome push failed", self.deliver(persist)[0])
        self.restore()
        self.assertEqual("sending", load_copilot_review_cycles()["7"].phase)
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()

    def test_pending_observation_recovers_an_interrupted_send_without_resending(self) -> None:
        reservation = copilot_review_cycle(
            "current-head", phase="sending", sent_at="", reserved_at=format_ts(self.now),
        )
        save_copilot_review_cycles({"7": reservation})
        self.now += timedelta(minutes=40)
        self.snapshot = replace(self.snapshot, review_requests=(
            review_request("copilot", requested_at="2026-08-16T08:05:00Z"),
        ))
        self.assertEqual([], self.deliver())
        self.restore()
        confirmed = load_copilot_review_cycles()["7"]
        self.assertEqual(replace(reservation, confirmed_at="2026-08-16T08:05:00+00:00"), confirmed)
        self.snapshot = replace(self.snapshot, review_requests=())
        self.assertEqual([], self.deliver())
        self.assertEqual(confirmed, load_copilot_review_cycles()["7"])
        self.request.assert_not_called()

    def test_pending_observation_with_an_old_event_confirms_only_within_the_window(self) -> None:
        cycle = copilot_review_cycle(self.snapshot.head_sha)
        self.snapshot = replace(self.snapshot, review_requests=(
            review_request("copilot", requested_at="2026-08-16T07:45:00Z"),
        ))
        for minutes in (5, 15):
            with self.subTest(minutes=minutes):
                self.commit(lambda: save_copilot_review_cycles({"7": cycle}))
                self.now = datetime(2026, 8, 16, 8, minutes, tzinfo=timezone.utc)
                self.assertEqual([], self.deliver())
                self.restore()
                confirmed_at = format_ts(self.now) if minutes == 5 else ""
                self.assertEqual(
                    replace(cycle, confirmed_at=confirmed_at), load_copilot_review_cycles()["7"],
                )
        self.request.assert_not_called()

    def test_pending_observation_during_send_preserves_the_senders_outcome(self) -> None:
        def observe(pull_request_id, **kwargs):
            head = self.request_review(pull_request_id, **kwargs)
            reservation = load_copilot_review_cycles()["7"]
            confirmed = refresh_copilot_review_cycle(
                reservation, (), head, self.now, fallback_available=True,
                pending_request=review_request("copilot"),
            )
            save_dashboard_state_cache(dashboard_state(stored_dashboard_result(
                7, facts=dashboard_facts(
                    head_sha=head, copilot_review_requested=True,
                    copilot_review_cycle_update=CopilotReviewCycleUpdate(reservation, confirmed),
                ),
            )))
            self.commit(record_copilot_review_cycle_observations)
            self.assertEqual(
                replace(reservation, confirmed_at=format_ts(self.now)), load_copilot_review_cycles()["7"],
            )
            return head

        self.request.side_effect = observe
        self.assertEqual([], self.deliver())
        self.restore()
        outcome = load_copilot_review_cycles()["7"]
        self.assertEqual("accepted", outcome.phase)
        self.assertEqual(format_ts(self.now), outcome.confirmed_at)
        self.request.assert_called_once()

    def test_rpc_and_outcome_write_failures_both_report_and_keep_the_durable_barrier(self) -> None:
        calls = 0
        self.request_error = TransientGhError("HTTP 503")

        def persist(action):
            nonlocal calls
            calls += 1
            if calls == 3:
                action()
                raise RuntimeError("outcome push failed")
            self.commit(action)

        error = self.deliver(persist)[0]
        self.assertIn("HTTP 503", error)
        self.assertIn("outcome push failed", error)
        self.restore()
        self.assertEqual("sending", load_copilot_review_cycles()["7"].phase)
        self.request_error = None
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()

    def test_outcome_cannot_overwrite_terminal_progress_from_another_worker(self) -> None:
        calls = 0

        def persist(action):
            nonlocal calls
            calls += 1
            if calls == 3:
                cycles = load_copilot_review_cycles()
                cycles["7"] = replace(cycles["7"], phase="complete")
                self.commit(lambda: save_copilot_review_cycles(cycles))
            self.commit(action)

        self.assertIn("refusing to overwrite", self.deliver(persist)[0])
        self.restore()
        self.assertEqual("complete", load_copilot_review_cycles()["7"].phase)
        self.request.assert_called_once()

    def test_retried_state_callbacks_do_not_repeat_the_rpc_or_consume_a_slot(self) -> None:
        def retry(action):
            self.in_commit = True
            try:
                action()
                self.restore()
                action()
            finally:
                self.in_commit = False
            self.commit(lambda: 0)

        self.assertEqual([], self.deliver(retry))
        self.request.assert_called_once()
        self.assertEqual(1, load_copilot_review_cycles()["7"].request_count)

    def test_retry_adopts_an_already_durable_reservation(self) -> None:
        def retry(action):
            self.commit(action)
            self.restore()
            self.commit(action)

        self.assertEqual([], self.deliver(retry))
        self.request.assert_called_once()
        self.assertEqual(1, load_copilot_review_cycles()["7"].request_count)

    def test_reservation_lost_to_another_worker_does_not_send(self) -> None:
        def competing(action):
            action()
            self.restore()
            save_copilot_review_cycles({
                "7": copilot_review_cycle(
                    "current-head", phase="sending", sent_at="", dispatch_id="another-worker",
                ),
            })
            self.commit(action)

        self.assertEqual([], self.deliver(competing))
        self.request.assert_not_called()
        self.assertEqual("another-worker", load_copilot_review_cycles()["7"].dispatch_id)

    def test_stale_cas_retry_preserves_a_newer_head_budget(self) -> None:
        newer = copilot_review_cycle(
            "next-head", phase="limited", request_count=3, limit_reason="requests",
        )
        self.fetch_snapshot.side_effect = [
            self.snapshot, replace(self.snapshot, head_sha="next-head"),
        ]
        self.assertEqual([], self.deliver(self.retry_with_cycle(newer)))
        self.request.assert_not_called()
        self.assertEqual({"7": newer}, load_copilot_review_cycles())

    def test_stale_cas_retry_does_not_consume_a_changed_same_head_budget(self) -> None:
        prior = copilot_review_cycle("current-head", phase="ready")
        save_copilot_review_cycles({"7": prior})
        self.commit(lambda: 0)
        newer = replace(prior, request_count=2, baseline_review_ids=(10,))
        self.assertEqual([], self.deliver(self.retry_with_cycle(newer)))
        self.request.assert_not_called()
        self.assertEqual({"7": newer}, load_copilot_review_cycles())

    def test_reservation_changed_during_preflight_prevents_rpc(self) -> None:
        calls = 0

        def persist(action):
            nonlocal calls
            calls += 1
            if calls == 2:
                save_copilot_review_cycles({
                    "7": copilot_review_cycle("current-head", dispatch_id="newer"),
                })
            self.commit(action)

        self.assertIn("reservation changed", self.deliver(persist)[0])
        self.request.assert_not_called()
        self.assertEqual("newer", load_copilot_review_cycles()["7"].dispatch_id)

    def test_coverage_during_a_returned_head_race_cannot_release_the_dispatch(self) -> None:
        self.requested_head = "next-head"

        def request_and_observe(pull_request_id, **kwargs):
            requested_head = self.request_review(pull_request_id, **kwargs)
            reservation = load_copilot_review_cycles()["7"]
            save_dashboard_state_cache(dashboard_state(stored_dashboard_result(
                7, facts=dashboard_facts(
                    head_sha=self.snapshot.head_sha, copilot_review_exists=True,
                    copilot_review_cycle_update=CopilotReviewCycleUpdate(
                        reservation, replace(reservation, phase="complete"),
                    ),
                ),
            )))
            self.commit(record_copilot_review_cycle_observations)
            self.assertEqual(reservation, load_copilot_review_cycles()["7"])
            return requested_head

        self.request.side_effect = request_and_observe
        self.assertEqual([], self.deliver())
        uncertain = load_copilot_review_cycles()["7"]
        self.assertEqual(self.snapshot.head_sha, uncertain.head_sha)
        self.assertEqual("unknown", uncertain.phase)
        self.commit(record_copilot_review_cycle_observations)
        self.assertEqual(uncertain, load_copilot_review_cycles()["7"])
        self.snapshot = replace(self.snapshot, head_sha="next-head")
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()
        self.assertEqual(uncertain, load_copilot_review_cycles()["7"])

    def test_definite_rejection_removes_first_reservation(self) -> None:
        self.request_error = CopilotReviewRequestRejected("permission denied")
        self.assertIn("permission denied", self.deliver()[0])
        self.assertEqual({}, load_copilot_review_cycles())

    def test_definite_rejection_releases_a_concurrently_confirmed_reservation(self) -> None:
        def reject(*_args, **_kwargs):
            reservation = load_copilot_review_cycles()["7"]
            save_copilot_review_cycles({"7": replace(reservation, confirmed_at=format_ts(self.now))})
            raise CopilotReviewRequestRejected("permission denied")

        self.request.side_effect = reject
        self.assertEqual(["PR #7: permission denied"], self.deliver())
        self.restore()
        self.assertEqual({}, load_copilot_review_cycles())

    def test_definite_rejection_restores_a_previous_retry_budget(self) -> None:
        prior = copilot_review_cycle("current-head", phase="ready", requester="fallback")
        save_copilot_review_cycles({"7": prior})
        self.commit(lambda: 0)
        self.request_error = CopilotReviewRequestRejected("permission denied")
        self.assertIn("permission denied", self.deliver()[0])
        self.assertEqual(prior, load_copilot_review_cycles()["7"])

    def test_head_change_after_reservation_cancels_without_consuming_a_slot(self) -> None:
        self.fetch_snapshot.side_effect = [
            self.snapshot, replace(self.snapshot, head_sha="next-head"),
        ]
        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({}, load_copilot_review_cycles())

    def test_missing_node_id_releases_the_unsent_reservation(self) -> None:
        self.fetch_snapshot.side_effect = [
            self.snapshot, replace(self.snapshot, node_id=""),
        ]
        commit = Mock(side_effect=self.commit)

        self.assertEqual(["PR #7: GitHub did not return a node ID for PR #7"], self.deliver(commit))
        self.request.assert_not_called()
        self.assertEqual({}, load_copilot_review_cycles())
        self.assertEqual(2, commit.call_count)

    def test_cancelled_head_reset_restores_the_preceding_budget(self) -> None:
        prior = copilot_review_cycle(
            "next-head", phase="limited", request_count=3, limit_reason="requests",
        )
        save_copilot_review_cycles({"7": prior})
        self.commit(lambda: 0)
        self.fetch_snapshot.side_effect = [
            self.snapshot, replace(self.snapshot, head_sha="next-head"),
        ]
        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({"7": prior}, load_copilot_review_cycles())

    def test_final_preflight_completes_cycle_without_charging_the_unsent_slot(self) -> None:
        for head in ("current-head", "previous-head"):
            with self.subTest(head=head):
                prior = copilot_review_cycle(head, phase="ready", request_count=2)
                save_copilot_review_cycles({"7": prior})
                self.enqueue()
                review = self.notice(body="No issues found.", head=head)
                if head == self.snapshot.head_sha:
                    self.fetch_snapshot.side_effect = [self.snapshot, self.snapshot]
                    self.fetch_reviews.side_effect = [[], [review]]
                else:
                    self.fetch_snapshot.side_effect = [
                        self.snapshot,
                        routing_snapshot({
                            "checks": [],
                            "pr": {"id": "PR_node", "state": "OPEN", "headRefOid": head},
                            "reviews": [review],
                        }),
                    ]
                    self.fetch_reviews.side_effect = [[]]

                self.assertEqual([], self.deliver())
                self.request.assert_not_called()
                self.restore()
                self.assertEqual({"7": replace(prior, phase="complete")}, load_copilot_review_cycles())

    def test_missing_fallback_credentials_do_not_reset_another_heads_budget(self) -> None:
        os.environ["COPILOT_REVIEW_FALLBACK_TOKEN"] = ""
        prior = copilot_review_cycle(
            "next-head", phase="limited", request_count=3, limit_reason="requests",
        )
        save_copilot_review_cycles({"7": prior})
        self.enqueue(quota_exhausted=True)
        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({"7": prior}, load_copilot_review_cycles())

    def test_mismatched_response_keeps_the_retry_on_the_preflight_head(self) -> None:
        prior = copilot_review_cycle("current-head", phase="ready", request_count=2)
        save_copilot_review_cycles({"7": prior})
        self.commit(lambda: 0)
        self.now = datetime(2026, 8, 16, 9, 59, 59, tzinfo=timezone.utc)
        self.requested_head = "next-head"
        self.assertEqual([], self.deliver())
        self.restore()
        uncertain = load_copilot_review_cycles()["7"]
        self.assertEqual("unknown", uncertain.phase)
        self.assertEqual(prior.head_sha, uncertain.head_sha)
        self.assertEqual(prior.request_count + 1, uncertain.request_count)
        self.assertEqual(prior.started_at, uncertain.started_at)
        self.assertEqual(format_ts(self.now), uncertain.sent_at)

        self.snapshot = replace(self.snapshot, head_sha="next-head")
        self.now += timedelta(minutes=1)
        self.reviews = [self.notice(body=ERROR_BODY)]
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()
        self.assertEqual(uncertain, load_copilot_review_cycles()["7"])

        self.reviews.append(self.notice(11, body="No issues found."))
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()
        complete = load_copilot_review_cycles()["7"]
        self.assertEqual("complete", complete.phase)
        self.assertEqual("next-head", complete.head_sha)

    def test_mismatched_response_blocks_a_later_head_until_the_send_times_out(self) -> None:
        prior = copilot_review_cycle(
            "previous-head", phase="limited", request_count=3, limit_reason="timeout",
            started_at="2026-08-16T04:00:00Z",
        )
        save_copilot_review_cycles({"7": prior})
        self.commit(lambda: 0)
        self.requested_head = prior.head_sha

        self.assertEqual([], self.deliver())
        uncertain = load_copilot_review_cycles()["7"]
        self.assertEqual("unknown", uncertain.phase)
        self.assertEqual(self.snapshot.head_sha, uncertain.head_sha)
        self.assertEqual(1, uncertain.request_count)
        self.assertEqual(format_ts(self.now), uncertain.started_at)

        self.requested_head = None
        self.snapshot = replace(self.snapshot, head_sha="next-head")
        self.now += timedelta(minutes=15, seconds=-1)
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()
        self.assertEqual(uncertain, load_copilot_review_cycles()["7"])

        self.now += timedelta(seconds=1)
        self.assertEqual([], self.deliver())
        self.assertEqual(2, self.request.call_count)
        self.assertEqual("next-head", load_copilot_review_cycles()["7"].head_sha)

    def test_per_request_send_time_follows_final_baseline_fetch(self) -> None:
        def fetch(*_args):
            self.now += timedelta(minutes=1)
            return []

        self.fetch_reviews.side_effect = fetch
        self.assertEqual([], self.deliver())
        cycle = load_copilot_review_cycles()["7"]
        self.assertEqual("2026-08-16T08:01:00+00:00", cycle.started_at)
        self.assertEqual("2026-08-16T08:02:00+00:00", cycle.sent_at)
        self.fetch_reviews.side_effect = lambda *_: self.reviews
        self.reviews = [self.notice(submitted_at="2026-08-16T08:01:30Z")]
        self.enqueue(quota_exhausted=True)
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()

    def test_expiry_during_reservation_prevents_rpc(self) -> None:
        self.assertEqual([], self.deliver())
        self.now += timedelta(hours=1, minutes=59)
        self.reviews = [self.notice(body=ERROR_BODY)]
        self.enqueue()

        def delayed(action):
            self.commit(action)
            self.now += timedelta(minutes=1)

        self.assertEqual([], self.deliver(delayed))
        self.request.assert_called_once()
        self.assertEqual("timeout", load_copilot_review_cycles()["7"].limit_reason)

    def test_ambiguous_retry_blocks_new_head_for_fifteen_minutes_after_send(self) -> None:
        self.assertEqual([], self.deliver())
        self.now += timedelta(hours=1, minutes=59)
        self.reviews = [self.notice(body=ERROR_BODY)]
        self.request_error = TransientGhError("lost response")
        self.enqueue()
        self.assertIn("lost response", self.deliver()[0])
        unknown = load_copilot_review_cycles()["7"]
        self.assertEqual("unknown", unknown.phase)

        self.snapshot = replace(self.snapshot, head_sha="next-head")
        self.request_error = None
        self.now += timedelta(minutes=1)
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.assertEqual(2, self.request.call_count)
        self.assertEqual(unknown, load_copilot_review_cycles()["7"])

        self.now += timedelta(minutes=14)
        self.assertEqual([], self.deliver())
        self.assertEqual(3, self.request.call_count)
        self.assertEqual("next-head", load_copilot_review_cycles()["7"].head_sha)

    def test_pending_request_and_current_coverage_do_not_duplicate_requests(self) -> None:
        self.reviews = [self.notice(body="No issues found.")]
        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({}, load_copilot_review_cycles())
        self.reviews = []
        self.snapshot = routing_snapshot(
            {"checks": [], "review_requests": [{
                "requestedReviewer": {"__typename": "Bot", "login": "copilot-pull-request-reviewer"},
            }], "pr": {
                "id": "PR_node", "state": "OPEN", "isDraft": False, "headRefOid": "current-head",
            }},
            copilot_request_fingerprint="accepted-fingerprint",
        )
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({}, load_copilot_review_cycles())

    def test_stale_failing_and_draft_intents_are_not_dispatched(self) -> None:
        snapshots = (
            replace(self.snapshot, copilot_request_fingerprint="new-fingerprint"),
            replace(self.snapshot, is_draft=True),
            replace(self.snapshot, has_conflicts=True),
            replace(self.snapshot, state="CLOSED"),
            replace(self.snapshot, checks=None),
            routing_snapshot(
                {"checks": [{"name": "build", "bucket": "fail"}], "pr": {
                    "id": "PR_node", "state": "OPEN", "isDraft": False, "headRefOid": "current-head",
                }},
                copilot_request_fingerprint="accepted-fingerprint",
            ),
        )
        for snapshot in snapshots:
            with self.subTest(snapshot=snapshot):
                self.snapshot = snapshot
                self.enqueue()
                self.assertEqual([], self.deliver())
                self.assertEqual({}, load_copilot_review_cycles())
        self.request.assert_not_called()

    def test_pending_checks_and_stale_reviews_allow_dispatch(self) -> None:
        self.snapshot = routing_snapshot(
            {"checks": [{"name": "build", "bucket": "pending"}], "pr": {
                "id": "PR_node", "state": "OPEN", "isDraft": False, "headRefOid": "current-head",
            }},
            copilot_request_fingerprint="accepted-fingerprint",
        )
        self.reviews = [self.notice(body="No issues found.", head="old-head")]
        self.enqueue()
        self.assertEqual([], self.deliver())
        self.request.assert_called_once()

    def test_earlier_dependency_bot_review_cancels_reserved_dispatch(self) -> None:
        self.snapshot = routing_snapshot(
            {"checks": [], "pr": {
                "id": "PR_node", "state": "OPEN", "isDraft": False,
                "headRefOid": "current-head",
                "author": {"__typename": "Bot", "login": "renovate"},
            }},
            copilot_request_fingerprint="accepted-fingerprint",
        )
        self.fetch_reviews.side_effect = [[], [self.notice(body="No issues found.", head="old-head")]]

        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({}, load_copilot_review_cycles())

    def test_missing_fallback_secret_releases_quota_head_but_not_later_heads(self) -> None:
        with patch.dict(os.environ, {"COPILOT_REVIEW_FALLBACK_TOKEN": ""}):
            self.reviews = [self.notice()]
            self.assertEqual([], self.deliver())
            self.request.assert_not_called()
            self.snapshot = replace(self.snapshot, head_sha="next-head")
            self.enqueue()
            self.assertEqual([], self.deliver())
        self.request.assert_called_once_with("PR_node")

    def test_rejected_fallback_recovers_after_its_secret_is_removed_and_restored(self) -> None:
        self.assertEqual([], self.deliver())
        self.now += timedelta(minutes=1)
        self.reviews = [self.notice()]
        self.enqueue(quota_exhausted=True)
        self.request_error = CopilotReviewRequestRejected("invalid fallback credential")
        self.assertIn("invalid fallback credential", self.deliver()[0])
        self.assertEqual(1, load_copilot_review_cycles()["7"].request_count)
        with patch.dict(os.environ, {"COPILOT_REVIEW_FALLBACK_TOKEN": ""}):
            self.now += timedelta(minutes=1)
            self.assertEqual([], self.deliver())
            self.restore()
            self.assertEqual("quota", load_copilot_review_cycles()["7"].limit_reason)
            self.now += timedelta(hours=5)
            self.enqueue(quota_exhausted=True)
            self.assertEqual([], self.deliver())
            self.assertEqual("quota", load_copilot_review_cycles()["7"].limit_reason)
            self.assertEqual(2, self.request.call_count)
        self.request_error = None
        self.enqueue(quota_exhausted=True)
        self.assertEqual([], self.deliver())
        self.request.assert_called_with("PR_node", token="request-token")
        self.assertEqual(3, self.request.call_count)
        accepted = load_copilot_review_cycles()["7"]
        self.assertEqual("accepted", accepted.phase)
        self.assertEqual(2, accepted.request_count)
        self.assertEqual(format_ts(self.now), accepted.started_at)

    def test_new_quota_notice_during_final_preflight_cancels_primary_dispatch(self) -> None:
        self.fetch_reviews.side_effect = [[], [self.notice()]]
        self.assertEqual([], self.deliver())
        self.request.assert_not_called()
        self.assertEqual({}, load_copilot_review_cycles())

    def test_invalid_review_baseline_fails_without_rpc(self) -> None:
        self.reviews = [self.notice(0)]
        self.assertIn("without a review ID", self.deliver()[0])
        self.request.assert_not_called()


class StaleRequestReasonTest(unittest.TestCase):
    FACTS = dashboard_facts(
        head_sha="current-head",
        copilot_request_fingerprint="accepted-fingerprint",
    )
    OPEN_PR = {"state": "OPEN", "isDraft": False}

    def reason(
        self,
        facts: DashboardFacts | None = None,
        pr: dict | None = None,
        current_head: str = "current-head",
        current_routing_fingerprint: str = "accepted-fingerprint",
        raw: dict | None = None,
    ) -> str:
        raw = dict({"checks": []} if raw is None else raw)
        raw["pr"] = {
            **(raw.get("pr") or {}),
            **(self.OPEN_PR if pr is None else pr),
            "headRefOid": current_head,
        }
        snapshot = routing_snapshot(
            raw,
            copilot_request_fingerprint=current_routing_fingerprint,
        )
        return stale_request_reason(
            self.FACTS if facts is None else facts,
            snapshot,
        )

    def test_current_request_is_not_stale(self) -> None:
        self.assertEqual("", self.reason())

    def test_reports_closed_pull_request(self) -> None:
        self.assertEqual(
            "pull request state is 'CLOSED'",
            self.reason(pr={"state": "CLOSED"}),
        )

    def test_reports_draft_pull_request(self) -> None:
        self.assertEqual(
            "pull request is a draft",
            self.reason(pr={"state": "OPEN", "isDraft": True}),
        )

    def test_reports_advanced_head(self) -> None:
        self.assertEqual(
            "head is new-head but current-head was observed",
            self.reason(current_head="new-head"),
        )

    def test_reports_missing_observed_fingerprint(self) -> None:
        self.assertEqual(
            "no routing fingerprint was observed",
            self.reason(facts=replace(self.FACTS, copilot_request_fingerprint="")),
        )

    def test_reports_unavailable_check_results(self) -> None:
        self.assertEqual(
            "required check results are unavailable",
            self.reason(raw={}),
        )

    def test_reports_failing_required_checks(self) -> None:
        self.assertEqual(
            "required checks are failing: build",
            self.reason(
                raw={
                    "checks": [
                        {"name": "build", "bucket": "fail"},
                        {"name": "lint", "bucket": "pass"},
                    ],
                },
            ),
        )

    def test_pending_required_checks_do_not_make_a_request_stale(self) -> None:
        # The request is sent while the checks are still running, so pending
        # ones are not a reason to discard it.
        self.assertEqual(
            "",
            self.reason(
                raw={
                    "checks": [
                        {"name": "build", "bucket": "pending"},
                        {"name": "lint", "bucket": "pass"},
                    ],
                },
            ),
        )

    def test_request_recorded_while_pending_is_stale_after_action_required(
        self,
    ) -> None:
        # The unchanged fingerprint models a request recorded while this check
        # was pending because check results are not part of that fingerprint.
        self.assertEqual(
            "required checks are failing: build",
            self.reason(
                raw={
                    "checks": [
                        {"name": "build", "bucket": "action_required"},
                        {"name": "lint", "bucket": "pass"},
                    ],
                },
            ),
        )

    def test_summarizes_long_lists_of_failing_checks(self) -> None:
        self.assertEqual(
            "required checks are failing: a, b, c and 2 more",
            self.reason(
                raw={
                    "checks": [
                        {"name": name, "bucket": "fail"}
                        for name in ("e", "d", "c", "b", "a")
                    ],
                },
            ),
        )

    def test_fingerprint_mismatch_reports_component_digests(self) -> None:
        reason = self.reason(current_routing_fingerprint="new-fingerprint")

        self.assertIn(
            "routing fingerprint is new-fingerprint but accepted-fingerprint "
            "was observed; components ",
            reason,
        )
        for component in (
            "base_branch",
            "issue_comments",
            "pr_text",
            "review_comments",
            "review_requests",
            "reviews",
            "review_threads",
        ):
            self.assertIn(component, reason)
        self.assertNotIn("checks", reason)


if __name__ == "__main__":
    unittest.main()