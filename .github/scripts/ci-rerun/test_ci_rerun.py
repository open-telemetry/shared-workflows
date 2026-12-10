import os
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, call, patch

from ci_rerun import Actions, Recovery, main, recoveries, report, rerun_failed_jobs


def job(name, attempt=1, conclusion="failure", job_id=1):
    return {"name": name, "run_attempt": attempt, "conclusion": conclusion, "id": job_id}


def failed_run(attempt=1, **overrides):
    return {
        "run_attempt": attempt,
        "status": "completed",
        "conclusion": "failure",
        "event": "pull_request",
        "head_sha": "current",
        "head_branch": "feature/test",
        "head_repository": {"full_name": "example/repo", "owner": {"login": "example"}},
        "pull_requests": [{"number": 7}],
        **overrides,
    }


def pull_request(**overrides):
    return {
        "state": "open",
        "head": {
            "sha": "current", "ref": "feature/test", "repo": {"full_name": "example/repo"},
        },
        **overrides,
    }


class RetryTest(unittest.TestCase):
    def test_retry_honors_configured_failure_limit_and_at_most_twice_per_run(self):
        for attempt, failures, limit, should_retry in [
            (1, 0, 5, False),
            (2, 5, 5, True),
            (2, 6, 5, False),
            (1, 6, 6, True),
            (1, 3, 2, False),
            (3, 1, 5, False),
        ]:
            with self.subTest(attempt=attempt, failures=failures, limit=limit):
                api = Mock(spec=Actions)
                api.get.return_value = failed_run(attempt)
                api.repository_get.return_value = pull_request()
                api.pages.return_value = [
                    *[job(f"test {index}", attempt) for index in range(failures)],
                    job("ci / required-status-check", attempt),
                    job("skipped dependency", attempt, "skipped"),
                ]

                rerun_failed_jobs(api, 42, attempt, limit)

                if should_retry:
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
        for reads in [[newer], [current, newer]]:
            with self.subTest(reads=reads):
                api = Mock(spec=Actions)
                api.get.side_effect = reads
                api.pages.return_value = [job("test")]

                rerun_failed_jobs(api, 42, 1, 5)

                api.request.assert_not_called()

    def test_only_the_live_open_pull_request_head_is_retried(self):
        for pull, should_retry, reason in [
            (pull_request(), True, "requested a retry"),
            (pull_request(head={**pull_request()["head"], "sha": "newer"}), False, "stale"),
            (pull_request(state="closed"), False, "closed"),
            (pull_request(head={**pull_request()["head"], "repo": None}), False, "cannot"),
            (pull_request(head={**pull_request()["head"], "sha": None}), False, "cannot"),
            (pull_request(head={**pull_request()["head"], "ref": "other"}), False, "cannot"),
            (
                pull_request(head={
                    **pull_request()["head"], "repo": {"full_name": "fork/repo"},
                }),
                False,
                "cannot",
            ),
        ]:
            with self.subTest(pull=pull):
                api = Mock(spec=Actions)
                api.get.return_value = failed_run()
                api.pages.return_value = [job("test")]
                api.repository_get.return_value = pull

                result = rerun_failed_jobs(api, 42, 1, 5)

                self.assertIn(reason, result)
                if should_retry:
                    self.assertEqual(api.mock_calls[-2:], [
                        call.repository_get("pulls/7"),
                        call.request("runs/42/rerun-failed-jobs", method="POST"),
                    ])
                else:
                    api.request.assert_not_called()

    def test_fork_run_without_associations_requires_one_matching_open_pull_request(self):
        for candidates, sha, reason, should_retry in [
            ([{"number": 7}], "current", "requested a retry", True),
            ([{"number": 7}], "newer", "stale", False),
            ([], "current", "unique open pull request", False),
            ([{"number": 7}, {"number": 8}], "current", "unique open pull request", False),
        ]:
            with self.subTest(candidates=candidates, sha=sha):
                api = Mock(spec=Actions)
                api.get.return_value = failed_run(
                    pull_requests=[],
                    head_repository={"full_name": "fork/repo", "owner": {"login": "fork"}},
                )
                api.pages.return_value = [job("test")]
                api.repository_get.side_effect = [
                    candidates,
                    pull_request(head={
                        "sha": sha, "ref": "feature/test", "repo": {"full_name": "fork/repo"},
                    }),
                ]

                result = rerun_failed_jobs(api, 42, 1, 5)

                self.assertIn(reason, result)
                self.assertEqual(api.repository_get.call_args_list[0], call(
                    "pulls", state="open", head="fork:feature/test", per_page=2,
                ))
                if should_retry:
                    self.assertEqual(api.mock_calls[-2:], [
                        call.repository_get("pulls/7"),
                        call.request("runs/42/rerun-failed-jobs", method="POST"),
                    ])
                else:
                    api.request.assert_not_called()

    def test_ambiguous_associations_and_missing_identity_are_not_guessed(self):
        for overrides in [
            {"pull_requests": [{"number": 7}, {"number": 8}]},
            {"pull_requests": [{}]},
            {"head_sha": None},
            {"head_branch": None},
            {"head_repository": None},
            {"pull_requests": [], "head_repository": {"full_name": "fork/repo"}},
        ]:
            with self.subTest(overrides=overrides):
                api = Mock(spec=Actions)
                api.get.return_value = failed_run(**overrides)
                api.pages.return_value = [job("test")]

                result = rerun_failed_jobs(api, 42, 1, 5)

                self.assertTrue("cannot" in result or "missing" in result)
                api.repository_get.assert_not_called()
                api.request.assert_not_called()

    def test_push_requires_a_current_branch_head_without_a_same_named_tag(self):
        for tags, branch, reason, should_retry in [
            (
                [], {"ref": "refs/heads/feature/test", "object": {"sha": "current"}},
                "requested a retry", True,
            ),
            (
                [], {"ref": "refs/heads/feature/test", "object": {"sha": "newer"}},
                "stale", False,
            ),
            ([], {"ref": "refs/heads/feature/test", "object": {}}, "cannot", False),
            ([], {"ref": "refs/heads/other", "object": {"sha": "current"}}, "cannot", False),
            ([{"ref": "refs/tags/feature/test"}], None, "matches a tag", False),
            (
                [{"ref": "refs/tags/feature/test/nested"}],
                {"ref": "refs/heads/feature/test", "object": {"sha": "current"}},
                "requested a retry",
                True,
            ),
        ]:
            with self.subTest(tags=tags, branch=branch):
                api = Mock(spec=Actions)
                api.repository = "example/repo"
                api.get.return_value = failed_run(event="push", pull_requests=[])
                api.pages.return_value = [job("test")]
                api.repository_get.side_effect = [tags, branch]

                result = rerun_failed_jobs(api, 42, 1, 5)

                self.assertIn(reason, result)
                self.assertEqual(api.repository_get.call_args_list[0], call(
                    "git/matching-refs/tags/feature%2Ftest",
                ))
                if should_retry:
                    self.assertEqual(api.mock_calls[-2:], [
                        call.repository_get("git/ref/heads/feature%2Ftest"),
                        call.request("runs/42/rerun-failed-jobs", method="POST"),
                    ])
                else:
                    api.request.assert_not_called()

    def test_api_lookup_failures_skip_retries(self):
        for event, responses in [
            ("pull_request", [subprocess.CalledProcessError(1, ["gh"])]),
            ("pull_request", [[{"number": 7}], subprocess.CalledProcessError(1, ["gh"])]),
            ("push", [subprocess.CalledProcessError(1, ["gh"])]),
            ("push", [[], subprocess.CalledProcessError(1, ["gh"])]),
        ]:
            with self.subTest(event=event, responses=responses):
                api = Mock(spec=Actions)
                api.repository = "example/repo"
                api.get.return_value = failed_run(event=event, pull_requests=[])
                api.pages.return_value = [job("test")]
                api.repository_get.side_effect = responses

                result = rerun_failed_jobs(api, 42, 1, 5)

                self.assertIn("GitHub API lookup failed; cannot verify the live head", result)
                api.request.assert_not_called()

    def test_unsupported_events_and_foreign_pushes_are_skipped(self):
        for overrides in [
            {"event": "merge_group"},
            {"event": "pull_request_target"},
            {"event": "workflow_dispatch"},
            {"event": None},
            {"event": "push", "head_repository": {"full_name": "fork/repo"}},
        ]:
            with self.subTest(overrides=overrides):
                api = Mock(spec=Actions)
                api.repository = "example/repo"
                api.get.return_value = failed_run(**overrides)
                api.pages.return_value = [job("test")]

                result = rerun_failed_jobs(api, 42, 1, 5)

                self.assertTrue("unsupported" in result or "does not match" in result)
                api.repository_get.assert_not_called()
                api.request.assert_not_called()


class ActionsTest(unittest.TestCase):
    @patch("ci_rerun.subprocess.run")
    def test_repository_lookup_and_actions_requests_use_their_own_endpoints(self, run):
        run.return_value.stdout = '{"state": "open"}'
        api = Actions("example/repo")

        self.assertEqual(api.repository_get("pulls/7"), {"state": "open"})
        self.assertEqual(run.call_args.args[0], [
            "gh", "api", "--method", "GET", "repos/example/repo/pulls/7",
        ])
        api.request("runs/42/rerun-failed-jobs", method="POST")
        self.assertEqual(run.call_args.args[0], [
            "gh", "api", "--method", "POST", "repos/example/repo/actions/runs/42/rerun-failed-jobs",
        ])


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
