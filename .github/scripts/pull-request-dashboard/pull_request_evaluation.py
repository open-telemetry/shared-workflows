"""Evaluate one pull request into a dashboard routing result."""

from __future__ import annotations

import os
import sys
import traceback
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from classification_execution import (
    ClassificationExecutionRequest,
    ClassificationOperation,
    ReviewerFeedbackClassificationRequest,
)
from classification_policy import (
    ActionDecision,
    ClassificationDiscussion,
    ClassificationResult,
    DiscussionAction,
    normalize_discussion_action,
)
from copilot_review import (
    copilot_quota_issue,
    copilot_review_error_count,
    copilot_review_in_flight,
    copilot_review_status,
    dependency_bot_has_completed_review,
    is_copilot_reviewer,
    refresh_copilot_review_cycle,
)
from dashboard_contracts import (
    CONFLICT_CLEARED_REVISION,
    CopilotReviewCycle,
    CopilotReviewCycleUpdate,
    DashboardFacts,
    DashboardRoute,
    EvaluationDiagnostics,
    DraftReviewIntent,
    EvaluationDraft,
    EvaluationFailure,
    EvaluationResult,
    EvaluationSuccess,
    StoredDashboardResult,
)
from dashboard_override import (
    DashboardOverrideInput,
    append_command_ack_reply,
    dashboard_override_facts,
)
from dashboard_status import (
    stale_close_recorded,
    status_author_nudge_episode_id,
)
from discussion_lifecycle import (
    DiscussionInput,
    DiscussionLifecycleOutcome,
    LifecycleMode,
    PreparedDiscussions,
    latest_completed_inline_reply_at,
    prepare_author_handoff_reply_threads,
    prepare_discussions,
    prepare_reviewer_handoff_feedback,
    resolve_discussions,
)
from github_cli import GhQuotaError, TransientGhError
from pre_handoff_review import automatic_review_reported, authorized_review_commands
from pull_request_author import effective_author
from pull_request_source import (
    Actor,
    IssueComment,
    PullRequestSource,
    fetch_pull_request_source,
)
from pull_request_activity import (
    ActivityInput,
    PullRequestActivity,
    build_activity_timeline,
)
from reviewer_state import (
    PreparedReviewers,
    ReviewerDiscussionInput,
    ReviewerInput,
    prepare_reviewers,
    resolve_reviewers,
)
from routing_decision import (
    RoutingInput,
    author_handoff_active,
    resolve_routing,
    reviewer_handoff_active,
)
from routing_snapshot import build_routing_snapshot
from utils import (
    format_ts,
    is_unattended_author_login,
    normalize_author_identity,
    parse_ts,
    utc_now,
)


_MAINTENANCE_APP_IDENTITIES = {"dependabot", "otelbot", "renovate"}


def _is_maintenance_bot_author(login: str) -> bool:
    normalized_login = (login or "").strip().casefold()
    identity = normalize_author_identity(normalized_login)
    return identity == "opentelemetrybot" or (
        identity in _MAINTENANCE_APP_IDENTITIES
        and (
            normalized_login.startswith("app/")
            or normalized_login.endswith("[bot]")
        )
    )


def _author_can_act(api_author: Actor, effective_author: str) -> bool:
    if is_unattended_author_login(effective_author):
        return False
    return (
        not api_author.is_bot
        or normalize_author_identity(api_author.login)
        != normalize_author_identity(effective_author)
    )


@dataclass(frozen=True)
class PullRequestEvaluationConfig:
    repo: str
    owner: str
    repo_name: str
    approver_logins: frozenset[str]
    classifier_model: str
    required_approvals: int
    non_blocking_check_patterns: tuple[str, ...] = ()
    require_clean_copilot_review_branches: frozenset[str] = frozenset()
    copilot_review_fallback_available: bool = False
    copilot_review_cycle: CopilotReviewCycle | None = None
    pre_handoff_review_branches: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PullRequestEvaluationInput:
    pr_number: int
    previous_result: StoredDashboardResult | None = None
    draft_conflict_clearances: Mapping[str, str] = field(default_factory=dict)
    already_handed_to_reviewers: bool = False
    automatic_review_started_at: str = ""
    dispatched_review_commands: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.pr_number <= 0:
            raise ValueError("pull request number must be positive")
        object.__setattr__(
            self, "draft_conflict_clearances",
            MappingProxyType(dict(self.draft_conflict_clearances)),
        )


