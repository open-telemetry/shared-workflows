from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from fnmatch import fnmatchcase
from html import escape
from typing import Any
from urllib.parse import quote, urlencode

from dashboard_contracts import (
    DashboardFacts,
    DashboardRoute,
    ReviewerSummary,
    StoredDashboardResult,
)
from route_presentation import ROUTE_ORDER, route_label
from native_stacks import NativeStack
from utils import (
    COPILOT_REVIEWER_LOGINS,
    DASHBOARD_REVIEW_BOT_LOGIN,
    actor_login,
    activity_age,
    is_copilot_reviewer_login,
    is_maintenance_bot_author,
    is_unattended_author_login,
    markdown_escape,
    normalize_author_identity,
    parse_ts,
    seconds_since,
)


ISSUE_BODY_MAX_CHARS = 65536


def _truncation_note(count: int) -> str:
    plural = "PR" if count == 1 else "PRs"
    return f"_More {count} {plural} not shown_"


@dataclass
class _PrSection:
    heading: str
    table_header: tuple[str, str]
    rows: list[str]
    omitted: int = 0

    def lines(self) -> list[str]:
        lines = [f"{self.heading} ({len(self.rows) + self.omitted})", ""]
        if self.rows:
            lines.extend(self.table_header)
            lines.extend(self.rows)
            lines.append("")
        if self.omitted:
            lines.extend([_truncation_note(self.omitted), ""])
        return lines

    def trim_last_row(self) -> int:
        previous_footer_chars = (
            len(_truncation_note(self.omitted)) + 2 if self.omitted else 0
        )
        removed_chars = len(self.rows.pop()) + 1
        self.omitted += 1
        if not self.rows:
            removed_chars += sum(len(line) + 1 for line in self.table_header) + 1
        return (
            removed_chars + previous_footer_chars
            - len(_truncation_note(self.omitted)) - 2
        )


def _label_badge(name: str, color: object, repo: str | None) -> str:
    search_url = None
    if repo is not None:
        label_query = name.replace("\\", "\\\\").replace('"', '\\"')
        search_query = urlencode({"q": f'is:pr is:open label:"{label_query}"'})
        search_url = f"https://github.com/{quote(repo, safe='/')}/pulls?{search_query}"

    if isinstance(color, str) and re.fullmatch(r"[0-9a-fA-F]{6}", color):
        badge_query = urlencode({"label": "", "message": name, "color": color, "style": "flat"})
        # A literal pipe in an HTML attribute still splits a Markdown table cell.
        alt = escape(" ".join(name.splitlines())).replace("|", "&#124;")
        # GitHub keeps the image's align attribute but strips inline CSS.
        image = (
            f'<img align="texttop" alt="{alt}" '
            f'src="https://img.shields.io/static/v1?{escape(badge_query)}">'
        )
        return f'<a href="{search_url}">{image}</a>' if search_url else image

    text = re.sub(r"([*_`~])", r"\\\1", markdown_escape(name))
    return f"[{text}]({search_url})" if search_url else text


def _pr_cell_text(
    pr: dict[str, Any],
    labels_to_display: list[str] | None,
    repo: str | None,
    stack_badge: str = "",
) -> str:
    number = pr["number"]
    title = markdown_escape(pr.get("title", ""))
    pr_cell = f"#{number} {title}"
    patterns = labels_to_display or []

    badges: list[str] = [stack_badge] if stack_badge else []
    seen: set[str] = set()
    for label in pr.get("labels") or []:
        if not isinstance(label, dict):
            continue
        name = label.get("name")
        if not isinstance(name, str) or not name or name in seen:
            continue
        if any(fnmatchcase(name, pattern) for pattern in patterns):
            badges.append(_label_badge(name, label.get("color"), repo))
            seen.add(name)
    if not badges:
        return pr_cell
    return f"{pr_cell} · {' · '.join(badges)}"


FIRST_TIME_AUTHOR_ASSOCIATIONS = ("FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER")


