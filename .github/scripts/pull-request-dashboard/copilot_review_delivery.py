"""Deliver accepted Copilot review intents through durable dispatch reservations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import os
import sys
import uuid
from typing import Literal

from copilot_review import (
    COPILOT_REVIEW_ERROR_LIMIT,
    confirm_copilot_request,
    copilot_quota_issue,
    copilot_review_error_count,
    copilot_review_ids,
    copilot_review_in_flight,
    copilot_review_status,
    copilot_review_window_expired,
    dependency_bot_has_completed_review,
    is_copilot_quota_failure,
    pending_copilot_request,
    refresh_copilot_review_cycle,
    stale_request_reason,
)
from dashboard_contracts import CopilotReviewCycle, CopilotReviewCycleUpdate
from github_cli import CopilotReviewRequestRejected, fetch_pr_reviews, request_copilot_review
from pull_request_source import Review, normalize_reviews
from routing_snapshot import RoutingSnapshot, fetch_routing_snapshot
from state import (
    apply_copilot_review_cycle_update,
    load_copilot_review_cycles,
    load_dashboard_state_cache,
    save_copilot_review_cycles,
)
from utils import format_ts, utc_now


def _preflight_decision(
    snapshot: RoutingSnapshot,
    reviews: tuple[Review, ...],
    stale_reason: str,
) -> tuple[Literal["covered", "blocked", "eligible"], str]:
    # Coverage can settle a cycle even when the intent is stale.
    exists, stale = copilot_review_status(reviews, snapshot.head_sha)
    if snapshot.head_sha and exists and not stale:
        return "covered", ""
    if stale_reason:
        return "blocked", stale_reason
    if dependency_bot_has_completed_review(snapshot.author_login, exists):
        return "blocked", "dependency bot PR already has a completed Copilot review"
    error_count = copilot_review_error_count(reviews, snapshot.head_sha)
    if error_count >= COPILOT_REVIEW_ERROR_LIMIT:
        return "blocked", f"Copilot reported {error_count} errors on head {snapshot.head_sha}"
    if pending_copilot_request(snapshot.review_requests) is not None:
        return "blocked", "Copilot is already a pending reviewer"
    return "eligible", ""


def deliver_copilot_review_requests(
    repo: str,
    commit_state: Callable[[Callable[[], int]], None],
) -> list[str]:
    accepted = load_dashboard_state_cache()
    if accepted is None:
        return []
    token = os.environ.get("COPILOT_REVIEW_FALLBACK_TOKEN") or None
    owner, repo_name = repo.split("/", 1)
    errors: list[str] = []
    for result in accepted.results:
        facts = result.facts
        if (
            not facts.copilot_review_request_needed
            or not facts.head_sha
            or not facts.copilot_request_fingerprint
        ):
            continue
        pr_number = result.pr_number
        key = str(pr_number)
        reservation: CopilotReviewCycle | None = None
        rollback_cycle: CopilotReviewCycle | None = None
        request_invoked = False

        def commit_cycle_update(update: CopilotReviewCycleUpdate) -> bool:
            applied = False

            def record() -> int:
                nonlocal applied
                cycles = load_copilot_review_cycles()
                current = cycles.get(key)
                before, after = update.before, update.after
                # A refresh can observe the queued request while the RPC is returning.
                # Merge only that observation, never a different reservation or outcome.
                if (
                    reservation is not None and before == reservation
                    and current is not None and current.confirmed_at
                    and current.dispatch_id == reservation.dispatch_id
                ):
                    before = replace(reservation, confirmed_at=current.confirmed_at)
                    if after is not None and after.dispatch_id == reservation.dispatch_id:
                        after = replace(after, confirmed_at=current.confirmed_at)
                applied = apply_copilot_review_cycle_update(
                    cycles, key, CopilotReviewCycleUpdate(before, after),
                )
                if applied:
                    save_copilot_review_cycles(cycles)
                return 0

            commit_state(record)
            if not applied:
                print(
                    f"Copilot cycle changed for PR #{pr_number}; conditional update skipped",
                    file=sys.stderr,
                )
            return applied

        def finish(cycle: CopilotReviewCycle | None) -> None:
            if not commit_cycle_update(CopilotReviewCycleUpdate(reservation, cycle)):
                raise RuntimeError("Copilot dispatch changed; refusing to overwrite its state")

        def read_preflight() -> tuple[RoutingSnapshot, str, tuple[Review, ...]]:
            snapshot = fetch_routing_snapshot(repo, pr_number)
            stale_reason = stale_request_reason(facts, snapshot)
            # Dispatch needs a current intent; coverage needs only a current head.
            reviews = (
                snapshot.reviews if stale_reason
                else normalize_reviews(fetch_pr_reviews(owner, repo_name, pr_number))
            )
            return snapshot, stale_reason, reviews

        try:
            observed_cycle = load_copilot_review_cycles().get(key)
            snapshot, stale_reason, reviews = read_preflight()
            decision, reason = _preflight_decision(snapshot, reviews, stale_reason)
            if decision == "covered":
                if observed_cycle is not None and observed_cycle.phase != "sending":
                    complete = refresh_copilot_review_cycle(
                        observed_cycle, reviews, snapshot.head_sha, utc_now(),
                        fallback_available=bool(token),
                    )
                    commit_cycle_update(CopilotReviewCycleUpdate(observed_cycle, complete))
                continue
            if decision == "blocked":
                pending = pending_copilot_request(snapshot.review_requests)
                if observed_cycle is not None and pending is not None:
                    confirmed = confirm_copilot_request(observed_cycle, pending, utc_now())
                    if confirmed != observed_cycle:
                        commit_cycle_update(CopilotReviewCycleUpdate(observed_cycle, confirmed))
                print(
                    f"skipping Copilot review request for PR #{pr_number}: {reason}",
                    file=sys.stderr,
                )
                continue
            baseline_ids = copilot_review_ids(reviews)
            prepared_at = utc_now()
            cycle = refresh_copilot_review_cycle(
                observed_cycle, reviews, snapshot.head_sha, prepared_at,
                fallback_available=bool(token),
            )
            # Keep same-head settlement, but retain the prior budget for an unsent head reset.
            rollback_cycle = (
                observed_cycle
                if observed_cycle is not None and cycle is not None
                and observed_cycle.head_sha != cycle.head_sha
                else cycle
            )
            if (
                copilot_review_in_flight(cycle)
                or (cycle is not None and cycle.phase in ("limited", "complete"))
            ):
                commit_cycle_update(CopilotReviewCycleUpdate(observed_cycle, cycle))
                continue
            if (
                copilot_quota_issue(reviews, snapshot.head_sha)
                or facts.copilot_review_quota_exhausted
            ) and not token:
                commit_cycle_update(CopilotReviewCycleUpdate(observed_cycle, rollback_cycle))
                continue
            requester = (
                "fallback"
                if token and (
                    (cycle is not None and cycle.requester == "fallback")
                    or facts.copilot_review_quota_exhausted
                    or any(is_copilot_quota_failure(review) for review in reviews)
                )
                else "app"
            )
            reservation = replace(
                cycle or CopilotReviewCycle(snapshot.head_sha),
                requester=requester,
                phase="sending",
                request_count=(cycle.request_count if cycle is not None else 0) + 1,
                dispatch_id=str(uuid.uuid4()),
                started_at=(cycle.started_at if cycle is not None else "") or format_ts(prepared_at),
                reserved_at=format_ts(prepared_at),
                sent_at="",
                confirmed_at="",
                baseline_review_ids=baseline_ids,
                limit_reason="",
            )
            if not commit_cycle_update(CopilotReviewCycleUpdate(observed_cycle, reservation)):
                reservation = None
                continue
            snapshot, stale_reason, reviews = read_preflight()
            decision, reason = _preflight_decision(snapshot, reviews, stale_reason)
            if decision == "covered":
                finish(
                    refresh_copilot_review_cycle(
                        rollback_cycle, reviews, snapshot.head_sha, utc_now(),
                        fallback_available=bool(token),
                    ),
                )
                continue
            if decision == "blocked":
                print(
                    f"discarding reserved Copilot request for PR #{pr_number}: {reason}",
                    file=sys.stderr,
                )
                finish(rollback_cycle)
                continue
            if reservation.requester == "app" and copilot_quota_issue(reviews, snapshot.head_sha):
                print(
                    f"discarding reserved Copilot request for PR #{pr_number}: "
                    "a new quota notice requires a fresh routing observation",
                    file=sys.stderr,
                )
                finish(rollback_cycle)
                continue
            pull_request_id = snapshot.node_id
            if not pull_request_id:
                raise RuntimeError(f"GitHub did not return a node ID for PR #{pr_number}")
            baseline_ids = copilot_review_ids(reviews)

            def validate_reservation() -> int:
                if load_copilot_review_cycles().get(key) != reservation:
                    raise RuntimeError("Copilot reservation changed before dispatch")
                return 0

            commit_state(validate_reservation)
            sending_at = utc_now()
            if copilot_review_window_expired(reservation.started_at, sending_at):
                print(
                    f"discarding reserved Copilot request for PR #{pr_number}: "
                    "the review cycle expired before dispatch",
                    file=sys.stderr,
                )
                finish(replace(reservation, phase="limited", limit_reason="timeout"))
                continue
            uncertain_send = replace(
                reservation, phase="unknown", sent_at=format_ts(sending_at),
                baseline_review_ids=baseline_ids,
            )
            try:
                request_invoked = True
                returned_head = (
                    request_copilot_review(pull_request_id, token=token)
                    if reservation.requester == "fallback"
                    else request_copilot_review(pull_request_id)
                )
            except Exception as request_error:
                outcome = (
                    rollback_cycle
                    if isinstance(request_error, CopilotReviewRequestRejected)
                    else uncertain_send
                )
                try:
                    finish(outcome)
                except Exception as state_error:
                    raise RuntimeError(
                        f"Copilot request failed: {request_error}; "
                        f"its outcome could not be recorded: {state_error}"
                    ) from state_error
                raise
            # requestReviews takes a PR ID, so a different head leaves the send uncertain.
            if returned_head == reservation.head_sha:
                finish(replace(uncertain_send, phase="accepted"))
            else:
                print(
                    f"Copilot request for PR #{pr_number} returned head {returned_head} "
                    f"instead of {reservation.head_sha}; keeping the send in flight",
                    file=sys.stderr,
                )
                finish(uncertain_send)
        except Exception as error:
            if reservation is not None and not request_invoked:
                try:
                    finish(rollback_cycle)
                except Exception as state_error:
                    errors.append(
                        f"PR #{pr_number}: {error}; "
                        f"its unsent reservation could not be released: {state_error}"
                    )
                    continue
            errors.append(f"PR #{pr_number}: {error}")
    return errors