def _compute_facts(
    source: PullRequestSource,
    author: str,
    activity: PullRequestActivity,
    prepared_reviewers: PreparedReviewers,
    approver_logins: frozenset[str],
    previous_facts: DashboardFacts,
    fallback_available: bool = False,
    cycle: CopilotReviewCycle | None = None,
) -> DashboardFacts:
    pr = source.pull_request
    snapshot = build_routing_snapshot(source)
    checks = snapshot.checks
    failing = [
        check
        for check in checks or ()
        if check.bucket in ("fail", "cancel", "action_required")
    ]
    pending = [
        check
        for check in checks or ()
        if check.bucket == "pending"
    ]
    maintainer_action_required = [
        check
        for check in checks or ()
        if check.bucket == "maintainer_action_required"
    ]
    failing_timestamps = [parse_ts(check.completed_at) for check in failing]
    failing_timestamps = [ts for ts in failing_timestamps if ts is not None]
    created_ts = parse_ts(pr.created_at)
    last_activity_ts = max(
        [
            ts
            for ts in (
                activity.latest_participant_activity_at,
                created_ts,
            )
            if ts is not None
        ],
        default=None,
    )
    api_author = pr.author.login
    head_sha = snapshot.head_sha
    copilot_review_exists, copilot_review_stale = copilot_review_status(
        source.reviews,
        head_sha,
    )
    observed_cycle = cycle
    cycle = refresh_copilot_review_cycle(
        cycle, source.reviews, head_sha, utc_now(),
        fallback_available=fallback_available,
    )
    author_can_act = _author_can_act(pr.author, author)
    override = dashboard_override_facts(
        DashboardOverrideInput(source.issue_comments),
        author,
        set(approver_logins),
        head_sha,
        previous_facts,
        author_can_act=author_can_act,
    )
    non_blocking_check_failures = tuple(sorted(
        {
            check.name
            for check in source.non_blocking_failures
            if check.name
        },
        key=lambda name: (name.casefold(), name),
    ))
    conflicts = pr.conflicts
    if (
        conflicts == "unknown"
        and previous_facts.conflicts == "yes"
        and head_sha
        and head_sha == previous_facts.head_sha
        and pr.base_branch
        and pr.base_branch == previous_facts.conflict_base_branch
    ):
        conflicts = "yes"
    return DashboardFacts(
        author=author,
        assignees=prepared_reviewers.assignee_logins,
        head_sha=head_sha,
        routing_input_fingerprint=snapshot.routing_input_fingerprint,
        copilot_request_fingerprint=snapshot.copilot_request_fingerprint,
        dashboard_override_command_id=override.command_id,
        dashboard_override_command_user=override.command_user,
        handoff=override.handoff,
        dashboard_top_level_feedback_cutoff=override.top_level_feedback_cutoff,
        dashboard_command_replies=override.command_replies,
        copilot_review_requested=any(
            is_copilot_reviewer(request)
            for request in snapshot.review_requests
        ),
        copilot_review_quota_exhausted=copilot_quota_issue(source.reviews, head_sha),
        copilot_review_fallback_available=fallback_available,
        copilot_review_request_in_flight=copilot_review_in_flight(cycle),
        copilot_review_request_limit_reason=(
            cycle.limit_reason if cycle is not None and cycle.head_sha == head_sha else ""
        ),
        copilot_review_cycle_update=(
            CopilotReviewCycleUpdate(observed_cycle, cycle)
            if observed_cycle is not None else None
        ),
        copilot_review_error_count=copilot_review_error_count(source.reviews, head_sha),
        copilot_review_exists=copilot_review_exists,
        copilot_review_stale=copilot_review_stale,
        copilot_review_needed=copilot_review_stale,
        is_maintenance_bot=_is_maintenance_bot_author(api_author),
        author_can_act=author_can_act,
        is_draft=pr.is_draft,
        approval_count=prepared_reviewers.approval_count,
        conflicts=conflicts,
        conflict_base_branch=pr.base_branch if conflicts == "yes" else "",
        created_at=format_ts(created_ts),
        last_activity_at=format_ts(last_activity_ts),
        last_author_activity_at=format_ts(
            activity.latest_author_activity_at
        ),
        last_approver_activity_at=format_ts(
            activity.latest_approver_activity_at
        ),
        last_new_activity_at=format_ts(
            max(
                (
                    ts
                    for ts in (
                        activity.latest_new_participant_activity_at,
                        created_ts,
                    )
                    if ts is not None
                ),
                default=None,
            )
        ),
        ci_failing_count=len(failing) if checks is not None else None,
        ci_failing_since=(
            format_ts(min(failing_timestamps))
            if failing_timestamps
            else None
        ),
        ci_maintainer_action_required_count=(
            len(maintainer_action_required)
            if checks is not None
            else None
        ),
        ci_pending_count=len(pending) if checks is not None else None,
        non_blocking_check_failures=non_blocking_check_failures,
    )


