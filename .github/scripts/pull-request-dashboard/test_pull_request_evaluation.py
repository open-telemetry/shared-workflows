from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from dashboard import build_dashboard_update_for_pr
from dashboard_contracts import (
    DashboardRoute,
    DashboardState,
    EvaluationDraft,
    EvaluationFailure,
    EvaluationSuccess,
)
from classification_policy import (
    ActionDecision,
    ClassificationDiagnostics,
    ClassificationFailure,
    ClassificationSuccess,
    DiscussionAction,
    DiscussionClassifications,
    DiscussionIdentity,
    DiscussionKind,
)
from classification_test_support import FakeClassificationOperation
from copilot_review import COPILOT_ERROR_BODY, COPILOT_QUOTA_FAILURE_PREFIXES
from dashboard_state_update import accept_dashboard_update
from dashboard_test_support import (
    actor,
    check_source,
    commit_source,
    dashboard_facts,
    issue_comment,
    pull_request_metadata,
    pull_request_source,
    review_source,
    stored_dashboard_result,
)
from discussion_lifecycle import resolve_discussions
from github_cli import GhQuotaError, TransientGhError
from pr_status_comment import render_status_comment
from pull_request_source import normalize_pull_request_source
from pull_request_evaluation import (
    PullRequestEvaluationConfig,
    PullRequestEvaluationInput,
    _author_can_act,
    _handoff_feedback_routes_to_author,
    evaluate_pull_request,
)
from state import (
    decode_dashboard_state,
    decode_stored_result,
    encode_dashboard_state,
    encode_stored_result,
    stored_result,
)
from utils import is_maintenance_bot_author


def evaluation_config() -> PullRequestEvaluationConfig:
    return PullRequestEvaluationConfig(
        repo="owner/repo",
        owner="owner",
        repo_name="repo",
        approver_logins=frozenset({"reviewer"}),
        classifier_model="model",
        required_approvals=1,
        non_blocking_check_patterns=("optional-*",),
        require_clean_copilot_review_branches=frozenset({"main"}),
    )


def raw_pr(
    *,
    state: str = "OPEN",
    draft: bool = False,
    author: str = "author",
):
    return pull_request_source(pull_request=pull_request_metadata(
        state=state,
        is_draft=draft,
        title="Evaluation contract",
        author=actor(author),
        base_branch="feature",
    ))


