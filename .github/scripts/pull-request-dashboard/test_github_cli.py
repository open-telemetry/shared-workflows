from __future__ import annotations

import io
import json
import subprocess
import unittest
from contextlib import redirect_stderr
from unittest.mock import ANY, call, patch

from github_cli import (
    CopilotReviewRequestRejected,
    GH_RETRY_ATTEMPTS,
    GhCommandError,
    GhGraphQLNodeNotFoundError,
    GhNotFoundError,
    GhQuotaError,
    GhReadOnlyConversationError,
    TransientGhError,
    check_bucket,
    code_scanning_tools,
    fetch_pr_issue_comments,
    fetch_pr_reviews,
    fetch_review_requests,
    fetch_review_threads,
    fetch_latest_draft_transitions,
    gh_branch_rules,
    gh_api,
    gh_graphql,
    gh_pr_check_rollup,
    gh_pr_checks,
    gh_pr_view,
    include_missing_required_checks,
    is_retryable_gh_error,
    list_open_prs,
    load_reviewer_set,
    load_team_members,
    merge_code_scanning_checks,
    normalize_check,
    request_copilot_review,
    required_check_contexts,
    required_code_scanning_checks,
    run_gh_json,
    settled_check_suite_app_ids,
)
from pull_request_source import fetch_pull_request_source


def _review_requests_page(nodes, has_next=False, cursor="", connection="reviewRequests"):
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    connection: {
                        "pageInfo": {
                            "hasNextPage": has_next,
                            "endCursor": cursor,
                        },
                        "nodes": nodes,
                    }
                }
            }
        }
    }


def _rollup_page(nodes):
    return {
        "data": {
            "node": {
                "commits": {
                    "nodes": [{
                        "commit": {
                            "statusCheckRollup": {
                                "contexts": {
                                    "nodes": nodes,
                                    "pageInfo": {"hasNextPage": False},
                                },
                            },
                        },
                    }],
                },
            },
        },
    }


