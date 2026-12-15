from __future__ import annotations

import unittest

from classification_policy import (
    ActionDecision,
    Verdict,
    VerdictDecision,
    ClassificationDiagnostics,
    ClassificationDiscussion,
    ClassificationFailure,
    ClassificationSuccess,
    DiscussionAction,
    DiscussionClassifications,
    DiscussionIdentity,
    DiscussionKind,
    reviewer_feedback_prompt_input,
)
from discussion_lifecycle import (
    DiscussionInput,
    PreparedDiscussions,
    prepare_discussions,
    reviewer_handoff_feedback,
    resolve_discussions,
)
from pull_request_source import normalize_review_threads


ROOT_TIMESTAMP = "2026-07-14T01:00:00Z"


def review_thread(
    discussion_id: str,
    timestamp: str = ROOT_TIMESTAMP,
) -> dict:
    return {
        "discussion_id": discussion_id,
        "discussion_kind": "review-comment-thread",
        "comments": [
            {
                "timestamp": timestamp,
                "actor": "reviewer",
                "actor_role": "approver",
                "body": "Please update this.",
            }
        ],
    }


def classification(
    discussion_id: str,
    action: str,
) -> ClassificationSuccess:
    return ClassificationSuccess(
        DiscussionIdentity(discussion_id, DiscussionKind.REVIEW_THREAD),
        ActionDecision(
            DiscussionAction(action),
            "Test classification.",
        ),
    )


class PrepareDiscussionsTest(unittest.TestCase):
    def test_prepares_threads_with_replies_in_creation_order(self) -> None:
        prepared = prepare_discussions(
            DiscussionInput(
                normalize_review_threads((
                    {
                        "id": "thread-1",
                        "isResolved": False,
                        "isOutdated": False,
                        "path": "src/example.py",
                        "line": 7,
                        "comments": {
                            "nodes": [
                                {
                                    "url": "https://example.test/thread/first",
                                    "body": "Fixed it.",
                                    "createdAt": "2026-07-14T03:00:00Z",
                                    "author": {"login": "author"},
                                },
                                {
                                    "url": "https://example.test/thread/root",
                                    "body": "Please fix this.",
                                    "createdAt": ROOT_TIMESTAMP,
                                    "author": {"login": "copilot"},
                                },
                            ]
                        },
                    },
                )),
                "author",
                frozenset({"reviewer"}),
                "no",
            )
        )

        self.assertEqual(
            [thread["discussion_id"] for thread in prepared.review_threads],
            ["thread-1"],
        )
        self.assertEqual(
            [comment["body"] for comment in prepared.review_threads[0]["comments"]],
            ["Please fix this.", "Fixed it."],
        )
        self.assertEqual(
            prepared.review_threads[0]["discussion_url"],
            "https://example.test/thread/root",
        )

    def test_orders_discussions_by_creation_time_not_edit_time(self) -> None:
        prepared = prepare_discussions(
            DiscussionInput(
                normalize_review_threads((
                    {
                        "id": "later-thread",
                        "isResolved": False,
                        "isOutdated": False,
                        "comments": {
                            "nodes": [
                                {
                                    "url": "https://example.test/thread/later",
                                    "body": "Later request.",
                                    "createdAt": "2026-07-14T04:00:00Z",
                                    "updatedAt": "2026-07-14T04:00:00Z",
                                    "author": {"login": "reviewer"},
                                }
                            ]
                        },
                    },
                    {
                        "id": "earlier-thread",
                        "isResolved": False,
                        "isOutdated": False,
                        "comments": {
                            "nodes": [
                                {
                                    "url": "https://example.test/thread/earlier",
                                    "body": "Earlier request edited later.",
                                    "createdAt": ROOT_TIMESTAMP,
                                    "updatedAt": "2026-07-14T07:00:00Z",
                                    "author": {"login": "reviewer"},
                                }
                            ]
                        },
                    },
                )),
                "author",
                frozenset({"reviewer"}),
                "no",
            )
        )

        self.assertEqual(
            [thread["discussion_id"] for thread in prepared.review_threads],
            ["earlier-thread", "later-thread"],
        )

    def test_ignores_author_only_review_threads(self) -> None:
        prepared = prepare_discussions(
            DiscussionInput(
                normalize_review_threads((
                    {
                        "id": "author-note",
                        "isResolved": False,
                        "isOutdated": False,
                        "comments": {
                            "nodes": [
                                {
                                    "url": "https://example.test/thread/note",
                                    "body": "Todo: automate this later.",
                                    "createdAt": ROOT_TIMESTAMP,
                                    "author": {"login": "author"},
                                }
                            ]
                        },
                    },
                )),
                "author",
                frozenset({"reviewer"}),
                "no",
            )
        )

        self.assertEqual(prepared.review_threads, ())


