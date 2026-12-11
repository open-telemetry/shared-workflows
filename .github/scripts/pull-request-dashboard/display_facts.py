"""Collect read-only dashboard facts without evaluating routes or model output."""

from __future__ import annotations

from dashboard_contracts import DashboardFacts
from discussion_lifecycle import DiscussionInput, prepare_discussions
from pull_request_activity import ActivityInput, build_activity_timeline
from pull_request_source import PullRequestSource
from reviewer_state import (
    ReviewerDiscussionInput,
    ReviewerInput,
    prepare_reviewers,
    resolve_reviewers,
)
from utils import is_copilot_reviewer_login


def display_facts(
    source: PullRequestSource,
    author: str,
    approver_logins: frozenset[str],
) -> DashboardFacts:
    pr = source.pull_request
    activity = build_activity_timeline(ActivityInput(source, author, approver_logins))
    prepared = prepare_reviewers(ReviewerInput(
        activity.events, source.review_requests, pr.assignees, author,
    ))
    discussions = prepare_discussions(DiscussionInput(
        source.review_threads, activity.events, author, approver_logins, pr.conflicts,
    ))
    # Unresolved threads are observable; top-level author actions need a routed
    # classification and cannot be inferred by this read-only collector.
    reviewers = resolve_reviewers(prepared, ReviewerDiscussionInput(
        discussions.review_threads,
        (),
        {
            thread["discussion_id"]: {"action": "reviewer"}
            for thread in discussions.review_threads
        },
    ))
    copilot_requested = any(
        is_copilot_reviewer_login(request.login)
        for request in source.review_requests
    )
    checks = source.checks
    return DashboardFacts(
        author=author,
        head_sha=pr.head_sha,
        is_draft=pr.is_draft,
        reviewers=reviewers,
        copilot_review_requested=copilot_requested,
        copilot_review_outstanding=copilot_requested,
        conflicts=pr.conflicts if pr.state == "OPEN" else "unknown",
        ci_failing_count=(
            sum(check.bucket in ("fail", "cancel", "action_required") for check in checks)
            if checks is not None else None
        ),
        ci_pending_count=(
            sum(check.bucket == "pending" for check in checks)
            if checks is not None else None
        ),
        ci_maintainer_action_required_count=(
            sum(check.bucket == "maintainer_action_required" for check in checks)
            if checks is not None else None
        ),
    )
