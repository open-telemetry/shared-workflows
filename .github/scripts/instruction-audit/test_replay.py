import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit
import replay


REPO = "open-telemetry/example"
RULE = {"path": ".github/copilot-instructions.md", "text": "- Explain the timeout."}
FIX_DIFF = ("diff --git a/example b/example\n--- a/example\n+++ b/example\n@@ -1 +1 @@\n"
            "-old\n+new\n")


@patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO})
class ReplayTest(unittest.TestCase):
    def test_fresh_control_is_an_opt_in_on_a_replay_run_id(self):
        self.assertEqual(replay.replay_input("42"), ("42", False))
        self.assertEqual(replay.replay_input("42:opus-control"), ("42", True))
        for value in (":opus-control", "42:opus-control:other"):
            with self.assertRaises(ValueError):
                replay.replay_input(value)

    @patch.dict(os.environ, {"GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/audit.yml@refs/heads/pilot"})
    @patch.object(audit, "api")
    def test_replay_source_must_be_the_same_caller_and_cannot_publish_or_continue(self, api):
        api.return_value = dict(event="workflow_dispatch", conclusion="success", run_attempt=1,
                                path=".github/workflows/audit.yml", head_branch="pilot",
                                head_repository={"full_name": REPO})
        replay.verify_source("42", publish=False, continuation="")
        api.assert_called_once_with(REPO, "/actions/runs/42")
        for publish, continuation in ((True, ""), (False, "worker:example")):
            with self.assertRaisesRegex(ValueError, "cannot publish or continue"):
                replay.verify_source("42", publish=publish, continuation=continuation)
        api.assert_called_once()
        api.return_value["head_branch"] = "other"
        with self.assertRaisesRegex(ValueError, "caller workflow and branch"):
            replay.verify_source("42", publish=False, continuation="")

    @patch.object(audit, "summary")
    @patch.object(audit, "snapshot")
    def test_replay_reuses_the_original_patch_and_exports_only_the_selected_rule_edit(self, snapshot, _summary):
        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder)
            (checkout / ".github").mkdir()
            (checkout / RULE["path"]).write_bytes((RULE["text"] + "\n").encode())
            (checkout / "example").write_bytes(b"old\n")
            audit.git(checkout, "init", "--quiet", "--template=")
            audit.git(checkout, "-c", "core.autocrlf=false", "add", "--", RULE["path"], "example")
            tree = audit.git(checkout, "write-tree").decode().strip()
            oid = audit.git(checkout, "rev-parse", f"{tree}:{RULE['path']}").decode().strip()
            sha = audit.git(checkout, "-c", "user.name=Audit Test", "-c", "user.email=audit@example.com",
                            "commit-tree", tree, "-m", "Audited snapshot").decode().strip()
            snapshot.return_value = ("main", sha, tree, {RULE["path"]: ("100644", oid)})
            fix, _ = audit.patch_changes(checkout, sha, FIX_DIFF)
            original_snapshot = dict(repo=REPO, base="main", sha=sha, tree=tree)
            result = dict(original_snapshot, status="finding", reason="Mismatch.", fix=fix, rule=RULE,
                          title="Fix the example", explanation="Explain the timeout.")
            item = dict(slot="1", key="b" * 64, line=1, rule=RULE)
            plan = dict(repo=REPO, publish=True, work=[item], snapshot=original_snapshot, ticket="c" * 32)
            outcome = dict(result=result, diff=FIX_DIFF, status="accepted")

            def payload():
                return json.dumps(dict(plan=plan, outcomes=[outcome])).encode()

            replay_plan, replay_outcomes = replay.prepare_replay(payload(), "42", checkout)
            snapshot.assert_called_once_with(REPO, checkout, sha)
            self.assertListEqual(replay_outcomes, [outcome])
            self.assertFalse(replay_plan["publish"])
            self.assertNotIn("ticket", replay_plan)
            self.assertNotIn("opus_control", replay_plan)

            outcome["diff"] = FIX_DIFF.replace("+new", "+different")
            with self.assertRaisesRegex(ValueError, "patch does not match"):
                replay.prepare_replay(payload(), "42", checkout)

            rule_edit = dict(path=RULE["path"], mode="100644", type="blob", content="- Explain non-default timeouts.\n")
            selected = audit.tree_with_changes(checkout, tree, [rule_edit])
            result["followup"] = dict(drop_fix=True, changes=[rule_edit], explanation="updates the rule",
                                      decisions={"suggestions": "agreement"}, tree=selected)
            final = replay.final_patch(replay_plan, dict(result=result, status="accepted"), checkout)
            self.assertNotIn(b"diff --git a/example", final)
            self.assertIn(b"+- Explain non-default timeouts.", final)
            self.assertIsNone(replay.final_patch(replay_plan, dict(result=None, status="discarded"), checkout))
