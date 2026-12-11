from __future__ import annotations

import unittest

from dashboard_test_support import (
    actor,
    check_source,
    pull_request_metadata,
    pull_request_source,
    review_request,
    review_source,
    review_thread,
    review_thread_comment,
)
from display_facts import display_facts
from render import ci_cell, conflicts_cell, reviewers_cell_text


class DisplayFactsTest(unittest.TestCase):
    def test_draft_uses_observed_reviews_threads_required_checks_and_conflicts(self) -> None:
        source = pull_request_source(
            pull_request=pull_request_metadata(is_draft=True, mergeable="CONFLICTING"),
            reviews=(
                review_source(actor=actor("maintainer"), state="APPROVED"),
                review_source(actor=actor("outsider"), state="APPROVED"),
                review_source(actor=actor("again"), state="APPROVED"),
            ),
            review_requests=(
                review_request("again"),
                review_request("copilot-pull-request-reviewer", kind="Bot"),
            ),
            review_threads=(review_thread(
                comments=(review_thread_comment(actor=actor("maintainer")),),
            ),),
            checks=(
                check_source(bucket="fail"),
                check_source(bucket="pending"),
                check_source(bucket="maintainer_action_required"),
            ),
        )

        facts = display_facts(source, "author", frozenset({"maintainer", "again"}))

        self.assertTrue(facts.is_draft)
        self.assertEqual("❌ 🔐", ci_cell(facts))
        self.assertEqual("❌", conflicts_cell(facts))
        self.assertEqual(
            "again&nbsp;⏳<br>Copilot&nbsp;⏳<br>maintainer&nbsp;💬\u2060✅<br>outsider&nbsp;✔️",
            reviewers_cell_text(facts),
        )
        self.assertFalse(any(reviewer.top_level_feedback for reviewer in facts.reviewers))
        self.assertFalse(facts.copilot_review_request_needed)

    def test_missing_checks_and_historical_conflicts_are_not_passing(self) -> None:
        facts = display_facts(
            pull_request_source(
                pull_request=pull_request_metadata(state="MERGED"),
                checks=None,
            ),
            "author",
            frozenset(),
        )
        self.assertEqual("?", ci_cell(facts))
        self.assertEqual("?", conflicts_cell(facts))

    def test_effective_author_is_not_a_reviewer(self) -> None:
        facts = display_facts(
            pull_request_source(
                pull_request=pull_request_metadata(
                    is_draft=True, assignees=(actor("human"),),
                ),
                reviews=(review_source(actor=actor("human"), state="APPROVED"),),
                checks=(),
            ),
            "human",
            frozenset({"human"}),
        )
        self.assertEqual("", reviewers_cell_text(facts))
        self.assertEqual("✅", ci_cell(facts))


if __name__ == "__main__":
    unittest.main()
