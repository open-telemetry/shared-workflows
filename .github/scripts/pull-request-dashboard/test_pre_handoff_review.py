from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from author_nudge import plan_nudge
from classification_policy import (
    ActionDecision,
    ClassificationSuccess,
    DiscussionAction,
    DiscussionClassifications,
    DiscussionIdentity,
    DiscussionKind,
)
from classification_test_support import FakeClassificationOperation
from copilot_review import COPILOT_ERROR_BODY
from dashboard_contracts import (
    CopilotReviewCycle,
    DashboardFacts,
    DashboardRoute,
    DashboardState,
    DraftReviewIntent,
    StoredDashboardResult,
)
from dashboard_override import render_command_reply
from dashboard_state_update import accept_dashboard_update, prepare_dashboard_update
from dashboard_test_support import (
    actor,
    check_source,
    copilot_review_cycle,
    issue_comment,
    pull_request_metadata,
    pull_request_source,
    review_request,
    review_source,
    review_thread,
    review_thread_comment,
    stored_dashboard_result,
)
from github_cli import GhCommandError, TransientGhError
from pre_handoff_review import AUTO_REVIEW_MARKER, dispatch_reviews, load_review_dispatches
from pull_request_evaluation import (
    PullRequestEvaluationConfig,
    PullRequestEvaluationInput,
    evaluate_pull_request,
)
from pull_request_source import normalize_reviews
from routing_snapshot import RoutingSnapshot, fetch_routing_snapshot
from state import (
    decode_dashboard_state,
    encode_dashboard_state,
    load_copilot_review_cycles,
    load_dashboard_state_cache,
    record_copilot_review_cycle_observations,
    save_copilot_review_cycles,
    save_dashboard_state_cache,
)


NOW = datetime(2026, 8, 16, 12, tzinfo=timezone.utc)


