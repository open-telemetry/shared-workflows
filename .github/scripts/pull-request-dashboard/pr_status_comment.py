#!/usr/bin/env python3
"""Create or update dashboard-managed status comments and rollout state."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlencode

from copilot_review import COPILOT_REVIEW_ERROR_LIMIT
from github_cli import (
    GhNotFoundError,
    gh_api,
    run_gh,
)
from dashboard_override import (
    PRE_REVIEW_ROUTES,
    command_reply_exists,
    preserve_released_handoff_markers,
    released_handoff_markers,
)
from dashboard_contracts import (
    DashboardFacts,
    DashboardRoute,
    DashboardState,
    EvaluationFailure,
    StoredDashboardResult,
)
from dashboard_status import (
    AUTHOR_NUDGE_EPISODE_MARKER_PREFIX,
    DASHBOARD_APP_SLUG,
    STATUS_MARKER,
    author_nudge_episode_marker,
    is_dashboard_app_comment,
    status_author_nudge_episode_id,
)
from pull_request_source import normalize_issue_comments
from route_presentation import (
    abandoned_gate_note,
    route_status_summary,
    status_headline,
    unreported_gate_phrase,
)
from routing_decision import author_handoff_active
from state import (
    STATUS_COMMENT_REVISION,
    load_dashboard_state_cache,
    load_status_comment_rollout_state,
    save_status_comment_rollout_state,
)
from utils import markdown_escape, truncate
from utils import utc_now


STATUS_COMMENT_ROLLOUT_BATCH_SIZE = 50
STATUS_COMMENT_REVISION_MARKER = "<!-- pull-request-dashboard-status-revision:"
STATUS_COMMENT_HEADING = "## Pull request dashboard status"
STATUS_COMMENT_BOOKKEEPING = re.compile(
    rf"{re.escape(STATUS_MARKER)}\n"
    rf"{re.escape(STATUS_COMMENT_REVISION_MARKER)}(?P<revision>[0-9]+) -->\n"
    r"(?:<!-- [^\n]* -->\n)*"
    rf"{re.escape(STATUS_COMMENT_HEADING)}\n\n"
    r"\*\*[^\n]+\*\* \u00b7 refreshed "
    r"(?P<refreshed_at>[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} UTC)\n"
)
AUTHOR_ACTION_FEEDBACK_LINK_LIMIT = 20
NON_BLOCKING_CHECK_FAILURE_LIMIT = 20
NON_BLOCKING_CHECK_FAILURE_NAME_LIMIT = 200
STATUS_REPORT_ISSUE_URL = "https://github.com/open-telemetry/shared-workflows/issues/new"
STATUS_REPORT_ISSUE_TEMPLATE = "incorrect-pr-dashboard-result.md"
STATUS_REPORT_URL_MAX_CHARS = 4096
STATUS_REPORT_TRUNCATION_NOTICE = (
    "[Status comment truncated to keep this report link usable.]"
)
RESPONSE_EXAMPLES = "(e.g. link a commit, explain why not, ask a follow-up)"


class StatusCommentDeferred(Exception):
    pass


class StatusCommentTargetMissing(Exception):
    pass


def record_delivered_status_intents(
    rollout_state: dict[str, Any],
    pr_numbers: set[int],
) -> None:
    desired = rollout_state.get("_accepted_intent_revisions") or {}
    delivered = dict(rollout_state.get("delivered_intent_revisions") or {})
    for pr_number in pr_numbers:
        revision = desired.get(str(pr_number))
        if revision:
            delivered[str(pr_number)] = revision
    rollout_state["delivered_intent_revisions"] = delivered


def status_report_url(pr: dict[str, Any], status_comment: str) -> str:
    quoted_status_comment = "\n".join(
        f"> {line}" for line in status_comment.splitlines()
    )
    query = urlencode({
        "template": STATUS_REPORT_ISSUE_TEMPLATE,
        "title": "PR dashboard result looks incorrect",
        "body": (
            f"PR: {pr.get('html_url') or ''}\n\n"
            f"Current live status comment:\n{quoted_status_comment}\n\n"
            "What looks incorrect:\n"
        ),
    })
    return f"{STATUS_REPORT_ISSUE_URL}?{query}"


def _bounded_report_url(pr: dict[str, Any], status_comment: str) -> str:
    report_url = status_report_url(pr, status_comment)
    if len(report_url) <= STATUS_REPORT_URL_MAX_CHARS:
        return report_url
    lower_bound = 0
    upper_bound = len(status_comment)
    while lower_bound <= upper_bound:
        midpoint = (lower_bound + upper_bound) // 2
        truncated_status_comment = (
            f"{status_comment[:midpoint]}\n{STATUS_REPORT_TRUNCATION_NOTICE}"
        )
        candidate_url = status_report_url(pr, truncated_status_comment)
        if len(candidate_url) <= STATUS_REPORT_URL_MAX_CHARS:
            report_url = candidate_url
            lower_bound = midpoint + 1
        else:
            upper_bound = midpoint - 1
    return report_url


def status_footer(
    pr: dict[str, Any],
    status_comment: str,
    *,
    override_route: str = "",
    terminal: bool = False,
) -> list[str]:
    report_url = _bounded_report_url(pr, status_comment)
    lines = [
        "<details>",
        "<summary>Status above doesn't look right?</summary>",
        "",
        "<br>",
        "",
    ]
    if not terminal:
        lines.append(
            "- **Just replied or pushed?** Anything around or after the refresh "
            "time above may not be picked up yet \u2014 give it a few minutes."
        )
    if override_route in PRE_REVIEW_ROUTES:
        lines.append(
            "- **Should this be with reviewers?** Comment "
            "`/dashboard route:reviewers` to route it to them."
        )
    elif override_route:
        lines.append(
            "- **Should this be with the author?** Comment "
            "`/dashboard route:author` to route it back."
        )
    report_lead = (
        "Anything wrong \u2014 including the routing?"
        if override_route
        else "Anything look wrong?"
    )
    lines.append(
        f"- **{report_lead}** [Report it]({report_url}) with what you expected; "
        "it helps us improve the dashboard."
    )
    lines.extend(["", "</details>"])
    return lines


def non_blocking_failure_summary(
    non_blocking_check_failures: Sequence[str], *, names_only: bool = False
) -> str:
    if not non_blocking_check_failures:
        return ""
    displayed_failures = non_blocking_check_failures[:NON_BLOCKING_CHECK_FAILURE_LIMIT]
    names = format_list([
        markdown_escape(truncate(name, NON_BLOCKING_CHECK_FAILURE_NAME_LIMIT))
        for name in displayed_failures
    ])
    if names_only:
        note = names
    elif len(non_blocking_check_failures) == 1:
        note = f"{names} is also failing but is not a required check."
    else:
        note = f"{names} are also failing but are not required checks."
    omitted_count = len(non_blocking_check_failures) - len(displayed_failures)
    if omitted_count:
        noun = "failure" if omitted_count == 1 else "failures"
        omitted_verb = "is" if omitted_count == 1 else "are"
        omitted = (
            f"{omitted_count} additional non-blocking check {noun} "
            f"{omitted_verb} not shown"
        )
        note = f"{note} ({omitted})" if names_only else f"{note} {omitted}."
    return note


def author_body(
    *,
    feedback_count: int,
    failing_count: int,
    non_blocking_failure_note: str,
    review_thread_urls: Sequence[str],
    top_level_feedback_urls: Sequence[str],
    held_gates: str = "",
) -> list[str]:
    noun = "item" if feedback_count == 1 else "items"
    if failing_count and feedback_count:
        checks_bullet = "- **Required checks are failing** \u2014 investigate the failures."
        if non_blocking_failure_note:
            checks_bullet += f" Note: {non_blocking_failure_note}"
        body = [
            "Two things need attention:",
            checks_bullet,
            f"- **{feedback_count} review {noun}** — respond to each {RESPONSE_EXAMPLES}:",
        ]
        body.extend(
            feedback_breakdown_lines(
                review_thread_urls, top_level_feedback_urls, indent="  "
            )
        )
        return body
    if feedback_count:
        body = [f"Respond to {feedback_count} review {noun} {RESPONSE_EXAMPLES}:"]
        body.extend(
            feedback_breakdown_lines(review_thread_urls, top_level_feedback_urls)
        )
        return body
    if failing_count:
        sentence = "Investigate required status check failures."
        if non_blocking_failure_note:
            sentence += f" Note: {non_blocking_failure_note}"
        return [sentence]
    if held_gates:
        return [
            f"Wait for {held_gates} to report; this pull request moves to "
            "reviewers once the results pass."
        ]
    _, fallback_next_step = route_status_summary("author")
    return [fallback_next_step]


def workflow_action_required_summary(count: int) -> str:
    if count == 1:
        return (
            "1 required check needs action from someone with write access "
            "to this repository."
        )
    return (
        f"{count} required checks need action from someone with write access "
        "to this repository."
    )


def is_terminal_pr(pr: dict[str, Any]) -> bool:
    return bool(pr.get("merged")) or (pr.get("state") or "").lower() == "closed"


def render_status_comment(
    pr: dict[str, Any],
    result: StoredDashboardResult | EvaluationFailure | None,
    *,
    revision: str | None = None,
    refreshed_at: str | None = None,
) -> str:
    revision = revision or str(STATUS_COMMENT_REVISION)
    refreshed_at = refreshed_at or utc_now().strftime("%Y-%m-%d %H:%M UTC")
    state = (pr.get("state") or "").lower()
    facts = (
        result.facts
        if result is not None and result.facts is not None
        else DashboardFacts()
    )
    review_thread_urls = facts.author_action_review_thread_urls
    top_level_feedback_urls = facts.author_action_top_level_feedback_urls
    feedback_count = len(review_thread_urls) + len(top_level_feedback_urls)
    failing_count = facts.ci_failing_count or 0
    maintainer_action_required_count = (
        facts.ci_maintainer_action_required_count or 0
    )
    non_blocking_check_failures = facts.non_blocking_check_failures

    override_route = ""
    terminal = False
    body: list[str] = []

    if pr.get("merged"):
        headline = "Merged"
        terminal = True
    elif state == "closed":
        headline = "Closed"
        terminal = True
    elif pr.get("draft"):
        headline = status_headline("author")
        body = ["Move out of draft to request review."]
    elif result is None:
        headline = "Waiting on the pull request dashboard"
        body = ["The dashboard hasn't evaluated this pull request yet."]
    else:
        route = result.route
        conflicted = facts.conflicts == "yes"
        if route.value in PRE_REVIEW_ROUTES or (
            facts.author_can_act
            and route in (DashboardRoute.APPROVER, DashboardRoute.MAINTAINER)
        ):
            override_route = route.value
        headline = status_headline(route)
        if route is DashboardRoute.AUTHOR:
            manual_author_handoff = author_handoff_active(facts)
            body = ["Resolve merge conflicts."] if conflicted else []
            if (
                feedback_count
                or failing_count
                or facts.route_held_for_gates
                or (not conflicted and not manual_author_handoff)
            ):
                author_actions = author_body(
                    feedback_count=feedback_count,
                    failing_count=failing_count,
                    non_blocking_failure_note=non_blocking_failure_summary(
                        non_blocking_check_failures
                    ),
                    review_thread_urls=review_thread_urls,
                    top_level_feedback_urls=top_level_feedback_urls,
                    held_gates=(
                        unreported_gate_phrase(facts)
                        if facts.route_held_for_gates
                        else ""
                    ),
                )
                if body:
                    body.append("")
                body.extend(author_actions)
            if manual_author_handoff:
                if body:
                    body.append("")
                body.append(
                    "This pull request was handed to the author with "
                    "`/dashboard route:author` and stays with them until they "
                    "address review feedback or push a new commit. Comment "
                    "`/dashboard route:reviewers` to hand it to reviewers "
                    "instead."
                )
        else:
            _, next_step = route_status_summary(route)
            body = (
                ["Resolve merge conflicts, then merge when ready."]
                if conflicted and route is DashboardRoute.MAINTAINER
                else (
                    ["Approve or otherwise unblock the required workflow checks."]
                    if (
                        route is DashboardRoute.MAINTAINER
                        and maintainer_action_required_count
                    )
                    else [next_step]
                )
            )
            abandoned_gates = (
                abandoned_gate_note(facts)
                if facts.route_hold_expired
                else ""
            )
            if abandoned_gates:
                body.extend(["", abandoned_gates])
            if failing_count:
                check_summary = (
                    "1 required status check is failing."
                    if failing_count == 1
                    else f"{failing_count} required status checks are failing."
                )
                body.extend(["", f"**Also blocked by:** {check_summary}"])
            if non_blocking_check_failures:
                label = (
                    "Non-blocking check failure"
                    if len(non_blocking_check_failures) == 1
                    else "Non-blocking check failures"
                )
                names = non_blocking_failure_summary(
                    non_blocking_check_failures, names_only=True
                )
                body.extend(["", f"**{label}:** {names}"])
            if conflicted and route is not DashboardRoute.MAINTAINER:
                body.extend(["", "**Also blocked by:** Merge conflicts."])
        if maintainer_action_required_count:
            body.extend([
                "",
                (
                    "**Workflow action required:** "
                    + workflow_action_required_summary(
                        maintainer_action_required_count
                    )
                ),
            ])
        if (
            facts.copilot_review_error_count >= COPILOT_REVIEW_ERROR_LIMIT
            and (not facts.copilot_review_exists or facts.copilot_review_stale)
        ):
            body.extend([
                "",
                f"Copilot reported {facts.copilot_review_error_count} errors on this "
                "commit. Automatic retries have stopped, and routing no longer "
                "waits for its review.",
            ])

    lines = [
        STATUS_MARKER,
        f"{STATUS_COMMENT_REVISION_MARKER}{revision} -->",
        STATUS_COMMENT_HEADING,
        "",
        f"**{headline}** \u00b7 refreshed {refreshed_at}",
    ]
    optional_markers: list[str] = []
    episode_id = facts.author_nudge_episode_id or ""
    if (
        result is not None
        and result.route is DashboardRoute.AUTHOR
        and episode_id
    ):
        optional_markers.append(author_nudge_episode_marker(episode_id))
    optional_markers.extend(
        released_handoff_markers(facts.handoff, facts.dashboard_top_level_feedback_cutoff)
    )
    lines[2:2] = optional_markers

    if body:
        lines.append("")
        lines.extend(body)

    status_comment = "\n".join(lines)
    lines.append("")
    lines.extend(
        status_footer(
            pr,
            status_comment,
            override_route=override_route,
            terminal=terminal,
        )
    )
    lines.append("")
    return "\n".join(lines)


def format_list(values: list[str]) -> str:
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f"{values[0]} and {values[1]}"
    return f"{', '.join(values[:-1])}, and {values[-1]}"


def feedback_breakdown_lines(
    review_thread_urls: Sequence[str],
    top_level_feedback_urls: Sequence[str],
    indent: str = "",
) -> list[str]:
    feedback_count = len(review_thread_urls) + len(top_level_feedback_urls)
    sections = (
        ("Inline threads", review_thread_urls),
        ("Top-level threads", top_level_feedback_urls),
    )
    lines: list[str] = []
    remaining_limit = AUTHOR_ACTION_FEEDBACK_LINK_LIMIT
    shown = 0
    for label, urls in sections:
        displayed_urls = urls[:remaining_limit]
        if not displayed_urls:
            continue
        links = ", ".join(
            f"[{index}]({url})"
            for index, url in enumerate(displayed_urls, start=shown + 1)
        )
        lines.append(f"{indent}- **{label}:** {links}")
        shown += len(displayed_urls)
        remaining_limit -= len(displayed_urls)
    if shown < feedback_count:
        lines.append(
            f"{indent}- _Showing {shown} of {feedback_count} feedback links; "
            "find the rest in the pull request's conversation._"
        )
    return lines


def managed_status_comments(
    repo: str, pr_number: int, *, require_replies_for: StoredDashboardResult | None = None,
) -> list[dict[str, Any]]:
    comments = gh_api(
        f"/repos/{repo}/issues/{pr_number}/comments?per_page=100",
        paginate=True,
    )
    if require_replies_for is not None:
        replies = tuple(
            reply for reply in require_replies_for.facts.dashboard_command_replies
            if reply.kind != "cleared_by_feedback"
        )
        if replies:
            normalized = normalize_issue_comments(comments or [])
            if any(not command_reply_exists(normalized, reply) for reply in replies):
                raise StatusCommentDeferred(
                    f"PR #{pr_number} has an unacknowledged dashboard command; deferring status comment"
                )
    return [
        comment
        for comment in comments or []
        if (comment.get("performed_via_github_app") or {}).get("slug") == DASHBOARD_APP_SLUG
        and STATUS_MARKER in (comment.get("body") or "")
    ]


def upsert_status_comment(
    repo: str,
    pr_number: int,
    pr: dict[str, Any],
    result: StoredDashboardResult | EvaluationFailure | None,
    *,
    create: bool = True,
    locked: bool = False,
    preserve_clearance: bool = False,
    defer_unacknowledged_commands: bool = False,
) -> None:
    if defer_unacknowledged_commands and isinstance(result, StoredDashboardResult):
        comments = managed_status_comments(repo, pr_number, require_replies_for=result)
    else:
        comments = managed_status_comments(repo, pr_number)
    clearance_comments = normalize_issue_comments(comments) if preserve_clearance else []

    def render(**bookkeeping: str) -> str:
        body = render_status_comment(pr, result, **bookkeeping)
        if clearance_comments:
            return preserve_released_handoff_markers(body, clearance_comments)
        return body

    if comments:
        comment = comments[0]
        existing_body = comment.get("body") or ""
        bookkeeping = STATUS_COMMENT_BOOKKEEPING.match(existing_body)
        # Render the whole comment with the published values so comparison
        # includes the report URL, even when its quoted text is truncated.
        body = render(**bookkeeping.groupdict()) if bookkeeping else render()
        unchanged = existing_body == body
        if locked and (not unchanged or len(comments) > 1):
            raise StatusCommentDeferred(
                f"PR #{pr_number} is locked; deferring terminal status comment"
            )
        comment_id = comment["id"]
        if unchanged:
            print(f"PR #{pr_number} status comment is unchanged", file=sys.stderr)
        else:
            if bookkeeping:
                body = render()
            print(f"updating PR #{pr_number} status comment {comment_id}", file=sys.stderr)
            run_gh([
                "gh", "api", "--method", "PATCH",
                f"repos/{repo}/issues/comments/{comment_id}",
                "-f", f"body={body}",
            ])
        for duplicate in comments[1:]:
            duplicate_id = duplicate["id"]
            print(f"deleting duplicate PR #{pr_number} status comment {duplicate_id}", file=sys.stderr)
            run_gh([
                "gh", "api", "--method", "DELETE",
                f"repos/{repo}/issues/comments/{duplicate_id}",
            ])
        return

    if not create:
        print(
            f"PR #{pr_number} has no status comment to update; skipping creation",
            file=sys.stderr,
        )
        return

    print(f"creating PR #{pr_number} status comment", file=sys.stderr)
    body = render()
    run_gh([
        "gh", "api", "--method", "POST",
        f"repos/{repo}/issues/{pr_number}/comments",
        "-f", f"body={body}",
    ])


def publish_pr_status(
    repo: str,
    pr_number: int,
    dashboard_state: DashboardState,
    *,
    defer_unacknowledged_commands: bool = False,
) -> None:
    try:
        pr = gh_api(f"/repos/{repo}/pulls/{pr_number}")
    except GhNotFoundError as error:
        raise StatusCommentTargetMissing(
            f"PR #{pr_number} does not exist"
        ) from error
    result = dashboard_state.result_for(pr_number)
    terminal = is_terminal_pr(pr)
    # A terminal status only exists to move an already published comment to its
    # final state. Creating one instead would announce a merge or close on a
    # pull request the dashboard never commented on.
    upsert_status_comment(
        repo,
        pr_number,
        pr,
        result,
        create=not terminal,
        locked=terminal and bool(pr.get("locked")),
        preserve_clearance=True,
        defer_unacknowledged_commands=defer_unacknowledged_commands,
    )


def update_targeted_status_comment_from_state(repo: str, pr_number: int) -> list[str]:
    dashboard_state = load_dashboard_state_cache()
    if dashboard_state is None:
        print("dashboard result state not found; skipping PR status comment", file=sys.stderr)
        return []

    rollout_state = load_status_comment_rollout_state()
    pending_pr_numbers = list(
        dict.fromkeys(rollout_state.get("pending_pr_numbers") or [])
    )
    if pr_number not in pending_pr_numbers:
        return []
    try:
        publish_pr_status(repo, pr_number, dashboard_state)
    except StatusCommentTargetMissing as e:
        print(e, file=sys.stderr)
    except StatusCommentDeferred as e:
        print(e, file=sys.stderr)
        return []
    except Exception as e:
        return [f"PR #{pr_number}: {e}"]

    pending_pr_numbers.remove(pr_number)
    rollout_state["pending_pr_numbers"] = pending_pr_numbers
    record_delivered_status_intents(rollout_state, {pr_number})
    if not pending_pr_numbers:
        rollout_state["completed_revision"] = rollout_state["target_revision"]
    save_status_comment_rollout_state(rollout_state)
    return []


def prepare_rollout_state(
    rollout_state: dict[str, Any],
    open_pr_numbers: set[int],
) -> dict[str, Any]:
    common = {
        "delivered_intent_revisions": dict(
            rollout_state.get("delivered_intent_revisions") or {}
        ),
        "_accepted_intent_revisions": dict(
            rollout_state.get("_accepted_intent_revisions") or {}
        ),
    }
    if rollout_state.get("target_revision") != STATUS_COMMENT_REVISION:
        return {
            **common,
            "target_revision": STATUS_COMMENT_REVISION,
            "completed_revision": int(rollout_state.get("completed_revision") or 0),
            "pending_pr_numbers": sorted(open_pr_numbers),
            "draft_reconciliation_cursor": int(
                rollout_state.get("draft_reconciliation_cursor") or 0
            ),
        }
    pending = {
        number
        for number in rollout_state.get("pending_pr_numbers") or []
        if number in open_pr_numbers
    }
    return {
        **common,
        "target_revision": STATUS_COMMENT_REVISION,
        "completed_revision": int(rollout_state.get("completed_revision") or 0),
        "pending_pr_numbers": sorted(pending),
        "draft_reconciliation_cursor": int(
            rollout_state.get("draft_reconciliation_cursor") or 0
        ),
    }


def reconcile_missing_draft_status_comments(
    repo: str,
    rollout_state: dict[str, Any],
    open_draft_pr_numbers: set[int],
) -> list[str]:
    if not open_draft_pr_numbers:
        return []
    cursor = int(rollout_state.get("draft_reconciliation_cursor") or 0)
    ordered_numbers = sorted(open_draft_pr_numbers)
    candidates = (
        [number for number in ordered_numbers if number > cursor]
        + [number for number in ordered_numbers if number <= cursor]
    )[:STATUS_COMMENT_ROLLOUT_BATCH_SIZE]
    pending_pr_numbers = rollout_state["pending_pr_numbers"]
    pending_set = set(pending_pr_numbers)
    errors: list[str] = []
    for number in candidates:
        if number in pending_set:
            continue
        # A draft whose comments cannot be listed must not stop the rollout, so
        # a failed lookup is reported like a failed publish and the loop goes on.
        try:
            comments = managed_status_comments(repo, number)
        except Exception as e:
            errors.append(f"PR #{number}: draft comment lookup failed: {e}")
            continue
        if not comments:
            pending_pr_numbers.append(number)
            pending_set.add(number)
    if candidates:
        rollout_state["draft_reconciliation_cursor"] = candidates[-1]
    return errors


def update_status_comments_from_state(
    repo: str,
    open_pr_numbers: set[int],
    excluded_pr_numbers: set[int] | None = None,
    *,
    open_draft_pr_numbers: set[int] | None = None,
    priority_pr_number: int | None = None,
    on_progress: Callable[[], None] | None = None,
    defer_unacknowledged_commands: bool = False,
) -> list[str]:
    dashboard_state = load_dashboard_state_cache()
    if dashboard_state is None:
        print("dashboard result state not found; skipping PR status comment", file=sys.stderr)
        return []

    saved_rollout_state = load_status_comment_rollout_state()
    queued_pr_numbers = list(
        dict.fromkeys(saved_rollout_state.get("pending_pr_numbers") or [])
    )
    rollout_state = prepare_rollout_state(saved_rollout_state, open_pr_numbers)
    errors = reconcile_missing_draft_status_comments(
        repo,
        rollout_state,
        open_draft_pr_numbers or set(),
    )
    queued_pr_number_set = set(queued_pr_numbers)
    pending_pr_numbers = queued_pr_numbers + [
        number
        for number in rollout_state["pending_pr_numbers"]
        if number not in queued_pr_number_set
    ]
    excluded_pr_numbers = excluded_pr_numbers or set()
    eligible_pr_numbers = [
        number
        for number in pending_pr_numbers
        if number not in excluded_pr_numbers
    ]
    if priority_pr_number in eligible_pr_numbers:
        eligible_pr_numbers.remove(priority_pr_number)
        eligible_pr_numbers.insert(0, priority_pr_number)
    rollout_pr_numbers = eligible_pr_numbers[:STATUS_COMMENT_ROLLOUT_BATCH_SIZE]
    successful_pr_numbers: set[int] = set()
    deferred_pr_numbers: set[int] = set()
    missing_pr_numbers: set[int] = set()
    for number in rollout_pr_numbers:
        try:
            publish_pr_status(
                repo, number, dashboard_state,
                **({"defer_unacknowledged_commands": True} if defer_unacknowledged_commands else {}),
            )
        except StatusCommentTargetMissing as e:
            print(e, file=sys.stderr)
            missing_pr_numbers.add(number)
        except StatusCommentDeferred as e:
            print(e, file=sys.stderr)
            deferred_pr_numbers.add(number)
        except Exception as e:
            errors.append(f"PR #{number}: {e}")
        else:
            successful_pr_numbers.add(number)

    rollout_state["pending_pr_numbers"] = [
        number
        for number in pending_pr_numbers
        if number not in successful_pr_numbers
        and number not in missing_pr_numbers
        and number not in deferred_pr_numbers
    ] + [
        number for number in rollout_pr_numbers if number in deferred_pr_numbers
    ]
    record_delivered_status_intents(
        rollout_state,
        successful_pr_numbers | missing_pr_numbers,
    )
    pending = rollout_state["pending_pr_numbers"]
    if not pending:
        rollout_state["completed_revision"] = STATUS_COMMENT_REVISION
    save_status_comment_rollout_state(rollout_state)
    if on_progress is not None and pending and (successful_pr_numbers or missing_pr_numbers):
        on_progress()
    return errors
