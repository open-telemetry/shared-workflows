import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit
import pipeline
import review


ROOT = ".github/copilot-instructions.md"
REPO = "open-telemetry/example"
RULE = {"path": ROOT, "text": "- Explain the timeout."}
FIX = [{"path": "example", "mode": "100644", "type": "blob", "content": "new\n"}]


def agreement(original, end, diff):
    sol = review.SOL
    rows = [(1, sol, "sol-session", original, end, False, "Reconsider the wording."),
            (1, review.OPUS, "opus-session", original, original, False, "Keep evaluating."),
            (2, sol, "sol-session", original, end, False, "Recommend this change."),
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
    return response | dict(decision="opus", reason=reason, sol=dict(tree=sol_tree, patch=sol_patch))


@patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "42"})
class ReviewTest(unittest.TestCase):
    def test_requires_detection_acceptance_not_just_an_uploaded_response(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(pipeline, "WORKERS", Path(folder)):
            result = Path(folder) / "instruction-audit-review-result" / "result.json"
            result.parent.mkdir()
            result.write_bytes(b'{"patch": "untrusted"}')
            with self.assertRaisesRegex(ValueError, "No accepted review"):
                pipeline.worker_response("review")
            marker = Path(folder) / "instruction-audit-review-accepted" / "worker-accepted.txt"
            marker.parent.mkdir()
            marker.write_bytes(b"accepted\n")
            self.assertEqual(pipeline.worker_response("review"), {"patch": "untrusted"})

    def test_review_ends_on_unchanged_approval_from_an_independent_peer(self):
        response = agreement("a" * 40, "b" * 40, "patch")
        review.validate_review(response)
        with self.assertRaisesRegex(ValueError, "support the recorded decision"):
            review.validate_review(response | {"turns": response["turns"][:-1]})
        for i in (1, 3):
            response["turns"][i]["session"] = "sol-session"
        with self.assertRaisesRegex(ValueError, "distinct sessions"):
            review.validate_review(response)

    def test_rejects_review_completed_on_sol_6_1(self):
        response = agreement("a" * 40, "b" * 40, "patch")
        for turn in response["turns"][::2]:
            turn["model"] = "gpt-6.1-sol"
        response["drafts"][0]["model"] = "gpt-6.1-sol"
        with self.assertRaisesRegex(ValueError, "Invalid review turn sequence"):
            review.validate_review(response)

    def test_tie_break_requires_explicit_selection_and_exact_sol_proposal(self):
        response = tie_break("a" * 40, "c" * 40, "sol patch", "b" * 40, "opus patch")
        review.validate_review(response)
        wrong_sol = response["sol"] | {"tree": "b" * 40}
        with self.assertRaisesRegex(ValueError, "does not match the final Opus input"):
            review.validate_review(response | {"sol": wrong_sol})
        response["turns"][-1]["response"] = "Kept the rule."
        with self.assertRaisesRegex(ValueError, "explicitly select"):
            review.validate_review(response)

    @patch.object(audit, "snapshot")
    def test_rule_only_review_preserves_original_fix_and_verifies_net_patch(self, snapshot):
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
            result = dict(repo=REPO, base="main", sha=sha, tree=base, rule=RULE, first_line=1, last_line=1,
                          status="finding", reason="Mismatch.", fix=FIX, title="Explain timeouts",
                          explanation="Match the default.")
            original = audit.tree_with_changes(checkout, base, FIX)
            changes = [dict(path=ROOT, mode="100644", type="blob", content="- Explain non-default timeouts.\n")]
            selected = audit.tree_with_changes(checkout, base, changes)
            response = agreement(original, selected, review.patch_between(checkout, base, selected))
            rationale = "In `example:1`, the implicit timeout was mistaken for a custom value."
            summary = "Clarify that the timeout rule only applies to overrides."
            response["turns"][1]["response"] = f"Rule change rationale: {rationale}"
            with self.assertRaisesRegex(ValueError, "No rule change rationale for the selected tree"):
                review.finalize(result, response, checkout)
            response["turns"][0]["response"] = f"Rule change rationale: {rationale}\nPR summary: {summary}"
            final = review.finalize(result, response, checkout)
            self.assertEqual(final["fix"], FIX)
            self.assertEqual(final["followup"]["original_tree"], original)
            self.assertEqual(final["followup"]["final"], dict(tree=selected, changes=changes))
            body = audit.pull_request_body(final, followup_commit="c" * 40)
            self.assertTrue(body.startswith(f"{summary}\n\n### Rule audited\n\n"))
            self.assertIn(f"\n\n### Why the rule changed\n\n{rationale}\n\n", body)
            self.assertIn(f"https://github.com/{REPO}/commit/{'c' * 40}", body)
            self.assertIsNone(review.finalize(result, agreement(original, base, ""), checkout))
            with self.assertRaisesRegex(ValueError, "does not reproduce"):
                review.finalize(result, response | {"patch": ""}, checkout)