def _author_action_discussion_urls(
    discussions: list[dict[str, Any]],
    pending_actions: dict[str, dict[str, Any]],
) -> tuple[str, ...]:
    by_id = {
        discussion["discussion_id"]: discussion for discussion in discussions
    }
    urls: list[str] = []
    for discussion_id, entry in pending_actions.items():
        action = normalize_discussion_action(entry.get("action") or "")
        if action is not DiscussionAction.AUTHOR:
            continue
        discussion = by_id.get(discussion_id)
        url = (discussion or {}).get("discussion_url") or ""
        if url and url not in urls:
            urls.append(url)
    return tuple(urls)


def _assign_author_nudge_episode(
    facts: DashboardFacts,
    route: DashboardRoute,
    previous_result: StoredDashboardResult | None,
    issue_comments: tuple[IssueComment, ...],
) -> DashboardFacts:
    if route is not DashboardRoute.AUTHOR:
        return facts.with_changes(author_nudge_episode_id=None)
    previous_facts = (
        previous_result.facts
        if previous_result is not None
        else DashboardFacts()
    )
    previous_episode_id = (
        previous_facts.author_nudge_episode_id
        if (
            previous_result is not None
            and previous_result.route is DashboardRoute.AUTHOR
        )
        else ""
    )
    recovered_episode_id = (
        status_author_nudge_episode_id(issue_comments)
        if previous_result is None
        else ""
    )
    # A PR the dashboard closed as stale and then reopened starts a new
    # episode, so it gets a fresh reminder and a fresh clock before any
    # further closure. This applies to the cached episode too, which survives
    # when the PR is reopened before a refresh observes the closed state.
    episode_id = previous_episode_id or recovered_episode_id
    if episode_id and stale_close_recorded(issue_comments, episode_id):
        episode_id = ""
    return facts.with_changes(
        author_nudge_episode_id=str(episode_id or uuid.uuid4().hex)
    )


def _failure_result(
    number: int,
    route: DashboardRoute,
    error: Exception,
) -> EvaluationFailure:
    return EvaluationFailure(
        pr_number=number,
        route=route,
        error=repr(error),
    )


def _evaluation_diagnostics(
    lifecycle: DiscussionLifecycleOutcome,
    feedback_classifications: tuple[ClassificationResult, ...],
) -> EvaluationDiagnostics:
    return EvaluationDiagnostics(
        reviewer_feedback_classifications=feedback_classifications,
        review_threads=lifecycle.prepared.review_threads,
        top_level_items=lifecycle.prepared.top_level_items,
        top_level_author_comment_items=(
            lifecycle.prepared.top_level_author_comment_items
        ),
        review_thread_classifications=(
            lifecycle.classifications.review_threads
        ),
        top_level_classifications=lifecycle.classifications.top_level_items,
        top_level_author_comment_classifications=(
            lifecycle.classifications.top_level_author_comments
        ),
    )


async def _classify_discussions(
    number: int,
    prepared: PreparedDiscussions,
    classifier_model: str,
    previous_top_level_history: Mapping[str, Any],
    classification_service: ClassificationOperation,
    *,
    preserve_cache: bool,
) -> DiscussionLifecycleOutcome:
    classifications = await classification_service.classify(
        ClassificationExecutionRequest(
            pr_number=number,
            model=classifier_model,
            review_threads=tuple(
                ClassificationDiscussion.from_record(discussion)
                for discussion in prepared.review_threads
            ),
            top_level_items=tuple(
                ClassificationDiscussion.from_record(discussion)
                for discussion in prepared.top_level_items
            ),
            top_level_author_comments=tuple(
                ClassificationDiscussion.from_record(discussion)
                for discussion in prepared.top_level_author_comment_items
            ),
            preserve_cache=preserve_cache,
        )
    )
    return resolve_discussions(
        prepared,
        classifications,
        previous_top_level_history,
    )


def _handoff_feedback_routes_to_author(
    feedback_classifications: tuple[ClassificationResult, ...],
) -> bool:
    if not feedback_classifications:
        return False
    if any(classification.failed for classification in feedback_classifications):
        return False
    return any(
        isinstance(classification.decision, ActionDecision)
        and classification.decision.action is DiscussionAction.AUTHOR
        for classification in feedback_classifications
    )


