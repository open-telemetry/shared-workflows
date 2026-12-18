from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import re
import unittest
from unittest.mock import Mock, patch

from dashboard_contracts import DashboardRoute, StoredDashboardResult
from dashboard_test_support import (
    dashboard_facts,
    stored_dashboard_result,
)
from render import (
    ISSUE_BODY_MAX_CHARS,
    author_cell_text,
    ci_cell,
    render_draft_pr_section,
    render_pr_tables,
    reviewers_cell_text,
)
from route_presentation import ROUTE_ORDER, route_label
from native_stacks import NativeStack, NativeStackMember


class DashboardSizingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("render.activity_age", return_value="1d"))

    def test_more_than_100_rows_and_drafts_are_shown_when_the_body_fits(self) -> None:
        prs = [
            {"number": number, "title": "Feature", "isDraft": False}
            for number in range(1, 151)
        ] + [{"number": 151, "title": "Draft", "isDraft": True}]
        results = tuple(stored_dashboard_result(number) for number in range(1, 151))

        full = render_pr_tables(prs, results, max_chars=None)
        markdown = render_pr_tables(prs, results)

        self.assertEqual(full, markdown)
        self.assertLess(len(markdown), ISSUE_BODY_MAX_CHARS)
        self.assertEqual(151, len(re.findall(r"^\| #\d+ ", markdown, re.MULTILINE)))
        self.assertNotIn("[!WARNING]", markdown)
        self.assertNotIn("not shown", markdown)

    def test_actual_character_limit_with_unicode_and_escaped_markdown(self) -> None:
        for offset in (-1, 0, 1):
            with self.subTest(offset=offset):
                prs = [{
                    "number": 1,
                    "title": "日本語 🧪 & | [x]",
                    "isDraft": False,
                }]
                results = (stored_dashboard_result(1),)
                full = render_pr_tables(prs, results, max_chars=None)
                prs[0]["title"] += "x" * (ISSUE_BODY_MAX_CHARS + offset - len(full))
                full = render_pr_tables(prs, results, max_chars=None)
                markdown = render_pr_tables(prs, results)

                self.assertEqual(ISSUE_BODY_MAX_CHARS + offset, len(full))
                self.assertGreater(len(full.encode("utf-8")), ISSUE_BODY_MAX_CHARS)
                self.assertLessEqual(len(markdown), ISSUE_BODY_MAX_CHARS)
                if offset <= 0:
                    self.assertEqual(full, markdown)
                    self.assertNotIn("[!WARNING]", markdown)
                else:
                    self.assertNotIn("| #1 ", markdown)
                    self.assertIn("## Waiting on authors (1)\n\n_More 1 PR not shown_", markdown)
                    self.assertIn("[!WARNING]", markdown)

    def test_trims_sections_and_rows_in_reverse_display_order(self) -> None:
        prs = []
        results = []
        routes = [route for route in ROUTE_ORDER if route != "transient-failure"]
        for index, route in enumerate(routes):
            for number in (index * 2 + 1, index * 2 + 2):
                prs.append({
                    "number": number,
                    "title": "x" * 1000,
                    "isDraft": False,
                })
                if route != "unknown":
                    results.append(stored_dashboard_result(
                        number,
                        route,
                        facts=dashboard_facts(
                            waiting_since=f"2026-07-{number:02d}T00:00:00Z",
                        ),
                    ))
        prs.extend([
            {
                "number": number,
                "title": "x" * 1000,
                "isDraft": True,
                "draftSince": f"2026-07-{number:02d}T00:00:00Z",
            }
            for number in (9, 10)
        ])
        prs.reverse()
        original_prs = deepcopy(prs)
        full = render_pr_tables(prs, results, max_chars=None)
        visible_counts = set()

        for budget in range(1500, len(full) + 500, 250):
            with self.subTest(budget=budget):
                markdown = render_pr_tables(prs, results, max_chars=budget)
                visible = [
                    int(number)
                    for number in re.findall(r"^\| #(\d+) ", markdown, re.MULTILINE)
                ]
                visible_counts.add(len(visible))
                self.assertEqual([1, 2, 3, 4, 5, 6, 8, 7, 9, 10][:len(visible)], visible)
                self.assertLessEqual(len(markdown), budget)
                for route in routes:
                    self.assertIn(f"## {route_label(route)} (2)\n", markdown)
                self.assertIn("## Draft pull requests (2)\n", markdown)
                omitted = sum(
                    int(count)
                    for count in re.findall(r"_More (\d+) PRs? not shown_", markdown)
                )
                self.assertEqual(10 - len(visible), omitted)
                self.assertEqual(len(visible) < 10, "[!WARNING]" in markdown)
        self.assertEqual(set(range(11)), visible_counts)
        self.assertEqual(original_prs, prs)

    def test_partial_draft_section_keeps_the_oldest_time_in_draft(self) -> None:
        prs = [
            {
                "number": 1,
                "title": "x" * 1000,
                "isDraft": True,
                "draftSince": "2026-07-10T00:00:00Z",
                "createdAt": "2026-07-01T00:00:00Z",
            },
            {
                "number": 2,
                "title": "x" * 1000,
                "isDraft": True,
                "draftSince": "2026-07-01T00:00:00Z",
                "createdAt": "2026-07-02T00:00:00Z",
            },
        ]
        full = render_pr_tables(prs, (), max_chars=None)

        markdown = render_pr_tables(prs, (), max_chars=len(full) - 1)

        self.assertNotIn("| #1 ", markdown)
        self.assertIn("| #2 ", markdown)
        self.assertIn("_More 1 PR not shown_", markdown)
        self.assertNotIn("All drafts are omitted", markdown)
        self.assertLessEqual(len(markdown), len(full) - 1)

    def test_fully_omitted_drafts_keep_their_count_without_an_empty_table(self) -> None:
        prs = [
            {"number": number, "title": "x" * 1000, "isDraft": True}
            for number in range(1, 13)
        ]

        markdown = render_pr_tables(prs, (), max_chars=1500)

        self.assertIn("All drafts are omitted to fit GitHub's issue-body limit.", markdown)
        self.assertIn("## Draft pull requests (12)\n\n_More 12 PRs not shown_", markdown)
        self.assertNotIn("| PR | Author | Draft age |", markdown)
        self.assertNotIn("| #", markdown)
        self.assertLessEqual(len(markdown), 1500)

    def test_waiting_age_fallback_ties_and_unknown_ages_preserve_sorting(self) -> None:
        prs = [
            {"number": number, "title": "x" * 1000, "isDraft": False}
            for number in range(1, 6)
        ]
        results = (
            stored_dashboard_result(1, facts=dashboard_facts(
                waiting_since="2026-07-01T00:00:00Z",
                last_activity_at="2026-07-03T00:00:00Z",
            )),
            stored_dashboard_result(2, facts=dashboard_facts(
                waiting_since="2026-07-01T00:00:00Z",
            )),
            stored_dashboard_result(3, facts=dashboard_facts(
                waiting_since="2026-07-02T00:00:00Z",
                last_activity_at="2026-06-01T00:00:00Z",
            )),
            stored_dashboard_result(4),
            stored_dashboard_result(5, facts=dashboard_facts(
                last_activity_at="2026-06-30T00:00:00Z",
            )),
        )
        now = datetime(2026, 11, 3, tzinfo=timezone.utc)
        with patch(
            "render.seconds_since",
            side_effect=lambda ts: int((now - ts).total_seconds()) if ts else None,
        ):
            full = render_pr_tables(prs, results, max_chars=None)
            markdown = render_pr_tables(prs, results, max_chars=len(full) - 1100)

        self.assertEqual(
            ["5", "2", "1"],
            re.findall(r"^\| #(\d+) ", markdown, re.MULTILINE),
        )
        self.assertIn("_More 2 PRs not shown_", markdown)
        self.assertLessEqual(len(markdown), len(full) - 1100)

    def test_warning_and_footer_overhead_is_included_in_the_budget(self) -> None:
        prs = [
            {"number": number, "title": "Small", "isDraft": False}
            for number in range(1, 21)
        ]
        results = tuple(stored_dashboard_result(number) for number in range(1, 21))
        full = render_pr_tables(prs, results, max_chars=None)

        markdown = render_pr_tables(prs, results, max_chars=len(full) - 1)

        self.assertLessEqual(len(markdown), len(full) - 1)
        self.assertIn("[!WARNING]", markdown)
        self.assertGreater(
            int(re.search(r"_More (\d+) PRs not shown_", markdown).group(1)),
            1,
        )

    def test_impossible_budget_fails_explicitly(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "headings and omission notices exceed"):
            render_pr_tables([], (), max_chars=1)
        for budget in (0, -1):
            with self.subTest(budget=budget):
                with self.assertRaisesRegex(ValueError, "max_chars must be positive"):
                    render_pr_tables([], (), max_chars=budget)


