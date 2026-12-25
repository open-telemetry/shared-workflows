from __future__ import annotations

import unittest

from dashboard_test_support import dashboard_facts
from route_presentation import (
    ROUTE_ORDER,
    ROUTE_PRESENTATION,
    held_gate_phrase,
    route_label,
    route_status_summary,
    unreported_gate_phrase,
)


class RoutePresentationTest(unittest.TestCase):
    def test_every_route_has_dashboard_and_status_presentation(self) -> None:
        self.assertEqual(list(ROUTE_PRESENTATION), ROUTE_ORDER)
        for route in ROUTE_ORDER:
            with self.subTest(route=route):
                self.assertTrue(route_label(route))
                waiting_on, next_step = route_status_summary(route)
                self.assertTrue(waiting_on)
                self.assertTrue(next_step)

    def test_author_section_follows_reviewers(self) -> None:
        reviewer_index = ROUTE_ORDER.index("approver")

        self.assertEqual(ROUTE_ORDER[reviewer_index + 1], "author")

    def test_author_status_does_not_mention_login(self) -> None:
        self.assertEqual(
            ("Author", "Address or respond to review feedback."),
            route_status_summary("author"),
        )

    def test_unrecognized_route_uses_unknown_presentation(self) -> None:
        self.assertEqual(route_label("unknown"), route_label("other"))
        self.assertEqual(route_status_summary("unknown"), route_status_summary("other"))

    def test_both_unreported_gates_are_named_in_one_phrase(self) -> None:
        self.assertEqual(
            "the required status checks and the Copilot review",
            unreported_gate_phrase(dashboard_facts(
                required_checks_settled=False,
                copilot_review_unreported=True,
            )),
        )

    def test_reported_copilot_findings_are_named_as_the_held_gate(self) -> None:
        self.assertEqual(
            "the open Copilot review findings",
            held_gate_phrase(dashboard_facts(
                required_checks_settled=True,
                copilot_review_outstanding=True,
                copilot_review_unreported=False,
            )),
        )

    def test_an_unreported_copilot_review_is_named_as_the_held_gate(self) -> None:
        self.assertEqual(
            "the required status checks and the Copilot review",
            held_gate_phrase(dashboard_facts(
                required_checks_settled=False,
                copilot_review_outstanding=True,
                copilot_review_unreported=True,
            )),
        )

    def test_expired_copilot_gate_is_not_named_while_ci_still_holds(self) -> None:
        facts = dashboard_facts(
            ci_pending_count=1, copilot_review_unreported=True,
            copilot_review_outstanding=True, copilot_gate_expired=True,
        )
        self.assertEqual("the required status checks", held_gate_phrase(facts))
        self.assertEqual("the required status checks", unreported_gate_phrase(facts, waiting_only=True))


if __name__ == "__main__":
    unittest.main()