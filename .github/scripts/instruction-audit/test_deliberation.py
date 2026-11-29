import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit
import batch
import deliberation


ROOT = ".github/copilot-instructions.md"
REPO = "open-telemetry/example"


class DeliberationTest(unittest.TestCase):
    @patch.object(batch, "worker_response")
    @patch.object(audit, "summary")
    def test_selected_proposal_is_agreement_or_last_opus_recommendation(self, summary, worker):
        rule = {"path": ROOT, "text": "- Explain the timeout."}
        plan = {"work": [{"slot": str(slot), "rule": rule, "line": 1} for slot in (1, 2)]}
        outcomes = [{"result": {"fix": [{"path": "example"}], "rule": rule},
                     "diff": "Original diff"} for _ in plan["work"]]
        gpt = dict(drop_fix=False, changes="Fix the example.", replacement="- Explain timeouts in examples.",
                   reason="The current example is wrong.")
        opus = dict(drop_fix=True, changes=None, replacement="- Explain non-default timeouts.",
                    reason="The example is intentionally simplified.")
        agree = dict(agree=True, proposal=None)
        disagree = dict(agree=False, proposal=opus)
        worker.side_effect = [
            ("accepted", gpt), ("accepted", gpt), ("accepted", agree), ("accepted", disagree),
            ("accepted", gpt), ("accepted", disagree),
            ("accepted", gpt), ("accepted", disagree),
        ]
        for number in range(1, 4):
            tasks, _ = deliberation.round_step(plan, outcomes, number, "gpt")
            self.assertEqual(list(tasks), ["1", "2"] if number == 1 else ["2"])
            if number > 1:
                self.assertIn(opus["replacement"], tasks["2"])
            tasks, _ = deliberation.round_step(plan, outcomes, number, "opus")
            self.assertIn(gpt["replacement"], tasks["2"])
            _, work = deliberation.round_step(plan, outcomes, number, "select")
            self.assertEqual(work, number < 3)
        self.assertEqual(outcomes[0]["proposal"], gpt)
        self.assertEqual(outcomes[1]["proposal"], opus)
        self.assertEqual([o["decisions"]["suggestions"] for o in outcomes], ["agreement", "opus"])
        self.assertIn("after 3 round(s) by Opus", summary.call_args.args[0])

    @patch.object(batch, "worker_response", return_value=("unavailable", None))
    @patch.object(audit, "summary")
    def test_unavailable_model_cannot_turn_an_earlier_recommendation_into_agreement(self, _summary, _worker):
        rule = {"path": ROOT, "text": "- Explain the timeout."}
        plan = {"work": [{"slot": "1", "rule": rule, "line": 1}]}
        outcomes = [{"result": {"fix": [{"path": "example"}], "rule": rule},
                     "diff": "Original diff", "dialogue": {"opus": {"replacement": "- Explain non-default timeouts."}}}]
        prompts, work = deliberation.round_step(plan, outcomes, 3, "opus")
        self.assertFalse(prompts)
        self.assertFalse(work)
        self.assertEqual(outcomes, [{"status": "unavailable", "result": None}])

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "42"})
    @patch.object(batch, "worker_response")
    @patch.object(audit, "snapshot")
    @patch.object(audit, "read_blob", return_value="- Explain the timeout.\n- Keep examples runnable.\n")
    def test_discarding_the_fix_with_or_without_a_rule_edit_needs_no_implementer(self, _read, snapshot, worker):
        rule = {"path": ROOT, "text": "- Explain the timeout."}
        result = dict(repo=REPO, base="main", sha="a" * 40, tree="b" * 40, status="finding", reason="Mismatch.",
                      rule=rule, title="Explain the timeout", explanation="Document the timeout.",
                      fix=[dict(path="example", mode="100644", type="blob", content="10\n")])
        plan = {"work": [{"slot": str(slot), "rule": rule, "line": 1} for slot in range(1, 5)]}
        outcomes = [
            dict(result=result, diff="Original diff", decisions={"suggestions": "agreement"},
                 proposal=dict(drop_fix=drop_fix, changes=None, replacement=replacement, reason="No code fix needed."))
            for drop_fix, replacement in ((False, ""), (False, None), (True, "- Explain non-default timeouts."),
                                          (True, None))
        ]
        snapshot.return_value = ("main", result["sha"], result["tree"], {ROOT: ("100644", "c" * 40)})
        self.assertEqual(deliberation.implementation_tasks(plan, outcomes), {})
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "RUNNER_TEMP": folder, "GITHUB_STEP_SUMMARY": str(Path(folder) / "summary"),
        }):
            deliberation.finalize_followups(plan, outcomes)
            self.assertIn("No PR will be opened.", (Path(folder) / "summary").read_text(encoding="utf-8"))
        worker.assert_not_called()
        self.assertEqual(snapshot.call_count, 2)
        self.assertEqual(outcomes[0]["result"]["followup"]["changes"],
                         [dict(path=ROOT, type="blob", mode="100644", content="- Keep examples runnable.\n")])
        self.assertEqual(outcomes[0]["result"]["followup"]["explanation"], "removes the rule")
        self.assertEqual(outcomes[1]["result"]["followup"]["changes"], [])
        self.assertTrue(outcomes[2]["result"]["followup"]["drop_fix"])
        self.assertEqual(outcomes[2]["result"]["explanation"], "No code fix needed.")
        self.assertEqual(outcomes[3], dict(status="discarded", result=None,
                                           decisions={"suggestions": "agreement"}, reason="No code fix needed."))

    def test_discard_decision_cannot_include_code_recommendations(self):
        with self.assertRaisesRegex(ValueError, "cannot include code recommendations"):
            deliberation.validate_proposal(dict(drop_fix=True, changes="Change the example.",
                                                replacement=None, reason="The example is wrong."))

    def test_final_wording_targets_the_exact_occurrence_without_changing_neighbors(self):
        scope = "# Rules\r\n\r\nThese apply to examples.\r\n\r\n"
        rule = "- Explain the timeout."
        document = scope + f"{rule}\r\n\r\n{rule}\r\n- Preserve the example.\r\n"
        anchor = {"path": ROOT, "text": rule}
        replacement = "- Explain non-default timeouts.\n  Skip internal examples."
        self.assertEqual(deliberation.revised_document(anchor, 7, document, replacement),
                         scope + f"{rule}\r\n\r\n- Explain non-default timeouts.\r\n"
                         "  Skip internal examples.\r\n- Preserve the example.\r\n")
        self.assertEqual(deliberation.revised_document(anchor, 7, document, ""),
                         scope + f"{rule}\r\n\r\n- Preserve the example.\r\n")
        self.assertEqual(deliberation.revised_document(anchor, 7, document, "- Explain timeouts.\n\n- Use seconds."),
                         scope + f"{rule}\r\n\r\n- Explain timeouts.\r\n\r\n- Use seconds.\r\n- Preserve the example.\r\n")
        with self.assertRaisesRegex(ValueError, "headings"):
            deliberation.revised_document(anchor, 7, document, "- First rule.\n## New heading\n- A different rule.")
        with self.assertRaisesRegex(ValueError, "boundaries"):
            deliberation.revised_document(anchor, 2, f"- Preserve the example.\n{rule}\n", "Explain non-default timeouts.")

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "42", "PR_TOKEN": "pull-token"})
    @patch.object(audit, "summary")
    @patch.object(audit, "snapshot")
    @patch.object(audit, "api")
    @patch.object(batch, "worker_response")
    def test_publishes_incremental_commit_on_top_of_original_with_selected_wording(self, worker, api, snapshot,
                                                                                   _summary):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"RUNNER_TEMP": folder}):
            checkout = Path(folder)
            (checkout / ".github").mkdir()
            (checkout / ROOT).write_bytes(b"- Explain the timeout.\n- Keep examples runnable.\n")
            (checkout / "example").write_bytes(b"old\n")
            audit.git(checkout, "init", "--quiet", "--template=")
            audit.git(checkout, "-c", "core.autocrlf=false", "add", "--", ROOT, "example")
            tree = audit.git(checkout, "write-tree").decode().strip()
            rule_oid = audit.git(checkout, "rev-parse", f"{tree}:{ROOT}").decode().strip()

            def use_local_snapshot(_repo, path, sha):
                audit.git(path, "init", "--quiet", "--template=")
                audit.git(path, "fetch", "--quiet", str(checkout), tree)
                return "main", sha, tree, {ROOT: ("100644", rule_oid)}

            snapshot.side_effect = use_local_snapshot
            result = dict(repo=REPO, base="main", sha="a" * 40, tree=tree, status="finding", reason="Mismatch.",
                          rule={"path": ROOT, "text": "- Explain the timeout."}, title="Explain the timeout",
                          explanation="Document the timeout.",
                          fix=[dict(path="example", mode="100644", type="blob", content="10\n")])
            plan = {"work": [{"slot": "1", "rule": result["rule"], "line": 1}]}
            proposal = dict(drop_fix=False, changes="Add units.", replacement="- Explain timeouts and include units.",
                            reason="Units matter.")
            worker.return_value = ("accepted", dict(patch="diff --git a/example b/example\n--- a/example\n"
                                                           "+++ b/example\n@@ -1 +1 @@\n-10\n+10 seconds\n",
                                                    explanation="adds the unit", reason="Checked the example."))
            outcome = dict(result=result, proposal=proposal, status="accepted", decisions={"suggestions": "opus"})
            deliberation.finalize_followups(plan, [outcome])
            final = outcome["result"]
            api.side_effect = [[], [], {"sha": "b" * 40}, {"sha": "c" * 40}, {"sha": "d" * 40},
                               {"sha": "e" * 40}, {}, {"number": 123, "draft": False}]
            batch.publish_once(final, "otelbot/instruction-audit-test")

        calls = [call.kwargs.get("body") for call in api.call_args_list]
        self.assertEqual(calls[3]["parents"], ["a" * 40])
        self.assertEqual(calls[4]["base_tree"], "b" * 40)
        self.assertEqual([(entry["path"], entry["content"]) for entry in calls[4]["tree"]], [
            ("example", "10 seconds\n"),
            (ROOT, "- Explain timeouts and include units.\n- Keep examples runnable.\n"),
        ])
        self.assertEqual(calls[5]["parents"], ["c" * 40])
        self.assertEqual(calls[6]["sha"], "e" * 40)
        body = calls[7]["body"]
        self.assertNotIn("### Follow-up", body)
        self.assertTrue(body.endswith(
            "### Independent evaluation\n\n"
            "Separate AI reviewers assessed the original fix in the checkout, using the audit rule only as context. "
            f"The [follow-up commit](https://github.com/{REPO}/commit/{'e' * 40}) adds the unit and updates the rule. "
            "Where the models disagreed, the workflow used Opus's final recommendation."
        ))

    @patch.object(batch, "worker_response", return_value=("accepted", dict(drop_fix=False, changes=None, replacement=None,
                                                                          reason="No changes.")))
    @patch.object(batch, "validate_fixes", return_value=True)
    @patch.dict(os.environ, {"AUDIT_ROUND": "1", "GITHUB_REPOSITORY": REPO})
    def test_both_reviewers_get_the_validated_patch_and_rule_without_the_fixer_rationale(self, _validate, _worker):
        rule = {"path": ROOT, "text": "- Explain the timeout."}
        plan = {"repo": REPO, "snapshot": {"sha": "a" * 40}, "work": [{"slot": "1", "rule": rule, "line": 1}]}
        diff = "diff --git a/example b/example\n--- a/example\n+++ b/example\n@@ -1 +1 @@\n-old\n+new\n"
        result = dict(repo=REPO, base="main", sha="a" * 40, tree="b" * 40, status="finding",
                      rule=rule, title="Explain the timeout", reason="Auditor rationale.", explanation="Fixer rationale.",
                      fix=[dict(path="example", mode="100644", type="blob", content="new\n")])
        outcomes = [{"result": result, "diff": diff}]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(batch, "FINDINGS", Path(folder) / "audit-findings.json"),
            patch.object(batch, "RESULTS", Path(folder) / "audit-results.json"),
            patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(folder) / "output")}),
        ):
            batch.write_batch(batch.FINDINGS, plan, outcomes)
            os.environ["RESULT_DIGEST"] = hashlib.sha256(batch.FINDINGS.read_bytes()).hexdigest()
            batch.main("validate")
            for step in ("gpt", "opus"):
                os.environ["RESULT_DIGEST"] = hashlib.sha256(batch.RESULTS.read_bytes()).hexdigest()
                directory = Path(folder) / step
                with patch.object(deliberation, "TASKS", directory):
                    deliberation.main(step)
                self.assertEqual((directory / "1.patch").read_bytes(), diff.encode())
                prompt = (directory / "1.txt").read_text(encoding="utf-8")
                self.assertIn("rule did not exist", prompt)
                self.assertIn("`.github/instructions/instruction-authoring.instructions.md` if present.", prompt)
                self.assertIn("look for a counterexample", prompt)
                self.assertIn(rule["text"], prompt)
                self.assertNotIn(result["reason"], prompt)
                self.assertNotIn(result["explanation"], prompt)
