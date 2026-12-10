import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call, patch

from ci_rerun import Actions, Recovery, main, recoveries, report, rerun_failed_jobs


def job(name, attempt=1, conclusion="failure", job_id=1):
    return {"name": name, "run_attempt": attempt, "conclusion": conclusion, "id": job_id}


class RetryTest(unittest.TestCase):
    def test_retry_honors_configured_failure_limit_and_at_most_twice_per_run(self):
        for attempt, failures, limit, outcome in [
            (1, 0, 5, "skipped"),
            (2, 5, 5, "rerun-requested"),
            (2, 6, 5, "failed-job-limit-exceeded"),
            (1, 6, 6, "rerun-requested"),
            (1, 3, 2, "failed-job-limit-exceeded"),
            (3, 6, 5, "skipped"),
        ]:
            with self.subTest(attempt=attempt, failures=failures, limit=limit):
                api = Mock(spec=Actions)
                api.get.return_value = {
                    "run_attempt": attempt, "status": "completed", "conclusion": "failure"
                }
                api.pages.return_value = [
                    *[job(f"test {index}", attempt) for index in range(failures)],
                    job("ci / required-status-check", attempt),
                    job("skipped dependency", attempt, "skipped"),
                ]

                result = rerun_failed_jobs(api, 42, attempt, limit)

                self.assertEqual(result.outcome, outcome)
                if outcome == "rerun-requested":
                    api.request.assert_called_once_with("runs/42/rerun-failed-jobs", method="POST")
                else:
                    api.request.assert_not_called()

    def test_invalid_limits_fail_before_reading_workflow_event(self):
        for limit in ("0", "-1", "2.5"):
            with self.subTest(limit=limit), patch("sys.argv", ["ci_rerun.py", "rerun"]), patch.dict(
                os.environ, {"GITHUB_REPOSITORY": "example/repo", "FAILED_JOB_LIMIT": limit}
            ):
                with self.assertRaisesRegex(ValueError, "failed-job-limit must be a positive integer"):
                    main()

    def test_stale_event_and_attempt_change_during_job_lookup_do_not_rerun_newer_failure(self):
        current = {"run_attempt": 1, "status": "completed", "conclusion": "failure"}
        newer = {**current, "run_attempt": 2}
        for reads, failures in [([newer], 1), ([current, newer], 1), ([current, newer], 6)]:
            with self.subTest(reads=reads, failures=failures):
                api = Mock(spec=Actions)
                api.get.side_effect = reads
                api.pages.return_value = [job(f"test {index}") for index in range(failures)]

                result = rerun_failed_jobs(api, 42, 1, 5)

                self.assertEqual(result.outcome, "skipped")
                api.request.assert_not_called()

    def test_in_progress_or_successful_run_does_not_report_exceeded_limit(self):
        for status, conclusion in [("in_progress", None), ("completed", "success")]:
            with self.subTest(status=status, conclusion=conclusion):
                api = Mock(spec=Actions)
                api.get.return_value = {
                    "run_attempt": 1, "status": status, "conclusion": conclusion,
                }
                result = rerun_failed_jobs(api, 42, 1, 5)
                self.assertEqual(result.outcome, "skipped")
                api.pages.assert_not_called()
                api.request.assert_not_called()

    def test_api_errors_do_not_become_a_retry_decision(self):
        api = Mock(spec=Actions)
        api.get.return_value = {
            "run_attempt": 1, "status": "completed", "conclusion": "failure",
        }
        api.pages.return_value = [job("test")]
        api.request.side_effect = RuntimeError("API request failed")

        with self.assertRaisesRegex(RuntimeError, "API request failed"):
            rerun_failed_jobs(api, 42, 1, 5)

    def test_rerun_command_exports_the_decision_for_downstream_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            output = Path(directory) / "output"
            event.write_text(json.dumps({"workflow_run": {"id": 42, "run_attempt": 1}}))
            with patch("sys.argv", ["ci_rerun.py", "rerun"]), patch.dict(
                os.environ, {
                    "GITHUB_REPOSITORY": "example/repo", "FAILED_JOB_LIMIT": "1",
                    "GITHUB_EVENT_PATH": str(event), "GITHUB_OUTPUT": str(output),
                }
            ), patch("ci_rerun.Actions") as actions, patch("builtins.print"):
                actions.return_value.get.return_value = {
                    "run_attempt": 1, "status": "completed", "conclusion": "failure",
                }
                actions.return_value.pages.return_value = [job("test 1"), job("test 2")]

                main()

            self.assertEqual(output.read_text(), "outcome=failed-job-limit-exceeded\n")


