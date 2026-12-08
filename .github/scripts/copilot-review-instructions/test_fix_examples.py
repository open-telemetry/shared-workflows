import copy
import json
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
from collect_hosted import STAGING_REF, export_snapshot
from fix_examples import (EXAMPLE_VERSION, backfill, build_example, capture_examples, fix_survives, saved_examples,
                          validate_examples)
from github_data import DataError, DeadlineExhausted, blob_url
from git_evidence import CommitUnavailable, GitEvidence, GitUnavailable
from prepared import PREPARED_VERSION, Evidence, digest, json_bytes
from review_instructions import archived_examples
from shared_data import SharedData, check_record, judgment_key, public_assessment
from test_scorecard import git_at, shared_remote


DAY = date(2026, 11, 4)
REPO = "open-telemetry/example"


def save_assessment(archive, pull, result, bundle):
    result = dict(result, evidence_digest=digest(bundle))
    key = judgment_key(result["model"], [result["assessment_version"], pull, digest(bundle)], result["reasoning_effort"])
    result["input_digest"] = key
    assessment = public_assessment(pull, result, key)
    archive.put_prepared(pull["repo"], pull["number"], bundle)
    archive.put_judgment(pull["repo"], pull["number"], "complete", key, result)
    return assessment


def fixture(archive, *, count=1, number=1):
    threads = [{"id": str(i), "opened": f"{DAY}T08:00:00Z", "reviewed": "a" * 40,
                "path": "code.py", "url": f"https://github.com/{REPO}/pull/{number}#discussion_r{i}",
                "author": {"login": "person", "__typename": "User"}, "body": "Report the rejected value."}
               for i in range(count)]
    pull = {"repo": REPO, "number": number, "head": "b" * 40, "merge": "b" * 40,
            "merged": f"{DAY}T12:00:00Z", "threads": threads}
    urls = [blob_url(REPO, revision * 40, "code.py") for revision in "ab"]
    bundle = {"version": PREPARED_VERSION, "input": digest(pull),
              "threads": {t["id"]: {"records": {"reviewed-0": 0, "merged-0": 1}} for t in threads},
              "records": [{"url": url, "path": "code.py", "state": "text", "text": text}
                          for url, text in zip(urls, ("report(None)\n", "report(rejected)\n"))]}
    result = {"assessment_version": RETRIEVAL_VERSION, "evidence_digest": digest(bundle),
              "model": "model", "reasoning_effort": "high",
              "threads": [{"id": t["id"], "status": "addressed", "kind": "bug", "evidence": urls}
                          for t in threads]}
    with archive.db:
        archive.db.execute("INSERT INTO pulls VALUES (?, ?, ?, ?, ?)",
                           (REPO, number, str(DAY), pull["merged"], encode(pull)))
        archive.db.execute("INSERT INTO pull_authors VALUES (?, ?, 'person', 'User')", (REPO, number))
        archive.db.execute("INSERT OR IGNORE INTO complete_days VALUES (?, ?)", (REPO, str(DAY)))
    assessment = save_assessment(archive, pull, result, bundle)
    return pull, assessment, bundle