class RunGhJsonTest(unittest.TestCase):
    @patch("github_cli.subprocess.Popen")
    def test_explicit_token_is_scoped_to_a_hidden_subprocess(self, start) -> None:
        process = start.return_value
        process.__enter__.return_value = process
        process.communicate.return_value = ("{}", "")
        process.wait.return_value = 0
        with (
            patch("github_cli.os.name", "nt"),
            patch("github_cli.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
        ):
            run_gh_json(["gh", "api", "/test"], token="request-token", input_text='{"value": 1}')
        self.assertEqual("request-token", start.call_args.kwargs["env"]["GH_TOKEN"])
        self.assertEqual(0x08000000, start.call_args.kwargs["creationflags"])
        self.assertEqual(subprocess.PIPE, start.call_args.kwargs["stdin"])
        self.assertNotIn("request-token", start.call_args.args[0])
        process.communicate.assert_called_once_with(input='{"value": 1}')

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_recovers_from_http_499(self, run, sleep) -> None:
        run.side_effect = [
            subprocess.CompletedProcess(["gh"], 1, "", "gh: HTTP 499"),
            subprocess.CompletedProcess(["gh"], 0, '{"ok": true}', ""),
        ]

        self.assertEqual({"ok": True}, run_gh_json(["gh", "api", "/test"]))
        self.assertEqual(2, run.call_count)
        sleep.assert_called_once_with(0)

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_http_499_exhaustion_is_transient(self, run, sleep) -> None:
        run.return_value = subprocess.CompletedProcess(
            ["gh"], 1, "", "gh: HTTP 499"
        )

        with self.assertRaises(TransientGhError):
            run_gh_json(["gh", "api", "/test"])

        self.assertEqual(GH_RETRY_ATTEMPTS, run.call_count)
        self.assertEqual(GH_RETRY_ATTEMPTS - 1, sleep.call_count)

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_recovers_from_api_connection_error(self, run, sleep) -> None:
        run.side_effect = [
            subprocess.CompletedProcess(
                ["gh"], 1, "",
                "error connecting to api.github.com\n"
                "check your internet connection or https://githubstatus.com",
            ),
            subprocess.CompletedProcess(["gh"], 0, '{"ok": true}', ""),
        ]

        self.assertEqual({"ok": True}, run_gh_json(["gh", "api", "/test"]))
        self.assertEqual(2, run.call_count)
        sleep.assert_called_once_with(0)

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_api_connection_error_exhaustion_is_transient(self, run, sleep) -> None:
        run.return_value = subprocess.CompletedProcess(
            ["gh"], 1, "",
            "error connecting to api.github.com\n"
            "check your internet connection or https://githubstatus.com",
        )

        with self.assertRaisesRegex(TransientGhError, "error connecting to api"):
            run_gh_json(["gh", "api", "/test"])

        self.assertEqual(GH_RETRY_ATTEMPTS, run.call_count)
        self.assertEqual(
            [call(attempt) for attempt in range(GH_RETRY_ATTEMPTS - 1)],
            sleep.call_args_list,
        )

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_exact_not_found_raises_typed_error_without_retry(
        self, run, sleep
    ) -> None:
        run.return_value = subprocess.CompletedProcess(
            ["gh"], 1, "", "gh: Not Found (HTTP 404)"
        )

        with self.assertRaises(GhNotFoundError):
            run_gh_json(["gh", "api", "/test"])

        self.assertEqual(1, run.call_count)
        sleep.assert_not_called()

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_cleanup_error_classification(self, run, sleep) -> None:
        message = "Pull request is archived and its conversation is read-only."
        archived = {"type": "UNPROCESSABLE", "message": message}
        missing = {
            "type": "NOT_FOUND",
            "message": "Could not resolve to a node with the global id of 'IC_17'.",
        }
        forbidden = {"type": "FORBIDDEN", "message": "Resource not accessible"}
        stderr = f"gh: {message} (HTTP 403)"
        for endpoint, response, error_text, expected in (
            ("/test", {}, stderr, GhReadOnlyConversationError),
            ("/test", {}, "gh: Resource not accessible (HTTP 403)", GhCommandError),
            ("/test", {}, f"gh: {message} (HTTP 401)", GhCommandError),
            ("/test", {}, f"{stderr}\nResource not accessible", GhCommandError),
            ("/test", {}, f"gh: Permission denied: {message} (HTTP 403)", GhCommandError),
            ("graphql", {"errors": [archived]}, stderr, GhReadOnlyConversationError),
            ("graphql", {"errors": [missing]}, missing["message"], GhGraphQLNodeNotFoundError),
            ("graphql", {"errors": [archived, forbidden]}, stderr, GhCommandError),
            ("graphql", {"errors": [forbidden, archived]}, stderr, GhCommandError),
            ("graphql", {"errors": [missing, forbidden]}, stderr, GhCommandError),
            ("graphql", {"errors": [{**missing, "type": "FORBIDDEN"}]}, stderr, GhCommandError),
            (
                "graphql", {"errors": [{**missing, "message": "Missing repository"}]},
                stderr, GhCommandError,
            ),
            (
                "graphql", {"errors": [{**archived, "message": f"{message} Forbidden"}]},
                stderr, GhCommandError,
            ),
            ("graphql", {"errors": []}, stderr, GhCommandError),
            ("graphql", "{broken", stderr, GhCommandError),
        ):
            with self.subTest(endpoint=endpoint, response=response, stderr=error_text):
                run.reset_mock()
                run.return_value = subprocess.CompletedProcess(
                    ["gh"], 1,
                    response if isinstance(response, str) else json.dumps(response),
                    error_text,
                )
                with self.assertRaises(expected) as raised:
                    run_gh_json(["gh", "api", endpoint])

                self.assertIs(expected, type(raised.exception))
                if expected is GhGraphQLNodeNotFoundError:
                    self.assertEqual("IC_17", raised.exception.node_id)
                run.assert_called_once()
                sleep.assert_not_called()

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_recovers_from_malformed_json(self, run, sleep) -> None:
        run.side_effect = [
            subprocess.CompletedProcess(["gh"], 0, "{broken", ""),
            subprocess.CompletedProcess(["gh"], 0, '{"ok": true}', ""),
        ]

        self.assertEqual({"ok": True}, run_gh_json(["gh", "api", "/test"]))
        self.assertEqual(2, run.call_count)
        sleep.assert_called_once_with(0)

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_malformed_json_exhaustion_preserves_decode_error(
        self, run, sleep
    ) -> None:
        run.return_value = subprocess.CompletedProcess(["gh"], 0, "{broken", "")

        with self.assertRaisesRegex(
            TransientGhError,
            f"returned invalid JSON after {GH_RETRY_ATTEMPTS} attempts",
        ) as raised:
            run_gh_json(["gh", "api", "/test"])

        self.assertIsInstance(raised.exception.__cause__, json.JSONDecodeError)
        self.assertEqual(GH_RETRY_ATTEMPTS, run.call_count)
        self.assertEqual(GH_RETRY_ATTEMPTS - 1, sleep.call_count)

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_process_and_decode_failures_share_attempt_budget(
        self, run, sleep
    ) -> None:
        run.side_effect = [
            subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502"),
            subprocess.CompletedProcess(["gh"], 1, "", "connection reset"),
            subprocess.CompletedProcess(["gh"], 1, "", "gateway timeout"),
            subprocess.CompletedProcess(["gh"], 0, "{broken", ""),
        ]

        with self.assertRaises(TransientGhError) as raised:
            run_gh_json(["gh", "api", "/test"])

        self.assertIsInstance(raised.exception.__cause__, json.JSONDecodeError)
        self.assertEqual(GH_RETRY_ATTEMPTS, run.call_count)
        self.assertEqual(
            [call(attempt) for attempt in range(3)],
            sleep.call_args_list,
        )


class GhQuotaTest(unittest.TestCase):
    def test_quota_error_constructor(self) -> None:
        error = GhQuotaError(retry_after_seconds=2.5)
        self.assertIsInstance(error, GhCommandError)
        self.assertEqual(2.5, error.retry_after_seconds)
        self.assertIsNone(GhQuotaError().retry_after_seconds)

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_exact_installation_error_and_graphql_rate_limit(self, run, sleep) -> None:
        cases = (
            ("/test", "", "gh: API rate limit already exceeded for installation ID 123"),
            ("/test", "", "gh: API rate limit already exceeded for installation ID 123. (HTTP 403)"),
            ("/test", "HTTP/2.0 403 Forbidden\nRetry-After: invalid\n\n{}",
             "gh: API rate limit already exceeded for installation ID 123. (HTTP 403)"),
            ("graphql", '{"errors":[{"type":"RATE_LIMITED","message":"secret"}]}',
             "gh: secret"),
        )
        for endpoint, stdout, stderr in cases:
            with self.subTest(endpoint=endpoint), patch.dict(
                "os.environ", {"PR_DASHBOARD_QUOTA_RECOVERY": "true"},
            ), redirect_stderr(io.StringIO()) as logs:
                run.reset_mock()
                run.return_value = subprocess.CompletedProcess(["gh"], 1, stdout, stderr)
                with self.assertRaises(GhQuotaError) as raised:
                    run_gh_json(["gh", "api", endpoint])
                self.assertIsNone(raised.exception.retry_after_seconds)
                self.assertNotIn("secret", str(raised.exception))
                self.assertNotIn("secret", logs.getvalue())
                run.assert_called_once()
                self.assertIn("--include", run.call_args.args[0])
        sleep.assert_not_called()

    @patch("github_cli._run_gh_process")
    def test_permission_error_without_quota_headers_does_not_defer(self, run) -> None:
        with patch.dict("os.environ", {"PR_DASHBOARD_QUOTA_RECOVERY": "true"}):
            run.return_value = subprocess.CompletedProcess(
                ["gh"], 1, "", "gh: Resource not accessible by integration (HTTP 403)",
            )
            with self.assertRaises(GhCommandError) as raised:
                run_gh_json(["gh", "api", "/test"])
            self.assertIs(type(raised.exception), GhCommandError)

    @patch("github_cli._run_gh_process")
    @patch("github_cli.time.time", return_value=1000.0)
    def test_rest_headers_and_delays(self, clock, run) -> None:
        cases = (
            (403, "Retry-After: 30\n", 30.0, GhQuotaError),
            (429, "retry-after: Thu, 01 Jan 1970 00:17:00 GMT\n", 20.0, GhQuotaError),
            (403, "X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 1035\n", 35.0, GhQuotaError),
            (429, "X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 900\n", 0.0, GhQuotaError),
            (403, "X-RateLimit-Remaining: 0\nX-RateLimit-Reset: invalid\n", None, GhQuotaError),
            (403, "Retry-After: invalid\nX-RateLimit-Reset: 1035\n", None, GhCommandError),
            (403, "Retry-After: 30\nX-RateLimit-Remaining: 1\nX-RateLimit-Reset: 1035\n", 30.0, GhQuotaError),
            (403, "X-RateLimit-Remaining: 1\nX-RateLimit-Reset: 1035\n", None, GhCommandError),
            (403, "", None, GhCommandError),
            (429, "", None, GhQuotaError),
            (500, "Retry-After: 30\n", None, GhCommandError),
        )
        for status, headers, delay, error_type in cases:
            with self.subTest(status=status, headers=headers), patch.dict(
                "os.environ", {"PR_DASHBOARD_QUOTA_RECOVERY": "true"},
            ):
                run.return_value = subprocess.CompletedProcess(
                    ["gh"], 1, f"HTTP/2.0 {status} Error\n{headers}\n{{}}", "gh: forbidden",
                )
                with self.assertRaises(error_type) as raised:
                    run_gh_json(["gh", "api", "/test"])
                self.assertIs(type(raised.exception), error_type)
                if error_type is GhQuotaError:
                    self.assertEqual(delay, raised.exception.retry_after_seconds)

    @patch("github_cli._run_gh_process")
    def test_paginated_headers_use_only_failing_page_and_preserve_success(self, run) -> None:
        first = 'HTTP/2.0 200 OK\nX-RateLimit-Remaining: 0\nX-RateLimit-Reset: 9999\n\n'
        second = 'HTTP/2.0 403 Forbidden\nRetry-After: 12\n\n'
        with patch.dict("os.environ", {"PR_DASHBOARD_QUOTA_RECOVERY": "true"}):
            run.return_value = subprocess.CompletedProcess(
                ["gh"], 0, f'[{first}[{{"id":1}}],{first}[{{"id":2}}]]', "",
            )
            self.assertEqual([{"id": 1}, {"id": 2}], gh_api("/test", paginate=True))
            self.assertIn("--include", run.call_args.args[0])
            run.return_value = subprocess.CompletedProcess(
                ["gh"], 1, f'[{first}[{{"id":1}}],{second}{{"message":"secret"}}]',
                "gh: forbidden (HTTP 403)",
            )
            with self.assertRaises(GhQuotaError) as raised:
                gh_api("/test", paginate=True)
            self.assertEqual(12.0, raised.exception.retry_after_seconds)
            run.return_value = subprocess.CompletedProcess(
                ["gh"], 1,
                f'[{first}[{{"id":1}}],HTTP/2.0 403 Forbidden\n'
                'X-RateLimit-Reset: 9999\n\n{}]',
                "gh: forbidden (HTTP 403)",
            )
            with self.assertRaises(GhCommandError) as raised:
                gh_api("/test", paginate=True)
            self.assertIs(type(raised.exception), GhCommandError)
            run.return_value = subprocess.CompletedProcess(
                ["gh"], 1, f'[{first}[{{"id":1}}],HTTP/2.0 403 Forbidden\n\n{{}}]',
                "gh: forbidden (HTTP 403)",
            )
            with self.assertRaises(GhCommandError) as raised:
                gh_api("/test", paginate=True)
            self.assertIs(type(raised.exception), GhCommandError)

    @patch("github_cli._run_gh_process")
    def test_unrelated_errors_and_success_remain_unchanged(self, run) -> None:
        with patch.dict("os.environ", {}, clear=True):
            for endpoint, stdout, stderr in (
                ("/test", "", "gh: API rate limit already exceeded for installation ID 123"),
                ("/test", "", "gh: API rate limit already exceeded for installation ID abc"),
                ("graphql", '{"errors":[{"type":"RATE_LIMITED"}]}', "gh: limited"),
            ):
                with self.subTest(endpoint=endpoint, stderr=stderr):
                    run.return_value = subprocess.CompletedProcess(["gh"], 1, stdout, stderr)
                    with self.assertRaises(GhCommandError) as raised:
                        run_gh_json(["gh", "api", endpoint])
                    self.assertIs(type(raised.exception), GhCommandError)
                    self.assertNotIn("--include", run.call_args.args[0])
            response = {"errors": [{"type": "RATE_LIMITED"}]}
            run.return_value = subprocess.CompletedProcess(["gh"], 0, json.dumps(response), "")
            self.assertEqual(response, gh_graphql("query {}", {}, operation="test"))

    @patch("github_cli._run_gh_process")
    @patch("github_cli.time.time", return_value=1000.0)
    def test_graphql_reset_requires_exhausted_remaining(self, clock, run) -> None:
        for remaining, expected in (("0", 40.0), ("1", None), ("", None)):
            with self.subTest(remaining=remaining), patch.dict(
                "os.environ", {"PR_DASHBOARD_QUOTA_RECOVERY": "true"},
            ):
                run.return_value = subprocess.CompletedProcess(
                    ["gh"], 1,
                    f'HTTP/2.0 200 OK\r\nX-RateLimit-Remaining: {remaining}\r\n'
                    'X-RateLimit-Reset: 1040\r\n\r\n'
                    '{"errors":[{"type":"RATE_LIMITED"}]}',
                    "gh: limited",
                )
                with self.assertRaises(GhQuotaError) as raised:
                    gh_graphql("query {}", {}, operation="test")
                self.assertEqual(expected, raised.exception.retry_after_seconds)

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    @patch("github_cli.time.time", return_value=1000.0)
    def test_graphql_rate_limit_with_success_exit(self, clock, run, sleep) -> None:
        response = {"data": {"node": None}, "errors": [
            {"type": "RATE_LIMITED", "message": "private response"},
        ]}
        headers = (
            "HTTP/2.0 200 OK\r\nX-RateLimit-Remaining: 0\r\n"
            "X-RateLimit-Reset: 1040\r\n\r\n"
        )
        with patch.dict("os.environ", {"PR_DASHBOARD_QUOTA_RECOVERY": "true"}):
            run.return_value = subprocess.CompletedProcess(
                ["gh"], 0, headers + json.dumps(response), "",
            )
            with redirect_stderr(io.StringIO()) as logs:
                with self.assertRaises(GhQuotaError) as raised:
                    gh_graphql("query {}", {}, operation="test")
            self.assertEqual(40.0, raised.exception.retry_after_seconds)
            self.assertNotIn("private response", str(raised.exception))
            self.assertNotIn("private response", logs.getvalue())
            run.assert_called_once()
            sleep.assert_not_called()

            other_response = {"errors": [{"type": "FORBIDDEN", "message": "private"}]}
            run.return_value = subprocess.CompletedProcess(
                ["gh"], 0, headers + json.dumps(other_response), "",
            )
            with redirect_stderr(io.StringIO()):
                self.assertEqual(other_response, gh_graphql("query {}", {}, operation="test"))

    def test_optional_handlers_only_propagate_quota_when_enabled(self) -> None:
        cases = (
            ("github_cli.gh_graphql", lambda: gh_pr_check_rollup("o/r", "id", []), None),
            ("github_cli.gh_api", lambda: gh_branch_rules("o/r", "main"), None),
            ("github_cli.gh_api", lambda: settled_check_suite_app_ids("o/r", "sha"), set()),
        )
        for target, invoke, fallback in cases:
            for flag in (None, "false", "true"):
                for error in (GhQuotaError(retry_after_seconds=7), RuntimeError("other")):
                    with self.subTest(target=target, flag=flag, error=type(error)):
                        env = {} if flag is None else {"PR_DASHBOARD_QUOTA_RECOVERY": flag}
                        with patch.dict("os.environ", env, clear=True), patch(target, side_effect=error):
                            if flag == "true" and isinstance(error, GhQuotaError):
                                with self.assertRaises(GhQuotaError) as raised:
                                    invoke()
                                self.assertIs(error, raised.exception)
                            else:
                                self.assertEqual(fallback, invoke())


class GraphQLCostTest(unittest.TestCase):
    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_logs_each_attempt_without_query_variables_or_response(self, run, sleep) -> None:
        response = {"data": {"node": {"body": "private payload"}, "rateLimit": {"cost": 7}}}
        run.side_effect = [
            subprocess.CompletedProcess(["gh"], 1, json.dumps(response), "HTTP 502"),
            subprocess.CompletedProcess(["gh"], 0, "{broken", ""),
            subprocess.CompletedProcess(["gh"], 0, json.dumps(response), ""),
        ]

        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(response, gh_graphql(
                "query($id: ID!) { node(id: $id) { id } rateLimit { cost } }",
                {"id": "private variable"}, token="private token", operation="test_query",
            ))

        self.assertEqual([
            "GitHub GraphQL operation=test_query cost=unavailable",
            "GitHub GraphQL operation=test_query cost=unavailable",
            "GitHub GraphQL operation=test_query cost=7",
        ], stderr.getvalue().splitlines())
        self.assertEqual(3, run.call_count)
        self.assertEqual([call(0), call(1)], sleep.call_args_list)

    @patch("github_cli._run_gh_process")
    def test_does_not_estimate_missing_or_invalid_cost(self, run) -> None:
        for response in (
            {"data": {"rateLimit": {"remaining": 42, "used": 58}}},
            {"data": {"rateLimit": {"cost": True}}},
            {"data": {"rateLimit": {"cost": "4"}}},
            {"data": {"rateLimit": {"cost": -5}}},
            {"data": {"rateLimit": {"cost": 4}}, "errors": [{"type": "RATE_LIMITED"}]},
        ):
            with self.subTest(response=response), redirect_stderr(io.StringIO()) as stderr:
                run.return_value = subprocess.CompletedProcess(["gh"], 0, json.dumps(response), "")
                self.assertEqual(response, gh_graphql(
                    "query { rateLimit { cost } }", {}, operation="test_query",
                ))
                self.assertEqual("GitHub GraphQL operation=test_query cost=unavailable\n", stderr.getvalue())


class FetchReviewRequestsTest(unittest.TestCase):
    def test_returns_bot_reviewers_that_gh_pr_view_omits(self) -> None:
        # `gh pr view --json reviewRequests` exports only User and Team nodes,
        # so a pending Copilot request is invisible through that adapter.
        page = _review_requests_page([
            {"requestedReviewer": {"__typename": "Team", "slug": "approvers"}},
            {"requestedReviewer": {"__typename": "User", "login": "adrielp"}},
            {
                "requestedReviewer": {
                    "__typename": "Bot",
                    "login": "copilot-pull-request-reviewer",
                }
            },
        ])

        with patch("github_cli.gh_graphql", return_value=page) as gh_graphql:
            reviewers = fetch_review_requests("open-telemetry", "example", 7)

        self.assertIn(
            {
                "__typename": "Bot",
                "login": "copilot-pull-request-reviewer",
            },
            reviewers,
        )
        # A Bot login is only returned when the query asks for it explicitly.
        self.assertIn("... on Bot", gh_graphql.call_args_list[0].args[0])

    def test_skips_reviewers_the_caller_cannot_see(self) -> None:
        page = _review_requests_page([
            {"requestedReviewer": None},
            {"requestedReviewer": {"__typename": "User", "login": "adrielp"}},
        ])

        with patch("github_cli.gh_graphql", return_value=page):
            reviewers = fetch_review_requests("open-telemetry", "example", 7)

        self.assertEqual(
            [{"__typename": "User", "login": "adrielp"}],
            reviewers,
        )

    def test_follows_pagination(self) -> None:
        pages = [
            _review_requests_page(
                [{"requestedReviewer": {"__typename": "User", "login": "first"}}],
                has_next=True,
                cursor="cursor-1",
            ),
            _review_requests_page(
                [{"requestedReviewer": {"__typename": "User", "login": "second"}}],
            ),
            _review_requests_page([], connection="timelineItems"),
        ]

        with patch("github_cli.gh_graphql", side_effect=pages) as gh_graphql:
            reviewers = fetch_review_requests("open-telemetry", "example", 7)

        self.assertEqual(["first", "second"], [r["login"] for r in reviewers])
        self.assertEqual(
            "cursor-1",
            gh_graphql.call_args_list[1].args[1]["after"],
        )

    def test_attaches_latest_request_time_across_timeline_pages(self) -> None:
        pages = [
            _review_requests_page([
                {"requestedReviewer": {"__typename": "User", "login": "reviewer"}},
                {"requestedReviewer": {"__typename": "Team", "slug": "approvers"}},
            ]),
            _review_requests_page(
                [
                    {"createdAt": "2026-08-16T08:00:00Z",
                     "requestedReviewer": {"login": "reviewer"}},
                    {"createdAt": "2026-08-16T09:00:00Z",
                     "requestedReviewer": None},
                ],
                has_next=True,
                cursor="timeline-next",
                connection="timelineItems",
            ),
            _review_requests_page(
                [
                    {"createdAt": "2026-08-16T11:00:00Z",
                     "requestedReviewer": {"login": "Reviewer"}},
                    {"createdAt": "2026-08-16T10:00:00Z",
                     "requestedReviewer": {"login": "reviewer"}},
                ],
                connection="timelineItems",
            ),
        ]
        with patch("github_cli.gh_graphql", side_effect=pages) as query:
            reviewers = fetch_review_requests("owner", "repo", 7)

        self.assertEqual([
            {"__typename": "User", "login": "reviewer",
             "requested_at": "2026-08-16T11:00:00Z"},
            {"__typename": "Team", "slug": "approvers"},
        ], reviewers)
        self.assertEqual("timeline-next", query.call_args_list[2].args[1]["after"])

    def test_fetches_request_time_when_only_copilot_is_pending(self) -> None:
        bot = {"__typename": "Bot", "login": "copilot-pull-request-reviewer"}
        pages = [
            _review_requests_page([{"requestedReviewer": dict(bot)}]),
            _review_requests_page([
                {"createdAt": "2026-08-16T08:05:00Z", "requestedReviewer": bot},
            ], connection="timelineItems"),
        ]
        with patch("github_cli.gh_graphql", side_effect=pages) as query:
            reviewers = fetch_review_requests("owner", "repo", 7)
        self.assertIn("... on Bot", query.call_args_list[1].args[0])
        self.assertEqual(reviewers, [{**bot, "requested_at": "2026-08-16T08:05:00Z"}])

    def test_does_not_fetch_timeline_for_other_bot_and_team_requests(self) -> None:
        page = _review_requests_page([
            {"requestedReviewer": {"__typename": "Bot", "login": "another-bot"}},
            {"requestedReviewer": {"__typename": "Team", "slug": "approvers"}},
        ])
        with patch("github_cli.gh_graphql", return_value=page) as query:
            fetch_review_requests("owner", "repo", 7)

        query.assert_called_once()

    def test_timeline_failure_is_not_treated_as_missing_timestamps(self) -> None:
        page = _review_requests_page([
            {"requestedReviewer": {"__typename": "User", "login": "reviewer"}},
        ])
        with patch(
            "github_cli.gh_graphql",
            side_effect=[page, TransientGhError("timeline unavailable")],
        ):
            with self.assertRaisesRegex(TransientGhError, "timeline unavailable"):
                fetch_review_requests("owner", "repo", 7)


class GithubCliTest(unittest.TestCase):
    def test_generic_action_required_keeps_unknown_ownership(self) -> None:
        self.assertEqual(
            "action_required",
            check_bucket("ACTION_REQUIRED"),
        )
        self.assertEqual("fail", check_bucket("FAILURE"))
        self.assertEqual("pending", check_bucket("IN_PROGRESS"))

    def test_actions_workflow_approval_has_a_maintainer_owned_bucket(
        self,
    ) -> None:
        check = normalize_check({
            "__typename": "CheckRun",
            "name": "build",
            "status": "COMPLETED",
            "conclusion": "ACTION_REQUIRED",
            "url": "https://github.com/open-telemetry/example/runs/1",
            "checkSuite": {
                "app": {"databaseId": 15368},
                "workflowRun": {
                    "databaseId": 101,
                    "workflow": {"name": "CI"},
                },
            },
        })

        self.assertEqual("maintainer_action_required", check["bucket"])

    def test_actions_action_required_without_a_workflow_run_is_generic(
        self,
    ) -> None:
        check = normalize_check({
            "__typename": "CheckRun",
            "name": "custom check",
            "status": "COMPLETED",
            "conclusion": "ACTION_REQUIRED",
            "url": "https://github.com/open-telemetry/example/runs/1",
            "checkSuite": {"app": {"databaseId": 15368}},
        })

        self.assertEqual("action_required", check["bucket"])

    @patch("github_cli.gh_graphql")
    def test_optional_action_required_check_remains_non_blocking(
        self,
        graphql,
    ) -> None:
        graphql.return_value = _rollup_page([{
            "__typename": "CheckRun",
            "name": "optional-deploy",
            "status": "COMPLETED",
            "conclusion": "ACTION_REQUIRED",
            "url": "https://github.com/open-telemetry/example/runs/1",
            "isRequired": False,
        }])

        rollup = gh_pr_check_rollup(
            "open-telemetry/example",
            "PR_id",
            ["optional-*"],
        )

        assert rollup is not None
        self.assertEqual([], rollup["required"])
        self.assertEqual([], rollup["non_blocking_failures"])

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_pr_view_reports_cost_and_preserves_metadata_after_mergeability_retry(self, run, sleep) -> None:
        assignee = {"id": "User_1", "login": "reviewer", "name": None, "databaseId": 123}
        label = {"id": "Label_1", "name": "documentation", "description": None, "color": "001122"}
        pr = {
            "id": "PR_7", "number": 7, "title": "Update docs", "body": "New docs",
            "mergeable": "MERGEABLE", "author": {"login": "renovate"},
            "assignees": {"nodes": [assignee]}, "labels": {"nodes": [label]},
            "headRepository": None, "reviewDecision": None,
        }
        run.side_effect = [
            subprocess.CompletedProcess(["gh"], 0, json.dumps({"data": {
                "rateLimit": {"cost": cost},
                "repository": {"pullRequest": {**pr, "mergeable": mergeable}},
            }}), "")
            for cost, mergeable in ((1, "UNKNOWN"), (2, "MERGEABLE"))
        ]

        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual({
                **pr, "author": {"is_bot": True, "login": "app/renovate"},
                "assignees": [{**assignee, "name": ""}],
                "labels": [{**label, "description": ""}], "reviewDecision": "",
            }, gh_pr_view("open-telemetry/example", 7))

        self.assertEqual(2, run.call_count)
        command = run.call_args.args[0]
        self.assertEqual(["gh", "api", "graphql"], command[:3])
        self.assertIn("rateLimit { cost }", command[4])
        self.assertIn("title", command[4].split())
        self.assertIn("body", command[4].split())
        self.assertIn("number=7", command)
        sleep.assert_called_once_with(0)
        self.assertEqual([
            "GitHub GraphQL operation=pr_metadata cost=1",
            "GitHub GraphQL operation=pr_metadata cost=2",
        ], stderr.getvalue().splitlines())

    @patch("github_cli.gh_graphql")
    def test_request_copilot_review_uses_request_reviews_mutation(
        self,
        graphql,
    ) -> None:
        graphql.return_value = {
            "data": {"requestReviews": {"pullRequest": {
                "id": "PR_node_id", "headRefOid": "actual-head",
            }}},
        }

        self.assertEqual("actual-head", request_copilot_review("PR_node_id"))

        graphql.assert_called_once_with(
            ANY,
            {
                "pullRequestId": "PR_node_id",
                "botId": "BOT_kgDOCnlnWA",
            },
            token=None,
            operation="request_copilot_review",
            retry=False,
        )
        mutation = graphql.call_args.args[0]
        self.assertIn("requestReviews", mutation)
        self.assertIn("botIds: [$botId]", mutation)
        self.assertIn("union: true", mutation)
        self.assertIn("headRefOid", mutation)

    @patch("github_cli.gh_graphql")
    def test_request_copilot_review_uses_explicit_token(self, graphql) -> None:
        graphql.return_value = {
            "data": {"requestReviews": {"pullRequest": {
                "id": "PR_node_id", "headRefOid": "actual-head",
            }}},
        }
        request_copilot_review("PR_node_id", token="request-token")

        self.assertEqual("request-token", graphql.call_args.kwargs["token"])

    @patch("github_cli.sleep_for_retry")
    @patch("github_cli._run_gh_process")
    def test_request_rejections_are_distinct_from_ambiguous_failures(self, run, sleep) -> None:
        cases = (
            ("forbidden", "", "gh: Forbidden (HTTP 403)", CopilotReviewRequestRejected),
            (
                "graphql_permission",
                '{"data":{"requestReviews":null},"errors":[{"type":"FORBIDDEN"}]}',
                "gh: Resource not accessible by integration",
                CopilotReviewRequestRejected,
            ),
            (
                "graphql_missing_node",
                json.dumps({"errors": [{
                    "type": "NOT_FOUND",
                    "message": "Could not resolve to a node with the global id of 'PR_node_id'.",
                }]}),
                "gh: Could not resolve to a node with the global id of 'PR_node_id'.",
                CopilotReviewRequestRejected,
            ),
            ("timeout", "", "request timeout", TransientGhError),
            (
                "server_error",
                '{"data":{"requestReviews":null},"errors":[{"type":"INTERNAL"}]}',
                "gh: HTTP 502",
                TransientGhError,
            ),
        )
        for name, stdout, stderr, error_type in cases:
            with self.subTest(name=name):
                run.reset_mock()
                sleep.reset_mock()
                run.return_value = subprocess.CompletedProcess(["gh"], 1, stdout, stderr)

                with self.assertRaises(error_type):
                    request_copilot_review("PR_node_id")

                run.assert_called_once()
                sleep.assert_not_called()

    @patch("github_cli._run_gh_process")
    def test_missing_mutation_head_is_ambiguous_not_a_definite_rejection(self, run) -> None:
        run.return_value = subprocess.CompletedProcess(
            ["gh"], 0, '{"data":{"requestReviews":{"pullRequest":{"id":"PR_node_id"}}}}', "",
        )

        with self.assertRaisesRegex(TransientGhError, "requested pull request head"):
            request_copilot_review("PR_node_id")

        run.assert_called_once()

    @patch("github_cli.sleep_for_retry")
    def test_failed_process_starts_are_definitely_unsent(self, sleep) -> None:
        for error in (
            FileNotFoundError("gh is unavailable"),
            OSError("process resources unavailable"),
            ValueError("invalid process environment"),
        ):
            with self.subTest(error=error), patch(
                "github_cli.subprocess.Popen", side_effect=error,
            ) as start:
                with self.assertRaises(CopilotReviewRequestRejected) as raised:
                    request_copilot_review("PR_node_id")

                self.assertIn(str(error), str(raised.exception))
                start.assert_called_once()
                sleep.assert_not_called()

    @patch("github_cli.gh_graphql")
    def test_fetch_pr_issue_comments_paginates(self, graphql) -> None:
        graphql.side_effect = [
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "comments": {
                                "nodes": [
                                    {
                                        "fullDatabaseId": "5000000101",
                                        "url": "https://example.test/comment/5000000101",
                                        "body": "Please update the docs.",
                                        "author": {"login": "reviewer"},
                                        "createdAt": "2026-07-14T01:00:00Z",
                                        "lastEditedAt": None,
                                        "isMinimized": False,
                                    },
                                    {
                                        "fullDatabaseId": None,
                                        "url": "https://example.test/comment/missing-id",
                                        "body": "Missing ID",
                                        "author": None,
                                        "createdAt": "2026-07-14T01:30:00Z",
                                        "lastEditedAt": None,
                                        "isMinimized": False,
                                    },
                                ],
                                "pageInfo": {
                                    "hasNextPage": True,
                                    "endCursor": "cursor-1",
                                },
                            }
                        }
                    }
                }
            },
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "comments": {
                                "nodes": [
                                    {
                                        "fullDatabaseId": "5000000102",
                                        "url": "https://example.test/comment/5000000102",
                                        "body": "I updated the docs.",
                                        "author": {
                                            "__typename": "Bot",
                                            "login": "linux-foundation-easycla",
                                        },
                                        "createdAt": "2026-07-14T02:00:00Z",
                                        "lastEditedAt": "2026-07-14T03:00:00Z",
                                        "isMinimized": True,
                                    }
                                ],
                                "pageInfo": {"hasNextPage": False},
                            }
                        }
                    }
                }
            },
        ]

        self.assertEqual(
            fetch_pr_issue_comments(
                "open-telemetry", "shared-workflows", 78
            ),
            [
                {
                    "id": 5000000101,
                    "html_url": "https://example.test/comment/5000000101",
                    "created_at": "2026-07-14T01:00:00Z",
                    "updated_at": "2026-07-14T01:00:00Z",
                    "content_updated_at": "2026-07-14T01:00:00Z",
                    "minimized": False,
                    "user": {"login": "reviewer"},
                    "body": "Please update the docs.",
                },
                {
                    "id": 5000000102,
                    "html_url": "https://example.test/comment/5000000102",
                    "created_at": "2026-07-14T02:00:00Z",
                    "updated_at": "2026-07-14T03:00:00Z",
                    "content_updated_at": "2026-07-14T03:00:00Z",
                    "minimized": True,
                    "user": {"login": "linux-foundation-easycla[bot]"},
                    "body": "I updated the docs.",
                },
            ],
        )
        self.assertIn("fullDatabaseId", graphql.call_args_list[0].args[0])
        self.assertIn("__typename", graphql.call_args_list[0].args[0])
        self.assertIn("author", graphql.call_args_list[0].args[0])
        self.assertIn("body", graphql.call_args_list[0].args[0])
        self.assertIn("isMinimized", graphql.call_args_list[0].args[0])
        self.assertEqual(graphql.call_args_list[1].args[1]["after"], "cursor-1")
        self.assertEqual(graphql.call_count, 2)
    @patch("github_cli.gh_graphql")
    def test_requests_and_preserves_comment_edit_timestamps(self, graphql) -> None:
        first_page = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "nodes": [{
                                "id": "PRRT_1",
                                "comments": {
                                    "nodes": [{
                                        "id": "PRRC_1",
                                        "createdAt": "2026-08-20T08:00:00Z",
                                        "lastEditedAt": "2026-08-20T08:30:00Z",
                                    }],
                                    "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
                                },
                            }],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                }
            }
        }
        second_page = {
            "data": {"node": {"comments": {
                "nodes": [{
                    "id": "PRRC_2",
                    "createdAt": "2026-08-20T09:00:00Z",
                    "lastEditedAt": "2026-08-20T09:30:00Z",
                }],
                "pageInfo": {"hasNextPage": False},
            }}}
        }
        graphql.side_effect = [first_page, second_page]

        threads = fetch_review_threads("open-telemetry", "example", 7)

        self.assertEqual(
            ["2026-08-20T08:30:00Z", "2026-08-20T09:30:00Z"],
            [comment["lastEditedAt"] for comment in threads[0]["comments"]["nodes"]],
        )
        self.assertEqual(graphql.call_count, 2)
        for query_call in graphql.call_args_list:
            query = query_call.args[0]
            self.assertIn("lastEditedAt", query)
            self.assertRegex(query, r"author\s*\{\s*__typename\s+login\s*\}")

    @patch("github_cli.gh_graphql")
    def test_fetch_pr_issue_comments_rejects_missing_page_cursor(
        self, graphql
    ) -> None:
        graphql.return_value = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "comments": {
                            "nodes": [],
                            "pageInfo": {
                                "hasNextPage": True,
                                "endCursor": None,
                            },
                        }
                    }
                }
            }
        }

        with self.assertRaisesRegex(
            TransientGhError,
            "hasNextPage without endCursor",
        ):
            fetch_pr_issue_comments("open-telemetry", "shared-workflows", 78)
        self.assertEqual(graphql.call_count, 1)

    def test_graphql_internal_error_is_retryable(self) -> None:
        self.assertTrue(
            is_retryable_gh_error(
                "GraphQL: Something went wrong while executing your query"
            )
        )

    def test_tls_certificate_error_is_retryable(self) -> None:
        self.assertTrue(
            is_retryable_gh_error(
                'tls: failed to verify certificate: x509: certificate is not '
                'valid for any names, but wanted to match api.github.com'
            )
        )

    def test_permanent_tls_certificate_errors_are_not_retryable(self) -> None:
        errors = (
            'tls: failed to verify certificate: x509: certificate has expired '
            'or is not yet valid',
            'tls: failed to verify certificate: x509: certificate signed by '
            'unknown authority',
        )

        for error in errors:
            with self.subTest(error=error):
                self.assertFalse(is_retryable_gh_error(error))

    @patch("github_cli.gh_api")
    def test_list_open_prs_uses_paginated_rest_api(self, gh_api) -> None:
        gh_api.return_value = [
            {
                "number": number,
                "title": f"PR {number}",
                "user": {"login": "author"},
                "author_association": "MEMBER" if number == 501 else None,
                "assignees": [{"login": "human-author"}] if number == 501 else None,
                "draft": number == 501,
                "head": {"sha": f"head-{number}"},
                "created_at": "2026-07-01T00:00:00Z",
                "updated_at": "2026-07-17T00:00:00Z",
                "html_url": f"https://example.test/pull/{number}",
                "labels": [
                    {"name": "size/L", "color": "5319e7"},
                    {"name": ""},
                    {"name": "   "},
                    {"color": "ffffff"},
                    None,
                ] if number == 501 else None,
            }
            for number in range(1, 502)
        ]

        prs = list_open_prs("open-telemetry/example")

        self.assertEqual(501, len(prs))
        self.assertEqual(
            {
                "number": 501,
                "title": "PR 501",
                "author": {"login": "author"},
                "authorAssociation": "MEMBER",
                "assignees": [{"login": "human-author"}],
                "isDraft": True,
                "headRefOid": "head-501",
                "createdAt": "2026-07-01T00:00:00Z",
                "url": "https://example.test/pull/501",
                "labels": [{"name": "size/L", "color": "5319e7"}],
            },
            prs[-1],
        )
        self.assertEqual([], prs[0]["labels"])
        self.assertEqual([], prs[0]["assignees"])
        self.assertEqual("", prs[0]["authorAssociation"])
        gh_api.assert_called_once_with(
            "/repos/open-telemetry/example/pulls?state=open&per_page=100",
            paginate=True,
        )

    @patch.dict("os.environ", {"PR_DASHBOARD_TOKEN": "token"})
    @patch("github_cli.gh_api")
    def test_loads_lowercased_members_of_every_team(self, gh_api) -> None:
        gh_api.side_effect = [
            [{"login": "Maintainer"}, {"login": "shared"}],
            [{"login": "Shared"}, {"login": "other"}],
        ]

        self.assertEqual(
            {"maintainer", "shared", "other"},
            load_team_members("open-telemetry", ["first", "second"]),
        )
        self.assertEqual(
            [
                call(
                    "/orgs/open-telemetry/teams/first/members?per_page=100",
                    paginate=True,
                    token="token",
                ),
                call(
                    "/orgs/open-telemetry/teams/second/members?per_page=100",
                    paginate=True,
                    token="token",
                ),
            ],
            gh_api.call_args_list,
        )

    @patch("github_cli.gh_api", return_value=[])
    def test_empty_approver_teams_are_rejected(self, _gh_api) -> None:
        with self.assertRaisesRegex(RuntimeError, "no reviewers found"):
            load_reviewer_set("open-telemetry", ["approvers"])

    @patch("github_cli.gh_graphql")
    def test_fetches_latest_draft_transitions_in_one_query(self, graphql) -> None:
        graphql.return_value = {
            "data": {
                "repository": {
                    "pr_7": {
                        "timelineItems": {
                            "nodes": [{"createdAt": "2026-07-17T00:00:00Z"}],
                        },
                    },
                    "pr_8": {"timelineItems": {"nodes": []}},
                },
            },
        }

        transitions = fetch_latest_draft_transitions(
            "open-telemetry/example",
            [8, 7, 7],
        )

        self.assertEqual({7: "2026-07-17T00:00:00Z"}, transitions)
        graphql.assert_called_once_with(
            ANY,
            {"owner": "open-telemetry", "name": "example"},
            operation="pr_draft_transitions",
        )
        query = graphql.call_args.args[0]
        self.assertEqual(1, query.count("pr_7: pullRequest"))
        self.assertIn("pr_8: pullRequest", query)
        self.assertIn("itemTypes: [CONVERT_TO_DRAFT_EVENT]", query)
        self.assertIn("... on ConvertToDraftEvent", query)

    @patch("github_cli.gh_graphql")
    def test_gh_pr_checks_preserves_reporting_app_identity(self, graphql) -> None:
        graphql.return_value = {
            "data": {
                "node": {
                    "commits": {
                        "nodes": [{
                            "commit": {
                                "statusCheckRollup": {
                                    "contexts": {
                                        "nodes": [
                                            {
                                                "__typename": "CheckRun",
                                                "name": "build",
                                                "status": "COMPLETED",
                                                "conclusion": "FAILURE",
                                                "startedAt": "2026-07-17T00:30:00Z",
                                                "completedAt": "2026-07-17T01:00:00Z",
                                                "url": "https://github.com/open-telemetry/example/runs/87974236999",
                                                "isRequired": True,
                                                "checkSuite": {"app": {"databaseId": 1}},
                                            },
                                            {
                                                "__typename": "CheckRun",
                                                "name": "build",
                                                "status": "COMPLETED",
                                                "conclusion": "STARTUP_FAILURE",
                                                "startedAt": "2026-07-17T01:30:00Z",
                                                "completedAt": "2026-07-17T02:00:00Z",
                                                "url": "https://github.com/open-telemetry/example/runs/87974237827",
                                                "isRequired": True,
                                                "checkSuite": {"app": {"databaseId": 2}},
                                            },
                                            {
                                                "__typename": "CheckRun",
                                                "name": "build",
                                                "status": "QUEUED",
                                                "conclusion": None,
                                                "startedAt": None,
                                                "completedAt": None,
                                                "url": "https://github.com/open-telemetry/example/runs/87974237000",
                                                "isRequired": True,
                                                "checkSuite": {"app": {"databaseId": 1}},
                                            },
                                            {
                                                "__typename": "CheckRun",
                                                "name": "optional",
                                                "url": "https://github.com/open-telemetry/example/runs/87974237001",
                                                "isRequired": False,
                                            },
                                        ],
                                        "pageInfo": {"hasNextPage": False},
                                    },
                                },
                            },
                        }],
                    },
                },
            },
        }

        self.assertEqual(
            [("build", 1, "pending"), ("build", 2, "fail")],
            [
                (check["name"], check["integration_id"], check["bucket"])
                for check in gh_pr_checks("open-telemetry/example", "PR_id") or []
            ],
        )

    @patch("github_cli.gh_graphql", side_effect=RuntimeError("unavailable"))
    def test_gh_pr_checks_failure_returns_unknown(self, _graphql) -> None:
        self.assertIsNone(gh_pr_checks("open-telemetry/example", "PR_id"))

    @patch("github_cli.gh_graphql")
    def test_check_rollup_separates_configured_non_blocking_failures(self, graphql) -> None:
        graphql.return_value = {
            "data": {
                "node": {
                    "commits": {
                        "nodes": [{
                            "commit": {
                                "statusCheckRollup": {
                                    "contexts": {
                                        "nodes": [
                                            {
                                                "__typename": "CheckRun",
                                                "name": "required-build",
                                                "status": "COMPLETED",
                                                "conclusion": "FAILURE",
                                                "url": "https://github.com/open-telemetry/example/runs/1",
                                                "isRequired": True,
                                            },
                                            {
                                                "__typename": "CheckRun",
                                                "name": "CodeQL / Analyze",
                                                "status": "COMPLETED",
                                                "conclusion": "FAILURE",
                                                "url": "https://github.com/open-telemetry/example/runs/2",
                                                "isRequired": False,
                                            },
                                            {
                                                "__typename": "CheckRun",
                                                "name": "CodeQL / Analyze",
                                                "status": "COMPLETED",
                                                "conclusion": "SUCCESS",
                                                "url": "https://github.com/open-telemetry/example/runs/3",
                                                "isRequired": False,
                                            },
                                            {
                                                "__typename": "CheckRun",
                                                "name": "optional-unconfigured",
                                                "status": "COMPLETED",
                                                "conclusion": "FAILURE",
                                                "url": "https://github.com/open-telemetry/example/runs/4",
                                                "isRequired": False,
                                            },
                                            {
                                                "__typename": "StatusContext",
                                                "context": "workflow-notification",
                                                "state": "ERROR",
                                                "targetUrl": "https://example.test/status/5",
                                                "isRequired": False,
                                            },
                                        ],
                                        "pageInfo": {"hasNextPage": False},
                                    },
                                },
                            },
                        }],
                    },
                },
            },
        }

        rollup = gh_pr_check_rollup(
            "open-telemetry/example",
            "PR_id",
            ["CodeQL / *", "workflow-*"],
        )

        self.assertIsNotNone(rollup)
        self.assertEqual(["required-build"], [check["name"] for check in rollup["required"]])
        self.assertEqual(
            ["workflow-notification"],
            [check["name"] for check in rollup["non_blocking_failures"]],
        )

    @patch("github_cli.gh_graphql")
    def test_check_rollup_rejects_pages_from_different_commits(self, graphql) -> None:
        def page(oid: str, name: str, has_next: bool) -> dict:
            return {
                "data": {
                    "node": {
                        "commits": {
                            "nodes": [{
                                "commit": {
                                    "oid": oid,
                                    "statusCheckRollup": {
                                        "contexts": {
                                            "nodes": [{
                                                "__typename": "CheckRun",
                                                "name": name,
                                                "status": "COMPLETED",
                                                "conclusion": "SUCCESS",
                                                "url": "https://github.com/open-telemetry/example/runs/1",
                                                "isRequired": True,
                                            }],
                                            "pageInfo": {
                                                "hasNextPage": has_next,
                                                "endCursor": "cursor-1",
                                            },
                                        },
                                    },
                                },
                            }],
                        },
                    },
                },
            }

        graphql.side_effect = [
            page("stale-head", "build", True),
            page("current-head", "test", False),
        ]

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", [])

        self.assertIsNone(rollup)

    @patch("github_cli.gh_graphql")
    def test_check_rollup_keeps_required_and_non_blocking_attempts_separate(
        self,
        graphql,
    ) -> None:
        graphql.return_value = {
            "data": {
                "node": {
                    "commits": {
                        "nodes": [{
                            "commit": {
                                "statusCheckRollup": {
                                    "contexts": {
                                        "nodes": [
                                            {
                                                "__typename": "CheckRun",
                                                "name": "build",
                                                "status": "COMPLETED",
                                                "conclusion": "SUCCESS",
                                                "url": "https://github.com/open-telemetry/example/runs/1",
                                                "isRequired": True,
                                                "checkSuite": {"app": {"databaseId": 1}},
                                            },
                                            {
                                                "__typename": "CheckRun",
                                                "name": "build",
                                                "status": "COMPLETED",
                                                "conclusion": "FAILURE",
                                                "url": "https://github.com/open-telemetry/example/runs/2",
                                                "isRequired": False,
                                                "checkSuite": {"app": {"databaseId": 1}},
                                            },
                                        ],
                                        "pageInfo": {"hasNextPage": False},
                                    },
                                },
                            },
                        }],
                    },
                },
            },
        }

        rollup = gh_pr_check_rollup(
            "open-telemetry/example",
            "PR_id",
            ["build"],
        )

        self.assertIsNotNone(rollup)
        self.assertEqual(
            [("build", "pass")],
            [(check["name"], check["bucket"]) for check in rollup["required"]],
        )
        self.assertEqual(
            [("build", "fail")],
            [
                (check["name"], check["bucket"])
                for check in rollup["non_blocking_failures"]
            ],
        )

    @patch("github_cli.gh_api")
    def test_required_check_contexts_include_all_effective_branch_rules(self, api) -> None:
        api.return_value = [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [
                        {"context": "EasyCLA", "integration_id": 17893},
                        {"context": "build", "integration_id": 15368},
                    ],
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [
                        {"context": "build", "integration_id": 15368},
                    ],
                },
            },
            {"type": "pull_request", "parameters": {}},
        ]

        self.assertEqual(
            [
                {"context": "EasyCLA", "integration_id": 17893},
                {"context": "build", "integration_id": 15368},
            ],
            required_check_contexts(
                gh_branch_rules("open-telemetry/example", "release/1.x")
            ),
        )
        api.assert_called_once_with(
            "/repos/open-telemetry/example/rules/branches/release%2F1.x?per_page=100",
            paginate=True,
        )

    @patch("github_cli.gh_api")
    def test_required_check_context_failure_returns_unknown(self, api) -> None:
        for error in (
            RuntimeError("forbidden"),
            Exception("unexpected parsing failure"),
        ):
            with self.subTest(error=type(error).__name__):
                api.side_effect = error
                if isinstance(error, RuntimeError):
                    self.assertIsNone(
                        gh_branch_rules("open-telemetry/example", "main")
                    )
                else:
                    with self.assertRaises(Exception):
                        gh_branch_rules("open-telemetry/example", "main")

    def test_code_scanning_tools_deduplicate_across_rules(self) -> None:
        rules = [
            {"type": "required_status_checks", "parameters": {}},
            {
                "type": "code_scanning",
                "parameters": {
                    "code_scanning_tools": [
                        {"tool": "CodeQL"},
                        {"tool": "zizmor"},
                    ],
                },
            },
            {
                "type": "code_scanning",
                "parameters": {"code_scanning_tools": [{"tool": "CodeQL"}]},
            },
        ]

        self.assertEqual(["CodeQL", "zizmor"], code_scanning_tools(rules))
        self.assertEqual([], code_scanning_tools(None))

    def test_undetermined_code_scanning_result_is_a_failure(self) -> None:
        checks = [
            {"name": "CodeQL", "bucket": "skipping", "state": "NEUTRAL"},
            {"name": "zizmor", "bucket": "pass", "state": "SUCCESS"},
            {"name": "Dependabot", "bucket": "skipping", "state": "NEUTRAL"},
        ]

        self.assertEqual(
            [("CodeQL", "fail"), ("zizmor", "pass")],
            [
                (check["name"], check["bucket"])
                for check in required_code_scanning_checks(
                    checks,
                    ["CodeQL", "zizmor"],
                    False,
                )
            ],
        )

    def test_undetermined_code_scanning_result_is_pending_while_checks_run(
        self,
    ) -> None:
        self.assertEqual(
            [("CodeQL", "pending")],
            [
                (check["name"], check["bucket"])
                for check in required_code_scanning_checks(
                    [{"name": "CodeQL", "bucket": "skipping", "state": "NEUTRAL"}],
                    ["CodeQL"],
                    True,
                )
            ],
        )

    def test_code_scanning_checks_are_ignored_without_a_ruleset_rule(self) -> None:
        self.assertEqual(
            [],
            required_code_scanning_checks(
                [{"name": "CodeQL", "bucket": "skipping"}],
                [],
                False,
            ),
        )

    def test_code_scanning_result_replaces_its_required_context_entry(self) -> None:
        self.assertEqual(
            [("build", "pass"), ("CodeQL", "fail")],
            [
                (check["name"], check["bucket"])
                for check in merge_code_scanning_checks(
                    [
                        {"name": "build", "integration_id": 1, "bucket": "pass"},
                        {"name": "CodeQL", "integration_id": 57789, "bucket": "skipping"},
                    ],
                    [{"name": "CodeQL", "integration_id": 57789, "bucket": "fail"}],
                )
            ],
        )

    @patch("github_cli.gh_graphql")
    def test_check_rollup_keeps_the_latest_code_scanning_attempt(self, graphql) -> None:
        graphql.return_value = _rollup_page([
            {
                "__typename": "CheckRun",
                "name": "CodeQL",
                "status": "COMPLETED",
                "conclusion": "NEUTRAL",
                "url": "https://github.com/open-telemetry/example/runs/1",
                "isRequired": False,
                "checkSuite": {"app": {"databaseId": 57789}},
            },
            {
                "__typename": "CheckRun",
                "name": "CodeQL",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "url": "https://github.com/open-telemetry/example/runs/2",
                "isRequired": False,
                "checkSuite": {"app": {"databaseId": 57789}},
            },
        ])

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", [])

        self.assertIsNotNone(rollup)
        self.assertEqual(
            [("CodeQL", "pass")],
            [(check["name"], check["bucket"]) for check in rollup["code_scanning"]],
        )

    @patch("github_cli.gh_graphql")
    def test_check_rollup_reports_unfinished_optional_checks_as_pending(
        self,
        graphql,
    ) -> None:
        graphql.return_value = _rollup_page([
            {
                "__typename": "CheckRun",
                "name": "CodeQL",
                "status": "COMPLETED",
                "conclusion": "NEUTRAL",
                "url": "https://github.com/open-telemetry/example/runs/1",
                "isRequired": False,
                "checkSuite": {"app": {"databaseId": 57789}},
            },
            {
                "__typename": "CheckRun",
                "name": "Analyze (java)",
                "status": "IN_PROGRESS",
                "url": "https://github.com/open-telemetry/example/runs/2",
                "isRequired": False,
                "checkSuite": {"app": {"databaseId": 15368}},
            },
        ])

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", [])

        self.assertIsNotNone(rollup)
        self.assertEqual(
            ["Analyze (java)"],
            [check["name"] for check in rollup["pending"]],
        )

    @patch("github_cli.gh_graphql")
    def test_check_rollup_keeps_same_named_checks_from_separate_workflows(
        self,
        graphql,
    ) -> None:
        graphql.return_value = _rollup_page([
            {
                "__typename": "CheckRun",
                "name": "test",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "url": "https://github.com/open-telemetry/example/runs/1",
                "isRequired": True,
                "checkSuite": {
                    "app": {"databaseId": 15368},
                    "workflowRun": {
                        "databaseId": 100,
                        "workflow": {"name": "build"},
                    },
                },
            },
            {
                "__typename": "CheckRun",
                "name": "test",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "url": "https://github.com/open-telemetry/example/runs/2",
                "isRequired": True,
                "checkSuite": {
                    "app": {"databaseId": 15368},
                    "workflowRun": {
                        "databaseId": 200,
                        "workflow": {"name": "native-tests"},
                    },
                },
            },
        ])

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", [])

        self.assertIsNotNone(rollup)
        self.assertEqual(
            [("build", "fail"), ("native-tests", "pass")],
            sorted(
                (check["workflow"], check["bucket"])
                for check in rollup["required"]
            ),
        )

    @patch("github_cli.gh_graphql")
    def test_check_rollup_keeps_same_named_checks_from_separate_runs(
        self,
        graphql,
    ) -> None:
        graphql.return_value = _rollup_page([
            {
                "__typename": "CheckRun",
                "name": "test",
                "status": "IN_PROGRESS",
                "url": "https://github.com/open-telemetry/example/runs/1",
                "isRequired": False,
                "checkSuite": {
                    "app": {"databaseId": 15368},
                    "workflowRun": {
                        "databaseId": 100,
                        "workflow": {"name": "build"},
                    },
                },
            },
            {
                "__typename": "CheckRun",
                "name": "test",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "url": "https://github.com/open-telemetry/example/runs/2",
                "isRequired": False,
                "checkSuite": {
                    "app": {"databaseId": 15368},
                    "workflowRun": {
                        "databaseId": 200,
                        "workflow": {"name": "build"},
                    },
                },
            },
        ])

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", [])

        self.assertIsNotNone(rollup)
        self.assertEqual(
            [(100, "test")],
            [
                (check["workflow_run_id"], check["name"])
                for check in rollup["pending"]
            ],
        )

    @patch("github_cli.gh_graphql")
    def test_check_rollup_collapses_rerun_attempts_of_one_run(
        self,
        graphql,
    ) -> None:
        graphql.return_value = _rollup_page([
            {
                "__typename": "CheckRun",
                "name": "test",
                "status": "IN_PROGRESS",
                "url": "https://github.com/open-telemetry/example/runs/1",
                "isRequired": False,
                "checkSuite": {
                    "app": {"databaseId": 15368},
                    "workflowRun": {
                        "databaseId": 100,
                        "workflow": {"name": "build"},
                    },
                },
            },
            {
                "__typename": "CheckRun",
                "name": "test",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "url": "https://github.com/open-telemetry/example/runs/2",
                "isRequired": False,
                "checkSuite": {
                    "app": {"databaseId": 15368},
                    "workflowRun": {
                        "databaseId": 100,
                        "workflow": {"name": "build"},
                    },
                },
            },
        ])

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", [])

        self.assertIsNotNone(rollup)
        self.assertEqual([], rollup["pending"])

    @patch("github_cli.gh_graphql")
    def test_required_check_keeps_only_the_latest_attempt_of_a_name(
        self,
        graphql,
    ) -> None:
        # A superseded run leaves a cancelled check behind that the run which
        # replaced it has already passed.
        graphql.return_value = _rollup_page([
            {
                "__typename": "CheckRun",
                "name": "changelog",
                "status": "COMPLETED",
                "conclusion": "CANCELLED",
                "url": "https://github.com/open-telemetry/example/runs/1",
                "isRequired": True,
                "checkSuite": {
                    "app": {"databaseId": 15368},
                    "workflowRun": {
                        "databaseId": 100,
                        "workflow": {"name": "Changelog"},
                    },
                },
            },
            {
                "__typename": "CheckRun",
                "name": "changelog",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "url": "https://github.com/open-telemetry/example/runs/2",
                "isRequired": True,
                "checkSuite": {
                    "app": {"databaseId": 15368},
                    "workflowRun": {
                        "databaseId": 200,
                        "workflow": {"name": "Changelog"},
                    },
                },
            },
        ])

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", [])

        self.assertIsNotNone(rollup)
        self.assertEqual(
            [("changelog", "pass")],
            [(check["name"], check["bucket"]) for check in rollup["required"]],
        )

    @patch("github_cli.gh_graphql")
    def test_required_code_scanning_context_keeps_normal_classification(
        self,
        graphql,
    ) -> None:
        graphql.return_value = _rollup_page([
            {
                "__typename": "CheckRun",
                "name": "CodeQL",
                "status": "COMPLETED",
                "conclusion": "NEUTRAL",
                "url": "https://github.com/open-telemetry/example/runs/1",
                "isRequired": True,
                "checkSuite": {"app": {"databaseId": 57789}},
            },
        ])

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", [])

        self.assertIsNotNone(rollup)
        self.assertEqual(["CodeQL"], [check["name"] for check in rollup["required"]])
        self.assertEqual(
            ["CodeQL"],
            [check["name"] for check in rollup["code_scanning"]],
        )

    @patch("github_cli.gh_graphql")
    def test_check_rollup_separates_code_scanning_results(self, graphql) -> None:
        graphql.return_value = {
            "data": {
                "node": {
                    "commits": {
                        "nodes": [{
                            "commit": {
                                "statusCheckRollup": {
                                    "contexts": {
                                        "nodes": [
                                            {
                                                "__typename": "CheckRun",
                                                "name": "CodeQL",
                                                "status": "COMPLETED",
                                                "conclusion": "NEUTRAL",
                                                "url": "https://github.com/open-telemetry/example/runs/1",
                                                "isRequired": False,
                                                "checkSuite": {"app": {"databaseId": 57789}},
                                            },
                                            {
                                                "__typename": "CheckRun",
                                                "name": "Analyze (java)",
                                                "status": "COMPLETED",
                                                "conclusion": "FAILURE",
                                                "url": "https://github.com/open-telemetry/example/runs/2",
                                                "isRequired": False,
                                                "checkSuite": {"app": {"databaseId": 15368}},
                                            },
                                        ],
                                        "pageInfo": {"hasNextPage": False},
                                    },
                                },
                            },
                        }],
                    },
                },
            },
        }

        rollup = gh_pr_check_rollup("open-telemetry/example", "PR_id", ["Analyze *"])

        self.assertIsNotNone(rollup)
        self.assertEqual([], rollup["required"])
        self.assertEqual(
            ["Analyze (java)"],
            [check["name"] for check in rollup["non_blocking_failures"]],
        )
        self.assertEqual(
            [("CodeQL", "skipping")],
            [(check["name"], check["bucket"]) for check in rollup["code_scanning"]],
        )

    @patch(
        "github_cli.gh_branch_rules",
        return_value=[{
            "type": "code_scanning",
            "parameters": {"code_scanning_tools": [{"tool": "CodeQL"}]},
        }],
    )
    @patch(
        "github_cli.gh_pr_check_rollup",
        return_value={
            "head_oid": "current-head",
            "required": [{"name": "build", "bucket": "pass", "integration_id": 1}],
            "non_blocking_failures": [],
            "code_scanning": [
                {"name": "CodeQL", "bucket": "skipping", "integration_id": 57789},
            ],
            "pending": [],
        },
    )
    @patch("github_cli.fetch_review_threads", return_value=[])
    @patch("github_cli.fetch_review_requests", return_value=[])
    @patch("github_cli.fetch_pr_reviews", return_value=[])
    @patch("github_cli.fetch_pr_issue_comments", return_value=[])
    @patch("github_cli.gh_api", return_value=[])
    @patch("github_cli.gh_pr_view")
    def test_routing_raw_reports_unsatisfied_code_scanning_rule(
        self,
        gh_pr_view,
        _gh_api,
        _issue_comments,
        _reviews,
        _review_requests,
        _review_threads,
        _rollup,
        _branch_rules,
    ) -> None:
        gh_pr_view.return_value = {
            "id": "PR_node",
            "state": "OPEN",
            "baseRefName": "main",
            "headRefOid": "current-head",
        }

        source = fetch_pull_request_source(
            "open-telemetry/example",
            "open-telemetry",
            "example",
            7,
        )

        self.assertEqual(
            [("build", "pass"), ("CodeQL", "fail")],
            [(check.name, check.bucket) for check in source.checks or ()],
        )

    @patch("github_cli.gh_branch_rules", return_value=[])
    @patch(
        "github_cli.gh_pr_check_rollup",
        return_value={
            "head_oid": "previous-head",
            "required": [{"name": "build", "bucket": "pass", "integration_id": 1}],
            "non_blocking_failures": [],
            "code_scanning": [],
        },
    )
    @patch("github_cli.fetch_review_threads", return_value=[])
    @patch("github_cli.fetch_review_requests", return_value=[])
    @patch("github_cli.fetch_pr_reviews", return_value=[])
    @patch("github_cli.fetch_pr_issue_comments", return_value=[])
    @patch("github_cli.gh_api", return_value=[])
    @patch("github_cli.gh_pr_view")
    def test_routing_raw_discards_checks_from_a_superseded_head(
        self,
        gh_pr_view,
        _gh_api,
        _issue_comments,
        _reviews,
        _review_requests,
        _review_threads,
        _rollup,
        _branch_rules,
    ) -> None:
        gh_pr_view.return_value = {
            "id": "PR_node",
            "state": "OPEN",
            "baseRefName": "main",
            "headRefOid": "current-head",
        }

        source = fetch_pull_request_source(
            "open-telemetry/example",
            "open-telemetry",
            "example",
            7,
        )

        self.assertIsNone(source.checks)

    @patch("github_cli.settled_check_suite_app_ids", return_value=set())
    @patch(
        "github_cli.gh_branch_rules",
        return_value=[{
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [{"context": "build", "integration_id": 1}],
            },
        }],
    )
    @patch(
        "github_cli.gh_pr_check_rollup",
        return_value={
            "head_oid": "current-head",
            "required": [{"name": "build", "bucket": "pass", "integration_id": 1}],
            "non_blocking_failures": [],
            "code_scanning": [],
            "pending": [],
        },
    )
    @patch("github_cli.fetch_review_threads", return_value=[])
    @patch("github_cli.fetch_review_requests", return_value=[])
    @patch("github_cli.fetch_pr_reviews", return_value=[])
    @patch("github_cli.fetch_pr_issue_comments", return_value=[])
    @patch("github_cli.gh_api", return_value=[])
    @patch("github_cli.gh_pr_view")
    def test_routing_raw_skips_check_suites_when_every_context_reported(
        self,
        gh_pr_view,
        _gh_api,
        _issue_comments,
        _reviews,
        _review_requests,
        _review_threads,
        _rollup,
        _branch_rules,
        settled_app_ids,
    ) -> None:
        gh_pr_view.return_value = {
            "id": "PR_node",
            "state": "OPEN",
            "baseRefName": "main",
            "headRefOid": "current-head",
        }

        source = fetch_pull_request_source(
            "open-telemetry/example",
            "open-telemetry",
            "example",
            7,
        )

        self.assertEqual(
            [("build", "pass")],
            [(check.name, check.bucket) for check in source.checks or ()],
        )
        settled_app_ids.assert_not_called()

    @patch("github_cli.settled_check_suite_app_ids", return_value={2})
    @patch(
        "github_cli.gh_branch_rules",
        return_value=[{
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [
                    {"context": "build", "integration_id": 1},
                    {"context": "windows", "integration_id": 2},
                ],
            },
        }],
    )
    @patch(
        "github_cli.gh_pr_check_rollup",
        return_value={
            "head_oid": "current-head",
            "required": [{"name": "build", "bucket": "pass", "integration_id": 1}],
            "non_blocking_failures": [],
            "code_scanning": [],
            "pending": [],
        },
    )
    @patch("github_cli.fetch_review_threads", return_value=[])
    @patch("github_cli.fetch_review_requests", return_value=[])
    @patch("github_cli.fetch_pr_reviews", return_value=[])
    @patch("github_cli.fetch_pr_issue_comments", return_value=[])
    @patch("github_cli.gh_api", return_value=[])
    @patch("github_cli.gh_pr_view")
    def test_routing_raw_reads_check_suites_for_an_unreported_context(
        self,
        gh_pr_view,
        _gh_api,
        _issue_comments,
        _reviews,
        _review_requests,
        _review_threads,
        _rollup,
        _branch_rules,
        settled_app_ids,
    ) -> None:
        gh_pr_view.return_value = {
            "id": "PR_node",
            "state": "OPEN",
            "baseRefName": "main",
            "headRefOid": "current-head",
        }

        source = fetch_pull_request_source(
            "open-telemetry/example",
            "open-telemetry",
            "example",
            7,
        )

        self.assertEqual(
            [("build", "pass")],
            [(check.name, check.bucket) for check in source.checks or ()],
        )
        settled_app_ids.assert_called_once_with(
            "open-telemetry/example", "current-head"
        )

    def test_missing_required_checks_are_pending(self) -> None:
        self.assertEqual(
            [
                {
                    "name": "build",
                    "state": "SUCCESS",
                    "bucket": "pass",
                    "integration_id": 1,
                    "status_context": False,
                },
                {
                    "name": "build",
                    "state": "SUCCESS",
                    "bucket": "pass",
                    "integration_id": None,
                    "status_context": True,
                },
                {
                    "name": "build",
                    "state": "EXPECTED",
                    "bucket": "pending",
                    "workflow": "",
                    "description": "Required check has not reported yet.",
                    "link": "",
                    "started_at": "",
                    "completed_at": "",
                    "integration_id": 2,
                    "status_context": False,
                },
            ],
            include_missing_required_checks(
                [
                    {
                        "name": "build",
                        "state": "SUCCESS",
                        "bucket": "pass",
                        "integration_id": 1,
                        "status_context": False,
                    },
                    {
                        "name": "build",
                        "state": "SUCCESS",
                        "bucket": "pass",
                        "integration_id": None,
                        "status_context": True,
                    },
                ],
                [
                    {"context": "build", "integration_id": 1},
                    {"context": "build", "integration_id": 2},
                ],
            ),
        )

    def test_app_bound_legacy_status_is_not_duplicated_as_missing(self) -> None:
        status = {
            "name": "EasyCLA",
            "state": "SUCCESS",
            "bucket": "pass",
            "integration_id": None,
            "status_context": True,
        }

        self.assertEqual(
            [status],
            include_missing_required_checks(
                [status],
                [{"context": "EasyCLA", "integration_id": 17893}],
            ),
        )

    def test_check_fetch_failure_remains_unknown(self) -> None:
        self.assertIsNone(include_missing_required_checks(
            None, [{"context": "build", "integration_id": 1}]
        ))
        self.assertIsNone(include_missing_required_checks([], None))

    def test_settled_app_never_reports_its_missing_required_check(self) -> None:
        self.assertEqual(
            [],
            include_missing_required_checks(
                [],
                [{"context": "windows-unittest", "integration_id": 15368}],
                {15368},
            ),
        )

    def test_unsettled_app_still_owes_its_missing_required_check(self) -> None:
        checks = include_missing_required_checks(
            [],
            [{"context": "windows-unittest", "integration_id": 15368}],
            {17893},
        )

        self.assertEqual(
            [("windows-unittest", "pending")],
            [(check["name"], check["bucket"]) for check in checks or []],
        )

    @patch("github_cli.gh_api")
    def test_settled_app_ids_require_every_suite_to_complete(self, gh_api) -> None:
        gh_api.return_value = [
            {
                "check_suites": [
                    {"status": "completed", "app": {"id": 15368}},
                    {"status": "completed", "app": {"id": 17893}},
                ],
            },
            {
                "check_suites": [
                    {"status": "in_progress", "app": {"id": 15368}},
                ],
            },
        ]

        self.assertEqual({17893}, settled_check_suite_app_ids("owner/repo", "head"))
        gh_api.assert_called_once_with(
            "/repos/owner/repo/commits/head/check-suites?per_page=100",
            paginate=True,
        )

    @patch("github_cli.gh_api")
    def test_settled_app_ids_are_empty_without_a_head_sha(self, gh_api) -> None:
        self.assertEqual(set(), settled_check_suite_app_ids("owner/repo", ""))
        gh_api.assert_not_called()

    @patch("github_cli.gh_api", side_effect=RuntimeError("boom"))
    def test_settled_app_ids_are_empty_when_suites_cannot_be_read(self, _gh_api) -> None:
        self.assertEqual(set(), settled_check_suite_app_ids("owner/repo", "head"))

    @patch("github_cli.gh_graphql")
    def test_fetch_pr_reviews_normalizes_paginated_reviews(self, graphql) -> None:
        graphql.side_effect = [
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviews": {
                                "nodes": [
                                    {
                                        "fullDatabaseId": "4700712792",
                                        "commit": {"oid": "reviewed-head-1"},
                                        "comments": {"totalCount": 1},
                                        "url": "https://example.test/review/4700712792",
                                        "author": {"login": "reviewer-1"},
                                        "state": "COMMENTED",
                                        "body": "Please clarify this.",
                                        "submittedAt": "2026-07-15T03:55:00Z",
                                        "updatedAt": "2026-07-15T03:57:33Z",
                                        "lastEditedAt": "2026-07-15T03:56:00Z",
                                    }
                                ],
                                "pageInfo": {
                                    "hasNextPage": True,
                                    "endCursor": "cursor-1",
                                },
                            }
                        }
                    }
                }
            },
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviews": {
                                "nodes": [
                                    {
                                        "fullDatabaseId": "5000000000",
                                        "commit": {"oid": "reviewed-head-2"},
                                        "comments": {"totalCount": 0},
                                        "url": "https://example.test/review/5000000000",
                                        "author": {"login": "reviewer-2"},
                                        "state": "APPROVED",
                                        "body": "Looks good.",
                                        "submittedAt": "2026-07-15T04:00:00Z",
                                        "updatedAt": "2026-07-15T04:00:00Z",
                                        "lastEditedAt": None,
                                    }
                                ],
                                "pageInfo": {"hasNextPage": False},
                            }
                        }
                    }
                }
            },
        ]

        self.assertEqual(
            fetch_pr_reviews("open-telemetry", "shared-workflows", 78),
            [
                {
                    "id": 4700712792,
                    "commit_id": "reviewed-head-1",
                    "finding_count": 1,
                    "url": "https://example.test/review/4700712792",
                    "user": {"login": "reviewer-1"},
                    "state": "COMMENTED",
                    "body": "Please clarify this.",
                    "submitted_at": "2026-07-15T03:55:00Z",
                    "updated_at": "2026-07-15T03:57:33Z",
                    "content_updated_at": "2026-07-15T03:56:00Z",
                },
                {
                    "id": 5000000000,
                    "commit_id": "reviewed-head-2",
                    "finding_count": 0,
                    "url": "https://example.test/review/5000000000",
                    "user": {"login": "reviewer-2"},
                    "state": "APPROVED",
                    "body": "Looks good.",
                    "submitted_at": "2026-07-15T04:00:00Z",
                    "updated_at": "2026-07-15T04:00:00Z",
                    "content_updated_at": "2026-07-15T04:00:00Z",
                },
            ],
        )
        review_query = graphql.call_args_list[0].args[0]
        self.assertIn("comments {", review_query)
        self.assertIn("totalCount", review_query)
        self.assertIn("lastEditedAt", review_query)
        self.assertIn("__typename", review_query)
        self.assertEqual(graphql.call_args_list[1].args[1]["after"], "cursor-1")
        self.assertEqual(graphql.call_count, 2)


if __name__ == "__main__":
    unittest.main()