import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit
import batch
import replay


REPO = "open-telemetry/example"
RULE = {"path": ".github/copilot-instructions.md", "text": "- Explain the timeout."}
FIX_DIFF = ("diff --git a/example b/example\n--- a/example\n+++ b/example\n@@ -1 +1 @@\n"
            "-old\n+new\n")


@patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO})
class ReplayTest(unittest.TestCase):
    def test_replay_options_are_explicit_and_mutually_exclusive(self):
        self.assertEqual(replay.replay_input("42"), ("42", ""))
        self.assertEqual(replay.replay_input("42:opus-control"), ("42", "opus-control"))
        self.assertEqual(replay.replay_input("42:draft"), ("42", "draft"))
        for value in (":opus-control", "42:opus-control:draft"):
            with self.assertRaises(ValueError):
                replay.replay_input(value)

    @patch.dict(os.environ, {"GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/audit.yml@refs/heads/pilot"})
    @patch.object(audit, "api")
    def test_replay_must_be_from_the_same_caller_and_require_both_draft_opt_ins(self, api):
        api.return_value = dict(event="workflow_dispatch", conclusion="success", run_attempt=1,
                                path=".github/workflows/audit.yml", head_branch="pilot",
                                head_repository={"full_name": REPO})
        replay.verify_source("42", publish=False, continuation="")
        api.assert_called_once_with(REPO, "/actions/runs/42")
        for publish, option in ((True, ""), (False, "draft"), (True, "opus-control")):
            with self.assertRaisesRegex(ValueError, "requires both"):
                replay.verify_source("42", publish=publish, continuation="", option=option)
        with self.assertRaisesRegex(ValueError, "cannot continue"):
            replay.verify_source("42", publish=True, continuation="worker:example", option="draft")
        api.assert_called_once()
        replay.verify_source("42", publish=True, continuation="", option="draft")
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
            self.assertNotIn("draft", replay_plan)
            draft_plan, _ = replay.prepare_replay(payload(), "42", checkout, option="draft")
            self.assertTrue(draft_plan["draft"])
            self.assertFalse(draft_plan["publish"])
            self.assertNotIn("ticket", draft_plan)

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

    @patch.object(audit, "summary")
    @patch.object(batch, "publish_once")
    def test_only_a_nonempty_validated_draft_replay_can_publish(self, publish_once, _summary):
        snapshot = dict(repo=REPO, base="main", sha="a" * 40, tree="b" * 40)
        plan = dict(publish=False, replay_run="42", snapshot=snapshot)
        outcome = dict(status="accepted", result=snapshot | {"followup": {"tree": "c" * 40}})
        with self.assertRaisesRegex(ValueError, "explicitly enabled"):
            replay.publish_draft(plan, outcome)
        plan["draft"] = True
        replay.publish_draft(plan, dict(status="discarded", result=None))
        with self.assertRaisesRegex(ValueError, "does not match"):
            replay.publish_draft(plan, outcome | {"result": outcome["result"] | {"sha": "d" * 40}})
        publish_once.assert_not_called()
        replay.publish_draft(plan, outcome)
        publish_once.assert_called_once_with(outcome["result"], audit.FIX_PREFIX + "replay-42", draft=True)

    @patch.dict(os.environ, {"PR_TOKEN": "test-token"})
    @patch.object(audit, "publish")
    @patch.object(audit, "pr_slots", return_value=1)
    @patch.object(audit, "create_branch")
    @patch.object(audit, "api")
    def test_draft_retries_reuse_only_the_exact_previously_pushed_tree(self, api, create_branch, _slots, publish):
        branch = audit.FIX_PREFIX + "replay-42"
        result = dict(repo=REPO, base="main", sha="a" * 40, followup={"tree": "b" * 40})
        head = "c" * 40
        ref = {"object": {"sha": head}}
        commit = {"tree": {"sha": "b" * 40}, "parents": [{"sha": result["sha"]}]}
        api.side_effect = [[], ref, commit]
        batch.publish_once(result, branch, draft=True)
        publish.assert_called_once_with(result, branch, followup_commit=head, draft=True)
        api.side_effect = [[], ref, commit | {"tree": {"sha": "d" * 40}}]
        with self.assertRaisesRegex(ValueError, "does not match the reviewed tree"):
            batch.publish_once(result, branch, draft=True)
        create_branch.assert_not_called()
        publish.assert_called_once()

    @patch.object(audit, "api")
    def test_tie_break_draft_retries_require_sols_exact_tree_after_the_original_fix(self, api):
        snapshot, fixer, sol, opus = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
        sol_tree, opus_tree = "e" * 40, "f" * 40
        result = dict(repo=REPO, sha=snapshot, followup={"tree": opus_tree, "sol": {"tree": sol_tree}})
        head = {"tree": {"sha": opus_tree}, "parents": [{"sha": sol}]}
        proposal = {"tree": {"sha": sol_tree}, "parents": [{"sha": fixer}]}
        api.side_effect = [head, proposal, {"parents": [{"sha": snapshot}]}]
        batch.verify_draft_head(result, opus)
        api.side_effect = [head, proposal | {"tree": {"sha": opus_tree}}]
        with self.assertRaisesRegex(ValueError, "does not match Sol's last proposal"):
            batch.verify_draft_head(result, opus)
        api.side_effect = [head, proposal | {"parents": [{"sha": snapshot}]}]
        with self.assertRaisesRegex(ValueError, "missing the original fix commit"):
            batch.verify_draft_head(result, opus)