class ReportTest(unittest.TestCase):
    def test_only_automatic_fail_to_pass_with_a_unique_matching_job_is_counted(self):
        api = Mock(spec=Actions)
        api.pages.return_value = [
            job("test (linux)", job_id=10),
            job("test (linux)", 2, "success", 20),
            job("test (windows)", 1, "success"),
            job("test (windows)", 2, "success"),
            job("failed throughout"),
            job("failed throughout", 2),
            job("failed throughout", 3, "success"),
            job("ci / required-status-check"),
            job("ci / required-status-check", 2, "success"),
            job("duplicate"),
            job("duplicate", 1, "success"),
            job("duplicate", 2, "success"),
            job("unrelated new job", 2, "success"),
        ]
        api.get.side_effect = [
            {"triggering_actor": {"login": "github-actions[bot]"}, "conclusion": "failure"},
            {"triggering_actor": {"login": "maintainer"}, "conclusion": "success"},
        ]

        result = list(recoveries(api, "ci.yml", {"id": 42, "run_attempt": 3}))

        self.assertEqual(result, [Recovery("ci.yml", "test (linux)", 42, 10, 20)])
        self.assertEqual(api.get.call_args_list, [call("runs/42/attempts/2"), call("runs/42/attempts/3")])

    def test_summary_groups_recoveries_and_quotes_job_names_without_markdown_injection(self):
        api = Mock(spec=Actions)
        api.repository = "example/repo"
        api.workflow_runs.return_value = [
            {"id": 41, "run_attempt": 1},
            {"id": 42, "name": "CI", "run_attempt": 2},
            {"id": 43, "name": "CI", "run_attempt": 2},
        ]
        name = "build | @owner <img>"
        api.pages.return_value = [
            job(name, job_id=10), job(name, 2, "success", 20),
        ]
        api.get.return_value = {"triggering_actor": {"login": "github-actions[bot]"}}
        now = datetime(2026, 12, 9, 12, tzinfo=UTC)

        summary = report(api, ["ci.yml"], now)

        api.workflow_runs.assert_called_once_with("ci.yml", now - timedelta(days=30), now)
        self.assertIn("| ci&#46;yml | build &#124; &#64;owner &#60;img&#62; | 2 |", summary)
        self.assertIn("[Fail](https://github.com/example/repo/actions/runs/42/job/10)", summary)
        self.assertIn("[Pass](https://github.com/example/repo/actions/runs/43/job/20)", summary)
        self.assertEqual(api.pages.call_count, 2)

    def test_workflow_files_with_the_same_display_name_get_separate_rows(self):
        api = Mock(spec=Actions)
        api.repository = "example/repo"
        api.workflow_runs.side_effect = [
            [{"id": 42, "name": "CI", "run_attempt": 2}],
            [{"id": 43, "name": "CI", "run_attempt": 2}],
        ]
        api.pages.return_value = [job("test", job_id=10), job("test", 2, "success", 20)]
        api.get.return_value = {"triggering_actor": {"login": "github-actions[bot]"}}

        summary = report(api, ["build.yml", "lint.yml"], datetime(2026, 12, 9, tzinfo=UTC))

        rows = [row for row in summary.splitlines() if " | test | " in row]
        self.assertEqual(len(rows), 2)
        self.assertIn("| build&#46;yml | test | 1 |", rows[0])
        self.assertIn("/runs/42/job/", rows[0])
        self.assertIn("| lint&#46;yml | test | 1 |", rows[1])
        self.assertIn("/runs/43/job/", rows[1])

    def test_report_splits_a_capped_search_so_both_sides_are_visible(self):
        api = Actions("example/repo")
        api.get = Mock(side_effect=[
            {"total_count": 1000, "workflow_runs": []},
            {"total_count": 1, "workflow_runs": [{"id": 41}]},
            {"total_count": 1, "workflow_runs": [{"id": 42}]},
        ])
        start = datetime(2026, 12, 8, tzinfo=UTC)
        end = start + timedelta(seconds=3)

        self.assertEqual(list(api.workflow_runs("ci.yml", start, end)), [{"id": 41}, {"id": 42}])
        self.assertEqual(
            [request.kwargs["created"] for request in api.get.call_args_list],
            [
                f"{start.isoformat()}..{end.isoformat()}",
                f"{start.isoformat()}..{(start + timedelta(seconds=1)).isoformat()}",
                f"{(start + timedelta(seconds=2)).isoformat()}..{end.isoformat()}",
            ],
        )


if __name__ == "__main__":
    unittest.main()