async def evaluate_pull_request(
    config: PullRequestEvaluationConfig,
    source: PullRequestEvaluationInput,
    classification_service: ClassificationOperation,
) -> EvaluationResult | None:
    """Fetch and evaluate one pull request without mutating dashboard state."""
    number = source.pr_number
    previous_result = source.previous_result
    previous_facts = (
        previous_result.facts
        if previous_result is not None
        else DashboardFacts()
    )
    previous_top_level_history = (
        previous_result.top_level_history
        if previous_result is not None
        else {
            feedback_id: {CONFLICT_CLEARED_REVISION: revision}
            for feedback_id, revision in source.draft_conflict_clearances.items()
        }
    )
    try:
        pr_source = fetch_pull_request_source(
            config.repo,
            config.owner,
            config.repo_name,
            number,
            config.non_blocking_check_patterns,
            include_draft_comments=bool(config.pre_handoff_review_branches),
        )
        pr = pr_source.pull_request
        if pr.state != "OPEN":
            return None
        manual_review_commands = (
            tuple(
                command for command in authorized_review_commands(
                    pr_source.issue_comments, config.approver_logins,
                )
                if command not in source.dispatched_review_commands
            )
            if config.pre_handoff_review_branches
            else ()
        )
        if pr.is_draft:
            return EvaluationDraft(
                pr_number=number,
                pr_title=pr.title,
                pr_url=pr.url,
                review_intent=DraftReviewIntent(
                    pr.head_sha, build_routing_snapshot(pr_source).routing_input_fingerprint, manual_review_commands,
                ) if manual_review_commands else None,
            )
        author = effective_author(pr, pr_source.commits)
        activity = build_activity_timeline(
            ActivityInput(pr_source, author, config.approver_logins)
        )
        prepared_reviewers = prepare_reviewers(
            ReviewerInput(
                activity.events,
                pr_source.review_requests,
                pr.assignees,
                author,
            )
        )
        facts = _compute_facts(
            pr_source,
            author,
            activity,
            prepared_reviewers,
            config.approver_logins,
            previous_facts,
            config.copilot_review_fallback_available,
            config.copilot_review_cycle,
        )
        discussion_input = DiscussionInput(
            pr_source.review_threads,
            activity.events,
            author,
            config.approver_logins,
            facts.conflicts,
        )
        prepared_discussions = prepare_discussions(
            discussion_input,
            top_level_feedback_cutoff=facts.dashboard_top_level_feedback_cutoff,
            previous_history=previous_top_level_history,
        )
        feedback_classifications: tuple[ClassificationResult, ...] = ()
        if reviewer_handoff_active(facts):
            # Old discussions cannot block a break-glass handoff. Only newer
            # human feedback is classified to decide whether the reviewer has
            # handed the pull request back to its author.
            handoff_feedback = prepare_reviewer_handoff_feedback(
                discussion_input,
                facts.handoff.since,
                author,
                previous_history=previous_top_level_history,
            )
            has_handoff_feedback = bool(
                handoff_feedback.review_threads
                or handoff_feedback.top_level_items
            )
            feedback_classifications = (
                await classification_service.classify_reviewer_feedback(
                    ReviewerFeedbackClassificationRequest(
                        pr_number=number,
                        model=config.classifier_model,
                        discussions=tuple(
                            ClassificationDiscussion.from_record(discussion)
                            for discussion in (
                                *handoff_feedback.review_threads,
                                *handoff_feedback.top_level_items,
                            )
                        ),
                    )
                )
                if has_handoff_feedback
                else ()
            )
            if _handoff_feedback_routes_to_author(feedback_classifications):
                facts = facts.with_changes(handoff=facts.handoff.release())

        handoff_since = (
            parse_ts(facts.handoff.since) if author_handoff_active(facts) else None
        )
        release_threads = (
            prepare_author_handoff_reply_threads(discussion_input, handoff_since)
            if handoff_since is not None
            else ()
        )
        if reviewer_handoff_active(facts):
            lifecycle = resolve_discussions(
                prepared_discussions,
                None,
                previous_top_level_history,
                mode=LifecycleMode.REVIEWER_HANDOFF,
            )
        else:
            lifecycle = await _classify_discussions(
                number,
                prepared_discussions,
                config.classifier_model,
                previous_top_level_history,
                classification_service,
                preserve_cache=bool(release_threads),
            )
        diagnostics = _evaluation_diagnostics(lifecycle, feedback_classifications)
        if lifecycle.failed_classifications:
            return EvaluationFailure(
                pr_number=number,
                pr_title=pr.title,
                pr_url=pr.url,
                facts=facts,
                diagnostics=diagnostics,
                route=DashboardRoute.UNKNOWN,
                error=(
                    f"{len(lifecycle.failed_classifications)} "
                    "discussion classification(s) failed"
                ),
            )
        if handoff_since is not None:
            reply_at = lifecycle.latest_completed_author_reply_at
            if release_threads and (reply_at is None or reply_at <= handoff_since):
                # Resolved threads can release a handoff but cannot block routing.
                extra = await classification_service.classify(
                    ClassificationExecutionRequest(
                        pr_number=number,
                        model=config.classifier_model,
                        review_threads=tuple(
                            ClassificationDiscussion.from_record(thread)
                            for thread in release_threads
                        ),
                        preserve_cache=True,
                    )
                )
                diagnostics = replace(
                    diagnostics,
                    review_threads=diagnostics.review_threads + release_threads,
                    review_thread_classifications=(
                        diagnostics.review_thread_classifications + extra.review_threads
                    ),
                )
                reply_at = latest_completed_inline_reply_at(extra.review_threads)
            if reply_at is not None and reply_at > handoff_since:
                facts = facts.with_changes(handoff=facts.handoff.release())
        pending_actions = lifecycle.pending_actions
        review_threads = list(prepared_discussions.review_threads)
        top_level_items = list(prepared_discussions.top_level_items)
        if manual_review_commands:
            facts = facts.with_changes(manual_review_commands=manual_review_commands)
        routing_outcome = resolve_routing(
            RoutingInput(
                facts=facts,
                pending_actions=pending_actions,
                previous_route=(
                    previous_result.route
                    if previous_result is not None
                    else None
                ),
                previous_facts=previous_facts,
                required_approvals=config.required_approvals,
                require_clean_copilot_review=(
                    pr.base_branch
                    in config.require_clean_copilot_review_branches
                    and not dependency_bot_has_completed_review(
                        pr.author.login, facts.copilot_review_exists,
                    )
                ),
                pending_human_reviewer_logins=(
                    prepared_reviewers.pending_human_reviewer_logins
                ),
                pending_review_requested_at={
                    request.login: request.requested_at
                    for request in pr_source.review_requests
                    if request.login in prepared_reviewers.pending_human_reviewer_logins
                },
                pre_handoff_review_enabled=(
                    pr.base_branch in config.pre_handoff_review_branches
                    and not source.already_handed_to_reviewers
                    and source.automatic_review_started_at != "failed"
                    and not automatic_review_reported(pr_source)
                    and (
                        bool(source.automatic_review_started_at)
                        or not any(
                            review.submitted_at and not review.actor.is_bot
                            and review.actor.login.lower() != author.lower()
                            for review in pr_source.reviews
                        )
                    )
                ),
                automatic_review_started_at=source.automatic_review_started_at,
            )
        )
        route = routing_outcome.route
        facts = routing_outcome.facts
        facts = _assign_author_nudge_episode(
            facts,
            route,
            previous_result,
            pr_source.issue_comments,
        )
        facts = append_command_ack_reply(
            DashboardOverrideInput(pr_source.issue_comments),
            facts,
            route,
        )
        facts = facts.with_changes(
            author_action_review_thread_urls=(
                _author_action_discussion_urls(
                    review_threads,
                    pending_actions,
                )
            ),
            author_action_top_level_feedback_urls=(
                _author_action_discussion_urls(top_level_items, pending_actions)
            ),
            reviewers=resolve_reviewers(
                prepared_reviewers,
                ReviewerDiscussionInput(
                    tuple(review_threads),
                    tuple(top_level_items),
                    pending_actions,
                ),
            ),
        )
        return EvaluationSuccess(
            pr_number=number,
            pr_title=pr.title,
            pr_url=pr.url,
            facts=facts,
            diagnostics=diagnostics,
            pending_actions=pending_actions,
            top_level_history=lifecycle.top_level_history,
            route=route,
        )
    except GhQuotaError as error:
        if os.environ.get("PR_DASHBOARD_QUOTA_RECOVERY") == "true":
            raise
        return _failure_result(number, DashboardRoute.UNKNOWN, error)
    except TransientGhError as error:
        return _failure_result(
            number,
            DashboardRoute.TRANSIENT_FAILURE,
            error,
        )
    except Exception as error:
        print(
            f"  warning: PR #{number} failed to build result:",
            file=sys.stderr,
        )
        traceback.print_exc()
        return _failure_result(number, DashboardRoute.UNKNOWN, error)
