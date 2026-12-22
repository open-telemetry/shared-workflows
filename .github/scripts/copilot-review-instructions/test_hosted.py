import hashlib
import json
import os
import shutil
import unittest
from contextlib import closing, redirect_stderr
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

from archive import Archive, encode
from collect_hosted import assess_batch, capture_days, collect_batch, eligible_pulls, main as collector_main
from config import collection_config, target_repository
from copilot_model import AssessmentError, Copilot
from github_data import BudgetExhausted, DataError, DeadlineExhausted, GitHub, GitHubError, run_command
from draft_hosted import main as draft_main
from model_trace import ModelTrace
from publish_instructions import BOT, BRANCH, apply_draft, pr_body, publish
from review_instructions import ASTRA_PATCH_NAME, DRAFT_VERSION, git
from scorecard import REPOS
from shared_data import COLLECTION_RETRIES, SharedData
from test_scorecard import git_at, shared_remote


class HostedCollectionTests(unittest.TestCase):
    def test_rejected_pr_and_evidence_do_not_block_other_records(self):
        day = date(2026, 10, 4)
        stamp = f"{day}T08:00:00Z"
        repo, other = REPOS[:2]
        pulls = [
            {"repo": repo, "number": 1, "merged": stamp, "threads": ["blocked review"]},
            {"repo": repo, "number": 2, "merged": stamp, "threads": ["accepted review"]},
            {"repo": other, "number": 3, "merged": stamp, "threads": []},
        ]
        args = SimpleNamespace(max_requests=20, max_backfill_days=1, max_assessments=5, max_model_requests=None,
                               max_evidence=5, work=Path("work"))
        with (TemporaryDirectory() as work, closing(Archive(Path(work) / "data.sqlite3")) as archive,
              patch("collect_hosted.capture_days", return_value=[(repo, day, day), (other, day, day)]),
              patch("collect_hosted.GitHub") as github_type, patch("collect_hosted.Copilot"),
              patch("collect_hosted.assess_cached", return_value=(None, False)) as assess,
              patch("collect_hosted.Evidence"),
              patch("collect_hosted.prepare", return_value={"text": "x" * 1001}),
              patch("shared_data.MAX_RECORD_BYTES", 1000),
              patch("shared_data.safe_payload", side_effect=lambda value: value.get("number") != 1)):
            github = github_type.return_value
            github.merged.side_effect = lambda name, *_: {p["number"]: stamp for p in pulls if p["repo"] == name}
            github.pulls.side_effect = lambda _, pending: [(p, (1, 0), None)
                                                          for p in pulls if p["number"] in pending]
            github.pull_authors.side_effect = lambda _, pending: [
                (n, {"login": "person", "__typename": "User"}) for n in pending
            ]
            result = collect_batch(archive, args, day, day + timedelta(days=2), args.work / "git",
                                   admit_until=float("inf"))
            self.assertEqual(result["failures"], 0)
            self.assertEqual(result["public_data_rejections"], {
                "pr_records": 1, "prepared_evidence": 1, "pr_paths": [f"{repo}/2026-10/1.json"],
                "evidence_prs": [f"{repo}#2"],
            })
            self.assertEqual(list(archive.pulls(repo, day, day)), [pulls[1]])
            self.assertEqual(list(archive.pulls(other, day, day)), [pulls[2]])
            self.assertEqual(archive.pending_days(repo, day, day), [day])
            self.assertEqual(archive.pending_days(other, day, day), [])
            self.assertIsNone(archive.get_prepared(pulls[1]))
            self.assertIn((repo, "2"), archive.collection_retries("assessments"))
            self.assertEqual(list(archive.pull_authors(repo, day, day)), [2])
            self.assertEqual(assess.call_count, 1)

    def test_rejected_repository_update_keeps_previous_tree_and_publishes_other_repos(self):
        repo, other = sorted(REPOS[:2])
        rejected = Mock()
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "data.sqlite3")) as archive:
            checkout, remote = shared_remote(Path(work))
            shared = SharedData(archive, [repo, other], remote=str(remote), cwd=checkout, snapshot=True)
            shared.load()
            with archive.db:
                archive.db.executemany("INSERT INTO complete_days VALUES (?, '2026-10-04')", [(repo,), (other,)])
            old = shared.publish()
            with archive.db:
                archive.db.executemany("INSERT INTO complete_days VALUES (?, '2026-10-05')", [(repo,), (other,)])
                archive.db.execute("INSERT INTO pull_line_counts VALUES (?, 1, 5, 0)", (repo,))
            with patch("shared_data.MAX_RECORD_BYTES", 40):
                shared.prepare_commit("refs/heads/candidate", on_rejected_repository=rejected)
            self.assertEqual(git_at(checkout, "show", f"candidate:{repo}/coverage.json"),
                             git_at(checkout, "show", f"{old}:{repo}/coverage.json"))
            self.assertIn("2026-10-05", git_at(checkout, "show", f"candidate:{other}/coverage.json"))
            rejected.assert_called_once()
            self.assertEqual(rejected.call_args.args[0], repo)

    def test_capture_and_author_errors_do_not_skip_other_repositories(self):
        day = date(2026, 10, 4)
        repos = REPOS[:3]
        archive = Mock()
        archive.capture.side_effect = [1, DataError("repository unavailable"), 2]
        archive.capture_authors.side_effect = [DataError("authors unavailable"), 0, 2]
        args = SimpleNamespace(max_requests=10, max_backfill_days=0, max_assessments=5, max_model_requests=None)
        with (patch("collect_hosted.REPOS", repos),
              patch("collect_hosted.capture_days", return_value=[(repo, day, day) for repo in repos]),
              patch("collect_hosted.assessment_queue", return_value=([], [], {})),
              patch("collect_hosted.Copilot") as model):
            trace = Mock(spec=ModelTrace)
            result = collect_batch(archive, args, day, day, Path("git"), admit_until=float("inf"), trace=trace)
        self.assertIs(model.call_args.kwargs["trace"], trace)
        self.assertEqual(result["failures"], 2)
        self.assertEqual([call.args[1] for call in archive.capture.call_args_list], list(repos))
        self.assertEqual([call.args[1] for call in archive.capture_authors.call_args_list], list(repos))

    def test_capture_budget_exhaustion_still_pauses_capture_and_author_lookups(self):
        day = date(2026, 10, 4)
        archive = Mock()
        archive.capture.side_effect = BudgetExhausted("request budget reached")
        args = SimpleNamespace(max_requests=10, max_backfill_days=0, max_assessments=5, max_model_requests=None)
        with (patch("collect_hosted.capture_days", return_value=[(repo, day, day) for repo in REPOS]),
              patch("collect_hosted.assessment_queue", return_value=([], [], {})),
              patch("collect_hosted.Copilot")):
            result = collect_batch(archive, args, day, day, Path("git"), admit_until=float("inf"))
        self.assertEqual(result["failures"], 0)
        self.assertEqual(result["capture_pause"], "request budget reached")
        archive.capture.assert_called_once()
        archive.capture_authors.assert_not_called()

    def test_cutoff_stops_capture_before_its_next_request_and_leaves_partial_day_pending(self):
        day = date(2026, 10, 4)
        today = day + timedelta(days=2)
        repo = REPOS[0]
        stamp = f"{day}T08:00:00Z"
        pull = {"repo": repo, "number": 1, "merged": stamp, "threads": []}
        args = SimpleNamespace(max_requests=180, max_backfill_days=1, max_assessments=None, max_model_requests=None)

        def capture_pulls(github, _repo, _pending):
            github.get("first")
            yield pull, (0, 0), None
            clock.return_value = 1800
            github.get("second")
            self.fail("started another capture request at the cutoff")

        with (TemporaryDirectory() as work, closing(Archive(Path(work) / "data.sqlite3")) as archive,
              patch.object(archive, "capture_authors") as authors,
              patch("collect_hosted.monotonic", return_value=1799) as clock,
              patch("collect_hosted.capture_days", return_value=[(repo, day, day)]),
              patch.object(GitHub, "merged", return_value={1: stamp, 2: stamp}),
              patch.object(GitHub, "pulls", capture_pulls),
              patch("github_data.run_command",
                    return_value=SimpleNamespace(stdout="HTTP/2 200\n\n{}", stderr="", returncode=0)) as request):
            result = collect_batch(archive, args, day, today, Path(work) / "git", admit_until=1800)
            self.assertEqual(list(archive.pulls(repo, day, day)), [pull])
            self.assertEqual(archive.pending_days(repo, day, day), [day])
        request.assert_called_once()
        self.assertIsNone(request.call_args.kwargs["deadline"])
        authors.assert_not_called()
        self.assertEqual(result["api_requests"], 1)
        self.assertEqual(result["failures"], 0)
        self.assertEqual(result["capture_pause"], "30-minute collection admission window elapsed")

    def test_cutoff_allows_admitted_pr_to_finish_after_evidence_preparation_crosses_it(self):
        day = date(2026, 10, 4)
        repo = REPOS[0]
        pulls = [{"repo": repo, "number": number, "merged": f"{day}T08:00:00Z"} for number in (1, 2)]
        args = SimpleNamespace(max_requests=180, max_backfill_days=0, max_model_requests=None, max_assessments=None,
                               max_evidence=None, work=Path("work"))
        archive = Mock()
        archive.get_prepared.return_value = None
        coverage = {repo: {"assessed_prs": 0, "pending_prs": 0, "oldest_pending_at": None}}

        def prepare_pr(_pull, _evidence):
            clock.return_value = 1800
            return {}

        with (patch("collect_hosted.monotonic", return_value=1799) as clock,
              patch("collect_hosted.capture_days", return_value=[]),
              patch("collect_hosted.assessment_queue", return_value=(pulls, [], coverage)),
              patch("collect_hosted.Evidence") as evidence,
              patch("collect_hosted.prepare", side_effect=prepare_pr) as prepare,
              patch("collect_hosted.assess_cached", return_value=([], True)) as assess):
            result = collect_batch(archive, args, day, day, args.work / "git", admit_until=1800)
        self.assertEqual(prepare.call_args.args[0], pulls[0])
        prepare.assert_called_once()
        self.assertIsNone(evidence.call_args.kwargs["deadline"])
        assess.assert_called_once()
        self.assertEqual(assess.call_args.args[3], pulls[0])
        self.assertIsNone(assess.call_args.kwargs["deadline"])
        archive.defer_retry.assert_not_called()
        self.assertEqual(result["completed_assessments"], 1)
        self.assertEqual(coverage[repo]["pending_prs"], 1)
        self.assertEqual(result["failures"], 0)
        self.assertEqual(result["assessment_pause"], "30-minute collection admission window elapsed")

    def test_assessment_budget_pause_stops_the_batch_without_marking_it_failed(self):
        day = date(2026, 10, 4)
        pulls = [{"repo": REPOS[0], "number": number, "merged": f"{day}T08:00:00Z"} for number in (1, 2, 3)]
        archive = Mock()
        archive.pending_days.return_value = []
        archive.pending_authors.return_value = {}
        archive.collection_retries.return_value = {}
        args = SimpleNamespace(max_requests=10, max_backfill_days=0, max_assessments=5, max_model_requests=None,
                               work=Path("work"))
        with (patch("collect_hosted.capture_days", return_value=[]),
              patch("collect_hosted.eligible_pulls", return_value=pulls),
              patch("collect_hosted.Copilot") as model,
              patch("collect_hosted.assess_cached", side_effect=[
                  (None, False), (None, False), (None, False), ([], True), BudgetExhausted("expired"),
              ]) as assess):
            result = collect_batch(archive, args, day, day, args.work / "git", admit_until=float("inf"))
        self.assertEqual(result["assessment_attempts"], 2)
        self.assertEqual(result["completed_assessments"], 1)
        self.assertEqual(result["failures"], 0)
        self.assertEqual(result["assessment_pause"], "expired")
        self.assertEqual(result["repositories"][REPOS[0]]["pending_prs"], 2)
        self.assertEqual(result["repositories"][REPOS[0]]["oldest_pending_at"], f"{day}T08:00:00+00:00")
        self.assertEqual([call.args[3]["number"] for call in assess.call_args_list if call.args[5]], [1, 2])
        archive.defer_retry.assert_called_once_with(REPOS[0], "assessments", 2)
        model.return_value.close.assert_called_once()

    def test_failed_assessment_does_not_take_the_next_batch_slot_from_an_untried_pull(self):
        repo = REPOS[0]
        day = date(2026, 10, 4)
        today = day + timedelta(days=2)
        stamp = f"{day}T08:00:00Z"
        args = SimpleNamespace(max_requests=10, max_backfill_days=0, max_assessments=1, max_model_requests=None,
                               work=Path("work"))
        with (TemporaryDirectory() as work, closing(Archive(Path(work) / "data.sqlite3")) as archive,
              patch("collect_hosted.capture_days", return_value=[]),
              patch.object(archive, "capture_authors"),
              patch.object(archive, "get_prepared", return_value={}),
              patch("collect_hosted.Copilot"),
              patch("collect_hosted.assess_cached", side_effect=[
                  (None, False), (None, False), AssessmentError("classification input too large"),
                  (None, False), (None, False), ([], True),
              ]) as assess):
            with archive.db:
                for number in (1, 2):
                    pull = {"repo": repo, "number": number, "merged": stamp, "threads": ["review"]}
                    archive.db.execute("INSERT INTO pulls VALUES (?, ?, ?, ?, ?)",
                                       (repo, number, str(day), stamp, encode(pull)))
                    archive.db.execute("INSERT INTO pull_authors VALUES (?, ?, 'person', 'User')", (repo, number))

            first = collect_batch(archive, args, day, today, args.work / "git", admit_until=float("inf"))
            second = collect_batch(archive, args, day, today, args.work / "git", admit_until=float("inf"))
            self.assertEqual((first["failures"], second["failures"]), (1, 0))
            self.assertEqual([call.args[3]["number"] for call in assess.call_args_list if call.args[5]], [1, 2])
            self.assertEqual(set(archive.collection_retries("assessments")), {(repo, "1")})

    def test_timed_out_pull_moves_behind_other_work_after_snapshot_reload(self):
        repo = REPOS[0]
        day = date(2026, 10, 4)
        stamp = f"{day}T08:00:00Z"
        args = SimpleNamespace(max_requests=10, max_backfill_days=0, max_assessments=5, max_model_requests=None,
                               work=Path("work"))
        with TemporaryDirectory() as work:
            root = Path(work)
            checkout, remote = shared_remote(root)
            with closing(Archive(root / "first.sqlite3")) as archive:
                shared = SharedData(archive, [repo], remote=str(remote), cwd=checkout, snapshot=True)
                shared.load()
                with archive.db:
                    for number in (1, 2):
                        pull = {"repo": repo, "number": number, "merged": stamp, "threads": ["review"]}
                        archive.db.execute("INSERT INTO pulls VALUES (?, ?, ?, ?, ?)",
                                           (repo, number, str(day), stamp, encode(pull)))
                        archive.db.execute("INSERT INTO pull_authors VALUES (?, ?, 'person', 'User')",
                                           (repo, number))
                archive.defer_retry(repo, "assessments", 1)
                first = shared.publish()
            with closing(Archive(root / "next.sqlite3")) as archive:
                shared = SharedData(archive, [repo], remote=str(remote), cwd=checkout, snapshot=True)
                shared.load(first)
                with (patch("collect_hosted.capture_days", return_value=[]),
                      patch.object(archive, "capture_authors"),
                      patch.object(archive, "get_prepared", return_value={}),
                      patch("collect_hosted.Copilot"),
                      patch("collect_hosted.assess_cached", side_effect=[(None, False)] * 2 + [([], True)] * 2)):
                    collect_batch(archive, args, day, day, args.work / "git", admit_until=float("inf"))
                second = shared.publish()
                self.assertEqual(json.loads(git_at(checkout, "show", f"{second}:{repo}/{COLLECTION_RETRIES}")), {})

    def test_live_windows_precede_bounded_backfill_for_every_repository(self):
        start, today = date(2026, 10, 1), date(2026, 10, 13)
        newest = date(2026, 10, 11)
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "data.sqlite3")) as archive:
            with archive.db:
                archive.db.execute("INSERT INTO complete_days VALUES (?, ?)", (REPOS[0], str(newest)))
            tasks = list(capture_days(archive, start, today, 1))
        self.assertEqual(tasks[:len(REPOS)], [(repo, date(2026, 10, 12), today) for repo in REPOS])
        self.assertEqual(tasks[len(REPOS):], [
            (REPOS[0], date(2026, 10, 10), date(2026, 10, 10)),
            *((repo, newest, newest) for repo in REPOS[1:]),
        ])

    def test_assessments_prefer_latest_merges_within_each_repository(self):
        start, today = date(2026, 10, 1), date(2026, 10, 13)
        repo, other = REPOS[:2]
        pulls = [
            (repo, 1, "2026-10-10T12:00:00Z"),
            (repo, 2, "2026-10-10T08:00:00Z"),
            (repo, 3, "2026-10-01T08:00:00Z"),
            (repo, 4, "2026-10-12T08:00:00Z"),
            (other, 5, "2026-10-01T08:00:00Z"),
        ]
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "data.sqlite3")) as archive:
            with archive.db:
                for name, number, stamp in pulls:
                    pull = {"repo": name, "number": number, "merged": stamp, "threads": ["review"]}
                    archive.db.execute("INSERT INTO pulls VALUES (?, ?, ?, ?, ?)",
                                       (name, number, stamp[:10], stamp, encode(pull)))
                    archive.db.execute("INSERT INTO pull_authors VALUES (?, ?, 'person', 'User')", (name, number))
            self.assertEqual([pull["number"] for pull in eligible_pulls(archive, start, today)], [4, 1, 5, 2, 3])

    def test_run_without_dispatch_caps_prepares_work_and_gives_the_oldest_retry_an_early_slot(self):
        day = date(2026, 10, 4)
        today = day + timedelta(days=3)
        repo = REPOS[0]
        pulls = [
            {"repo": repo, "number": n, "merged": f"{day}T{n:02}:00:00Z"}
            for n in range(1, 14)
        ]
        archive = Mock()
        archive.pending_days.return_value = [day]
        archive.pending_authors.return_value = {14: f"{day}T14:00:00Z"}
        archive.collection_retries.return_value = {(repo, "3"): 2, (repo, "5"): 1}
        archive.get_prepared.return_value = None
        args = SimpleNamespace(max_requests=10, max_backfill_days=0, max_assessments=None,
                               max_evidence=None, max_model_requests=None, work=Path("work"))

        def assessment(_archive, _bundle, model, pull, _audit, allow_model, *_args, **kwargs):
            if not allow_model:
                return ([], False) if pull["number"] == 2 else (None, False)
            self.assertIsNone(kwargs.get("deadline"))
            self.assertIsNone(model.deadline)
            if pull["number"] == 5:
                raise AssessmentError("bad response")
            return [], True

        with (patch("collect_hosted.capture_days", return_value=[]),
              patch("collect_hosted.eligible_pulls", return_value=pulls),
              patch("collect_hosted.Evidence") as evidence,
              patch("collect_hosted.Copilot", wraps=Copilot) as model,
              patch("collect_hosted.GitHub", wraps=GitHub) as github,
              patch("collect_hosted.prepare", return_value={}),
              patch("collect_hosted.assess_cached", side_effect=assessment) as assess):
            result = collect_batch(archive, args, day, today, Path("git"), admit_until=float("inf"))
        self.assertIsNone(github.call_args.kwargs.get("deadline"))
        self.assertFalse(model.call_args.kwargs["limit_request_time"])
        self.assertTrue(all(call.kwargs.get("deadline") is None for call in evidence.call_args_list))
        order = [call.args[3]["number"] for call in assess.call_args_list if call.args[5]]
        self.assertEqual(order, [1, 5, 4, *range(6, 14), 3])
        self.assertEqual(result["prepared_attempts"], 12)
        self.assertEqual(result["assessment_attempts"], 12)
        self.assertEqual(result["completed_assessments"], 11)
        self.assertEqual(result["repositories"][repo], {
            "settled_capture_days": 2, "confirmed_capture_days": 1, "prs_missing_author": 1,
            "eligible_prs": 13, "assessed_prs": 12, "pending_prs": 1,
            "verified_human_examples": 0, "unverifiable_human_examples": 0, "unclear_human_findings": 0,
            "oldest_pending_at": f"{day}T05:00:00+00:00", "oldest_pending_age_days": 3,
        })

    def test_reassessment_uses_the_inclusive_window_without_capture_or_publication(self):
        with TemporaryDirectory() as work, closing(Archive(Path(work) / "archive.sqlite3")) as archive:
            repo = REPOS[0]
            days = ("2026-10-03", "2026-10-04", "2026-10-05", "2026-10-06")
            with archive.db:
                for number, day in enumerate(days, 1):
                    stamp = f"{day}T08:00:00Z"
                    pull = {"repo": repo, "number": number, "merged": stamp, "threads": [
                        {"body": "Report the failure.", "author": {"__typename": "User", "login": "reviewer"}},
                    ]}
                    archive.db.execute("INSERT INTO pulls VALUES (?, ?, ?, ?, ?)",
                                       (repo, number, day, stamp, encode(pull)))
                    archive.db.execute("INSERT INTO pull_authors VALUES (?, ?, 'person', 'User')", (repo, number))
                archive.db.executemany("INSERT INTO complete_days VALUES (?, ?)", [(repo, day) for day in days])

            saved = [{"status": "addressed", "example": None}]
            with (patch("collect_hosted.GitHub", side_effect=AssertionError("no capture")),
                  patch("collect_hosted.remote_tip", side_effect=AssertionError("no snapshot access")),
                  patch("collect_hosted.assess_cached", return_value=(saved, False)) as assess,
                  patch("builtins.print") as output,
                  patch("sys.argv", ["collect_hosted.py", "reassess", "--work", work,
                                     "--start", days[1], "--end", days[2], "--max-assessments", "0"])):
                self.assertEqual(collector_main(), 0)
            self.assertEqual({call.args[3]["number"] for call in assess.call_args_list}, {2, 3})
            coverage = json.loads(output.call_args.args[0])["repositories"][repo]
            self.assertEqual((coverage["confirmed_capture_days"], coverage["unverifiable_human_examples"]), (2, 2))

    def test_dispatch_limits_are_opt_in(self):
        command = ["collect_hosted.py", "collect", "--work", "work", "--artifact", "artifact"]
        with patch("collect_hosted.export_snapshot", return_value=0) as export:
            with patch("sys.argv", command):
                self.assertEqual(collector_main(), 0)
            defaults = export.call_args.args[0]
            self.assertEqual((defaults.max_assessments, defaults.max_evidence, defaults.max_model_requests),
                             (None, None, None))
            self.assertFalse(hasattr(defaults, "work_seconds"))
            with patch("sys.argv", [*command, "--max-assessments", "7", "--max-evidence", "0",
                                    "--max-model-requests", "20"]):
                self.assertEqual(collector_main(), 0)
            limits = export.call_args.args[0]
            self.assertEqual((limits.max_assessments, limits.max_evidence, limits.max_model_requests), (7, 0, 20))

    def test_failed_collection_keeps_checked_trace_and_usage_separate_from_snapshot(self):
        def fail_batch(*_args, admit_until, trace):
            with trace.request("classification", "test-model") as session:
                root = {"type": "span", "spanId": "root", "attributes": {
                    "gen_ai.operation.name": "invoke_agent",
                    "gen_ai.conversation.id": session,
                    "gen_ai.usage.input_tokens": 6,
                    "gen_ai.input.messages": json.dumps([{"content": "public evidence"}]),
                }}
                blocked = {"type": "span", "spanId": "blocked", "attributes": {
                    "gen_ai.output.messages": json.dumps([{"content": "private-token"}]),
                }}
                trace.source.write_text(json.dumps(root) + "\n" + json.dumps(blocked) + "\n", encoding="utf-8")
            raise DataError("collection failed")

        with TemporaryDirectory() as directory, redirect_stderr(StringIO()) as logs:
            work = Path(directory)
            trace_file, summary = work / "checked.jsonl", work / "summary"
            with (patch("sys.argv", ["collect_hosted.py", "collect", "--work", str(work),
                                     "--artifact", str(work / "snapshot"), "--trace-file", str(trace_file)]),
                  patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary), "GH_TOKEN": "private-token"}),
                  patch("collect_hosted.remote_tip", return_value=""),
                  patch("collect_hosted.open_snapshot"),
                  patch("collect_hosted.collect_batch", side_effect=fail_batch) as collect,
                  self.assertLogs(level="WARNING") as warnings):
                self.assertEqual(collector_main(), 1)
            trace = collect.call_args.kwargs["trace"]
            self.assertFalse(trace.source.exists())
            self.assertFalse((work / "snapshot" / "snapshot.json").exists())
            artifact = trace_file.read_text(encoding="utf-8")
            usage = summary.read_text(encoding="utf-8")

        self.assertIn("public evidence", artifact)
        self.assertIn("call=1 stage=classification", logs.getvalue())
        self.assertIn("The collection did not finish.", usage)
        self.assertIn("| classification | test-model | 1/1 | unavailable | 6 |", usage)
        self.assertNotIn("public evidence", logs.getvalue() + usage)
        self.assertNotIn("private-token", artifact + logs.getvalue() + usage + "\n".join(warnings.output))

    def test_early_retry_yields_to_fresh_work_and_resumes_within_same_attempt_limit(self):
        day = date(2026, 10, 4)
        repo = REPOS[0]
        pulls = [{"repo": repo, "number": n, "merged": f"{day}T08:00:00Z"} for n in range(1, 5)]
        args = SimpleNamespace(max_requests=10, max_backfill_days=0, max_assessments=3,
                               max_evidence=0, max_model_requests=None, work=Path("work"))
        deadline = monotonic() + 1000
        seen = []

        def assessment(_archive, _bundle, model, pull, _audit, allow_model, *_args, **kwargs):
            if not allow_model:
                return None, False
            item_deadline = kwargs["deadline"]
            self.assertEqual(model.deadline, item_deadline)
            seen.append((pull["number"], item_deadline))
            if item_deadline != deadline:
                raise DeadlineExhausted("slice expired")
            return [], True

        with (TemporaryDirectory() as work, closing(Archive(Path(work) / "data.sqlite3")) as archive,
              patch.object(archive, "capture_authors"),
              patch.object(archive, "get_prepared", return_value={}),
              patch("collect_hosted.capture_days", return_value=[]),
              patch("collect_hosted.eligible_pulls", return_value=pulls),
              patch("collect_hosted.assess_cached", side_effect=assessment)):
            archive.defer_retry(repo, "assessments", 2)
            archive.defer_retry(repo, "assessments", 4)
            result = assess_batch(archive, args, day, day, Path("git"), deadline=deadline)
            self.assertEqual(set(archive.collection_retries("assessments")), {(repo, "4")})
        self.assertEqual([number for number, _ in seen], [1, 2, 3, 2])
        self.assertLess(seen[1][1], deadline)
        self.assertTrue(all(at == deadline for _, at in (seen[0], *seen[2:])))
        self.assertEqual(result["early_retry_slice"], {
            "repository": repo, "pr": 2, "expired": True, "resumed": True, "completed": True,
        })
        self.assertEqual((result["assessment_attempts"], result["completed_assessments"]), (3, 3))
        self.assertEqual(result["repositories"][repo]["pending_prs"], 1)

    def test_early_retry_request_cap_stops_collection(self):
        day = date(2026, 10, 4)
        repo = REPOS[0]
        pulls = [{"repo": repo, "number": n, "merged": f"{day}T08:00:00Z"} for n in range(1, 4)]
        args = SimpleNamespace(max_requests=10, max_backfill_days=0, max_assessments=None,
                               max_evidence=0, max_model_requests=1, work=Path("work"))
        with (TemporaryDirectory() as work, closing(Archive(Path(work) / "data.sqlite3")) as archive,
              patch.object(archive, "capture_authors"),
              patch.object(archive, "get_prepared", return_value={}),
              patch("collect_hosted.capture_days", return_value=[]),
              patch("collect_hosted.eligible_pulls", return_value=pulls),
              patch("collect_hosted.assess_cached", side_effect=[
                  (None, False), (None, False), (None, False), ([], True),
                  BudgetExhausted("Model request budget exhausted"),
              ]) as assess):
            archive.defer_retry(repo, "assessments", 2)
            result = collect_batch(archive, args, day, day, Path("git"), admit_until=float("inf"))
        self.assertEqual([call.args[3]["number"] for call in assess.call_args_list if call.args[5]], [1, 2])
        self.assertEqual(result["assessment_pause"], "Model request budget exhausted")
        self.assertEqual(result["repositories"][repo]["pending_prs"], 2)

    def test_rejected_backfill_days_do_not_block_untested_days_after_snapshot_reload(self):
        repo = REPOS[0]
        start, today = date(2026, 10, 1), date(2026, 10, 7)
        github = Mock()
        with TemporaryDirectory() as work:
            root = Path(work)
            checkout, remote = shared_remote(root)
            with closing(Archive(root / "first.sqlite3")) as archive:
                shared = SharedData(archive, [repo], remote=str(remote), cwd=checkout, snapshot=True)
                shared.load()
                for offset in range(3):
                    day, number = start + timedelta(days=offset), offset + 1
                    stamp = f"{day}T08:00:00Z"
                    github.merged.return_value = {number: stamp}
                    github.pulls.return_value = [({"number": number, "merged": stamp}, (1, 0), None)]
                    archive.capture(github, repo, day, day, today, accept_pull=lambda *_: False)
                revision = shared.publish()
            with closing(Archive(root / "next.sqlite3")) as archive:
                SharedData(archive, [repo], remote=str(remote), cwd=checkout, snapshot=True).load(revision)
                backfill = [day for name, first, day in capture_days(archive, start, today, 3)
                            if name == repo and first == day]
                self.assertEqual(backfill, [date(2026, 10, 5), date(2026, 10, 4), start])
                self.assertEqual(archive.pending_days(repo, start, start), [start])
                github.merged.return_value, github.pulls.return_value = {}, []
                archive.capture(github, repo, start, start, today)
                self.assertNotIn((repo, str(start)), archive.collection_retries("backfill"))
                self.assertEqual(archive.pending_days(repo, start, start), [])

    def test_snapshot_keeps_evidence_for_opted_out_repo_and_imports_authors(self):
        active, inactive = REPOS[:2]
        with TemporaryDirectory() as work:
            root = Path(work)
            checkout, remote = shared_remote(root)
            with closing(Archive(root / "old.sqlite3")) as archive:
                old = SharedData(archive, [active, inactive], remote=str(remote), cwd=checkout)
                old.load()
                with archive.db:
                    for repo in (active, inactive):
                        when = "2026-10-04T00:00:00Z"
                        pull = {"repo": repo, "number": 1, "merged": when, "threads": []}
                        archive.db.execute("INSERT INTO pulls VALUES (?, ?, ?, ?, ?)",
                                           (repo, 1, "2026-10-04", when, encode(pull)))
                previous = old.publish()
            with closing(Archive(root / "new.sqlite3")) as archive:
                current = SharedData(archive, [active], remote=str(remote), cwd=checkout, snapshot=True)
                current.load(previous)
                self.assertEqual(archive.db.execute("SELECT repo FROM pulls").fetchall(), [(active,)])
                with archive.db:
                    archive.db.execute("INSERT INTO pull_authors VALUES (?, 1, 'opentelemetrybot', 'User')",
                                       (active,))
                current.prepare_commit("refs/heads/candidate", include_assessments=True)
                self.assertEqual(git_at(checkout, "ls-tree", "--name-only", "candidate").splitlines(),
                                 ["open-telemetry", "schema.json"])
                tree = git_at(checkout, "ls-tree", "-r", "--name-only", "candidate")
                self.assertIn(f"{inactive}/2026-10/1.json", tree)
                self.assertIn(f"{active}/pr-authors.json", tree)
            git_at(checkout, "push", str(remote), "refs/heads/candidate:refs/heads/data")
            with closing(Archive(root / "next.sqlite3")) as archive:
                SharedData(archive, [active], remote=str(remote), cwd=checkout, snapshot=True).load()
                self.assertEqual(archive.pull_authors(active, date(2026, 10, 4), date(2026, 10, 4)),
                                 {1: ("opentelemetrybot", "User")})