def author_badge(
    pr: dict[str, Any],
    author: str,
    approver_logins: frozenset[str] = frozenset(),
) -> str:
    pr_author = pr.get("author") or {}
    # GitHub's author association and account type describe the PR author, so
    # they do not apply when a Copilot PR is shown under its human author.
    is_pr_author = (
        normalize_author_identity(author)
        == normalize_author_identity(actor_login(pr_author))
    )
    if is_unattended_author_login(author) or (
        is_pr_author and str(pr_author.get("type") or "").lower() == "bot"
    ):
        return "🤖"
    # Approver team listings include their child maintainer teams. Approvers are
    # also organization members; show only the more specific badge.
    if author.lower() in approver_logins:
        return "🛠️"
    if not is_pr_author:
        return ""
    association = pr.get("authorAssociation")
    if association == "MEMBER":
        return "🔭"
    if association in FIRST_TIME_AUTHOR_ASSOCIATIONS:
        return "🆕"
    return ""


def author_cell_text(
    pr: dict[str, Any],
    author: str,
    approver_logins: frozenset[str] = frozenset(),
) -> str:
    badge = author_badge(pr, author, approver_logins) if author else ""
    # Join login and badge with a non-breaking space so they never wrap apart.
    return f"{author}&nbsp;{badge}" if badge else author


def _draft_pr_section(
    drafts: list[dict[str, Any]],
    labels_to_display: list[str] | None = None,
    approver_logins: frozenset[str] = frozenset(),
    skip_drafts: bool = False,
    *,
    repo: str | None = None,
    display_facts: Mapping[int, DashboardFacts] | None = None,
    stack_badges: Mapping[int, str] | None = None,
) -> _PrSection | None:
    if not drafts:
        return None
    section = _PrSection(
        "## Draft pull requests",
        (
            "| PR | Author | Reviewers | CI | Conflicts | Draft age |",
            "|---|---|---|:---:|:---:|:---:|",
        ),
        [],
    )
    if skip_drafts:
        section.omitted = len(drafts)
        return section

    def draft_since(pr: dict[str, Any]) -> str:
        return pr.get("draftSince") or (pr.get("createdAt") if pr.get("isDraft") else None) or ""

    for pr in sorted(drafts, key=draft_since):
        facts = (display_facts or {}).get(pr["number"])
        author = (
            pr.get("effectiveAuthor")
            or (facts.author if facts is not None else "")
            or actor_login(pr.get("author") or {})
        )
        author_cell = author_cell_text(pr, author, approver_logins)
        draft_age = activity_age(parse_ts(draft_since(pr)))
        # GitHub autolinks same-repo PR numbers; avoid full URLs so large
        # dashboards can show more PRs before hitting the issue body limit.
        section.rows.append(
            f"| {_pr_cell_text(pr, labels_to_display, repo, (stack_badges or {}).get(pr['number'], ''))} "
            f"| {author_cell} | {_display_cells(facts)} | {draft_age} |"
        )
    return section


def render_draft_pr_section(
    prs: list[dict[str, Any]],
    labels_to_display: list[str] | None = None,
    approver_logins: frozenset[str] = frozenset(),
    *,
    repo: str | None = None,
    display_facts: Mapping[int, DashboardFacts] | None = None,
) -> list[str]:
    section = _draft_pr_section(
        [pr for pr in prs if pr.get("isDraft")], labels_to_display, approver_logins,
        repo=repo, display_facts=display_facts,
    )
    return section.lines() if section is not None else []


def ci_cell(facts: DashboardFacts) -> str:
    if (
        facts.ci_failing_count is None
        and facts.ci_maintainer_action_required_count is None
        and facts.ci_pending_count is None
    ):
        return "?"
    failing = (facts.ci_failing_count or 0) > 0
    write_access_required = (
        facts.ci_maintainer_action_required_count or 0
    ) > 0
    if failing and write_access_required:
        return "❌ 🔐"
    if failing:
        return "❌"
    if (facts.ci_pending_count or 0) > 0 and write_access_required:
        return "⏳ 🔐"
    if write_access_required:
        return "🔐"
    if (facts.ci_pending_count or 0) > 0:
        return "⏳"
    return "✅"


def conflicts_cell(facts: DashboardFacts) -> str:
    conflicts = facts.conflicts
    if conflicts == "yes":
        return "❌"
    if conflicts == "no":
        return "✅"
    return "?"


def _age_ts(facts: DashboardFacts) -> datetime | None:
    return parse_ts(facts.waiting_since or facts.last_activity_at)


