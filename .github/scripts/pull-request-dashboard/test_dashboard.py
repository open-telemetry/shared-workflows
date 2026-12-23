from __future__ import annotations

from argparse import Namespace
import asyncio
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest.mock import ANY, AsyncMock, Mock, call, patch

from copilot_review import set_copilot_review_request_needed
from github_cli import GhQuotaError
from process_queue_batch import BackfillQuotaDeferred, Claim, DashboardBatchProcessor, WorkItem
from dashboard import (
    BACKFILL_RECORDED_FAILURE_STATUS,
    apply_targeted_dashboard_update,
    backfill_failed_pr_numbers,
    build_dashboard_update_for_pr,
    complete_initial_backfill_if_ready,
    main,
    remove_cached_dashboard_prs,
    select_backfill_prs,
    set_backfill_pr_failed,
    update_backfill_progress,
    update_dashboard_for_backfill,
    update_dashboard_via_state_branch,
    write_initial_backfill_output,
)
from dashboard_state_update import (
    DashboardStateUpdate,
    accept_dashboard_update,
    prepare_dashboard_update,
)
from dashboard_contracts import (
    CopilotReviewCycleUpdate,
    DashboardCommandReply,
    DashboardFacts,
    DashboardRoute,
    DashboardState,
    EvaluationFailure,
    EvaluationResult,
    EvaluationSuccess,
    ReviewerSummary,
    RoutingHandoff,
    StoredDashboardResult,
)
from dashboard_override import (
    override_ack_marker,
    persistent_handoff_marker,
    render_command_reply,
    top_level_feedback_cutoff_marker,
)
from dashboard_test_support import (
    actor,
    check_source,
    copilot_review_cycle,
    dashboard_facts,
    dashboard_state,
    evaluation_success,
    issue_comment,
    pull_request_metadata,
    pull_request_source,
    review_request,
    review_source,
    review_thread,
    review_thread_comment,
    stored_dashboard_result,
)
from delivery import initialize_delivery_state
from classification_execution import (
    ClassificationExecutionRequest,
    ClassificationOperation,
    ClassificationService,
    ModelRunRequest,
)
from classification_policy import (
    ActionDecision,
    AuthorCommentDecision,
    ClassificationDiagnostics,
    ClassificationFailure,
    ClassificationSuccess,
    DiscussionAction,
    DiscussionClassifications,
    DiscussionIdentity,
    DiscussionKind,
    FeedbackOutcome,
    RawModelResponse,
    resolve_review_thread_policy,
)
from classification_test_support import (
    FakeClassificationOperation,
    FakeModelRunner,
    MemoryClassificationCacheStore,
    prompt_items,
    successful_response,
)
from pull_request_source import (
    PullRequestSource,
    fetch_pull_request_source,
    normalize_actor,
    normalize_pull_request_source,
)
from pull_request_evaluation import (
    PullRequestEvaluationConfig,
    PullRequestEvaluationInput,
    _assign_author_nudge_episode,
    _author_action_discussion_urls,
    _compute_facts as evaluation_compute_facts,
    evaluate_pull_request,
)
from pull_request_activity import PullRequestActivity
from pr_status_comment import render_status_comment
from render import render_pr_tables, reviewers_cell_text
from reviewer_state import ReviewerInput, prepare_reviewers
from routing_decision import resolve_routing
from state import (
    COPILOT_REVIEW_DISPATCH_STATE_FILE,
    COPILOT_REVIEW_FALLBACK_STATE_VERSION,
    COPILOT_REVIEW_REQUEST_STATE_FILE,
    decode_dashboard_facts,
    encode_dashboard_facts,
    load_copilot_review_cycles,
    save_dashboard_state_cache,
    stored_result,
)


FAILED_CLASSIFICATION = ClassificationFailure(
    DiscussionIdentity("failed", DiscussionKind.TOP_LEVEL_FEEDBACK),
    ActionDecision(DiscussionAction.AUTHOR, "model failed"),
    ClassificationDiagnostics(error="model failed"),
)


def action_classification(
    discussion_id: str,
    kind: DiscussionKind,
    action: DiscussionAction,
    reason: str,
) -> ClassificationSuccess:
    return ClassificationSuccess(
        DiscussionIdentity(discussion_id, kind),
        ActionDecision(action, reason),
    )


def evaluation_facts(
    raw: dict[str, object],
    author: str,
    events: list[dict[str, object]],
    reviewers: set[str] | None = None,
    previous_facts: DashboardFacts | None = None,
) -> DashboardFacts:
    source = normalize_pull_request_source(raw)
    prepared_reviewers = prepare_reviewers(
        ReviewerInput(
            tuple(events),
            source.review_requests,
            source.pull_request.assignees,
            author,
        )
    )
    return evaluation_compute_facts(
        source,
        author,
        PullRequestActivity(tuple(events), None, None, None),
        prepared_reviewers,
        frozenset(reviewers or set()),
        previous_facts or dashboard_facts(),
    )


def evaluation_config(
    *,
    require_clean_copilot_review_branches: list[str] | None = None,
) -> PullRequestEvaluationConfig:
    return PullRequestEvaluationConfig(
        repo="owner/repo",
        owner="owner",
        repo_name="repo",
        approver_logins=frozenset({"reviewer"}),
        classifier_model="model",
        required_approvals=1,
        require_clean_copilot_review_branches=frozenset(
            require_clean_copilot_review_branches or []
        ),
    )


async def evaluate_pr(
    pr_summary: dict[str, object],
    *,
    previous_result: StoredDashboardResult | None = None,
    require_clean_copilot_review_branches: list[str] | None = None,
    classification_service: ClassificationOperation | None = None,
) -> EvaluationResult | None:
    return await evaluate_pull_request(
        evaluation_config(
            require_clean_copilot_review_branches=(
                require_clean_copilot_review_branches
            )
        ),
        PullRequestEvaluationInput(
            pr_number=int(pr_summary["number"]),
            previous_result=previous_result,
        ),
        classification_service or FakeClassificationOperation(),
    )


class ReviewThreadPolicyOperation(FakeClassificationOperation):
    async def classify(
        self,
        request: ClassificationExecutionRequest,
    ) -> DiscussionClassifications:
        self.requests.append(request)
        plan = resolve_review_thread_policy(request.review_threads, {})
        return DiscussionClassifications(plan.resolved, (), ())


class AuthorNudgeEpisodeTest(unittest.TestCase):
    def test_preserves_episode_while_route_remains_author(self) -> None:
        facts = _assign_author_nudge_episode(
            dashboard_facts(),
            DashboardRoute.AUTHOR,
            stored_dashboard_result(
                facts=dashboard_facts(author_nudge_episode_id="abc123"),
            ),
            [],
        )

        self.assertEqual("abc123", facts.author_nudge_episode_id)

    @patch("pull_request_evaluation.uuid.uuid4")
    def test_starts_new_episode_after_known_route_departure(self, uuid4: Mock) -> None:
        uuid4.return_value.hex = "def456"
        facts = _assign_author_nudge_episode(
            dashboard_facts(),
            DashboardRoute.AUTHOR,
            stored_dashboard_result(route=DashboardRoute.APPROVER),
            [{
                "performed_via_github_app": {"slug": "opentelemetry-pr-dashboard"},
                "body": (
                    "<!-- pull-request-dashboard-status -->\n"
                    "<!-- pull-request-dashboard-author-nudge-episode:abc123 -->"
                ),
            }],
        )

        self.assertEqual("def456", facts.author_nudge_episode_id)

    def test_recovers_episode_from_status_comment_after_cache_loss(self) -> None:
        facts = _assign_author_nudge_episode(
            dashboard_facts(),
            DashboardRoute.AUTHOR,
            None,
            [{
                "performed_via_github_app": {"slug": "opentelemetry-pr-dashboard"},
                "body": (
                    "<!-- pull-request-dashboard-status -->\n"
                    "<!-- pull-request-dashboard-author-nudge-episode:abc123 -->"
                ),
            }],
        )

        self.assertEqual("abc123", facts.author_nudge_episode_id)

    @patch("pull_request_evaluation.uuid.uuid4")
    def test_starts_new_episode_after_stale_close(self, uuid4: Mock) -> None:
        uuid4.return_value.hex = "def456"
        app = {"slug": "opentelemetry-pr-dashboard"}
        facts = _assign_author_nudge_episode(
            dashboard_facts(),
            DashboardRoute.AUTHOR,
            None,
            [
                {
                    "performed_via_github_app": app,
                    "body": (
                        "<!-- pull-request-dashboard-status -->\n"
                        "<!-- pull-request-dashboard-author-nudge-episode:abc123 -->"
                    ),
                },
                {
                    "performed_via_github_app": app,
                    "body": "<!-- pull-request-dashboard-stale-close:abc123 -->",
                },
            ],
        )

        self.assertEqual("def456", facts.author_nudge_episode_id)

    @patch("pull_request_evaluation.uuid.uuid4")
    def test_starts_new_episode_when_reopened_before_refresh(
        self, uuid4: Mock
    ) -> None:
        uuid4.return_value.hex = "def456"
        facts = _assign_author_nudge_episode(
            dashboard_facts(),
            DashboardRoute.AUTHOR,
            stored_dashboard_result(
                facts=dashboard_facts(author_nudge_episode_id="abc123"),
            ),
            [{
                "performed_via_github_app": {"slug": "opentelemetry-pr-dashboard"},
                "body": "<!-- pull-request-dashboard-stale-close:abc123 -->",
            }],
        )

        self.assertEqual("def456", facts.author_nudge_episode_id)

    def test_pending_stale_close_does_not_reset_episode(self) -> None:
        # The PR is still open and the close was interrupted, so the retry
        # must finish it under the same episode.
        facts = _assign_author_nudge_episode(
            dashboard_facts(),
            DashboardRoute.AUTHOR,
            stored_dashboard_result(
                facts=dashboard_facts(author_nudge_episode_id="abc123"),
            ),
            [{
                "performed_via_github_app": {"slug": "opentelemetry-pr-dashboard"},
                "body": "<!-- pull-request-dashboard-stale-close-pending:abc123 -->",
            }],
        )

        self.assertEqual("abc123", facts.author_nudge_episode_id)

    def test_preserves_episode_while_route_is_held_for_gates(self) -> None:
        facts = _assign_author_nudge_episode(
            dashboard_facts(route_held_for_gates=True),
            DashboardRoute.AUTHOR,
            stored_dashboard_result(
                facts=dashboard_facts(author_nudge_episode_id="abc123"),
            ),
            [],
        )

        self.assertEqual("abc123", facts.author_nudge_episode_id)

    def test_preserves_episode_while_pr_is_conflicted(self) -> None:
        facts = _assign_author_nudge_episode(
            dashboard_facts(conflicts="yes"),
            DashboardRoute.AUTHOR,
            stored_dashboard_result(
                facts=dashboard_facts(author_nudge_episode_id="abc123"),
            ),
            [],
        )

        self.assertEqual("abc123", facts.author_nudge_episode_id)

class PullRequestSourceFetchTest(unittest.TestCase):
    def test_uses_graphql_issue_comments_without_rest_join(self) -> None:
        issue_comments = [{"id": 101, "body": "GraphQL comment"}]
        rest_payloads = {
            "/repos/owner/repo/pulls/7/comments?per_page=100": [
                {"id": 201, "body": "Review comment"}
            ],
            "/repos/owner/repo/pulls/7/commits?per_page=100": [
                {"sha": "abcdef123456"}
            ],
        }

        def gh_api(path: str, paginate: bool) -> list[dict]:
            self.assertTrue(paginate)
            return rest_payloads[path]

        with (
            patch(
                "pull_request_source.gh_pr_view",
                return_value={
                    "id": "PR_node",
                    "state": "OPEN",
                    "baseRefName": "main",
                },
            ),
            patch(
                "pull_request_source.fetch_pr_issue_comments",
                return_value=issue_comments,
            ) as fetch_issue_comments,
            patch(
                "pull_request_source.gh_api",
                side_effect=gh_api,
            ) as source_rest_api,
            patch("pull_request_source.fetch_review_threads", return_value=[]),
            patch("pull_request_source.fetch_review_requests", return_value=[]),
            patch(
                "pull_request_source.fetch_pr_reviews",
                return_value=[],
            ),
            patch(
                "pull_request_source.gh_pr_check_rollup",
                return_value={
                    "head_oid": "",
                    "required": [],
                    "non_blocking_failures": [],
                    "code_scanning": [],
                    "pending": [],
                },
            ),
            patch("pull_request_source.gh_branch_rules", return_value=[]),
            patch(
                "pull_request_source.include_missing_required_checks",
                return_value=[],
            ),
        ):
            source = fetch_pull_request_source(
                "owner/repo",
                "owner",
                "repo",
                7,
            )

        self.assertEqual(101, source.issue_comments[0].database_id)
        fetch_issue_comments.assert_called_once_with("owner", "repo", 7)
        self.assertEqual(
            {
                call.args[0]
                for call in source_rest_api.call_args_list
            },
            set(rest_payloads),
        )


class DashboardEvaluationHandoffTest(unittest.IsolatedAsyncioTestCase):
    @patch("dashboard.evaluate_pull_request")
    async def test_passes_the_cached_result_and_wraps_the_evaluation(
        self,
        evaluate: Mock,
    ) -> None:
        top_level_history = {
            "feedback": {
                "kind": "commit",
                "timestamp": "2026-08-16T08:00:00Z",
            }
        }
        starting_result = stored_dashboard_result(
            7,
            facts=dashboard_facts(head_sha="old-head"),
            top_level_history=top_level_history,
        )
        evaluated_result = evaluation_success(
            7,
            route=DashboardRoute.APPROVER,
            facts=dashboard_facts(head_sha="new-head"),
            top_level_history=top_level_history,
        )
        evaluate.return_value = evaluated_result

        update = await build_dashboard_update_for_pr(
            "owner/repo",
            "owner",
            "repo",
            {7},
            {"reviewer"},
            7,
            "model",
            1,
            ["optional-*"],
            dashboard_state(starting_result),
            ["main"],
            classification_service=FakeClassificationOperation(),
        )

        config, source, _classifier = evaluate.call_args.args
        self.assertEqual(starting_result, source.previous_result)
        self.assertEqual(frozenset({"reviewer"}), config.approver_logins)
        self.assertEqual(("optional-*",), config.non_blocking_check_patterns)
        self.assertEqual(
            frozenset({"main"}),
            config.require_clean_copilot_review_branches,
        )
        self.assertEqual(starting_result, update.prepared.starting_result)
        self.assertEqual(evaluated_result, update.evaluated_result)