class ResolveDiscussionsTest(unittest.TestCase):
    def test_invalid_review_decision_names_the_classification(self) -> None:
        invalid = ClassificationSuccess(
            DiscussionIdentity(
                "thread-invalid",
                DiscussionKind.REVIEW_THREAD,
            ),
            VerdictDecision(Verdict.AUTHOR_ACTION, "Not mapped to an action."),
        )

        with self.assertRaises(TypeError) as caught:
            resolve_discussions(
                PreparedDiscussions(
                    (review_thread("thread-invalid"),),
                ),
                DiscussionClassifications((invalid,)),
            )

        self.assertEqual(
            str(caught.exception),
            "review-thread classification 'thread-invalid' "
            "(review-comment-thread) requires ActionDecision, "
            "got VerdictDecision",
        )

    def test_projects_pending_actions_for_each_classification(self) -> None:
        prepared = PreparedDiscussions(
            (
                review_thread("thread-author"),
                review_thread("thread-unclear"),
                review_thread("thread-none"),
            ),
        )
        outcome = resolve_discussions(
            prepared,
            DiscussionClassifications(
                (
                    classification("thread-author", "author"),
                    classification("thread-unclear", "unclear"),
                    classification("thread-none", "none"),
                ),
            ),
        )

        self.assertEqual(
            outcome.pending_actions,
            {
                "thread-author": {
                    "action": "author",
                    "since": ROOT_TIMESTAMP,
                },
            },
        )