def age_seconds(facts: DashboardFacts) -> int | None:
    return seconds_since(_age_ts(facts))


def age_cell(facts: DashboardFacts) -> str:
    return activity_age(_age_ts(facts))


WORD_JOINER = "\u2060"


def reviewer_icon(reviewer: ReviewerSummary) -> str:
    discussion_icons = []
    pending_review = reviewer.pending_review
    if pending_review:
        discussion_icons.append("⏳")
    if reviewer.unresolved_thread:
        discussion_icons.append("💬")
    if reviewer.top_level_feedback:
        discussion_icons.append("📌")
    if reviewer.changes_requested:
        discussion_icons.append("🔴")
        return WORD_JOINER.join(discussion_icons)
    if not pending_review and reviewer.approved:
        discussion_icons.append("✅")
    elif not pending_review and reviewer.approved_non_team:
        # A black/gray check distinguishes a non-code-owner approval from a
        # code-owner approval; only code-owner approvals count toward merge.
        discussion_icons.append("✔️")
    return WORD_JOINER.join(discussion_icons)


# Friendlier display names for bot reviewers whose login is verbose, keyed by
# the lowercased login so they match the same way the reviewer itself does.
REVIEWER_DISPLAY_NAMES = {
    login: "Copilot" for login in COPILOT_REVIEWER_LOGINS
}


def reviewer_display_name(login: str) -> str:
    return REVIEWER_DISPLAY_NAMES.get((login or "").strip().lower(), login)


COPILOT_REVIEWER_LOGIN = "copilot-pull-request-reviewer"


def copilot_review_pending(facts: DashboardFacts) -> bool:
    if not facts.copilot_review_outstanding:
        return False
    if facts.copilot_review_requested:
        return True
    return (
        facts.route_held_for_gates
        and facts.copilot_review_unreported
        and (
            facts.copilot_review_request_needed
            or facts.copilot_review_request_in_flight
        )
    )


def display_reviewers(facts: DashboardFacts) -> list[ReviewerSummary]:
    copilot_pending = copilot_review_pending(facts)
    reviewers = [
        reviewer
        for reviewer in facts.reviewers
        if not is_copilot_reviewer_login(reviewer.login)
        or reviewer.unresolved_thread
        or copilot_pending
    ]
    if not copilot_pending:
        return reviewers
    for reviewer in reviewers:
        if is_copilot_reviewer_login(reviewer.login):
            reviewers[reviewers.index(reviewer)] = replace(
                reviewer,
                pending_review=True,
            )
            return reviewers
    reviewers.append(ReviewerSummary(
        login=COPILOT_REVIEWER_LOGIN,
        pending_review=True,
    ))
    reviewers.sort(key=lambda reviewer: reviewer.login.lower())
    return reviewers


def reviewers_cell_text(facts: DashboardFacts) -> str:
    reviewers = display_reviewers(facts)
    if facts.pre_handoff_review_pending:
        bot_name = DASHBOARD_REVIEW_BOT_LOGIN.removesuffix("[bot]")
        for index, reviewer in enumerate(reviewers):
            if reviewer.login.lower() == DASHBOARD_REVIEW_BOT_LOGIN:
                reviewers[index] = replace(reviewer, login=bot_name, pending_review=True)
                break
        else:
            reviewers.append(ReviewerSummary(login=bot_name, pending_review=True))

    parts = []
    for reviewer in reviewers:
        login = markdown_escape(reviewer_display_name(reviewer.login))
        if not login:
            continue
        icon = reviewer_icon(reviewer)
        # Join name and icon with a non-breaking space so they never wrap apart.
        parts.append(f"{login}&nbsp;{icon}" if icon else login)
    return "<br>".join(parts)


def _display_cells(facts: DashboardFacts | None, *, missing: str = "?") -> str:
    if facts is None:
        return f"{missing} | {missing} | {missing}"
    return " | ".join(
        missing if cell == "?" else cell
        for cell in (reviewers_cell_text(facts), ci_cell(facts), conflicts_cell(facts))
    )


def _stack_badges(stack: NativeStack) -> dict[int, str]:
    return {
        member.number: (
            f"[Stack {position}/{len(stack.members)}]"
            f"(#user-content-native-stack-{stack.number})"
        )
        for position, member in enumerate(stack.members, start=1)
        if member.state == "open" and not member.merged
    }


