import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import audit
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
            self.assertEqual(audit.patch_changes(checkout, tree, proposal), [
                {"path": "obsolete", "mode": "100644", "type": "blob", "sha": None},
                {"path": "settings", "mode": "100644", "type": "blob",
                 "content": original.decode().replace("old", "new")},
                {"path": "test_settings.py", "mode": "100644", "type": "blob", "content": "assert first == last\n"},
            ])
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
        self.assertEqual(run.call_args.kwargs["creationflags"],
                         getattr(audit.subprocess, "CREATE_NO_WINDOW", 0))


@patch.dict(os.environ, {"GITHUB_REPOSITORY": "open-telemetry/example"})
@patch.object(audit, "summary")
class PassTest(unittest.TestCase):
    def selection(self, rule):
        return dict(repo=audit.target(), sha="a" * 40, tree="b" * 40, base="main",
                    rule=rule.anchor, first_line=rule.first_line, last_line=rule.last_line)

    def test_scoped_occurrences_keep_their_source_range_in_serialized_results(self, _summary):
        source = (
            "# Examples\n\n## Public\n\n- Keep examples current.\n  Include the timeout.\n\n"
            "## Internal\n\n- Keep examples current.\n  Include the timeout.\n"
        )
        for rule, expected in zip(blocks(ROOT, source), ((5, 6), (10, 11)), strict=True):
            result = audit.assess(self.selection(rule), {"status": "finding", "reason": "Update scoped examples."})
            result = audit.validate_result(json.loads(json.dumps(result)))
            self.assertEqual((result["first_line"], result["last_line"]), expected)
            self.assertEqual(result["rule"],
                             {"path": ROOT, "text": "- Keep examples current.\n  Include the timeout."})

    def test_selected_rule_source_range_must_use_positive_ordered_integer_lines(self, _summary):
        rule = next(blocks(ROOT, "- Keep examples current.\n"))
        result = audit.assess(self.selection(rule), {"status": "finding", "reason": "Update examples."})
        for first, last in ((None, 1), (True, 1), (0, 1), (2, 1), (1, "1"), (1, False)):
            with self.subTest(lines=(first, last)), self.assertRaisesRegex(ValueError, "source line range"):
                audit.validate_result(result | {"first_line": first, "last_line": last})

    def test_audit_prompt_accepts_judgment_not_patches(self, _summary):
        source = "# Rules\n\nApply only to public settings.\n\n- Default the timeout.\n"
        rule = next(blocks(ROOT, source))
        prompt = audit.audit_prompt(rule, source)
        self.assertIn("Apply only to public settings.", prompt)
        self.assertNotIn('"patch"', prompt)
        with self.assertRaisesRegex(ValueError, "Unexpected JSON fields"):
            audit.assess(self.selection(rule), {"status": "finding", "reason": "Fix it.", "patch": "diff"})

    @patch.object(audit, "snapshot", return_value=("main", "a" * 40, "b" * 40, {}))
    @patch.object(audit, "patch_changes")
    def test_fixer_validates_patch_and_keeps_finding_separate(self, patch_changes, snapshot, _summary):
        rule = next(blocks(ROOT, "- Default the timeout.\n"))
        finding = audit.assess(self.selection(rule), {"status": "finding", "reason": "Checked Java sources only."})
        changes = [{"path": "src/Settings.java", "mode": "100644", "type": "blob", "content": "newValue();\n"}]
        patch_changes.return_value = changes, "rendered diff"
        result, diff = audit.validate_fix(
            finding, {"reason": "Missing coverage.", "patch": None, "title": None, "explanation": None}, "snapshot"
        )
        self.assertEqual((result, diff), (finding, None))
        snapshot.assert_not_called()
        title = "Default the timeout at the configuration read"
        explanation = (
            "Explicit timeouts were ignored when the setting came from an environment variable. "
            "Apply the default only when neither the setting nor the variable is present.\n\n"
            "An explicitly configured zero still disables the timeout. Older deployments that only set the "
            "environment variable keep their configured value; deployments that set neither now use the "
            "documented default."
        )
        proposal = {"reason": "Focused test passed.", "patch": "diff", "title": title, "explanation": explanation}
        for invalid in (None, "", "\u00e9" * 51, "Fix timeout\nNew line", "Fix timeout for @someone",
                        "Fix timeout in #42", "Fix timeout in GH-42", "Fix timeout at https://example.com"):
            with self.subTest(title=invalid), self.assertRaisesRegex(ValueError, "plain-text PR title"):
                audit.validate_fix(finding, proposal | {"title": invalid}, "snapshot")
        for invalid in (None, " \n", "Fix\0 the timeout."):
            with self.subTest(explanation=invalid), self.assertRaisesRegex(ValueError, "non-empty PR explanation"):
                audit.validate_fix(finding, proposal | {"explanation": invalid}, "snapshot")
        result, diff = audit.validate_fix(finding, proposal, "snapshot")
        self.assertEqual(result["status"], "finding")
        self.assertEqual(result["fix"], changes)
        self.assertEqual(result["title"], title)
        self.assertEqual(result["reason"], "Checked Java sources only.")
        self.assertEqual(result["explanation"], explanation)
        self.assertEqual(diff, "rendered diff")
        patch_changes.assert_called_once_with("snapshot", "a" * 40, "diff", render=True)
        patch_changes.return_value = [changes[0] | {"path": ROOT}], "rule diff"
        with self.assertRaisesRegex(audit.UnsupportedPatch, "belong in review"):
            audit.validate_fix(finding, proposal, "snapshot")


class PresentationTest(unittest.TestCase):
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

    def test_rule_quote_joins_wrapped_prose_without_flattening_lists(self):
        self.assertEqual(
            audit.rule_quote("- Use the new\n  `timeout` setting.\n\n  - Keep the existing default."),
            "> Use the new `timeout` setting.\n>\n> &#45; Keep the existing default.",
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
