import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import audit
import batch
from rules import blocks, remaining_rules


ROOT = ".github/copilot-instructions.md"
NESTED = ".github/instructions/nested/later.instructions.md"
FIRST = "- Check the new setting only if present.\n  Skip internal settings."


class RulesTest(unittest.TestCase):
    def test_selects_exact_blocks_in_order(self):
        source = f"# Scope\n\n{FIRST}\n\n- Check existing docs.\n- Check existing docs.\n"
        nested = """---
applyTo: "**/*.md"
---
# Documentation
## Examples
Keep public examples current.

```shell
- Not a rule
```
"""
        files = {NESTED: nested, ROOT: source}
        (first, resumable), *rest = remaining_rules(files, None)
        self.assertEqual(first.anchor, {"path": ROOT, "text": FIRST})
        self.assertEqual((first.first_line, first.last_line), (3, 4))
        self.assertTrue(resumable)
        self.assertEqual(list(remaining_rules(files, first.anchor)), rest)
        self.assertEqual([(rule.text, resumable) for rule, resumable in rest[:-1]],
                         [("- Check existing docs.", False)] * 2)
        final, _ = rest[-1]
        self.assertEqual(final.anchor, {"path": NESTED, "text": "Keep public examples current."})
        self.assertEqual(list(remaining_rules(files, final.anchor)), [])

    def test_missing_rewritten_or_ambiguous_anchor_skips_only_its_file(self):
        cursor = {"path": ROOT, "text": FIRST}
        for sources in ({}, {ROOT: FIRST.replace("new", "old")}, {ROOT: f"{FIRST}\n{FIRST}\n"}):
            with self.subTest(sources=sources):
                self.assertEqual([rule.path for rule, _ in remaining_rules(
                    {**sources, NESTED: "- Later rule.\n"}, cursor)], [NESTED])

    def test_preserves_line_endings_and_indented_exceptions(self):
        source = "- Check the setting.\r\n\r\n  - Except for tests.\r\n- Check docs.\r\n"
        self.assertEqual([rule.text for rule in blocks(ROOT, source)],
                         ["- Check the setting.\r\n\r\n  - Except for tests.", "- Check docs."])

    def test_opening_scope_is_not_selected_but_still_anchors_a_saved_cursor(self):
        scope = "Check only public examples.\r\nInternal examples are out of scope."
        source = f'---\r\napplyTo: "**/*.md"\r\n---\r\n\r\n# Docs\r\n\r\n{scope}\r\n\r\n{FIRST}\r\n'
        documents = {ROOT: source, NESTED: "- Check later docs.\n"}
        cursor = {"path": ROOT, "text": scope}
        expected = [(ROOT, FIRST, 10), (NESTED, "- Check later docs.", 1)]
        self.assertEqual([(rule.text, rule.first_line) for rule in blocks(ROOT, source)], [(FIRST, 10)])
        for anchor in (None, cursor):
            with self.subTest(anchor=anchor):
                self.assertEqual([(rule.path, rule.text, rule.first_line)
                                  for rule, _ in remaining_rules(documents, anchor)], expected)

    def test_legacy_openers_and_later_prose_are_still_rules(self):
        for source, expected in (
            ("Check docs.\n\n# Rules\n\nCheck links.\n", ["Check docs.", "Check links."]),
            ("## Rules\n\nCheck docs.\n", ["Check docs."]),
            ("# Rules\n\n## Docs\n\nCheck docs.\n", ["Check docs."]),
            ("# Rules\n\n- Check docs.\n\nCheck links.\n", ["- Check docs.", "Check links."]),
            ("# Rules\n\n> Check docs.\n\nCheck links.\n", ["> Check docs.", "Check links."]),
            ("# Rules\n\n    Example\n\nCheck docs.\n", ["    Example", "Check docs."]),
            ("# Rules\n\nName | Value\n--- | ---\n", ["Name | Value\n--- | ---"]),
            ("# Rules\n\n```text\nExample\n```\n\nCheck docs.\n", ["Check docs."]),
            ("# Rules\n\n  Scope goes here.\n\nCheck docs.\n", ["Check docs."]),
        ):
            with self.subTest(source=source):
                self.assertEqual([rule.text for rule in blocks(ROOT, source)], expected)


