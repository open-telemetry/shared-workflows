import json
import os
import unittest
from contextlib import closing, redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from archive import Archive, encode
from assessment import RETRIEVAL_VERSION
from copilot_model import input_size
from github_data import DataError, GitHubError, blob_url
from incremental_instructions import incremental_files
from incremental_updates import relevant_context, route_findings
from prepared import PREPARED_VERSION, digest
from publish_instructions import apply_draft, evidence_comments, incremental_title, pr_body, publish
from review_instructions import (
    AUTHORING_INSTRUCTIONS, DEDUPLICATE_RULES, INCREMENTAL_FINALIZE, ROOT_INSTRUCTIONS, Snapshot,
    archived_examples, ask_rules, consolidation_batches, consolidation_input, deduplicate_rules, discover_rules,
    draft_rules, git, post_draft_input, validate_rules, validated_edits,
)
from scorecard import main as scorecard_main
from shared_data import judgment_key, public_assessment
from test_scorecard import git_at


class IncrementalInstructionTests(unittest.TestCase):
    def test_destination_selection_includes_assertions_docs_code_and_ci_without_claiming_completeness(self):
        files = {
            "tools/runner.py": "def reject_value(value):\n    return value\n",
            "tests/test_runner.py": "def test_reject_value():\n    assert reject_value('bad') == 'bad'\n",
            "docs/README.md": "# Runners\n\nThe reject_value result preserves the rejected input.\n",
            ".github/workflows/test.yml": "on: pull_request\njobs:\n  test:\n    steps:\n      - run: pytest tests\n",
        }
        snapshot = SimpleNamespace(
            entries={path: ("100644", "a" * 40, len(text)) for path, text in files.items()}, revision="a" * 40,
            read=lambda paths: {path: files[path] for path in paths if path in files},
            containing=lambda term: [path for path, text in files.items() if term in text],
        )
        finding = {"path": "tools/runner.py", "pr": 1, "thread_id": "T1", "urls": ["review", "before", "after"],
                   "review": "Preserve reject_value's input.", "change": "-return None\n+return value"}
        model = Mock()
        model.ask.return_value = {"destination": "none", "reason": "The assertion already covers this requirement.",
                                  "audit_example": None, "file": None}
        selected, edits, decisions = route_findings(model, snapshot, "open-telemetry/example", [finding])
        self.assertEqual((selected, edits), ([], []))
        payload = model.ask.call_args.args[1]
        self.assertIn("assert reject_value", payload["current_context"]["files"]["tests/test_runner.py"]["text"])
        self.assertIn("docs/README.md", payload["current_context"]["files"])
        self.assertIn("tools/runner.py", payload["current_context"]["files"])
        self.assertIn(".github/workflows/test.yml", payload["ci_context"]["files"])
        self.assertIn("unknown, not absent", payload["current_context"]["limitations"])
        self.assertEqual(decisions[0]["destination"], "none")
        self.assertEqual(relevant_context(snapshot, "open-telemetry/example", finding)["revision"], "a" * 40)

    def test_docs_only_draft_and_noop_output_with_maintainer_review(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            repo = root / "repo"
            repo.mkdir()
            git_at(repo, "init", "--quiet", "-b", "main")
            git_at(repo, "config", "core.autocrlf", "false")
            git_at(repo, "config", "user.name", "Fixture")
            git_at(repo, "config", "user.email", "fixture@example.test")
            (repo / "README.md").write_text("# Report\n\nFindings include closed reviews.\n",
                                          encoding="utf-8", newline="")
            git_at(repo, "add", ".")
            git_at(repo, "commit", "--quiet", "-m", "Fixture")
            snapshot = Snapshot(repo / ".git")
            archive = root / "archive.sqlite3"
            with closing(Archive(archive)):
                pass
            review = "https://github.com/open-telemetry/example/pull/1#discussion_r1"
            finding = {"path": "README.md", "pr": 1, "thread_id": "T1", "urls": [review, "before", "after"],
                       "review": "Clarify Findings.", "change": "-closed\n+verified"}
            content = "# Report\n\nFindings include reviews.\n\n## Interpretation\n\nA finding has a verified fix.\n"
            model = Mock()
            model.ask.side_effect = [
                {"destination": "docs", "file": "README.md", "reason": "Clarify what the report counts.",
                 "audit_example": None},
                {"README.md": {"content": content, "citations": [{"candidate": "E1", "line": 7}]}},
                {"destination": "none", "file": None, "reason": "Already covered.", "audit_example": None},
            ]
            output, noop = root / "output", root / "noop"
            args = ["draft-instructions", "--archive", str(archive), "--repo", "open-telemetry/example",
                    "--window", "2026-10-04", "2026-10-04", "--incremental", "--output-dir"]
            with (patch("scorecard.Snapshot.fetch", return_value=snapshot),
                  patch("scorecard.archived_examples", return_value=([finding], 1)),
                  patch("scorecard.Copilot", return_value=model),
                  patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(root / "summary")})):
                self.assertEqual(scorecard_main([*args, str(output)]), 0)
                self.assertEqual(scorecard_main([*args, str(noop)]), 0)
            self.assertEqual(model.ask.call_count, 3)
            self.assertEqual((noop / "copilot-instructions.patch").read_bytes(), b"")
            artifact = (output / "copilot-instructions.patch").read_bytes()
            data = json.loads((output / "copilot-instructions.evidence.json").read_text(encoding="utf-8"))
            self.assertNotIn("edits", data)
            self.assertEqual(data["draft_files"], ["README.md"])
            self.assertIn(review, pr_body("incremental", data["rules"]))
            self.assertIn("Clarify what the report counts.", pr_body("incremental", data["rules"]))
            self.assertEqual(model.ask.call_args_list[1].args[1]["existing_files"]["README.md"],
                             "# Report\n\nFindings include closed reviews.\n")

            def local_git(*args, **kwargs):
                return git(*(repo.as_uri() if arg == "https://github.com/open-telemetry/example.git" else arg
                             for arg in args), **kwargs)

            with patch("publish_instructions.git", side_effect=local_git):
                directory, commit = apply_draft("open-telemetry/example", "main", artifact, snapshot.revision,
                                               root / "publish", incremental=True)
                self.assertEqual(git("show", f"{commit}:README.md", git_dir=directory), content)
                self.assertEqual(incremental_title(directory, snapshot.revision, commit, data["rules"]),
                                 "Update docs")

    def test_incremental_publisher_leaves_content_review_to_maintainers(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            repo = root / "repo"
            repo.mkdir()
            git_at(repo, "init", "--quiet", "-b", "main")
            git_at(repo, "config", "core.autocrlf", "false")
            git_at(repo, "config", "user.name", "Fixture")
            git_at(repo, "config", "user.email", "fixture@example.test")
            (repo / "runner.go").write_text("package runner\n\nvar value = 1\n", encoding="utf-8", newline="")
            git_at(repo, "add", ".")
            git_at(repo, "commit", "--quiet", "-m", "Fixture")
            snapshot = Snapshot(repo / ".git")
            content = "package runner\n\n// Callers consume the configured value.\nvar value = 2\n"
            update = {"kind": "comment", "file": "runner.go", "reason": "Explain the configuration.",
                      "finding": {"path": "runner.go", "urls": ["review", "before", "after"]}, "evidence": {}}
            model = Mock(ask=Mock(return_value={
                "runner.go": {"content": content, "citations": [{"candidate": "E1", "line": 3}]},
            }))
            files, evidence = incremental_files(model, snapshot, [], {}, updates=[update])
            artifact, _ = snapshot.replacement(files, root / "index", preserve=True)

            def local_git(*args, **kwargs):
                return git(*(repo.as_uri() if arg == "https://github.com/open-telemetry/example.git" else arg
                             for arg in args), **kwargs)

            with patch("publish_instructions.git", side_effect=local_git):
                directory, commit = apply_draft("open-telemetry/example", "main", artifact, snapshot.revision,
                                               root / "publish", incremental=True)
                self.assertEqual(git("show", f"{commit}:runner.go", git_dir=directory), content)
                self.assertEqual(incremental_title(directory, snapshot.revision, commit, evidence), "Update comments")
                with self.assertRaisesRegex(DataError, "non-instruction"):
                    apply_draft("open-telemetry/example", "main", artifact, snapshot.revision, root / "full")
                with self.assertRaisesRegex(DataError, "advanced"):
                    apply_draft("open-telemetry/example", "main", artifact, "b" * 40,
                                root / "stale", incremental=True)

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

        def answer(prompt, data, *, stage):
            self.assertLessEqual(input_size(prompt, data), maximum)
            if prompt == DEDUPLICATE_RULES:
                self.assertEqual(stage, "deduplication")
                self.assertEqual(len(data["rules"]), 3)
                return [["F2", "F1"], ["F3"]]
            self.assertEqual(stage, "consolidation")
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

        def edit(prompt, data, *, stage):
            self.assertEqual(stage, "editing")
            self.assertLessEqual(input_size(prompt, data), maximum - 14_000)
            self.assertEqual(len(data["draft"]), 1)
            return []

        current = {"other/runner/main.py": "report(rejected)\n"}
        snapshot = SimpleNamespace(entries={path: ("100644", "a" * 40, len(text))
                                            for path, text in current.items()},
                                   revision="a" * 40,
                                   containing=lambda _: [],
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

    def test_draft_modes_skip_unverified_examples_and_use_verified_examples_in_window(self):
        repo = "open-telemetry/example"
        first, last = date(2026, 10, 4), date(2026, 10, 5)
        path, review = "tools/a.py", "Report the rejected value."
        reviewed, merged = "a" * 40, "b" * 40
        before, after = (blob_url(repo, rev, path) for rev in (reviewed, merged))
        pair = {side: {"source": f"{side}-0", "path": path, "url": url, "excerpt": text}
                for side, url, text in (("reviewed", before, "hidden"), ("merged", after, "shown"))}
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            pulls = []
            for number, day in enumerate(("2026-10-03", "2026-10-04", "2026-10-05", "2026-10-06"), 1):
                thread = {"id": str(number), "body": review, "path": path, "reviewed": reviewed,
                          "opened": f"{day}T08:00:00Z", "author": {"__typename": "User", "login": "reviewer"},
                          "url": f"https://github.com/{repo}/pull/{number}#discussion_r{number}"}
                pull = {"repo": repo, "number": number, "merge": merged,
                        "merged": f"{day}T23:59:59Z", "threads": [thread]}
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
            with self.assertRaisesRegex(DataError, "needs a current assessment"):
                archived_examples(archive, repo, (first, last), **kwargs)

            def save(pull, stage, example):
                ident = pull["threads"][0]["id"]
                bundle = {
                    "version": PREPARED_VERSION, "input": digest(pull),
                    "threads": {ident: {"records": {"reviewed-0": 0, "merged-0": 1}}},
                    "records": [{"path": path, "url": url, "state": "text", "text": text}
                                for url, text in ((before, "hidden"), (after, "shown"))],
                }
                evidence = digest(bundle)
                result = {"assessment_version": RETRIEVAL_VERSION, "evidence_digest": evidence,
                          "model": "model", "reasoning_effort": "high",
                          "threads": [{"id": ident, "kind": "bug", "status": "addressed",
                                       "evidence": [before, after], "example": example}]}
                key = judgment_key("model", [RETRIEVAL_VERSION, pull, evidence], "high")
                archive.put_prepared(repo, pull["number"], bundle)
                archive.put_judgment(repo, pull["number"], stage, key,
                                     public_assessment(pull, result, key, bundle=bundle))

            save(pulls[1], "complete", None)
            save(pulls[2], "published", pair)
            args = ["draft-instructions", "--archive", str(Path(work) / "archive.sqlite3"),
                    "--repo", repo, "--window", str(first), str(last)]
            modes = {"full": "--require-complete", "incremental": "--incremental"}
            unverified = pulls[1]["threads"][0]["url"]
            warning = ("::warning::Skipping addressed review finding with no verified fix example. "
                       f"Inspect the archived thread: {unverified}")
            verified = pulls[2]["threads"][0]
            expected = [{"path": path, "change": "-hidden\n+shown", "urls": [verified["url"], before, after],
                         "review": review, "pr": pulls[2]["number"], "thread_id": verified["id"]}]
            snapshot = Mock(revision="c" * 40, replacement=Mock(return_value=(b"", [])))
            with (patch("scorecard.Snapshot.fetch", return_value=snapshot) as fetch,
                  patch("scorecard.Copilot"), patch("scorecard.log") as log,
                  patch("scorecard.draft_rules", return_value=([], {})) as draft,
                  patch("scorecard.route_findings", return_value=(expected, [], [])),
                  patch("scorecard.render_rules", return_value=({}, [])),
                  patch.dict(os.environ, {"GITHUB_ACTIONS": "true"})):
                for mode, flag in modes.items():
                    with self.subTest(mode=mode):
                        output = Path(work) / mode
                        command = [*args, flag, "--output-dir", str(output)]
                        fetch.reset_mock()
                        draft.reset_mock()
                        with redirect_stdout(StringIO()) as stdout:
                            self.assertEqual(scorecard_main([*command, "--min-examples", "2"]), 1)
                        self.assertEqual(stdout.getvalue().splitlines(), [warning])
                        self.assertIn("Need at least 2 paired review examples; only 1 available", log.call_args.args[0])
                        fetch.assert_not_called()
                        draft.assert_not_called()
                        with redirect_stdout(StringIO()) as stdout:
                            self.assertEqual(scorecard_main([*command, "--min-examples", "1"]), 0)
                        self.assertEqual(stdout.getvalue().splitlines(), [warning, str(output / "copilot-instructions.patch")])
                        self.assertEqual(draft.call_args.args[3], expected)
                        self.assertEqual(draft.call_args.kwargs["incremental"], mode == "incremental")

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
            summary = root / "summary"
            model = Mock()
            with (patch("scorecard.Snapshot.fetch", return_value=Snapshot(repo / ".git")),
                  patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}),
                  patch("scorecard.Copilot", return_value=model)):
                self.assertEqual(scorecard_main([
                    "draft-instructions", "--archive", str(root / "archive.sqlite3"), "--repo",
                    "open-telemetry/example", "--window", "2026-10-04", "2026-10-04",
                    "--incremental", "--output-dir", str(output),
                ]), 0)
            model.ask.assert_not_called()
            self.assertIn("No model requests were recorded.", summary.read_text(encoding="utf-8"))
            self.assertEqual((output / "copilot-instructions.patch").read_bytes(), b"")
            evidence = json.loads((output / "copilot-instructions.evidence.json").read_text(encoding="utf-8"))
            self.assertTrue(evidence["collection_complete"])
            self.assertEqual(evidence["rules"], [])

    def test_incremental_file_proposals_apply_as_is_and_preserve_omitted_files(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            repo = root / "repo"
            repo.mkdir()
            git_at(repo, "init", "--quiet", "-b", "main")
            git_at(repo, "config", "core.autocrlf", "false")
            git_at(repo, "config", "user.name", "Fixture")
            git_at(repo, "config", "user.email", "fixture@example.test")
            files = {ROOT_INSTRUCTIONS: "# Root\n\n- Keep retries.\n- Report errors.\n",
                     AUTHORING_INSTRUCTIONS: "Keep the authoring guide.\n",
                     ".github/instructions/docs.instructions.md": '---\napplyTo: "docs/**"\n---\n\n- Check links.\n'}
            for path, text in files.items():
                file = repo / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text, encoding="utf-8", newline="")
            git_at(repo, "add", ".")
            git_at(repo, "commit", "--quiet", "-m", "Fixture")
            snapshot = Snapshot(repo / ".git")
            sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": ["review", "before", "after"]}}
            candidate = {"scopes": [], "rule": "Report rejected values.", "sources": ["R1"], "contract": None}
            scoped = ".github/instructions/tools.instructions.md"
            proposed = {
                ROOT_INSTRUCTIONS: "# Error reporting\n\n1. Preserve retries.\n2. Report rejected values.\n",
                scoped: '---\napplyTo: "tools/**"\n---\n\n- Report runner timeouts.\n',
            }
            model = Mock()
            model.ask.return_value = {
                ROOT_INSTRUCTIONS: {"content": proposed[ROOT_INSTRUCTIONS], "citations": [{"candidate": "N1", "line": 4}]},
                scoped: {"content": proposed[scoped], "citations": [{"candidate": "N2", "line": 5}]},
            }
            candidates = [candidate, dict(candidate, scopes=["tools"], rule="Report runner timeouts.")]
            changed, evidence = incremental_files(model, snapshot, candidates, sources)
            self.assertEqual(changed, proposed)
            self.assertEqual([(row["file"], row["line"], row["sources"]) for row in evidence],
                             [(ROOT_INSTRUCTIONS, 4, [sources["R1"]]), (scoped, 5, [sources["R1"]])])
            artifact, removed = snapshot.replacement(changed, root / "index", preserve=True)
            self.assertEqual(removed, [])

            def local_git(*args, **kwargs):
                url = "https://github.com/open-telemetry/example.git"
                return git(*(repo.as_uri() if arg == url else arg for arg in args), **kwargs)

            with patch("publish_instructions.git", side_effect=local_git):
                git_dir, commit = apply_draft("open-telemetry/example", "main", artifact, snapshot.revision,
                                             root / "publish", incremental=True)
                for path, text in (files | proposed).items():
                    self.assertEqual(git("show", f"{commit}:{path}", git_dir=git_dir, binary=True).decode("utf-8"),
                                     text)
                for index, (name, content, error) in enumerate((
                    (ROOT_INSTRUCTIONS, f"Sample `Bearer {'a' * 32}`.\n", "public-data check"),
                    (AUTHORING_INSTRUCTIONS, "Replacement guide.\n", "authoring guide"),
                )):
                    with self.subTest(name=name):
                        bad_patch, _ = snapshot.replacement({name: content}, root / f"bad-index-{index}", preserve=True)
                        with self.assertRaisesRegex(DataError, error):
                            apply_draft("open-telemetry/example", "main", bad_patch, snapshot.revision,
                                        root / f"reject-{index}", incremental=True)

    def test_incremental_model_proposals_require_safe_paths_text_and_known_citations(self):
        snapshot = SimpleNamespace(entries={}, read=lambda _: {})
        sources = {"R1": {"kind": "review", "path": "tools/a.py", "urls": ["review"]}}
        candidate = {"scopes": [], "rule": "Report errors.", "sources": ["R1"], "contract": None}
        proposal = {"content": "- Report errors.\n", "citations": [{"candidate": "N1", "line": 1}]}
        model = Mock()
        for path, value, error in (
            (AUTHORING_INSTRUCTIONS, proposal, "authoring guide"),
            (".github/instructions/../../other.instructions.md", proposal, "repository path"),
            (ROOT_INSTRUCTIONS, dict(proposal, content=f"Sample `Bearer {'a' * 32}`.\n"), "public-data check"),
            (ROOT_INSTRUCTIONS, dict(proposal, citations=[{"candidate": "N2", "line": 1}]), "supplied candidate"),
        ):
            with self.subTest(path=path, error=error):
                model.ask.return_value = {path: value}
                with self.assertRaisesRegex(DataError, error):
                    incremental_files(model, snapshot, [candidate], sources)

    def test_evidence_uses_one_changed_line_comment_per_rule_with_artifact_fallback(self):
        text = "# Rules\n\n- First rule.\n\n2. Updated rule.\n"
        diff = ("+++ b/.github/copilot-instructions.md\n@@ -0,0 +3 @@\n+- First rule.\n"
                "@@ -5 +5 @@\n-- Old rule.\n+2. Updated rule.\n")
        rows = [{"id": name, "file": ROOT_INSTRUCTIONS, "rule": rule, "contract": None,
                 "sources": [{"urls": ["review", "before", "after", "review"]}]}
                for name, rule in (("first", "First rule."), ("updated", "Candidate text."), ("missing", "No anchor."))]
        rows[1]["line"] = 5
        rows[2]["line"] = 4
        github = Mock()
        github.write.side_effect = [None, GitHubError("comment permission denied")]
        with patch("publish_instructions.git", side_effect=[diff, text]), patch("builtins.print") as prints:
            evidence_comments(github, "open-telemetry/example", 1, "a" * 40, "b" * 40, Path("repo.git"), rows)
        self.assertEqual(github.write.call_count, 2)
        self.assertEqual([call.args[2]["line"] for call in github.write.call_args_list], [3, 5])
        self.assertEqual(github.write.call_args_list[0].args[2]["body"].count("- review"), 1)
        self.assertEqual(sum("evidence artifact" in call.args[0] for call in prints.call_args_list), 2)

    def test_evidence_combines_citations_on_the_same_file_and_line(self):
        scoped = ".github/instructions/tools.instructions.md"
        diffs = [f"+++ b/{path}\n@@ -0,0 +5 @@\n+- {rule}\n"
                 for path, rule in ((ROOT_INSTRUCTIONS, "Merged rule."), (scoped, "Scoped rule."))]
        rows = [
            {"id": "first", "file": ROOT_INSTRUCTIONS, "line": 5, "contract": {"quote": "First excerpt."},
             "sources": [{"urls": ["review-1", "shared"]}]},
            {"id": "scoped", "file": scoped, "line": 5, "contract": None,
             "sources": [{"urls": ["scoped-review"]}]},
            {"id": "second", "file": ROOT_INSTRUCTIONS, "line": 5, "contract": {"quote": "Second excerpt."},
             "sources": [{"urls": ["review-2", "shared"]}]},
        ]
        github = Mock()
        with patch("publish_instructions.git", side_effect=diffs) as diff:
            evidence_comments(github, "open-telemetry/example", 1, "a" * 40, "b" * 40, Path("repo.git"), rows)
        self.assertEqual([call.args[-1] for call in diff.call_args_list],
                         [f":(literal){ROOT_INSTRUCTIONS}", f":(literal){scoped}"])
        self.assertEqual(
            [(call.args[2]["path"], call.args[2]["line"], call.args[2]["body"])
             for call in github.write.call_args_list],
            [(ROOT_INSTRUCTIONS, 5, "Evidence for this rule:\n\n- review-1\n- shared\n- review-2"
                                   "\n\nFirst excerpt.\n\nSecond excerpt."),
             (scoped, 5, "Evidence for this rule:\n\n- scoped-review")],
        )

    def test_evidence_anchors_use_hunk_new_ranges_not_patch_content(self):
        with TemporaryDirectory() as work:
            repo = Path(work)
            git_at(repo, "init", "--quiet")
            git_at(repo, "config", "user.name", "Fixture")
            git_at(repo, "config", "user.email", "fixture@example.test")
            git_at(repo, "config", "diff.interHunkContext", "100")
            git_at(repo, "config", "color.diff", "always")
            target = repo / ROOT_INSTRUCTIONS
            target.parent.mkdir()
            target.write_text("# Rules\n\nRemove this line.\n\nKeep this line.\n\nExisting text.\n", encoding="utf-8")
            git_at(repo, "add", ".")
            git_at(repo, "commit", "--quiet", "-m", "Original instructions")
            revision = git_at(repo, "rev-parse", "HEAD")
            target.write_text("# Rules\n\n\nKeep this line.\n\n++attempts;\n++ b/other.instructions.md\n"
                              "+ Added illustrative line.\nExisting text.\n\n- Later cited rule.\n", encoding="utf-8")
            git_at(repo, "add", ".")
            git_at(repo, "commit", "--quiet", "-m", "Update instructions")
            commit = git_at(repo, "rev-parse", "HEAD")
            rows = [{"id": f"line-{line}", "file": ROOT_INSTRUCTIONS, "line": line,
                     "sources": [{"urls": ["review"]}]} for line in (2, 6, 7, 8, 9)]
            rows.append({"id": "later", "file": ROOT_INSTRUCTIONS, "rule": "Later cited rule.",
                         "sources": [{"urls": ["review"]}]})
            github = Mock()
            with patch("builtins.print") as prints:
                evidence_comments(github, "open-telemetry/example", 1, commit, revision, repo / ".git", rows)
        self.assertEqual([(call.args[2]["path"], call.args[2]["line"]) for call in github.write.call_args_list],
                         [(ROOT_INSTRUCTIONS, line) for line in (6, 7, 8, 11)])
        self.assertEqual([call.args[0] for call in prints.call_args_list], [
            "::warning::No changed-line evidence anchor for line-2; use the evidence artifact",
            "::warning::No changed-line evidence anchor for line-9; use the evidence artifact",
        ])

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