class LifecycleProjectionTest(unittest.TestCase):
    def test_failed_classification_omits_pending_actions(self) -> None:
        failed = ClassificationFailure(
            DiscussionIdentity(
                "question",
                DiscussionKind.REVIEW_THREAD,
            ),
            ActionDecision(
                DiscussionAction.AUTHOR,
                "Test classification.",
            ),
            ClassificationDiagnostics(error="model failed"),
        )
        outcome = resolve_discussions(
            PreparedDiscussions((review_thread("question"),)),
            DiscussionClassifications((failed,)),
        )

        self.assertEqual(outcome.pending_actions, {})
        self.assertEqual(outcome.failed_classifications, (failed,))
        fields = outcome.dashboard_fields()
        self.assertNotIn("pending_actions", fields)
        self.assertEqual(
            set(fields),
            {
                "review_threads",
                "review_thread_classifications",
            },
        )

    def test_handoff_feedback_keeps_only_post_command_human_feedback(self) -> None:
        old_thread = review_thread("old-thread", "2026-07-14T01:00:00Z")
        reopened_thread = review_thread(
            "reopened-thread", "2026-07-14T01:00:00Z"
        )
        reopened_thread["comments"].extend([
            {
                "timestamp": "2026-07-14T03:00:00Z",
                "actor": "author",
                "actor_role": "author",
                "body": "I handled this.",
            },
            {
                "timestamp": "2026-07-14T05:00:00Z",
                "actor": "reviewer",
                "actor_role": "approver",
                "body": "Thanks.",
            },
        ])
        bot_thread = review_thread("bot-thread", "2026-07-14T01:00:00Z")
        bot_thread["comments"].append({
            "timestamp": "2026-07-14T05:00:00Z",
            "actor": "reviewer[bot]",
            "actor_role": "bot",
            "body": "Automated feedback.",
        })
        prepared = PreparedDiscussions(
            (old_thread, reopened_thread, bot_thread),
        )

        filtered = reviewer_handoff_feedback(
            prepared,
            "2026-07-14T04:00:00Z",
            "author",
        )

        self.assertEqual(
            ["reopened-thread"],
            [thread["discussion_id"] for thread in filtered.review_threads],
        )
        self.assertEqual(
            ["Thanks."],
            [
                comment["body"]
                for comment in filtered.review_threads[0]["comments"]
            ],
        )
        self.assertEqual(
            {
                "latest_comment_role": "approver",
                "current_conflicts": "unknown",
            },
            filtered.review_threads[0]["discussion_facts"],
        )
        self.assertEqual("reviewer", filtered.review_threads[0]["requester"])
        self.assertEqual("author", filtered.review_threads[0]["pr_author"])

    def test_handoff_feedback_keeps_same_second_feedback_out_of_scope(self) -> None:
        prepared = PreparedDiscussions(
            (review_thread("same-second", "2026-07-14T04:00:00+00:00"),),
        )

        filtered = reviewer_handoff_feedback(
            prepared,
            "2026-07-14T04:00:00Z",
            "author",
        )

        self.assertEqual(PreparedDiscussions(()), filtered)

    def test_handoff_feedback_uses_effective_content_timestamps(self) -> None:
        source = DiscussionInput(
            normalize_review_threads(({
                "id": "edited-thread",
                "isResolved": False,
                "isOutdated": False,
                "comments": {
                    "nodes": [{
                        "url": "https://example.test/thread/edited",
                        "body": "Please also update the tests.",
                        "createdAt": "2026-07-14T02:00:00Z",
                        "lastEditedAt": "2026-07-14T06:00:00Z",
                        "author": {"login": "reviewer"},
                    }],
                },
            },)),
            "author",
            frozenset({"reviewer"}),
            "no",
        )

        filtered = reviewer_handoff_feedback(
            prepare_discussions(source),
            "2026-07-14T04:00:00Z",
            "author",
        )

        self.assertEqual(
            ["edited-thread"],
            [item["discussion_id"] for item in filtered.review_threads],
        )

    def test_handoff_feedback_preserves_conversation_order_after_edit(self) -> None:
        source = DiscussionInput(
            normalize_review_threads(({
                "id": "edited-thread",
                "isResolved": False,
                "isOutdated": False,
                "comments": {
                    "nodes": [
                        {
                            "url": "https://example.test/thread/edited",
                            "body": "Root request, edited later.",
                            "createdAt": "2026-07-14T02:00:00Z",
                            "lastEditedAt": "2026-07-14T06:00:00Z",
                            "author": {"login": "root-reviewer"},
                        },
                        {
                            "url": "https://example.test/thread/follow-up",
                            "body": "Newer follow-up.",
                            "createdAt": "2026-07-14T05:00:00Z",
                            "author": {"login": "follow-up-reviewer"},
                        },
                    ],
                },
            },)),
            "author",
            frozenset({"root-reviewer"}),
            "no",
        )

        filtered = reviewer_handoff_feedback(
            prepare_discussions(source),
            "2026-07-14T04:00:00Z",
            "author",
        )

        discussion = filtered.review_threads[0]
        prompt_input = reviewer_feedback_prompt_input(
            ClassificationDiscussion.from_record(discussion)
        )
        self.assertEqual(
            "Root request, edited later.\n\nNewer follow-up.",
            prompt_input["body"],
        )
        self.assertEqual("root-reviewer", prompt_input["requester"])
        self.assertEqual(
            "approver",
            discussion["discussion_facts"]["latest_comment_role"],
        )


if __name__ == "__main__":
    unittest.main()
