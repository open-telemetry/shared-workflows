import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit
import review


ROOT = ".github/copilot-instructions.md"
NESTED = ".github/instructions/testing.instructions.md"
REPO = "open-telemetry/example"
RULE = {"path": ROOT, "text": "- Explain the timeout."}
FIX = [{"path": "example", "mode": "100644", "type": "blob", "content": "new\n"}]


def agreement(original, end, diff):
    rows = [(1, review.SOL, "assessment", original, False, "Reconsider the wording."),
            (1, review.SOL, "apply", end, False, "Applied."),
            (1, review.OPUS, "review", end, True, "No changes suggested"),
            (2, review.SOL, "review", end, True, "No changes suggested")]
    turns = [dict(zip(("round", "model", "phase", "tree", "accepted", "response"), row, strict=True))
             for row in rows]
    return dict(patch=diff, tree=end, originalTree=original, decision="agreement", turns=turns, session="test-session")


@patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "42"})
class ReviewTest(unittest.TestCase):
    def test_prepare_passes_the_original_patch_title_explanation_and_rule(self):
        diff = "validated patch\n"
        result = dict(sha="a" * 40, fix=FIX, title="Explain timeouts", explanation="Match the default.",
                      reason="Auditor search details.")
        plan = {"work": [{"slot": "1", "rule": RULE, "line": 2}]}
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(review, "TASKS", Path(folder) / "tasks"),
            patch.object(audit, "output"),
        ):
            review.prepare(plan, [dict(result=result, diff=diff)])
            self.assertEqual((review.TASKS / "1.patch").read_bytes(), diff.encode())
            self.assertEqual(json.loads((review.TASKS / "1.txt").read_bytes()),
                             dict(snapshot=result["sha"], title=result["title"], explanation=result["explanation"],
                                  path=ROOT, rule=RULE["text"], line=2))

    def test_rejects_an_early_stop_or_a_missing_final_apply(self):
        response = agreement("a" * 40, "b" * 40, "patch")
        response["turns"].pop()
        with self.assertRaisesRegex(ValueError, "complete review"):
            review.validate_review(response)
        response["turns"][-1].update(accepted=False, response="Change the rule.")
        with self.assertRaisesRegex(ValueError, "complete review"):
            review.validate_review(response)

    @patch.object(audit, "snapshot")
    def test_validates_the_full_patch_and_keeps_multiple_instruction_edits_without_the_fix(self, snapshot):
        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder)
            (checkout / ROOT).parent.mkdir()
            (checkout / ROOT).write_bytes((RULE["text"] + "\n").encode())
            (checkout / "example").write_bytes(b"old\n")
            audit.git(checkout, "init", "--quiet", "--template=")
            audit.git(checkout, "-c", "core.autocrlf=false", "add", "--", ROOT, "example")
            base = audit.git(checkout, "write-tree").decode().strip()
            sha = audit.git(checkout, "-c", "user.name=Audit Test", "-c", "user.email=audit@example.com",
                            "commit-tree", base, "-m", "Audited snapshot").decode().strip()
            snapshot.return_value = ("main", sha, base, {})
            result = dict(repo=REPO, base="main", sha=sha, tree=base, rule=RULE, status="finding", reason="Mismatch.",
                          fix=FIX, title="Explain timeouts", explanation="Match the default.")
            original = audit.tree_with_changes(checkout, base, FIX)
            changes = [dict(path=p, mode="100644", type="blob", content=c) for p, c in (
                (ROOT, "- Explain non-default timeouts.\n"), (NESTED, "- Check the elapsed time.\n"))]
            selected = audit.tree_with_changes(checkout, base, changes)
            response = agreement(original, selected, review.patch_between(checkout, base, selected))
            final = review.finalize(result, response, checkout)
            self.assertTrue(final["followup"]["drop_fix"])
            self.assertEqual(final["followup"]["tree"], selected)
            self.assertCountEqual(final["followup"]["changes"], changes)

            edited = audit.tree_with_changes(checkout, original, changes)
            final = review.finalize(result, agreement(original, edited, review.patch_between(checkout, base, edited)),
                                    checkout)
            self.assertFalse(final["followup"]["drop_fix"])
            self.assertEqual(final["followup"]["tree"], edited)
            self.assertCountEqual(final["followup"]["changes"], changes)

            self.assertIsNone(review.finalize(result, agreement(original, base, ""), checkout))
            with self.assertRaisesRegex(ValueError, "does not reproduce"):
                review.finalize(result, response | {"patch": ""}, checkout)
