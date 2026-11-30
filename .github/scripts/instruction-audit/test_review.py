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
    sol = review.SOL[0]
    rows = [(1, sol, "sol-session", original, end, False, "Reconsider the wording."),
            (1, review.OPUS, "opus-session", original, original, False, "Keep evaluating."),
            (2, sol, "sol-session", original, end, True, "No changes suggested"),
            (2, review.OPUS, "opus-session", end, end, True, "No changes suggested")]
    turns = [dict(zip(("round", "model", "session", "inputTree", "tree", "accepted", "response"), row, strict=True))
             for row in rows]
    drafts = [dict(tree=end, model=sol, patch=diff), dict(tree=original, model=review.OPUS, patch="original patch")]
    return dict(patch=diff, tree=end, originalTree=original, decision="agreement", reason=None, turns=turns,
                session="moderator-session", messaging="relay", drafts=drafts)


def tie_break(original, sol_tree, sol_patch, end, diff):
    response = agreement(original, end, diff)
    sol, opus = response["turns"][-2:]
    opus.update(accepted=False, response="Change the rule.")
    reason = "Keep the rule."
    response["turns"].extend([
        sol | dict(round=3, inputTree=end, tree=sol_tree, accepted=False, response="No agreement."),
        opus | dict(round=3, inputTree=sol_tree, response=f"Final decision: {reason}"),
    ])
    response.update(decision="opus", reason=reason)
    if diff:
        response["sol"] = dict(tree=sol_tree, patch=sol_patch)
    return response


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

    def test_rejects_consensus_without_both_approvals_or_independent_contexts(self):
        response = agreement("a" * 40, "b" * 40, "patch")
        review.validate_review(response)
        response["turns"].pop()
        with self.assertRaisesRegex(ValueError, "support the recorded decision"):
            review.validate_review(response)
        response = agreement("a" * 40, "b" * 40, "patch")
        for i in (1, 3):
            response["turns"][i]["session"] = "sol-session"
        with self.assertRaisesRegex(ValueError, "distinct sessions"):
            review.validate_review(response)

    def test_accepts_an_unchanged_peer_proposal_without_a_second_approval_marker(self):
        response = agreement("a" * 40, "b" * 40, "patch")
        sol = response["turns"][-2]
        sol.update(accepted=False, response="Recommend this cleanup.")
        review.validate_review(response)

        with self.assertRaisesRegex(ValueError, "Invalid review turn sequence"):
            review.validate_review(response | {"turns": response["turns"] + [sol | dict(round=3, inputTree="b" * 40)]})

        sol["response"] = "Review blocked: A required check failed."
        with self.assertRaisesRegex(ValueError, "Invalid review turn sequence"):
            review.validate_review(response)

    def test_rejects_a_tie_break_without_an_explicit_final_selection(self):
        response = tie_break("a" * 40, "c" * 40, "sol patch", "b" * 40, "opus patch")
        review.validate_review(response)
        response["turns"][-1]["response"] = "Kept the rule."
        with self.assertRaisesRegex(ValueError, "explicitly select"):
            review.validate_review(response)

    def test_requires_the_sol_proposal_opus_actually_received(self):
        response = tie_break("a" * 40, "c" * 40, "sol patch", "b" * 40, "opus patch")
        sol = response.pop("sol")
        with self.assertRaisesRegex(ValueError, "requires Sol's last proposal"):
            review.validate_review(response)
        with self.assertRaisesRegex(ValueError, "does not match the final Opus input"):
            review.validate_review(response | {"sol": sol | {"tree": "b" * 40}})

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
            rationale = "In `example:1`, the implicit timeout was mistaken for a custom value. Document only overrides."
            response["turns"][1]["response"] = f"Rule change rationale: {rationale}"
            with self.assertRaisesRegex(ValueError, "No rule change rationale for the selected tree"):
                review.finalize(result, response, checkout)
            summary = "Clarify that the timeout rule only applies to overrides."
            response["turns"][0]["response"] = f"Rule change rationale: {rationale}\nPR summary: {summary}"
            final = review.finalize(result, response, checkout)
            self.assertTrue(final["followup"]["drop_fix"])
            self.assertEqual(final["title"], "Explain timeouts")
            self.assertEqual(final["followup"]["tree"], selected)
            self.assertCountEqual(final["followup"]["changes"], changes)
            self.assertEqual(final["followup"]["rule_rationale"], rationale)
            body = audit.pull_request_body(final)
            self.assertTrue(body.startswith(f"{summary}\n\n### Rule audited\n\n"))
            self.assertIn(f"\n\n### Why the rule changed\n\n{rationale}\n\n", body)

            edited = audit.tree_with_changes(checkout, original, changes)
            mixed = agreement(original, edited, review.patch_between(checkout, base, edited))
            mixed["turns"][-1]["response"] = f"Rule change rationale: {rationale}\nNo changes suggested"
            final = review.finalize(result, mixed, checkout)
            self.assertFalse(final["followup"]["drop_fix"])
            self.assertEqual(final["followup"]["tree"], edited)
            self.assertCountEqual(final["followup"]["changes"], changes)
            self.assertTrue(audit.pull_request_body(final).startswith("Match the default.\n\n### Rule audited\n\n"))

            revised = audit.tree_with_changes(checkout, edited, [FIX[0] | {"content": "custom\n"}])
            changed = agreement(original, revised, review.patch_between(checkout, base, revised))
            changed["turns"][0]["response"] = f"Rule change rationale: {rationale}"
            changed["turns"][1]["response"] = "PR summary: Describe the original fixer tree."
            with self.assertRaisesRegex(ValueError, "No pr summary for the selected tree"):
                review.finalize(result, changed, checkout)
            changed["turns"][0]["response"] += "\nPR summary: Document the override in `example`."
            final = review.finalize(result, changed, checkout)
            self.assertTrue(audit.pull_request_body(final).startswith(
                "Document the override in `example`.\n\n### Rule audited\n\n"))

            tie = tie_break(original, edited, review.patch_between(checkout, base, edited),
                            selected, review.patch_between(checkout, base, selected))
            tie["turns"][-1]["response"] = (
                f"Rule change rationale: {rationale}\nPR summary: {summary}\nFinal decision: {tie['reason']}"
            )
            final = review.finalize(result, tie, checkout)
            self.assertTrue(final["followup"]["drop_fix"])
            self.assertEqual(final["followup"]["tree"], selected)
            self.assertEqual(final["followup"]["sol"]["tree"], edited)
            self.assertCountEqual(final["followup"]["sol"]["changes"], FIX + changes)
            with self.assertRaisesRegex(ValueError, "does not reproduce Sol's last proposal"):
                review.finalize(result, tie | {"sol": dict(tree=edited, patch=tie["patch"])}, checkout)

            self.assertIsNone(review.finalize(result, agreement(original, base, ""), checkout))
            self.assertIsNone(review.finalize(result, tie_break(original, edited, "", base, ""), checkout))
            with self.assertRaisesRegex(ValueError, "does not reproduce"):
                review.finalize(result, response | {"patch": ""}, checkout)
