"""Typed in-memory contracts for pull request dashboard results and state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from classification_policy import ClassificationResult


CONFLICT_CLEARED_REVISION = "conflict_cleared_revision"


class DashboardRoute(str, Enum):
    MAINTAINER = "maintainer"
    APPROVER = "approver"
    AUTHOR = "author"
    TRANSIENT_FAILURE = "transient-failure"
    UNKNOWN = "unknown"

    @property
    def is_failure(self) -> bool:
        return self in (
            DashboardRoute.TRANSIENT_FAILURE,
            DashboardRoute.UNKNOWN,
        )


@dataclass(frozen=True)
class DashboardCommandReply:
    comment_id: int
    kind: str
    user: str = ""
    subcommand: str = ""
    head_sha: str = ""
    route: DashboardRoute | None = None
    held_gates: str = ""
    since: str = ""
    top_level_feedback_cutoff: str = ""
    persistent_handoff: bool = False

    def __post_init__(self) -> None:
        if self.comment_id <= 0:
            raise ValueError("dashboard command reply comment_id must be positive")
        if self.kind not in (
            "routed",
            "cleared_by_feedback",
            "unauthorized",
            "author_unavailable",
            "unknown_command",
        ):
            raise ValueError(f"unknown dashboard command reply kind: {self.kind!r}")
        if self.kind == "routed" and self.route is None:
            raise ValueError("routed dashboard command replies require a route")
        if (
            self.kind == "routed"
            and self.route is not None
            and self.route.is_failure
        ):
            raise ValueError(
                "routed dashboard command replies require a successful route"
            )
        if self.kind != "routed" and self.route is not None:
            raise ValueError("only routed dashboard command replies may include a route")
        if self.kind != "routed" and self.persistent_handoff:
            raise ValueError("only routed replies may persist a reviewer handoff")
        if self.persistent_handoff and self.route is DashboardRoute.AUTHOR:
            raise ValueError(
                "persistent reviewer handoff replies require a reviewer route"
            )


@dataclass(frozen=True)
class ReviewerSummary:
    login: str
    approved: bool = False
    approved_non_team: bool = False
    pending_review: bool = False
    changes_requested: bool = False
    open_thread: bool = False
    unresolved_thread: bool = False
    top_level_feedback: bool = False


CopilotReviewRequester = Literal["app", "fallback"]
CopilotReviewPhase = Literal["ready", "sending", "accepted", "unknown", "complete", "limited"]
CopilotReviewLimit = Literal["", "quota", "errors", "requests", "timeout"]


@dataclass(frozen=True)
class CopilotReviewCycle:
    head_sha: str
    requester: CopilotReviewRequester = "app"
    phase: CopilotReviewPhase = "ready"
    request_count: int = 0
    dispatch_id: str = ""
    started_at: str = ""
    reserved_at: str = ""
    sent_at: str = ""
    baseline_review_ids: tuple[int, ...] = ()
    limit_reason: CopilotReviewLimit = ""


@dataclass(frozen=True)
class CopilotReviewCycleUpdate:
    before: CopilotReviewCycle | None
    after: CopilotReviewCycle | None


class HandoffTarget(str, Enum):
    AUTHOR = "author"
    REVIEWERS = "reviewers"


@dataclass(frozen=True)
class RoutingHandoff:
    command_id: int = 0
    head_sha: str = ""
    since: str = ""
    target: HandoffTarget = HandoffTarget.REVIEWERS
    released: bool = False
    persistent: bool = False

    def matches(self, other: RoutingHandoff) -> bool:
        return bool(self.head_sha) and (
            self.command_id, self.head_sha, self.target
        ) == (other.command_id, other.head_sha, other.target)

    def release(self) -> RoutingHandoff:
        return replace(self, released=True)

    def active_on(self, head_sha: str) -> bool:
        return bool(self.head_sha and head_sha) and not self.released and (
            self.persistent or self.head_sha == head_sha
        )


@dataclass(frozen=True)
class DashboardFacts:
    author: str = ""
    assignees: tuple[str, ...] = ()
    head_sha: str = ""
    routing_input_fingerprint: str = ""
    copilot_request_fingerprint: str = ""
    dashboard_override_command_id: int = 0
    dashboard_override_command_user: str = ""
    handoff: RoutingHandoff = field(default_factory=RoutingHandoff)
    dashboard_top_level_feedback_cutoff: str = ""
    dashboard_command_replies: tuple[DashboardCommandReply, ...] = ()
    copilot_review_requested: bool = False
    copilot_review_quota_exhausted: bool = False
    copilot_review_fallback_available: bool = False
    copilot_review_request_in_flight: bool = False
    copilot_review_request_limit_reason: CopilotReviewLimit = ""
    copilot_review_cycle_update: CopilotReviewCycleUpdate | None = None
    copilot_review_error_count: int = 0
    copilot_review_exists: bool = False
    copilot_review_stale: bool = False
    copilot_review_needed: bool = False
    is_maintenance_bot: bool = False
    author_can_act: bool = True
    is_draft: bool = False
    approval_count: int = 0
    conflicts: str = "unknown"
    conflict_base_branch: str = ""
    created_at: str = ""
    last_activity_at: str = ""
    last_author_activity_at: str = ""
    last_approver_activity_at: str = ""
    last_new_activity_at: str = ""
    ci_failing_count: int | None = None
    ci_failing_since: str | None = None
    ci_maintainer_action_required_count: int | None = None
    ci_pending_count: int | None = None
    non_blocking_check_failures: tuple[str, ...] = ()
    copilot_review_outstanding: bool = False
    copilot_review_unreported: bool = False
    copilot_review_request_needed: bool = False
    required_checks_settled: bool = False
    route_held_since: str | None = None
    route_hold_expired: bool = False
    route_held_for_gates: bool = False
    pre_handoff_review_since: str = ""
    pre_handoff_review_pending: bool = False
    manual_review_commands: tuple[str, ...] = ()
    waiting_since: str = ""
    waiting_age_basis: str = ""
    author_nudge_episode_id: str | None = None
    author_action_review_thread_urls: tuple[str, ...] = ()
    author_action_top_level_feedback_urls: tuple[str, ...] = ()
    reviewers: tuple[ReviewerSummary, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "assignees", tuple(self.assignees))
        object.__setattr__(
            self,
            "dashboard_command_replies",
            tuple(self.dashboard_command_replies),
        )
        object.__setattr__(
            self,
            "non_blocking_check_failures",
            tuple(self.non_blocking_check_failures),
        )
        object.__setattr__(
            self,
            "author_action_review_thread_urls",
            tuple(self.author_action_review_thread_urls),
        )
        object.__setattr__(
            self,
            "author_action_top_level_feedback_urls",
            tuple(self.author_action_top_level_feedback_urls),
        )
        object.__setattr__(self, "reviewers", tuple(self.reviewers))
        object.__setattr__(self, "manual_review_commands", tuple(self.manual_review_commands))

    def with_changes(self, **changes: Any) -> DashboardFacts:
        return replace(self, **changes)


def freeze_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({
            str(key): freeze_json(item)
            for key, item in value.items()
        })
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json(item) for item in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"value is not JSON-compatible: {type(value).__name__}")


def freeze_json_object(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return freeze_json(value or {})


def thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): thaw_json(item)
            for key, item in value.items()
        }
    if isinstance(value, tuple):
        return [thaw_json(item) for item in value]
    return value


@dataclass(frozen=True)
class EvaluationDiagnostics:
    review_threads: tuple[Mapping[str, Any], ...] = ()
    top_level_items: tuple[Mapping[str, Any], ...] = ()
    top_level_author_comment_items: tuple[Mapping[str, Any], ...] = ()
    review_thread_classifications: tuple[ClassificationResult, ...] = ()
    top_level_classifications: tuple[ClassificationResult, ...] = ()
    top_level_author_comment_classifications: tuple[ClassificationResult, ...] = ()
    reviewer_feedback_classifications: tuple[ClassificationResult, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "review_threads",
            "top_level_items",
            "top_level_author_comment_items",
        ):
            values = getattr(self, name)
            object.__setattr__(
                self,
                name,
                tuple(freeze_json_object(value) for value in values),
            )
        for name in (
            "review_thread_classifications",
            "top_level_classifications",
            "top_level_author_comment_classifications",
            "reviewer_feedback_classifications",
        ):
            object.__setattr__(self, name, tuple(getattr(self, name)))


@dataclass(frozen=True)
class EvaluationSuccess:
    pr_number: int
    pr_title: str
    pr_url: str
    route: DashboardRoute
    facts: DashboardFacts
    diagnostics: EvaluationDiagnostics = field(default_factory=EvaluationDiagnostics)
    pending_actions: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    top_level_history: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        if self.pr_number <= 0:
            raise ValueError("successful evaluation pr_number must be positive")
        if self.route.is_failure:
            raise ValueError("successful evaluations require a successful route")
        object.__setattr__(
            self,
            "pending_actions",
            freeze_json_object(self.pending_actions),
        )
        object.__setattr__(
            self,
            "top_level_history",
            freeze_json_object(self.top_level_history),
        )


@dataclass(frozen=True)
class EvaluationFailure:
    pr_number: int
    route: DashboardRoute
    error: str
    pr_title: str = ""
    pr_url: str = ""
    facts: DashboardFacts | None = None
    diagnostics: EvaluationDiagnostics = field(default_factory=EvaluationDiagnostics)

    def __post_init__(self) -> None:
        if self.pr_number <= 0:
            raise ValueError("failed evaluation pr_number must be positive")
        if not self.route.is_failure:
            raise ValueError("failed evaluations require a failure route")
        if not self.error:
            raise ValueError("failed evaluations require an error")


@dataclass(frozen=True)
class DraftReviewIntent:
    head_sha: str
    routing_input_fingerprint: str
    commands: tuple[str, ...]


@dataclass(frozen=True)
class EvaluationDraft:
    pr_number: int
    pr_title: str
    pr_url: str
    review_intent: DraftReviewIntent | None = None

    def __post_init__(self) -> None:
        if self.pr_number <= 0:
            raise ValueError("draft evaluation pr_number must be positive")


EvaluationResult = EvaluationSuccess | EvaluationFailure | EvaluationDraft


@dataclass(frozen=True)
class StoredDashboardResult:
    pr_number: int
    pr_url: str
    route: DashboardRoute
    facts: DashboardFacts
    top_level_history: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        if self.pr_number <= 0:
            raise ValueError("stored dashboard result pr_number must be positive")
        if self.route.is_failure:
            raise ValueError("failed evaluations cannot be stored")
        object.__setattr__(
            self,
            "top_level_history",
            freeze_json_object(self.top_level_history),
        )

    @classmethod
    def from_evaluation(
        cls,
        result: EvaluationSuccess,
    ) -> StoredDashboardResult:
        return cls(
            pr_number=result.pr_number,
            pr_url=result.pr_url,
            route=result.route,
            facts=result.facts,
            top_level_history=result.top_level_history,
        )


@dataclass(frozen=True)
class DashboardState:
    initial_backfill_complete: bool = False
    results: tuple[StoredDashboardResult, ...] = ()
    draft_pr_numbers: frozenset[int] = frozenset()
    draft_conflict_clearances: Mapping[int, Mapping[str, str]] = field(
        default_factory=dict,
    )
    reviewer_handoffs: frozenset[int] = frozenset()
    draft_review_intents: Mapping[int, DraftReviewIntent] = field(default_factory=dict)

    def __post_init__(self) -> None:
        results = tuple(sorted(self.results, key=lambda result: result.pr_number))
        numbers = [result.pr_number for result in results]
        if len(numbers) != len(set(numbers)):
            raise ValueError("dashboard state contains duplicate pull requests")
        draft_pr_numbers = frozenset(self.draft_pr_numbers)
        if any(
            not isinstance(number, int)
            or isinstance(number, bool)
            or number <= 0
            for number in draft_pr_numbers
        ):
            raise ValueError("dashboard state draft PR numbers must be positive integers")
        if draft_pr_numbers.intersection(numbers):
            raise ValueError("dashboard state cannot route a draft pull request")
        if not draft_pr_numbers.issuperset(self.draft_conflict_clearances):
            raise ValueError("draft conflict clearances require a tracked draft PR")
        if not draft_pr_numbers.issuperset(self.draft_review_intents):
            raise ValueError("draft review intents require a tracked draft PR")
        object.__setattr__(self, "results", results)
        object.__setattr__(self, "draft_pr_numbers", draft_pr_numbers)
        object.__setattr__(self, "draft_review_intents", MappingProxyType(dict(self.draft_review_intents)))
        object.__setattr__(
            self,
            "reviewer_handoffs",
            frozenset(self.reviewer_handoffs) | {
                result.pr_number for result in results
                if result.route in (DashboardRoute.APPROVER, DashboardRoute.MAINTAINER)
            },
        )
        object.__setattr__(
            self,
            "draft_conflict_clearances",
            MappingProxyType({
                number: MappingProxyType(dict(revisions))
                for number, revisions in self.draft_conflict_clearances.items()
            }),
        )

    @property
    def pr_numbers(self) -> frozenset[int]:
        return frozenset(result.pr_number for result in self.results)

    def result_for(self, pr_number: int) -> StoredDashboardResult | None:
        return next(
            (
                result
                for result in self.results
                if result.pr_number == pr_number
            ),
            None,
        )

    def is_draft(self, pr_number: int) -> bool:
        return pr_number in self.draft_pr_numbers

    def results_for(
        self,
        pr_numbers: set[int] | frozenset[int],
    ) -> tuple[StoredDashboardResult, ...]:
        return tuple(
            result
            for result in self.results
            if result.pr_number in pr_numbers
        )

    def with_result(
        self,
        pr_number: int,
        result: StoredDashboardResult | None,
    ) -> DashboardState:
        if result is not None and result.pr_number != pr_number:
            raise ValueError("stored result does not match the updated PR number")
        retained = tuple(
            existing
            for existing in self.results
            if existing.pr_number != pr_number
        )
        return replace(
            self,
            results=retained + ((result,) if result is not None else ()),
            draft_pr_numbers=self.draft_pr_numbers - {pr_number},
            draft_review_intents={
                number: intent
                for number, intent in self.draft_review_intents.items()
                if number != pr_number
            },
            draft_conflict_clearances={
                number: revisions
                for number, revisions in self.draft_conflict_clearances.items()
                if number != pr_number
            },
        )

    def with_draft(self, pr_number: int, review_intent: DraftReviewIntent | None = None) -> DashboardState:
        if pr_number <= 0:
            raise ValueError("draft pull request number must be positive")
        clearances = dict(self.draft_conflict_clearances)
        review_intents = dict(self.draft_review_intents)
        if review_intent is None:
            review_intents.pop(pr_number, None)
        else:
            review_intents[pr_number] = review_intent
        if (previous := self.result_for(pr_number)) is not None:
            revisions = {
                feedback_id: revision
                for feedback_id, entry in previous.top_level_history.items()
                if isinstance(entry, Mapping)
                and isinstance(revision := entry.get(CONFLICT_CLEARED_REVISION), str)
                and revision
            }
            if revisions:
                clearances[pr_number] = revisions
        return replace(
            self,
            results=tuple(
                result
                for result in self.results
                if result.pr_number != pr_number
            ),
            draft_pr_numbers=self.draft_pr_numbers | {pr_number},
            draft_conflict_clearances=clearances,
            draft_review_intents=review_intents,
        )

    def with_initial_backfill_complete(self) -> DashboardState:
        if self.initial_backfill_complete:
            return self
        return replace(self, initial_backfill_complete=True)
