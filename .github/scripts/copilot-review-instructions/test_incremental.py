import json
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from archive import Archive, encode
from copilot_model import input_size
from github_data import DataError, GitHubError
from incremental_instructions import existing_rules, incremental_files, verify_incremental_changes
from publish_instructions import apply_draft, evidence_comments, publish
from review_instructions import (
    AUTHORING_INSTRUCTIONS, DEDUPLICATE_RULES, INCREMENTAL_FINALIZE, ROOT_INSTRUCTIONS, Snapshot,
    archived_examples, ask_rules, consolidation_batches, consolidation_input, deduplicate_rules, discover_rules,
    draft_rules, git, post_draft_input, validate_rules, validated_edits,
)
from scorecard import main as scorecard_main
from test_scorecard import git_at


class IncrementalInstructionTests(unittest.TestCase):
    def test_one_finding_without_corroboration_supports_a_scoped_incremental_rule(self):
        rule = {"scopes": ["tools/runner"], "rule": "Runners report the rejected value.",
                "sources": ["R1"], "contract": None,
                "audit_example": "A second runner hides a rejected value and gives a misleading report."}
        sources = {"R1": {"kind": "review", "path": "tools/runner/a.py", "pr": 1, "thread_id": "T1"}}
        scopes = ["tools/runner", "docs", "glob:tools/**", "glob:**"]
        glob_rule = dict(rule, scopes=["glob:tools/**"])
        model = Mock()
        model.ask.return_value = [
            rule, glob_rule, dict(rule, scopes=["docs"]), dict(rule, scopes=["glob:**"]), dict(rule, scopes=[]),
        ]
        payload = {"scopes": scopes, "sources": sources, "incremental": True}
        with self.assertLogs(level="WARNING"):
            self.assertEqual(ask_rules(model, INCREMENTAL_FINALIZE, payload, final=True), [rule, glob_rule])
        action = {"target": None, "replacement": rule}
        self.assertEqual(validated_edits([action], dict(payload, draft={})), [action])
        with self.assertLogs(level="WARNING"):
            self.assertEqual(validate_rules([rule], scopes, sources, final=True), [])

    def test_comparisons_cannot_extend_incremental_scope_without_a_contract(self):
        rule = {"scopes": ["tools"], "rule": "Runners report the rejected value.",
                "sources": ["C1", "R1"], "contract": None,
                "audit_example": "A runner hides a rejected value and gives a misleading report."}
        sources = {"R1": {"kind": "review", "path": "tools/runner.py", "pr": 1, "thread_id": "T1"},
                   "C1": {"kind": "comparison", "path": "docs/example.md", "text": "A Markdown usage example"},
                   "D1": {"kind": "guide", "path": "README.md", "text": rule["rule"]}}
        scopes = ["tools", "docs", "glob:docs/**", "glob:**"]
        contract_rule = dict(rule, scopes=[], sources=["D1", "R1"],
                             contract={"source": "D1", "quote": rule["rule"]})
        unsupported = [dict(rule, scopes=scope)
                       for scope in (["docs"], ["glob:docs/**"], ["docs", "tools"], ["glob:**"], [])]
        with self.assertLogs(level="WARNING"):
            self.assertEqual(validate_rules([rule, *unsupported, contract_rule], scopes, sources,
                                            final=True, incremental=True), [rule, contract_rule])

    def test_incremental_consolidation_raises_instead_of_dropping_a_candidate(self):
        sources = {
            ref: {"kind": "review", "path": f"tools/{ref}.py", "pr": i, "thread_id": ref,
                  "review": "Reject hidden values.", "change": "shown\n" * 100}
            for i, ref in enumerate(("R1", "R2"), 1)
        }
        rules = [{"scopes": ["tools"], "rule": f"Requirement {ref}", "sources": [ref], "marker": None,
                  "impact": "maintenance", "audit_example": "A runner hides rejection details."} for ref in sources]
        first = consolidation_input(["tools"], rules[:1], sources, 30_000, incremental=True)
        with self.assertRaisesRegex(DataError, "narrow the review window"):
            consolidation_input(["tools"], rules, sources, input_size(INCREMENTAL_FINALIZE, first) + 1_000,
                                incremental=True)

    def test_consolidation_batches_keep_every_candidate_and_its_evidence_within_the_byte_budget(self):
        sources = {
            ref: {"kind": "review", "path": f"tools/{ref}.py", "pr": index, "thread_id": ref,
                  "review": "Report rejection details.", "change": "\u00e9\n" * 1_000}
            for index, ref in enumerate(("R1", "R2", "R3"), 1)
        }
        sources["D1"] = {"kind": "guide", "path": "README.md", "text": "Report rejection details."}
        rules = [{"scopes": ["tools"], "rule": f"Requirement {ref}", "sources": [ref, "D1"], "marker": None,
                  "impact": "maintenance", "audit_example": "A runner hides rejection details."}
                 for ref in ("R1", "R2", "R3")]
        ci = {"files": {}, "omitted_count": 0}
        first = consolidation_input(["tools"], rules[:1], sources, 30_000, incremental=True, ci=ci)
        budget = input_size(INCREMENTAL_FINALIZE, first) + 1_000
        batches = list(consolidation_batches(["tools"], rules, sources, budget, ci=ci))
        self.assertEqual(len(batches), 3)
        self.assertEqual([row for batch in batches for row in batch["candidates"]], rules)
        for index, batch in enumerate(batches, 1):
            self.assertLessEqual(input_size(INCREMENTAL_FINALIZE, batch), budget - 1_000)
            self.assertEqual(set(batch["sources"]), {"D1", f"R{index}"})
            self.assertEqual(batch["ci_context"], ci)
            self.assertTrue(batch["incremental"])
        with self.assertRaisesRegex(DataError, "No candidate rule fits"):
            list(consolidation_batches(["tools"], rules, sources, budget - 1, ci=ci))

    def test_deduplication_selects_existing_wording_and_keeps_citations_without_full_evidence(self):
        first = {"scopes": ["tools"], "rule": "Runners report rejection details.", "sources": ["R1"],
                 "contract": None, "audit_example": "A runner hides a rejected value and misleads its caller."}
        second = dict(first, rule="Runners include rejection details.", sources=["R2"])
        distinct = dict(first, rule="Runners send diagnostics to stderr.", sources=["R3"])
        model = Mock()
        model.ask.return_value = [["F2", "F1"], ["F3"]]
        self.assertEqual(deduplicate_rules(model, [first, second, distinct]),
                         [dict(second, sources=["R1", "R2"]), distinct])
        prompt, data = model.ask.call_args.args
        self.assertEqual(prompt, DEDUPLICATE_RULES)
        self.assertEqual(data, {"rules": {
            f"F{index}": {"scopes": row["scopes"], "rule": row["rule"]}
            for index, row in enumerate((first, second, distinct), 1)
        }})
        with patch("review_instructions.MAX_INPUT", input_size(prompt, data) - 1):
            with self.assertRaisesRegex(DataError, "Consolidated rule summaries exceed"):
                deduplicate_rules(model, [first, second, distinct])
        self.assertEqual(model.ask.call_count, 1)

    def test_deduplication_rejects_missing_repeated_unknown_and_cross_scope_rules(self):
        rules = [{"scopes": [scope], "rule": "Report rejection details.", "sources": [ref]}
                 for scope, ref in (("tools", "R1"), ("docs", "R2"))]
        for groups in (None, [["F1"]], [["F1"], ["F1", "F2"]], [["F1", "F1"], ["F2"]],
                       [["F1"], ["F3"]], [["F1", "F2"]], [[], ["F1"], ["F2"]]):
            with self.subTest(groups=groups), self.assertRaises(DataError):
                deduplicate_rules(Mock(ask=Mock(return_value=groups)), rules)

    def test_incremental_drafting_consolidates_and_edits_each_batch_before_global_deduplication(self):
        candidates = [
            {"scopes": ["tools"], "rule": text, "sources": [f"R{index}"],
             "marker": {"kind": "path", "value": "runner"},
             "impact": "behavior", "audit_example": "A runner hides rejection details and misleads its caller."}
            for index, text in enumerate(("Report rejected values.", "Include rejection details.",
                                          "Send diagnostics to stderr."), 1)
        ]
        sources = {
            f"R{index}": {"kind": "review", "path": f"tools/{index}.py", "pr": index, "thread_id": str(index),
                         "review": "Explain the rejection.\n" * 500, "change": "-hidden\n+shown\n" * 500}
            for index in range(1, 4)
        }
        single = consolidation_input(["tools"], candidates[:1], sources, 180_000, incremental=True, ci={})
        maximum = (input_size(INCREMENTAL_FINALIZE, single) + 2_000) * 3 // 2
        finalized = []

        def answer(prompt, data):
            self.assertLessEqual(input_size(prompt, data), maximum)
            if prompt == DEDUPLICATE_RULES:
                self.assertEqual(len(data["rules"]), 3)
                return [["F2", "F1"], ["F3"]]
            self.assertEqual(prompt, INCREMENTAL_FINALIZE)
            self.assertEqual(len(data["candidates"]), 1)
            row = data["candidates"][0]
            self.assertIn(row["sources"][0], data["sources"])
            self.assertIn("other", data["scopes"])
            self.assertTrue(row["marker_comparisons"])
            for ref in row["marker_comparisons"]:
                self.assertEqual(data["sources"][ref]["path"], "other/runner/main.py")
            rule = {key: value for key, value in row.items()
                    if key not in {"marker", "impact", "marker_comparisons"}}
            rule["contract"] = None
            finalized.append(rule)
            return [rule]

        def edit(prompt, data):
            self.assertLessEqual(input_size(prompt, data), maximum - 14_000)
            self.assertEqual(len(data["draft"]), 1)
            return []

        current = {"other/runner/main.py": "report(rejected)\n"}
        snapshot = SimpleNamespace(entries={path: ("100644", "a" * 40, len(text))
                                            for path, text in current.items()},
                                   revision="a" * 40,
                                   read=lambda paths: {path: current[path] for path in paths if path in current})
        model, editor = Mock(ask=answer), Mock(ask=Mock(side_effect=edit))
        with (patch("review_instructions.repository_sources", return_value=sources),
              patch("review_instructions.known_scopes",
                    side_effect=lambda paths, _: {"tools"} if isinstance(paths, dict) else {"other"}),
              patch("review_instructions.discover_rules", return_value=candidates),
              patch("review_instructions.ci_context", return_value={}),
              patch("review_instructions.MAX_INPUT", maximum)):
            rules, evidence = draft_rules(model, snapshot, "open-telemetry/example", [{}],
                                         incremental=True, editor=editor)
        self.assertEqual(len(finalized), 3)
        self.assertEqual(editor.ask.call_count, 3)
        self.assertEqual(rules, [dict(finalized[1], sources=["R1", "R2"]), finalized[2]])
        self.assertIs(evidence, sources)

    def test_independent_findings_on_one_pr_survive_consolidation_and_editor_validation(self):
        findings = {"kind": "review", "pr": 1, "review": "Report the rejected value.",
                    "change": "-hidden\n+shown"}
        sources = {"R1": dict(findings, path="tools/a.py", thread_id="T1", urls=["review-1"]),
                   "R2": dict(findings, path="tools/b.py", thread_id="T2", urls=["review-2"]),
                   "R3": dict(findings, path="tools/a.py", thread_id="T1", urls=["review-1-alias"])}
        shared = {"scopes": ["tools"], "rule": "Runners report rejected values.",
                  "audit_example": "A second runner hides a rejected value and gives an incomplete report."}
        supported = dict(shared, marker=None, impact="maintenance", sources=["R1", "R2"])
        repeated = dict(shared, marker=None, impact="behavior", sources=["R1", "R3"])
        data = consolidation_input(["tools"], [repeated, supported], sources, 30_000)
        self.assertEqual(data["candidates"], [supported, repeated])
        self.assertFalse(any("urls" in source for source in data["sources"].values()))
        independent = dict(shared, contract=None, sources=["R1", "R2"])
        duplicate = dict(shared, contract=None, sources=["R1", "R3"])
        with self.assertLogs(level="WARNING"):
            self.assertEqual(validate_rules([independent, duplicate], ["tools"], data["sources"], final=True),
                             [independent])
        payload = post_draft_input(SimpleNamespace(read=lambda _: {}), {}, dict(data, incremental=True))
        self.assertEqual(validated_edits([{"target": None, "replacement": independent}], payload),
                         [{"target": None, "replacement": independent}])

    def test_incremental_discovery_visits_every_finding_and_rejects_guidance_only_candidates(self):
        source = {"kind": "guide", "path": "README.md", "text": "Runners report the rejected value."}
        sources = {"D1": source}
        for index in range(1, 6):
            sources[f"R{index}"] = {"kind": "review", "path": f"tools/{index}.py",
                                   "review": "Reject hidden values. " * 100, "change": "-hidden\n+shown",
                                   "comparisons": [], "pr": index}
        candidate = {"scopes": ["tools"], "rule": source["text"], "sources": ["D1"],
                     "audit_example": "A runner hides rejection details and gives an incomplete report.",
                     "impact": "behavior", "marker": None}
        model = Mock()
        model.ask.return_value = [candidate]
        with patch("review_instructions.MAX_INPUT", 12_000), self.assertLogs(level="WARNING"):
            self.assertEqual(discover_rules(model, ["tools"], sources, incremental=True), [])
        seen = set()
        for call in model.ask.call_args_list:
            self.assertIn("Every candidate", call.args[0])
            seen.update(ref for ref in call.args[1]["sources"] if ref.startswith("R"))
        self.assertEqual(seen, {f"R{index}" for index in range(1, 6)})
        self.assertGreater(model.ask.call_count, 1)

    def test_incremental_editor_cannot_originate_a_guidance_only_addition(self):
        quote = "Runners report the rejected value."
        row = {"scopes": ["tools"], "rule": quote, "sources": ["D1"],
               "audit_example": "Another runner hides the rejected value in its report.",
               "contract": {"source": "D1", "quote": quote}}
        payload = {"draft": {}, "scopes": ["tools"], "incremental": True,
                   "sources": {"D1": {"kind": "guide", "path": "README.md", "text": quote}}}
        with self.assertLogs(level="WARNING"):
            self.assertEqual(validated_edits([{"target": None, "replacement": row}], payload), [])

    def test_collection_requires_complete_days_and_assessments_and_filters_merge_dates(self):
        repo = "open-telemetry/example"
        first, last = date(2026, 10, 4), date(2026, 10, 5)
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            pulls = []
            for number, day in enumerate(("2026-10-03", "2026-10-04", "2026-10-05", "2026-10-06"), 1):
                thread = {"id": str(number), "body": "Report the rejected value.", "author": {},
                          "url": f"https://github.com/{repo}/pull/{number}#discussion_r{number}"}
                pull = {"repo": repo, "number": number, "merged": f"{day}T23:59:59Z", "threads": [thread]}
                pulls.append(pull)
                with archive.db:
                    archive.db.execute("INSERT INTO pulls VALUES (?, ?, ?, ?, ?)",
                                       (repo, number, day, pull["merged"], encode(pull)))
                    archive.db.execute("INSERT INTO pull_authors VALUES (?, ?, 'person', 'User')", (repo, number))
            kwargs = {"human": lambda _: True, "bot_pr": lambda *_: False, "require_complete": True}
            with self.assertRaisesRegex(DataError, "unconfirmed merge days"):
                archived_examples(archive, repo, (first, last), **kwargs)
            with archive.db:
                archive.db.executemany("INSERT INTO complete_days VALUES (?, ?)",
                                       [(repo, str(first)), (repo, str(last))])
            with patch("review_instructions.saved_review", return_value=(None, None)):
                with self.assertRaisesRegex(DataError, "no completed assessment"):
                    archived_examples(archive, repo, (first, last), **kwargs)
            result = {"threads": [{"status": "addressed"}]}
            change = {"path": "tools/a.py", "change": "-hidden\n+shown", "urls": ["before", "after"]}
            with (patch("review_instructions.saved_review", return_value=(result, {})) as saved,
                  patch("review_instructions.paired_change", return_value=(change, "changed"))):
                examples, addressed = archived_examples(archive, repo, (first, last), **kwargs)
                self.assertEqual([row["pr"] for row in examples], [2, 3])
                self.assertEqual(addressed, 2)
                self.assertEqual([call.args[1]["number"] for call in saved.call_args_list], [2, 3])
            with (patch("review_instructions.saved_review", return_value=(result, {})),
                  patch("review_instructions.paired_change") as paired):
                for verdict in ("unchanged", "unverifiable"):
                    paired.side_effect = [(None, verdict), (change, "changed")]
                    with self.assertLogs(level="WARNING") as logged:
                        examples, addressed = archived_examples(archive, repo, (first, last), **kwargs)
                    self.assertEqual([row["pr"] for row in examples], [3])
                    self.assertEqual(addressed, 2)
                    self.assertIn(f"{pulls[1]['threads'][0]['url']} ({verdict})", logged.output[0])

    def test_missing_review_roots_are_incomplete_even_without_captured_threads(self):
        repo = "open-telemetry/example"
        day = date(2026, 10, 4)
        archive = Mock()
        archive.pending_days.return_value = []
        archive.pull_authors.return_value = {1: ("person", "User")}
        archive.pulls.return_value = [{"number": 1, "threads": [], "missing_roots": 1}]
        kwargs = {"human": lambda _: True, "bot_pr": lambda _, kind: kind == "Bot", "require_complete": True}
        with self.assertRaisesRegex(DataError, "has missing review roots"):
            archived_examples(archive, repo, (day, day), **kwargs)
        archive.pull_authors.return_value = {1: ("bot", "Bot")}
        self.assertEqual(archived_examples(archive, repo, (day, day), **kwargs), ([], 0))

    def test_empty_incremental_window_writes_a_complete_no_change_artifact(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            root = Path(work)
            repo = root / "repo"
            repo.mkdir()
            git_at(repo, "init", "--quiet")
            git_at(repo, "config", "user.name", "Fixture")
            git_at(repo, "config", "user.email", "fixture@example.test")
            (repo / "README.md").write_text("A current guide.\n", encoding="utf-8")
            git_at(repo, "add", ".")
            git_at(repo, "commit", "--quiet", "-m", "Fixture")
            with archive.db:
                archive.db.execute("INSERT INTO complete_days VALUES ('open-telemetry/example', '2026-10-04')")
            output = root / "artifacts"
            model = Mock()
            with (patch("scorecard.Snapshot.fetch", return_value=Snapshot(repo / ".git")),
                  patch("scorecard.Copilot", return_value=model)):
                self.assertEqual(scorecard_main([
                    "draft-instructions", "--archive", str(root / "archive.sqlite3"), "--repo",
                    "open-telemetry/example", "--window", "2026-10-04", "2026-10-04",
                    "--incremental", "--output-dir", str(output),
                ]), 0)
            model.ask.assert_not_called()
            self.assertEqual((output / "copilot-instructions.patch").read_bytes(), b"")
            evidence = json.loads((output / "copilot-instructions.evidence.json").read_text(encoding="utf-8"))
            self.assertTrue(evidence["collection_complete"])
            self.assertEqual(evidence["rules"], [])

    def test_targeted_update_and_addition_preserve_unrelated_text_and_authoring_guide(self):
        scoped = ".github/instructions/tools.instructions.md"
        files = {scoped: '---\r\napplyTo: "tools/**"\r\n---\r\n\r\n# Tools\r\n\r\n'
                        "- Runners report errors.\r\n\r\n   ```python\r\nnot_an_instruction()\r\n  ```\r\n"
                        "\r\n- Keep this unrelated rule.\r\n",
                 AUTHORING_INSTRUCTIONS: "Custom authoring guide.\n",
                 ROOT_INSTRUCTIONS: "# Existing root\n\n- Keep this root rule.\n"}
        snapshot = SimpleNamespace(entries=dict.fromkeys(files), read=lambda paths: {p: files[p] for p in paths})
        sources = {"R1": {"kind": "review", "path": "tools/a.py",
                          "urls": ["review", "before", "after"]}}
        base = {"scopes": ["tools"], "sources": ["R1"], "contract": None,
                "audit_example": "Another runner hides a rejected value."}
        rules = [dict(base, rule="Runners report errors and the rejected value."),
                 dict(base, rule="Runners preserve timeout details.")]
        target = next(ref for ref, row in existing_rules(files).items()
                      if row["text"].startswith("- Runners report errors."))
        model = Mock()
        revised = "- Runners report errors and the rejected value.\n\n   ```python\nnot_an_instruction()\n  ```"
        model.ask.return_value = [{"candidate": "N1", "target": target, "rule": revised},
                                  {"candidate": "N2", "target": None}]
        with patch("incremental_instructions.name_files", return_value={}):
            changed, evidence = incremental_files(model, snapshot, rules, sources)
        expected = files[scoped].replace("- Runners report errors.",
                                        "- Runners report errors and the rejected value.")
        self.assertEqual(changed, {scoped: expected + "\r\n- Runners preserve timeout details.\r\n"})
        self.assertEqual({row["operation"] for row in evidence}, {"add", "update"})
        self.assertEqual({row["file"] for row in evidence}, {scoped})
        with self.assertRaisesRegex(DataError, "unrelated text"):
            verify_incremental_changes(files, {scoped: changed[scoped].replace("Keep this", "Rewrite this")}, evidence)
        with self.assertRaisesRegex(DataError, "scope"):
            verify_incremental_changes(files, changed, [dict(row, scopes=[]) for row in evidence])
        with self.assertRaisesRegex(DataError, "evidenced rules"):
            verify_incremental_changes(files, dict(changed, **{AUTHORING_INSTRUCTIONS: "Replacement"}), evidence)
        with self.assertRaisesRegex(DataError, "nonempty prose rule"):
            verify_incremental_changes(files, changed, [dict(row, rule="") for row in evidence])

    def test_incremental_patch_and_publisher_preserve_existing_files_and_validate_exact_edits(self):
        scoped = ".github/instructions/tools.instructions.md"
        with TemporaryDirectory() as work:
            root = Path(work)
            repo = root / "repo"
            repo.mkdir()
            git_at(repo, "init", "--quiet", "-b", "main")
            git_at(repo, "config", "core.autocrlf", "false")
            git_at(repo, "config", "user.name", "Fixture")
            git_at(repo, "config", "user.email", "fixture@example.test")
            files = {scoped: '---\r\napplyTo: "tools/**"\r\n---\r\n\r\n# Tools\r\n\r\n- Report errors.\r\n',
                     ROOT_INSTRUCTIONS: "# Root\n\n- Keep the root rule.\n",
                     AUTHORING_INSTRUCTIONS: "Keep the authoring guide.\n"}
            for path, text in files.items():
                file = repo / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text, encoding="utf-8", newline="")
            git_at(repo, "add", ".")
            git_at(repo, "commit", "--quiet", "-m", "Fixture")
            snapshot = Snapshot(repo / ".git")
            sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": ["review", "before", "after"]}}
            row = {"scopes": ["tools"], "rule": "Report errors and rejected values.",
                   "sources": ["R1"], "contract": None}
            model = Mock()
            model.ask.return_value = [{"candidate": "N1", "target": "E2",
                                       "rule": "- Report errors and rejected values."}]
            changed, evidence = incremental_files(model, snapshot, [row], sources)
            artifact, removed = snapshot.replacement(changed, root / "index", preserve=True)
            self.assertEqual(removed, [])
            url = "https://github.com/open-telemetry/example.git"

            def local_git(*args, **kwargs):
                return git(*(repo.as_uri() if arg == url else arg for arg in args), **kwargs)

            with patch("publish_instructions.git", side_effect=local_git):
                git_dir, commit = apply_draft("open-telemetry/example", "main", artifact, snapshot.revision,
                                             root / "publish", incremental=True, rules=evidence)
                for path in files:
                    self.assertEqual(git("show", f"{commit}:{path}", git_dir=git_dir, binary=True).decode("utf-8"),
                                     changed.get(path, files[path]))
                bad_patch, _ = snapshot.replacement(dict(changed, **{ROOT_INSTRUCTIONS: "Unrelated rewrite\n"}),
                                                    root / "bad-index", preserve=True)
                with self.assertRaisesRegex(DataError, "evidenced rules"):
                    apply_draft("open-telemetry/example", "main", bad_patch, snapshot.revision,
                                root / "reject", incremental=True, rules=evidence)

    def test_existing_code_blocks_are_not_update_targets(self):
        for example in (
            "```python\nunsafe()\n```\n",
            "   ```python\nunsafe()\n  ```\n",
            " ~~~~sh\n  ~~~~ not a closing fence\n- Still an example.\n<!--\n   ~~~~~  \n",
        ):
            with self.subTest(example=example):
                files = {ROOT_INSTRUCTIONS: f"# Rules\n\n{example}\n- Preserve retries.\n"}
                self.assertEqual([row["text"] for row in existing_rules(files).values()], ["- Preserve retries."])

    def test_incremental_addition_must_land_outside_existing_fenced_examples(self):
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": []}}
        rule = {"scopes": [], "rule": "Preserve retries with `retry()`.",
                "sources": ["R1"], "contract": None}
        rules = [rule, dict(rule, rule="Report retry failures.")]
        model = Mock()
        model.ask.return_value = [{"candidate": candidate, "target": None} for candidate in ("N1", "N2")]
        for ending, visible in (("  ~~~~\r\n", True), ("  ~~~\r\n", False), ("", False)):
            with self.subTest(ending=ending):
                original = "# Rules\r\n\r\n  ~~~~sh\r\nexample\r\n" + ending
                files = {ROOT_INSTRUCTIONS: original}
                snapshot = SimpleNamespace(entries=files, read=lambda paths: files)
                expected = {ROOT_INSTRUCTIONS: original + "\r\n- Preserve retries with `retry()`.\r\n\r\n"
                                                         "- Report retry failures.\r\n"}
                if visible:
                    changed, evidence = incremental_files(model, snapshot, rules, sources)
                    self.assertEqual(changed, expected)
                    self.assertEqual(len(evidence), 2)
                else:
                    with self.assertRaisesRegex(DataError, "not visible as a rule"):
                        incremental_files(model, snapshot, rules, sources)
                    rows = [dict(row, file=ROOT_INSTRUCTIONS, operation="add", sources=[sources["R1"]])
                            for row in rules]
                    with self.assertRaisesRegex(DataError, "not visible as a rule"):
                        verify_incremental_changes(files, expected, rows)

    def test_incremental_additions_reject_markers_and_updates_must_stay_one_closed_rule(self):
        original = "# Rules\n\nPreserve retries.\n\n- Keep this unrelated rule.\n"
        files = {ROOT_INSTRUCTIONS: original}
        snapshot = SimpleNamespace(entries=files, read=lambda paths: files)
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": []}}
        row = {"scopes": [], "rule": "Preserve timeouts.", "sources": ["R1"], "contract": None}
        model = Mock()
        for rule in ("Preserve timeouts.\n\n```python\nexample()",
                     "Preserve timeouts.\n\n~~~text\nexample\n~~~",
                     "Preserve timeouts. <!--"):
            with self.subTest(rule=rule):
                model.ask.return_value = [{"candidate": "N1", "target": None}]
                with self.assertRaisesRegex(DataError, "fence markers or HTML comments"):
                    incremental_files(model, snapshot, [dict(row, rule=rule)], sources)
                model.ask.return_value = [{"candidate": "N1", "target": "E1", "rule": rule}]
                with self.assertRaisesRegex(DataError, "closed Markdown rule|remain one visible rule"):
                    incremental_files(model, snapshot, [row], sources)
        for rule in ("Preserve retries.\n\n```python\nretry()\n```", "- Preserve retries and timeouts."):
            with self.subTest(rule=rule):
                model.ask.return_value = [{"candidate": "N1", "target": "E1", "rule": rule}]
                with self.assertRaisesRegex(DataError, "remain one visible rule|block marker"):
                    incremental_files(model, snapshot, [row], sources)

    def test_update_revises_an_existing_rule_with_its_nested_example(self):
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": []}}
        row = {"scopes": [], "rule": "Report the final retry failure.", "sources": ["R1"], "contract": None}
        model = Mock()
        for indent in ("  ", "    "):
            with self.subTest(indent=indent):
                example = f"{indent}```java\n{indent}retry();\n\n{indent}```"
                original = f"# Rules\n\n- Preserve retries.\n\n{example}\n\n- Keep this rule.\n"
                files = {ROOT_INSTRUCTIONS: original}
                snapshot = SimpleNamespace(entries=files, read=lambda paths: files)
                targets = existing_rules(files)
                self.assertEqual([target["text"] for target in targets.values()],
                                 [f"- Preserve retries.\n\n{example}", "- Keep this rule."])
                revised = (f"- Preserve retries and report the final failure.\n\n{indent}```java\n"
                           f"{indent}retry();\n{indent}report(failure);\n{indent}```")
                model.ask.return_value = [{"candidate": "N1", "target": "E1", "rule": revised}]
                changed, evidence = incremental_files(model, snapshot, [row], sources)
                self.assertEqual(changed, {ROOT_INSTRUCTIONS: original.replace(targets["E1"]["text"], revised)})
                self.assertEqual((evidence[0]["candidate"], evidence[0]["rule"]), (row["rule"], revised))
                verify_incremental_changes(files, changed, evidence)
                for broken in (revised.removesuffix(f"{indent}```"),
                               revised.replace(f"\n\n{indent}```java", "\n- Split rule.\n\n```java"),
                               "- Preserve retries and report the final failure.\n- Another rule."):
                    model.ask.return_value = [{"candidate": "N1", "target": "E1", "rule": broken}]
                    with self.assertRaisesRegex(DataError, "closed Markdown rule|remain one visible rule"):
                        incremental_files(model, snapshot, [row], sources)
                model.ask.return_value = [{"candidate": "N1", "target": "E1", "rule": targets["E1"]["text"]}]
                self.assertEqual(incremental_files(model, snapshot, [row], sources), ({}, []))

    def test_indented_html_comments_are_not_update_targets_or_part_of_adjacent_rules(self):
        original = ("# Rules\r\n\r\n- Preserve retries.\r\n  <!--\r\n- Hidden example.\r\n   -->\r\n\r\n"
                    "   <!-- A hidden note. -->\r\n- Keep this rule.\r\n")
        files = {ROOT_INSTRUCTIONS: original}
        targets = existing_rules(files)
        self.assertEqual([row["text"] for row in targets.values()], ["- Preserve retries.", "- Keep this rule."])

        snapshot = SimpleNamespace(entries=dict.fromkeys(files), read=lambda paths: files)
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": []}}
        rule = {"scopes": [], "rule": "Preserve retries and timeouts.", "sources": ["R1"], "contract": None}
        model = Mock()
        model.ask.return_value = [{"candidate": "N1", "target": "E1", "rule": "- Preserve retries and timeouts."}]
        changed, evidence = incremental_files(model, snapshot, [rule], sources)
        self.assertEqual(changed, {ROOT_INSTRUCTIONS: original.replace("Preserve retries.", rule["rule"])})
        verify_incremental_changes(files, changed, evidence)

    def test_replay_updates_only_the_selected_occurrence_of_repeated_rule_text(self):
        original = "# First\n\n- Preserve retries.\n\n# Second\n\n- Preserve retries.\n"
        files = {ROOT_INSTRUCTIONS: original}
        snapshot = SimpleNamespace(entries=dict.fromkeys(files), read=lambda paths: files)
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": []}}
        rule = {"scopes": [], "rule": "Preserve retries and timeouts.", "sources": ["R1"], "contract": None}
        model = Mock()
        model.ask.return_value = [{"candidate": "N1", "target": "E2", "rule": "- Preserve retries and timeouts."}]
        changed, evidence = incremental_files(model, snapshot, [rule], sources)
        self.assertEqual(changed, {ROOT_INSTRUCTIONS: "# First\n\n- Preserve retries.\n\n# Second\n\n"
                                                   "- Preserve retries and timeouts.\n"})
        self.assertEqual(evidence[0]["previous_start"], original.rindex("- Preserve retries."))
        with self.assertRaisesRegex(DataError, "unrelated text"):
            verify_incremental_changes(files, changed,
                                       [dict(evidence[0], previous_start=original.index("- Preserve retries."))])

    def test_scope_changes_and_duplicate_rules_cannot_be_placed(self):
        files = {ROOT_INSTRUCTIONS: "# Rules\n\n- Preserve retries.\n"}
        snapshot = SimpleNamespace(entries=dict.fromkeys(files), read=lambda paths: files)
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": []}}
        row = {"scopes": ["tools"], "rule": "Preserve retries and timeout details.",
               "sources": ["R1"], "contract": None}
        model = Mock()
        model.ask.return_value = [{"candidate": "N1", "target": "E1", "rule": "- Preserve retries and timeouts."}]
        with self.assertRaisesRegex(DataError, "scope"):
            incremental_files(model, snapshot, [row], sources)
        model.ask.return_value = [{"candidate": "N1", "target": None}]
        with patch("incremental_instructions.name_files", return_value={}):
            self.assertEqual(incremental_files(model, snapshot, [dict(row, scopes=[], rule="Preserve retries.")],
                                               sources), ({}, []))

    def test_identical_rule_additions_keep_only_uncovered_scopes(self):
        docs = ".github/instructions/docs.instructions.md"
        tools = ".github/instructions/tools.instructions.md"
        files = {docs: '---\napplyTo: "docs/**"\n---\n\n# Documentation\n\n- Preserve retries.\n'}
        snapshot = SimpleNamespace(entries=dict.fromkeys(files), read=lambda paths: files)
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": []}}
        rule = {"rule": "Preserve retries.", "sources": ["R1"], "contract": None}
        model = Mock()
        model.ask.return_value = [{"candidate": "N1", "target": None}]
        with patch("incremental_instructions.name_files", return_value={}):
            for scopes in (["tools"], ["docs", "tools"], ["docs/reference", "tools"]):
                with self.subTest(scopes=scopes):
                    changed, evidence = incremental_files(model, snapshot, [dict(rule, scopes=scopes)], sources)
                    self.assertEqual(set(changed), {tools})
                    self.assertIn('applyTo: "tools/**"', changed[tools])
                    self.assertEqual(evidence[0]["scopes"], ["tools"])
            self.assertEqual(incremental_files(model, snapshot, [dict(rule, scopes=["docs/reference"])], sources),
                             ({}, []))

    def test_identical_rule_update_keeps_its_scope_when_only_some_paths_are_covered(self):
        docs = ".github/instructions/docs.instructions.md"
        shared = ".github/instructions/shared.instructions.md"
        files = {docs: '---\napplyTo: "docs/**"\n---\n\n# Docs\n\n- Preserve retries.\n',
                 shared: '---\napplyTo: "docs/**,tools/**"\n---\n\n# Shared\n\n- Prefer retries.\n'}
        snapshot = SimpleNamespace(entries=dict.fromkeys(files), read=lambda paths: files)
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": []}}
        rule = {"rule": "Preserve retries.", "scopes": ["docs", "tools"], "sources": ["R1"], "contract": None}
        model = Mock()
        model.ask.return_value = [{"candidate": "N1", "target": "E2", "rule": "- Preserve retries."}]
        changed, evidence = incremental_files(model, snapshot, [rule], sources)
        self.assertEqual(changed, {shared: files[shared].replace("Prefer retries.", "Preserve retries.")})
        self.assertEqual(evidence[0]["scopes"], ["docs", "tools"])

    def test_remapped_addition_cannot_supply_another_scope_groups_evidence(self):
        docs = ".github/instructions/docs.instructions.md"
        tools = ".github/instructions/tools.instructions.md"
        files = {docs: '---\napplyTo: "docs/**"\n---\n\n# Docs\n\n- Keep this docs rule.\n',
                 tools: '---\napplyTo: "tools/**"\n---\n\n# Tools\n\n- Keep this tools rule.\n'}
        snapshot = SimpleNamespace(entries=files, read=lambda paths: {path: files[path] for path in paths})
        sources = {"R1": {"kind": "review", "path": "docs/example.md", "urls": ["docs review"]},
                   "R2": {"kind": "review", "path": "tools/a.py", "urls": ["tools review"]}}
        rules = [{"scopes": ["docs"], "rule": "Document retries.", "sources": ["R1"], "contract": None},
                 {"scopes": ["tools"], "rule": "Preserve timeout details.", "sources": ["R2"], "contract": None}]
        names = {("docs",): ("proposed-docs", "Documentation rules"), ("tools",): ("docs", "Tool rules")}
        model = Mock()
        for order in (("N1", "N2"), ("N2", "N1")):
            with self.subTest(order=order), patch("incremental_instructions.name_files", return_value=names):
                model.ask.return_value = [{"candidate": candidate, "target": None} for candidate in order]
                changed, evidence = incremental_files(model, snapshot, rules, sources)
                self.assertEqual(changed, {docs: files[docs] + "\n- Document retries.\n",
                                           tools: files[tools] + "\n- Preserve timeout details.\n"})
                self.assertEqual({row["file"]: row["sources"][0]["urls"] for row in evidence},
                                 {docs: ["docs review"], tools: ["tools review"]})

    def test_evidence_uses_one_changed_line_comment_per_rule_with_artifact_fallback(self):
        text = "# Rules\n\n- First rule.\n\n- Updated rule.\n"
        diff = ("+++ b/.github/copilot-instructions.md\n@@ -0,0 +3 @@\n+- First rule.\n"
                "@@ -5 +5 @@\n-- Old rule.\n+- Updated rule.\n")
        rows = [{"id": name, "file": ROOT_INSTRUCTIONS, "rule": rule, "contract": None,
                 "sources": [{"urls": ["review", "before", "after", "review"]}]}
                for name, rule in (("first", "First rule."), ("updated", "Updated rule."), ("missing", "No anchor."))]
        github = Mock()
        github.write.side_effect = [None, GitHubError("comment permission denied")]
        with patch("publish_instructions.git", side_effect=[diff, text, text, text]), patch("builtins.print") as prints:
            evidence_comments(github, "open-telemetry/example", 1, "a" * 40, "b" * 40, Path("repo.git"), rows)
        self.assertEqual(github.write.call_count, 2)
        self.assertEqual([call.args[2]["line"] for call in github.write.call_args_list], [3, 5])
        self.assertEqual(github.write.call_args_list[0].args[2]["body"].count("- review"), 1)
        self.assertEqual(sum("evidence artifact" in call.args[0] for call in prints.call_args_list), 2)

    def test_no_patch_or_preview_never_creates_or_inspects_a_pr(self):
        for empty, preview in ((True, False), (False, True)):
            with (self.subTest(empty=empty, preview=preview), TemporaryDirectory() as work,
                  patch("publish_instructions.GitHub") as github_type,
                  patch("publish_instructions.push_fork") as fork):
                root = Path(work)
                (root / "copilot-instructions.patch").write_bytes(b"" if empty else b"patch")
                (root / "copilot-instructions.evidence.json").write_text(json.dumps({
                    "repo": "open-telemetry/example", "revision": "a" * 40,
                    "mode": "incremental", "collection_complete": True, "rules": [],
                }), encoding="utf-8")
                github = github_type.return_value
                github.public.return_value = {"archived": False, "disabled": False, "default_branch": "main"}
                publish("example", root, dry_run=preview, incremental=True)
                github.write.assert_not_called()
                github.rest_pages.assert_not_called()
                fork.assert_not_called()


if __name__ == "__main__":
    unittest.main()
