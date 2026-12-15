from __future__ import annotations

import hashlib
import json
import unittest
from unittest.mock import patch

from classification_policy import (
    ActionDecision,
    ClassificationDiagnostics,
    ClassificationDiscussion,
    ClassificationFailure,
    ClassificationSuccess,
    DiscussionAction,
    DiscussionComment,
    DiscussionIdentity,
    DiscussionKind,
    RawModelResponse,
    Verdict,
    VerdictContract,
    VerdictDecision,
    VerdictModelRequest,
    cached_classification_record,
    classification_result_from_cache_record,
    classification_result_to_record,
    discussion_cache_key,
    map_verdict_result,
    prepare_praise_candidates,
    render_prompt_inputs,
    render_verdict_prompt,
    resolve_review_thread_policy,
    resolve_verdict_response,
)


def discussion(
    discussion_id: str,
    kind: DiscussionKind,
    body: str,
    *,
    actor_role: str = "approver",
    requester: str = "",
    pr_author: str = "",
) -> ClassificationDiscussion:
    return ClassificationDiscussion(
        DiscussionIdentity(discussion_id, kind),
        (
            DiscussionComment(
                "2026-01-02T03:04:05Z",
                actor_role,
                body,
            ),
        ),
        requester=requester,
        pr_author=pr_author,
    )


class PromptCompatibilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.review = discussion(
            "feedback-1",
            DiscussionKind.REVIEW_THREAD,
            "@Maintainer, please check this",
            requester="alice",
            pr_author="bob",
        )
        self.thread = discussion(
            "thread-1",
            DiscussionKind.REVIEW_THREAD,
            "LGTM",
        )

    def test_prompt_bytes_match_expected_templates(self) -> None:
        prompts = {
            "praise": render_verdict_prompt(
                [self.thread],
                VerdictContract.PRAISE,
            ),
        }

        self.assertEqual(
            {
                name: (
                    len(prompt),
                    hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                )
                for name, prompt in prompts.items()
            },
            {
                "praise": (
                    2116,
                    "35032fc11bd7a88a3471d3dd740712920ec61fae66346fab727402449b6fb127",
                ),
            },
        )

    def test_sdk_cache_keys_do_not_reuse_cli_classifications(self) -> None:
        self.assertNotEqual(
            discussion_cache_key(
                self.review,
                "gpt-test",
                verdict_contract=VerdictContract.REVIEWER_FEEDBACK,
            ),
            "c0bae7b1e460f5d7edd0b23e6193f5413a4dd2aee05cffe9d9c8ebc40ca0c8fb",
        )
        self.assertNotEqual(
            discussion_cache_key(
                self.thread,
                "gpt-test",
                verdict_contract=VerdictContract.PRAISE,
            ),
            "76e534a013fc212856acbebd3c1897aa2c27daa6a69c6c8bee02e2d11b7bb2fd",
        )

    def test_system_prompt_and_execution_version_invalidate_each_classifier(self) -> None:
        for item, kwargs in (
            (self.review, {"verdict_contract": VerdictContract.REVIEWER_FEEDBACK}),
            (self.thread, {"verdict_contract": VerdictContract.PRAISE}),
            (self.thread, {"verdict_contract": VerdictContract.AUTHOR_REPLY}),
        ):
            original = discussion_cache_key(item, "model", **kwargs)
            for setting in ("CLASSIFIER_SYSTEM_PROMPT", "CLASSIFIER_EXECUTION_VERSION"):
                with self.subTest(setting=setting, kwargs=kwargs):
                    with patch(f"classification_policy.{setting}", "changed"):
                        self.assertNotEqual(original, discussion_cache_key(item, "model", **kwargs))
            self.assertEqual(original, discussion_cache_key(item, "model", **kwargs))

    def test_author_reply_prompt_distinguishes_current_pr_work(self) -> None:
        prompt = render_verdict_prompt(
            [self.thread],
            VerdictContract.AUTHOR_REPLY,
        )

        self.assertIn(
            "Classify based on where the remaining work belongs",
            prompt,
        )
        self.assertIn(
            '"I\'ll make this change later in this PR." is deferral',
            prompt,
        )
        self.assertIn(
            '"Let\'s defer this to a follow-up PR." is complete',
            prompt,
        )

    def test_reviewer_feedback_prompt_assigns_unresolved_defects_to_author(
        self,
    ) -> None:
        item = discussion(
            "still-failing",
            DiscussionKind.REVIEW_THREAD,
            "The test is unfortunately still failing here.",
            requester="reviewer",
            pr_author="author",
        )

        prompt = render_verdict_prompt(
            [item],
            VerdictContract.REVIEWER_FEEDBACK,
        )

        self.assertIn(
            "defect is author_action even without a request to fix it.",
            prompt,
        )
        self.assertIn(
            '"body": "The test is unfortunately still failing here."',
            prompt,
        )

    def test_reviewer_prompt_change_invalidates_only_its_cached_verdicts(
        self,
    ) -> None:
        review_key = discussion_cache_key(
            self.review,
            "gpt-test",
            verdict_contract=VerdictContract.REVIEWER_FEEDBACK,
        )
        praise_key = discussion_cache_key(
            self.thread,
            "gpt-test",
            verdict_contract=VerdictContract.PRAISE,
        )

        with patch(
            "classification_policy.REVIEWER_FEEDBACK_PROMPT_TEMPLATE",
            "changed reviewer policy",
        ):
            changed_review_key = discussion_cache_key(
                self.review,
                "gpt-test",
                verdict_contract=VerdictContract.REVIEWER_FEEDBACK,
            )
            unchanged_praise_key = discussion_cache_key(
                self.thread,
                "gpt-test",
                verdict_contract=VerdictContract.PRAISE,
            )

        self.assertNotEqual(review_key, changed_review_key)
        self.assertEqual(praise_key, unchanged_praise_key)

    def test_unknown_discussion_kind_names_the_record(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "discussion 'feedback-1' has unknown "
            "discussion_kind 'unknown-kind'",
        ):
            ClassificationDiscussion.from_record({
                "discussion_id": "feedback-1",
                "discussion_kind": "unknown-kind",
            })

    def test_rendered_prompt_must_fit_after_truncation(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "rendered prompt exceeds max_prompt_chars=10 after truncation",
        ):
            render_prompt_inputs(
                [],
                "xxxxxxxxxxxxxxxxxxxx{discussions}",
                max_prompt_chars=10,
            )