class RenderTest(unittest.TestCase):
    def test_permission_owned_check_action_has_a_distinct_ci_icon(self) -> None:
        self.assertEqual(
            "🔐",
            ci_cell(dashboard_facts(
                ci_failing_count=0,
                ci_maintainer_action_required_count=1,
                ci_pending_count=0,
            )),
        )

    def test_pending_check_and_permission_action_show_both_icons(self) -> None:
        self.assertEqual(
            "⏳ 🔐",
            ci_cell(dashboard_facts(
                ci_failing_count=0,
                ci_maintainer_action_required_count=1,
                ci_pending_count=1,
            )),
        )

    def test_mixed_failure_and_permission_action_shows_both_icons(self) -> None:
        self.assertEqual(
            "❌ 🔐",
            ci_cell(dashboard_facts(
                ci_failing_count=1,
                ci_maintainer_action_required_count=1,
                ci_pending_count=0,
            )),
        )

    def test_ci_legend_explains_write_access_icon(self) -> None:
        markdown = render_pr_tables([], ())

        self.assertIn(
            "CI column: ✅ passing · ⏳ running · ❌ failing · "
            "🔐 workflow action required.",
            markdown,
        )

    def test_reviewer_legend_includes_top_level_feedback(self) -> None:
        markdown = render_pr_tables([], ())

        self.assertIn(
            "⏳ review pending · 💬 unresolved feedback from reviewer · "
            "📌 top-level feedback needs author action · 🔴 changes requested.",
            markdown,
        )

    def test_human_rereview_replaces_the_previous_approval_badge(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{
                "login": "reviewer",
                "approved": True,
                "pending_review": True,
            }],
        ))

        self.assertEqual("reviewer&nbsp;⏳", cell)

    def test_human_rereview_keeps_the_changes_requested_badge(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{
                "login": "reviewer",
                "changes_requested": True,
                "pending_review": True,
            }],
        ))

        self.assertEqual("reviewer&nbsp;⏳\u2060🔴", cell)

    def test_pending_dashboard_review_appears_without_a_github_review_request(self) -> None:
        facts = dashboard_facts(
            pre_handoff_review_since="2026-07-01T00:00:00Z",
            pre_handoff_review_pending=True,
        )

        self.assertEqual("otelbot&nbsp;⏳", reviewers_cell_text(facts))
        self.assertEqual("", reviewers_cell_text(facts.with_changes(pre_handoff_review_pending=False)))

    def test_pending_dashboard_review_keeps_existing_bot_feedback_in_one_entry(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[
                {"login": "otelbot[bot]", "unresolved_thread": True},
                {"login": "reviewer", "approved": True},
            ],
            pre_handoff_review_pending=True,
        ))

        self.assertEqual("otelbot&nbsp;⏳\u2060💬<br>reviewer&nbsp;✅", cell)

    def test_copilot_without_unresolved_feedback_is_hidden(self) -> None:
        for login in (
            "copilot",
            "Copilot",
            "copilot[bot]",
            "copilot-pull-request-reviewer",
            "copilot-pull-request-reviewer[bot]",
        ):
            for status in (
                {},
                {"approved": True},
                {"approved_non_team": True},
                {"changes_requested": True},
                {"top_level_feedback": True},
                {"pending_review": True},
            ):
                with self.subTest(login=login, status=status):
                    cell = reviewers_cell_text(dashboard_facts(
                        reviewers=[
                            {"login": login, **status},
                            {"login": "reviewer"},
                        ],
                        copilot_review_exists=True,
                    ))

                    self.assertEqual("reviewer", cell)

    def test_copilot_with_unresolved_feedback_remains_visible(self) -> None:
        for login in (
            "copilot",
            "Copilot",
            "copilot[bot]",
            "copilot-pull-request-reviewer",
            "copilot-pull-request-reviewer[bot]",
        ):
            with self.subTest(login=login):
                cell = reviewers_cell_text(dashboard_facts(
                    reviewers=[{"login": login, "unresolved_thread": True}],
                ))

                self.assertEqual("Copilot&nbsp;💬", cell)

    def test_copilot_is_hidden_after_its_last_thread_is_resolved(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "copilot-pull-request-reviewer"}],
            copilot_review_exists=True,
            copilot_review_outstanding=True,
        ))

        self.assertEqual("", cell)

    def test_requested_copilot_review_is_listed_as_pending(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "reviewer", "approved": True}],
            copilot_review_outstanding=True,
            copilot_review_requested=True,
        ))

        self.assertEqual("Copilot&nbsp;⏳<br>reviewer&nbsp;✅", cell)

    def test_requested_copilot_review_keeps_its_entry_without_open_feedback(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "Copilot"}],
            copilot_review_exists=True,
            copilot_review_outstanding=True,
            copilot_review_requested=True,
        ))

        self.assertEqual("Copilot&nbsp;⏳", cell)

    def test_requested_copilot_review_on_an_ungated_branch_is_not_pending(self) -> None:
        # Nothing holds the pull request there, and a requested human reviewer
        # who has not responded is left off the row, so Copilot gets no row
        # either. The gate is what makes the wait someone's turn.
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[
                {"login": "copilot-pull-request-reviewer"},
                {"login": "reviewer", "approved": True},
            ],
            copilot_review_outstanding=False,
            copilot_review_requested=True,
        ))

        self.assertEqual("reviewer&nbsp;✅", cell)

    def test_requested_copilot_review_marks_its_existing_entry(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{
                "login": "copilot-pull-request-reviewer",
                "unresolved_thread": True,
            }],
            copilot_review_outstanding=True,
            copilot_review_requested=True,
        ))

        self.assertEqual("Copilot&nbsp;⏳\u2060💬", cell)

    def test_requested_copilot_review_marks_its_short_login_entry(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "copilot", "unresolved_thread": True}],
            copilot_review_outstanding=True,
            copilot_review_requested=True,
        ))

        self.assertEqual("Copilot&nbsp;⏳\u2060💬", cell)

    def test_requested_copilot_review_marks_its_api_cased_entry(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "Copilot", "unresolved_thread": True}],
            copilot_review_outstanding=True,
            copilot_review_requested=True,
        ))

        self.assertEqual("Copilot&nbsp;⏳\u2060💬", cell)

    def test_stale_copilot_review_without_a_request_is_not_pending(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "reviewer", "approved": True}],
            copilot_review_outstanding=True,
            copilot_review_exists=True,
            copilot_review_unreported=True,
            route_held_for_gates=True,
        ))

        self.assertEqual("reviewer&nbsp;✅", cell)

    def test_held_pr_shows_copilot_before_github_reports_the_rereview_request(self) -> None:
        for request_status in (
            {"copilot_review_request_needed": True},
            {"copilot_review_request_in_flight": True},
        ):
            with self.subTest(request_status=request_status):
                cell = reviewers_cell_text(dashboard_facts(
                    reviewers=[{"login": "reviewer", "approved": True}],
                    copilot_review_exists=True,
                    copilot_review_outstanding=True,
                    copilot_review_unreported=True,
                    route_held_for_gates=True,
                    **request_status,
                ))

                self.assertEqual("Copilot&nbsp;⏳<br>reviewer&nbsp;✅", cell)

    def test_held_pr_awaiting_the_first_review_request_is_pending(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "reviewer", "approved": True}],
            copilot_review_outstanding=True,
            copilot_review_unreported=True,
            copilot_review_request_needed=True,
            route_held_for_gates=True,
        ))

        self.assertEqual("Copilot&nbsp;⏳<br>reviewer&nbsp;✅", cell)

    def test_unheld_pr_awaiting_the_first_review_is_not_pending(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "reviewer", "approved": True}],
            copilot_review_outstanding=True,
            copilot_review_unreported=True,
            copilot_review_request_needed=True,
        ))

        self.assertEqual("reviewer&nbsp;✅", cell)

    def test_held_pr_without_a_deliverable_first_review_request_is_not_pending(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "reviewer", "approved": True}],
            copilot_review_outstanding=True,
            copilot_review_unreported=True,
            copilot_review_request_limit_reason="requests",
            route_held_for_gates=True,
        ))

        self.assertEqual("reviewer&nbsp;✅", cell)

    def test_pr_held_only_by_unsettled_checks_is_not_copilot_pending(self) -> None:
        # Unsettled checks hold a route too, so the hold alone would put Copilot
        # on every row of a repository the gate does not cover.
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "reviewer", "approved": True}],
            copilot_review_requested=False,
            copilot_review_exists=False,
            copilot_review_outstanding=False,
            required_checks_settled=False,
            route_held_for_gates=True,
        ))

        self.assertEqual("reviewer&nbsp;✅", cell)

    def test_clean_copilot_review_is_not_listed_as_pending(self) -> None:
        cell = reviewers_cell_text(dashboard_facts(
            reviewers=[{"login": "reviewer", "approved": True}],
            copilot_review_requested=False,
            copilot_review_exists=True,
        ))

        self.assertEqual("reviewer&nbsp;✅", cell)

    def test_dashboard_does_not_claim_approvers_can_force_refresh(self) -> None:
        markdown = render_pr_tables([], {})

        self.assertNotIn("force a refresh", markdown)

    def test_only_known_maintenance_bots_get_a_reviewer_fallback(self) -> None:
        for login, heading, placeholder in (
            ("opentelemetrybot", "Waiting on reviewers", "⏳"),
            ("dependabot[bot]", "Waiting on reviewers", "⏳"),
            ("other[bot]", "Unknown", "?"),
            ("renovate", "Unknown", "?"),
        ):
            with self.subTest(login=login):
                markdown = render_pr_tables(
                    [{"number": 7, "title": "Update", "author": {"login": login}}],
                    (),
                )

                self.assertIn(f"## {heading} (1)\n\n", markdown)
                row = next(line for line in markdown.splitlines() if line.startswith("| #7 "))
                self.assertEqual([placeholder] * 4, [cell.strip() for cell in row.split("|")[3:7]])

    @patch("render.activity_age", side_effect=lambda value: value.isoformat())
    def test_maintenance_bot_fallback_preserves_available_display_facts(self, _activity_age) -> None:
        markdown = render_pr_tables(
            [{"number": 7, "title": "Update", "author": {"login": "opentelemetrybot"}}],
            (),
            display_facts={7: dashboard_facts(
                reviewers=[{"login": "reviewer", "approved": True}],
                ci_failing_count=1,
                last_activity_at="2026-07-01T00:00:00Z",
            )},
        )

        self.assertIn("| reviewer&nbsp;✅ | ❌ | ⏳ | 2026-07-01T00:00:00+00:00 |", markdown)
        self.assertIn("means evaluation is pending, not that checks are running.", markdown)

    def test_stored_results_take_precedence_over_the_maintenance_bot_fallback(self) -> None:
        pr = {"number": 7, "title": "Update", "author": {"login": "opentelemetrybot"}}
        for route, heading in (
            (DashboardRoute.MAINTAINER, "Waiting on maintainers"),
            (DashboardRoute.UNKNOWN, "Unknown"),
            (DashboardRoute.TRANSIENT_FAILURE, "Transient GitHub failure retrieving PR data"),
        ):
            with self.subTest(route=route):
                result = (
                    # The storage contract rejects failures; test renderer precedence separately.
                    Mock(spec=StoredDashboardResult, pr_number=7, route=route, facts=dashboard_facts())
                    if route.is_failure
                    else stored_dashboard_result(7, route)
                )
                markdown = render_pr_tables([pr], (result,))

                self.assertIn(f"## {heading} (1)\n\n", markdown)
                self.assertNotIn("## Waiting on reviewers", markdown)
                self.assertIn("| opentelemetrybot&nbsp;🤖 |  | ? | ? | ? |", markdown)

    def test_maintenance_bot_drafts_stay_in_the_draft_section(self) -> None:
        for is_draft, retained_drafts in ((True, frozenset()), (False, frozenset({7}))):
            with self.subTest(is_draft=is_draft):
                markdown = render_pr_tables(
                    [{
                        "number": 7,
                        "title": "Update",
                        "author": {"login": "opentelemetrybot"},
                        "isDraft": is_draft,
                    }],
                    (),
                    retained_drafts=retained_drafts,
                )

                self.assertIn("## Draft pull requests (1)\n\n", markdown)
                self.assertNotIn("## Waiting on reviewers", markdown)

    def test_renders_matching_labels_inline_without_filtering_prs(self) -> None:
        prs = [
            {
                "number": 123,
                "title": "Feature",
                "author": {"login": "author"},
                "isDraft": False,
                "labels": [
                    {"name": "size/L", "color": "5319e7"},
                    {"name": "breaking change", "color": "b60205"},
                    {"name": "documentation", "color": "0075ca"},
                    {"name": "size/L", "color": "5319e7"},
                    {"name": "Size/XL", "color": "5319e7"},
                    {"name": 'danger | [x] <tag> & @owner "quoted"', "color": "a11b22"},
                    {"name": "uncolored", "color": "bad&style=plastic"},
                ],
            },
            {
                "number": 124,
                "title": "Documentation",
                "author": {"login": "author"},
                "isDraft": False,
                "labels": [{"name": "documentation", "color": "0075ca"}],
            },
        ]
        results = (
            stored_dashboard_result(123),
            stored_dashboard_result(124),
        )

        markdown = render_pr_tables(
            prs,
            results,
            labels_to_display=["size/*", "size/L", "breaking change", "danger*", "uncolored"],
            repo="open-telemetry/example",
        )

        self.assertIn(
            '#123 Feature · <a href="https://github.com/open-telemetry/example/pulls?'
            'q=is%3Apr+is%3Aopen+label%3A%22size%2FL%22">'
            '<img align="texttop" alt="size/L" src="https://img.shields.io/static/v1?'
            'label=&amp;message=size%2FL&amp;color=5319e7&amp;style=flat"></a>'
            ' · <a href="https://github.com/open-telemetry/example/pulls?'
            'q=is%3Apr+is%3Aopen+label%3A%22breaking+change%22">'
            '<img align="texttop" alt="breaking change" src="https://img.shields.io/static/v1?'
            'label=&amp;message=breaking+change&amp;color=b60205&amp;style=flat"></a>'
            ' · <a href="https://github.com/open-telemetry/example/pulls?q=is%3Apr+is%3Aopen+label%3A%22'
            'danger+%7C+%5Bx%5D+%3Ctag%3E+%26+%40owner+%5C%22quoted%5C%22%22">'
            '<img align="texttop" alt="danger &#124; [x] &lt;tag&gt; &amp; @owner &quot;quoted&quot;"'
            ' src="https://img.shields.io/static/v1?label=&amp;message='
            'danger+%7C+%5Bx%5D+%3Ctag%3E+%26+%40owner+%22quoted%22&amp;color=a11b22&amp;style=flat"></a>'
            " · [uncolored](https://github.com/open-telemetry/example/pulls?"
            "q=is%3Apr+is%3Aopen+label%3A%22uncolored%22)",
            markdown,
        )
        self.assertEqual(1, markdown.count('alt="size/L"'))
        self.assertNotIn('alt="Size/XL"', markdown)
        self.assertNotIn('alt="documentation"', markdown)
        self.assertIn("#124 Documentation", markdown)

    def test_renders_matching_labels_on_draft_prs(self) -> None:
        markdown = render_pr_tables(
            [
                {
                    "number": 125,
                    "title": "Work in progress",
                    "author": {"login": "author"},
                    "isDraft": True,
                    "labels": [{"name": "size/S", "color": "0075ca"}],
                },
            ],
            (),
            labels_to_display=["size/*"],
            repo="open-telemetry/example",
        )

        self.assertIn(
            '| #125 Work in progress · <a href="https://github.com/open-telemetry/example/pulls?'
            'q=is%3Apr+is%3Aopen+label%3A%22size%2FS%22">'
            '<img align="texttop" alt="size/S" src="https://img.shields.io/static/v1?'
            'label=&amp;message=size%2FS&amp;color=0075ca&amp;style=flat"></a>'
            " | author |",
            markdown,
        )

    @patch("render.activity_age", side_effect=lambda value: value.isoformat())
    def test_renders_and_sorts_time_in_draft(self, activity_age) -> None:
        lines = render_draft_pr_section([
            {
                "number": 2,
                "title": "Newer draft",
                "author": {"login": "author"},
                "isDraft": True,
                "createdAt": "2026-07-01T00:00:00Z",
                "draftSince": "2026-07-17T00:00:00Z",
            },
            {
                "number": 1,
                "title": "Older draft",
                "author": {"login": "author"},
                "isDraft": True,
                "createdAt": "2026-07-02T00:00:00Z",
                "draftSince": "2026-07-10T00:00:00Z",
            },
        ])

        markdown = "\n".join(lines)
        self.assertIn("| PR | Author | Reviewers | CI | Conflicts | Draft age |", markdown)
        self.assertLess(markdown.index("#1 Older draft"), markdown.index("#2 Newer draft"))
        self.assertIn("2026-07-10T00:00:00+00:00", markdown)
        self.assertIn("2026-07-17T00:00:00+00:00", markdown)
        self.assertEqual(2, activity_age.call_count)

    def test_native_stack_badges_and_tip_first_reference_share_draft_facts(self) -> None:
        prs = [
            {"number": 2, "title": "Ready", "isDraft": False},
            {"number": 3, "title": "Draft", "isDraft": True},
        ]
        stack = NativeStack(21885, (
            NativeStackMember(1, "closed", False, True, "Merged | base"),
            NativeStackMember(2, "closed", False, False, "<Closed>"),
            NativeStackMember(3, "open", True, False, "Draft"),
            NativeStackMember(4, "open", False, False, "Ready"),
        ))
        facts = dashboard_facts(
            reviewers=[{"login": "reviewer", "approved": True}],
            ci_failing_count=1, ci_pending_count=0, conflicts="yes",
        )

        markdown = render_pr_tables(
            [{"number": 4, "title": "Ready"}, prs[1]],
            (stored_dashboard_result(4),), stacks=(stack,),
            display_facts={3: facts}, repo="owner/repo",
        )

        self.assertIn("[Stack 4/4](#user-content-native-stack-21885)", markdown)
        self.assertIn("[Stack 3/4](#user-content-native-stack-21885)", markdown)
        self.assertEqual(1, markdown.count("<details>"))
        self.assertIn(
            '<div id="native-stack-21885"><br><br></div>\n\n'
            "### Native stack 21885\n\n| Layer | PR | Status | Reviewers | CI | Conflicts |",
            markdown,
        )
        self.assertLess(markdown.index("## Draft pull requests"), markdown.index("<details>"))
        self.assertNotIn("Merged", markdown)
        self.assertNotIn("Closed", markdown)
        self.assertNotIn("| 1/4 |", markdown)
        self.assertNotIn("| 2/4 |", markdown)
        self.assertLess(markdown.index("| 4/4 |"), markdown.index("| 3/4 |"))
        self.assertIn("Ready | Waiting on authors |", markdown)
        self.assertEqual(2, markdown.count("reviewer&nbsp;✅ | ❌ | ❌"))

    def test_closed_stack_member_in_stale_open_list_has_no_badge_or_reference(self) -> None:
        stack = NativeStack(50, (
            NativeStackMember(1, "closed", True, False, "Closed"),
            NativeStackMember(2, "open", False, False, "Ready"),
        ))
        markdown = render_pr_tables(
            [{"number": 1, "isDraft": True}, {"number": 2}],
            (), stacks=(stack,),
        )
        self.assertNotIn("[Stack 1/2]", markdown)
        self.assertNotIn("| 1/2 |", markdown)
        self.assertIn("[Stack 2/2]", markdown)

    def test_open_stack_member_without_accepted_result_remains_in_reference(self) -> None:
        stack = NativeStack(50, (
            NativeStackMember(1, "open", False, False, "Pending result"),
            NativeStackMember(2, "open", False, False, "Ready"),
        ))
        markdown = render_pr_tables(
            [{"number": 2, "title": "Ready"}], (stored_dashboard_result(2),),
            stacks=(stack,), display_facts={1: dashboard_facts(ci_failing_count=1)},
            repo="owner/repo",
        )
        self.assertIn("| 1/2 | [#1](https://github.com/owner/repo/pull/1) Pending result | ? |", markdown)
        self.assertIn("| 2/2 |", markdown)

    def test_stack_reference_uses_the_retained_draft_status(self) -> None:
        stack = NativeStack(50, (
            NativeStackMember(1, "open", False, False, "Former draft"),
        ))
        markdown = render_pr_tables(
            [{"number": 1, "title": "Former draft", "createdAt": "2026-07-01T00:00:00Z"}],
            (), stacks=(stack,), retained_drafts=frozenset({1}),
        )

        self.assertIn("## Draft pull requests (1)", markdown)
        self.assertIn("| 1/1 | #1 Former draft | Draft |", markdown)
        self.assertIn(" |  | ? | ? | ? | ? |", markdown)

    def test_stack_references_trim_before_action_rows_without_dangling_badges(self) -> None:
        prs = [{"number": number, "title": "Ready"} for number in (1, 2)]
        results = tuple(stored_dashboard_result(number) for number in (1, 2))
        stacks = tuple(
            NativeStack(100 + number, (
                NativeStackMember(number, "open", False, False, "x" * 1000),
            ))
            for number in (1, 2)
        )
        plain = render_pr_tables(prs, results, repo="owner/repo", max_chars=None)
        full = render_pr_tables(prs, results, stacks=stacks, repo="owner/repo", max_chars=None)
        partial = render_pr_tables(
            prs, results, stacks=stacks, repo="owner/repo", max_chars=len(full) - 1,
        )
        self.assertIn('id="native-stack-101"', partial)
        self.assertNotIn("native-stack-102", partial)
        self.assertEqual(2, len(re.findall(r"^\| #\d+ ", partial, re.MULTILINE)))
        self.assertEqual(
            plain,
            render_pr_tables(
                prs, results, stacks=stacks, repo="owner/repo", max_chars=len(plain),
            ),
        )

    def test_draft_without_display_metadata_does_not_imply_clear_status(self) -> None:
        markdown = render_pr_tables([{"number": 1, "isDraft": True}], ())
        self.assertIn("| ? | ? | ? |", markdown)

    def test_author_legend_explains_badges(self) -> None:
        markdown = render_pr_tables([], ())

        self.assertIn(
            "Author column: 🆕 first-time contributor · 🔭 open-telemetry member · "
            "🛠️ approver or maintainer · 🤖 bot.",
            markdown,
        )

    def test_author_badges(self) -> None:
        # Approver team listings include members of child maintainer teams.
        approvers = frozenset({"maintainer", "approver"})
        cases = [
            ("first-time contributor", {"login": "new"}, "FIRST_TIME_CONTRIBUTOR", "new", "new&nbsp;🆕"),
            ("first-time GitHub user", {"login": "new"}, "FIRST_TIMER", "new", "new&nbsp;🆕"),
            ("organization member", {"login": "member"}, "MEMBER", "member", "member&nbsp;🔭"),
            ("maintainer", {"login": "Maintainer"}, "MEMBER", "Maintainer", "Maintainer&nbsp;🛠️"),
            ("approver", {"login": "approver"}, "MEMBER", "approver", "approver&nbsp;🛠️"),
            ("approver without org association", {"login": "approver"}, "CONTRIBUTOR", "approver", "approver&nbsp;🛠️"),
            ("bot account", {"login": "renovate[bot]", "type": "Bot"}, "CONTRIBUTOR", "renovate[bot]", "renovate[bot]&nbsp;🤖"),
            ("bot app login", {"login": "renovate[bot]", "type": "Bot"}, "NONE", "app/renovate", "app/renovate&nbsp;🤖"),
            ("bot user account", {"login": "opentelemetrybot"}, "MEMBER", "opentelemetrybot", "opentelemetrybot&nbsp;🤖"),
            ("Copilot without a human", {"login": "Copilot", "type": "Bot"}, "NONE", "Copilot", "Copilot&nbsp;🤖"),
            ("returning contributor", {"login": "contributor"}, "CONTRIBUTOR", "contributor", "contributor"),
            ("no association", {"login": "outsider"}, None, "outsider", "outsider"),
            ("unknown author", {}, None, "", ""),
        ]
        for name, pr_author, association, author, expected in cases:
            with self.subTest(name):
                pr = {"author": pr_author, "authorAssociation": association}
                self.assertEqual(expected, author_cell_text(pr, author, approvers))

    def test_copilot_pr_human_author_does_not_inherit_copilot_association(self) -> None:
        pr = {
            "author": {"login": "Copilot", "type": "Bot"},
            "authorAssociation": "FIRST_TIME_CONTRIBUTOR",
        }

        self.assertEqual("human", author_cell_text(pr, "human"))
        self.assertEqual(
            "maintainer&nbsp;🛠️",
            author_cell_text(pr, "maintainer", frozenset({"maintainer"})),
        )

    def test_renders_author_badges_in_route_and_draft_tables(self) -> None:
        markdown = render_pr_tables(
            [
                {
                    "number": 127,
                    "title": "Feature",
                    "author": {"login": "member"},
                    "authorAssociation": "MEMBER",
                    "isDraft": False,
                },
                {
                    "number": 128,
                    "title": "Work in progress",
                    "author": {"login": "maintainer"},
                    "authorAssociation": "MEMBER",
                    "isDraft": True,
                },
            ],
            (stored_dashboard_result(127),),
            approver_logins=frozenset({"maintainer"}),
        )

        self.assertIn("| #127 Feature | member&nbsp;🔭 |", markdown)
        self.assertIn("| #128 Work in progress | maintainer&nbsp;🛠️ |", markdown)

    def test_omits_labels_when_none_are_configured(self) -> None:
        prs = [
            {
                "number": 126,
                "title": "Feature",
                "author": {"login": "author"},
                "isDraft": False,
                "labels": [{"name": "size/L", "color": "5319e7"}],
            },
        ]
        results = (stored_dashboard_result(126),)

        self.assertEqual(
            render_pr_tables(prs, results),
            render_pr_tables(prs, results, labels_to_display=[]),
        )
        self.assertNotIn("img.shields.io", render_pr_tables(prs, results))


if __name__ == "__main__":
    unittest.main()