@patch.dict(os.environ, {"GITHUB_RUN_ID": "42"})
class InstructionPublishingTests(unittest.TestCase):
    def artifact(self, path, repo, revision, *, incremental, complete=True, edits=()):
        artifact = b"nonempty patch"
        (path / "copilot-instructions.patch").write_bytes(artifact)
        (path / "copilot-instructions.evidence.json").write_text(json.dumps({
            "version": DRAFT_VERSION, "repo": repo, "revision": revision, "patch_sha256": hashlib.sha256(artifact).hexdigest(),
            "mode": "incremental" if incremental else "generate", "generation_complete": complete,
            "resolution": "agreement", "edits": edits, "skipped": [],
            **({"collection_complete": True, "window": ["2026-10-01", "2026-10-02"]} if incremental else {}),
        }), encoding="utf-8")

    def test_manual_callers_forward_only_the_publishing_secret(self):
        workflows = Path(__file__).resolve().parents[2] / "workflows"
        for name in ("copilot-review-instructions.yml", "copilot-review-instructions-incremental.yml"):
            with self.subTest(workflow=name):
                caller = (workflows / name).read_text(encoding="utf-8")
                self.assertIn("uses: $/.github/workflows/copilot-review-instructions-run.yml", caller)
                self.assertEqual(caller.split("    secrets:\n", 1)[1].split("    with:\n", 1)[0],
                                 "      OPENTELEMETRYBOT_GITHUB_TOKEN: "
                                 "${{ secrets.OPENTELEMETRYBOT_GITHUB_TOKEN }}\n")
        reusable = (workflows / "copilot-review-instructions-run.yml").read_text(encoding="utf-8")
        secret = reusable.split("    secrets:\n      OPENTELEMETRYBOT_GITHUB_TOKEN:\n", 1)[1]
        self.assertIn("        required: false\n", secret.split("\npermissions:", 1)[0])
        generate, publish_job = reusable.split("\n  publish:\n", 1)
        self.assertNotIn("secrets.OPENTELEMETRYBOT_GITHUB_TOKEN", generate)
        self.assertIn("if: needs.generate.outputs.publish == 'true'", publish_job)
        self.assertIn("    environment: protected\n", publish_job)
        self.assertIn("    steps:\n      - name: Check publishing token\n"
                      "        env:\n          GH_TOKEN: ${{ secrets.OPENTELEMETRYBOT_GITHUB_TOKEN }}\n",
                      publish_job)

    def test_publishing_token_check_rejects_missing_tokens_without_printing_them(self):
        workflow = Path(__file__).resolve().parents[2] / "workflows" / "copilot-review-instructions-run.yml"
        publish_job = workflow.read_text(encoding="utf-8").split("\n  publish:\n", 1)[1]
        check = dedent(publish_job.split("        run: |\n", 1)[1].split("\n      - uses:", 1)[0])
        for token in (None, "", "test-publishing-token"):
            with self.subTest(token_present=bool(token)):
                env = dict(os.environ)
                env.pop("GH_TOKEN", None)
                if token is not None:
                    env["GH_TOKEN"] = token
                result = run_command([shutil.which("bash"), "-c", check], env=env)
                self.assertEqual(result.returncode, 0 if token else 1, result.stderr)
                if token:
                    self.assertEqual(result.stdout, "")
                else:
                    self.assertIn("::error::OPENTELEMETRYBOT_GITHUB_TOKEN is required", result.stdout)
                self.assertNotIn("test-publishing-token", result.stdout + result.stderr)

    def test_draft_rejects_renames_from_outside_instruction_paths(self):
        repo = REPOS[0]
        url = f"https://github.com/{repo}.git"
        with TemporaryDirectory() as work:
            root = Path(work)
            checkout, remote = shared_remote(root)
            revision = git_at(checkout, "rev-parse", "HEAD")
            instruction = ".github/copilot-instructions.md"
            (checkout / instruction).parent.mkdir()
            (checkout / instruction).write_text("Review rules\n", encoding="utf-8")
            git_at(checkout, "add", "--", instruction)

            def local_git(*args, **kwargs):
                return git(*(remote.as_uri() if arg == url else arg for arg in args), **kwargs)

            with patch("publish_instructions.git", side_effect=local_git):
                valid = git("diff", "--cached", "--binary", git_dir=checkout / ".git", binary=True)
                git_dir, commit = apply_draft(repo, valid, revision, root)
                self.assertEqual(git("show", f"{commit}:{instruction}", git_dir=git_dir), "Review rules\n")

                scoped = ".github/instructions/schema.instructions.md"
                (checkout / scoped).parent.mkdir()
                git_at(checkout, "mv", "--", "schema.json", scoped)
                artifact = git("diff", "--cached", "--binary", "--find-renames",
                               git_dir=checkout / ".git", binary=True)
                with self.assertRaisesRegex(DataError, r"non-instruction path: 'schema\.json'"):
                    apply_draft(repo, artifact, revision, root)
                with self.assertRaisesRegex(DataError, r"non-instruction path: 'schema\.json'"):
                    apply_draft(repo, valid, revision, root, astra_patch=artifact)

    def test_both_modes_publish_ready_prs_on_fresh_branches_without_inspecting_other_prs(self):
        repo = "open-telemetry/not-in-backfill"
        revision, commit = "a" * 40, "c" * 40
        fork = f"https://github.com/{BOT}/{repo.split('/')[1]}.git"
        for incremental in (False, True):
            with (self.subTest(incremental=incremental), TemporaryDirectory() as work,
                  patch("publish_instructions.GitHub") as github_type,
                  patch("publish_instructions.push_fork", return_value=fork),
                  patch("publish_instructions.fork_head", return_value=commit),
                  patch("publish_instructions.apply_draft", return_value=(Path("draft.git"), commit)) as apply,
                  patch("publish_instructions.git", return_value="runner.go\0") as push,
                  patch("publish_instructions.evidence_comments"),
                  patch("publish_instructions.request_review")):
                path = Path(work)
                self.artifact(path, repo, revision, incremental=incremental,
                              edits=[{"file": "runner.go", "kind": "comment", "problem": "Callers missed the contract.",
                                      "change": "Read the contract beside the implementation.",
                                      "sources": [{"urls": [f"https://github.com/{repo}/pull/1#discussion_r1"]}]}]
                              if incremental else ())
                github = github_type.return_value
                github.public.return_value = {"archived": False, "disabled": False, "default_branch": "main"}
                github.get.return_value = {"object": {"sha": "b" * 40}}
                github.write.return_value = {"number": 1, "html_url": f"https://github.com/{repo}/pull/1"}
                publish(repo.split("/")[1], path, dry_run=False, incremental=incremental)
                first = github.write.call_args.args[2]
                if incremental:
                    self.artifact(path, repo, revision, incremental=True, edits=[
                        {"file": name, "kind": kind, "problem": "Callers missed the contract.",
                         "change": "Read the contract before changing the caller.",
                         "sources": [{"urls": [f"https://github.com/{repo}/pull/1#discussion_r1"]}]}
                        for name, kind in [(".github/copilot-instructions.md", "instruction"), ("README.md", "docs")]
                    ])
                    push.return_value = ".github/copilot-instructions.md\0README.md\0"
                publish(repo.split("/")[1], path, dry_run=False, incremental=incremental)
                second = github.write.call_args.args[2]
                self.assertNotEqual(first["head"], second["head"])
                self.assertEqual(first["title"], second["title"])
                self.assertEqual(second["base"], "main")
                branch = second["head"].split(":", 1)[1]
                self.assertTrue(branch.startswith(BRANCH))
                self.assertIn(f"--force-with-lease=refs/heads/{branch}:", push.call_args.args)
                self.assertFalse(second["draft"])
                workflow = "Update" if incremental else "Generate"
                self.assertTrue(second["body"].startswith(
                    f"The [{workflow} Copilot review instructions]"
                    "(https://github.com/open-telemetry/shared-workflows/actions/runs/42) "
                    "workflow in `open-telemetry/shared-workflows` opened this PR.\n\n"
                ))
                if incremental:
                    self.assertEqual(second["title"], "Update review guidance based on merged PRs")
                    self.assertIn("merged from 2026-10-01 through 2026-10-02, inclusive (UTC)", second["body"])
                    self.assertNotIn("The authoring guide is unchanged.", second["body"])
                else:
                    self.assertEqual(second["title"], "[shared-workflows] Align Copilot review instructions "
                                                      "with the authoring guide")
                    self.assertIn("It does not use PR history or change `AGENTS.md`.", second["body"])
                github.rest_pages.assert_not_called()
                self.assertEqual(apply.call_args.args[2], revision)
                self.assertEqual(apply.call_args.kwargs["incremental"], incremental)

    def test_evidence_comment_budget_does_not_stop_review_request(self):
        repo = "open-telemetry/example"
        revision, commit = "a" * 40, "c" * 40
        fork = "https://github.com/opentelemetrybot/example.git"
        with (TemporaryDirectory() as work, patch("publish_instructions.GitHub") as github_type,
              patch("publish_instructions.push_fork", return_value=fork),
              patch("publish_instructions.fork_head", return_value=commit),
              patch("publish_instructions.apply_draft", return_value=(Path("draft.git"), commit)),
              patch("publish_instructions.git", return_value=".github/copilot-instructions.md\0"),
              patch("publish_instructions.evidence_comments") as comments,
              patch("publish_instructions.request_review") as review, patch("builtins.print") as prints):
            path = Path(work)
            self.artifact(path, repo, revision, incremental=True, edits=[{
                "file": ".github/copilot-instructions.md", "kind": "instruction",
                "problem": "Callers missed the contract.", "change": "Check the contract when reviewing callers.",
                "sources": [{"urls": [f"https://github.com/{repo}/pull/1#discussion_r1"]}],
            }])
            github = github_type.return_value
            github.public.return_value = {"archived": False, "disabled": False, "default_branch": "main"}
            github.write.return_value = {"number": 1, "html_url": f"https://github.com/{repo}/pull/1"}

            def exhaust_budget(*args):
                review.assert_called_once_with(github, repo, 1, commit)
                raise BudgetExhausted("GitHub request budget exhausted")

            comments.side_effect = exhaust_budget
            publish("example", path, dry_run=False, incremental=True)
            comments.assert_called_once()
            self.assertTrue(any("evidence artifact" in call.args[0] for call in prints.call_args_list))

    def test_update_without_merge_dates_does_not_publish(self):
        with TemporaryDirectory() as work, patch("publish_instructions.GitHub") as github:
            github.return_value.public.return_value = {"archived": False, "disabled": False, "default_branch": "main"}
            path = Path(work)
            self.artifact(path, "open-telemetry/example", "a" * 40, incremental=True)
            evidence_path = path / "copilot-instructions.evidence.json"
            data = json.loads(evidence_path.read_text(encoding="utf-8"))
            del data["window"]
            evidence_path.write_text(json.dumps(data), encoding="utf-8")
            with (patch("publish_instructions.push_fork") as fork,
                  self.assertRaisesRegex(DataError, "missing its UTC merge dates")):
                publish("example", path, dry_run=False, incremental=True)
            fork.assert_not_called()
            github.return_value.write.assert_not_called()

    def test_update_body_lists_each_retained_edit_and_all_its_motivating_reviews(self):
        repo = "open-telemetry/example"
        review = f"https://github.com/{repo}/pull/1#discussion_r1"
        pull = f"https://github.com/{repo}/pull/2"
        body = pr_body({
            "repo": repo, "window": ["2026-10-01", "2026-10-02"],
            "edits": [
                {"file": "README.md", "problem": "Readers counted closed reviews.\n",
                 "change": "Count verified fixes.", "sources": [{"urls": [review]}, {"urls": [pull]}]},
                {"file": ".github/copilot-instructions.md", "problem": "Checks missed [unverified](claims).",
                 "change": "Require evidence.", "sources": [{"urls": [review]}]},
            ], "skipped": [],
        }, incremental=True)
        self.assertIn(f"- README.md: Readers counted closed reviews. Count verified fixes. "
                      f"[review]({review}), [review]({pull}).", body)
        self.assertIn(r"Checks missed \[unverified\](claims).", body)
        self.assertEqual(sum(line.startswith("- ") for line in body.splitlines()), 2)
        self.assertNotIn("May be simpler", body)

    def test_missing_or_invalid_update_body_evidence_never_pushes_even_in_preview(self):
        repo = "open-telemetry/example"
        valid = {"file": "README.md", "kind": "docs", "problem": "Readers counted closed reviews.",
                 "change": "Count verified fixes.",
                 "sources": [{"urls": [f"https://github.com/{repo}/pull/1#discussion_r1"]}]}
        invalid = [
            {"edits": []}, {"edits": [dict(valid, problem=None)]}, {"edits": [dict(valid, change=" ")]},
            {"edits": [dict(valid, sources=[])]}, {"edits": [dict(valid, sources=[{"urls": []}])]},
            {"edits": [dict(valid, sources=[{"urls": ["https://example.test/unverified"]}])]},
            {"skipped": [{"simpler_change": "true"}]},
            {"skipped": [{"simpler_change": True, "reason": "Remove a workaround.", "review_url": None}]},
        ]
        for preview in (False, True):
            for bad in invalid:
                with (self.subTest(preview=preview, bad=bad), TemporaryDirectory() as work,
                      patch("publish_instructions.GitHub") as github,
                      patch("publish_instructions.push_fork") as fork,
                      patch("publish_instructions.apply_draft") as apply):
                    github.return_value.public.return_value = {
                        "archived": False, "disabled": False, "default_branch": "main",
                    }
                    path = Path(work)
                    self.artifact(path, repo, "a" * 40, incremental=True, edits=[valid])
                    evidence_path = path / "copilot-instructions.evidence.json"
                    data = json.loads(evidence_path.read_text(encoding="utf-8"))
                    data.update(bad)
                    evidence_path.write_text(json.dumps(data), encoding="utf-8")
                    with self.assertRaises(DataError):
                        publish("example", path, dry_run=preview, incremental=True)
                    apply.assert_not_called()
                    fork.assert_not_called()
                    github.return_value.write.assert_not_called()

    def test_incomplete_or_mismatched_generation_cannot_publish(self):
        with TemporaryDirectory() as work, patch("publish_instructions.GitHub") as github:
            github.return_value.public.return_value = {"archived": False, "disabled": False, "default_branch": "main"}
            path = Path(work)
            repo = "open-telemetry/example"
            self.artifact(path, repo, "a" * 40, incremental=False, complete=False)
            with self.assertRaisesRegex(DataError, "generation is incomplete"):
                publish("example", path, dry_run=False)
            self.artifact(path, repo, "a" * 40, incremental=False)
            (path / "copilot-instructions.patch").write_bytes(b"Different patch")
            with self.assertRaisesRegex(DataError, "does not match the selected draft"):
                publish("example", path, dry_run=False)
            github.return_value.get.assert_not_called()
            github.return_value.write.assert_not_called()
            revision = "a" * 40
            self.artifact(path, repo, revision, incremental=False)
            with (patch("publish_instructions.apply_draft", side_effect=DataError("Invalid patch")),
                  patch("publish_instructions.push_fork") as fork,
                  self.assertRaisesRegex(DataError, "Invalid patch")):
                publish("example", path, dry_run=False)
            fork.assert_not_called()

    def test_disagreement_requires_the_matching_astra_proposal(self):
        with TemporaryDirectory() as work, patch("publish_instructions.GitHub") as github:
            github.return_value.public.return_value = {"archived": False, "disabled": False, "default_branch": "main"}
            path = Path(work)
            repo = "open-telemetry/example"
            self.artifact(path, repo, "a" * 40, incremental=False)
            evidence_path = path / "copilot-instructions.evidence.json"
            data = json.loads(evidence_path.read_text(encoding="utf-8"))
            proposal = b"Astra proposal"
            data.update(resolution="opus", astra_patch_sha256=hashlib.sha256(proposal).hexdigest())
            evidence_path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(DataError, "missing Astra's last proposal"):
                publish("example", path, dry_run=True)
            (path / ASTRA_PATCH_NAME).write_bytes(b"Different proposal")
            with self.assertRaisesRegex(DataError, "does not match Astra's last proposal"):
                publish("example", path, dry_run=True)
            (path / ASTRA_PATCH_NAME).write_bytes(proposal)
            with patch("publish_instructions.apply_draft", side_effect=DataError("Stop before publishing")) as apply:
                with self.assertRaisesRegex(DataError, "Stop before publishing"):
                    publish("example", path, dry_run=False)
                self.assertEqual(apply.call_args.kwargs["astra_patch"], proposal)
            github.return_value.write.assert_not_called()

    def test_dispatch_accepts_plain_repository_names_without_enrollment(self):
        self.assertEqual(target_repository("NOT-IN-BACKFILL"), "open-telemetry/not-in-backfill")
        for name in ("other/semantic-conventions-conformance", "https://github.com/open-telemetry/example"):
            with self.subTest(name=name), self.assertRaises(DataError):
                target_repository(name)

    def test_collection_config_requires_only_unique_repository_names(self):
        with TemporaryDirectory() as work:
            config = Path(work) / "repositories.json"
            config.write_text('{"start":"2026-01-01","repositories":["example"]}', encoding="utf-8")
            self.assertEqual(collection_config(config), (date(2026, 1, 1), ("open-telemetry/example",)))
            config.write_text('{"start":"2026-01-01","repositories":["example","example"]}', encoding="utf-8")
            with self.assertRaisesRegex(DataError, "unique"):
                collection_config(config)

    def test_manual_dispatch_loads_target_snapshot_and_publishes_unless_preview_or_empty(self):
        repo = "open-telemetry/not-in-backfill"
        for incremental, preview, change in ((False, False, True), (True, False, True),
                                             (True, True, True), (True, False, False)):
            with (self.subTest(incremental=incremental, preview=preview, change=change),
                  TemporaryDirectory() as work, patch("draft_hosted.GitHub") as github,
                  patch("draft_hosted.remote_tip", return_value="a" * 40) as remote,
                  patch("draft_hosted.open_snapshot") as snapshot,
                  patch("draft_hosted.scorecard_main", return_value=0) as scorecard,
                  patch("draft_hosted.datetime") as clock):
                clock.now.return_value.date.return_value = date(2026, 10, 4)
                github.return_value.public.return_value = {"archived": False, "disabled": False}
                root = Path(work)
                output = root / "output"
                (root / "copilot-instructions.patch").write_bytes(b"patch" if change else b"")
                args = ["draft_hosted.py", "--repository", "not-in-backfill", "--work", work, "--artifact", work]
                if incremental:
                    args += ["--incremental", "--start", "2026-10-01", "--end", "2026-10-02"]
                if preview:
                    args.append("--preview")
                with patch("sys.argv", args), patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                    self.assertEqual(draft_main(), 0)
                github.return_value.public.assert_called_once_with(repo)
                draft_args = scorecard.call_args.args[0]
                if incremental:
                    self.assertEqual(snapshot.call_args.args[3], (repo,))
                    self.assertEqual(draft_args[draft_args.index("--window") + 1:draft_args.index("--window") + 3],
                                     ["2026-10-01", "2026-10-02"])
                else:
                    snapshot.assert_not_called()
                    remote.assert_not_called()
                    clock.now.assert_not_called()
                    self.assertNotIn("--window", draft_args)
                    self.assertNotIn("--archive", draft_args)
                self.assertEqual(draft_args[draft_args.index("--trace-file") + 1], str(root / "copilot-trace.jsonl"))
                self.assertEqual(output.read_text(encoding="utf-8"), f"publish={str(change and not preview).lower()}\n")

    def test_generate_does_not_accept_historical_merge_dates(self):
        with (patch("draft_hosted.GitHub") as github, patch("draft_hosted.remote_tip") as remote,
              patch("draft_hosted.scorecard_main") as scorecard, redirect_stderr(StringIO()) as errors):
            github.return_value.public.return_value = {"archived": False, "disabled": False}
            args = ["draft_hosted.py", "--repository", "example", "--work", "work", "--artifact", "work",
                    "--start", "2026-07-01"]
            with patch("sys.argv", args), self.assertRaises(SystemExit) as stopped:
                draft_main()
            self.assertEqual(stopped.exception.code, 1)
            self.assertIn("Only Update accepts merge dates", errors.getvalue())
            remote.assert_not_called()
            scorecard.assert_not_called()

    def test_manual_generation_rejects_invalid_or_incomplete_date_windows(self):
        for bounds in (
                ["--start", "2025-12-31"],
                ["--start", "2026-11-15", "--end", "2026-07-01"],
                ["--start", "2026-12-08"],
                ["--end", "2026-12-08"],
                ["--end", "2026-12-09"],
                ["--incremental"],
                ["--incremental", "--start", "2026-07-01"],
                ["--incremental", "--end", "2026-11-15"]):
            with (self.subTest(bounds=bounds), patch("draft_hosted.GitHub") as github,
                  patch("draft_hosted.remote_tip") as remote,
                  patch("draft_hosted.scorecard_main") as scorecard,
                  patch("draft_hosted.datetime") as clock, redirect_stderr(StringIO()) as errors):
                clock.now.return_value.date.return_value = date(2026, 12, 9)
                github.return_value.public.return_value = {"archived": False, "disabled": False}
                args = ["draft_hosted.py", "--repository", "example", "--work", "work", "--artifact", "work",
                        "--incremental", *(bound for bound in bounds if bound != "--incremental")]
                with patch("sys.argv", args), self.assertRaises(SystemExit) as stopped:
                    draft_main()
                self.assertEqual(stopped.exception.code, 1)
                self.assertIn("Use ordered UTC merge dates from 2026-01-01 through 2026-12-07", errors.getvalue())
                remote.assert_not_called()
                scorecard.assert_not_called()



if __name__ == "__main__":
    unittest.main()
