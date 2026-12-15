from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from classification_policy import (
    ActionDecision,
    ClassificationFailure,
    ClassificationResult,
    DiscussionAction,
    DiscussionClassifications,
    classification_result_to_record,
)
from pull_request_activity import (
    reviewer_actor_login,
    role_for,
)
from pull_request_source import ReviewThread, ReviewThreadComment
from utils import parse_ts


POSITIVE_ACK_REACTIONS = {"THUMBS_UP", "HOORAY", "HEART", "ROCKET"}
_HUMAN_REVIEWER_ROLES = frozenset({"approver", "outsider"})
_MIN_TIMESTAMP = datetime.min.replace(tzinfo=timezone.utc)


class LifecycleMode(Enum):
    CLASSIFY = "classify"
    REVIEWER_HANDOFF = "reviewer-handoff"


@dataclass(frozen=True)
class DiscussionInput:
    review_threads: tuple[ReviewThread, ...]
    author: str
    reviewers: frozenset[str]
    conflicts: str


@dataclass(frozen=True)
class PreparedDiscussions:
    review_threads: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class DiscussionLifecycleOutcome:
    prepared: PreparedDiscussions
    classifications: DiscussionClassifications
    pending_actions: dict[str, dict[str, Any]]
    failed_classifications: tuple[ClassificationFailure, ...]
    mode: LifecycleMode
    latest_completed_author_reply_at: datetime | None = None

    def dashboard_fields(self) -> dict[str, Any]:
        fields = {
            "review_threads": list(self.prepared.review_threads),
            "review_thread_classifications": list(
                map(
                    classification_result_to_record,
                    self.classifications.review_threads,
                )
            ),
        }
        if not self.failed_classifications:
            fields["pending_actions"] = self.pending_actions
        return fields


def _discussion_comment(
    timestamp: str,
    actor: str,
    author: str,
    reviewers: set[str],
    body: str,
    positive_reactors: set[str] | None = None,
    activity_timestamp: str = "",
) -> dict[str, Any]:
    comment = {
        "timestamp": timestamp,
        "actor": actor,
        "actor_role": role_for(actor, author, reviewers),
        "body": body,
        "positive_reactors": sorted(positive_reactors or set()),
    }
    if activity_timestamp and activity_timestamp != timestamp:
        comment["activity_timestamp"] = activity_timestamp
    return comment