class PreHandoffEvaluationTest(unittest.IsolatedAsyncioTestCase):
    config = PullRequestEvaluationConfig(
        repo="open-telemetry/example", owner="open-telemetry", repo_name="example",
        approver_logins=frozenset({"approver"}), classifier_model="test",
        required_approvals=1, pre_handoff_review_branches=frozenset({"main"}),
    )

    async def evaluate(self, source, input=None, config=None, classifications=None, *, now=NOW):
        with (
            patch("pull_request_evaluation.fetch_pull_request_source", return_value=source),
            patch("pull_request_evaluation.utc_now", return_value=now),
            patch("routing_decision.utc_now", return_value=now),
        ):
            return await evaluate_pull_request(
                config or self.config,
                input or PullRequestEvaluationInput(7),
                FakeClassificationOperation(classifications),
            )

    async def test_waits_only_after_required_checks_and_clean_copilot_review(self):
        config = replace(self.config, require_clean_copilot_review_branches=frozenset({"main"}))
        copilot = review_source(actor=actor("copilot-pull-request-reviewer[bot]"))
        for checks, reviews, waits in (
            ((check_source(bucket="pending"),), (copilot,), False),
            ((), (), False),
            ((), (copilot,), True),
        ):
            with self.subTest(checks=checks, reviews=reviews):
                result = await self.evaluate(pull_request_source(checks=checks, reviews=reviews), config=config)
                self.assertEqual(result.route, DashboardRoute.AUTHOR)
                self.assertEqual(result.facts.pre_handoff_review_pending, waits)

        opted_out = await self.evaluate(
            pull_request_source(), config=replace(self.config, pre_handoff_review_branches=frozenset()),
        )
        self.assertEqual(opted_out.route, DashboardRoute.APPROVER)
        self.assertFalse(opted_out.facts.pre_handoff_review_pending)

    async def test_dispatch_timeout_schedules_first_dashboard_review_regardless_of_pending_status(self):
        requests = (review_request("copilot", requested_at="2026-08-16T11:55:00Z"),)
        for phase, sent_at, before_deadline in (
            ("accepted", "2026-08-16T10:00:00Z", "2026-08-16T10:00:01Z"),
            ("unknown", "2026-08-16T11:45:00Z", "2026-08-16T11:45:01Z"),
        ):
            for pending in ((), requests):
                with self.subTest(phase=phase, pending=bool(pending)):
                    config = replace(
                        self.config, require_clean_copilot_review_branches=frozenset({"main"}),
                        copilot_review_cycle=copilot_review_cycle(phase=phase, sent_at=before_deadline),
                    )
                    source = pull_request_source(review_requests=pending)
                    before = await self.evaluate(source, config=config)
                    self.assertFalse(before.facts.pre_handoff_review_pending)
                    self.assertTrue(before.facts.copilot_review_request_in_flight)
                    self.assertFalse(before.facts.copilot_review_request_needed)

                    deadline_config = replace(
                        config, copilot_review_cycle=copilot_review_cycle(phase=phase, sent_at=sent_at),
                    )
                    after = await self.evaluate(source, config=deadline_config)
                    self.assertTrue(after.facts.pre_handoff_review_pending)
                    self.assertTrue(after.facts.copilot_gate_expired)
                    self.assertFalse(after.facts.copilot_review_request_needed)

                    pending_ci = await self.evaluate(pull_request_source(
                        checks=(check_source(bucket="pending"),), review_requests=pending,
                    ), config=deadline_config)
                    self.assertEqual(DashboardRoute.AUTHOR, pending_ci.route)
                    self.assertFalse(pending_ci.facts.pre_handoff_review_pending)
                    self.assertTrue(pending_ci.facts.copilot_gate_expired)
                    self.assertFalse(pending_ci.facts.ci_gate_expired)

    async def test_conflicts_reset_handoff_clock_without_resetting_dispatch_deadline(self):
        self.isolate_journal()
        config = replace(
            self.config, require_clean_copilot_review_branches=frozenset({"main"}),
            pre_handoff_review_branches=frozenset(),
        )
        cycle = copilot_review_cycle(sent_at="2026-08-16T10:00:00Z")
        save_copilot_review_cycles({"7": cycle})
        held = await self.evaluate_and_checkpoint(
            pull_request_source(), config, NOW - timedelta(minutes=45),
        )
        self.assertTrue(held.facts.route_held_for_gates)
        self.assertIsNotNone(held.facts.route_held_since)
        conflicted = pull_request_source(pull_request=pull_request_metadata(mergeable="CONFLICTING"))
        conflict = await self.evaluate_and_checkpoint(
            conflicted, config, NOW - timedelta(minutes=15), held,
        )
        self.assertIsNone(conflict.facts.route_held_since)
        self.assertEqual(cycle, load_copilot_review_cycles()["7"])

        result = await self.evaluate_and_checkpoint(conflicted, config, NOW, conflict)
        self.assertEqual("timeout", load_copilot_review_cycles()["7"].limit_reason)
        self.assertIsNone(result.facts.route_held_since)
        self.assertFalse(result.facts.copilot_review_request_needed)

        released = await self.evaluate_and_checkpoint(
            pull_request_source(), config, NOW + timedelta(minutes=1), result,
        )
        self.assertEqual(DashboardRoute.APPROVER, released.route)
        self.assertTrue(released.facts.copilot_gate_expired)
        self.assertFalse(released.facts.copilot_review_request_needed)

        no_dispatch = replace(config, copilot_review_cycle=None)
        result = await self.evaluate(conflicted, config=no_dispatch)
        self.assertFalse(result.facts.copilot_review_request_needed)

    async def test_copilot_retry_keeps_handoff_on_hold_until_dispatch_deadline(self):
        config = replace(self.config, require_clean_copilot_review_branches=frozenset({"main"}))
        initial = await self.evaluate(
            pull_request_source(), config=config, now=NOW - timedelta(hours=2),
        )
        self.assertEqual(DashboardRoute.AUTHOR, initial.route)
        self.assertTrue(initial.facts.copilot_review_request_needed)
        self.assertEqual("2026-08-16T10:00:00+00:00", initial.facts.route_held_since)
        cycle = copilot_review_cycle(
            started_at="2026-08-16T10:05:00Z", sent_at="2026-08-16T10:05:00Z",
        )

        source = pull_request_source(reviews=(review_source(
            actor=actor("copilot-pull-request-reviewer[bot]"), body=COPILOT_ERROR_BODY,
            submitted_at="2026-08-16T12:00:30Z",
        ),))
        for dashboard_review_enabled in (False, True):
            with self.subTest(dashboard_review_enabled=dashboard_review_enabled):
                settings = replace(
                    config, copilot_review_cycle=cycle,
                    pre_handoff_review_branches=(
                        config.pre_handoff_review_branches if dashboard_review_enabled else frozenset()
                    ),
                )
                retry = await self.evaluate(
                    source, PullRequestEvaluationInput(7, StoredDashboardResult.from_evaluation(initial)),
                    config=settings, now=NOW + timedelta(minutes=1),
                )
                self.assertFalse(retry.facts.pre_handoff_review_pending)
                self.assertEqual(DashboardRoute.AUTHOR, retry.route)
                self.assertTrue(retry.facts.copilot_review_request_needed)
                self.assertFalse(retry.facts.copilot_gate_expired)
                self.assertFalse(retry.facts.pre_handoff_review_since)

                retry_update = retry.facts.copilot_review_cycle_update
                self.assertIsNotNone(retry_update)
                expired = await self.evaluate(
                    source, PullRequestEvaluationInput(7, StoredDashboardResult.from_evaluation(retry)),
                    config=replace(settings, copilot_review_cycle=retry_update.after),
                    now=NOW + timedelta(minutes=5),
                )
                self.assertTrue(expired.facts.copilot_gate_expired)
                self.assertFalse(expired.facts.copilot_review_request_needed)
                self.assertEqual(dashboard_review_enabled, expired.facts.pre_handoff_review_pending)
                self.assertEqual(
                    DashboardRoute.AUTHOR if dashboard_review_enabled else DashboardRoute.APPROVER,
                    expired.route,
                )

    async def test_inactive_copilot_cycle_uses_the_routing_clock(self):
        source = pull_request_source()
        head = source.pull_request.head_sha
        previous = stored_dashboard_result(7, facts=DashboardFacts(
            head_sha=head, route_held_since="2026-08-16T10:00:00Z",
        ))
        for cycle in (
            CopilotReviewCycle(head),
            copilot_review_cycle(head, phase="limited", request_count=3, limit_reason="requests"),
        ):
            with self.subTest(cycle=cycle):
                result = await self.evaluate(
                    source, PullRequestEvaluationInput(7, previous_result=previous),
                    config=replace(
                        self.config, require_clean_copilot_review_branches=frozenset({"main"}),
                        copilot_review_cycle=cycle,
                    ),
                )
                self.assertTrue(result.facts.copilot_gate_expired)
                self.assertTrue(result.facts.pre_handoff_review_pending)

    async def test_result_needs_bot_identity_and_all_review_threads_before_handoff(self):
        bot = actor("otelbot[bot]")
        (review,) = normalize_reviews([{
            "fullDatabaseId": "42",
            "author": {"login": "otelbot", "__typename": "Bot"},
            "comments": {"totalCount": 1},
            "state": "COMMENTED",
            "body": AUTO_REVIEW_MARKER,
            "submittedAt": NOW.isoformat(),
        }])
        initial = await self.evaluate(pull_request_source(
            issue_comments=(issue_comment(body=AUTO_REVIEW_MARKER),),
            reviews=(review,),
        ))
        self.assertTrue(initial.facts.pre_handoff_review_pending)

        thread = review_thread(comments=(review_thread_comment(actor=bot, review_id=review.database_id),))
        classifications = DiscussionClassifications(
            review_threads=(
                ClassificationSuccess(
                    DiscussionIdentity(thread.node_id, DiscussionKind.REVIEW_THREAD),
                    ActionDecision(DiscussionAction.AUTHOR, "fix the finding"),
                ),
            ),
            top_level_items=(),
            top_level_author_comments=(),
        )
        findings = await self.evaluate(
            pull_request_source(reviews=(review,), review_threads=(thread,)),
            classifications=classifications,
        )
        self.assertEqual(findings.route, DashboardRoute.AUTHOR)
        self.assertFalse(findings.facts.pre_handoff_review_pending)
        self.assertEqual(findings.facts.author_action_review_thread_urls, (thread.comments[0].url,))

        clear = await self.evaluate(pull_request_source(
            issue_comments=(issue_comment(actor=bot, body=AUTO_REVIEW_MARKER),),
        ))
        self.assertEqual(clear.route, DashboardRoute.APPROVER)

    def isolate_journal(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("state._state_dir", Path(directory)))
        self.enterContext(patch("state._using_delivery_state", False))

    async def evaluate_and_checkpoint(self, source, config, now, previous=None):
        result = await self.evaluate(
            source, PullRequestEvaluationInput(7, previous), config=replace(
                config, copilot_review_cycle=load_copilot_review_cycles()["7"],
            ), now=now,
        )
        stored = StoredDashboardResult.from_evaluation(result)
        save_dashboard_state_cache(DashboardState(results=(stored,)))
        record_copilot_review_cycle_observations()
        return stored

    async def test_restored_fallback_window_expires_even_if_copilot_stays_pending(self):
        self.isolate_journal()
        config = replace(
            self.config, require_clean_copilot_review_branches=frozenset({"main"}),
            pre_handoff_review_branches=frozenset(), copilot_review_fallback_available=True,
        )
        source = pull_request_source(review_requests=(review_request("copilot"),))
        cycle = copilot_review_cycle(phase="limited", limit_reason="quota")
        save_copilot_review_cycles({"7": cycle})
        restored_at = NOW.replace(hour=9)
        previous = None
        for now, expected_route, expired in (
            (restored_at, DashboardRoute.AUTHOR, False),
            (restored_at + timedelta(hours=2, seconds=-1), DashboardRoute.AUTHOR, False),
            (restored_at + timedelta(hours=2), DashboardRoute.APPROVER, True),
            (restored_at + timedelta(hours=2, minutes=5), DashboardRoute.APPROVER, True),
            (NOW.replace(hour=15), DashboardRoute.APPROVER, True),
        ):
            with self.subTest(now=now):
                previous = await self.evaluate_and_checkpoint(source, config, now, previous)
                saved = load_copilot_review_cycles()["7"]
                self.assertEqual(restored_at.isoformat(), saved.started_at)
                self.assertEqual("fallback", saved.requester)
                self.assertEqual(cycle.request_count, saved.request_count)
                self.assertEqual("timeout" if expired else "", saved.limit_reason)
                self.assertEqual(expected_route, previous.route)
                self.assertEqual(expired, previous.facts.copilot_gate_expired)
                self.assertFalse(previous.facts.copilot_review_request_needed)

    async def test_interrupted_reservation_stays_expired_when_ci_clears(self):
        self.isolate_journal()
        config = replace(
            self.config, require_clean_copilot_review_branches=frozenset({"main"}),
            pre_handoff_review_branches=frozenset(),
        )
        reservation = copilot_review_cycle(
            phase="sending", sent_at="", reserved_at="2026-08-16T08:00:00Z",
        )
        save_copilot_review_cycles({"7": reservation})
        held = await self.evaluate_and_checkpoint(
            pull_request_source(checks=(check_source(bucket="pending"),)),
            config, NOW.replace(hour=8, minute=15),
        )
        self.assertEqual(DashboardRoute.AUTHOR, held.route)
        self.assertTrue(held.facts.copilot_gate_expired)
        self.assertFalse(held.facts.ci_gate_expired)
        timeout = replace(reservation, phase="limited", limit_reason="timeout")
        self.assertEqual(timeout, load_copilot_review_cycles()["7"])

        pending = pull_request_source(review_requests=(
            review_request("copilot", requested_at="2026-08-16T08:05:00Z"),
        ))
        now = NOW.replace(hour=8, minute=20)
        released = await self.evaluate_and_checkpoint(pending, config, now, held)
        self.assertEqual(DashboardRoute.APPROVER, released.route)
        self.assertTrue(released.facts.copilot_gate_expired)
        self.assertFalse(released.facts.copilot_review_request_needed)
        self.assertEqual(timeout, load_copilot_review_cycles()["7"])

    async def test_timeout_and_failed_dispatch_release_handoff_without_another_attempt(self):
        for started in ("failed", (NOW - timedelta(hours=4)).isoformat()):
            with self.subTest(started=started):
                result = await self.evaluate(
                    pull_request_source(), PullRequestEvaluationInput(7, automatic_review_started_at=started),
                )
                self.assertEqual(result.route, DashboardRoute.APPROVER)
                self.assertFalse(result.facts.pre_handoff_review_pending)

    async def test_review_wait_keeps_the_author_reminder_clock(self):
        prior = stored_dashboard_result(7, facts=DashboardFacts(author_nudge_episode_id="old-episode"))
        waiting = await self.evaluate(
            pull_request_source(), PullRequestEvaluationInput(7, previous_result=prior),
        )
        held = stored_dashboard_result(7, waiting.route, facts=waiting.facts)
        self.assertTrue(held.facts.pre_handoff_review_pending)
        self.assertEqual(held.facts.author_nudge_episode_id, "old-episode")

        with patch.dict("os.environ", {"AUTHOR_REMINDER_AFTER_BUSINESS_DAYS": "5"}):
            for nudged_at, due in (("", True), ("2026-08-10T12:00:00+00:00", False)):
                with self.subTest(nudged_at=nudged_at):
                    reminder = {
                        "episode_id": "old-episode",
                        "waiting_since": "2026-08-03T12:00:00+00:00",
                        "nudged_at": nudged_at,
                    }
                    self.assertEqual(plan_nudge(held, reminder, NOW), (due, reminder))

    async def test_old_handoffs_stay_skipped_but_manual_commands_can_repeat(self):
        reviewer_result = stored_dashboard_result(7, DashboardRoute.APPROVER)
        state = DashboardState(results=(reviewer_result,)).with_draft(7).with_result(7, None)
        restored = decode_dashboard_state(encode_dashboard_state(state))
        self.assertIn(7, restored.reviewer_handoffs)
        comments = tuple(issue_comment(database_id=number, body="/dashboard review", actor=actor(login))
                         for number, login in ((30, "approver"), (31, "AUTHOR"), (32, "approver"), (33, "outsider")))
        source = pull_request_source(issue_comments=comments)
        evaluation_input = PullRequestEvaluationInput(
            7, already_handed_to_reviewers=7 in restored.reviewer_handoffs,
            dispatched_review_commands=frozenset({"30"}),
        )
        result = await self.evaluate(source, evaluation_input)
        self.assertEqual(result.route, DashboardRoute.APPROVER)
        self.assertFalse(result.facts.pre_handoff_review_pending)
        self.assertEqual(result.facts.manual_review_commands, ("32",))
        self.assertEqual([reply.comment_id for reply in result.facts.dashboard_command_replies], [31, 33])
        self.assertIn("Only a member of an approving team can use", render_command_reply(result.facts.dashboard_command_replies[0]))

        own_pr = await self.evaluate(
            source, evaluation_input,
            config=replace(self.config, approver_logins=frozenset({"author", "approver"})),
        )
        self.assertEqual(own_pr.facts.manual_review_commands, ("31", "32"))
        self.assertEqual([reply.comment_id for reply in own_pr.facts.dashboard_command_replies], [33])

    async def test_review_commands_use_repo_opt_in_not_target_branch(self):
        comment = issue_comment(database_id=32, body="/dashboard review", actor=actor("approver"))
        pr = pull_request_metadata(base_branch="release")
        result = await self.evaluate(pull_request_source(pull_request=pr, issue_comments=(comment,)))
        self.assertEqual(result.facts.manual_review_commands, ("32",))
        self.assertFalse(result.facts.pre_handoff_review_pending)

        opted_out = await self.evaluate(
            pull_request_source(pull_request=pr, issue_comments=(comment,)),
            config=replace(self.config, pre_handoff_review_branches=frozenset()),
        )
        self.assertEqual(opted_out.facts.manual_review_commands, ())
        self.assertIsNone(await self.evaluate(
            pull_request_source(pull_request=replace(pr, state="CLOSED"), issue_comments=(comment,)),
        ))

    async def test_draft_command_is_accepted_without_routing_the_pr(self):
        pr = {
            "id": "PR_7", "number": 7, "state": "OPEN", "isDraft": True,
            "headRefOid": "a" * 40, "baseRefOid": "b" * 40, "baseRefName": "release",
        }
        comments = [{"id": 32, "body": "/dashboard review", "user": {"login": "approver", "__typename": "User"}}]
        with (
            patch("pull_request_source.gh_pr_view", return_value=pr),
            patch("pull_request_source.fetch_pr_issue_comments", return_value=comments) as fetch_comments,
        ):
            result = await evaluate_pull_request(
                self.config, PullRequestEvaluationInput(7), FakeClassificationOperation(),
            )
            snapshot = fetch_routing_snapshot(self.config.repo, 7, include_draft_comments=True)
        self.assertEqual(fetch_comments.call_count, 2)
        state = DashboardState()
        update = prepare_dashboard_update(state, {7}, 7).with_evaluated_result(result)
        accepted = accept_dashboard_update(update, state).dashboard_state
        restored = decode_dashboard_state(encode_dashboard_state(accepted))
        self.assertTrue(restored.is_draft(7))
        self.assertIsNone(restored.result_for(7))
        self.assertEqual(restored.draft_review_intents[7], DraftReviewIntent(
            "a" * 40, snapshot.routing_input_fingerprint, ("32",),
        ))
        self.assertEqual(snapshot.base_sha, "b" * 40)
        self.assertFalse(restored.with_result(7, None).draft_review_intents)


class DispatchReviewTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(directory)
        self.enterContext(patch.dict("os.environ", {"GITHUB_TOKEN": "fake"}))
        self.enterContext(patch("pre_handoff_review.state_dir", return_value=self.directory))
        self.accepted = self.enterContext(patch("pre_handoff_review.load_dashboard_state_cache"))
        self.snapshot = self.enterContext(patch("pre_handoff_review.fetch_routing_snapshot"))
        self.post = self.enterContext(patch("pre_handoff_review.run_gh_json"))
        self.facts = DashboardFacts(
            head_sha="a" * 40, routing_input_fingerprint="observed",
            pre_handoff_review_pending=True, manual_review_commands=("14",),
        )
        self.accepted.return_value = DashboardState(
            results=(stored_dashboard_result(7, DashboardRoute.AUTHOR, facts=self.facts),),
        )
        self.snapshot.return_value = RoutingSnapshot(
            state="OPEN", is_draft=False, node_id="PR_7", head_sha=self.facts.head_sha,
            checks=(), review_requests=(), review_threads=(), routing_input_fingerprint="observed",
            copilot_request_fingerprint="", copilot_request_component_digests={},
            base_sha="b" * 40,
        )

    def dispatch(self):
        return dispatch_reviews("open-telemetry/example", 7, lambda update: update())

    def test_reserves_before_dispatch_and_never_retries_uncertain_sends(self):
        def send(*args, **kwargs):
            payload = json.loads(kwargs["input_text"])
            request = payload["client_payload"]["request"]
            self.assertIn(request, ("auto", "comment-14"))
            self.assertIn(f"7:{request.removeprefix('comment-')}", load_review_dispatches(self.directory))
            self.assertEqual(payload["client_payload"]["head"], self.facts.head_sha)
            self.assertEqual(payload["client_payload"]["base"], "b" * 40)
            self.assertFalse(kwargs["retry"])
            if request == "auto":
                raise TransientGhError("timed out after sending")

        self.post.side_effect = send
        self.assertEqual(self.dispatch(), ["PR #7: timed out after sending"])
        self.assertEqual(self.dispatch(), [])
        self.assertEqual(self.post.call_count, 2)

    def test_accepted_draft_intent_dispatches_only_manual_review(self):
        self.snapshot.return_value = replace(self.snapshot.return_value, is_draft=True)
        self.accepted.return_value = DashboardState().with_draft(
            7, DraftReviewIntent(self.facts.head_sha, self.facts.routing_input_fingerprint, ("14",)),
        )
        self.assertEqual(self.dispatch(), [])
        payload = json.loads(self.post.call_args.kwargs["input_text"])["client_payload"]
        self.assertEqual(payload["request"], "comment-14")
        self.assertEqual(payload["base"], "b" * 40)
        self.snapshot.assert_called_once_with(
            "open-telemetry/example", 7, non_blocking_check_patterns=(), include_draft_comments=True,
        )
        self.assertEqual(set(load_review_dispatches(self.directory)), {"7:14"})

    def test_legacy_accepted_state_discards_old_manual_review_authorization(self):
        data = encode_dashboard_state(self.accepted.return_value)
        path = self.directory / "dashboard-routing-state.json"
        path.write_text(json.dumps({**data, "version": 33}), encoding="utf-8")
        with patch("state.dashboard_state_path", return_value=path):
            self.accepted.return_value = load_dashboard_state_cache()
        self.assertEqual(self.dispatch(), [])
        self.post.assert_called_once()
        self.assertEqual(json.loads(self.post.call_args.kwargs["input_text"])["client_payload"]["request"], "auto")

    def test_authorized_manual_command_survives_an_unrelated_pr_refresh(self):
        data = encode_dashboard_state(self.accepted.return_value)
        state = decode_dashboard_state({**data, "version": 34})
        updated = state.with_result(8, stored_dashboard_result(8))
        self.accepted.return_value = decode_dashboard_state(encode_dashboard_state(updated))
        self.assertEqual(self.dispatch(), [])
        self.assertEqual(set(load_review_dispatches(self.directory)), {"7:auto", "7:14"})

    def test_missing_base_does_not_consume_dispatch_attempts(self):
        self.snapshot.return_value = replace(self.snapshot.return_value, base_sha="")
        self.assertEqual(self.dispatch(), ["PR #7: cannot dispatch a review without a full base SHA"])
        self.post.assert_not_called()
        self.assertEqual(load_review_dispatches(self.directory), {})

    def test_stale_snapshot_does_not_consume_attempt_and_rejection_is_terminal(self):
        snapshot = self.snapshot.return_value
        self.snapshot.return_value = replace(snapshot, head_sha="b" * 40)
        self.assertEqual(self.dispatch(), [])
        self.post.assert_not_called()
        self.assertEqual(load_review_dispatches(self.directory), {})
        self.snapshot.return_value = snapshot
        self.post.side_effect = GhCommandError("denied", stderr="gh: Forbidden (HTTP 403)")

        self.assertEqual(self.dispatch(), ["PR #7: denied", "PR #7: denied"])
        self.assertEqual(load_review_dispatches(self.directory), {"7:auto": "failed", "7:14": "failed"})
        self.assertEqual(self.dispatch(), [])
        self.assertEqual(self.post.call_count, 2)