def _stack_reference(
    stack: NativeStack,
    results: Mapping[int, StoredDashboardResult],
    display_facts: Mapping[int, DashboardFacts],
    repo: str | None,
    retained_drafts: frozenset[int],
) -> list[str]:
    lines = [
        # GitHub puts fragment targets under its sticky issue header and strips inline styles.
        f'<div id="native-stack-{stack.number}"><br><br></div>',
        "",
        f"### Native stack {stack.number}",
        "",
        "| Layer | PR | Status | Reviewers | CI | Conflicts |",
        "|:---:|---|---|---|:---:|:---:|",
    ]
    for position, member in reversed(list(enumerate(stack.members, start=1))):
        if member.state != "open" or member.merged:
            continue
        result = results.get(member.number)
        facts = display_facts.get(member.number)
        if member.is_draft or member.number in retained_drafts:
            status = "Draft"
        else:
            status = route_label(result.route.value) if result else "?"
            facts = result.facts if result else facts
        pr_link = (
            f"[#{member.number}](https://github.com/{repo}/pull/{member.number})"
            if repo else f"#{member.number}"
        )
        title = markdown_escape(member.title) if member.title else "?"
        lines.append(
            f"| {position}/{len(stack.members)} | {pr_link} {title} | {status} | "
            f"{_display_cells(facts)} |"
        )
    return [*lines, ""]


