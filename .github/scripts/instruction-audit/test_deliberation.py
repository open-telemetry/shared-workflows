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
        outcomes = [{"result": {"evaluation": "Original assessment", "rule": rule},
                     "diff": "Original diff"} for _ in plan["work"]]
        gpt = dict(changes="Fix the example.", instruction=None, reason="The current example is wrong.")
        opus = dict(changes=None, instruction="Narrow the rule.", reason="The example is intentionally simplified.")
        agree = dict(agree=True, proposal=None)
        disagree = dict(agree=False, proposal=opus)
        worker.side_effect = [
            ("accepted", gpt), ("accepted", gpt), ("accepted", agree), ("accepted", disagree),
            ("accepted", gpt), ("accepted", disagree),
            ("accepted", gpt), ("accepted", disagree),
        ]
        for number in range(1, 4):
            tasks, _ = deliberation.round_step(plan, outcomes, "suggestions", number, "gpt")
            self.assertEqual(list(tasks), ["1", "2"] if number == 1 else ["2"])
            if number > 1:
                self.assertIn("The example is intentionally simplified.", tasks["2"])
            deliberation.round_step(plan, outcomes, "suggestions", number, "opus")
            _, work = deliberation.round_step(plan, outcomes, "suggestions", number, "select")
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
        outcomes = [{"result": {"evaluation": "Original assessment", "rule": rule},
                     "diff": "Original diff", "dialogue": {"opus": {"instruction": "Narrow it."}}}]
        prompts, work = deliberation.round_step(plan, outcomes, "suggestions", 3, "opus")
        self.assertFalse(prompts)
        self.assertFalse(work)
        self.assertEqual(outcomes, [{"status": "unavailable", "result": None}])

    def test_only_implemented_rule_changes_get_a_wording_negotiation(self):
        rule = {"path": ROOT, "text": "- Explain the timeout."}
        plan = {"work": [{"slot": str(slot), "rule": rule, "line": 1} for slot in (1, 2)]}
        outcomes = [
            {"result": {"evaluation": "Original assessment", "rule": rule},
             "implementation": {"replacement": replacement, "diff": "Implemented diff"},
             "proposal": {"instruction": "Narrow the rule."}}
            for replacement in (None, "- Explain non-default timeouts.")
        ]
        tasks, _ = deliberation.round_step(plan, outcomes, "wording", 1, "gpt")
        self.assertEqual(list(tasks), ["2"])
        self.assertIn("- Explain non-default timeouts.", tasks["2"])
        self.assertIn("Implemented diff", tasks["2"])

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
        with self.assertRaisesRegex(ValueError, "boundaries"):
            deliberation.revised_document(anchor, 7, document, "- First rule.\n- A different rule.")

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "42", "PR_TOKEN": "pull-token"})
    @patch.object(audit, "summary")
    @patch.object(audit, "snapshot")
    @patch.object(audit, "api")
    def test_publishes_incremental_commit_on_top_of_original_and_uses_final_wording(self, api, snapshot, _summary):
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
                          explanation="Document the timeout.", evaluation="The original change omits units.",
                          fix=[dict(path="example", mode="100644", type="blob", content="10\n")])
            plan = {"work": [{"slot": "1", "rule": result["rule"], "line": 1}]}
            proposal = dict(changes="Add units.", instruction="Require units.", reason="Units matter.")
            response = dict(patch="diff --git a/example b/example\n--- a/example\n+++ b/example\n"
                                  "@@ -1 +1 @@\n-10\n+10 seconds\n",
                            replacement="- Include units.", explanation="adds the unit", reason="Checked the example.")
            implementation = deliberation.validate_implementation(result, proposal, response)
            outcome = dict(result=result, implementation=implementation,
                           replacement="- Explain timeouts and include units.", status="accepted",
                           decisions={"suggestions": "agreement", "wording": "opus"})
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
        self.assertNotIn("The original change omits units.", body)
        self.assertTrue(body.endswith(
            "### Independent evaluation\n\n"
            "A separate AI reviewer assessed the original fix on its own merits, using the audit rule only as context. "
            f"The [follow-up commit](https://github.com/{REPO}/commit/{'e' * 40}) adds the unit and updates the rule. "
            "Where the models disagreed, the workflow used Opus's final recommendation."
        ))