class ResultProjectionCompatibilityTest(unittest.TestCase):
    identity = DiscussionIdentity(
        "feedback-1",
        DiscussionKind.REVIEW_THREAD,
    )

    def test_success_projection_matches_the_dashboard_record(self) -> None:
        result = ClassificationSuccess(
            self.identity,
            ActionDecision(DiscussionAction.AUTHOR, "Needs a reply."),
            cli_call=True,
            since="2026-01-02T03:04:05Z",
            ignored_last_comment=True,
            ignored_comment_index=1,
        )

        self.assertEqual(
            classification_result_to_record(result),
            {
                "discussion_id": "feedback-1",
                "discussion_kind": "review-comment-thread",
                "failed": False,
                "decision": {
                    "discussion_action": "author",
                    "reason": "Needs a reply.",
                },
                "_copilot_cli_call": True,
                "since": "2026-01-02T03:04:05Z",
                "ignored_last_comment": True,
                "ignored_comment_index": 1,
            },
        )
        self.assertNotIn(
            "ignored_comment_index",
            cached_classification_record(result),
        )

    def test_failure_and_cache_projections_preserve_the_old_shape(self) -> None:
        result = ClassificationFailure(
            self.identity,
            VerdictDecision(Verdict.AUTHOR_ACTION, "Unreadable."),
            ClassificationDiagnostics(
                error="model failed",
                response_text="bad output",
                stderr="trace",
            ),
            cli_call=True,
        )

        self.assertEqual(
            classification_result_to_record(result),
            {
                "discussion_id": "feedback-1",
                "discussion_kind": "review-comment-thread",
                "failed": True,
                "decision": {
                    "verdict": "author_action",
                    "reason": "Unreadable.",
                },
                "_copilot_cli_call": True,
                "error": "model failed",
                "response_text": "bad output",
                "stderr": "trace",
            },
        )
        self.assertEqual(
            cached_classification_record(result),
            {
                "discussion_id": "feedback-1",
                "discussion_kind": "review-comment-thread",
                "failed": True,
                "decision": {
                    "verdict": "author_action",
                    "reason": "Unreadable.",
                },
            },
        )

    def test_cache_round_trip_preserves_result_state(self) -> None:
        discussion = self._discussion()
        failure = ClassificationFailure(
            discussion.identity,
            VerdictDecision(Verdict.AUTHOR_ACTION, "Unreadable."),
            ClassificationDiagnostics(error="model failed"),
        )

        restored_failure = classification_result_from_cache_record(
            cached_classification_record(failure),
            discussion,
            verdict_contract=VerdictContract.REVIEWER_FEEDBACK,
        )

        self.assertIsInstance(restored_failure, ClassificationFailure)

    def _discussion(self) -> ClassificationDiscussion:
        return discussion(
            "feedback-1",
            DiscussionKind.REVIEW_THREAD,
            "Please update this.",
        )