class PullRequestEvaluationContractTest(unittest.IsolatedAsyncioTestCase):
    def test_handoff_feedback_routes_to_author_only_after_successful_feedback(
        self,
    ) -> None:
        identity = DiscussionIdentity(
            "feedback",
            DiscussionKind.TOP_LEVEL_FEEDBACK,
        )
        author = ClassificationSuccess(
            identity,
            ActionDecision(DiscussionAction.AUTHOR, "author action"),
        )
        reviewer = ClassificationSuccess(
            identity,
            ActionDecision(DiscussionAction.REVIEWER, "reviewer action"),
        )
        failed = ClassificationFailure(
            identity,
            ActionDecision(DiscussionAction.AUTHOR, "author action"),
            ClassificationDiagnostics(error="model failed"),
        )

        self.assertFalse(_handoff_feedback_routes_to_author(()))
        self.assertFalse(_handoff_feedback_routes_to_author((reviewer,)))
        self.assertFalse(_handoff_feedback_routes_to_author((author, failed)))
        self.assertTrue(_handoff_feedback_routes_to_author((reviewer, author)))

    def test_inputs_are_frozen(self) -> None:
        config = evaluation_config()
        source = PullRequestEvaluationInput(7)

        with self.assertRaises(FrozenInstanceError):
            config.required_approvals = 2  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            source.previous_result = stored_dashboard_result()  # type: ignore[misc]

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_merge_conflict_persists_until_github_confirms_clearance(
        self,
        fetch_source,
    ) -> None:
        pr = pull_request_metadata(base_branch="feature")
        previous = None
        for mergeable, checks, expected_conflicts in (
            ("CONFLICTING", (), "yes"),
            ("UNKNOWN", (check_source(state="FAILURE", bucket="fail"),), "yes"),
            ("UNKNOWN", (), "yes"),
            ("MERGEABLE", (), "no"),
        ):
            with self.subTest(mergeable=mergeable, checks=checks):
                fetch_source.return_value = pull_request_source(
                    pull_request=replace(pr, mergeable=mergeable, merge_state_status=""),
                    checks=checks,
                )
                result = await evaluate_pull_request(
                    evaluation_config(),
                    PullRequestEvaluationInput(7, previous),
                    FakeClassificationOperation(),
                )

                assert isinstance(result, EvaluationSuccess)
                previous = decode_stored_result(
                    encode_stored_result(stored_result(result)),
                )
                self.assertEqual(expected_conflicts, previous.facts.conflicts)
                body = render_status_comment({"state": "open"}, previous).lower()
                self.assertNotIn("merge conflicts", body)
                self.assertEqual(bool(checks), "required status check failures" in body)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_cleared_conflict_feedback_stays_retired_when_conflicts_return(
        self,
        fetch_source,
    ) -> None:
        pr = pull_request_metadata(base_branch="feature", merge_state_status="")
        original = issue_comment(
            actor=actor("reviewer"),
            body="Please merge the latest main and resolve the formatting conflicts.",
        )
        fresh = replace(original, database_id=2, url="https://example.test/comment/2")
        edited = replace(original, body="There are new conflicts. Please resolve them.")
        state = DashboardState()
        for mergeable, draft, comments, action_urls in (
            ("CONFLICTING", False, (original,), (original.url,)),
            ("UNKNOWN", False, (original,), (original.url,)),
            ("MERGEABLE", False, (original,), ()),
            ("CONFLICTING", False, (original,), ()),
            ("CONFLICTING", True, (original,), ()),
            ("CONFLICTING", False, (original,), ()),
            ("CONFLICTING", False, (original, fresh), (fresh.url,)),
            ("CONFLICTING", False, (edited, fresh), (edited.url, fresh.url)),
        ):
            with self.subTest(mergeable=mergeable, draft=draft, action_urls=action_urls):
                fetch_source.return_value = pull_request_source(
                    pull_request=replace(pr, mergeable=mergeable, is_draft=draft),
                    issue_comments=comments,
                    reviews=(review_source(state="APPROVED"),),
                )
                classifier = FakeClassificationOperation(DiscussionClassifications(
                    (),
                    tuple(
                        ClassificationSuccess(
                            DiscussionIdentity(
                                f"pr-issue-comment-{comment.database_id}",
                                DiscussionKind.TOP_LEVEL_FEEDBACK,
                            ),
                            ActionDecision(DiscussionAction.AUTHOR, "Resolve conflicts."),
                        )
                        for comment in comments
                    ),
                    (),
                ))
                update = await build_dashboard_update_for_pr(
                    "owner/repo", "owner", "repo", {7}, {"reviewer"},
                    7, "model", 1, [], state,
                    classification_service=classifier,
                )

                state = decode_dashboard_state(
                    encode_dashboard_state(accept_dashboard_update(update, state).dashboard_state),
                )
                self.assertEqual(draft, state.is_draft(7))
                result = state.result_for(7)
                if draft:
                    self.assertIsNone(result)
                    self.assertEqual([], classifier.requests)
                    continue
                assert result is not None
                self.assertEqual(
                    action_urls, result.facts.author_action_top_level_feedback_urls,
                )
                self.assertEqual(
                    DashboardRoute.AUTHOR if action_urls else DashboardRoute.MAINTAINER,
                    result.route,
                )
                self.assertEqual(
                    "no" if mergeable == "MERGEABLE" else "yes", result.facts.conflicts,
                )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_unknown_does_not_inherit_a_conflict_without_matching_refs(
        self,
        fetch_source,
    ) -> None:
        pr = pull_request_metadata(mergeable="UNKNOWN", merge_state_status="")
        previous = dashboard_facts(
            conflicts="yes",
            head_sha=pr.head_sha,
            conflict_base_branch=pr.base_branch,
        )
        for case, observed, prior in (
            ("first observation", pr, None),
            ("previously clear", pr, replace(previous, conflicts="no")),
            ("new head", replace(pr, head_sha="different"), previous),
            ("missing head", replace(pr, head_sha=""), replace(previous, head_sha="")),
            ("retargeted", replace(pr, base_branch="other"), previous),
            ("missing base", replace(pr, base_branch=""), previous),
            ("legacy result", pr, replace(previous, conflict_base_branch="")),
        ):
            with self.subTest(case=case):
                fetch_source.return_value = pull_request_source(pull_request=observed)
                result = await evaluate_pull_request(
                    evaluation_config(),
                    PullRequestEvaluationInput(
                        7,
                        stored_dashboard_result(7, facts=prior) if prior is not None else None,
                    ),
                    FakeClassificationOperation(),
                )

                assert isinstance(result, EvaluationSuccess)
                self.assertEqual("unknown", result.facts.conflicts)
                self.assertEqual("", result.facts.conflict_base_branch)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_success_uses_the_effective_copilot_author(
        self,
        fetch_raw,
    ) -> None:
        source = raw_pr(author="app/copilot-swe-agent")
        fetch_raw.return_value = replace(
            source,
            pull_request=replace(
                source.pull_request,
                assignees=(actor("human-author"),),
            ),
        )

        classifier = FakeClassificationOperation()
        result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7),
            classifier,
        )

        self.assertIsNotNone(result)
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual("human-author", result.facts.author)
        self.assertTrue(result.facts.author_can_act)
        self.assertEqual(7, result.pr_number)
        self.assertEqual("Evaluation contract", result.pr_title)
        self.assertEqual("https://example.test/pull/7", result.pr_url)
        self.assertEqual(len(classifier.requests), 1)
        self.assertEqual(classifier.requests[0].pr_number, 7)
        self.assertEqual(classifier.requests[0].model, "model")

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_copilot_bot_committer_is_not_recovered_as_the_human_author(
        self,
        fetch_source,
    ) -> None:
        fetch_source.return_value = pull_request_source(
            pull_request=pull_request_metadata(
                author=actor("app/copilot-swe-agent"),
            ),
            commits=(commit_source(
                committer=actor("copilot", kind="Bot"),
            ),),
        )

        result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7),
            FakeClassificationOperation(),
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual("app/copilot-swe-agent", result.facts.author)
        self.assertFalse(result.facts.author_can_act)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_automation_user_is_not_recovered_as_a_copilot_author(
        self,
        fetch_source,
    ) -> None:
        source = raw_pr(author="app/copilot-swe-agent")
        fetch_source.return_value = replace(
            source,
            pull_request=replace(
                source.pull_request,
                assignees=(actor("opentelemetrybot"),),
            ),
        )

        result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7),
            FakeClassificationOperation(),
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual("app/copilot-swe-agent", result.facts.author)
        self.assertFalse(result.facts.author_can_act)

    def test_maintenance_author_recognition_uses_known_github_shapes(self) -> None:
        for author in (
            "opentelemetrybot",
            "app/opentelemetrybot",
            "opentelemetrybot[bot]",
            "app/otelbot",
            "otelbot[bot]",
            "app/renovate",
            "renovate[bot]",
            "app/dependabot",
            "dependabot[bot]",
        ):
            with self.subTest(author=author):
                self.assertTrue(is_maintenance_bot_author(author))

        for author in (
            "human-author",
            "dependabot",
            "otelbot",
            "renovate",
        ):
            with self.subTest(author=author):
                self.assertFalse(is_maintenance_bot_author(author))

    def test_author_capability_separates_automation_from_delegation(self) -> None:
        for author in (
            actor("app/dependabot"),
            actor("renovate[bot]"),
            actor("app/custom-automation"),
            actor("opentelemetrybot"),
        ):
            with self.subTest(author=author.login):
                self.assertFalse(_author_can_act(author, author.login))

        self.assertTrue(_author_can_act(actor("human-author"), "human-author"))
        self.assertTrue(
            _author_can_act(actor("app/copilot-swe-agent"), "human-author")
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_only_dependency_bots_keep_copilot_coverage_after_a_push(
        self, fetch_source,
    ) -> None:
        earlier_review = review_source(actor=actor("Copilot"), commit_id="earlier-head")
        for author, needs_review in (
            ("app/renovate", False),
            ("dependabot[bot]", False),
            ("renovate", True),
            ("dependabot", True),
            ("otelbot[bot]", True),
            ("human-author", True),
        ):
            with self.subTest(author=author):
                fetch_source.return_value = pull_request_source(
                    pull_request=pull_request_metadata(author=actor(author)),
                    reviews=(earlier_review,),
                )
                result = await evaluate_pull_request(
                    evaluation_config(),
                    PullRequestEvaluationInput(7),
                    FakeClassificationOperation(),
                )

                assert isinstance(result, EvaluationSuccess)
                self.assertTrue(result.facts.copilot_review_stale)
                self.assertEqual(needs_review, result.facts.copilot_review_request_needed)
                self.assertEqual(needs_review, result.facts.copilot_review_outstanding)
                self.assertEqual(needs_review, result.facts.copilot_review_unreported)
                if not needs_review:
                    self.assertEqual(DashboardRoute.APPROVER, result.route)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_dependency_bot_still_needs_its_first_completed_review(
        self, fetch_source,
    ) -> None:
        copilot = review_source(actor=actor("Copilot"), commit_id="earlier-head")
        for reviews in (
            (),
            (replace(copilot, state="PENDING"),),
            (replace(copilot, body=COPILOT_ERROR_BODY),),
            (replace(copilot, body=COPILOT_QUOTA_FAILURE_PREFIXES[0]),),
        ):
            with self.subTest(reviews=reviews):
                fetch_source.return_value = pull_request_source(
                    pull_request=pull_request_metadata(author=actor("app/dependabot")),
                    reviews=reviews,
                )
                result = await evaluate_pull_request(
                    evaluation_config(),
                    PullRequestEvaluationInput(7),
                    FakeClassificationOperation(),
                )

                assert isinstance(result, EvaluationSuccess)
                self.assertTrue(result.facts.copilot_review_request_needed)
                self.assertTrue(result.facts.copilot_review_unreported)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_opentelemetrybot_pr_routes_to_reviewers_then_maintainers(
        self,
        fetch_source,
    ) -> None:
        source = raw_pr(author="opentelemetrybot")
        approved_source = replace(
            source,
            reviews=(review_source(state="APPROVED"),),
        )
        fetch_source.side_effect = (
            replace(
                source,
                checks=(check_source(state="FAILURE", bucket="fail"),),
            ),
            replace(
                approved_source,
                checks=(check_source(state="FAILURE", bucket="fail"),),
            ),
        )

        awaiting_approval = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7715),
            FakeClassificationOperation(),
        )
        approved = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7715),
            FakeClassificationOperation(),
        )

        self.assertIsInstance(awaiting_approval, EvaluationSuccess)
        self.assertIsInstance(approved, EvaluationSuccess)
        assert isinstance(awaiting_approval, EvaluationSuccess)
        assert isinstance(approved, EvaluationSuccess)
        self.assertEqual("opentelemetrybot", awaiting_approval.facts.author)
        self.assertTrue(awaiting_approval.facts.is_maintenance_bot)
        self.assertFalse(awaiting_approval.facts.author_can_act)
        self.assertEqual(DashboardRoute.APPROVER, awaiting_approval.route)
        self.assertEqual(1, approved.facts.approval_count)
        self.assertEqual(DashboardRoute.MAINTAINER, approved.route)

    @patch(
        "pull_request_evaluation.resolve_discussions",
        wraps=resolve_discussions,
    )
    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_cached_top_level_history_reaches_the_discussion_lifecycle(
        self,
        fetch_raw,
        resolve,
    ) -> None:
        fetch_raw.return_value = raw_pr()
        history = {
            "pr-review-456": {"evidence": {"commit": "2026-08-16T07:30:00Z"}},
        }

        result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(
                7,
                previous_result=stored_dashboard_result(
                    7,
                    top_level_history=history,
                ),
            ),
            FakeClassificationOperation(),
        )

        self.assertIsNotNone(result)
        assert result is not None
        resolve.assert_called_once()
        self.assertEqual(history, dict(resolve.call_args.args[2]))

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_open_draft_has_a_non_routed_result_without_classification(
        self,
        fetch_source,
    ) -> None:
        fetch_source.return_value = raw_pr(draft=True)
        classifier = FakeClassificationOperation()

        result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7),
            classifier,
        )

        self.assertEqual(
            EvaluationDraft(
                pr_number=7,
                pr_title="Evaluation contract",
                pr_url="https://example.test/pull/7",
            ),
            result,
        )
        self.assertEqual([], classifier.requests)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_closed_pull_request_has_no_result(self, fetch_source) -> None:
        fetch_source.return_value = raw_pr(state="CLOSED")

        self.assertIsNone(
            await evaluate_pull_request(
                evaluation_config(),
                PullRequestEvaluationInput(7),
                FakeClassificationOperation(),
            )
        )

    async def test_transient_github_failure_has_the_stable_error_shape(self) -> None:
        error = TransientGhError("temporary")
        with patch(
            "pull_request_evaluation.fetch_pull_request_source",
            side_effect=error,
        ):
            result = await evaluate_pull_request(
                evaluation_config(),
                PullRequestEvaluationInput(7),
                FakeClassificationOperation(),
            )

        self.assertIsInstance(result, EvaluationFailure)
        assert isinstance(result, EvaluationFailure)
        self.assertEqual(7, result.pr_number)
        self.assertIs(result.route, DashboardRoute.TRANSIENT_FAILURE)
        self.assertEqual(repr(error), result.error)
        self.assertIsNone(result.facts)
        self.assertEqual((), result.diagnostics.review_threads)

    async def test_quota_error_escapes_only_for_maintenance_recovery(self) -> None:
        error = GhQuotaError(retry_after_seconds=120)
        with patch("pull_request_evaluation.fetch_pull_request_source", side_effect=error):
            with patch.dict("os.environ", {"PR_DASHBOARD_QUOTA_RECOVERY": "true"}):
                with self.assertRaises(GhQuotaError):
                    await evaluate_pull_request(
                        evaluation_config(), PullRequestEvaluationInput(7), FakeClassificationOperation(),
                    )
            with patch.dict("os.environ", {"PR_DASHBOARD_QUOTA_RECOVERY": "false"}):
                result = await evaluate_pull_request(
                    evaluation_config(), PullRequestEvaluationInput(7), FakeClassificationOperation(),
                )
                self.assertIsInstance(result, EvaluationFailure)
                self.assertIs(result.route, DashboardRoute.UNKNOWN)

    async def test_unexpected_failure_is_contained_and_logged(self) -> None:
        error = ValueError("broken")
        with (
            patch(
                "pull_request_evaluation.fetch_pull_request_source",
                side_effect=error,
            ),
            patch("pull_request_evaluation.traceback.print_exc") as print_exc,
        ):
            result = await evaluate_pull_request(
                evaluation_config(),
                PullRequestEvaluationInput(7),
                FakeClassificationOperation(),
            )

        self.assertIsInstance(result, EvaluationFailure)
        assert isinstance(result, EvaluationFailure)
        self.assertIs(DashboardRoute.UNKNOWN, result.route)
        self.assertEqual(repr(error), result.error)
        print_exc.assert_called_once_with()

    @patch(
        "routing_decision.utc_now",
        return_value=datetime(2026, 8, 16, 9, tzinfo=timezone.utc),
    )
    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_mixed_metadata_shapes_produce_equivalent_typed_results(
        self,
        fetch_source,
        _utc_now,
    ) -> None:
        common = {
            "commits": [],
            "issue_comments": [],
            "review_comments": [],
            "reviews": [],
            "review_threads": [],
            "review_requests": [],
            "checks": [],
            "non_blocking_check_failures": [],
        }
        gh_source = normalize_pull_request_source({
            **common,
            "pr": {
                "id": "PR_7",
                "number": 7,
                "state": "OPEN",
                "isDraft": False,
                "title": "Equivalent",
                "body": "Body",
                "url": "https://example.test/pull/7",
                "author": {"login": "author"},
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "createdAt": "2026-08-16T07:00:00Z",
                "updatedAt": "2026-08-16T08:00:00Z",
                "headRefOid": "abcdef123456",
                "headRefName": "feature",
                "baseRefName": "main",
            },
        })
        rest_source = normalize_pull_request_source({
            **common,
            "pr": {
                "node_id": "PR_7",
                "number": 7,
                "state": "open",
                "draft": False,
                "title": "Equivalent",
                "body": "Body",
                "html_url": "https://example.test/pull/7",
                "user": {"login": "author"},
                "mergeable": "MERGEABLE",
                "merge_state_status": "CLEAN",
                "created_at": "2026-08-16T07:00:00Z",
                "updated_at": "2026-08-16T08:00:00Z",
                "head": {"sha": "abcdef123456", "ref": "feature"},
                "base": {"ref": "main"},
            },
        })
        fetch_source.side_effect = (gh_source, rest_source)
        previous = stored_dashboard_result(
            7,
            facts=dashboard_facts(author_nudge_episode_id="episode"),
        )

        gh_result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7, previous),
            FakeClassificationOperation(),
        )
        rest_result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7, previous),
            FakeClassificationOperation(),
        )

        self.assertIsInstance(gh_result, EvaluationSuccess)
        self.assertEqual(gh_result, rest_result)


if __name__ == "__main__":
    unittest.main()