class FixExampleTests(unittest.TestCase):
    def test_roundtrip_reuses_examples_without_git_or_models_and_preserves_verdict(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            root = Path(work)
            pull, assessment, bundle = fixture(archive)
            original = list(archive.db.execute("SELECT payload FROM judgments WHERE stage = 'complete'"))
            checkout, remote = shared_remote(root)
            shared = SharedData(archive, [REPO], remote=str(remote), cwd=checkout, snapshot=True,
                                retrieval_git_root=root / "git")
            shared.load()
            # An old snapshot has assessments and evidence, but no example sidecar.
            shared.publish(include_assessments=True)
            kwargs = {"human": lambda _: True, "bot_pr": lambda *_: False, "require_complete": True}
            with self.assertRaisesRegex(DataError, r"\(missing\)"):
                archived_examples(archive, REPO, (DAY, DAY), **kwargs)
            with patch("fix_examples.Evidence") as evidence:
                report = backfill(archive, [pull], root / "git")
                evidence.return_value.git.prepare.assert_not_called()
            self.assertEqual(report, {"counts": {"changed": 1}, "gaps": [], "pause": None})
            saved = saved_examples(archive, pull, assessment)
            self.assertEqual(saved["threads"][0]["verification"]["method"], "snapshots")
            shared.publish(include_assessments=True)
            shared.publish()
            with closing(Archive(root / "imported.sqlite3")) as imported:
                restored = SharedData(imported, [REPO], remote=str(remote), cwd=checkout, snapshot=True)
                restored.load()
                with patch("fix_examples.Evidence", side_effect=AssertionError("no repeated Git work")):
                    self.assertEqual(backfill(imported, [pull], root / "git"), report)
                    examples, count = archived_examples(imported, REPO, (DAY, DAY), **kwargs)
                self.assertEqual(count, 1)
                self.assertEqual(examples[0]["change"], "-report(None)\n+report(rejected)")
                self.assertEqual(saved_examples(imported, pull, assessment), saved)
            self.assertEqual(list(archive.db.execute("SELECT payload FROM judgments WHERE stage = 'complete'")), original)

    def test_deadline_saves_completed_threads_but_does_not_label_pending_unverifiable(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            pull, assessment, bundle = fixture(archive, count=2)
            with patch("fix_examples.time_remaining", side_effect=[10, DeadlineExhausted("expired")]):
                report = backfill(archive, [pull], Path(work) / "git")
            self.assertEqual(report["pause"], "expired")
            self.assertEqual([row["id"] for row in saved_examples(archive, pull, assessment)["threads"]], ["0"])
            self.assertIn((REPO, "1"), archive.collection_retries("examples"))
            root = Path(work)
            checkout, remote = shared_remote(root)
            shared = SharedData(archive, [REPO], remote=str(remote), cwd=checkout, snapshot=True,
                                retrieval_git_root=root / "git")
            shared.load()
            shared.publish(include_assessments=True)
            with closing(Archive(root / "imported.sqlite3")) as imported:
                SharedData(imported, [REPO], remote=str(remote), cwd=checkout, snapshot=True).load()
                self.assertIn((REPO, "1"), imported.collection_retries("examples"))
                with patch("fix_examples.build_example", wraps=build_example) as build:
                    report = backfill(imported, [pull], root / "git")
                self.assertEqual(report["counts"], {"changed": 2})
                self.assertEqual(build.call_count, 1)
                self.assertNotIn((REPO, "1"), imported.collection_retries("examples"))
                with patch("fix_examples.time_remaining", side_effect=AssertionError("no unfinished work")):
                    self.assertIsNone(backfill(imported, [pull], root / "git")["pause"])

    def test_git_failure_and_publication_rejection_remain_resumable(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            pull, assessment, bundle = fixture(archive)
            with (patch("fix_examples.build_example", side_effect=DataError("Git unavailable")),
                  self.assertLogs(level="WARNING")):
                report = backfill(archive, [pull], Path(work) / "git")
            self.assertEqual(report["counts"], {"missing": 1})
            self.assertIsNone(saved_examples(archive, pull, assessment))

            def check_at_compact_size(path, blob, value):
                with patch("shared_data.MAX_RECORD_BYTES", len(json_bytes(value))):
                    check_record(path, blob, value)

            with patch("shared_data.check_record", side_effect=check_at_compact_size), self.assertLogs(level="WARNING"):
                report = backfill(archive, [pull], Path(work) / "git")
            self.assertEqual(report["counts"], {"missing": 1})
            self.assertIsNone(saved_examples(archive, pull, assessment))
            self.assertIn((REPO, "1"), archive.collection_retries("examples"))
            self.assertEqual(backfill(archive, [pull], Path(work) / "git")["counts"], {"changed": 1})

    def test_unsupported_or_unchanged_git_proof_does_not_block_other_findings(self):
        for entries in (
            [("160000", "commit", revision * 40) for revision in "ab"],
            [("100644", "blob", "a" * 40)] * 2,
        ):
            with (self.subTest(entries=entries), TemporaryDirectory() as work,
                  closing(Archive(Path(work) / "archive.sqlite3")) as archive):
                pull, assessment, bundle = fixture(archive, count=2)
                urls = assessment["threads"][0]["evidence"]
                comparison = f"https://github.com/{REPO}/compare/{'a' * 40}...{'b' * 40}"
                bundle["records"].extend([
                    {"url": url, "path": "code.py", "state": "unavailable"} for url in urls
                ] + [{"url": comparison, "status": "ahead", "patches": [
                    {"path": "code.py", "status": "modified", "patch": ""},
                ]}])
                bundle["threads"]["0"]["records"] = {"reviewed-0": 2, "merged-0": 3, "comparison": 4}
                assessment["threads"][0]["evidence"] = [*urls, comparison]
                assessment = save_assessment(archive, pull, assessment, bundle)
                source = Mock()
                source.git.tree_entry.side_effect = entries
                with patch("fix_examples.Evidence", return_value=source), self.assertLogs(level="WARNING"):
                    report = backfill(archive, [pull], Path(work) / "git")
                self.assertEqual(report["counts"], {"unverifiable": 1, "changed": 1})
                rows = saved_examples(archive, pull, assessment)["threads"]
                self.assertEqual(rows[0], {"id": "0", "status": "unverifiable"})
                self.assertEqual(rows[1]["verification"]["method"], "snapshots")
                with patch("fix_examples.Evidence", side_effect=AssertionError("reuse saved results")):
                    self.assertEqual(backfill(archive, [pull], Path(work) / "git"), report)

    def test_rejected_new_candidate_stays_missing_and_other_threads_continue(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            pull, assessment, bundle = fixture(archive, count=2)

            def reject_first(pull, assessment, value):
                if any(row["id"] == "0" for row in value["threads"]):
                    raise DataError("Rejected new candidate")
                return validate_examples(pull, assessment, value)

            with patch("fix_examples.validate_examples", side_effect=reject_first), self.assertLogs(level="WARNING"):
                report = backfill(archive, [pull], Path(work) / "git")
            self.assertEqual(report["counts"], {"missing": 1, "changed": 1})
            self.assertEqual([row["id"] for row in saved_examples(archive, pull, assessment)["threads"]], ["1"])
            self.assertIn((REPO, "1"), archive.collection_retries("examples"))
            self.assertEqual(backfill(archive, [pull], Path(work) / "git")["counts"], {"changed": 2})

    def test_invalid_saved_examples_are_preserved_without_blocking_other_prs(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            first, assessment, _ = fixture(archive)
            second, _, _ = fixture(archive, number=2)
            archive.put_judgment(REPO, 1, "examples", assessment["input_digest"], {"version": 0})
            original = archive.db.execute("SELECT payload FROM judgments WHERE stage = 'examples'").fetchone()[0]
            with self.assertLogs(level="WARNING"):
                report = backfill(archive, [first, second], Path(work) / "git")
            self.assertEqual(report["counts"], {"failed_prs": 1, "changed": 1})
            self.assertEqual(report["gaps"], [{"url": f"https://github.com/{REPO}/pull/1", "status": "error"}])
            self.assertIn((REPO, "1"), archive.collection_retries("examples"))
            self.assertEqual(archive.db.execute(
                "SELECT payload FROM judgments WHERE stage = 'examples' AND number = 1"
            ).fetchone()[0], original)
            with self.assertRaises(DataError):
                saved_examples(archive, first, assessment)

    def test_collector_reports_backfill_errors_and_still_exports_accepted_progress(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            args = SimpleNamespace(work=root / "collector", artifact=root / "artifact", work_seconds=60)
            path = args.work / "archive.sqlite3"
            checkout, remote = shared_remote(root)
            with closing(Archive(path)) as archive:
                first, first_assessment, bundle = fixture(archive)
                second, assessment, _ = fixture(archive, number=2)
                _, outside_assessment, _ = fixture(archive, number=3)
                capture_examples(archive, first, first_assessment, bundle, root / "git")
                shared = SharedData(archive, [REPO], remote=str(remote), cwd=checkout, snapshot=True,
                                    retrieval_git_root=root / "git")
                shared.load()
                shared.publish(include_assessments=True)
                expected = shared.tip

            invalid = {"version": 0}

            def open_snapshot(archive, expected, git_root):
                shared = SharedData(archive, [REPO], remote=str(remote), cwd=checkout, snapshot=True,
                                    retrieval_git_root=git_root)
                shared.load(expected)
                with archive.db:
                    archive.db.execute("""
                        UPDATE judgments SET payload = ?
                        WHERE repo = ? AND number = 1 AND stage = 'examples' AND fingerprint = ?
                    """, (encode(invalid), REPO, first_assessment["input_digest"]))
                archive.put_judgment(REPO, 3, "examples", outside_assessment["input_digest"], invalid)
                return shared

            output = StringIO()
            with (patch("collect_hosted.REPOS", (REPO,)), patch("collect_hosted.remote_tip", return_value=expected),
                  patch("collect_hosted.open_snapshot", side_effect=open_snapshot),
                  patch("collect_hosted.collect_batch", return_value={"failures": 0}),
                  patch("collect_hosted.git", side_effect=lambda *args: git_at(checkout, *args)),
                  patch("collect_hosted.eligible_pulls", return_value=[first, second]),
                  redirect_stdout(output), self.assertLogs(level="WARNING")):
                self.assertEqual(export_snapshot(args), 1)
            report = json.loads(output.getvalue())
            self.assertTrue(report["updated"])
            self.assertEqual(report["invalid_example_sidecars"], [f"https://github.com/{REPO}/pull/{n}" for n in (1, 3)])
            self.assertEqual(report["fix_example_backfill"]["counts"]["failed_prs"], 1)
            self.assertTrue((args.artifact / "data.bundle").is_file())
            self.assertTrue((args.artifact / "snapshot.json").is_file())
            with closing(Archive(path, readonly=True)) as archive:
                self.assertIn((REPO, "1"), archive.collection_retries("examples"))
                self.assertEqual(archive.get_judgment(REPO, 1, "examples", first_assessment["input_digest"]), invalid)
                self.assertEqual(archive.get_judgment(REPO, 3, "examples", outside_assessment["input_digest"]), invalid)
            first_path = (f"{REPO}/{DAY:%Y-%m}/1.examples.v{EXAMPLE_VERSION}."
                          f"{first_assessment['input_digest']}.json")
            self.assertEqual(git_at(checkout, "rev-parse", f"{STAGING_REF}:{first_path}"),
                             git_at(checkout, "rev-parse", f"{expected}:{first_path}"))
            sidecars = git_at(checkout, "ls-tree", "-r", "--name-only", STAGING_REF).splitlines()
            self.assertIn(f"{REPO}/{DAY:%Y-%m}/2.examples.v{EXAMPLE_VERSION}.{assessment['input_digest']}.json", sidecars)
            self.assertNotIn(f"{REPO}/{DAY:%Y-%m}/3.examples.v{EXAMPLE_VERSION}."
                             f"{outside_assessment['input_digest']}.json", sidecars)

    def test_missing_commits_are_cached_but_transport_failures_are_retried(self):
        for message, status in (("not our ref", "unverifiable"), ("transport failed", "missing")):
            for compared in (False, True):
                with (self.subTest(message=message, compared=compared), TemporaryDirectory() as work,
                      closing(Archive(Path(work) / "archive.sqlite3")) as archive):
                    pull, assessment, bundle = fixture(archive)
                    for record in bundle["records"]:
                        record.update(state="unavailable")
                        record.pop("text")
                    if compared:
                        comparison = f"https://github.com/{REPO}/compare/{'a' * 40}...{'b' * 40}"
                        bundle["records"].append({"url": comparison, "status": "ahead", "patches": [
                            {"path": "code.py", "status": "modified", "patch": ""},
                        ]})
                        bundle["threads"]["0"]["records"]["comparison"] = 2
                        assessment["threads"][0]["evidence"] = [*assessment["threads"][0]["evidence"], comparison]
                    assessment = save_assessment(archive, pull, assessment, bundle)

                    def git(source, *args, **kwargs):
                        if args[0] == "rev-parse":
                            raise GitUnavailable("Unknown revision")
                        if args[0] == "fetch":
                            raise GitUnavailable(message)
                        self.assertIn(args[0], {"init", "config"})
                        return ""

                    with (patch.object(GitEvidence, "git", autospec=True, side_effect=git) as commands,
                          patch("fix_examples.Evidence", wraps=Evidence) as sources, self.assertLogs(level="WARNING")):
                        report = backfill(archive, [pull], Path(work) / "git")
                        fetches = sum(call.args[1] == "fetch" for call in commands.call_args_list)
                        self.assertGreater(fetches, 0)
                        again = backfill(archive, [pull], Path(work) / "git")
                    self.assertEqual(report["counts"], {status: 1})
                    self.assertEqual(again["counts"], {status: 1})
                    later_fetches = sum(call.args[1] == "fetch" for call in commands.call_args_list)
                    if status == "unverifiable":
                        self.assertEqual(later_fetches, fetches)
                        self.assertEqual(sources.call_count, 1)
                        self.assertEqual(saved_examples(archive, pull, assessment)["threads"],
                                         [{"id": "0", "status": "unverifiable"}])
                        self.assertNotIn((REPO, "1"), archive.collection_retries("examples"))
                    else:
                        self.assertGreater(later_fetches, fetches)
                        self.assertEqual(sources.call_count, 2)
                        self.assertIsNone(saved_examples(archive, pull, assessment))
                        self.assertIn((REPO, "1"), archive.collection_retries("examples"))

    def test_missing_commit_does_not_discard_a_verified_archived_alternative(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            pull, assessment, bundle = fixture(archive)
            urls = [blob_url(REPO, revision * 40, "large.py") for revision in "ab"]
            bundle["records"].extend([{"url": url, "path": "large.py", "state": "unavailable"} for url in urls])
            bundle["threads"]["0"]["records"].update({"reviewed-1": 2, "merged-1": 3})
            assessment["threads"][0]["evidence"] = [*assessment["threads"][0]["evidence"], *urls]
            assessment = save_assessment(archive, pull, assessment, bundle)
            source = Evidence(Path(work) / "git", pull)
            source.git.unavailable.update((pull["threads"][0]["reviewed"], pull["merge"]))
            with (patch("fix_examples.Evidence", return_value=source), patch.object(source.git, "prepare"),
                  self.assertLogs(level="WARNING")):
                report = backfill(archive, [pull], Path(work) / "git")
            self.assertEqual(report["counts"], {"changed": 1})
            row = saved_examples(archive, pull, assessment)["threads"][0]
            self.assertEqual(row["example"]["path"], "code.py")
            self.assertEqual(row["verification"]["method"], "snapshots")

    def test_ranked_comparison_falls_back_to_archived_snapshots_only_for_missing_commits(self):
        entries = [("100644", "blob", revision * 40) for revision in "cd"]
        for proof, path, method in (
            (entries, "code.py", "git"),
            (CommitUnavailable("not our ref"), "other.py", "snapshots"),
            (GitUnavailable("transport failed"), None, None),
        ):
            with (self.subTest(proof=proof), TemporaryDirectory() as work,
                  closing(Archive(Path(work) / "archive.sqlite3")) as archive):
                pull, assessment, bundle = fixture(archive)
                decision = assessment["threads"][0]
                other_urls = [blob_url(REPO, revision * 40, "other.py") for revision in "ab"]
                comparison = f"https://github.com/{REPO}/compare/{'a' * 40}...{'b' * 40}"
                bundle["records"][1]["text"] = bundle["records"][0]["text"]
                bundle["records"].extend([
                    {"url": url, "path": "other.py", "state": "text", "text": text}
                    for url, text in zip(other_urls, ("mode = 0\n", "mode = 1\n"), strict=True)
                ] + [{"url": comparison, "status": "ahead", "patches": [
                    {"path": "code.py", "status": "modified", "patch": "@@ -1 +1 @@\n-report(None)\n+report(rejected)\n"},
                ]}])
                bundle["threads"]["0"]["records"].update({"reviewed-1": 2, "merged-1": 3, "comparison": 4})
                decision["evidence"] = [*decision["evidence"], *other_urls, comparison]
                assessment = save_assessment(archive, pull, assessment, bundle)
                source = Mock()
                source.git.tree_entry.side_effect = proof
                with patch("fix_examples.Evidence", return_value=source):
                    report = backfill(archive, [pull], Path(work) / "git")
                saved = saved_examples(archive, pull, assessment)
                if path is None:
                    self.assertEqual(report["counts"], {"missing": 1})
                    self.assertIsNone(saved)
                    self.assertIn((REPO, "1"), archive.collection_retries("examples"))
                else:
                    self.assertEqual(report["counts"], {"changed": 1})
                    row = saved["threads"][0]
                    self.assertEqual((row["example"]["path"], row["verification"]["method"]), (path, method))
                    self.assertEqual(row["citations"], assessment["threads"][0]["evidence"])
                    self.assertNotIn((REPO, "1"), archive.collection_retries("examples"))
                self.assertEqual(source.git.tree_entry.call_count, 2 if method == "git" else 1)

    def test_verified_non_utf8_change_saves_summary_but_is_not_rename_survival_proof(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            root = Path(work)
            checkout, _ = shared_remote(root)
            (checkout / "code.py").write_bytes(b"# caf\xe9\nmode = 0\n")
            git_at(checkout, "add", "code.py")
            git_at(checkout, "commit", "--quiet", "-m", "Add Latin-1 fixture")
            reviewed = git_at(checkout, "rev-parse", "HEAD")
            (checkout / "code.py").write_bytes(b"# caf\xe9\nmode = 1\n")
            git_at(checkout, "commit", "--quiet", "-am", "Change mode")
            merged = git_at(checkout, "rev-parse", "HEAD")
            pull, assessment, bundle = fixture(archive)
            pull.update(merge=merged, head=merged)
            pull["threads"][0]["reviewed"] = reviewed
            urls = [blob_url(REPO, revision, "code.py") for revision in (reviewed, merged)]
            bundle["records"] = [{"url": url, "path": "code.py", "state": "unavailable"} for url in urls]
            assessment["threads"][0]["evidence"] = urls
            assessment = save_assessment(archive, pull, assessment, bundle)
            source = Evidence(root / "git", pull)
            source.git.path = checkout / ".git"
            with (patch("fix_examples.Evidence", return_value=source),
                  patch.object(source.git, "patch", side_effect=GitUnavailable("temporary failure")),
                  self.assertLogs(level="WARNING")):
                self.assertEqual(capture_examples(archive, pull, assessment, bundle, root / "git")["threads"], [])
            with patch("fix_examples.Evidence", return_value=source), self.assertLogs(level="WARNING"):
                value = capture_examples(archive, pull, assessment, bundle, root / "git")
            row = value["threads"][0]
            self.assertEqual(row["example"]["change"], "[Verified file modified; no text excerpt available] code.py")
            self.assertEqual(row["verification"]["method"], "git")
            for label, revision in (("reviewed", reviewed), ("merged", merged)):
                self.assertEqual(row["verification"][label]["state"][2],
                                 git_at(checkout, "rev-parse", f"{revision}:code.py"))
            git_at(checkout, "mv", "code.py", "renamed.py")
            git_at(checkout, "commit", "--quiet", "-m", "Rename Latin-1 fixture")
            renamed = git_at(checkout, "rev-parse", "HEAD")
            with self.assertLogs(level="WARNING"):
                self.assertFalse(fix_survives(source, reviewed, renamed, "code.py", "renamed.py", merged))

    def test_saved_failure_is_distinct_from_missing_and_only_explicitly_retried(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            pull, assessment, bundle = fixture(archive)
            self.assertIsNone(saved_examples(archive, pull, assessment))
            with patch("fix_examples.build_example", return_value={"id": "0", "status": "unverifiable"}) as build:
                capture_examples(archive, pull, assessment, bundle, Path(work))
                capture_examples(archive, pull, assessment, bundle, Path(work))
                self.assertEqual(build.call_count, 1)
            capture_examples(archive, pull, assessment, bundle, Path(work), retry_unverifiable=True)
            self.assertEqual(saved_examples(archive, pull, assessment)["threads"][0]["status"], "changed")

    def test_rejects_mismatched_assessment_merge_duplicate_and_unsafe_examples(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            pull, assessment, bundle = fixture(archive)
            value = capture_examples(archive, pull, assessment, bundle, Path(work))
            for mutate in (
                lambda v: v.update(input_digest="c" * 64),
                lambda v: v["threads"][0]["verification"]["merged"].update(revision="d" * 40),
                lambda v: v["threads"].append(copy.deepcopy(v["threads"][0])),
                lambda v: v["threads"][0]["example"].update(change="token=ghp_" + "x" * 36),
                lambda v: v["threads"][0]["verification"]["merged"].update(path="../escape"),
            ):
                bad = copy.deepcopy(value)
                mutate(bad)
                with self.assertRaises(DataError):
                    validate_examples(pull, assessment, bad)

    def test_cited_fix_survives_rename_and_reverted_fix_is_not_reused(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            root = Path(work)
            checkout, _ = shared_remote(root)
            old, new = "elasticsearch-api-client.yaml", "elasticsearch-native.yaml"
            prefix = "scenarios:\n  search:\n    spans:\n      attributes:\n"
            assertion = "        http.response.status_code: 200\n"
            index = "  index:\n    spans:\n      attributes:\n"
            before = (prefix + assertion + "        db.operation.name: search\n" * 20
                      + index + assertion + "        db.operation.name: index\n")
            after = before.replace(assertion, "", 1)
            (checkout / old).write_text(before, encoding="utf-8")
            git_at(checkout, "add", old)
            git_at(checkout, "commit", "--quiet", "-m", "Add HTTP assertion")
            reviewed = git_at(checkout, "rev-parse", "HEAD")
            (checkout / old).write_text(after, encoding="utf-8")
            git_at(checkout, "commit", "--quiet", "-am", "Remove HTTP assertion")
            fixed = git_at(checkout, "rev-parse", "HEAD")
            git_at(checkout, "mv", old, new)
            git_at(checkout, "commit", "--quiet", "-m", "Rename contract")
            merged = git_at(checkout, "rev-parse", "HEAD")
            pull, assessment, bundle = fixture(archive)
            pull.update(merge=merged, head=merged)
            thread = pull["threads"][0]
            thread.update(reviewed=reviewed, path=old, body="Drop http.response.status_code from the contract.")
            cited = f"https://github.com/{REPO}/commit/{fixed}"
            decision = {"id": "0", "status": "addressed", "kind": "bug",
                        "evidence": [blob_url(REPO, reviewed, old), blob_url(REPO, merged, "README.md"), cited]}
            bundle["threads"] = {"0": {"records": {"change-0": 0}}}
            bundle["records"] = [{"url": cited, "patches": [
                {"path": old, "patch": git_at(checkout, "diff", reviewed, fixed, "--", old)}]}]
            assessment["threads"] = [decision]
            source = Evidence(root / "git", pull)
            source.git.path = checkout / ".git"
            with patch("fix_examples.Evidence", return_value=source):
                value = capture_examples(archive, pull, assessment, bundle, root / "git")
            row = value["threads"][0]
            self.assertEqual(row["example"]["path"], new)
            self.assertIn("-        http.response.status_code: 200", row["example"]["change"])
            self.assertEqual(row["verification"]["method"], "git")
            self.assertEqual(row["verification"]["merged"]["revision"], merged)
            self.assertEqual(row["citations"], decision["evidence"])
            self.assertIn(cited, row["example"]["urls"])
            self.assertFalse(fix_survives(source, fixed, merged, old, new, fixed))
            for text, description in (
                (before, "Restore the search assertion"),
                (before.replace(index + assertion, index), "Remove the assertion from index instead"),
            ):
                with self.subTest(description=description):
                    (checkout / new).write_text(text, encoding="utf-8")
                    git_at(checkout, "commit", "--quiet", "-am", description)
                    pull["merge"] = git_at(checkout, "rev-parse", "HEAD")
                    self.assertEqual(build_example(bundle, pull, thread, decision, source),
                                     {"id": "0", "status": "unverifiable"})


if __name__ == "__main__":
    unittest.main()