def _add_discussion_facts(
    discussion: dict[str, Any],
    comments: list[dict[str, Any]],
    conflicts: str,
    *,
    latest_comment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    latest = latest_comment if latest_comment is not None else comments[-1]
    discussion["discussion_facts"] = {
        "latest_comment_role": latest.get("actor_role"),
        "current_conflicts": conflicts,
    }
    return discussion


def _latest_activity_comment(
    comments: list[dict[str, Any]],
) -> dict[str, Any]:
    return max(
        enumerate(comments),
        key=lambda item: (
            (
                parse_ts(
                    item[1].get("activity_timestamp")
                    or item[1].get("timestamp")
                    or ""
                )
                or _MIN_TIMESTAMP
            ),
            parse_ts(item[1].get("timestamp") or "") or _MIN_TIMESTAMP,
            item[0],
        ),
    )[1]


def _positive_reaction_logins(
    comment: ReviewThreadComment,
) -> set[str]:
    logins: set[str] = set()
    for group in comment.reaction_groups:
        if group.content not in POSITIVE_ACK_REACTIONS:
            continue
        for user_login in group.user_logins:
            login = user_login.lower()
            if login:
                logins.add(login)
    return logins


def _group_review_threads(
    source: DiscussionInput,
    *,
    author_handoff_cutoff: datetime | None = None,
) -> list[dict[str, Any]]:
    discussions: list[dict[str, Any]] = []
    reviewers = set(source.reviewers)
    resolved_only = author_handoff_cutoff is not None
    for index, discussion in enumerate(source.review_threads, start=1):
        if discussion.is_outdated or discussion.is_resolved != resolved_only:
            continue
        raw_comments = discussion.comments
        ordered = sorted(raw_comments, key=lambda comment: comment.created_at)
        root_comment = ordered[0] if ordered else None
        comments = [
            _discussion_comment(
                comment.created_at,
                reviewer_actor_login(comment.actor),
                source.author,
                reviewers,
                comment.body,
                _positive_reaction_logins(comment),
                comment.effective_content_timestamp,
            )
            for comment in ordered
        ]
        comments = [comment for comment in comments if comment["timestamp"]]
        if not comments or all(
            comment["actor_role"] == "author" for comment in comments
        ):
            continue
        if author_handoff_cutoff is not None and not any(
            comment["actor_role"] == "author"
            and (
                parse_ts(comment.get("activity_timestamp") or comment["timestamp"])
                or _MIN_TIMESTAMP
            ) > author_handoff_cutoff
            for comment in comments
        ):
            continue
        latest_activity_comment = _latest_activity_comment(comments)
        discussions.append(
            _add_discussion_facts(
                {
                    "discussion_id": (
                        discussion.node_id or f"review-discussion-{index}"
                    ),
                    "discussion_kind": "review-comment-thread",
                    "path": discussion.path or None,
                    "line": discussion.line,
                    "resolved": discussion.is_resolved,
                    "discussion_url": (
                        root_comment.url if root_comment is not None else ""
                    ),
                    "requester": latest_activity_comment.get("actor") or "",
                    "pr_author": source.author,
                    "comments": comments,
                },
                comments,
                source.conflicts,
                latest_comment=latest_activity_comment,
            )
        )
    discussions.sort(key=lambda thread: thread["comments"][-1]["timestamp"])
    return discussions


def prepare_discussions(source: DiscussionInput) -> PreparedDiscussions:
    return PreparedDiscussions(tuple(_group_review_threads(source)))


def prepare_author_handoff_reply_threads(
    source: DiscussionInput, since: datetime
) -> tuple[dict[str, Any], ...]:
    return tuple(_group_review_threads(source, author_handoff_cutoff=since))


def _filter_handoff_feedback(
    discussion: dict[str, Any],
    pr_author: str,
    after_cutoff: Callable[[str], bool],
) -> dict[str, Any] | None:
    comments = [
        comment
        for comment in (discussion.get("comments") or [])
        if (
            comment.get("actor_role") in _HUMAN_REVIEWER_ROLES
            and comment.get("actor") != pr_author
            and after_cutoff(
                comment.get("activity_timestamp")
                or comment.get("timestamp")
                or ""
            )
        )
    ]
    if not comments:
        return None
    latest_activity_comment = _latest_activity_comment(comments)
    filtered = {**discussion, "comments": comments}
    filtered["requester"] = latest_activity_comment.get("actor") or ""
    filtered["pr_author"] = pr_author
    return _add_discussion_facts(
        filtered,
        comments,
        (discussion.get("discussion_facts") or {}).get("current_conflicts")
        or "unknown",
        latest_comment=latest_activity_comment,
    )


def reviewer_handoff_feedback(
    prepared: PreparedDiscussions,
    override_since: str,
    pr_author: str,
) -> PreparedDiscussions:
    """Select human reviewer feedback changed after a reviewer handoff command."""
    cutoff = parse_ts(override_since)
    if cutoff is None:
        return PreparedDiscussions(())

    def after_cutoff(timestamp: str) -> bool:
        parsed = parse_ts(timestamp)
        return parsed is not None and parsed > cutoff

    review_threads = [
        filtered
        for thread in prepared.review_threads
        if (
            filtered := _filter_handoff_feedback(thread, pr_author, after_cutoff)
        )
        is not None
    ]
    return PreparedDiscussions(tuple(review_threads))


def _discussions_by_id(
    discussions: tuple[dict[str, Any], ...],
) -> dict[str, dict[str, Any]]:
    return {discussion["discussion_id"]: discussion for discussion in discussions}


def _review_thread_pending_actions(
    review_threads: tuple[dict[str, Any], ...],
    classifications: tuple[ClassificationResult, ...],
) -> dict[str, dict[str, Any]]:
    by_id = _discussions_by_id(review_threads)
    pending_actions: dict[str, dict[str, Any]] = {}
    for classification in classifications:
        decision = classification.decision
        if not isinstance(decision, ActionDecision):
            raise TypeError(
                "review-thread classification "
                f"{classification.identity.discussion_id!r} "
                f"({classification.identity.kind.value}) requires "
                f"ActionDecision, got {type(decision).__name__}"
            )
        discussion_id = classification.identity.discussion_id
        discussion = by_id.get(discussion_id)
        action = decision.action
        comments = (discussion or {}).get("comments") or []
        if action in (DiscussionAction.AUTHOR, DiscussionAction.REVIEWER) and comments:
            entry = {
                "action": action.value,
                "since": (
                    classification.since
                    or comments[-1].get("timestamp")
                    or ""
                ),
            }
            if classification.ignored_last_comment:
                entry["ignored_last_comment"] = True
            if classification.ignored_comment_index is not None:
                entry["ignored_comment_index"] = (
                    classification.ignored_comment_index
                )
            pending_actions[discussion_id] = entry
    return pending_actions


def latest_completed_inline_reply_at(
    classifications: tuple[ClassificationResult, ...],
) -> datetime | None:
    return max(
        (
            reply_at
            for classification in classifications
            if not classification.failed
            and not classification.deferred
            and isinstance(classification.decision, ActionDecision)
            and classification.decision.action is DiscussionAction.REVIEWER
            and (reply_at := parse_ts(classification.since)) is not None
        ),
        default=None,
    )


def resolve_discussions(
    prepared: PreparedDiscussions,
    classifications: DiscussionClassifications | None,
    *,
    mode: LifecycleMode = LifecycleMode.CLASSIFY,
) -> DiscussionLifecycleOutcome:
    if mode is LifecycleMode.REVIEWER_HANDOFF:
        if classifications is not None:
            raise ValueError("reviewer handoff must not include classifications")
        return DiscussionLifecycleOutcome(
            prepared,
            DiscussionClassifications.empty(),
            {},
            (),
            mode,
        )
    if classifications is None:
        raise ValueError("classified lifecycle requires classifications")

    failed_classifications = tuple(
        classification
        for classification in classifications.review_threads
        if isinstance(classification, ClassificationFailure)
    )
    if failed_classifications:
        return DiscussionLifecycleOutcome(
            prepared,
            classifications,
            {},
            failed_classifications,
            mode,
        )

    review_thread_pending_actions = _review_thread_pending_actions(
        prepared.review_threads,
        classifications.review_threads,
    )
    return DiscussionLifecycleOutcome(
        prepared,
        classifications,
        review_thread_pending_actions,
        (),
        mode,
        latest_completed_author_reply_at=latest_completed_inline_reply_at(
            classifications.review_threads
        ),
    )