class ValidationTest(unittest.TestCase):
    def test_git_patch_changes_separate_hunks_and_files_without_touching_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder)
            original = b"first = old\nfirst context\nmiddle\nlast context\nlast = old\n"
            (checkout / "settings").write_bytes(original)
            (checkout / "obsolete").write_bytes(b"old\n")
            audit.git(checkout, "init", "--quiet", "--template=")
            audit.git(checkout, "-c", "core.autocrlf=false", "add", "--", "settings", "obsolete")
            tree = audit.git(checkout, "write-tree").decode().strip()
            proposal = """diff --git a/settings b/settings
--- a/settings
+++ b/settings
@@ -1,2 +1,2 @@
-first = old
+first = new
 first context
@@ -4,2 +4,2 @@
 last context
-last = old
+last = new
diff --git a/test_settings.py b/test_settings.py
new file mode 100644
--- /dev/null
+++ b/test_settings.py
@@ -0,0 +1 @@
+assert first == last
diff --git a/obsolete b/obsolete
deleted file mode 100644
--- a/obsolete
+++ /dev/null
@@ -1 +0,0 @@
-old
"""
            with self.assertRaisesRegex(audit.UnsupportedPatch, "could not apply"):
                audit.patch_changes(checkout, tree, proposal.replace("-last = old", "-last = stale"))
            changes, diff = audit.patch_changes(checkout, tree, proposal + "\nIgnored trailing text.\n")
            self.assertEqual(changes, [
                {"path": "obsolete", "mode": "100644", "type": "blob", "sha": None},
                {"path": "settings", "mode": "100644", "type": "blob",
                 "content": original.decode().replace("old", "new")},
                {"path": "test_settings.py", "mode": "100644", "type": "blob", "content": "assert first == last\n"},
            ])
            self.assertNotIn("Ignored trailing text.", diff)
            self.assertIn("-last = old\n+last = new\n", diff)
            self.assertIn("+assert first == last\n", diff)
            self.assertEqual((checkout / "settings").read_bytes(), original)
            self.assertEqual((checkout / "obsolete").read_bytes(), b"old\n")
            self.assertFalse((checkout / "test_settings.py").exists())
            self.assertEqual(audit.git(checkout, "write-tree").decode().strip(), tree)

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "Other-org/Private", "GH_TOKEN": "read-token"})
    @patch.object(audit, "git")
    @patch.object(audit, "api", return_value={
        "full_name": "Other-org/Private", "default_branch": "main", "visibility": "private",
    })
    def test_private_snapshot_uses_caller_read_token_only_for_fetch(self, api, git):
        repo = audit.target()
        git.side_effect = [b"", b"", f"{'a' * 40} {'b' * 40}".encode(), b"", b""]
        audit.snapshot(repo, "snapshot")
        api.assert_called_once_with("other-org/private")
        self.assertEqual([call.kwargs for call in git.call_args_list],
                         [{}, {"http_token": "read-token"}, {}, {}, {}])
        fetch = git.call_args_list[1]
        self.assertIn("http.followRedirects=false", fetch.args)
        self.assertIn("https://github.com/other-org/private.git", fetch.args)
        self.assertNotIn("read-token", " ".join(fetch.args))

    @patch.dict(os.environ, {"GH_TOKEN": "read-token", "GIT_TRACE_CURL": "1"})
    @patch.object(audit.subprocess, "run", return_value=CompletedProcess([], 0, b"", b""))
    def test_fetch_credentials_stay_in_process_local_git_config(self, run):
        audit.git("snapshot", "fetch", "https://github.com/other-org/private.git", http_token="read-token")
        fetch_env = run.call_args.kwargs["env"]
        self.assertEqual(fetch_env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraHeader")
        prefix, _, encoded = fetch_env["GIT_CONFIG_VALUE_0"].rpartition(" ")
        self.assertEqual(prefix, "Authorization: Basic")
        self.assertEqual(base64.b64decode(encoded), b"x-access-token:read-token")
        self.assertNotIn("GH_TOKEN", fetch_env)
        self.assertNotIn("GIT_TRACE_CURL", fetch_env)
        audit.git("snapshot", "checkout", "--detach", "a" * 40)
        self.assertNotIn("GIT_CONFIG_VALUE_0", run.call_args.kwargs["env"])


@patch.dict(os.environ, {"GITHUB_REPOSITORY": "open-telemetry/example"})
@patch.object(audit, "summary")
class BatchTest(unittest.TestCase):
    @patch.object(audit, "read_blob")
    @patch.object(audit, "snapshot")
    def test_selects_distinct_rules_after_legacy_anchor_and_defers_retries(self, snapshot, read_blob, _summary):
        repo = audit.target()
        snapshot.return_value = ("main", "a" * 40, "b" * 40, {
            ROOT: ("100644", "root"), NESTED: ("100644", "nested"),
        })
        read_blob.side_effect = lambda _checkout, oid: (
            f"# Rules\n\nApply only to public settings.\n\n{FIRST}\n- Repeat.\n- Repeat.\n" if oid == "root"
            else "- Rule C.\n- Rule D.\n- Rule E.\n"
        )
        saved = {"anchor": {"path": ROOT, "text": FIRST}, "rules": {}, "workers": {}}
        _, first, prompt, remaining = batch.select_rule(repo, "snapshot", saved)
        self.assertIn("Apply only to public settings.", prompt)
        self.assertEqual(remaining, 4)
        saved["workers"]["one"] = {"key": first["key"]}
        _, second, _, _ = batch.select_rule(repo, "snapshot", saved)
        self.assertEqual(first["rule"]["text"], second["rule"]["text"])
        self.assertNotEqual(first["key"], second["key"])
        saved["workers"].clear()
        saved["rules"].update({first["key"]: "done", second["key"]: "retry"})
        for expected in ("- Rule C.", "- Rule D.", "- Rule E.", "- Repeat."):
            _, selected, _, _ = batch.select_rule(repo, "snapshot", saved)
            self.assertEqual(selected["rule"]["text"], expected)
            saved["rules"][selected["key"]] = "done"

    @patch.object(audit, "assess")
    def test_raw_judgment_without_detection_acceptance_is_not_used(self, assess, _summary):
        plan = {"work": [{"slot": "1", "rule": {"path": ROOT}, "line": 1}]}
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            marker = directory / "instruction-audit-check-status-1" / "worker-status.txt"
            marker.parent.mkdir()
            marker.write_text("available", encoding="utf-8")
            judgment = directory / "instruction-audit-check-result-1" / "result.json"
            judgment.parent.mkdir()
            judgment.write_text("{}", encoding="utf-8")
            self.assertEqual(batch.worker_results(plan, directory), ([{"status": "failed", "result": None}], {}))
        assess.assert_not_called()

    @patch.dict(os.environ, {"GITHUB_RUN_ID": "42", "RUNNER_TEMP": tempfile.gettempdir()})
    @patch.object(audit, "validate_fix")
    @patch.object(batch, "worker_response")
    def test_only_findings_reach_fixer_and_validated_fixes_keep_their_diff(self, worker, validate_fix, _summary):
        rule = {"path": ROOT, "text": "Use the same timeout convention in examples."}
        clean_rule = {"path": ROOT, "text": "An unrelated rule."}
        plan = dict(publish=True, snapshot=dict(repo=audit.target(), base="main", sha="a" * 40, tree="b" * 40),
                    work=[{"slot": "1", "rule": rule, "line": 1}, {"slot": "2", "rule": clean_rule, "line": 2}])
        worker.side_effect = [
            ("accepted", {"status": "finding", "reason": "Audit-only evidence."}),
            ("accepted", {"status": "clean", "reason": "No violation."}),
        ]
        outcomes, fix_prompts = batch.worker_results(plan, Path("artifacts"))
        self.assertEqual(list(fix_prompts), ["1"])
        self.assertIn(rule["text"], fix_prompts["1"])
        self.assertIn("Audit-only evidence.", fix_prompts["1"])
        fixed = outcomes[0]["result"] | {
            "fix": [{"path": "example", "mode": "100644", "type": "blob", "content": "after\n"}],
            "title": "Fix the example", "explanation": "Fixer-only rationale.",
        }
        validate_fix.return_value = fixed, "diff --git a/example b/example\n-before\n+after\n"
        worker.side_effect = [("accepted", {})]
        self.assertTrue(batch.validate_fixes(plan, outcomes, Path("artifacts")))
        validate_fix.assert_called_once()
        self.assertEqual(outcomes[0]["result"], fixed)
        self.assertEqual(outcomes[0]["diff"], "diff --git a/example b/example\n-before\n+after\n")
        self.assertNotIn("diff", outcomes[1])

    @patch.dict(os.environ, {"PR_TOKEN": "pull-token"})
    @patch.object(audit, "create_branch")
    @patch.object(audit, "publish")
    @patch.object(audit, "api")
    def test_recovers_already_opened_pr_without_recreating_it(self, api, publish, create_branch, summary):
        repo, branch = audit.target(), audit.FIX_PREFIX + "known-rule"
        api.return_value = [{"head": {"ref": branch, "repo": {"full_name": repo}}, "number": 123}]
        batch.publish_once({"repo": repo}, branch)
        create_branch.assert_not_called()
        publish.assert_not_called()
        summary.assert_called_once_with(f"Previously opened PR: https://github.com/{repo}/pull/123")

    @patch.object(audit, "snapshot")
    @patch.object(audit, "patch_changes")
    def test_validates_fix_separately_and_retains_unfixable_findings(self, patch_changes, snapshot, _summary):
        info = dict(repo=audit.target(), base="main", sha="a" * 40, tree="b" * 40)
        rule = {"path": ROOT, "text": FIRST}
        snapshot.return_value = ("main", "a" * 40, "b" * 40, {})
        patch_changes.return_value = ([{"path": "src/Settings.java", "mode": "100644",
                                        "type": "blob", "content": "newValue();\n"}], "validated diff")
        finding = audit.assess(info, rule, {"status": "finding", "reason": "First finding."})
        result, diff = audit.validate_fix(finding, {"reason": "No safe fix.", "patch": None,
                                                   "title": None, "explanation": None}, "snapshot")
        self.assertEqual(result["status"], "finding")
        self.assertIsNone(result["fix"])
        self.assertIsNone(diff)
        title = "Default the timeout at the configuration read"
        explanation = (
            "Explicit timeouts were ignored when the setting came from an environment variable. "
            "Apply the default only when neither the setting nor the variable is present.\n\n"
            "An explicitly configured zero still disables the timeout. Older deployments that only set the "
            "environment variable keep their configured value; deployments that set neither now use the "
            "documented default."
        )
        judgment = {"reason": "Checked Java sources only.", "patch": "diff", "title": title,
                    "explanation": explanation}
        for invalid in (None, "", "\u00e9" * 51, "Fix timeout\nNew line", "Fix timeout for @someone",
                        "Fix timeout in #42", "Fix timeout in GH-42", "Fix timeout at https://example.com"):
            with self.subTest(title=invalid), self.assertRaisesRegex(ValueError, "plain-text PR title"):
                audit.validate_fix(finding, judgment | {"title": invalid}, "snapshot")
        for invalid in (None, " \n", "Fix\0 the timeout."):
            with self.subTest(explanation=invalid), self.assertRaisesRegex(ValueError, "non-empty PR explanation"):
                audit.validate_fix(finding, judgment | {"explanation": invalid}, "snapshot")
        result, diff = audit.validate_fix(finding, judgment, "snapshot")
        self.assertEqual(result["status"], "finding")
        self.assertEqual(result["rule"], rule)
        self.assertEqual((result["fix"], diff), patch_changes.return_value)
        self.assertEqual(result["title"], title)
        self.assertEqual(result["reason"], "First finding.")
        self.assertEqual(result["explanation"], explanation)
        patch_changes.assert_called_once_with("snapshot", "a" * 40, "diff")


class StateTest(unittest.TestCase):
    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "open-telemetry/example"})
    @patch.object(audit, "api")
    def test_end_of_pass_removes_state_and_detects_concurrent_changes(self, api):
        repo, head, blob = audit.target(), "b" * 40, "c" * 40
        api.return_value = {"object": {"sha": "a" * 40}}
        with self.assertRaises(ValueError):
            audit.write_state(repo, head, blob, None)
        self.assertEqual(api.call_count, 1)
        api.return_value = {"object": {"sha": head}}
        audit.write_state(repo, head, blob, None)
        api.assert_called_with(
            "open-telemetry/example", "/contents/example.json", method="DELETE",
            body={"message": "Advance instruction audit for open-telemetry/example",
                  "branch": audit.STATE, "sha": blob},
        )

    @patch.object(audit, "api")
    def test_migrates_exact_legacy_cursor_and_rejects_unknown_state_version(self, api):
        repo = "open-telemetry/example"
        head, blob = "a" * 40, "b" * 40
        anchor = {"path": ROOT, "text": FIRST}
        saved = {"version": 1, "pass": head, "anchor": anchor, "rules": {}}
        rolling = saved | {"version": 2, "workers": {}, "paused": False, "publish": True}
        for value in (anchor, saved, rolling, saved | {"version": 3}):
            raw = json.dumps(value).encode()
            api.side_effect = [{"object": {"sha": head}}, {
                "type": "file", "encoding": "base64", "size": len(raw), "sha": blob,
                "content": base64.b64encode(raw).decode(),
            }]
            if value.get("version") == 3:
                with self.assertRaisesRegex(ValueError, "Unsupported audit state version"):
                    audit.read_state(repo)
            else:
                self.assertEqual(audit.read_state(repo), (head, blob, rolling if value is rolling else saved))

    @patch.dict(os.environ, {"PR_TOKEN": "pull-token"})
    @patch.object(audit, "api")
    def test_five_open_audit_prs_across_pages_block_all_publication_writes(self, api):
        repo = "open-telemetry/example"
        audit_prs = [{"head": {"repo": {"full_name": repo}, "ref": audit.FIX_PREFIX + str(run)}}
                     for run in range(5)]
        other_pr = {"head": {"repo": {"full_name": repo}, "ref": "unrelated"}}
        api.side_effect = [audit_prs[:4] + [other_pr] * 96, audit_prs[4:]]
        with self.assertRaisesRegex(ValueError, "Open audit PR limit reached"):
            audit.create_branch({"repo": repo}, audit.FIX_PREFIX + "42")
        self.assertEqual([request.args for request in api.call_args_list], [
            (repo, "/pulls?state=open&per_page=100&page=1"),
            (repo, "/pulls?state=open&per_page=100&page=2"),
        ])

    @patch.dict(os.environ, {"GITHUB_RUN_ID": "42", "PR_TOKEN": "pull-token"})
    @patch.object(audit, "api")
    def test_java_pilot_can_publish_with_nine_open_audit_prs_but_not_ten_or_more(self, api):
        repo = "open-telemetry/opentelemetry-java-instrumentation"
        prs = [{"head": {"repo": {"full_name": repo}, "ref": audit.FIX_PREFIX + str(number)}}
               for number in range(11)]
        result = {"repo": repo, "tree": "a" * 40, "sha": "b" * 40, "fix": []}
        api.side_effect = [prs[:9], {"sha": "c" * 40}, {"sha": "d" * 40}, {}]
        audit.create_branch(result, audit.FIX_PREFIX + "42")
        self.assertEqual(api.call_args.args, (repo, "/git/refs"))

        for count in (10, 11):
            with self.subTest(count=count):
                api.reset_mock()
                api.side_effect = [prs[:count]]
                with self.assertRaisesRegex(ValueError, "Open audit PR limit reached"):
                    audit.create_branch(result, audit.FIX_PREFIX + "42")
                api.assert_called_once_with(repo, "/pulls?state=open&per_page=100&page=1", token="pull-token")

    @patch.dict(os.environ, {"GITHUB_RUN_ID": "42", "PR_TOKEN": "pull-token"})
    @patch.object(audit, "summary")
    @patch.object(audit, "api")
    def test_branch_and_ready_for_review_requests_are_separate(self, api, summary):
        repo = "open-telemetry/example"
        result = {
            "repo": repo, "tree": "a" * 40, "sha": "b" * 40, "base": "main",
            "rule": {"path": ROOT, "text": "Document the `timeout` setting.\n\n"
                                          "Include the compatibility exception.\n"
                                          + "Keep this guidance. " * 30 + "End of rule."},
            "reason": "Searched configuration and tests.\n\nCoverage is limited to the defaults.",
            "title": "Document timeout settings",
            "explanation": "The docs disagree with the default. Record the ten-second value in `README.md`.\n\n"
                           "Existing timeout settings still work.",
            "followup": dict(changes=[], explanation=None, decisions={"suggestions": "agreement"},
                             drop_fix=False, tree="c" * 40),
            "fix": [
                {"path": "gradlew", "mode": "100755", "type": "blob", "content": "Ten seconds.\n"},
                {"path": "README.md", "mode": "100644", "type": "blob", "content": "Timeout: ten seconds.\n"},
            ],
        }
        open_prs = [{"head": {"repo": {"full_name": repo}, "ref": audit.FIX_PREFIX + str(run)}}
                    for run in range(4)]
        open_prs.append({"head": {"repo": {"full_name": "someone/example"}, "ref": audit.FIX_PREFIX + "4"}})
        api.side_effect = [open_prs, {"sha": "c" * 40}, {"sha": "d" * 40}, {}]
        audit.create_branch(result, audit.FIX_PREFIX + "42")
        self.assertEqual([request.args for request in api.call_args_list], [
            (repo, "/pulls?state=open&per_page=100&page=1"),
            (repo, "/git/trees"), (repo, "/git/commits"), (repo, "/git/refs"),
        ])
        self.assertEqual(api.call_args_list[0].kwargs, {"token": "pull-token"})
        self.assertNotIn("token", api.call_args_list[1].kwargs)
        self.assertEqual(api.call_args_list[1].kwargs["body"]["tree"], result["fix"])
        self.assertEqual(api.call_args_list[2].kwargs["body"]["parents"], [result["sha"]])
        self.assertEqual(api.call_args.kwargs["body"]["ref"], "refs/heads/otelbot/instruction-audit-42")
        api.reset_mock(side_effect=True)
        api.return_value = {"number": 123, "draft": False}
        audit.publish(result, audit.FIX_PREFIX + "42")
        self.assertEqual(api.call_count, 1)
        self.assertEqual(api.call_args.args, (repo, "/pulls"))
        self.assertEqual(api.call_args.kwargs["token"], "pull-token")
        body = api.call_args.kwargs["body"]
        self.assertEqual(body["title"], "Instruction audit: Document timeout settings")
        self.assertEqual((body["base"], body["head"], body["draft"]), ("main", "otelbot/instruction-audit-42", False))
        self.assertEqual(body["body"],
                         "The docs disagree with the default. "
                         "Record the ten&#45;second value in `README.md`.\n\n"
                         "Existing timeout settings still work.\n\n"
                         "### Rule audited\n\n"
                         "> Document the `timeout` setting.\n>\n> Include the compatibility exception. "
                         + "Keep this guidance. " * 30 + "End of rule.\n\n"
                         f"[Rule at the audited commit](https://github.com/{repo}/blob/{result['sha']}/{ROOT})\n\n"
                         f"Sol and Opus agreed on the final patch. See the [audit run](https://github.com/{repo}/actions/runs/42).")
        summary.assert_called_once_with(f"PR: https://github.com/{repo}/pull/123")

    @patch.dict(os.environ, {"GITHUB_RUN_ID": "42", "PR_TOKEN": "pull-token"})
    @patch.object(audit, "api")
    def test_rule_only_publication_keeps_the_fix_in_history_but_not_in_the_final_tree(self, api):
        repo = "open-telemetry/example"
        rule_edit = dict(path=ROOT, mode="100644", type="blob", content="- Document non-default values.\n")
        result = dict(repo=repo, tree="a" * 40, sha="b" * 40, base="main", title="Revise audited rule",
                      explanation="The test already checks its default.",
                      rule={"path": ROOT, "text": "- Document the timeout."},
                      fix=[dict(path="example", mode="100644", type="blob", content="10\n")],
                      followup=dict(changes=[rule_edit], explanation="updates the rule",
                                    decisions={"suggestions": "agreement"}, drop_fix=True, tree="c" * 40))
        first_tree, first_commit, final_commit = "d" * 40, "e" * 40, "f" * 40
        branch = audit.FIX_PREFIX + "42"
        api.side_effect = [[], {"sha": first_tree}, {"sha": "c" * 40}, {"sha": first_commit},
                           {"sha": final_commit}, {}]
        head = audit.create_branch(result, branch)
        self.assertEqual(head, final_commit)
        first, second = [request.kwargs["body"] for request in api.call_args_list if request.args[1] == "/git/trees"]
        self.assertEqual(first, {"base_tree": result["tree"], "tree": result["fix"]})
        self.assertEqual(second, {"base_tree": result["tree"], "tree": [rule_edit]})
        commits = [request.kwargs["body"] for request in api.call_args_list if request.args[1] == "/git/commits"]
        self.assertEqual([(commit["tree"], commit["parents"]) for commit in commits],
                         [(first_tree, [result["sha"]]), (result["followup"]["tree"], [first_commit])])
        api.assert_called_with(repo, "/git/refs", method="POST",
                               body={"ref": f"refs/heads/{branch}", "sha": final_commit})
        body = audit.pull_request_body(result, followup_commit=head)
        self.assertTrue(body.endswith(
            f"Sol and Opus agreed on the final patch. See the [audit run](https://github.com/{repo}/actions/runs/42) "
            f"and [review follow-up commit](https://github.com/{repo}/commit/{head})."))

        api.reset_mock()
        api.side_effect = [[], {"sha": first_tree}, {"sha": first_tree}]
        with self.assertRaisesRegex(ValueError, "does not match the reviewed tree"):
            audit.create_branch(result, branch)
        self.assertNotIn((repo, "/git/refs"), [request.args for request in api.call_args_list])

    @patch.dict(os.environ, {"GITHUB_RUN_ID": "42", "PR_TOKEN": "pull-token"})
    @patch.object(audit, "api")
    def test_opus_can_restore_the_original_fix_on_top_of_sols_proposal(self, api):
        repo = "open-telemetry/example"
        branch = audit.FIX_PREFIX + "42"
        original_tree, sol_tree = "c" * 40, "d" * 40
        original_commit, sol_commit, opus_commit = "e" * 40, "f" * 40, "0" * 40
        fix = dict(path="example", mode="100644", type="blob", content="10\n")
        sol_edit = dict(fix, content="5\n")
        result = dict(repo=repo, tree="a" * 40, sha="b" * 40, base="main", title="Fix the timeout",
                      explanation="Use the documented default.", rule={"path": ROOT, "text": "- Set the timeout."},
                      fix=[fix], followup=dict(changes=[], explanation=None, drop_fix=False, tree=original_tree,
                                               decisions={"suggestions": "opus", "reason": "Keep the original fix."},
                                               sol=dict(changes=[sol_edit], tree=sol_tree)))
        api.side_effect = [[], {"sha": original_tree}, {"sha": sol_tree},
                           {"sha": original_commit}, {"sha": sol_commit}, {"sha": opus_commit}, {}]
        self.assertEqual(audit.create_branch(result, branch), opus_commit)
        commits = [request.kwargs["body"] for request in api.call_args_list if request.args[1] == "/git/commits"]
        self.assertEqual([(commit["tree"], commit["parents"]) for commit in commits],
                         [(original_tree, [result["sha"]]), (sol_tree, [original_commit]), (original_tree, [sol_commit])])
        api.assert_called_with(repo, "/git/refs", method="POST",
                               body={"ref": f"refs/heads/{branch}", "sha": opus_commit})
        body = audit.pull_request_body(result, followup_commit=opus_commit)
        self.assertTrue(body.endswith(
            "\n\n### Independent evaluation\n\nAfter three rounds without agreement, the commit history shows "
            f"Sol's last proposal followed by [Opus's final decision](https://github.com/{repo}/commit/{opus_commit}). "
            f"See the [audit run](https://github.com/{repo}/actions/runs/42).\n\nKeep the original fix."))

        api.reset_mock()
        api.side_effect = [[], {"sha": original_tree}, {"sha": original_tree}]
        with self.assertRaisesRegex(ValueError, "does not match the reviewed tree"):
            audit.create_branch(result, branch)
        self.assertNotIn((repo, "/git/refs"), [request.args for request in api.call_args_list])

    @patch.dict(os.environ, {"PR_TOKEN": "pull-token"})
    @patch.object(audit, "api", side_effect=[[], {"sha": "c" * 40}])
    def test_publication_stops_before_creating_a_branch_for_a_different_tree(self, api):
        result = dict(repo="open-telemetry/example", tree="a" * 40, fix=[{"path": "example"}],
                      followup=dict(changes=[], drop_fix=False, tree="d" * 40))
        with self.assertRaisesRegex(ValueError, "does not match the reviewed tree"):
            audit.create_branch(result, audit.FIX_PREFIX + "42")
        self.assertEqual(api.call_count, 2)

    @patch.dict(os.environ, {"PR_TOKEN": "pull-token"})
    @patch.object(audit, "pull_request_body", return_value="Fix the finding.")
    @patch.object(audit, "summary")
    @patch.object(audit, "api", return_value={"number": 123, "draft": True})
    def test_unexpected_draft_does_not_confirm_publication(self, _api, summary, _body):
        with self.assertRaisesRegex(ValueError, "ready-for-review pull request"):
            audit.publish({"repo": "open-telemetry/example", "base": "main", "title": "Fix the finding",
                           "followup": dict(changes=[], explanation=None, decisions={"suggestions": "agreement"},
                                            drop_fix=False)},
                          audit.FIX_PREFIX + "42")
        summary.assert_not_called()

    @patch.object(audit, "api")
    def test_publication_requires_a_completed_review(self, api):
        with self.assertRaisesRegex(ValueError, "completed review"):
            audit.publish({"repo": "open-telemetry/example", "fix": [{"path": "example"}]}, audit.FIX_PREFIX + "42")
        api.assert_not_called()

    def test_inline_markdown_does_not_render_model_supplied_links_mentions_or_html(self):
        self.assertEqual(
            audit.inline_markdown(
                "# Review: fixes #42 GH-42 @team at www.example.com or https://example.com. "
                "![click](https://example.com) <img> `builder(...).build()` `@CanIgnoreReturnValue`"
            ),
            "&#35;&#8203; Review&#58; fixes &#35;&#8203;42 GH&#45;&#8203;42 &#64;&#8203;team "
            "at www&#46;example.com or https&#58;//example.com. "
            "&#33;&#91;click&#93;&#40;https&#58;//example.com&#41; &#60;img&#62; "
            "`builder(...).build()` `@CanIgnoreReturnValue`",
        )

    def test_rule_quote_keeps_continuations_inside_the_quote(self):
        self.assertEqual(
            audit.rule_quote("- Use `timeout`.\r\n    Except @team.\r\n\r\n> Keep the exception."),
            "> Use `timeout`.\n> &#32;&#32;Except &#64;&#8203;team.\n>\n"
            "> &#62; Keep the exception.",
        )

    def test_rule_quote_reflows_wrapped_prose_without_flattening_paragraphs_or_lists(self):
        self.assertEqual(
            audit.rule_quote("- In test assertions, including expected\r\n"
                             "  `Attributes`, use an exact constant.\r\n"
                             "  If none matches, keep the factory call inline.\r\n  \r\n"
                             "  Keep these exceptions separate:\r\n"
                             "  - The first exception.\r\n"
                             "  - The second exception."),
            "> In test assertions, including expected `Attributes`, use an exact constant. "
            "If none matches, keep the factory call inline.\n>\n"
            "> Keep these exceptions separate&#58;\n"
            "> &#45; The first exception.\n"
            "> &#45; The second exception.",
        )

    def test_rule_quote_renders_table_without_activating_cell_markup(self):
        self.assertEqual(
            audit.rule_quote(
                "- Use these fields:\n\n"
                "  Field | Meaning\n"
                "  :--- | ---:\n"
                r"  `a\|b` | Literal \|, @team, [docs](https://example.com), <img>" "\n\n"
                "  A | B"
            ),
            "> Use these fields&#58;\n>\n"
            "> | Field | Meaning |\n"
            "> | :--- | ---: |\n"
            r"> | `a\|b` | Literal \|, &#64;&#8203;team, &#91;docs&#93;&#40;https&#58;//example.com&#41;, "
            "&#60;img&#62; |\n>\n"
            "> A &#124; B",
        )

    def test_rule_quote_leaves_malformed_table_inert(self):
        self.assertEqual(
            audit.rule_quote("| A | B |\n| --- |\n| C | D |"),
            "> &#124; A &#124; B &#124;\n> &#124; &#45;&#45;&#45; &#124;\n> &#124; C &#124; D &#124;",
        )

    def test_rule_quote_renders_fenced_example_without_activating_surrounding_markup(self):
        self.assertEqual(
            audit.rule_quote(
                "- Use `create(OpenTelemetry)`.\n\n"
                "    ```java\n"
                "      @Example\n"
                "      ```\n"
                "      return builder(openTelemetry).build();\n"
                "    ```\n\n"
                "  See [docs](https://example.com) and @team."
            ),
            "> Use `create(OpenTelemetry)`.\n>\n"
            ">   ````java\n"
            ">     @Example\n"
            ">     ```\n"
            ">     return builder(openTelemetry).build();\n"
            "> ````\n>\n"
            "> See &#91;docs&#93;&#40;https&#58;//example.com&#41; and &#64;&#8203;team.",
        )

    def test_rule_quote_leaves_unclosed_fence_inert(self):
        self.assertEqual(
            audit.rule_quote("- Example:\n\n  ```java\n  @Example"),
            "> Example&#58;\n>\n> &#96;&#96;&#96;java\n> &#64;&#8203;Example",
        )

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "other/../example"})
    def test_rejects_malformed_caller_repository(self):
        with self.assertRaisesRegex(ValueError, "Invalid caller repository"):
            audit.target()
