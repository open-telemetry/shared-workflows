from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from classification_execution import (
    ClassificationExecutionRequest,
    ClassificationService,
    FileClassificationCacheStore,
    ModelRunRequest,
    ReviewerFeedbackClassificationRequest,
)
from classification_policy import (
    ActionDecision,
    ClassificationDiscussion,
    ClassificationFailure,
    ClassificationSuccess,
    DiscussionAction,
    DiscussionKind,
    RawModelResponse,
    VerdictModelRequest,
)
from classification_test_support import (
    FakeModelRunner,
    MemoryClassificationCacheStore,
    prompt_items,
    successful_response,
    typed_discussions,
)


def discussion_record(
    discussion_id: str,
    kind: DiscussionKind = DiscussionKind.REVIEW_THREAD,
    *,
    body: str = "Please update this.",
    actor_role: str = "reviewer",
) -> dict:
    return {
        "discussion_id": discussion_id,
        "discussion_kind": kind.value,
        "requester": "reviewer",
        "pr_author": "author",
        "comments": [
            {
                "timestamp": "2026-01-02T03:04:05Z",
                "actor_role": actor_role,
                "body": body,
            }
        ],
    }


def execution_request(
    *,
    number: int = 123,
    model: str = "model",
    review_threads: tuple[dict, ...] = (),
) -> ClassificationExecutionRequest:
    return ClassificationExecutionRequest(
        number,
        model,
        typed_discussions(review_threads),
    )


class FileClassificationCacheStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.directory = Path(temporary_directory.name)
        self.store = FileClassificationCacheStore(self.directory)

    def test_write_load_and_prune_preserve_the_existing_disk_shape(self) -> None:
        cache = {"b": {"failed": False}, "a": {"decision": {"verdict": "praise"}}}

        self.store.write(12, cache)

        path = self.directory / "12.json"
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            json.dumps(cache, sort_keys=True, indent=2),
        )
        self.assertEqual(self.store.load(12), cache)
        (self.directory / "13.json").write_text("{}", encoding="utf-8")
        (self.directory / "notes.json").write_text("{}", encoding="utf-8")

        self.store.prune({13})

        self.assertFalse(path.exists())
        self.assertTrue((self.directory / "13.json").exists())
        self.assertTrue((self.directory / "notes.json").exists())

    def test_unreadable_and_non_object_cache_files_are_ignored(self) -> None:
        (self.directory / "1.json").write_text("{", encoding="utf-8")
        (self.directory / "2.json").write_text("[]", encoding="utf-8")
        stderr = io.StringIO()

        with redirect_stderr(stderr):
            self.assertEqual(self.store.load(1), {})

        self.assertIn("ignoring unreadable classification cache", stderr.getvalue())
        self.assertEqual(self.store.load(2), {})

    def test_interrupted_write_preserves_the_existing_cache(self) -> None:
        existing = {"existing": {"failed": False}}
        self.store.write(1, existing)

        def interrupt(_cache, output, **_kwargs) -> None:
            output.write("{")
            raise OSError("interrupted")

        with (
            patch("classification_execution.json.dump", side_effect=interrupt),
            self.assertRaisesRegex(OSError, "interrupted"),
        ):
            self.store.write(1, {"replacement": {"failed": False}})

        self.assertEqual(self.store.load(1), existing)
        self.assertEqual(list(self.directory.glob("*.tmp")), [])


class ClassificationServiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_empty_model_output_uses_the_invalid_response_retry(self) -> None:
        def responder(request: ModelRunRequest) -> RawModelResponse:
            if len(runner.requests) == 1:
                return RawModelResponse(0, "", "Copilot SDK returned an empty classification")
            return successful_response(request)

        runner = FakeModelRunner(responder=responder)
        results = await ClassificationService(
            runner, MemoryClassificationCacheStore()
        ).classify(
            execution_request(review_threads=(discussion_record("feedback"),))
        )

        self.assertIsInstance(results.review_threads[0], ClassificationSuccess)
        self.assertEqual(2, len(runner.requests))

    async def test_invalid_verdict_response_retries_once(self) -> None:
        calls = 0

        def responder(request: ModelRunRequest) -> RawModelResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                return RawModelResponse(0, '{"items":[]}', "")
            return successful_response(request)

        runner = FakeModelRunner(responder=responder)
        discussion = ClassificationDiscussion.from_record(
            discussion_record("feedback")
        )

        result = await ClassificationService(
            runner,
            MemoryClassificationCacheStore(),
        ).classify_reviewer_feedback(
            ReviewerFeedbackClassificationRequest(
                123,
                "model",
                (discussion,),
            )
        )

        self.assertIsInstance(result[0], ClassificationSuccess)
        self.assertEqual(2, len(runner.requests))

    async def test_second_invalid_response_preserves_failure(self) -> None:
        runner = FakeModelRunner(
            responses=(
                RawModelResponse(0, '{"items":[]}', ""),
                RawModelResponse(0, '{"items":[]}', ""),
            )
        )
        discussion = ClassificationDiscussion.from_record(
            discussion_record("feedback")
        )

        result = await ClassificationService(
            runner,
            MemoryClassificationCacheStore(),
        ).classify_reviewer_feedback(
            ReviewerFeedbackClassificationRequest(
                123,
                "model",
                (discussion,),
            )
        )

        self.assertIsInstance(result[0], ClassificationFailure)
        self.assertEqual(2, len(runner.requests))

    async def test_nonzero_exit_with_valid_output_is_not_retried(self) -> None:
        def responder(request: ModelRunRequest) -> RawModelResponse:
            response = successful_response(request)
            return RawModelResponse(1, response.stdout, "failed")

        runner = FakeModelRunner(responder=responder)
        discussion = ClassificationDiscussion.from_record(
            discussion_record("feedback")
        )

        result = await ClassificationService(
            runner,
            MemoryClassificationCacheStore(),
        ).classify_reviewer_feedback(
            ReviewerFeedbackClassificationRequest(
                123,
                "model",
                (discussion,),
            )
        )

        self.assertIsInstance(result[0], ClassificationFailure)
        self.assertEqual(1, len(runner.requests))

    async def test_partial_reviewer_feedback_uses_the_inline_contract_for_threads(
        self,
    ) -> None:
        runner = FakeModelRunner(
            responder=lambda request: successful_response(request, inline_verdict="none"),
        )
        cache = MemoryClassificationCacheStore()
        service = ClassificationService(runner, cache)
        discussion = ClassificationDiscussion.from_record(
            discussion_record(
                "thread",
                DiscussionKind.REVIEW_THREAD,
                body="For context, this API is deprecated.",
            )
        )

        result = await service.classify_reviewer_feedback(
            ReviewerFeedbackClassificationRequest(
                123,
                "model",
                (discussion,),
            )
        )

        self.assertEqual(
            result[0].decision,
            ActionDecision(
                DiscussionAction.NONE,
                "Test thread verdict.",
            ),
        )
        self.assertIn("---BEGIN INLINE THREADS---", runner.requests[0].prompt)

    async def test_partial_reviewer_feedback_preserves_unrelated_cache_entries(
        self,
    ) -> None:
        cache = MemoryClassificationCacheStore({
            123: {"unrelated-key": {"discussion_id": "other", "failed": False}}
        })
        service = ClassificationService(
            FakeModelRunner(responder=successful_response),
            cache,
        )
        discussion = ClassificationDiscussion.from_record(
            discussion_record("feedback")
        )

        await service.classify_reviewer_feedback(
            ReviewerFeedbackClassificationRequest(
                123,
                "model",
                (discussion,),
            )
        )

        self.assertIn("unrelated-key", cache.entries[123])
        self.assertEqual(2, len(cache.entries[123]))

    async def test_empty_partial_reviewer_feedback_does_not_rewrite_cache(self) -> None:
        existing = {"existing-key": {"discussion_id": "existing"}}
        cache = MemoryClassificationCacheStore({123: existing})
        service = ClassificationService(FakeModelRunner(), cache)

        result = await service.classify_reviewer_feedback(
            ReviewerFeedbackClassificationRequest(123, "model")
        )

        self.assertEqual(result, ())
        self.assertEqual(cache.writes, [])

    async def test_cache_miss_hit_batching_order_and_cli_call_attribution(self) -> None:
        records = tuple(
            discussion_record(f"feedback-{index}")
            for index in range(12)
        )
        cache = MemoryClassificationCacheStore()
        first_runner = FakeModelRunner(responder=successful_response)
        first_service = ClassificationService(first_runner, cache)

        first = await first_service.classify(
            execution_request(review_threads=records)
        )

        self.assertEqual(len(first_runner.requests), 2)
        self.assertEqual(
            [len(prompt_items(request)) for request in first_runner.requests],
            [10, 2],
        )
        self.assertEqual(
            [
                result.identity.discussion_id
                for result in first.review_threads
            ],
            [f"feedback-{index}" for index in range(12)],
        )
        self.assertEqual(
            [result.cli_call for result in first.review_threads],
            [True] + [False] * 9 + [True, False],
        )
        self.assertEqual(len(cache.entries[123]), 12)

        cached_runner = FakeModelRunner()
        cached = await ClassificationService(cached_runner, cache).classify(
            execution_request(review_threads=records)
        )

        self.assertEqual(cached_runner.requests, [])
        self.assertEqual(
            [result.decision for result in cached.review_threads],
            [result.decision for result in first.review_threads],
        )
        self.assertEqual(
            [result.cli_call for result in cached.review_threads],
            [False] * 12,
        )

    async def test_nonzero_malformed_and_timeout_responses_keep_diagnostics(self) -> None:
        record = discussion_record("feedback")
        cases = (
            (
                "nonzero",
                (
                    RawModelResponse(
                        9,
                        '{"items":[{"discussion_id":"feedback",'
                        '"verdict":"none","comment_index":null,"reason":"done"}]}',
                        "cli stderr",
                    ),
                ),
                "exited with status 9",
                "cli stderr",
                1,
            ),
            (
                "malformed",
                (
                    RawModelResponse(0, "not json", "parse stderr"),
                    RawModelResponse(0, "not json", "parse stderr"),
                ),
                "did not return a valid verdict",
                "parse stderr",
                2,
            ),
            (
                "timeout",
                (
                    TimeoutError("Copilot SDK timed out after 37s"),
                ),
                "timed out after 37s",
                "",
                1,
            ),
        )
        for name, responses, error_text, stderr_text, expected_calls in cases:
            with self.subTest(name=name):
                runner = FakeModelRunner(responses)
                service = ClassificationService(
                    runner,
                    MemoryClassificationCacheStore(),
                )

                result = (await service.classify(
                    execution_request(review_threads=(record,))
                )).review_threads[0]

                self.assertIsInstance(result, ClassificationFailure)
                assert isinstance(result, ClassificationFailure)
                self.assertIn(error_text, result.diagnostics.error)
                self.assertEqual(result.diagnostics.stderr, stderr_text)
                self.assertTrue(result.cli_call)
                self.assertEqual(expected_calls, len(runner.requests))

    async def test_later_verdict_request_failure_preserves_and_caches_success(self) -> None:
        records = (
            discussion_record("first"),
            discussion_record("second"),
        )
        runner = FakeModelRunner((
            RawModelResponse(
                0,
                '{"items":[{"discussion_id":"first",'
                '"verdict":"none","comment_index":null,"reason":"done"}]}',
            ),
            TimeoutError("Copilot SDK timed out after 37s"),
        ))
        cache = MemoryClassificationCacheStore()
        service = ClassificationService(runner, cache)

        def split_requests(discussions, contract):
            return tuple(
                VerdictModelRequest((discussion,), contract, "prompt")
                for discussion in discussions
            )

        with patch.object(
            ClassificationService,
            "_verdict_requests",
            side_effect=split_requests,
        ):
            results = (await service.classify(
                execution_request(review_threads=records)
            )).review_threads

        self.assertIsInstance(results[0], ClassificationSuccess)
        self.assertIsInstance(results[1], ClassificationFailure)
        self.assertEqual(len(runner.requests), 2)
        self.assertEqual(len(cache.entries[123]), 1)

    async def test_retry_rejects_partial_batch_when_second_attempt_fails(self) -> None:
        records = (
            discussion_record("valid"),
            discussion_record("missing"),
        )
        runner = FakeModelRunner((
            RawModelResponse(
                0,
                '{"items":[{"discussion_id":"valid",'
                '"verdict":"none","comment_index":null,"reason":"done"}]}',
            ),
            RawModelResponse(9, "", "retry failed"),
        ))
        cache = MemoryClassificationCacheStore()

        results = (await ClassificationService(runner, cache).classify(
            execution_request(review_threads=records)
        )).review_threads

        self.assertIsInstance(results[0], ClassificationFailure)
        self.assertIsInstance(results[1], ClassificationFailure)
        self.assertEqual(cache.entries[123], {})
        self.assertEqual(2, len(runner.requests))

    async def test_retry_exception_replaces_only_invalid_verdict_diagnostics(self) -> None:
        records = (
            discussion_record("valid"),
            discussion_record("invalid"),
        )
        runner = FakeModelRunner((
            RawModelResponse(
                0,
                '{"items":['
                '{"discussion_id":"valid","verdict":"none","comment_index":null,'
                '"reason":"done"},'
                '{"discussion_id":"invalid","verdict":"unexpected",'
                '"reason":"bad"}]}',
            ),
            RuntimeError("retry failed"),
        ))

        results = (await ClassificationService(
            runner,
            MemoryClassificationCacheStore(),
        ).classify(execution_request(review_threads=records))).review_threads

        self.assertIsInstance(results[0], ClassificationSuccess)
        self.assertIsInstance(results[1], ClassificationFailure)
        assert isinstance(results[1], ClassificationFailure)
        self.assertIn("retry failed", results[1].diagnostics.error)

    async def test_failed_items_are_retried_and_limits_apply_only_to_uncached_items(
        self,
    ) -> None:
        records = tuple(
            discussion_record(f"feedback-{index}")
            for index in range(23)
        )
        cache = MemoryClassificationCacheStore()
        first_runner = FakeModelRunner(responder=successful_response)
        first = await ClassificationService(
            first_runner,
            cache,
            max_classifications_per_pr=20,
        ).classify(execution_request(review_threads=records))

        self.assertEqual(len(first_runner.requests), 2)
        self.assertEqual(
            [result.failed for result in first.review_threads],
            [False] * 20 + [True] * 3,
        )
        self.assertEqual(len(cache.entries[123]), 20)

        second_runner = FakeModelRunner(responder=successful_response)
        second = await ClassificationService(
            second_runner,
            cache,
            max_classifications_per_pr=20,
        ).classify(execution_request(review_threads=records))

        self.assertEqual(len(second_runner.requests), 1)
        self.assertEqual(len(prompt_items(second_runner.requests[0])), 3)
        self.assertEqual(
            [result.failed for result in second.review_threads],
            [False] * 23,
        )
        self.assertEqual(len(cache.entries[123]), 23)

    async def test_over_limit_items_fail_without_a_model_call(
        self,
    ) -> None:
        runner = FakeModelRunner(responder=successful_response)
        service = ClassificationService(
            runner,
            MemoryClassificationCacheStore(),
            max_classifications_per_pr=0,
        )

        result = (await service.classify(
            execution_request(
                review_threads=(discussion_record("feedback"),)
            )
        )).review_threads[0]

        self.assertEqual(runner.requests, [])
        self.assertIsInstance(result, ClassificationFailure)
        assert isinstance(result, ClassificationFailure)
        self.assertTrue(result.failed)
        self.assertEqual(
            result.decision,
            ActionDecision(
                DiscussionAction.UNCLEAR,
                "Exceeded per-PR classification limit",
            ),
        )
        self.assertEqual(
            result.diagnostics.error,
            "Exceeded per-PR classification limit",
        )
        self.assertFalse(result.cli_call)

    async def test_cache_key_ignores_non_policy_facts_but_includes_comment_body(
        self,
    ) -> None:
        record = discussion_record("feedback")
        record["discussion_facts"] = {"current_conflicts": "no"}
        cache = MemoryClassificationCacheStore()
        first_runner = FakeModelRunner(responder=successful_response)
        await ClassificationService(first_runner, cache).classify(
            execution_request(review_threads=(record,))
        )

        record["discussion_facts"]["current_conflicts"] = "yes"
        cached_runner = FakeModelRunner()
        await ClassificationService(cached_runner, cache).classify(
            execution_request(review_threads=(record,))
        )

        self.assertEqual(cached_runner.requests, [])
        record["comments"][0]["body"] = "Please change the implementation."
        changed_runner = FakeModelRunner(responder=successful_response)
        await ClassificationService(changed_runner, cache).classify(
            execution_request(review_threads=(record,))
        )
        self.assertEqual(len(changed_runner.requests), 1)


class ReviewThreadExecutionTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def thread(*comments: tuple[str, str, str]) -> dict:
        return {
            "discussion_id": "thread",
            "discussion_kind": DiscussionKind.REVIEW_THREAD.value,
            "comments": [
                {
                    "timestamp": timestamp,
                    "actor_role": role,
                    "body": body,
                }
                for role, body, timestamp in comments
            ],
        }

    async def classify(
        self,
        thread: dict,
        *,
        responder=successful_response,
        responses: tuple[RawModelResponse | Exception, ...] = (),
    ):
        runner = FakeModelRunner(
            responses,
            responder=responder if not responses else None,
        )
        result = await ClassificationService(
            runner,
            MemoryClassificationCacheStore(),
        ).classify(execution_request(review_threads=(thread,)))
        return result.review_threads[0], runner

    async def test_long_reviewer_request_reaches_the_model(self) -> None:
        result, runner = await self.classify(self.thread(
            (
                "approver",
                "Could this be deterministic without relying on sleep? "
                "The current approach is flaky on slower machines.",
                "2026-03-12T00:00:00Z",
            )
        ))

        self.assertEqual(len(runner.requests), 1)
        self.assertIn("The current approach is flaky", prompt_items(runner.requests[0])[0]["comments"][0]["body"])
        self.assertIsInstance(result, ClassificationSuccess)
        assert isinstance(result.decision, ActionDecision)
        self.assertIs(result.decision.action, DiscussionAction.AUTHOR)

    async def test_thread_over_batch_budget_is_classified_whole_on_its_own(self) -> None:
        thread = self.thread(
            ("approver", "Please update the validation.", "2026-03-12T00:00:00Z"),
            *(("author", "Context " * 150, f"2026-03-{day:02d}T00:00:00Z")
              for day in range(13, 30)),
        )
        sibling = self.thread(("approver", "Please add a test.", "2026-04-01T00:00:00Z"))
        sibling["discussion_id"] = "sibling"
        runner = FakeModelRunner(responder=lambda request: successful_response(
            request, inline_verdict="author", inline_index=0,
        ))

        results = await ClassificationService(
            runner, MemoryClassificationCacheStore(),
        ).classify(execution_request(review_threads=(thread, sibling)))

        self.assertEqual(
            [[item["discussion_id"] for item in prompt_items(request)]
             for request in runner.requests],
            [["thread"], ["sibling"]],
        )
        self.assertEqual(
            [comment["body"] for comment in thread["comments"]],
            [comment["body"] for comment in prompt_items(runner.requests[0])[0]["comments"]],
        )
        result = results.review_threads[0]
        self.assertIsInstance(result, ClassificationSuccess)
        assert isinstance(result.decision, ActionDecision)
        self.assertEqual(0, result.decision.comment_index)
        self.assertEqual("2026-03-12T00:00:00Z", result.since)

    async def test_thread_over_single_prompt_limit_fails_without_truncating(self) -> None:
        thread = self.thread(
            ("approver", "\u754c" * 32_000, "2026-03-12T00:00:00Z"),
        )

        result, runner = await self.classify(thread)

        self.assertIsInstance(result, ClassificationFailure)
        self.assertIn("exceeds 96,000 bytes", result.diagnostics.error)
        self.assertEqual([], runner.requests)

    async def test_informational_and_unclear_threads_do_not_assign_author_work(self) -> None:
        thread = self.thread(("approver", "The second call hits the cache, which is fine.", "2026-03-12T00:00:00Z"))
        for verdict, action in (("none", DiscussionAction.NONE), ("unclear", DiscussionAction.UNCLEAR)):
            with self.subTest(verdict=verdict):
                result, _ = await self.classify(
                    thread,
                    responder=lambda request: successful_response(request, inline_verdict=verdict),
                )
                self.assertEqual(result.decision, ActionDecision(action, "Test thread verdict."))
                self.assertFalse(result.failed)
                self.assertEqual(result.since, "")

    async def test_rejects_an_author_verdict_with_a_nonexistent_comment_index(self) -> None:
        thread = self.thread(("approver", "Please update the tests.", "2026-03-12T00:00:00Z"))
        result, runner = await self.classify(
            thread,
            responder=lambda request: successful_response(request, inline_verdict="author", inline_index=3),
        )
        self.assertEqual(len(runner.requests), 2)
        self.assertTrue(result.failed)
        self.assertIs(result.decision.action, DiscussionAction.UNCLEAR)

    async def test_copilot_finding_and_reply_are_classified_together(self) -> None:
        for reply, verdict, action in (
            ("Fixed it.", "complete", DiscussionAction.REVIEWER),
            ("I'll fix it.", "deferral", DiscussionAction.AUTHOR),
        ):
            with self.subTest(verdict=verdict):
                result, runner = await self.classify(self.thread(
                    ("bot", "Please fix this.", "2026-03-12T00:00:00Z"),
                    ("author", reply, "2026-05-20T00:00:00Z"),
                ), responder=lambda request: successful_response(
                    request, author_reply=verdict,
                ))

                self.assertEqual(len(runner.requests), 1)
                assert isinstance(result.decision, ActionDecision)
                self.assertIs(result.decision.action, action)
                self.assertEqual(result.since, "2026-05-20T00:00:00Z")

    async def test_copilot_reply_failure_does_not_complete_the_handoff(self) -> None:
        result, runner = await self.classify(self.thread(
            ("bot", "Please fix this.", "2026-03-12T00:00:00Z"),
            ("author", "Fixed it.", "2026-05-20T00:00:00Z"),
        ), responses=(RuntimeError("model unavailable"),))

        self.assertEqual(len(runner.requests), 1)
        self.assertIsInstance(result, ClassificationFailure)
        self.assertTrue(result.failed)
        assert isinstance(result.decision, ActionDecision)
        self.assertIs(result.decision.action, DiscussionAction.UNCLEAR)

    async def test_praise_keeps_the_previous_request_and_wait_age(self) -> None:
        result, runner = await self.classify(self.thread(
            ("approver", "Please fix this.", "2026-03-12T00:00:00Z"),
            ("approver", "LGTM", "2026-05-20T00:00:00Z"),
        ), responder=lambda request: successful_response(
            request,
            praise="praise",
        ))

        self.assertEqual(len(runner.requests), 1)
        assert isinstance(result.decision, ActionDecision)
        self.assertIs(result.decision.action, DiscussionAction.AUTHOR)
        self.assertEqual(result.since, "2026-03-12T00:00:00Z")
        self.assertEqual(result.decision.comment_index, 0)

    async def test_praise_after_completed_author_reply_hands_back_to_reviewer(
        self,
    ) -> None:
        result, runner = await self.classify(self.thread(
            ("author", "Fixed it.", "2026-03-12T00:00:00Z"),
            ("approver", "LGTM", "2026-05-20T00:00:00Z"),
        ), responder=lambda request: successful_response(
            request,
            praise="praise",
            author_reply="complete",
        ))

        self.assertEqual(len(runner.requests), 1)
        assert isinstance(result.decision, ActionDecision)
        self.assertIs(result.decision.action, DiscussionAction.REVIEWER)
        self.assertEqual(result.since, "2026-03-12T00:00:00Z")
        self.assertEqual(result.decision.comment_index, 0)

    async def test_edited_older_praise_is_sent_with_its_edit_time(
        self,
    ) -> None:
        thread = self.thread(
            ("approver", "Please fix this.", "2026-03-12T00:00:00Z"),
            ("approver", "LGTM", "2026-04-12T00:00:00Z"),
            ("author", "Fixed it.", "2026-05-20T00:00:00Z"),
        )
        thread["comments"][1]["activity_timestamp"] = "2026-06-20T00:00:00Z"

        result, runner = await self.classify(
            thread,
            responder=lambda request: successful_response(
                request,
                praise="praise",
                author_reply="complete",
            ),
        )

        self.assertEqual(len(runner.requests), 1)
        comments = prompt_items(runner.requests[0])[0]["comments"]
        self.assertEqual(comments[1]["body"], "LGTM")
        self.assertEqual(
            comments[1]["edited_at"], "2026-06-20T00:00:00Z",
        )
        assert isinstance(result.decision, ActionDecision)
        self.assertIs(result.decision.action, DiscussionAction.REVIEWER)
        self.assertEqual(result.since, "2026-05-20T00:00:00Z")
        self.assertEqual(result.decision.comment_index, 2)

    async def test_cached_thread_preserves_evidence_and_wait_time(self) -> None:
        thread = self.thread(
            ("approver", "Please fix this.", "2026-03-12T00:00:00Z"),
            ("approver", "LGTM", "2026-04-12T00:00:00Z"),
            ("author", "Fixed it.", "2026-05-20T00:00:00Z"),
        )
        thread["comments"][1]["activity_timestamp"] = "2026-06-20T00:00:00Z"
        request = execution_request(review_threads=(thread,))
        cache = MemoryClassificationCacheStore()
        first_runner = FakeModelRunner(
            responder=lambda model_request: successful_response(
                model_request,
                praise="praise",
                author_reply="complete",
            )
        )
        await ClassificationService(first_runner, cache).classify(request)
        cached_runner = FakeModelRunner()

        result = (await ClassificationService(cached_runner, cache).classify(
            request
        )).review_threads[0]

        self.assertEqual(cached_runner.requests, [])
        self.assertEqual(result.decision, ActionDecision(DiscussionAction.REVIEWER, "Test thread verdict.", 2))
        self.assertEqual(result.since, "2026-05-20T00:00:00Z")

    async def test_informational_verdict_is_cached_with_no_evidence_index(self) -> None:
        cache = MemoryClassificationCacheStore()
        request = execution_request(review_threads=(self.thread(
            ("approver", "The second call hits the cache, which is fine.", "2026-03-12T00:00:00Z"),
        ),))
        runner = FakeModelRunner(responder=lambda request: successful_response(request, inline_verdict="none"))
        await ClassificationService(runner, cache).classify(request)

        cached_runner = FakeModelRunner()
        result = await ClassificationService(cached_runner, cache).classify(request)

        self.assertEqual(cached_runner.requests, [])
        self.assertEqual(
            result.review_threads[0].decision,
            ActionDecision(DiscussionAction.NONE, "Test thread verdict."),
        )

    async def test_edited_older_author_reply_supplies_body_and_result_time(
        self,
    ) -> None:
        thread = self.thread(
            (
                "approver",
                "Please update the implementation and tests.",
                "2026-03-12T00:00:00Z",
            ),
            ("author", "The complete fix is ready.", "2026-04-12T00:00:00Z"),
            ("author", "One part remains.", "2026-05-20T00:00:00Z"),
        )
        thread["comments"][1]["activity_timestamp"] = "2026-06-20T00:00:00Z"

        result, runner = await self.classify(
            thread,
            responder=lambda request: successful_response(
                request,
                inline_verdict="reviewer",
                inline_index=1,
            ),
        )

        self.assertEqual(len(runner.requests), 1)
        self.assertEqual(
            prompt_items(runner.requests[0])[0]["comments"][1]["body"],
            "The complete fix is ready.",
        )
        assert isinstance(result.decision, ActionDecision)
        self.assertIs(result.decision.action, DiscussionAction.REVIEWER)
        self.assertEqual(result.since, "2026-06-20T00:00:00Z")
        self.assertEqual(
            [comment["body"] for comment in thread["comments"]],
            [
                "Please update the implementation and tests.",
                "The complete fix is ready.",
                "One part remains.",
            ],
        )

    async def test_inline_model_failures_do_not_assign_work_to_the_author(
        self,
    ) -> None:
        praise_thread = self.thread(
            ("approver", "LGTM", "2026-03-12T00:00:00Z")
        )
        author_thread = self.thread(
            (
                "author",
                "I will update this after the next release.",
                "2026-03-12T00:00:00Z",
            )
        )
        for name, thread in (
            ("praise", praise_thread),
            ("author reply", author_thread),
        ):
            with self.subTest(name=name):
                result, _runner = await self.classify(
                    thread,
                    responses=(RawModelResponse(1, "", "failed"),),
                )
                self.assertIsInstance(result, ClassificationFailure)
                assert isinstance(result.decision, ActionDecision)
                self.assertIs(
                    result.decision.action,
                    DiscussionAction.UNCLEAR,
                )


if __name__ == "__main__":
    unittest.main()