class DashboardReviewCycleSnapshotTest(unittest.IsolatedAsyncioTestCase):
    async def test_both_update_paths_read_delivery_state_before_evaluation(self) -> None:
        for pr_number in (7, None):
            with self.subTest(pr_number=pr_number), tempfile.TemporaryDirectory() as directory:
                checkout = Path(directory)
                (checkout / "repo").mkdir()
                (checkout / "repo" / "copilot-review-fallback-state.json").write_text(
                    json.dumps({"version": 1, "prs": {"7": {
                        "quota_failure_ids": [10],
                        "attempted_at": "2026-08-16T11:59:00Z",
                        "exhausted": True,
                    }}}),
                    encoding="utf-8",
                )
                args = Namespace(
                    repo="owner/repo",
                    state_branch="otelbot/pull-request-dashboard-state/repo",
                    pr_number=pr_number,
                )
                with (
                    patch.dict(os.environ, {"COPILOT_REVIEW_FALLBACK_AVAILABLE": "true"}),
                    patch("dashboard.state_branch.configure_git") as configure,
                    patch(
                        "dashboard.state_branch.accepted_state_dir",
                        return_value=nullcontext(checkout),
                    ) as snapshot,
                    patch("dashboard.CopilotSdkModelRunner"),
                    patch("dashboard.update_dashboard_for_pr_number", new_callable=AsyncMock) as targeted,
                    patch("dashboard.update_dashboard_for_backfill", new_callable=AsyncMock) as backfill,
                ):
                    targeted.return_value = backfill.return_value = 0
                    self.assertEqual(0, await update_dashboard_via_state_branch(args, checkout))
                configure.assert_called_once()
                snapshot.assert_called_once_with(
                    "otelbot/pull-request-dashboard-delivery/repo", required=False,
                )
                self.assertEqual({
                    "7": copilot_review_cycle(
                        "", requester="fallback", phase="unknown",
                        started_at="2026-08-16T11:59:00+00:00", sent_at="",
                        dispatch_id="legacy-2026-08-16T11:59:00+00:00",
                    ),
                }, args.copilot_review_cycles)
                if pr_number is None:
                    backfill.assert_awaited_once()
                    targeted.assert_not_awaited()
                else:
                    targeted.assert_awaited_once()
                    backfill.assert_not_awaited()

    async def test_primary_cycles_are_read_without_a_fallback_token(self) -> None:
        args = Namespace(
            repo="owner/repo", pr_number=7,
            state_branch="otelbot/pull-request-dashboard-state/repo",
        )
        cycle = copilot_review_cycle("current-head", phase="unknown")
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            (checkout / "repo").mkdir()
            (checkout / "repo" / COPILOT_REVIEW_DISPATCH_STATE_FILE).write_text(json.dumps({
                "version": COPILOT_REVIEW_FALLBACK_STATE_VERSION, "prs": {"7": asdict(cycle)},
            }), encoding="utf-8")
            with (
                patch.dict(os.environ, {"COPILOT_REVIEW_FALLBACK_AVAILABLE": "false"}),
                patch("dashboard.state_branch.configure_git"),
                patch(
                    "dashboard.state_branch.accepted_state_dir",
                    return_value=nullcontext(checkout),
                ) as snapshot,
                patch("dashboard.CopilotSdkModelRunner"),
                patch("dashboard.update_dashboard_for_pr_number", new_callable=AsyncMock) as update,
            ):
                update.return_value = 0
                self.assertEqual(0, await update_dashboard_via_state_branch(args, checkout))
            snapshot.assert_called_once()
            self.assertEqual({"7": cycle}, args.copilot_review_cycles)

    async def test_first_delivery_keeps_legacy_accepted_receipts_after_refresh(self) -> None:
        args = Namespace(
            repo="owner/repo", pr_number=7,
            state_branch="otelbot/pull-request-dashboard-state/repo",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accepted = root / "accepted"
            accepted_repo = accepted / "repo"
            accepted_repo.mkdir(parents=True)
            receipt = accepted_repo / COPILOT_REVIEW_REQUEST_STATE_FILE
            legacy = json.dumps({"version": 11, "prs": {"7": {
                "head_sha": "previous-head", "requested_at": "2026-08-16T11:59:00Z",
            }}})
            receipt.write_text(legacy, encoding="utf-8")
            with (
                patch("dashboard.state_branch.configure_git"),
                patch(
                    "dashboard.state_branch.accepted_state_dir",
                    side_effect=[nullcontext(None), nullcontext(accepted)],
                ) as snapshot,
                patch("dashboard.CopilotSdkModelRunner"),
                patch("dashboard.update_dashboard_for_pr_number", new_callable=AsyncMock) as update,
            ):
                update.return_value = 0
                self.assertEqual(0, await update_dashboard_via_state_branch(args, accepted))
            snapshot.assert_has_calls([
                call("otelbot/pull-request-dashboard-delivery/repo", required=False),
                call(args.state_branch, required=False),
            ])
            migrated = args.copilot_review_cycles["7"]
            self.assertEqual("unknown", migrated.phase)
            self.assertEqual("2026-08-16T11:59:00+00:00", migrated.started_at)

            with patch("state._state_dir", accepted_repo), patch("state._using_delivery_state", False):
                save_dashboard_state_cache(dashboard_state(stored_dashboard_result(
                    7, facts=dashboard_facts(head_sha="next-head"),
                )))
            self.assertEqual(legacy, receipt.read_text(encoding="utf-8"))

            with patch("state._state_dir", root / "delivery" / "repo"):
                initialize_delivery_state(accepted_repo)
                self.assertEqual({"7": migrated}, load_copilot_review_cycles())


class PullRequestEvaluationTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def raw_pr(
        *,
        checks: list[dict[str, object]] | None = None,
    ) -> PullRequestSource:
        return pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            checks=tuple(
                check_source(**check)
                for check in checks or []
            ),
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_initial_review_requests_apply_only_to_configured_branches(
        self, fetch_raw: Mock
    ) -> None:
        for base_branch in ("main", "feature"):
            for quota_failure in (False, True):
                with self.subTest(
                    base_branch=base_branch, quota_failure=quota_failure
                ):
                    fetch_raw.return_value = pull_request_source(
                        pull_request=pull_request_metadata(
                            base_branch=base_branch,
                            head_sha="current-head",
                        ),
                        reviews=(review_source(
                            actor=actor("copilot-pull-request-reviewer[bot]"),
                            commit_id="current-head",
                            state="COMMENTED",
                            body=(
                                "Copilot was unable to review this pull request "
                                "because the user who requested the review has "
                                "reached their quota limit."
                            ),
                        ),) if quota_failure else (),
                    )

                    result = await evaluate_pr(
                        {"number": 7},
                        require_clean_copilot_review_branches=["main"],
                    )

                    self.assertIsInstance(result, EvaluationSuccess)
                    assert isinstance(result, EvaluationSuccess)
                    self.assertFalse(result.facts.copilot_review_exists)
                    self.assertEqual(
                        quota_failure,
                        result.facts.copilot_review_quota_exhausted,
                    )
                    self.assertEqual(
                        base_branch == "main" and not quota_failure,
                        result.facts.copilot_review_request_needed,
                    )
                    self.assertEqual(
                        base_branch == "main" and not quota_failure,
                        result.facts.copilot_review_unreported,
                    )
                    self.assertEqual(
                        DashboardRoute.APPROVER
                        if quota_failure or base_branch != "main"
                        else DashboardRoute.AUTHOR,
                        result.route,
                    )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_error_notice_retries_current_head_review(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(
                base_branch="main",
                head_sha="current-head",
            ),
            reviews=(review_source(
                actor=actor("copilot-pull-request-reviewer[bot]"),
                commit_id="current-head",
                state="COMMENTED",
                body=(
                    "Copilot encountered an error and was unable to review this "
                    "pull request. You can try again by re-requesting a review."
                ),
            ),),
        )

        for previous_route in ("author", "approver"):
            with self.subTest(previous_route=previous_route):
                result = await evaluate_pr(
                    {"number": 7},
                    previous_result=stored_dashboard_result(
                        7,
                        previous_route,
                        facts=dashboard_facts(
                            head_sha="current-head",
                            copilot_review_exists=True,
                        ),
                    ),
                    require_clean_copilot_review_branches=["main"],
                )

                self.assertIsInstance(result, EvaluationSuccess)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(1, result.facts.copilot_review_error_count)
                self.assertFalse(result.facts.copilot_review_exists)
                self.assertFalse(result.facts.copilot_review_quota_exhausted)
                self.assertTrue(result.facts.copilot_review_request_needed)
                self.assertTrue(result.facts.copilot_review_unreported)
                self.assertEqual(
                    previous_route == "author", result.facts.route_held_for_gates
                )
                self.assertEqual(DashboardRoute(previous_route), result.route)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_error_budget_releases_gate_and_resets_on_push(
        self, fetch_raw: Mock
    ) -> None:
        errors = tuple(
            review_source(
                database_id=review_id,
                actor=actor("copilot-pull-request-reviewer[bot]"),
                commit_id="current-head",
                body=(
                    "Copilot encountered an error and was unable to review this "
                    "pull request. You can try again by re-requesting a review."
                ),
            )
            for review_id in (10, 11, 12)
        )
        previous_result = None
        for head_sha, error_count in (
            ("current-head", 1),
            ("current-head", 2),
            ("current-head", 2),
            ("current-head", 3),
            ("next-head", 3),
        ):
            with self.subTest(head=head_sha, errors=error_count):
                fetch_raw.return_value = pull_request_source(
                    pull_request=pull_request_metadata(
                        base_branch="main", head_sha=head_sha,
                    ),
                    reviews=errors[:error_count],
                )
                result = await evaluate_pr(
                    {"number": 7},
                    previous_result=previous_result,
                    require_clean_copilot_review_branches=["main"],
                )

                self.assertIsInstance(result, EvaluationSuccess)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(
                    error_count if head_sha == "current-head" else 0,
                    result.facts.copilot_review_error_count,
                )
                self.assertEqual(
                    error_count < 2 or head_sha == "next-head",
                    result.facts.copilot_review_request_needed,
                )
                self.assertEqual(
                    error_count < 2 or head_sha == "next-head",
                    result.facts.copilot_review_outstanding,
                )
                self.assertEqual(
                    error_count < 2 or head_sha == "next-head",
                    result.facts.copilot_review_unreported,
                )
                self.assertFalse(result.facts.copilot_review_exists)
                self.assertFalse(result.facts.route_hold_expired)
                self.assertEqual(
                    DashboardRoute.AUTHOR if error_count < 2 else DashboardRoute.APPROVER,
                    result.route,
                )
                if head_sha == "current-head" and error_count >= 2:
                    self.assertIsNone(result.facts.route_held_since)
                previous_result = stored_dashboard_result(
                    7, result.route, facts=result.facts,
                )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_error_budget_does_not_release_required_check_gate(
        self, fetch_raw: Mock
    ) -> None:
        for bucket in ("fail", "pending"):
            with self.subTest(bucket=bucket):
                fetch_raw.return_value = pull_request_source(
                    pull_request=pull_request_metadata(
                        base_branch="main", head_sha="current-head",
                    ),
                    checks=(check_source(name="CI", bucket=bucket),),
                    reviews=tuple(
                        review_source(
                            database_id=review_id,
                            actor=actor("copilot"),
                            commit_id="current-head",
                            body=(
                                "Copilot encountered an error and was unable to review "
                                "this pull request. You can try again by re-requesting "
                                "a review."
                            ),
                        )
                        for review_id in (10, 11)
                    ),
                )
                result = await evaluate_pr(
                    {"number": 7},
                    require_clean_copilot_review_branches=["main"],
                )

                self.assertIsInstance(result, EvaluationSuccess)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(2, result.facts.copilot_review_error_count)
                self.assertFalse(result.facts.copilot_review_request_needed)
                self.assertFalse(result.facts.copilot_review_outstanding)
                self.assertFalse(result.facts.route_hold_expired)
                self.assertEqual(DashboardRoute.AUTHOR, result.route)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_old_quota_notices_and_cached_flags_do_not_disable_a_new_head(
        self, fetch_raw: Mock
    ) -> None:
        for reviews in (
            (review_source(
                actor=actor("copilot"),
                commit_id="old-head",
                body=(
                    "Copilot was unable to review this pull request because "
                    "the user who requested the review has reached their quota limit."
                ),
            ),),
            (),
            (review_source(
                actor=actor("copilot"),
                commit_id="old-head",
                body="No issues found.",
            ),),
        ):
            with self.subTest(reviews=reviews):
                fetch_raw.return_value = pull_request_source(
                    pull_request=pull_request_metadata(
                        head_sha="new-head",
                        base_branch="main",
                    ),
                    reviews=reviews,
                )
                result = await evaluate_pr(
                    {"number": 7},
                    previous_result=stored_dashboard_result(
                        7,
                        "author",
                        facts=dashboard_facts(
                            head_sha="old-head",
                            copilot_review_quota_exhausted=True,
                            route_held_since="2026-08-16T11:59:00Z",
                            route_held_for_gates=True,
                        ),
                    ),
                    require_clean_copilot_review_branches=["main"],
                )

                self.assertIsInstance(result, EvaluationSuccess)
                assert isinstance(result, EvaluationSuccess)
                self.assertFalse(result.facts.copilot_review_quota_exhausted)
                self.assertTrue(result.facts.copilot_review_request_needed)
                self.assertTrue(result.facts.copilot_review_outstanding)
                self.assertTrue(result.facts.copilot_review_unreported)

    @patch("routing_decision.utc_now", return_value=datetime(2026, 8, 16, 12, tzinfo=timezone.utc))
    @patch("pull_request_evaluation.utc_now", return_value=datetime(2026, 8, 16, 12, tzinfo=timezone.utc))
    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_unknown_acceptance_waits_despite_quota_and_no_pending_indicator(
        self, fetch_raw, _cycle_clock, _routing_clock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha="new-head", base_branch="main"),
            reviews=(review_source(
                database_id=11, actor=actor("copilot"), commit_id="new-head",
                body="Copilot was unable to review this pull request because the user who requested the review has insufficient remaining quota.",
                submitted_at="2026-08-16T12:00:00Z",
            ),),
        )
        result = await evaluate_pull_request(
            replace(
                evaluation_config(require_clean_copilot_review_branches=["main"]),
                copilot_review_cycle=copilot_review_cycle(
                    "new-head", phase="unknown", started_at="2026-08-16T11:59:00Z",
                    sent_at="2026-08-16T11:59:00Z",
                ),
            ),
            PullRequestEvaluationInput(pr_number=7),
            FakeClassificationOperation(),
        )
        self.assertIsInstance(result, EvaluationSuccess)
        self.assertTrue(result.facts.copilot_review_request_in_flight)
        self.assertFalse(result.facts.copilot_review_request_needed)
        self.assertTrue(result.facts.copilot_review_unreported)

    @patch("routing_decision.utc_now", return_value=datetime(2026, 8, 16, 12, tzinfo=timezone.utc))
    @patch("pull_request_evaluation.utc_now", return_value=datetime(2026, 8, 16, 12, tzinfo=timezone.utc))
    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_cycle_timeout_preserves_gate_expiry_even_with_quota_and_no_token(
        self, fetch_raw, _cycle_clock, _routing_clock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha="new-head", base_branch="main"),
            reviews=(review_source(
                actor=actor("copilot"), commit_id="new-head",
                body="Copilot was unable to review this pull request because the user who requested the review has insufficient remaining quota.",
            ),),
        )
        result = await evaluate_pull_request(
            replace(
                evaluation_config(require_clean_copilot_review_branches=["main"]),
                copilot_review_cycle=copilot_review_cycle(
                    "new-head", phase="unknown", started_at="2026-08-16T11:45:00Z",
                    sent_at="2026-08-16T11:45:00Z",
                ),
            ),
            PullRequestEvaluationInput(
                pr_number=7,
                previous_result=stored_dashboard_result(7, facts=dashboard_facts(
                    head_sha="new-head", route_held_since="2026-08-16T11:45:00Z",
                    route_held_for_gates=True,
                )),
            ),
            FakeClassificationOperation(),
        )
        self.assertIsInstance(result, EvaluationSuccess)
        self.assertEqual("timeout", result.facts.copilot_review_request_limit_reason)
        self.assertTrue(result.facts.copilot_review_unreported)
        self.assertTrue(result.facts.route_hold_expired)
        self.assertFalse(result.facts.copilot_review_request_needed)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_current_coverage_exports_the_cycle_update_without_an_intent(self, fetch_raw) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha="new-head", base_branch="main"),
            reviews=(review_source(
                database_id=11, actor=actor("copilot"), commit_id="new-head", body="No issues found.",
            ),),
        )
        cycle = copilot_review_cycle(
            "old-head", phase="unknown", dispatch_id="covered-dispatch", baseline_review_ids=(11,),
        )
        result = await evaluate_pull_request(
            replace(
                evaluation_config(require_clean_copilot_review_branches=["main"]),
                copilot_review_cycle=cycle,
            ),
            PullRequestEvaluationInput(pr_number=7),
            FakeClassificationOperation(),
        )
        self.assertIsInstance(result, EvaluationSuccess)
        update = result.facts.copilot_review_cycle_update
        assert update is not None and update.after is not None
        self.assertEqual(cycle, update.before)
        self.assertEqual("complete", update.after.phase)
        self.assertEqual("new-head", update.after.head_sha)
        self.assertEqual(0, update.after.request_count)
        self.assertFalse(result.facts.copilot_review_request_in_flight)
        self.assertFalse(result.facts.copilot_review_request_needed)

    @patch("routing_decision.utc_now", return_value=datetime(2026, 8, 16, 12, tzinfo=timezone.utc))
    @patch("pull_request_evaluation.utc_now", return_value=datetime(2026, 8, 16, 12, tzinfo=timezone.utc))
    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_quota_limit_exports_the_cycle_update_without_a_request_intent(
        self, fetch_raw, _cycle_clock, _routing_clock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha="current-head", base_branch="main"),
            reviews=(review_source(
                database_id=11, actor=actor("copilot"), commit_id="current-head",
                body="Copilot was unable to review this pull request because the user who requested the review has insufficient remaining quota.",
                submitted_at="2026-08-16T11:59:00Z",
            ),),
        )
        cycle = copilot_review_cycle(
            "current-head", dispatch_id="quota-dispatch",
            started_at="2026-08-16T11:58:00Z", sent_at="2026-08-16T11:58:00Z",
        )
        result = await evaluate_pull_request(
            replace(
                evaluation_config(require_clean_copilot_review_branches=["main"]),
                copilot_review_cycle=cycle,
            ),
            PullRequestEvaluationInput(pr_number=7),
            FakeClassificationOperation(),
        )
        self.assertIsInstance(result, EvaluationSuccess)
        self.assertEqual("quota", result.facts.copilot_review_request_limit_reason)
        self.assertEqual(
            CopilotReviewCycleUpdate(cycle, replace(cycle, phase="limited", limit_reason="quota")),
            result.facts.copilot_review_cycle_update,
        )
        self.assertFalse(result.facts.copilot_review_request_in_flight)
        self.assertFalse(result.facts.copilot_review_request_needed)

    def test_compute_facts_uses_prepared_approval_count(self) -> None:
        raw = self.raw_pr()
        events = [{
            "kind": "review-state",
            "timestamp": "2026-08-16T08:00:00Z",
            "actor": "reviewer",
            "actor_role": "approver",
            "state": "APPROVED",
        }]
        prepared_reviewers = prepare_reviewers(
            ReviewerInput(tuple(events), (), (), "author")
        )

        facts = evaluation_compute_facts(
            raw,
            "author",
            PullRequestActivity(tuple(events), None, None, None),
            prepared_reviewers,
            frozenset({"reviewer"}),
            dashboard_facts(),
        )

        self.assertEqual(1, facts.approval_count)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_edited_old_changes_request_does_not_displace_newer_approval(
        self,
        fetch_raw: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(),
            reviews=(
                review_source(
                    database_id=1,
                    state="CHANGES_REQUESTED",
                    body="",
                    submitted_at="2026-08-16T07:00:00Z",
                    content_updated_at="2026-08-16T09:00:00Z",
                ),
                review_source(
                    database_id=2,
                    state="APPROVED",
                    body="",
                    submitted_at="2026-08-16T08:00:00Z",
                ),
            ),
        )

        result = await evaluate_pr({"number": 7})

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(1, result.facts.approval_count)
        reviewer = next(
            reviewer
            for reviewer in result.facts.reviewers
            if reviewer.login == "reviewer"
        )
        self.assertTrue(reviewer.approved)
        self.assertFalse(reviewer.changes_requested)

    @patch("pull_request_evaluation.resolve_routing", wraps=resolve_routing)
    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_evaluation_routes_pending_reviewers_and_projects_reviewer_rows(
        self,
        fetch_raw: Mock,
        resolve: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            reviews=(review_source(
                database_id=1,
                state="APPROVED",
                submitted_at="2026-08-16T08:00:00Z",
                body="",
            ),),
            review_requests=(review_request(requested_at="2026-08-16T09:00:00Z"),),
        )

        result = await evaluate_pr(
            {"number": 7},
        )

        self.assertIsNotNone(result)
        assert result is not None
        routing_input = resolve.call_args.args[0]
        self.assertEqual(
            frozenset({"reviewer"}),
            routing_input.pending_human_reviewer_logins,
        )
        self.assertEqual(
            {"reviewer": "2026-08-16T09:00:00Z"},
            routing_input.pending_review_requested_at,
        )
        self.assertEqual(
            (ReviewerSummary(login="reviewer", pending_review=True),),
            result.facts.reviewers,
        )

    @patch("pull_request_evaluation.resolve_routing", wraps=resolve_routing)
    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_copilot_pr_author_request_is_not_a_pending_review(
        self,
        fetch_raw: Mock,
        resolve: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(
                author=actor("Copilot"),
                assignees=(actor("trask"),),
            ),
            reviews=(
                review_source(
                    actor=actor("trask"),
                    state="COMMENTED",
                    body="",
                ),
                review_source(
                    actor=actor("reviewer"),
                    state="APPROVED",
                    body="",
                ),
            ),
            review_requests=(
                review_request("trask"),
                review_request("reviewer"),
            ),
        )

        result = await evaluate_pr({"number": 7})

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual("trask", result.facts.author)
        self.assertEqual(
            frozenset({"reviewer"}),
            resolve.call_args.args[0].pending_human_reviewer_logins,
        )
        self.assertEqual(
            (ReviewerSummary(login="reviewer", pending_review=True),),
            result.facts.reviewers,
        )
        self.assertEqual(
            "reviewer&nbsp;⏳",
            reviewers_cell_text(result.facts),
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_completed_copilot_reply_resumes_approval_routing(
        self,
        fetch_raw: Mock,
    ) -> None:
        for gated in (False, True):
            for approved in (False, True):
                with self.subTest(gated=gated, approved=approved):
                    fetch_raw.return_value = pull_request_source(
                        reviews=(
                            review_source(
                                actor=actor("copilot"),
                                commit_id="abcdef123456",
                                finding_count=1,
                            ),
                            *(
                                (review_source(
                                    actor=actor("reviewer"),
                                    state="APPROVED",
                                ),)
                                if approved else ()
                            ),
                        ),
                        review_threads=(review_thread(
                            comments=(
                                review_thread_comment(
                                    actor=actor("copilot"),
                                    body="Please add a regression test.",
                                ),
                                review_thread_comment(
                                    node_id="PRRC_2",
                                    body="Added the regression test.",
                                    created_at="2026-08-16T07:30:00Z",
                                    actor=actor("author"),
                                ),
                            ),
                        ),),
                    )
                    runner = FakeModelRunner(responder=successful_response)

                    result = await evaluate_pull_request(
                        evaluation_config(
                            require_clean_copilot_review_branches=(
                                ["main"] if gated else []
                            ),
                        ),
                        PullRequestEvaluationInput(7),
                        ClassificationService(
                            runner,
                            MemoryClassificationCacheStore(),
                        ),
                    )

                    self.assertIsInstance(result, EvaluationSuccess)
                    assert isinstance(result, EvaluationSuccess)
                    self.assertEqual(
                        DashboardRoute.MAINTAINER
                        if approved else DashboardRoute.APPROVER,
                        result.route,
                    )
                    self.assertEqual(
                        "reviewer", result.pending_actions["PRRT_1"]["action"],
                    )
                    self.assertEqual((), result.facts.author_action_review_thread_urls)
                    self.assertFalse(result.facts.copilot_review_outstanding)
                    self.assertFalse(result.facts.copilot_review_request_needed)
                    self.assertEqual(len(runner.requests), 1)
                    self.assertIn(
                        ReviewerSummary(
                            login="copilot-pull-request-reviewer[bot]",
                            unresolved_thread=True,
                        ),
                        result.facts.reviewers,
                    )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_unclear_inline_thread_does_not_block_maintainer_routing(
        self,
        fetch_raw: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            reviews=(review_source(actor=actor("reviewer"), state="APPROVED"),),
            review_threads=(review_thread(comments=(review_thread_comment(
                actor=actor("reviewer"),
                body="I wonder if there's more context here.",
            ),)),),
        )

        result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7),
            ClassificationService(
                FakeModelRunner(responder=lambda request: successful_response(
                    request, inline_verdict="unclear",
                )),
                MemoryClassificationCacheStore(),
            ),
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.MAINTAINER, result.route)
        self.assertEqual({}, result.pending_actions)
        self.assertEqual((), result.facts.author_action_review_thread_urls)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_inline_request_after_long_comment_context_routes_to_author(
        self,
        fetch_raw: Mock,
    ) -> None:
        body = "More context. " * 100 + "Please fix the missing validation."
        fetch_raw.return_value = pull_request_source(
            reviews=(review_source(actor=actor("reviewer"), state="APPROVED"),),
            review_threads=(review_thread(comments=(review_thread_comment(
                actor=actor("reviewer"),
                body=body,
            ),)),),
        )

        def responder(request):
            comment = prompt_items(request)[0]["comments"][0]
            self.assertEqual(body, comment["body"])
            return successful_response(request, inline_verdict="author")

        result = await evaluate_pull_request(
            evaluation_config(),
            PullRequestEvaluationInput(7),
            ClassificationService(
                FakeModelRunner(responder=responder),
                MemoryClassificationCacheStore(),
            ),
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_copilot_findings_keep_author_work_with_the_author(
        self,
        fetch_raw: Mock,
    ) -> None:
        thread_url = "https://example.test/review-comment/copilot"
        for reply in ("", "I'll add a regression test."):
            for review_state in ("completed", "quota", "errors"):
                with self.subTest(reply=reply, review_state=review_state):
                    reviews = (review_source(
                        actor=actor("copilot"),
                        commit_id="abcdef123456",
                    ),)
                    if review_state == "quota":
                        reviews += (review_source(
                            actor=actor("copilot"),
                            body=(
                                "Copilot was unable to review this pull request "
                                "because the user who requested the review has "
                                "reached their quota limit."
                            ),
                        ),)
                    elif review_state == "errors":
                        reviews = tuple(
                            review_source(
                                database_id=review_id,
                                actor=actor("copilot"),
                                commit_id="abcdef123456",
                                body=(
                                    "Copilot encountered an error and was unable "
                                    "to review this pull request. You can try "
                                    "again by re-requesting a review."
                                ),
                            )
                            for review_id in (10, 11)
                        )
                    comments = (review_thread_comment(
                        url=thread_url,
                        actor=actor("copilot"),
                        body="Please add a regression test.",
                    ),)
                    if reply:
                        comments += (review_thread_comment(
                            node_id="PRRC_2",
                            body=reply,
                            created_at="2026-08-16T07:30:00Z",
                            actor=actor("author"),
                        ),)
                    fetch_raw.return_value = pull_request_source(
                        reviews=reviews,
                        review_threads=(review_thread(comments=comments),),
                    )

                    result = await evaluate_pull_request(
                        evaluation_config(
                            require_clean_copilot_review_branches=["main"],
                        ),
                        PullRequestEvaluationInput(7),
                        ClassificationService(
                            FakeModelRunner(responder=lambda request: successful_response(
                                request, author_reply="deferral",
                            )),
                            MemoryClassificationCacheStore(),
                        ),
                    )

                    self.assertIsInstance(result, EvaluationSuccess)
                    assert isinstance(result, EvaluationSuccess)
                    self.assertEqual(DashboardRoute.AUTHOR, result.route)
                    self.assertEqual(
                        "author", result.pending_actions["PRRT_1"]["action"],
                    )
                    self.assertEqual(
                        (thread_url,), result.facts.author_action_review_thread_urls,
                    )
                    self.assertFalse(result.facts.copilot_review_request_needed)
                    if review_state != "completed":
                        self.assertFalse(result.facts.copilot_review_outstanding)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_new_feedback_on_answered_copilot_thread_returns_to_author(
        self,
        fetch_raw: Mock,
    ) -> None:
        for reviewer_login, edited in (
            ("copilot", False),
            ("reviewer", False),
            ("copilot", True),
        ):
            with self.subTest(reviewer_login=reviewer_login, edited=edited):
                root_comment = review_thread_comment(actor=actor("copilot"))
                author_reply = review_thread_comment(
                    node_id="PRRC_2",
                    actor=actor("author"),
                    body="Added the regression test.",
                    created_at="2026-08-16T07:30:00Z",
                )
                thread = review_thread(comments=(root_comment, author_reply))
                source = pull_request_source(
                    reviews=(review_source(
                        actor=actor("copilot"),
                        commit_id="abcdef123456",
                    ),),
                    review_threads=(thread,),
                )
                fetch_raw.return_value = source
                classifier = ClassificationService(
                    FakeModelRunner(responder=successful_response),
                    MemoryClassificationCacheStore(),
                )
                config = evaluation_config(
                    require_clean_copilot_review_branches=["main"],
                )

                completed = await evaluate_pull_request(
                    config, PullRequestEvaluationInput(7), classifier,
                )

                self.assertIsInstance(completed, EvaluationSuccess)
                assert isinstance(completed, EvaluationSuccess)
                self.assertEqual(DashboardRoute.APPROVER, completed.route)

                feedback = (
                    "The regression test still inherits the startup context. "
                    "Please send a message without a parent and assert that "
                    "it starts a separate trace."
                )
                if edited:
                    comments = (
                        replace(
                            root_comment,
                            body=feedback,
                            updated_at="2026-08-16T08:00:00Z",
                        ),
                        author_reply,
                    )
                else:
                    comments = (
                        *thread.comments,
                        review_thread_comment(
                            node_id="PRRC_3",
                            actor=actor(reviewer_login),
                            body=feedback,
                            created_at="2026-08-16T08:00:00Z",
                        ),
                    )
                fetch_raw.return_value = replace(
                    source,
                    review_threads=(replace(thread, comments=comments),),
                )

                result = await evaluate_pull_request(
                    config,
                    PullRequestEvaluationInput(
                        7, StoredDashboardResult.from_evaluation(completed),
                    ),
                    classifier,
                )

                self.assertIsInstance(result, EvaluationSuccess)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(DashboardRoute.AUTHOR, result.route)
                self.assertEqual(
                    "author", result.pending_actions["PRRT_1"]["action"],
                )
                self.assertEqual(
                    (root_comment.url,), result.facts.author_action_review_thread_urls,
                )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_completed_copilot_reply_does_not_bypass_stale_review_gate(
        self,
        fetch_raw: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            reviews=(review_source(
                actor=actor("copilot"),
                commit_id="old-head",
            ),),
            review_threads=(review_thread(
                comments=(
                    review_thread_comment(actor=actor("copilot")),
                    review_thread_comment(
                        node_id="PRRC_2",
                        body="Added the regression test.",
                        created_at="2026-08-16T07:30:00Z",
                        actor=actor("author"),
                    ),
                ),
            ),),
        )

        result = await evaluate_pull_request(
            evaluation_config(require_clean_copilot_review_branches=["main"]),
            PullRequestEvaluationInput(7),
            ClassificationService(
                FakeModelRunner(responder=successful_response),
                MemoryClassificationCacheStore(),
            ),
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertEqual("reviewer", result.pending_actions["PRRT_1"]["action"])
        self.assertTrue(result.facts.copilot_review_stale)
        self.assertTrue(result.facts.copilot_review_outstanding)
        self.assertTrue(result.facts.copilot_review_request_needed)
        self.assertEqual((), result.facts.author_action_review_thread_urls)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_resolved_or_outdated_copilot_thread_releases_author_hold(
        self,
        fetch_raw: Mock,
    ) -> None:
        for state in ({"is_resolved": True}, {"is_outdated": True}):
            with self.subTest(state=state):
                fetch_raw.return_value = pull_request_source(
                    pull_request=pull_request_metadata(),
                    reviews=(
                        review_source(
                            actor=actor("copilot"),
                            commit_id="old-head",
                            finding_count=1,
                            submitted_at="2026-08-16T07:00:00Z",
                        ),
                        review_source(
                            actor=actor("copilot"),
                            commit_id="abcdef123456",
                            finding_count=0,
                            submitted_at="2026-08-16T08:00:00Z",
                        ),
                    ),
                    review_threads=(review_thread(
                        comments=(
                            review_thread_comment(actor=actor("copilot")),
                            review_thread_comment(
                                node_id="PRRC_2",
                                body="Handled in a follow-up.",
                                created_at="2026-08-16T07:30:00Z",
                                actor=actor("author"),
                            ),
                        ),
                        **state,
                    ),),
                )

                result = await evaluate_pr(
                    {"number": 7},
                    require_clean_copilot_review_branches=["main"],
                )

                self.assertIsInstance(result, EvaluationSuccess)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(DashboardRoute.APPROVER, result.route)
                self.assertEqual({}, result.pending_actions)
                self.assertEqual(
                    (),
                    result.facts.author_action_review_thread_urls,
                )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_author_handoff_replaces_reviewer_handoff_until_push(
        self, fetch_raw: Mock
    ) -> None:
        pr = pull_request_metadata()
        cutoff = "2026-08-16T08:00:00Z"
        reviewer_ack = issue_comment(
            database_id=3,
            actor=actor("opentelemetry-pr-dashboard[bot]"),
            body="\n".join((
                override_ack_marker(2, pr.head_sha, cutoff),
                persistent_handoff_marker(2, pr.head_sha),
                top_level_feedback_cutoff_marker(2, cutoff),
            )),
        )
        command = issue_comment(
            database_id=4,
            actor=actor("reviewer"),
            body="/dashboard route:author",
            created_at="2026-08-16T09:00:00Z",
        )
        approved = review_source(state="APPROVED")
        source = pull_request_source(
            pull_request=pr,
            issue_comments=(reviewer_ack, command),
            reviews=(approved,),
        )
        fetch_raw.return_value = source
        result = await evaluate_pr({"number": 7})
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertEqual(1, result.facts.approval_count)
        self.assertEqual("2026-08-16T09:00:00+00:00", result.facts.waiting_since)
        self.assertEqual(cutoff, result.facts.dashboard_top_level_feedback_cutoff)

        # The publisher reads the reply from persisted facts.
        published_facts = decode_dashboard_facts(encode_dashboard_facts(result.facts))
        (reply,) = published_facts.dashboard_command_replies
        ack = issue_comment(
            database_id=5,
            actor=reviewer_ack.actor,
            body=render_command_reply(reply),
        )
        self.assertIn("until they address review feedback", ack.body)
        status = render_status_comment({"state": "open"}, stored_result(result))
        self.assertIn(
            "This pull request was handed to the author with "
            "`/dashboard route:author` and stays with them",
            status,
        )

        comments = (*source.issue_comments, ack)
        fetch_raw.return_value = replace(source, issue_comments=comments)
        same_head = await evaluate_pr({"number": 7})
        assert isinstance(same_head, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, same_head.route)
        self.assertEqual((), same_head.facts.dashboard_command_replies)

        fetch_raw.return_value = replace(
            source, pull_request=replace(pr, head_sha="new-head"), issue_comments=comments
        )
        pushed = await evaluate_pr({"number": 7})
        assert isinstance(pushed, EvaluationSuccess)
        self.assertEqual(DashboardRoute.MAINTAINER, pushed.route)
        self.assertEqual(cutoff, pushed.facts.dashboard_top_level_feedback_cutoff)
        released_status = render_status_comment({"state": "open"}, stored_result(pushed))

        # Returning to the original SHA must not reactivate either handoff.
        release = issue_comment(database_id=6, actor=reviewer_ack.actor, body=released_status)
        fetch_raw.return_value = replace(source, issue_comments=(*comments, release))
        reverted = await evaluate_pr({"number": 7})
        assert isinstance(reverted, EvaluationSuccess)
        self.assertEqual(DashboardRoute.MAINTAINER, reverted.route)
        self.assertEqual((), reverted.facts.dashboard_command_replies)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_author_handoff_preserves_existing_feedback_through_push(
        self, fetch_raw: Mock
    ) -> None:
        feedback = issue_comment(
            database_id=1,
            actor=actor("reviewer"),
            body="Please document the limit.",
        )
        thread = review_thread()
        command = issue_comment(
            database_id=2,
            body="/dashboard route:author",
            created_at="2026-08-16T08:00:00Z",
        )
        source = pull_request_source(
            issue_comments=(feedback, command),
            review_threads=(thread,),
        )
        feedback_id = "pr-issue-comment-1"
        classifier = FakeClassificationOperation(
            DiscussionClassifications(
                (action_classification(
                    thread.node_id, DiscussionKind.REVIEW_THREAD,
                    DiscussionAction.AUTHOR, "Update the code.",
                ),),
                (action_classification(
                    feedback_id, DiscussionKind.TOP_LEVEL_FEEDBACK,
                    DiscussionAction.AUTHOR, "Document the limit.",
                ),),
                (),
            )
        )
        fetch_raw.return_value = source
        active = await evaluate_pr({"number": 7}, classification_service=classifier)
        assert isinstance(active, EvaluationSuccess)
        self.assertEqual("author_handoff", active.facts.waiting_age_basis)
        (reply,) = active.facts.dashboard_command_replies
        acknowledgement = issue_comment(
            database_id=3,
            actor=actor("opentelemetry-pr-dashboard[bot]"),
            body=render_command_reply(reply),
        )

        fetch_raw.return_value = replace(
            source,
            pull_request=replace(source.pull_request, head_sha="new-head"),
            issue_comments=(*source.issue_comments, acknowledgement),
        )
        released = await evaluate_pr({"number": 7}, classification_service=classifier)
        assert isinstance(released, EvaluationSuccess)
        self.assertTrue(released.facts.handoff.released)
        for result in (active, released):
            with self.subTest(released=result.facts.handoff.released):
                self.assertEqual(DashboardRoute.AUTHOR, result.route)
                self.assertEqual(
                    {feedback_id: "author", thread.node_id: "author"},
                    {key: item["action"] for key, item in result.pending_actions.items()},
                )
                self.assertEqual(
                    (feedback.url,), result.facts.author_action_top_level_feedback_urls
                )
                self.assertEqual(
                    (thread.comments[0].url,), result.facts.author_action_review_thread_urls
                )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_resolved_thread_classifier_failure_does_not_block_author_routing(
        self, fetch_raw: Mock
    ) -> None:
        reply_time = "2026-08-16T09:00:00Z"
        resolved = review_thread(
            is_resolved=True,
            comments=(
                review_thread_comment(),
                review_thread_comment(
                    node_id="PRRC_2",
                    actor=actor("author"),
                    created_at=reply_time,
                    body="Updated as requested.",
                ),
            ),
        )
        open_thread = replace(resolved, node_id="PRRT_2", is_resolved=False)
        for has_completed_reply in (False, True):
            with self.subTest(has_completed_reply=has_completed_reply):
                fetch_raw.return_value = pull_request_source(
                    issue_comments=(issue_comment(
                        database_id=2,
                        body="/dashboard route:author",
                        created_at="2026-08-16T08:00:00Z",
                    ),),
                    review_threads=(resolved, open_thread),
                )

                def respond(request: ModelRunRequest) -> RawModelResponse:
                    if any(
                        item["discussion_id"] == resolved.node_id
                        for item in prompt_items(request)
                    ):
                        raise TimeoutError("resolved thread request timed out")
                    return successful_response(
                        request,
                        author_reply="complete" if has_completed_reply else "deferral",
                    )

                runner = FakeModelRunner(responder=respond)
                classifier = ClassificationService(runner, MemoryClassificationCacheStore())
                result = await evaluate_pr({"number": 7}, classification_service=classifier)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(has_completed_reply, result.facts.handoff.released)
                self.assertIs(
                    DashboardRoute.APPROVER if has_completed_reply else DashboardRoute.AUTHOR,
                    result.route,
                )
                self.assertNotIn(resolved.node_id, result.pending_actions)
                self.assertEqual(
                    "reviewer" if has_completed_reply else "author",
                    result.pending_actions[open_thread.node_id]["action"],
                )
                self.assertEqual(
                    [[open_thread.node_id]] if has_completed_reply
                    else [[open_thread.node_id], [resolved.node_id]],
                    [
                        [item["discussion_id"] for item in prompt_items(request)]
                        for request in runner.requests
                    ],
                )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_failed_refresh_leaves_author_handoff_unchanged_until_success(
        self, fetch_raw: Mock
    ) -> None:
        original = pull_request_source(
            issue_comments=(issue_comment(
                database_id=2,
                body="/dashboard route:author",
                created_at="2026-08-16T08:00:00Z",
            ),),
        )
        fetch_raw.return_value = original
        active = await evaluate_pr({"number": 7})
        assert isinstance(active, EvaluationSuccess)
        previous = stored_result(active)
        state = dashboard_state(previous)
        prepared = prepare_dashboard_update(state, {7}, 7)
        fetch_raw.return_value = replace(
            original, pull_request=replace(original.pull_request, head_sha="different-head"),
        )
        failure = await evaluate_pr(
            {"number": 7},
            previous_result=previous,
            classification_service=FakeClassificationOperation(
                DiscussionClassifications((), (FAILED_CLASSIFICATION,), ()),
            ),
        )
        rejected = accept_dashboard_update(prepared.with_evaluated_result(failure), state)
        self.assertTrue(rejected.failed_result_rejected)
        self.assertEqual(state, rejected.dashboard_state)

        released = await evaluate_pr({"number": 7}, previous_result=previous)
        assert isinstance(released, EvaluationSuccess)
        self.assertIs(DashboardRoute.APPROVER, released.route)
        self.assertTrue(released.facts.handoff.released)

        fetch_raw.return_value = original
        returned = await evaluate_pr(
            {"number": 7}, previous_result=stored_result(released),
        )
        assert isinstance(returned, EvaluationSuccess)
        self.assertIs(DashboardRoute.APPROVER, returned.route)
        self.assertTrue(returned.facts.handoff.released)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_author_handoff_uses_inline_reply_classification(
        self, fetch_raw: Mock
    ) -> None:
        cutoff = "2026-08-16T08:00:00Z"
        after_cutoff = "2026-08-16T09:00:00Z"
        for resolved, reply_time, action, released in (
            (False, after_cutoff, DiscussionAction.REVIEWER, True),
            (False, after_cutoff, DiscussionAction.AUTHOR, False),
            (False, cutoff, DiscussionAction.REVIEWER, False),
            (True, after_cutoff, DiscussionAction.REVIEWER, True),
            (True, after_cutoff, DiscussionAction.AUTHOR, False),
            (True, cutoff, DiscussionAction.REVIEWER, False),
        ):
            with self.subTest(resolved=resolved, reply_time=reply_time, action=action):
                fetch_raw.return_value = pull_request_source(
                    issue_comments=(
                        issue_comment(
                            database_id=2,
                            body="/dashboard route:author",
                            created_at=cutoff,
                        ),
                    ),
                    review_threads=(
                        review_thread(
                            is_resolved=resolved,
                            comments=(
                                review_thread_comment(),
                                review_thread_comment(
                                    node_id="PRRC_2",
                                    actor=actor("author"),
                                    created_at=reply_time,
                                    updated_at=reply_time,
                                    body=(
                                        "Can you explain what you meant by this?"
                                        if action is DiscussionAction.REVIEWER
                                        else "I'll update the wording tomorrow."
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
                runner = FakeModelRunner(
                    responder=lambda request: successful_response(
                        request,
                        author_reply=(
                            "complete" if action is DiscussionAction.REVIEWER else "deferral"
                        ),
                    )
                )
                classifier = ClassificationService(runner, MemoryClassificationCacheStore())
                result = await evaluate_pr({"number": 7}, classification_service=classifier)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(released, result.facts.handoff.released)
                self.assertEqual(
                    DashboardRoute.APPROVER if released else DashboardRoute.AUTHOR,
                    result.route,
                )
                self.assertEqual(
                    [] if resolved and reply_time == cutoff else [["PRRT_1"]],
                    [
                        [item["discussion_id"] for item in prompt_items(request)]
                        for request in runner.requests
                    ],
                )
                if resolved:
                    self.assertEqual({}, result.pending_actions)
                    self.assertEqual((), result.facts.author_action_review_thread_urls)
                if resolved and reply_time > cutoff and not released:
                    repeated = await evaluate_pr(
                        {"number": 7},
                        previous_result=stored_result(result),
                        classification_service=classifier,
                    )
                    assert isinstance(repeated, EvaluationSuccess)
                    self.assertIs(DashboardRoute.AUTHOR, repeated.route)
                    self.assertEqual(1, len(runner.requests))

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_completed_top_level_reply_restores_normal_routing(
        self, fetch_raw: Mock
    ) -> None:
        feedback_id = "pr-issue-comment-1"
        fetch_raw.return_value = pull_request_source(
            issue_comments=(
                issue_comment(database_id=1, actor=actor("reviewer"), body="Explain the limit."),
                issue_comment(
                    database_id=2,
                    body="/dashboard route:author",
                    created_at="2026-08-16T08:00:00Z",
                ),
                issue_comment(
                    database_id=3,
                    body="The limit keeps the queue within memory. Does that address it?",
                    created_at="2026-08-16T08:00:00Z",
                ),
                issue_comment(
                    database_id=4,
                    body="I also added a comment explaining the limit.",
                    created_at="2026-08-16T09:00:00Z",
                ),
            ),
            checks=(check_source(bucket="fail"),),
        )
        feedback = action_classification(
            feedback_id, DiscussionKind.TOP_LEVEL_FEEDBACK, DiscussionAction.AUTHOR,
            "The reviewer asks a question.",
        )
        completed = (FeedbackOutcome(feedback_id, DiscussionAction.NONE, "Answered"),)
        first_reply = ClassificationSuccess(
            DiscussionIdentity("pr-author-reply-3", DiscussionKind.TOP_LEVEL_AUTHOR_REPLY),
            AuthorCommentDecision(completed),
        )
        for outcomes in ((), completed):
            with self.subTest(outcomes=outcomes):
                reply = ClassificationSuccess(
                    DiscussionIdentity("pr-author-reply-4", DiscussionKind.TOP_LEVEL_AUTHOR_REPLY),
                    AuthorCommentDecision(outcomes),
                )
                classifier = FakeClassificationOperation(
                    DiscussionClassifications((), (feedback,), (first_reply, reply))
                )
                result = await evaluate_pr({"number": 7}, classification_service=classifier)
                assert isinstance(result, EvaluationSuccess)
                # The failed required check still belongs to the author under normal routing.
                self.assertEqual(DashboardRoute.AUTHOR, result.route)
                self.assertEqual(bool(outcomes), result.facts.handoff.released)
                self.assertEqual(1, len(classifier.requests))
                self.assertEqual([], classifier.reviewer_feedback_requests)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_newer_reviewer_command_ends_author_handoff_without_push(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            issue_comments=(
                issue_comment(database_id=2, body="/dashboard route:author"),
                issue_comment(
                    database_id=3,
                    actor=actor("opentelemetry-pr-dashboard[bot]"),
                    body=override_ack_marker(2, "abcdef123456", to_author=True),
                ),
                issue_comment(database_id=4, body="/dashboard route:reviewers"),
            ),
            checks=(check_source(bucket="fail"),),
        )
        result = await evaluate_pr({"number": 7})
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertEqual(1, result.facts.ci_failing_count)
        (reply,) = result.facts.dashboard_command_replies
        self.assertEqual(4, reply.comment_id)
        self.assertTrue(reply.persistent_handoff)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_override_binds_to_the_observed_head_before_classification(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = normalize_pull_request_source({
            "summary": {"author": {"login": "author"}},
            "pr": {
                "state": "OPEN",
                "isDraft": False,
                "title": "Needs operator help",
                "url": "https://example.test/pull/7",
                "author": {"login": "author"},
                "assignees": [],
                "mergeStateStatus": "CLEAN",
                "mergeable": "MERGEABLE",
                "createdAt": "2026-08-16T07:00:00Z",
                "updatedAt": "2026-08-16T08:00:00Z",
                "headRefOid": "abcdef123456",
                "headRefName": "feature",
                "headRepository": {"nameWithOwner": "owner/repo"},
                "baseRefName": "main",
            },
            "commits": [],
            "issue_comments": [
                {
                    "id": 101,
                    "body": "Please update this.",
                    "created_at": "2026-08-15T08:00:00Z",
                    "user": {"login": "reviewer"},
                },
                {
                    "id": 102,
                    "body": "/dashboard route:reviewers",
                    "created_at": "2026-08-16T08:00:00Z",
                    "user": {"login": "author"},
                },
            ],
            "review_comments": [],
            "reviews": [],
            "review_threads": [],
            "review_requests": [],
            "checks": [
                {
                    "name": "required",
                    "bucket": "fail",
                    "completed_at": "2026-08-16T07:30:00Z",
                }
            ],
            "non_blocking_check_failures": [],
        })

        classifier = FakeClassificationOperation(
            error=AssertionError("classification must be bypassed")
        )
        result = await evaluate_pr(
            {"number": 7},
            require_clean_copilot_review_branches=["main"],
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertEqual({}, result.pending_actions)
        self.assertEqual(
            "abcdef123456", result.facts.handoff.head_sha
        )
        self.assertEqual(
            (
                DashboardCommandReply(
                    102,
                    "routed",
                    "author",
                    head_sha="abcdef123456",
                    route=DashboardRoute.APPROVER,
                    since="2026-08-16T08:00:00Z",
                    top_level_feedback_cutoff="2026-08-16T08:00:00Z",
                    persistent_handoff=True,
                ),
            ),
            result.facts.dashboard_command_replies,
        )
        self.assertEqual(classifier.requests, [])

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_override_without_head_uses_non_persistent_acknowledgement(
        self,
        fetch_raw: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha=""),
            issue_comments=(
                issue_comment(
                    database_id=102,
                    body="/dashboard route:reviewers",
                    created_at="2026-08-16T08:00:00Z",
                ),
            ),
            review_threads=(
                review_thread(
                    node_id="thread-1",
                    comments=(
                        review_thread_comment(
                            body="Please update this.",
                            created_at="2026-08-16T09:00:00Z",
                        ),
                    ),
                ),
            ),
        )
        classification = action_classification(
            "thread-1",
            DiscussionKind.REVIEW_THREAD,
            DiscussionAction.AUTHOR,
            "The reviewer requested a change.",
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications((classification,), (), ())
        )

        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertEqual("", result.facts.handoff.head_sha)
        self.assertFalse(result.facts.handoff.persistent)
        self.assertEqual(
            (
                DashboardCommandReply(
                    102,
                    "routed",
                    "author",
                    route=DashboardRoute.AUTHOR,
                    since="2026-08-16T08:00:00Z",
                    top_level_feedback_cutoff="2026-08-16T08:00:00Z",
                ),
            ),
            result.facts.dashboard_command_replies,
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_persistent_handoff_without_head_defers_acknowledgement(
        self,
        fetch_raw: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha=""),
            issue_comments=(
                issue_comment(
                    database_id=102,
                    body="/dashboard route:reviewers",
                    created_at="2026-08-16T08:00:00Z",
                ),
            ),
            review_threads=(
                review_thread(
                    node_id="thread-1",
                    comments=(
                        review_thread_comment(
                            body="Please update this.",
                            created_at="2026-08-16T09:00:00Z",
                        ),
                    ),
                ),
            ),
        )
        classification = action_classification(
            "thread-1",
            DiscussionKind.REVIEW_THREAD,
            DiscussionAction.AUTHOR,
            "The reviewer requested a change.",
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications((classification,), (), ())
        )

        result = await evaluate_pr(
            {"number": 7},
            previous_result=stored_dashboard_result(
                7,
                route=DashboardRoute.APPROVER,
                facts=dashboard_facts(
                    dashboard_override_command_id=102,
                    handoff=RoutingHandoff(
                        command_id=102,
                        head_sha='abcdef123456',
                        since='2026-08-16T08:00:00Z',
                        persistent=True,
                    ),
                    dashboard_override_command_user="author",
                    dashboard_top_level_feedback_cutoff="2026-08-16T08:00:00Z",
                ),
            ),
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertTrue(result.facts.handoff.persistent)
        self.assertEqual((), result.facts.dashboard_command_replies)

        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha="abcdef123456"),
            issue_comments=fetch_raw.return_value.issue_comments,
            review_threads=fetch_raw.return_value.review_threads,
        )
        resumed = await evaluate_pr(
            {"number": 7},
            previous_result=stored_dashboard_result(
                7,
                route=result.route,
                facts=result.facts,
            ),
            classification_service=classifier,
        )

        self.assertIsInstance(resumed, EvaluationSuccess)
        assert isinstance(resumed, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, resumed.route)
        self.assertEqual(
            (
                DashboardCommandReply(
                    102,
                    "routed",
                    "author",
                    head_sha="abcdef123456",
                    route=DashboardRoute.APPROVER,
                    since="2026-08-16T08:00:00Z",
                    top_level_feedback_cutoff="2026-08-16T08:00:00Z",
                    persistent_handoff=True,
                ),
            ),
            resumed.facts.dashboard_command_replies,
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_actionable_feedback_after_push_ends_persistent_handoff(
        self,
        fetch_raw: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha="new-head"),
            issue_comments=(
                issue_comment(
                    database_id=101,
                    actor=actor("reviewer"),
                    body="Please update the top-level documentation.",
                    created_at="2026-08-16T07:00:00Z",
                ),
                issue_comment(
                    database_id=102,
                    actor=actor("author"),
                    body="/dashboard route:reviewers",
                    created_at="2026-08-16T08:00:00Z",
                    content_updated_at="2026-08-16T10:00:00Z",
                ),
                issue_comment(
                    database_id=103,
                    actor=actor("opentelemetry-pr-dashboard[bot]"),
                    body=(
                        "<!-- pull-request-dashboard-override-ack:"
                        "102:old-head:2026-08-16T08:00:00Z -->\n"
                        "<!-- pull-request-dashboard-top-level-feedback-cutoff:"
                        "102:2026-08-16T08:00:00Z -->\n"
                        "<!-- pull-request-dashboard-persistent-reviewer-handoff:"
                        "102:old-head -->"
                    ),
                    created_at="2026-08-16T08:01:00Z",
                ),
                issue_comment(
                    database_id=104,
                    url="https://example.test/comment/new",
                    actor=actor("reviewer"),
                    body="Please add a current example.",
                    created_at="2026-08-16T09:00:00Z",
                ),
            ),
            review_threads=(review_thread(
                node_id="old-thread",
                comments=(review_thread_comment(
                    url="https://example.test/review-comment/old",
                    created_at="2026-08-16T07:00:00Z",
                ),),
            ),),
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications(
                (
                    action_classification(
                        "old-thread",
                        DiscussionKind.REVIEW_THREAD,
                        DiscussionAction.AUTHOR,
                        "The unresolved thread still needs author action.",
                    ),
                ),
                (
                    action_classification(
                        "pr-issue-comment-104",
                        DiscussionKind.TOP_LEVEL_FEEDBACK,
                        DiscussionAction.AUTHOR,
                        "The new top-level request needs author action.",
                    ),
                ),
                (),
            ),
            reviewer_feedback_result=(
                action_classification(
                    "pr-issue-comment-104",
                    DiscussionKind.TOP_LEVEL_FEEDBACK,
                    DiscussionAction.AUTHOR,
                    "The new top-level request needs author action.",
                ),
            ),
        )

        result = await evaluate_pr(
            {"number": 7},
            previous_result=stored_dashboard_result(
                7,
                route=DashboardRoute.AUTHOR,
                top_level_history={
                    "pr-issue-comment-101": {
                        "evidence": {"reply": "2026-08-16T07:30:00Z"},
                    }
                },
            ),
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertTrue(result.facts.handoff.persistent)
        self.assertTrue(result.facts.handoff.released)
        self.assertEqual(
            {
                "old-thread": {
                    "action": "author",
                    "since": "2026-08-16T07:00:00Z",
                },
                "pr-issue-comment-104": {
                    "action": "author",
                    "since": "2026-08-16T09:00:00Z",
                },
            },
            result.pending_actions,
        )
        self.assertEqual(
            ("https://example.test/comment/new",),
            result.facts.author_action_top_level_feedback_urls,
        )
        self.assertEqual(
            ("https://example.test/review-comment/old",),
            result.facts.author_action_review_thread_urls,
        )
        self.assertEqual({}, result.top_level_history)
        self.assertEqual(
            ("pr-issue-comment-104",),
            tuple(
                discussion.identity.discussion_id
                for discussion in classifier.requests[0].top_level_items
            ),
        )
        self.assertEqual(
            ("old-thread",),
            tuple(
                discussion.identity.discussion_id
                for discussion in classifier.requests[0].review_threads
            ),
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_push_preserves_handoff_and_allows_later_approval(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha="new-head"),
            reviews=(review_source(
                actor=actor("copilot-pull-request-reviewer[bot]"),
                commit_id="old-head",
                state="COMMENTED",
                submitted_at="2026-08-16T07:30:00Z",
            ),),
            issue_comments=(
                issue_comment(
                    database_id=102,
                    body="/dashboard route:reviewers",
                    created_at="2026-08-16T08:00:00Z",
                ),
                issue_comment(
                    database_id=103,
                    actor=actor("opentelemetry-pr-dashboard[bot]"),
                    body=(
                        "<!-- pull-request-dashboard-override-ack:"
                        "102:old-head:2026-08-16T08:00:00Z -->\n"
                        "<!-- pull-request-dashboard-top-level-feedback-cutoff:"
                        "102:2026-08-16T08:00:00Z -->\n"
                        "<!-- pull-request-dashboard-persistent-reviewer-handoff:"
                        "102:old-head -->"
                    ),
                ),
            ),
            review_threads=(review_thread(
                node_id="old-thread",
                comments=(review_thread_comment(
                    body="Please update this.",
                    created_at="2026-08-16T07:00:00Z",
                ),),
            ),),
        )
        classifier = FakeClassificationOperation(
            error=AssertionError("old discussions must remain suppressed")
        )

        result = await evaluate_pr(
            {"number": 7},
            require_clean_copilot_review_branches=["main"],
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertTrue(result.facts.handoff.persistent)
        self.assertFalse(result.facts.handoff.released)
        self.assertTrue(result.facts.copilot_review_stale)
        self.assertTrue(result.facts.copilot_review_request_needed)
        self.assertFalse(result.facts.route_held_for_gates)
        self.assertEqual({}, result.pending_actions)
        self.assertEqual([], classifier.requests)
        self.assertEqual([], classifier.reviewer_feedback_requests)

        fetch_raw.return_value = replace(
            fetch_raw.return_value,
            reviews=(*fetch_raw.return_value.reviews, review_source(
                state="APPROVED",
                commit_id="new-head",
                submitted_at="2026-08-16T09:00:00Z",
            ),),
        )

        approved_result = await evaluate_pr(
            {"number": 7},
            previous_result=StoredDashboardResult.from_evaluation(result),
            require_clean_copilot_review_branches=["main"],
            classification_service=classifier,
        )

        self.assertIsInstance(approved_result, EvaluationSuccess)
        assert isinstance(approved_result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.MAINTAINER, approved_result.route)
        self.assertEqual(1, approved_result.facts.approval_count)
        self.assertTrue(approved_result.facts.handoff.persistent)
        self.assertFalse(
            approved_result.facts.handoff.released
        )
        self.assertFalse(approved_result.facts.route_held_for_gates)
        self.assertTrue(approved_result.facts.copilot_review_request_needed)
        self.assertEqual(
            result.facts.waiting_since,
            approved_result.facts.waiting_since,
        )
        self.assertEqual({}, approved_result.pending_actions)
        self.assertEqual([], classifier.requests)
        self.assertEqual([], classifier.reviewer_feedback_requests)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_new_reply_on_old_thread_ends_persistent_handoff(
        self,
        fetch_raw: Mock,
    ) -> None:
        reply = review_thread_comment(
            body="This still needs the requested update.",
            created_at="2026-08-16T09:00:00Z",
        )
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(head_sha="new-head"),
            issue_comments=(
                issue_comment(
                    database_id=102,
                    body="/dashboard route:reviewers",
                    created_at="2026-08-16T08:00:00Z",
                ),
                issue_comment(
                    database_id=103,
                    actor=actor("opentelemetry-pr-dashboard[bot]"),
                    body=(
                        "<!-- pull-request-dashboard-override-ack:"
                        "102:old-head:2026-08-16T08:00:00Z -->\n"
                        "<!-- pull-request-dashboard-top-level-feedback-cutoff:"
                        "102:2026-08-16T08:00:00Z -->\n"
                        "<!-- pull-request-dashboard-persistent-reviewer-handoff:"
                        "102:old-head -->"
                    ),
                ),
            ),
            review_threads=(review_thread(
                node_id="thread-1",
                comments=(
                    review_thread_comment(
                        body="Please update this.",
                        created_at="2026-08-16T07:00:00Z",
                    ),
                    reply,
                ),
            ),),
        )
        classification = action_classification(
            "thread-1",
            DiscussionKind.REVIEW_THREAD,
            DiscussionAction.AUTHOR,
            "The reviewer renewed the request.",
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications((classification,), (), ()),
            reviewer_feedback_result=(classification,),
        )

        human_source = fetch_raw.return_value
        (thread,) = human_source.review_threads
        bot_reply = replace(reply, actor=normalize_actor({"__typename": "Bot", "login": "otelbot"}))
        fetch_raw.return_value = replace(
            human_source,
            review_threads=(replace(thread, comments=(thread.comments[0], bot_reply)),),
        )
        bot_result = await evaluate_pr({"number": 7}, classification_service=classifier)
        self.assertIsInstance(bot_result, EvaluationSuccess)
        assert isinstance(bot_result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, bot_result.route)
        self.assertFalse(bot_result.facts.handoff.released)
        self.assertEqual([], classifier.reviewer_feedback_requests)

        fetch_raw.return_value = human_source
        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertTrue(result.facts.handoff.released)
        self.assertEqual(("thread-1",), tuple(result.pending_actions))
        self.assertEqual(
            "author",
            result.pending_actions["thread-1"]["action"],
        )
        self.assertEqual(
            "2026-08-16T09:00:00Z",
            result.pending_actions["thread-1"]["since"],
        )
        self.assertEqual(
            ["This still needs the requested update."],
            [
                comment.body
                for comment in classifier.reviewer_feedback_requests[0]
                .discussions[0]
                .comments
            ],
        )
        self.assertEqual(
            ["Please update this.", "This still needs the requested update."],
            [
                comment.body
                for comment in classifier.requests[0].review_threads[0].comments
            ],
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_actionable_review_after_override_ends_handoff(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(issue_comment(
                database_id=102,
                body="/dashboard route:reviewers",
                created_at="2026-08-16T08:00:00Z",
            ),),
            reviews=(review_source(
                database_id=501,
                url="https://example.test/pull/7#pullrequestreview-501",
                state="COMMENTED",
                submitted_at="2026-08-16T09:00:00Z",
                body="Please update this.",
            ),),
        )

        classification = action_classification(
            "pr-review-501",
            DiscussionKind.TOP_LEVEL_FEEDBACK,
            DiscussionAction.AUTHOR,
            "The reviewer requested a change.",
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications((), (classification,), ()),
            reviewer_feedback_result=(classification,),
        )
        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertTrue(result.facts.handoff.released)
        self.assertEqual(
            {
                "pr-review-501": {
                    "action": "author",
                    "since": "2026-08-16T09:00:00Z",
                }
            },
            result.pending_actions,
        )
        self.assertEqual((), result.facts.dashboard_command_replies)
        self.assertEqual(len(classifier.requests), 1)
        self.assertEqual(len(classifier.reviewer_feedback_requests), 1)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_actionable_review_edited_after_override_ends_handoff(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(issue_comment(
                database_id=102,
                body="/dashboard route:reviewers",
                created_at="2026-08-16T08:00:00Z",
            ),),
            reviews=(review_source(
                database_id=501,
                url="https://example.test/pull/7#pullrequestreview-501",
                state="COMMENTED",
                submitted_at="2026-08-16T07:00:00Z",
                updated_at="2026-08-16T09:00:00Z",
                content_updated_at="2026-08-16T09:00:00Z",
                body="Please update this.",
            ),),
        )
        classification = action_classification(
            "pr-review-501",
            DiscussionKind.TOP_LEVEL_FEEDBACK,
            DiscussionAction.AUTHOR,
            "The edited review requested a change.",
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications((), (classification,), ()),
            reviewer_feedback_result=(classification,),
        )

        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertTrue(result.facts.handoff.released)
        self.assertEqual(
            "2026-08-16T07:00:00Z",
            result.pending_actions["pr-review-501"]["since"],
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_actionable_issue_feedback_after_override_ends_handoff(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(
                issue_comment(
                    database_id=102,
                    body="/dashboard route:reviewers",
                    created_at="2026-08-16T08:00:00Z",
                ),
                issue_comment(
                    database_id=501,
                    actor=actor("reviewer"),
                    body="The test is unfortunately still failing here.",
                    created_at="2026-08-16T09:00:00Z",
                ),
            ),
        )
        feedback = action_classification(
            "pr-issue-comment-501",
            DiscussionKind.TOP_LEVEL_FEEDBACK,
            DiscussionAction.AUTHOR,
            "The reviewer reported that the defect remains.",
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications((), (feedback,), ()),
            reviewer_feedback_result=(feedback,),
        )

        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertTrue(result.facts.handoff.released)
        self.assertEqual((), result.facts.dashboard_command_replies)
        self.assertEqual(
            {"pr-issue-comment-501": {
                "action": "author",
                "since": "2026-08-16T09:00:00Z",
            }},
            result.pending_actions,
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_completed_author_response_retires_only_matching_review_work(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(
                issue_comment(
                    database_id=301,
                    body="The requested audit is complete.",
                    created_at="2026-08-16T09:00:00Z",
                ),
            ),
            reviews=(
                review_source(
                    database_id=201,
                    actor=actor("reviewer"),
                    state="CHANGES_REQUESTED",
                    body="Please complete the audit.",
                    submitted_at="2026-08-16T08:00:00Z",
                ),
                review_source(
                    database_id=202,
                    actor=actor("other-reviewer"),
                    state="COMMENTED",
                    body="Please update the release note.",
                    submitted_at="2026-08-16T08:30:00Z",
                ),
            ),
        )
        audit = action_classification(
            "pr-review-201",
            DiscussionKind.TOP_LEVEL_FEEDBACK,
            DiscussionAction.AUTHOR,
            "The review requested an audit.",
        )
        release_note = action_classification(
            "pr-review-202",
            DiscussionKind.TOP_LEVEL_FEEDBACK,
            DiscussionAction.AUTHOR,
            "The review requested a release note.",
        )
        reply = ClassificationSuccess(
            DiscussionIdentity(
                "pr-author-reply-301",
                DiscussionKind.TOP_LEVEL_AUTHOR_REPLY,
            ),
            AuthorCommentDecision((
                FeedbackOutcome(
                    "pr-review-201",
                    DiscussionAction.NONE,
                    "The author completed the audit.",
                ),
                FeedbackOutcome(
                    "pr-review-202",
                    DiscussionAction.AUTHOR,
                    "The author did not mention the release note.",
                ),
            )),
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications((), (audit, release_note), (reply,))
        )

        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertNotIn("pr-review-201", result.pending_actions)
        self.assertEqual(
            {
                "action": "author",
                "since": "2026-08-16T09:00:00Z",
            },
            result.pending_actions["pr-review-202"],
        )
        self.assertEqual(
            {"reply": "2026-08-16T09:00:00Z"},
            result.top_level_history["pr-review-201"]["evidence"],
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_non_actionable_review_keeps_handoff(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(issue_comment(
                database_id=102,
                body="/dashboard route:reviewers",
                created_at="2026-08-16T08:00:00Z",
            ),),
            reviews=(review_source(
                database_id=501,
                state="COMMENTED",
                submitted_at="2026-08-16T09:00:00Z",
                body="Nice work.",
            ),),
        )

        classification = action_classification(
            "pr-review-501",
            DiscussionKind.TOP_LEVEL_FEEDBACK,
            DiscussionAction.NONE,
            "The reviewer left praise.",
        )
        classifier = FakeClassificationOperation(
            reviewer_feedback_result=(classification,)
        )
        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertFalse(result.facts.handoff.released)
        self.assertEqual({}, result.pending_actions)
        self.assertEqual(classifier.requests, [])
        self.assertEqual(len(classifier.reviewer_feedback_requests), 1)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_feedback_classification_failure_does_not_block_handoff(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(issue_comment(
                database_id=102,
                body="/dashboard route:reviewers",
                created_at="2026-08-16T08:00:00Z",
            ),),
            reviews=(review_source(
                database_id=501,
                state="COMMENTED",
                submitted_at="2026-08-16T09:00:00Z",
                body="Please update this.",
            ),),
        )

        failed = ClassificationFailure(
            DiscussionIdentity(
                "pr-review-501",
                DiscussionKind.TOP_LEVEL_FEEDBACK,
            ),
            ActionDecision(
                DiscussionAction.AUTHOR,
                "The reviewer requested a change.",
            ),
            ClassificationDiagnostics(error="model failed"),
        )
        classifier = FakeClassificationOperation(
            reviewer_feedback_result=(failed,)
        )
        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertFalse(result.facts.handoff.released)
        self.assertEqual(classifier.requests, [])
        self.assertEqual(len(classifier.reviewer_feedback_requests), 1)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_informational_inline_feedback_keeps_handoff(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(issue_comment(
                database_id=102,
                body="/dashboard route:reviewers",
                created_at="2026-08-16T08:00:00Z",
            ),),
            review_threads=(review_thread(
                node_id="thread-1",
                path="src/example.py",
                line=7,
                comments=(
                    review_thread_comment(
                        node_id="old",
                        url="https://example.test/thread/old",
                        body="Please change this.",
                        created_at="2026-08-16T07:30:00Z",
                    ),
                    review_thread_comment(
                        node_id="new",
                        url="https://example.test/thread/new",
                        body="For context, this API is deprecated.",
                        created_at="2026-08-16T09:00:00Z",
                    ),
                ),
            ),),
        )

        classification = action_classification(
            "thread-1",
            DiscussionKind.REVIEW_THREAD,
            DiscussionAction.NONE,
            "The comment is informational.",
        )
        classifier = FakeClassificationOperation(
            reviewer_feedback_result=(classification,)
        )
        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertFalse(result.facts.handoff.released)
        self.assertEqual(classifier.requests, [])
        request = classifier.reviewer_feedback_requests[0]
        thread = request.discussions[0]
        self.assertEqual(
            ["For context, this API is deprecated."],
            [comment.body for comment in thread.comments],
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_inactive_edited_inline_feedback_keeps_handoff(
        self, fetch_raw: Mock
    ) -> None:
        classifier = FakeClassificationOperation(
            error=AssertionError("inactive threads must not be classified")
        )
        for state in ({"is_resolved": True}, {"is_outdated": True}):
            with self.subTest(state=state):
                fetch_raw.return_value = pull_request_source(
                    pull_request=pull_request_metadata(title="Routing integration"),
                    issue_comments=(issue_comment(
                        database_id=102,
                        body="/dashboard route:reviewers",
                        created_at="2026-08-16T08:00:00Z",
                    ),),
                    review_threads=(review_thread(
                        node_id="thread-1",
                        **state,
                        comments=(review_thread_comment(
                            body="Please update this.",
                            created_at="2026-08-16T07:30:00Z",
                            updated_at="2026-08-16T09:00:00Z",
                        ),),
                    ),),
                )

                result = await evaluate_pr(
                    {"number": 7},
                    classification_service=classifier,
                )

                self.assertIsNotNone(result)
                assert result is not None
                self.assertIsInstance(result, EvaluationSuccess)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(DashboardRoute.APPROVER, result.route)
                self.assertFalse(
                    result.facts.handoff.released
                )
                self.assertEqual({}, result.pending_actions)

        self.assertEqual([], classifier.reviewer_feedback_requests)
        self.assertEqual([], classifier.requests)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_edited_reviewer_request_after_author_reply_clears_to_author(
        self,
        fetch_raw: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(issue_comment(
                database_id=102,
                body="/dashboard route:reviewers",
                created_at="2026-08-16T08:00:00Z",
            ),),
            review_threads=(review_thread(
                node_id="thread-1",
                comments=(
                    review_thread_comment(
                        actor=actor("root-reviewer"),
                        body="Please update the implementation and tests.",
                        created_at="2026-08-16T07:00:00Z",
                        updated_at="2026-08-16T09:00:00Z",
                    ),
                    review_thread_comment(
                        actor=actor("author"),
                        body="Handled in the latest commit.",
                        created_at="2026-08-16T07:30:00Z",
                    ),
                ),
            ),),
        )
        classification = action_classification(
            "thread-1",
            DiscussionKind.REVIEW_THREAD,
            DiscussionAction.AUTHOR,
            "The edited request needs author action.",
        )
        classifier = ReviewThreadPolicyOperation(
            reviewer_feedback_result=(classification,)
        )

        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertTrue(result.facts.handoff.released)
        self.assertEqual(
            {
                "thread-1": {
                    "action": "author",
                    "since": "2026-08-16T09:00:00Z",
                },
            },
            result.pending_actions,
        )
        self.assertEqual(1, len(classifier.requests))
        thread = classifier.requests[0].review_threads[0]
        self.assertEqual("root-reviewer", thread.requester)
        self.assertEqual(
            [
                "Please update the implementation and tests.",
                "Handled in the latest commit.",
            ],
            [comment.body for comment in thread.comments],
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_completed_inline_reply_uses_the_cited_reply_time(
        self,
        fetch_raw: Mock,
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            review_threads=(review_thread(
                node_id="thread-1",
                comments=(
                    review_thread_comment(
                        actor=actor("root-reviewer"),
                        body="Please update the implementation and tests.",
                        created_at="2026-08-16T07:00:00Z",
                    ),
                    review_thread_comment(
                        actor=actor("praise-reviewer"),
                        body="LGTM",
                        created_at="2026-08-16T08:00:00Z",
                        updated_at="2026-08-16T10:00:00Z",
                    ),
                    review_thread_comment(
                        actor=actor("author"),
                        body="Fixed it.",
                        created_at="2026-08-16T09:00:00Z",
                    ),
                ),
            ),),
        )
        classifier = ClassificationService(
            FakeModelRunner(
                responder=lambda request: successful_response(
                    request,
                    praise="praise",
                    author_reply="complete",
                )
            ),
            MemoryClassificationCacheStore(),
        )

        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertEqual(
            {
                "thread-1": {
                    "action": "reviewer",
                    "since": "2026-08-16T09:00:00Z",
                },
            },
            result.pending_actions,
        )
        self.assertEqual(
            (
                ReviewerSummary(
                    login="praise-reviewer",
                    unresolved_thread=True,
                ),
                ReviewerSummary(
                    login="root-reviewer",
                    unresolved_thread=True,
                ),
            ),
            result.facts.reviewers,
        )
        self.assertEqual(
            [
                "Please update the implementation and tests.",
                "LGTM",
                "Fixed it.",
            ],
            [
                comment["body"]
                for comment in result.diagnostics.review_threads[0]["comments"]
            ],
        )

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_author_reply_does_not_reactivate_cleared_handoff(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = pull_request_source(
            pull_request=pull_request_metadata(title="Routing integration"),
            issue_comments=(
                issue_comment(
                    database_id=102,
                    body="/dashboard route:reviewers",
                    created_at="2026-08-16T08:00:00Z",
                ),
                issue_comment(
                    database_id=501,
                    actor=actor("reviewer"),
                    body="Please update this.",
                    created_at="2026-08-16T09:00:00Z",
                ),
                issue_comment(
                    database_id=502,
                    body="Done in the latest commit.",
                    created_at="2026-08-16T10:00:00Z",
                ),
            ),
        )

        feedback = action_classification(
            "pr-issue-comment-501",
            DiscussionKind.TOP_LEVEL_FEEDBACK,
            DiscussionAction.AUTHOR,
            "The reviewer requested a change.",
        )
        author_reply = ClassificationSuccess(
            DiscussionIdentity(
                "pr-author-reply-502",
                DiscussionKind.TOP_LEVEL_AUTHOR_REPLY,
            ),
            AuthorCommentDecision((
                FeedbackOutcome(
                    "pr-issue-comment-501",
                    DiscussionAction.NONE,
                    "The author completed the work.",
                ),
            )),
        )
        classifier = FakeClassificationOperation(
            DiscussionClassifications((), (feedback,), (author_reply,)),
            reviewer_feedback_result=(feedback,),
        )
        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertTrue(result.facts.handoff.released)
        self.assertEqual({}, result.pending_actions)
        self.assertEqual(len(classifier.requests), 1)
        self.assertEqual(len(classifier.reviewer_feedback_requests), 1)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_conflict_uses_normal_discussion_and_approval_routing(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = normalize_pull_request_source({
            "summary": {"author": {"login": "author"}},
            "pr": {
                "state": "OPEN",
                "isDraft": False,
                "title": "Conflicted PR",
                "url": "https://example.test/pull/7",
                "author": {"login": "author"},
                "assignees": [],
                "mergeStateStatus": "DIRTY",
                "mergeable": "CONFLICTING",
                "createdAt": "2026-08-16T07:00:00Z",
                "updatedAt": "2026-08-16T08:00:00Z",
                "headRefOid": "abcdef123456",
                "baseRefName": "main",
            },
            "commits": [
                {
                    "sha": "abcdef123456",
                    "author": {"login": "author"},
                    "committer": {"login": "author"},
                    "commit": {
                        "author": {"date": "2026-08-16T08:00:00Z"},
                        "committer": {"date": "2026-08-16T08:00:00Z"},
                        "message": "Update branch",
                    },
                    "parents": [{"sha": "parent"}],
                }
            ],
            "issue_comments": [
                {
                    "id": 101,
                    "body": "Please update this.",
                    "created_at": "2026-08-15T08:00:00Z",
                    "user": {"login": "reviewer"},
                }
            ],
            "review_comments": [],
            "reviews": [],
            "review_threads": [],
            "review_requests": [],
            "checks": [],
            "non_blocking_check_failures": [],
        })

        classifier = FakeClassificationOperation()
        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertEqual({}, result.pending_actions)
        self.assertEqual("last_author_activity", result.facts.waiting_age_basis)
        self.assertEqual(len(classifier.requests), 1)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_normal_routing_flows_through_evaluation(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = self.raw_pr(
            checks=[{"name": "required", "bucket": "pass"}]
        )

        classifier = FakeClassificationOperation()
        result = await evaluate_pr(
            {"number": 7},
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.APPROVER, result.route)
        self.assertFalse(result.facts.route_held_for_gates)
        self.assertEqual(len(classifier.requests), 1)

    @patch("routing_decision.utc_now")
    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_running_check_and_workflow_approval_keep_integrated_route_held(
        self, fetch_raw: Mock, utc_now: Mock
    ) -> None:
        utc_now.return_value = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
        fetch_raw.return_value = self.raw_pr(
            checks=[
                {"name": "required", "bucket": "pending"},
                {
                    "name": "workflow approval",
                    "bucket": "maintainer_action_required",
                },
            ]
        )

        classifier = FakeClassificationOperation()
        result = await evaluate_pr(
            {"number": 7},
            previous_result=stored_dashboard_result(
                7,
                facts=dashboard_facts(
                    head_sha="abcdef123456",
                    waiting_since="2026-08-16T08:00:00+00:00",
                ),
            ),
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertTrue(result.facts.route_held_for_gates)
        self.assertEqual(
            "2026-08-16T12:00:00+00:00", result.facts.route_held_since
        )
        self.assertEqual(1, result.facts.ci_pending_count)
        self.assertEqual(1, result.facts.ci_maintainer_action_required_count)
        markdown = render_pr_tables(
            [{
                "number": 7,
                "title": "Pull request",
                "author": {"login": "author"},
                "isDraft": False,
            }],
            (stored_dashboard_result(
                7,
                route=result.route,
                facts=result.facts,
            ),),
        )
        self.assertIn("| ⏳ 🔐 |", markdown)
        self.assertEqual(len(classifier.requests), 1)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_classification_failure_preserves_current_facts(
        self, fetch_raw: Mock
    ) -> None:
        fetch_raw.return_value = self.raw_pr()

        classifier = FakeClassificationOperation(
            DiscussionClassifications(
                (),
                (FAILED_CLASSIFICATION,),
                (),
            )
        )
        result = await evaluate_pr(
            {"number": 7},
            previous_result=stored_dashboard_result(
                7,
                facts=dashboard_facts(
                    head_sha="old-head",
                ),
            ),
            classification_service=classifier,
        )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsInstance(result, EvaluationFailure)
        assert isinstance(result, EvaluationFailure)
        self.assertEqual(DashboardRoute.UNKNOWN, result.route)
        self.assertEqual(
            fetch_raw.return_value.pull_request.head_sha,
            result.facts.head_sha if result.facts else None,
        )
        self.assertEqual(len(classifier.requests), 1)


class ReviewThreadDiscussionUrlTest(unittest.TestCase):
    def test_author_action_urls_use_thread_url_and_deduplicate(self) -> None:
        discussions = [
            {"discussion_id": "thread-1", "discussion_url": "https://example.test/discussion/1"},
            {"discussion_id": "thread-2", "discussion_url": "https://example.test/discussion/1"},
            {"discussion_id": "top-level-1", "discussion_url": "https://example.test/discussion/2"},
        ]
        pending_actions = {
            "thread-1": {"action": "author"},
            "thread-2": {"action": "author"},
            "top-level-1": {"action": "author"},
        }

        self.assertEqual(
            ("https://example.test/discussion/1", "https://example.test/discussion/2"),
            _author_action_discussion_urls(
                discussions,
                pending_actions,
            ),
        )


class CopilotReviewGateTest(unittest.TestCase):
    def test_current_head_matches_latest_clean_copilot_review(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "current-head",
                },
                "review_requests": [
                    {
                        "__typename": "Bot",
                        "login": "copilot-pull-request-reviewer",
                    },
                ],
                "reviews": [
                    {
                        "id": 10,
                        "commit_id": "old-head",
                        "finding_count": 1,
                        "user": {"login": "copilot-pull-request-reviewer[bot]"},
                        "submitted_at": "2026-07-20T01:30:00Z",
                    },
                    {
                        "id": 20,
                        "commit_id": "current-head",
                        "finding_count": 0,
                        "user": {"login": "copilot-pull-request-reviewer"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                ],
                "commits": [{"sha": "old-head"}, {"sha": "current-head"}],
                "review_comments": [
                    {"pull_request_review_id": 10},
                ],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertTrue(facts.copilot_review_requested)
        self.assertTrue(facts.copilot_review_exists)
        self.assertFalse(facts.copilot_review_needed)

    def test_current_review_leaves_older_copilot_findings_to_discussion_routing(
        self,
    ) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "current-head",
                },
                "reviews": [
                    {
                        "id": 10,
                        "commit_id": "old-head",
                        "finding_count": 1,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T01:30:00Z",
                    },
                    {
                        "id": 20,
                        "commit_id": "current-head",
                        "finding_count": 0,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                ],
                "review_threads": [{
                    "id": "thread-1",
                    "isResolved": False,
                    "isOutdated": False,
                    "comments": {
                        "nodes": [{
                            "id": "comment-1",
                            "url": "https://example.com/1",
                            "body": "Please fix this.",
                            "createdAt": "2026-07-20T01:30:00Z",
                            "author": {"login": "copilot"},
                        }],
                    },
                }],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertTrue(facts.copilot_review_exists)
        self.assertFalse(facts.copilot_review_stale)
        self.assertFalse(facts.copilot_review_needed)

    def test_late_stale_review_does_not_replace_clean_current_head_review(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "current-head",
                },
                "reviews": [
                    {
                        "id": 10,
                        "commit_id": "current-head",
                        "finding_count": 0,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                    {
                        "id": 20,
                        "commit_id": "old-head",
                        "finding_count": 1,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T03:00:00Z",
                    },
                ],
                "commits": [{"sha": "old-head"}, {"sha": "current-head"}],
                "review_comments": [{"pull_request_review_id": 20}],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertFalse(facts.copilot_review_needed)

    def test_push_since_latest_clean_copilot_review_needs_rereview(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "current-head",
                },
                "reviews": [
                    {
                        "id": 20,
                        "commit_id": "reviewed-head",
                        "finding_count": 0,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                ],
                "commits": [{"sha": "reviewed-head"}, {"sha": "current-head"}],
                "review_comments": [],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertFalse(facts.copilot_review_requested)
        self.assertTrue(facts.copilot_review_needed)

    def test_unresolved_copilot_thread_on_current_head_needs_no_rereview(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "current-head",
                },
                "reviews": [
                    {
                        "id": 10,
                        "commit_id": "current-head",
                        "finding_count": 0,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T01:30:00Z",
                    },
                    {
                        "id": 20,
                        "commit_id": "current-head",
                        "finding_count": 1,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                ],
                "commits": [{"sha": "current-head"}],
                "review_comments": [{"pull_request_review_id": 20}],
                "review_threads": [
                    {
                        "id": "thread-1",
                        "isResolved": False,
                        "isOutdated": False,
                        "comments": {
                            "nodes": [
                                {
                                    "id": "comment-1",
                                    "url": "https://example.com/1",
                                    "body": "this leaks",
                                    "createdAt": "2026-07-20T02:30:00Z",
                                    "author": {"login": "copilot"},
                                },
                            ],
                        },
                    },
                ],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertFalse(facts.copilot_review_stale)
        self.assertFalse(facts.copilot_review_needed)

    def test_resolved_copilot_findings_on_current_head_are_clean(self) -> None:
        # A review's comment count never shrinks, so counting it would hold the
        # PR on feedback the author already addressed.
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "current-head",
                },
                "reviews": [
                    {
                        "id": 20,
                        "commit_id": "current-head",
                        "finding_count": 2,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                ],
                "commits": [{"sha": "current-head"}],
                "review_comments": [{"pull_request_review_id": 20}],
                "review_threads": [
                    {
                        "id": "thread-1",
                        "isResolved": True,
                        "isOutdated": False,
                        "comments": {
                            "nodes": [
                                {
                                    "id": "comment-1",
                                    "url": "https://example.com/1",
                                    "body": "this leaks",
                                    "createdAt": "2026-07-20T02:30:00Z",
                                    "author": {"login": "copilot"},
                                },
                            ],
                        },
                    },
                    {
                        "id": "thread-2",
                        "isResolved": False,
                        "isOutdated": True,
                        "comments": {
                            "nodes": [
                                {
                                    "id": "comment-2",
                                    "url": "https://example.com/2",
                                    "body": "prefer a constant",
                                    "createdAt": "2026-07-20T02:31:00Z",
                                    "author": {"login": "copilot"},
                                },
                            ],
                        },
                    },
                ],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertFalse(facts.copilot_review_stale)
        self.assertFalse(facts.copilot_review_needed)

    def test_human_thread_does_not_count_as_a_copilot_finding(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "current-head",
                },
                "reviews": [
                    {
                        "id": 20,
                        "commit_id": "current-head",
                        "finding_count": 0,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                ],
                "commits": [{"sha": "current-head"}],
                "review_comments": [],
                "review_threads": [
                    {
                        "id": "thread-1",
                        "isResolved": False,
                        "isOutdated": False,
                        "comments": {
                            "nodes": [
                                {
                                    "id": "comment-1",
                                    "url": "https://example.com/1",
                                    "body": "please rename this",
                                    "createdAt": "2026-07-20T02:30:00Z",
                                    "author": {"login": "reviewer"},
                                },
                            ],
                        },
                    },
                ],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertFalse(facts.copilot_review_needed)

    def test_findings_only_history_needs_rereview(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "current-head",
                },
                "reviews": [
                    {
                        "id": 20,
                        "commit_id": "reviewed-head",
                        "finding_count": 1,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                ],
                "commits": [{"sha": "reviewed-head"}, {"sha": "current-head"}],
                "review_comments": [{"pull_request_review_id": 20}],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertTrue(facts.copilot_review_needed)

    def test_missing_initial_copilot_review_needs_a_request(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                },
                "reviews": [],
                "commits": [{"sha": "current-head"}],
                "review_comments": [],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertFalse(facts.copilot_review_exists)
        self.assertFalse(facts.copilot_review_needed)
        facts = set_copilot_review_request_needed(facts, "approver", enabled=True)

        self.assertTrue(facts.copilot_review_request_needed)

    def test_quota_failure_does_not_satisfy_current_head_review(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "headRefOid": "current-head",
                    "author": {"login": "author"},
                },
                "reviews": [{
                    "user": {"login": "copilot-pull-request-reviewer[bot]"},
                    "commit_id": "current-head",
                    "state": "COMMENTED",
                    "body": (
                        "Copilot was unable to review this pull request "
                        "because the user who requested the review has "
                        "reached their quota limit."
                    ),
                }],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertFalse(facts.copilot_review_exists)
        self.assertFalse(facts.copilot_review_stale)
        self.assertTrue(facts.copilot_review_quota_exhausted)
        facts = set_copilot_review_request_needed(facts, "approver", enabled=True)
        self.assertFalse(facts.copilot_review_request_needed)

    def test_pending_first_review_request_is_not_duplicated(self) -> None:
        facts = dashboard_facts(
            ci_pending_count=0,
            copilot_review_requested=True,
        )

        facts = set_copilot_review_request_needed(facts, "approver", enabled=True)

        self.assertFalse(facts.copilot_review_request_needed)

    def test_marks_re_review_needed_after_push_since_clean_review(self) -> None:
        facts = dashboard_facts(
            ci_pending_count=0,
            copilot_review_exists=True,
            copilot_review_stale=True,
        )

        facts = set_copilot_review_request_needed(facts, "maintainer", enabled=True)

        self.assertTrue(facts.copilot_review_request_needed)

    def test_marks_re_review_needed_before_reviewer_handoff(self) -> None:
        facts = dashboard_facts(
            ci_pending_count=0,
            copilot_review_exists=True,
            copilot_review_stale=True,
        )

        facts = set_copilot_review_request_needed(facts, "approver", enabled=True)

        self.assertTrue(facts.copilot_review_request_needed)

    def test_open_findings_on_current_head_request_no_re_review(self) -> None:
        # Re-reviewing unchanged code cannot resolve a thread the author owns,
        # so requesting one here would repeat on every pass.
        facts = dashboard_facts(
            ci_pending_count=0,
            copilot_review_exists=True,
            copilot_review_needed=True,
        )

        facts = set_copilot_review_request_needed(facts, "maintainer", enabled=True)

        self.assertFalse(facts.copilot_review_request_needed)

    def test_pending_re_review_is_not_requested_twice(self) -> None:
        facts = dashboard_facts(
            ci_pending_count=0,
            copilot_review_requested=True,
            copilot_review_exists=True,
            copilot_review_stale=True,
        )

        facts = set_copilot_review_request_needed(facts, "maintainer", enabled=True)

        self.assertFalse(facts.copilot_review_request_needed)

    def test_current_head_clean_review_needs_no_request(self) -> None:
        facts = dashboard_facts(
            ci_pending_count=0,
            copilot_review_exists=True,
        )

        facts = set_copilot_review_request_needed(facts, "maintainer", enabled=True)

        self.assertFalse(facts.copilot_review_request_needed)

    def test_running_checks_do_not_hold_a_re_review_request(self) -> None:
        # The review and the checks run at once, so a slow suite does not delay
        # the request. Checks that fail send the pull request to its author,
        # which is a route that never reaches here.
        facts = dashboard_facts(
            ci_pending_count=1,
            copilot_review_exists=True,
            copilot_review_stale=True,
        )

        facts = set_copilot_review_request_needed(facts, "approver", enabled=True)

        self.assertTrue(facts.copilot_review_request_needed)

    def test_unavailable_check_results_do_not_hold_a_re_review_request(self) -> None:
        facts = dashboard_facts(
            copilot_review_exists=True,
            copilot_review_stale=True,
        )

        facts = set_copilot_review_request_needed(facts, "approver", enabled=True)

        self.assertTrue(facts.copilot_review_request_needed)

    def test_author_route_does_not_request_a_re_review(self) -> None:
        facts = dashboard_facts(
            ci_pending_count=0,
            copilot_review_exists=True,
            copilot_review_stale=True,
        )

        facts = set_copilot_review_request_needed(facts, "author", enabled=True)

        self.assertFalse(facts.copilot_review_request_needed)

    def test_disabled_gate_requests_nothing(self) -> None:
        facts = dashboard_facts(
            ci_pending_count=0,
            copilot_review_exists=True,
            copilot_review_stale=True,
        )

        facts = set_copilot_review_request_needed(facts, "maintainer", enabled=False)

        self.assertFalse(facts.copilot_review_request_needed)


class HeadShaSourceTest(unittest.TestCase):
    def test_head_sha_prefers_pr_head_ref_oid_over_truncated_commits(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-20T03:00:00Z",
                    "createdAt": "2026-07-20T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": "real-head",
                },
                "reviews": [
                    {
                        "id": 10,
                        "commit_id": "real-head",
                        "finding_count": 0,
                        "user": {"login": "copilot"},
                        "submitted_at": "2026-07-20T02:30:00Z",
                    },
                ],
                # The commits REST endpoint is bounded at 250 entries, so its
                # last element is not the real head for a large PR.
                "commits": [{"sha": "commit-1"}, {"sha": "commit-250"}],
                "review_comments": [],
                "checks": [],
            },
            "author",
            [],
        )

        self.assertEqual(facts.head_sha, "real-head")
        self.assertTrue(facts.copilot_review_exists)
        self.assertFalse(facts.copilot_review_needed)


class BackfillSelectionTest(unittest.TestCase):
    def test_progress_prunes_ineligible_pending_entries(self) -> None:
        state = {"cursor": {}, "quota_pending_pr_numbers": [9, 2, 3, 4]}
        with (
            patch("dashboard.load_backfill_state", return_value=state),
            patch("dashboard.save_backfill_state") as save,
        ):
            update_backfill_progress(2, failed=False, eligible_numbers={2, 4})
        self.assertEqual([4], state["quota_pending_pr_numbers"])
        self.assertEqual({"last_pr_number": 2}, state["cursor"])
        save.assert_called_once_with(state)

    def test_pending_selection_is_ordered_capped_and_filtered_for_eligibility(self) -> None:
        prs = [
            {"number": 1}, {"number": 2, "isDraft": True},
            {"number": 3, "isDraft": True}, {"number": 4},
        ]
        state = dashboard_state(draft_pr_numbers=frozenset({2}))
        selection = select_backfill_prs(
            prs, state,
            {"cursor": {"last_pr_number": 4}, "failed_pr_numbers": [1],
             "quota_pending_pr_numbers": [5, 2, 4, 3, 4, 1]},
            2,
        )
        self.assertEqual([4, 3], [pr["number"] for pr in selection.selected_prs])
        self.assertEqual(
            [1, 3, 4],
            [pr["number"] for pr in select_backfill_prs(
                prs, state, {"quota_pending_pr_numbers": [5, 2]}, 3,
            ).selected_prs],
        )

    def test_prioritizes_failures_in_cursor_relative_order(self) -> None:
        selection = select_backfill_prs(
            [{"number": number} for number in range(1, 7)],
            dashboard_state(),
            {
                "cursor": {"last_pr_number": 3},
                "failed_pr_numbers": [1, 2, 5],
            },
            5,
        )

        self.assertEqual(
            [5, 1, 2, 4, 6],
            [pr["number"] for pr in selection.selected_prs],
        )

    def test_prioritizes_at_most_ten_failures(self) -> None:
        selection = select_backfill_prs(
            [{"number": number} for number in range(1, 13)],
            dashboard_state(),
            {
                "cursor": {},
                "failed_pr_numbers": list(range(2, 13)),
            },
            11,
        )

        self.assertEqual(
            [*range(2, 12), 1],
            [pr["number"] for pr in selection.selected_prs],
        )

    def test_does_not_repeat_prioritized_failures_in_remainder(self) -> None:
        selection = select_backfill_prs(
            [{"number": number} for number in range(1, 4)],
            dashboard_state(),
            {"cursor": {}, "failed_pr_numbers": [2]},
            3,
        )

        selected_numbers = [pr["number"] for pr in selection.selected_prs]
        self.assertEqual([2, 1, 3], selected_numbers)
        self.assertEqual(len(selected_numbers), len(set(selected_numbers)))

    def test_keeps_unprioritized_failures_in_mixed_remainder_order(self) -> None:
        selection = select_backfill_prs(
            [{"number": number} for number in range(1, 14)],
            dashboard_state(),
            {
                "cursor": {},
                "failed_pr_numbers": list(range(2, 13)),
            },
            13,
        )

        self.assertEqual(
            [*range(2, 12), 1, 12, 13],
            [pr["number"] for pr in selection.selected_prs],
        )

    def test_selects_untracked_drafts_once_and_removes_closed_markers(self) -> None:
        selection = select_backfill_prs(
            [
                {"number": 1, "isDraft": False},
                {"number": 2, "isDraft": True},
                {"number": 3, "isDraft": True},
            ],
            dashboard_state(
                stored_dashboard_result(4),
                draft_pr_numbers=frozenset({3, 5}),
            ),
            {"cursor": {}},
            50,
        )

        self.assertEqual(
            [1, 2],
            [pr["number"] for pr in selection.selected_prs],
        )
        self.assertEqual({4, 5}, selection.cached_pr_numbers_to_remove)


class InitialBackfillCompletionTest(unittest.TestCase):
    def test_open_drafts_must_be_tracked_before_backfill_completes(self) -> None:
        state = dashboard_state(draft_pr_numbers=frozenset({1}))

        state = complete_initial_backfill_if_ready(state, {1, 2})

        self.assertFalse(state.initial_backfill_complete)
        completed = complete_initial_backfill_if_ready(
            dashboard_state(draft_pr_numbers=frozenset({1, 2})),
            {1, 2},
        )
        self.assertTrue(completed.initial_backfill_complete)

    def test_marks_complete_only_after_all_open_prs_are_cached(self) -> None:
        state = dashboard_state(stored_dashboard_result(1))

        state = complete_initial_backfill_if_ready(state, {1, 2})
        self.assertFalse(state.initial_backfill_complete)

        state = state.with_result(2, stored_dashboard_result(2))
        state = complete_initial_backfill_if_ready(state, {1, 2})
        self.assertTrue(state.initial_backfill_complete)
        self.assertIs(state, complete_initial_backfill_if_ready(state, {1, 2}))

    def test_empty_repository_completes_initial_backfill(self) -> None:
        state = complete_initial_backfill_if_ready(dashboard_state(), set())

        self.assertTrue(state.initial_backfill_complete)

    def test_writes_initial_backfill_status_to_github_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            for name, state, expected in (
                ("incomplete", None, "false"),
                (
                    "complete",
                    dashboard_state(initial_backfill_complete=True),
                    "true",
                ),
            ):
                with self.subTest(name=name):
                    output_path = Path(temp_dir) / name
                    with patch("dashboard.load_dashboard_state_cache", return_value=state):
                        write_initial_backfill_output(output_path)

                    self.assertEqual(
                        f"initial_backfill_complete={expected}\n",
                        output_path.read_text(encoding="utf-8"),
                    )

class StatusCommentQueueTest(unittest.TestCase):
    @patch("dashboard.record_author_nudge_observation")
    @patch("dashboard.save_dashboard_update_state", return_value=0)
    @patch("dashboard.enqueue_status_comment_update")
    @patch(
        "dashboard.load_dashboard_state_cache",
        return_value=dashboard_state(
            stored_dashboard_result(12),
            stored_dashboard_result(34),
            stored_dashboard_result(56),
        ),
    )
    def test_removed_dashboard_results_enqueue_status_comments(
        self,
        _load_state: Mock,
        enqueue_update: Mock,
        save_state: Mock,
        record_nudge: Mock,
    ) -> None:
        args = Namespace(pr_number=None)

        status = remove_cached_dashboard_prs(args, {12, 34})

        self.assertEqual(0, status)
        self.assertEqual(
            [call(12, None), call(34, None)],
            sorted(enqueue_update.call_args_list, key=lambda call: call.args[0]),
        )
        saved_state = save_state.call_args.args[1]
        self.assertEqual(frozenset({56}), saved_state.pr_numbers)
        self.assertEqual(
            [
                call(12, None, ANY, prepare_due=False),
                call(34, None, ANY, prepare_due=False),
            ],
            sorted(record_nudge.call_args_list, key=lambda value: value.args[0]),
        )

    @patch("dashboard.record_author_nudge_observation")
    @patch("dashboard.clear_backfill_pr_failure")
    @patch("dashboard.save_dashboard_update_state", return_value=0)
    @patch("dashboard.enqueue_status_comment_update")
    @patch("dashboard.load_dashboard_state_cache")
    def test_targeted_state_change_enqueues_status_comment(
        self,
        load_state: Mock,
        enqueue_update: Mock,
        _save_state: Mock,
        _clear_backfill_failure: Mock,
        record_nudge: Mock,
    ) -> None:
        starting_result = stored_dashboard_result(12)
        evaluated_result = evaluation_success(
            12,
            route=DashboardRoute.APPROVER,
        )
        state = dashboard_state(starting_result)
        calculation = prepare_dashboard_update(
            state,
            {12},
            12,
        ).with_evaluated_result(evaluated_result)
        accepted_result = StoredDashboardResult.from_evaluation(evaluated_result)
        load_state.return_value = state

        with patch(
            "dashboard.accept_dashboard_update",
            wraps=accept_dashboard_update,
        ) as accept_update:
            status = apply_targeted_dashboard_update(
                Namespace(pr_number=12, prepare_author_nudges=True),
                calculation,
            )

        self.assertEqual(0, status)
        accept_update.assert_called_once()
        enqueue_update.assert_called_once_with(12, accepted_result)
        record_nudge.assert_called_once_with(
            12,
            accepted_result,
            ANY,
            prepare_due=True,
        )

    @patch("dashboard.record_author_nudge_observation")
    @patch("dashboard.clear_backfill_pr_failure")
    @patch("dashboard.save_dashboard_update_state", return_value=0)
    @patch("dashboard.enqueue_status_comment_update")
    @patch("dashboard.load_dashboard_state_cache")
    def test_unchanged_targeted_state_does_not_enqueue_status_comment(
        self,
        load_state: Mock,
        enqueue_update: Mock,
        _save_state: Mock,
        _clear_backfill_failure: Mock,
        record_nudge: Mock,
    ) -> None:
        accepted_result = stored_dashboard_result(
            12,
            route=DashboardRoute.APPROVER,
        )
        state = dashboard_state(accepted_result)
        calculation = prepare_dashboard_update(
            state,
            {12},
            12,
        ).with_evaluated_result(evaluation_success(
            12,
            route=DashboardRoute.APPROVER,
        ))
        load_state.return_value = state

        status = apply_targeted_dashboard_update(Namespace(pr_number=12), calculation)

        self.assertEqual(0, status)
        enqueue_update.assert_not_called()
        record_nudge.assert_called_once_with(
            12,
            accepted_result,
            ANY,
            prepare_due=False,
        )

class RequiredCiRoutingTest(unittest.IsolatedAsyncioTestCase):
    def test_non_blocking_check_failures_use_deterministic_casefold_tiebreaker(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-14T03:00:00Z",
                    "createdAt": "2026-07-14T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                },
                "checks": [],
                "non_blocking_check_failures": [
                    {"name": "codeql", "bucket": "fail"},
                    {"name": "CodeQL", "bucket": "fail"},
                ],
            },
            "author",
            [],
        )

        self.assertEqual(
            ("CodeQL", "codeql"),
            facts.non_blocking_check_failures,
        )

    def test_required_check_buckets_control_ci_facts(self) -> None:
        cases = (
            ("TIMED_OUT", "fail", 1, 0, 0),
            (
                "ACTION_REQUIRED",
                "action_required",
                1,
                0,
                0,
            ),
            ("STARTUP_FAILURE", "fail", 1, 0, 0),
            ("CANCELLED", "cancel", 1, 0, 0),
            ("IN_PROGRESS", "pending", 0, 0, 1),
            ("SKIPPED", "skipping", 0, 0, 0),
            ("SUCCESS", "pass", 0, 0, 0),
        )
        for state, bucket, failing, maintainer_action, pending in cases:
            with self.subTest(state=state, bucket=bucket):
                facts = evaluation_facts(
                    {
                        "pr": {
                            "updatedAt": "2026-07-14T03:00:00Z",
                            "createdAt": "2026-07-14T01:00:00Z",
                            "author": {"login": "author"},
                            "assignees": [],
                            "mergeStateStatus": "CLEAN",
                            "mergeable": "MERGEABLE",
                        },
                        "checks": [{"state": state, "bucket": bucket}],
                        "non_blocking_check_failures": [
                            {"name": "workflow-notification", "bucket": "fail"},
                        ],
                    },
                    "author",
                    [],
                )

                self.assertEqual(failing, facts.ci_failing_count)
                self.assertEqual(
                    maintainer_action,
                    facts.ci_maintainer_action_required_count,
                )
                self.assertEqual(pending, facts.ci_pending_count)
                self.assertEqual(
                    ("workflow-notification",),
                    facts.non_blocking_check_failures,
                )

    def test_workflow_approval_is_distinct_from_generic_action_required(
        self,
    ) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "createdAt": "2026-07-14T01:00:00Z",
                    "author": {"login": "author"},
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                },
                "checks": [
                    {"state": "ACTION_REQUIRED", "bucket": "action_required"},
                    {
                        "state": "ACTION_REQUIRED",
                        "bucket": "maintainer_action_required",
                    },
                ],
            },
            "author",
            [],
        )

        self.assertEqual(1, facts.ci_failing_count)
        self.assertEqual(1, facts.ci_maintainer_action_required_count)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_generic_action_required_routes_to_author(
        self,
        fetch_source: Mock,
    ) -> None:
        fetch_source.return_value = pull_request_source(
            checks=(check_source(
                state="ACTION_REQUIRED",
                bucket="action_required",
            ),),
        )

        result = await evaluate_pr({"number": 7})

        self.assertIsInstance(result, EvaluationSuccess)
        assert isinstance(result, EvaluationSuccess)
        self.assertEqual(DashboardRoute.AUTHOR, result.route)
        self.assertEqual(1, result.facts.ci_failing_count)
        self.assertEqual(
            0,
            result.facts.ci_maintainer_action_required_count,
        )

    def test_override_command_does_not_clear_required_check_failures(self) -> None:
        facts = evaluation_facts(
            {
                "pr": {
                    "updatedAt": "2026-07-17T03:00:00Z",
                    "createdAt": "2026-07-14T01:00:00Z",
                    "author": {"login": "author"},
                    "assignees": [],
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                },
                "checks": [
                    {"bucket": "fail", "completed_at": "2026-07-17T01:00:00Z"},
                    {"bucket": "fail", "completed_at": "2026-07-17T02:00:00Z"},
                    {"bucket": "fail", "completed_at": "2026-07-17T05:00:00Z"},
                ],
                "issue_comments": [
                    {
                        "id": 7,
                        "user": {"login": "author"},
                        "created_at": "2026-07-17T02:00:00Z",
                        "body": "/dashboard route:reviewers",
                    }
                ],
            },
            "author",
            [],
        )

        self.assertEqual(3, facts.ci_failing_count)
        self.assertEqual("2026-07-17T01:00:00+00:00", facts.ci_failing_since)

    @patch("pull_request_evaluation.fetch_pull_request_source")
    async def test_permission_owned_blockers_route_like_audited_pull_requests(
        self,
        fetch_source: Mock,
    ) -> None:
        cases = (
            (4998, "opentelemetry-python-contrib", (), DashboardRoute.APPROVER),
            (
                3706,
                "opentelemetry-js-contrib",
                (review_source(state="APPROVED", body=""),),
                DashboardRoute.MAINTAINER,
            ),
        )
        for number, repository, reviews, expected_route in cases:
            with self.subTest(number=number, repository=repository):
                fetch_source.return_value = pull_request_source(
                    pull_request=pull_request_metadata(
                        number=number,
                        title=f"{repository} workflow approval",
                    ),
                    reviews=reviews,
                    checks=(check_source(
                        name="workflow approval",
                        state="ACTION_REQUIRED",
                        bucket="maintainer_action_required",
                    ),),
                )

                result = await evaluate_pr({"number": number})

                self.assertIsInstance(result, EvaluationSuccess)
                assert isinstance(result, EvaluationSuccess)
                self.assertEqual(expected_route, result.route)
                self.assertEqual(0, result.facts.ci_failing_count)
                self.assertEqual(
                    1,
                    result.facts.ci_maintainer_action_required_count,
                )
                self.assertFalse(result.facts.required_checks_settled)
                self.assertFalse(result.facts.route_held_for_gates)


class ActivityFactsIntegrationTest(unittest.TestCase):
    def test_formats_activity_clocks_and_clamps_overall_activity_to_creation(
        self,
    ) -> None:
        raw = {
            "pr": {
                # A later updatedAt must not advance any activity clock: the
                # dashboard's own status comment bumps it on every refresh.
                "updatedAt": "2026-07-20T09:00:00Z",
                "createdAt": "2026-07-20T01:00:00Z",
                "author": {"login": "author"},
                "assignees": [],
                "mergeStateStatus": "CLEAN",
                "mergeable": "MERGEABLE",
            },
            "checks": [],
        }
        prepared_reviewers = prepare_reviewers(ReviewerInput((), (), (), "author"))
        activity = PullRequestActivity(
            (),
            datetime(2024, 1, 5, tzinfo=timezone.utc),
            datetime(2026, 7, 20, 2, tzinfo=timezone.utc),
            datetime(2026, 7, 20, 3, tzinfo=timezone.utc),
        )

        facts = evaluation_compute_facts(
            normalize_pull_request_source(raw),
            "author",
            activity,
            prepared_reviewers,
            frozenset(),
            dashboard_facts(),
        )

        self.assertEqual("2026-07-20T01:00:00+00:00", facts.last_activity_at)
        self.assertEqual(
            "2026-07-20T02:00:00+00:00",
            facts.last_author_activity_at,
        )
        self.assertEqual(
            "2026-07-20T03:00:00+00:00",
            facts.last_approver_activity_at,
        )

    def test_uses_creation_time_without_participant_activity(self) -> None:
        raw = {
            "pr": {
                "createdAt": "2026-07-20T01:00:00Z",
                "author": {"login": "author"},
                "assignees": [],
                "mergeStateStatus": "CLEAN",
                "mergeable": "MERGEABLE",
            },
            "checks": [],
        }

        facts = evaluation_compute_facts(
            normalize_pull_request_source(raw),
            "author",
            PullRequestActivity((), None, None, None),
            prepare_reviewers(ReviewerInput((), (), (), "author")),
            frozenset(),
            dashboard_facts(),
        )

        self.assertEqual(
            "2026-07-20T01:00:00+00:00",
            facts.last_activity_at,
        )


class BackfillQuotaDeliveryTest(unittest.TestCase):
    def test_partial_batch_resumes_unfinished_pr_and_reaches_delivery(self) -> None:
        args = Namespace(
            repo="repo", approver_team=["approvers"], state_branch="state",
            model="model", required_approvals=1, non_blocking_check_pattern=[],
        )
        current_state = dashboard_state(initial_backfill_complete=True)
        backfill_state = {"cursor": {}}
        refreshed = []
        remaining = 3

        def save_backfill(state):
            backfill_state.clear()
            backfill_state.update(deepcopy(state))

        def build_update(*call_args, **_kwargs):
            nonlocal remaining
            number = call_args[5]
            refreshed.append(number)
            if remaining == 0:
                raise GhQuotaError()
            remaining -= 1
            return prepare_dashboard_update(
                call_args[9], {1, 2, 3, 4}, number,
            ).with_evaluated_result(evaluation_success(number, route=DashboardRoute.APPROVER))

        def save_dashboard(_args, state, unchanged):
            nonlocal current_state
            if not unchanged:
                current_state = state
            return 0

        def update(*_args):
            try:
                status = asyncio.run(update_dashboard_for_backfill(
                    args, Path("state"), FakeClassificationOperation(),
                ))
            except GhQuotaError as error:
                raise BackfillQuotaDeferred(900_000) from error
            self.assertEqual(0, status)

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"repo"}]', encoding="utf-8")
            processor = DashboardBatchProcessor(config)
            claim = Claim("repo#backfill", 1, "repo", None, "", 0, kind="backfill")
            item = WorkItem("repo", None, (claim,), "backfill")
            with (
                patch("dashboard.list_open_prs", return_value=[{"number": n} for n in (1, 2, 3, 4)]),
                patch("dashboard.DEFAULT_CLASSIFICATION_CACHE_STORE"),
                patch("dashboard.load_reviewer_set", return_value=set()),
                patch("dashboard.load_dashboard_state_cache", side_effect=lambda: current_state),
                patch("dashboard.load_backfill_state", side_effect=lambda: deepcopy(backfill_state)),
                patch("dashboard.save_backfill_state", side_effect=save_backfill),
                patch("dashboard.build_dashboard_update_for_pr", side_effect=build_update),
                patch("dashboard.save_dashboard_update_state", side_effect=save_dashboard),
                patch("dashboard.record_author_nudge_observation"),
                patch("dashboard.enqueue_status_comment_update"),
                patch("dashboard.state_branch.configure_git"),
                patch("dashboard.state_branch.checkout_state"),
                patch("dashboard.state_branch.remove_existing_state_dir"),
                patch("dashboard.state_branch.push_state_changes", side_effect=lambda _d, _m, fn, **_k: fn()),
                patch.object(processor, "_initial_backfill_complete", return_value=True),
                patch.object(processor, "_update_dashboard", side_effect=update),
                patch.object(processor, "_deliver", return_value=(True, None, 0, False)) as deliver,
                patch.object(processor, "_publish") as publish,
            ):
                first = processor.process_repository("repo", [item])
                self.assertEqual("requeue", first[0]["outcome"])
                self.assertEqual([4], backfill_state["quota_pending_pr_numbers"])
                self.assertEqual({1, 2, 3}, set(current_state.pr_numbers))
                deliver.assert_not_called()
                remaining = 3
                second = processor.process_repository("repo", [item])

        self.assertEqual([1, 2, 3, 4, 4], refreshed)
        self.assertEqual("success", second[0]["outcome"])
        self.assertEqual({1, 2, 3, 4}, set(current_state.pr_numbers))
        self.assertNotIn("quota_pending_pr_numbers", backfill_state)
        deliver.assert_called_once()
        publish.assert_called_once()


class BackfillFailureIsolationTest(unittest.IsolatedAsyncioTestCase):
    async def test_quota_deferral_preserves_reordered_unfinished_selection(self) -> None:
        args = Namespace(
            repo="repo", approver_team=["approvers"], state_branch="state",
            model="model", required_approvals=1, non_blocking_check_pattern=[],
        )
        current_state = dashboard_state()
        backfill_state = {"cursor": {"last_pr_number": 1}, "failed_pr_numbers": [4]}
        refreshed = []
        reject = True

        def save_backfill(state):
            backfill_state.clear()
            backfill_state.update(deepcopy(state))

        def build_update(*call_args, **_kwargs):
            number = call_args[5]
            refreshed.append(number)
            if reject and number == 2:
                raise GhQuotaError(retry_after_seconds=120)
            return prepare_dashboard_update(
                call_args[9], {1, 2, 3, 4}, number,
            ).with_evaluated_result(evaluation_success(number, route=DashboardRoute.APPROVER))

        def save_dashboard(_args, state, unchanged):
            nonlocal current_state
            if not unchanged:
                current_state = state
            return 0

        with (
            patch("dashboard.list_open_prs", return_value=[{"number": n} for n in (1, 2, 3, 4)]),
            patch("dashboard.DEFAULT_CLASSIFICATION_CACHE_STORE"),
            patch("dashboard.load_reviewer_set", return_value=set()),
            patch("dashboard.load_dashboard_state_cache", side_effect=lambda: current_state),
            patch("dashboard.load_backfill_state", side_effect=lambda: deepcopy(backfill_state)),
            patch("dashboard.save_backfill_state", side_effect=save_backfill),
            patch("dashboard.build_dashboard_update_for_pr", side_effect=build_update),
            patch("dashboard.save_dashboard_update_state", side_effect=save_dashboard),
            patch("dashboard.record_author_nudge_observation"),
            patch("dashboard.enqueue_status_comment_update"),
            patch("dashboard.state_branch.configure_git"),
            patch("dashboard.state_branch.checkout_state"),
            patch("dashboard.state_branch.remove_existing_state_dir"),
            patch("dashboard.state_branch.push_state_changes", side_effect=lambda _d, _m, fn, **_k: fn()),
        ):
            with self.assertRaises(GhQuotaError):
                await update_dashboard_for_backfill(args, Path("state"), FakeClassificationOperation())
            self.assertEqual([4, 2], refreshed)
            self.assertEqual({"last_pr_number": 4}, backfill_state["cursor"])
            self.assertEqual([2, 3, 1], backfill_state["quota_pending_pr_numbers"])
            self.assertNotIn(2, current_state.pr_numbers)
            self.assertFalse(current_state.initial_backfill_complete)
            self.assertEqual(set(), backfill_failed_pr_numbers(backfill_state))
            reject = False
            await update_dashboard_for_backfill(args, Path("state"), FakeClassificationOperation())
            self.assertEqual([4, 2, 2, 3, 1], refreshed)
            self.assertNotIn("quota_pending_pr_numbers", backfill_state)
            self.assertIn(2, current_state.pr_numbers)

    async def test_failed_pr_does_not_block_later_backfill_progress(self) -> None:
        args = Namespace(
            repo="repo",
            approver_team=["approvers"],
            state_branch="state",
            model="model",
            required_approvals=1,
            non_blocking_check_pattern=[],
        )
        current_state = dashboard_state()
        backfill_state = {"cursor": {}}
        refreshed_pr_numbers: list[int] = []

        def load_dashboard_state() -> DashboardState:
            return current_state

        def load_backfill_state() -> dict:
            return deepcopy(backfill_state)

        def save_backfill_state(state: dict) -> None:
            backfill_state.clear()
            backfill_state.update(deepcopy(state))

        def build_update(*call_args, **_kwargs) -> DashboardStateUpdate:
            pr_number = call_args[5]
            starting_state = call_args[9]
            refreshed_pr_numbers.append(pr_number)
            result = (
                EvaluationFailure(
                    pr_number=pr_number,
                    route=DashboardRoute.UNKNOWN,
                    error="failed",
                )
                if pr_number == 1
                else evaluation_success(
                    pr_number,
                    route=DashboardRoute.APPROVER,
                )
            )
            return prepare_dashboard_update(
                starting_state,
                {1, 2},
                pr_number,
            ).with_evaluated_result(result)

        def save_dashboard_state(
            _args,
            state: DashboardState,
            unchanged: bool,
        ) -> int:
            nonlocal current_state
            if not unchanged:
                current_state = state
            return 0

        def push_state_changes(_state_dir, _message, update_state, **_kwargs) -> int:
            return update_state()

        with (
            patch("dashboard.list_open_prs", return_value=[{"number": 1}, {"number": 2}]),
            patch("dashboard.DEFAULT_CLASSIFICATION_CACHE_STORE"),
            patch("dashboard.load_reviewer_set", return_value={"reviewer"}),
            patch("dashboard.load_dashboard_state_cache", side_effect=load_dashboard_state),
            patch("dashboard.load_backfill_state", side_effect=load_backfill_state),
            patch("dashboard.save_backfill_state", side_effect=save_backfill_state),
            patch("dashboard.build_dashboard_update_for_pr", side_effect=build_update),
            patch(
                "dashboard.accept_dashboard_update",
                wraps=accept_dashboard_update,
            ) as accept_update,
            patch("dashboard.save_dashboard_update_state", side_effect=save_dashboard_state),
            patch("dashboard.record_author_nudge_observation") as record_nudge,
            patch("dashboard.state_branch.configure_git"),
            patch("dashboard.state_branch.checkout_state"),
            patch("dashboard.state_branch.remove_existing_state_dir"),
            patch("dashboard.state_branch.push_state_changes", side_effect=push_state_changes),
        ):
            status = await update_dashboard_for_backfill(args, Path("state"), FakeClassificationOperation())

        self.assertEqual(refreshed_pr_numbers, [1, 2])
        self.assertEqual(2, accept_update.call_count)
        record_nudge.assert_called_once_with(2, ANY, ANY, prepare_due=False)
        self.assertEqual(status, BACKFILL_RECORDED_FAILURE_STATUS)
        self.assertEqual(
            frozenset({2}),
            current_state.pr_numbers,
        )
        self.assertEqual(
            DashboardRoute.APPROVER,
            current_state.result_for(2).route if current_state.result_for(2) else None,
        )
        self.assertTrue(current_state.initial_backfill_complete)
        self.assertEqual(backfill_state["cursor"], {"last_pr_number": 2})
        self.assertEqual(backfill_failed_pr_numbers(backfill_state), {1})

    def test_successful_retry_clears_recorded_failure(self) -> None:
        state = {"failed_pr_numbers": [1, 2]}

        self.assertEqual(set_backfill_pr_failed(state, 1, False), {2})
        self.assertEqual(state["failed_pr_numbers"], [2])

    def test_successful_targeted_update_clears_recorded_failure(self) -> None:
        args = Namespace(pr_number=1)
        starting_result = stored_dashboard_result(1)
        state = dashboard_state(starting_result)
        calculation = prepare_dashboard_update(
            state,
            {1},
            1,
        ).with_evaluated_result(
            evaluation_success(1, route=DashboardRoute.APPROVER)
        )
        backfill_state = {
            "cursor": {"last_pr_number": 7},
            "failed_pr_numbers": [1, 2],
        }
        saved_backfill_state: dict = {}

        with (
            patch(
                "dashboard.load_dashboard_state_cache",
                return_value=state,
            ),
            patch("dashboard.load_backfill_state", return_value=deepcopy(backfill_state)),
            patch(
                "dashboard.save_backfill_state",
                side_effect=lambda state: saved_backfill_state.update(deepcopy(state)),
            ),
            patch("dashboard.save_dashboard_update_state", return_value=0) as save_dashboard,
        ):
            status = apply_targeted_dashboard_update(args, calculation)

        self.assertEqual(status, 0)
        self.assertEqual(saved_backfill_state["cursor"], {"last_pr_number": 7})
        self.assertEqual(saved_backfill_state["failed_pr_numbers"], [2])
        saved_dashboard_state = save_dashboard.call_args.args[1]
        saved_result = saved_dashboard_state.result_for(1)
        self.assertIsNotNone(saved_result)
        self.assertEqual(DashboardRoute.APPROVER, saved_result.route)
        self.assertFalse(save_dashboard.call_args.args[2])

    def test_main_reads_review_opt_in_from_queue_environment(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch("sys.argv", ["dashboard.py", "--state-branch", "state", "--repo", "repo",
                               "--approver-team", "approvers"]),
            patch.dict(os.environ, {"PRE_HANDOFF_REVIEW_BRANCHES_JSON": '["main","release/v2"]'}),
            patch("dashboard.state_branch.temporary_state_dir") as temporary_state_dir,
            patch("dashboard.update_dashboard_via_state_branch", return_value=0) as update,
        ):
            temporary_state_dir.return_value.__enter__.return_value = Path(temp_dir)
            self.assertEqual(main(), 0)

        self.assertEqual(update.call_args.args[0].pre_handoff_review_branches, {"main", "release/v2"})

    def test_emits_initial_backfill_status_only_for_accepted_state_outcomes(self) -> None:
        for status, should_emit in (
            (0, True),
            (BACKFILL_RECORDED_FAILURE_STATUS, True),
            (1, False),
        ):
            with (
                self.subTest(status=status),
                tempfile.TemporaryDirectory() as temp_dir,
                patch(
                    "sys.argv",
                    [
                        "dashboard.py",
                        "--state-branch",
                        "state",
                        "--repo",
                        "repo",
                        "--approver-team",
                        "approvers",
                        "--github-output",
                        str(Path(temp_dir) / "output"),
                    ],
                ),
                patch("dashboard.state_branch.temporary_state_dir") as temporary_state_dir,
                patch("dashboard.update_dashboard_via_state_branch", return_value=status),
                patch("dashboard.write_initial_backfill_output") as write_output,
            ):
                temporary_state_dir.return_value.__enter__.return_value = Path(temp_dir)

                self.assertEqual(main(), status)

            if should_emit:
                write_output.assert_called_once_with(Path(temp_dir) / "output")
            else:
                write_output.assert_not_called()


if __name__ == "__main__":
    unittest.main()