class PreparationAndResolutionTest(unittest.TestCase):
    def test_long_reviewer_comment_needs_no_model_request(self) -> None:
        thread = discussion(
            "thread-1",
            DiscussionKind.REVIEW_THREAD,
            "Could this be deterministic without relying on sleep? "
            "The current approach is flaky on slower machines.",
        )

        self.assertEqual(prepare_praise_candidates([thread]), ())
        plan = resolve_review_thread_policy([thread], {})

        self.assertEqual(plan.author_replies, ())
        result = plan.resolved[0]
        self.assertIsInstance(result, ClassificationSuccess)
        assert isinstance(result.decision, ActionDecision)
        self.assertEqual(result.decision.action, DiscussionAction.AUTHOR)

    def test_copilot_finding_uses_author_reply_policy(self) -> None:
        thread = ClassificationDiscussion(
            DiscussionIdentity("thread-1", DiscussionKind.REVIEW_THREAD),
            (
                DiscussionComment(
                    "2026-01-02T03:04:05Z",
                    "bot",
                    "Please fix this.",
                ),
                DiscussionComment(
                    "2026-01-02T04:05:06Z",
                    "author",
                    "Done.",
                ),
            ),
        )

        self.assertEqual(prepare_praise_candidates([thread]), ())
        plan = resolve_review_thread_policy([thread], {})

        self.assertEqual(plan.resolved, ())
        self.assertEqual(len(plan.author_replies), 1)
        self.assertEqual(plan.author_replies[0].comments, thread.comments)
        self.assertEqual(
            plan.author_replies[0].selected_activity_timestamp,
            "2026-01-02T04:05:06Z",
        )

    def test_praise_and_author_reply_shortcuts_preserve_handoffs(self) -> None:
        thread = discussion(
            "thread-1",
            DiscussionKind.REVIEW_THREAD,
            "LGTM",
        )
        praise = map_verdict_result(
            ClassificationSuccess(
                thread.identity,
                VerdictDecision(Verdict.PRAISE, "Only praise."),
            ),
            VerdictContract.PRAISE,
        )

        plan = resolve_review_thread_policy(
            [thread],
            {"thread-1": praise},
        )

        result = plan.resolved[0]
        assert isinstance(result.decision, ActionDecision)
        self.assertEqual(result.decision.action, DiscussionAction.NONE)
        self.assertTrue(result.ignored_last_comment)


class MalformedResponseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.discussion = discussion(
            "feedback-1",
            DiscussionKind.REVIEW_THREAD,
            "Please fix this.",
            requester="reviewer",
            pr_author="author",
        )
        self.request = VerdictModelRequest(
            (self.discussion,),
            VerdictContract.REVIEWER_FEEDBACK,
            "prompt",
        )

    def test_malformed_response_uses_the_fail_safe_verdict(self) -> None:
        result = resolve_verdict_response(
            self.request,
            RawModelResponse(0, "not json", ""),
        )[0]

        self.assertIsInstance(result, ClassificationFailure)
        assert isinstance(result, ClassificationFailure)
        assert isinstance(result.decision, VerdictDecision)
        self.assertEqual(result.decision.verdict, Verdict.AUTHOR_ACTION)
        self.assertIn(
            "did not return a valid verdict",
            result.diagnostics.error,
        )

    def test_duplicate_id_fails_even_when_both_items_are_valid(self) -> None:
        item = {
            "discussion_id": "feedback-1",
            "verdict": "no_author_action",
            "reason": "Done.",
        }
        result = resolve_verdict_response(
            self.request,
            RawModelResponse(
                0,
                json.dumps({"items": [item, item]}),
                "",
            ),
        )[0]

        self.assertIsInstance(result, ClassificationFailure)
        assert isinstance(result, ClassificationFailure)
        self.assertIn("duplicate discussion_id", result.diagnostics.error)

    def test_response_ids_must_exactly_match_requested_order(self) -> None:
        second_discussion = discussion(
            "feedback-2",
            DiscussionKind.REVIEW_THREAD,
            "Please fix that.",
            requester="reviewer",
            pr_author="author",
        )
        request = VerdictModelRequest(
            (self.discussion, second_discussion),
            VerdictContract.REVIEWER_FEEDBACK,
            "prompt",
        )

        def item(discussion_id: str) -> dict[str, str]:
            return {
                "discussion_id": discussion_id,
                "verdict": "no_author_action",
                "reason": "Done.",
            }

        first = item("feedback-1")
        second = item("feedback-2")
        for name, items in (
            ("extra", [first, second, item("unexpected")]),
            ("reordered", [second, first]),
        ):
            with self.subTest(name=name):
                results = resolve_verdict_response(
                    request,
                    RawModelResponse(0, json.dumps({"items": items}), ""),
                )

                self.assertTrue(
                    all(
                        isinstance(result, ClassificationFailure)
                        and result.diagnostics.invalid_response
                        for result in results
                    )
                )

    def test_missing_id_fails_only_the_requested_discussion(self) -> None:
        result = resolve_verdict_response(
            self.request,
            RawModelResponse(0, json.dumps({"items": []}), ""),
        )[0]

        self.assertIsInstance(result, ClassificationFailure)
        self.assertTrue(result.cli_call)

    def test_discussion_id_requires_a_json_string(self) -> None:
        numeric_id = discussion(
            "1",
            DiscussionKind.REVIEW_THREAD,
            "Please fix this.",
            requester="reviewer",
            pr_author="author",
        )
        result = resolve_verdict_response(
            VerdictModelRequest(
                (numeric_id,),
                VerdictContract.REVIEWER_FEEDBACK,
                "prompt",
            ),
            RawModelResponse(
                0,
                json.dumps({
                    "items": [
                        {
                            "discussion_id": 1,
                            "verdict": "no_author_action",
                            "reason": "Done.",
                        }
                    ]
                }),
                "",
            ),
        )[0]

        self.assertIsInstance(result, ClassificationFailure)
        assert isinstance(result, ClassificationFailure)
        self.assertTrue(result.diagnostics.invalid_response)

    def test_nonzero_exit_with_valid_verdict_reports_only_the_exit(self) -> None:
        result = resolve_verdict_response(
            self.request,
            RawModelResponse(
                1,
                json.dumps({
                    "items": [
                        {
                            "discussion_id": "feedback-1",
                            "verdict": "no_author_action",
                            "reason": "Done.",
                        }
                    ]
                }),
                "stderr",
            ),
        )[0]

        self.assertIsInstance(result, ClassificationFailure)
        self.assertIn("exited with status 1", result.diagnostics.error)
        self.assertNotIn(
            "did not return a valid verdict",
            result.diagnostics.error,
        )


if __name__ == "__main__":
    unittest.main()