def render_pr_tables(
    prs: list[dict[str, Any]],
    results: Iterable[StoredDashboardResult],
    max_chars: int | None = ISSUE_BODY_MAX_CHARS,
    skip_drafts: bool = False,
    labels_to_display: list[str] | None = None,
    approver_logins: frozenset[str] = frozenset(),
    *,
    repo: str | None = None,
    stacks: tuple[NativeStack, ...] = (),
    display_facts: Mapping[int, DashboardFacts] | None = None,
    retained_drafts: frozenset[int] = frozenset(),
) -> str:
    if max_chars is not None and max_chars <= 0:
        raise ValueError("max_chars must be positive")
    results_by_number = {
        result.pr_number: result
        for result in results
    }
    display_facts = display_facts or {}
    references = [
        stack for stack in stacks
        if any(
            member.state == "open" and not member.merged
            for member in stack.members
        )
    ]
    stack_badges = {
        number: badge
        for stack in references
        for number, badge in _stack_badges(stack).items()
    }
    source_url = "https://github.com/open-telemetry/shared-workflows/blob/main/.github/scripts/pull-request-dashboard/dashboard.py"
    author_note = (
        "Author column: 🆕 first-time contributor · 🔭 open-telemetry member · "
        "🛠️ approver or maintainer · 🤖 bot."
    )
    reviewers_note = (
        "Reviewers column: ✅ active approval · ✔️ active approval (non-code-owner) · "
        "⏳ review pending · 💬 unresolved feedback from reviewer · "
        "📌 top-level feedback needs author action · "
        "🔴 changes requested."
    )
    ci_note = (
        "CI column: ✅ passing · ⏳ running · ❌ failing · "
        "🔐 workflow action required."
    )
    by_route: dict[str, list[dict[str, Any]]] = {}
    drafts: list[dict[str, Any]] = []
    for pr in prs:
        if pr.get("isDraft") or pr["number"] in retained_drafts:
            drafts.append(pr)
            continue
        res = results_by_number.get(pr["number"])
        if res is not None:
            route = res.route.value
        elif is_maintenance_bot_author(actor_login(pr.get("author"))):
            route = DashboardRoute.APPROVER.value
        else:
            route = DashboardRoute.UNKNOWN.value
        if route not in ROUTE_ORDER:
            route = "unknown"
        by_route.setdefault(route, []).append(pr)

    def row_sort_key(pr: dict[str, Any]) -> tuple[int, int]:
        res = results_by_number.get(pr["number"])
        facts = res.facts if res is not None else DashboardFacts()
        activity = age_seconds(facts)
        return (activity if activity is not None else -1, pr["number"])

    sections: list[_PrSection] = []
    for route in ROUTE_ORDER:
        rows = by_route.get(route) or []
        if not rows:
            continue
        rows.sort(key=row_sort_key, reverse=True)
        section = _PrSection(
            f"## {route_label(route)}",
            (
                "| PR | Author | Reviewers | CI | Conflicts | Age |",
                "|---|---|---|:---:|:---:|:---:|",
            ),
            [],
        )
        for pr in rows:
            number = pr["number"]
            res = results_by_number.get(number)
            facts = res.facts if res is not None else display_facts.get(number)
            awaiting_evaluation = res is None and route == DashboardRoute.APPROVER.value
            missing = "⏳" if awaiting_evaluation else "?"
            author = author_cell_text(
                pr,
                (facts.author if facts is not None else "") or actor_login(pr.get("author") or {}),
                approver_logins,
            )
            activity_cell = (
                age_cell(facts) if facts is not None and (res is not None or awaiting_evaluation)
                else "?"
            )
            if activity_cell == "?":
                activity_cell = missing
            # GitHub autolinks same-repo PR numbers; avoid full URLs so large
            # dashboards can show more PRs before hitting the issue body limit.
            pr_cell = _pr_cell_text(
                pr, labels_to_display, repo, stack_badges.get(number, ""),
            )
            section.rows.append(
                f"| {pr_cell} | {author} | {_display_cells(facts, missing=missing)} | {activity_cell} |"
            )
        sections.append(section)

    draft_section = _draft_pr_section(
        drafts, labels_to_display, approver_logins, skip_drafts, repo=repo,
        display_facts=display_facts, stack_badges=stack_badges,
    )
    if draft_section is not None:
        sections.append(draft_section)
    truncated = any(section.omitted for section in sections)

    def intro_lines() -> list[str]:
        draft_note = (
            "All drafts are omitted to fit GitHub's issue-body limit."
            if draft_section is not None and not draft_section.rows
            else "Draft PRs are listed separately."
        )
        grouping_note = (
            f"Open non-draft PRs grouped by who is expected to act next. {draft_note} The grouping is "
            f"partly performed by an LLM ([source]({source_url})) and could contain mistakes."
        )
        lines = [
            "> [!NOTE]",
            f"> {grouping_note}",
            ">",
            f"> {author_note}",
            ">",
            f"> {reviewers_note}",
            ">",
            f"> {ci_note}",
            ">",
            "> For maintenance bot PRs awaiting their first evaluation, ⏳ in an unavailable cell "
            "means evaluation is pending, not that checks are running.",
            "",
        ]
        if truncated:
            lines.extend([
                "> [!WARNING]",
                "> This dashboard is truncated to fit GitHub's issue-body limit. "
                "Sections are trimmed from bottom to top. "
                "The longest-waiting PRs in each section are kept.",
                "",
            ])
        return lines

    def markdown() -> str:
        lines = intro_lines()
        for section in sections:
            lines.extend(section.lines())
        if references:
            lines.extend(["<details>", "<summary>PR stack reference</summary>", ""])
            for stack in references:
                lines.extend(_stack_reference(
                    stack, results_by_number, display_facts, repo, retained_drafts,
                ))
            lines.extend(["</details>", ""])
        return "\n".join(lines) + "\n"

    body = markdown()
    while references and max_chars is not None and len(body) > max_chars:
        removed = references.pop()
        for badge in _stack_badges(removed).values():
            for section in sections:
                section.rows = [
                    row.replace(f" · {badge}", "") for row in section.rows
                ]
        body = markdown()
    if max_chars is None or len(body) <= max_chars:
        return body

    intro_chars = sum(len(line) + 1 for line in intro_lines())
    truncated = True
    new_intro_chars = sum(len(line) + 1 for line in intro_lines())
    body_chars = len(body) + new_intro_chars - intro_chars
    intro_chars = new_intro_chars
    for section in reversed(sections):
        while section.rows and body_chars > max_chars:
            body_chars -= section.trim_last_row()
            new_intro_chars = sum(len(line) + 1 for line in intro_lines())
            body_chars += new_intro_chars - intro_chars
            intro_chars = new_intro_chars
        if body_chars <= max_chars:
            break

    body = markdown()
    if len(body) > max_chars:
        raise RuntimeError(
            f"dashboard headings and omission notices exceed the {max_chars}-character limit"
        )
    return body
