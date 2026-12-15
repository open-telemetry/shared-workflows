from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

import process_queue_batch
import telemetry
from process_queue_batch import (
    Claim,
    LeaseMonitor,
    WorkItem,
    group_by_repository,
    load_claims,
    process_batch,
    process_claims,
    resolve_work_items,
)
from test_telemetry import OTEL_INSTALLED, TRACE_ID, TRACEPARENT, recorded_spans


def claim(
    item_key: str,
    repository: str,
    *,
    pr_number: int | None = None,
    head_sha: str = "",
) -> Claim:
    return Claim(item_key, 1, repository, pr_number, head_sha, 0)


class QueueBatchTest(unittest.TestCase):
    def test_quota_output_requeues_backfill_without_consuming_retry_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"example"}]', encoding="utf-8")
            def run(command, **_kwargs):
                if Path(command[1]).name == "state.py":
                    return subprocess.CompletedProcess(command, 0, "true\n", "")
                output = Path(command[command.index("--github-output") + 1])
                output.write_text("quota_retry_after_seconds=360\n", encoding="utf-8")
                return subprocess.CompletedProcess(command, 75, "", "")
            processor = process_queue_batch.DashboardBatchProcessor(config, run=run)
            claimed = Claim("example#backfill", 3, "example", None, "", 2, kind="backfill")
            result = processor.process_repository("example", [WorkItem("example", None, (claimed,), "backfill")])
            self.assertEqual("requeue", result[0]["outcome"])
            self.assertEqual(360_000, result[0]["retryAfterMs"])
            self.assertEqual(3, result[0]["claimGeneration"])

    def test_quota_delay_fallback_is_bounded_and_invalid_marker_is_not_a_deferral(self) -> None:
        for value in ("None", "nan", "-1", "inf"):
            self.assertTrue(900_000 <= process_queue_batch.quota_retry_delay_ms(value) <= 1_800_000)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"example"}]', encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(
                config, run=lambda command, **_kw: subprocess.CompletedProcess(command, 75, "", ""),
            )
            with self.assertRaises(process_queue_batch.CommandFailed):
                processor._update_dashboard("example", None, "state", {}, {})

    def test_fallback_token_is_only_available_to_delivery(self) -> None:
        processor = process_queue_batch.DashboardBatchProcessor(Path("repositories.json"))
        env = {"GH_TOKEN": "app-token", "COPILOT_REVIEW_FALLBACK_TOKEN": "request-token"}
        with mock.patch.object(processor, "_run") as run:
            processor._update_dashboard(
                "example", 7, "otelbot/pull-request-dashboard-state/example", {}, env,
            )
        update_env = run.call_args.kwargs["env"]
        self.assertNotIn("COPILOT_REVIEW_FALLBACK_TOKEN", update_env)
        self.assertEqual("true", update_env["COPILOT_REVIEW_FALLBACK_AVAILABLE"])
        self.assertEqual("app-token", update_env["GH_TOKEN"])
        self.assertEqual("request-token", env["COPILOT_REVIEW_FALLBACK_TOKEN"])
        with mock.patch.object(processor, "_run") as run:
            processor._update_dashboard(
                "example", 7, "otelbot/pull-request-dashboard-state/example", {}, {},
            )
        self.assertEqual("false", run.call_args.kwargs["env"]["COPILOT_REVIEW_FALLBACK_AVAILABLE"])

    def test_review_opt_in_does_not_add_arguments_to_the_pinned_processor(self) -> None:
        processor = process_queue_batch.DashboardBatchProcessor(Path("repositories.json"))
        with mock.patch.object(processor, "_run") as run:
            processor._update_dashboard(
                "example", 7, "state", {"approver_teams": ["approvers"]}, {},
            )
            default_command = run.call_args.args[0]
            processor._update_dashboard(
                "example", 7, "state",
                {
                    "approver_teams": ["approvers"],
                    "pre_handoff_review_branches": ["main", "release/v2"],
                },
                {},
            )
            opted_in_command = run.call_args.args[0]

        output_index = default_command.index("--github-output") + 1
        self.assertEqual(default_command[:output_index], opted_in_command[:output_index])
        self.assertEqual(default_command[output_index + 1:], opted_in_command[output_index + 1:])
        self.assertEqual(
            ["main", "release/v2"],
            json.loads(run.call_args.kwargs["env"]["PRE_HANDOFF_REVIEW_BRANCHES_JSON"]),
        )

    def test_owned_processor_acknowledges_only_after_leased_delivery_finishes(self) -> None:
        for failure in (None, "acquire-delivery", "release-delivery"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                lifecycle = []
                acknowledgments = []

                class Client:
                    def call(self, action: str, **payload: object) -> dict[str, object]:
                        lifecycle.append(action)
                        if action == failure:
                            raise RuntimeError("delivery ownership unavailable")
                        if action == "heartbeat":
                            return {"dispatcher": True, "leaseDurationMs": 900_000}
                        if action == "acquire-delivery":
                            return {"acquired": True, "leaseGeneration": 7}
                        if action == "release-delivery":
                            return {"released": True}
                        acknowledgments.append(payload)
                        return {"status": "removed"}

                def run(command: list[str], _lease_check, **_kwargs):
                    script = Path(command[1]).name
                    lifecycle.append(script)
                    if script == "delivery.py":
                        output = Path(command[command.index("--github-output") + 1])
                        output.write_text("active=true\nfull_publish_generation=0\n", encoding="utf-8")
                    return subprocess.CompletedProcess(
                        command, 0, stdout="true\n" if script == "state.py" else "", stderr=""
                    )

                config = Path(directory) / "repositories.json"
                config.write_text('[{"name":"example"}]', encoding="utf-8")
                with mock.patch.object(process_queue_batch, "run_monitored", side_effect=run):
                    summary, _results = process_claims(
                        [claim("example#pr:1", "example", pr_number=1)],
                        Path(directory) / "results.json", Client(), 1, "live",
                        config_path=config,
                    )
                self.assertLess(lifecycle.index("dashboard.py"), lifecycle.index("acquire-delivery"))
                self.assertEqual(
                    acknowledgments[0]["outcome"], "success" if failure is None else "retry"
                )
                self.assertEqual(summary["successes"], 1 if failure is None else 0)
                if failure == "acquire-delivery":
                    self.assertNotIn("delivery.py", lifecycle)
                else:
                    self.assertLess(lifecycle.index("publish_dashboard.py"), lifecycle.index("release-delivery"))
                    self.assertLess(lifecycle.index("release-delivery"), lifecycle.index("acknowledge"))

    def test_publish_receives_approver_teams_through_the_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            publishes = []

            class Client:
                def call(self, action: str, **_payload: object) -> dict[str, object]:
                    if action == "heartbeat":
                        return {"dispatcher": True, "leaseDurationMs": 900_000}
                    if action == "acquire-delivery":
                        return {"acquired": True, "leaseGeneration": 7}
                    if action == "release-delivery":
                        return {"released": True}
                    return {"status": "removed"}

            def run(command: list[str], _lease_check, **kwargs):
                script = Path(command[1]).name
                if script == "publish_dashboard.py":
                    publishes.append((command, kwargs["env"]))
                if script == "delivery.py":
                    output = Path(command[command.index("--github-output") + 1])
                    output.write_text("active=true\nfull_publish_generation=0\n", encoding="utf-8")
                return subprocess.CompletedProcess(
                    command, 0, stdout="true\n" if script == "state.py" else "", stderr=""
                )

            config = Path(directory) / "repositories.json"
            config.write_text(
                '[{"name":"example","approver_teams":["example-approvers"]}]',
                encoding="utf-8",
            )
            with mock.patch.object(process_queue_batch, "run_monitored", side_effect=run):
                process_claims(
                    [claim("example#pr:1", "example", pr_number=1)],
                    Path(directory) / "results.json", Client(), 1, "live",
                    config_path=config,
                )

        self.assertEqual(1, len(publishes))
        command, env = publishes[0]
        # Stable-channel publish scripts reject unknown flags, so the teams
        # must not be passed on the command line.
        self.assertFalse(any("team" in argument for argument in command))
        self.assertEqual('["example-approvers"]', env["APPROVER_TEAMS_JSON"])

    def test_publish_invalidates_resolved_refreshes_and_retries_after_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"example"}]', encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config)
            head = claim("example#head:abc", "example", head_sha="a" * 40)
            direct = claim("example#pr:8", "example", pr_number=8)
            items, _ = resolve_work_items([head, direct], lambda *_: (7,))
            with (
                mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                mock.patch.object(processor, "_update_dashboard"),
                mock.patch.object(processor, "_deliver", side_effect=[
                    (True, None, 1, False), (True, None, 2, False),
                ]),
                mock.patch.object(processor, "_publish", side_effect=[
                    RuntimeError("publish failed"), None,
                ]) as publish,
                mock.patch.object(processor, "_complete_full_publish"),
            ):
                processor.process_repository("example", items)

        self.assertEqual(2, publish.call_count)
        for invocation in publish.call_args_list:
            env = invocation.args[3]
            self.assertEqual([7, 8], json.loads(env["PR_DASHBOARD_DISPLAY_INVALIDATE_JSON"]))
            self.assertEqual(
                "otelbot/pull-request-dashboard-delivery/example",
                env["PR_DASHBOARD_DISPLAY_DELIVERY_BRANCH"],
            )

    def test_delivery_lease_waits_for_ownership_and_releases_its_generation(self) -> None:
        client = mock.Mock()
        client.call.side_effect = [
            {"acquired": False},
            {"acquired": True, "leaseGeneration": 7},
            {"released": True},
        ]
        monitor = LeaseMonitor(client, 3, "live", now=lambda: 100)
        monitor.valid_until = 900
        with mock.patch.object(monitor.stop_event, "wait", return_value=False):
            with monitor.delivery_lease("example"):
                self.assertEqual(client.call.call_count, 2)
        self.assertEqual(
            client.call.call_args,
            mock.call(
                "release-delivery", repository="example", generation=3,
                workerId="live", leaseGeneration=7,
            ),
        )

    def test_waiting_for_delivery_stops_when_execution_ownership_is_lost(self) -> None:
        client = mock.Mock()
        client.call.return_value = {"acquired": False}
        monitor = LeaseMonitor(client, 3, "live", now=lambda: 100)
        monitor.valid_until = 900

        def lose_ownership(_seconds: float) -> bool:
            monitor.lost_event.set()
            return False

        with mock.patch.object(monitor.stop_event, "wait", side_effect=lose_ownership):
            with self.assertRaisesRegex(RuntimeError, "heartbeat failed"):
                with monitor.delivery_lease("example"):
                    self.fail("delivery must not start without ownership")
        client.call.assert_called_once_with(
            "acquire-delivery", repository="example", generation=3, workerId="live",
        )

    def test_lease_monitor_reports_heartbeat_loss(self) -> None:
        class Client:
            calls = 0

            def call(self, _action: str, **_payload: object) -> dict[str, bool]:
                self.calls += 1
                if self.calls > 1:
                    raise RuntimeError("heartbeat unavailable")
                return {"dispatcher": True}

        monitor = LeaseMonitor(Client(), 1, "worker", interval_seconds=0.01)
        monitor.start()
        try:
            self.assertTrue(monitor.lost_event.wait(timeout=1))
            with self.assertRaisesRegex(RuntimeError, "heartbeat unavailable"):
                monitor.assert_valid()
        finally:
            monitor.close()

    def test_load_claims_validates_the_shape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "claims.json"
            path.write_text(
                json.dumps(
                    [
                        {
                            "itemKey": "example#pr:1",
                            "claimGeneration": 1,
                            "repository": "example",
                            "prNumber": 1,
                            "headSha": "",
                            "triggerEvents": ["pull_request", "status"],
                            "attempts": 0,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                load_claims(path),
                [
                    Claim(
                        "example#pr:1",
                        1,
                        "example",
                        1,
                        "",
                        0,
                        ("pull_request", "status"),
                    )
                ],
            )

    def test_head_and_pr_claims_collapse_to_one_work_item(self) -> None:
        claims = [
            claim("example#pr:1", "example", pr_number=1),
            claim("example#head:abc", "example", head_sha="a" * 40),
        ]
        work, completed = resolve_work_items(claims, lambda _repo, _sha: (1,))
        self.assertEqual(completed, [])
        self.assertEqual(len(work), 1)
        self.assertEqual(len(work[0].claims), 2)

    def test_unresolved_heads_are_acknowledged_without_work(self) -> None:
        head = claim("example#head:abc", "example", head_sha="a" * 40)
        work, completed = resolve_work_items([head], lambda _repo, _sha: ())
        self.assertEqual(work, [])
        self.assertEqual(completed[0]["outcome"], "success")

    def test_head_resolution_failure_retries_only_that_claim(self) -> None:
        direct = claim("example#pr:1", "example", pr_number=1)
        head = claim("example#head:abc", "example", head_sha="a" * 40)

        def fail_resolution(_repository: str, _head_sha: str) -> tuple[int, ...]:
            raise RuntimeError("GitHub API unavailable")

        work, completed = resolve_work_items([direct, head], fail_resolution)
        self.assertEqual([item.pr_number for item in work], [1])
        self.assertEqual(completed[0]["itemKey"], head.item_key)
        self.assertEqual(completed[0]["outcome"], "retry")

    def test_one_head_claim_refreshes_every_matching_pr_and_waits_for_all(self) -> None:
        head = claim("example#head:abc", "example", head_sha="a" * 40)
        direct = claim("example#pr:7", "example", pr_number=7)
        work, completed = resolve_work_items(
            [head, direct],
            lambda _repo, _sha: (7, 9),
        )
        self.assertEqual(completed, [])
        self.assertEqual([item.pr_number for item in work], [7, 9])
        self.assertEqual(work[0].claims, (head, direct))
        self.assertEqual(work[1].claims, (head,))

        processed: list[int] = []

        def process(_repository: str, items: list[WorkItem]) -> list[dict[str, object]]:
            results = []
            for item in items:
                processed.append(item.pr_number)
                for item_claim in item.claims:
                    results.append(
                        process_queue_batch.acknowledgment(
                            item_claim,
                            "retry" if item.pr_number == 9 else "success",
                        )
                    )
            return results

        results = process_batch(work, process)
        self.assertEqual(processed, [7, 9])
        self.assertEqual(
            [(result["itemKey"], result["outcome"]) for result in results],
            [("example#head:abc", "retry"), ("example#pr:7", "success")],
        )

    def test_canary_head_lookup_finds_fork_prs_across_pages(self) -> None:
        sha = "a" * 40
        paths: list[str] = []

        def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            paths.append(command[-1])
            self.assertEqual(_kwargs["encoding"], "utf-8")
            self.assertEqual(command[2:4], ["--paginate", "--slurp"])
            data = [
                [{"number": 3, "state": "open", "head": {"sha": "other"}}],
                [
                    {"number": 9, "state": "open", "head": {"sha": sha}},
                    {"number": 7, "state": "open", "head": {"sha": sha}},
                    {"number": 5, "state": "closed", "head": {"sha": sha}},
                ],
            ]
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(data), stderr=""
            )

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text("[]", encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config_path, run=run)
            self.assertEqual(processor.resolve_head("example", sha), (7, 9))
        self.assertEqual(
            paths,
            [
                "repos/open-telemetry/example/pulls?state=open&per_page=100",
            ],
        )

    @unittest.skipUnless(OTEL_INSTALLED, "OpenTelemetry SDK is not installed")
    def test_commands_receive_the_current_trace_context(self) -> None:
        envs: list[object] = []

        def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            envs.append(kwargs["env"])
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text("[]", encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config_path, run=run)
            with telemetry.session({"TRACEPARENT": TRACEPARENT}):
                processor._run(["gh", "api", "rate_limit"], env={"PATH": "/bin"})
        self.assertEqual([{"PATH": "/bin", "TRACEPARENT": TRACEPARENT}], envs)

    @unittest.skipUnless(OTEL_INSTALLED, "OpenTelemetry SDK is not installed")
    def test_failed_command_has_an_error_client_span_and_still_raises(self) -> None:
        envs: list[dict[str, str]] = []

        def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            envs.append(kwargs["env"])
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text("[]", encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config_path, run=run)
            with (
                recorded_spans() as exporter,
                telemetry.session({"TRACEPARENT": TRACEPARENT}),
                self.assertRaises(RuntimeError),
            ):
                processor._run([sys.executable, str(Path(directory) / "state.py")], env={})
        (span,) = exporter.get_finished_spans()

        self.assertEqual(("state.py", "CLIENT"), (span.name, span.kind.name))
        self.assertEqual(1, span.attributes["process.exit.code"])
        self.assertEqual("1", span.attributes["error.type"])
        self.assertEqual("ERROR", span.status.status_code.name)
        span_id = format(span.context.span_id, "016x")
        self.assertEqual(f"00-{TRACE_ID}-{span_id}-01", envs[0]["TRACEPARENT"])

    @unittest.skipUnless(OTEL_INSTALLED, "OpenTelemetry SDK is not installed")
    def test_repository_worker_commands_receive_the_session_trace_context(self) -> None:
        commands: list[tuple[str, str | None, bool]] = []

        class Client:
            def call(self, action: str, **_payload: object) -> dict[str, object]:
                if action == "heartbeat":
                    return {"dispatcher": True, "leaseDurationMs": 900_000}
                if action == "acquire-delivery":
                    return {"acquired": True, "leaseGeneration": 7}
                if action == "release-delivery":
                    return {"released": True}
                return {"status": "removed"}

        def run(command: list[str], _lease_check, **kwargs):
            script = Path(command[1]).name
            commands.append((
                script,
                kwargs["env"].get("TRACEPARENT"),
                threading.current_thread() is threading.main_thread(),
            ))
            if script == "delivery.py":
                output = Path(command[command.index("--github-output") + 1])
                output.write_text("active=true\nfull_publish_generation=0\n", encoding="utf-8")
            return subprocess.CompletedProcess(
                command, 0, stdout="true\n" if script == "state.py" else "", stderr=""
            )

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"example"}]', encoding="utf-8")
            with (
                mock.patch.object(process_queue_batch, "run_monitored", side_effect=run),
                telemetry.session({"TRACEPARENT": TRACEPARENT}),
            ):
                process_claims(
                    [claim("example#pr:1", "example", pr_number=1)],
                    Path(directory) / "results.json", Client(), 1, "live",
                    config_path=config, processor_env={}, script_dir=Path(directory),
                )

        self.assertIn(("dashboard.py", TRACEPARENT, False), commands)
        self.assertEqual(
            [(script, TRACEPARENT, False) for script, _traceparent, _main_thread in commands],
            commands,
        )

    def test_canary_head_lookup_preserves_genuine_no_match(self) -> None:
        paths: list[str] = []

        def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            paths.append(command[-1])
            return subprocess.CompletedProcess(
                command,
                0,
                stdout='[[{"number":7,"state":"open","head":{"sha":"other"}}]]',
                stderr="",
            )

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text("[]", encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config_path, run=run)
            self.assertEqual(processor.resolve_head("example", "a" * 40), ())
        self.assertEqual(len(paths), 1)

    def test_prs_are_grouped_sequentially_by_repository(self) -> None:
        items = [
            WorkItem("b", 2, (claim("b#pr:2", "b", pr_number=2),)),
            WorkItem("a", 3, (claim("a#pr:3", "a", pr_number=3),)),
            WorkItem("a", 1, (claim("a#pr:1", "a", pr_number=1),)),
        ]
        grouped = group_by_repository(items)
        self.assertEqual(list(grouped), ["a", "b"])
        self.assertEqual([item.pr_number for item in grouped["a"]], [1, 3])

    def test_repository_concurrency_is_bounded(self) -> None:
        active = 0
        maximum = 0
        lock = threading.Lock()

        def process(repository: str, items: list[WorkItem]) -> list[dict[str, object]]:
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return [
                {
                    "itemKey": items[0].claims[0].item_key,
                    "claimGeneration": 1,
                    "outcome": "success",
                }
            ]

        items = [
            WorkItem(
                f"repo-{index}",
                1,
                (claim(f"repo-{index}#pr:1", f"repo-{index}", pr_number=1),),
            )
            for index in range(8)
        ]
        process_batch(items, process, max_repositories=4)
        self.assertEqual(maximum, 4)

    def test_repository_workers_use_private_runner_temp_directories(self) -> None:
        runner_temps: dict[str, str] = {}

        def initial_backfill(
            repository: str,
            _state_branch: str,
            env: dict[str, str],
        ) -> bool:
            runner_temps[repository] = env["RUNNER_TEMP"]
            return False

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "repositories.json"
            config_path.write_text(
                json.dumps([{"name": "a"}, {"name": "b"}]),
                encoding="utf-8",
            )
            processor = process_queue_batch.DashboardBatchProcessor(
                config_path,
                script_dir=root / "scripts",
            )
            with mock.patch.object(
                processor,
                "_initial_backfill_complete",
                side_effect=initial_backfill,
            ):
                processor.process_repository(
                    "a",
                    [WorkItem("a", 1, (claim("a#pr:1", "a", pr_number=1),))],
                )
                processor.process_repository(
                    "b",
                    [WorkItem("b", 1, (claim("b#pr:1", "b", pr_number=1),))],
                )

        self.assertNotEqual(runner_temps["a"], runner_temps["b"])

    def test_repository_workers_use_repository_reminder_intervals(self) -> None:
        intervals: dict[str, str] = {}
        policies: dict[str, dict[str, str]] = {}

        def initial_backfill(
            repository: str, _state_branch: str, env: dict[str, str],
        ) -> bool:
            intervals[repository] = env["AUTHOR_REMINDER_AFTER_BUSINESS_DAYS"]
            policies[repository] = env
            return False

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "repositories.json"
            config_path.write_text(
                json.dumps([
                    {
                        "name": "a", "author_reminder_after_business_days": 2,
                        "author_stale": {"remind_after_business_days": 3},
                    },
                    {
                        "name": "b", "close_stale_after_days": 14,
                        "author_stale": {"warn_after_days": 7},
                    },
                    {
                        "name": "c", "author_reminder_after_business_days": 5,
                        "close_stale_after_days": 14,
                    },
                ]),
                encoding="utf-8",
            )
            processor = process_queue_batch.DashboardBatchProcessor(
                config_path, script_dir=root / "scripts",
            )
            with mock.patch.object(
                processor, "_initial_backfill_complete", side_effect=initial_backfill,
            ):
                for repository in ("a", "b", "c"):
                    processor.process_repository(
                        repository,
                        [WorkItem(repository, 1, (
                            claim(f"{repository}#pr:1", repository, pr_number=1),
                        ))],
                    )

        self.assertEqual({"a": "3", "b": "2", "c": "5"}, intervals)
        self.assertEqual(
            {"warn_after_days": 7, "close_after_days": 14},
            json.loads(policies["b"]["AUTHOR_STALE_JSON"]),
        )
        self.assertEqual("0", policies["b"]["CLOSE_STALE_AFTER_DAYS"])
        self.assertEqual("null", policies["c"]["AUTHOR_STALE_JSON"])
        self.assertEqual("14", policies["c"]["CLOSE_STALE_AFTER_DAYS"])

    def test_initial_backfill_is_checked_once_for_all_repository_items(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text(
                json.dumps([{"name": "example"}]),
                encoding="utf-8",
            )
            processor = process_queue_batch.DashboardBatchProcessor(config_path)
            items = [
                WorkItem(
                    "example",
                    number,
                    (claim(f"example#pr:{number}", "example", pr_number=number),),
                )
                for number in (1, 2)
            ]
            with (
                mock.patch.object(
                    processor,
                    "_initial_backfill_complete",
                    return_value=False,
                ) as initial_backfill_complete,
                mock.patch.object(processor, "_update_dashboard") as update_dashboard,
            ):
                results = processor.process_repository("example", items)

        initial_backfill_complete.assert_called_once()
        update_dashboard.assert_not_called()
        self.assertEqual([result["outcome"] for result in results], ["requeue", "requeue"])
        self.assertEqual([result["retryAfterMs"] for result in results], [60_000, 60_000])

    def test_refresh_is_requeued_until_initial_backfill_finishes(self) -> None:
        initialized = False
        scripts = []
        acknowledgments = []

        class Client:
            def call(self, action: str, **payload: object) -> dict[str, object]:
                if action == "heartbeat":
                    return {"dispatcher": True, "leaseDurationMs": 900_000}
                if action == "acquire-delivery":
                    return {"acquired": True, "leaseGeneration": 7}
                if action == "release-delivery":
                    return {"released": True}
                acknowledgments.append(payload)
                return {"status": "removed" if initialized else "requeued"}

        def run(command: list[str], _lease_check, **_kwargs):
            script = Path(command[1]).name
            scripts.append(script)
            if script == "delivery.py":
                output = Path(command[command.index("--github-output") + 1])
                output.write_text("active=true\nfull_publish_generation=0\n", encoding="utf-8")
            return subprocess.CompletedProcess(
                command, 0,
                stdout=f"{str(initialized).lower()}\n" if script == "state.py" else "",
                stderr="",
            )

        pending = Claim("example#pr:680", 1, "example", 680, "", 2)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"example"}]', encoding="utf-8")
            with mock.patch.object(process_queue_batch, "run_monitored", side_effect=run):
                for _ in range(process_queue_batch.MAX_ATTEMPTS + 1):
                    summary, _results = process_claims(
                        [pending], Path(directory) / "results.json", Client(), 1, "live",
                        config_path=config,
                    )
                    self.assertEqual(summary["successes"], 0)
                    self.assertEqual(summary["requeues"], 1)
                    self.assertEqual(summary["retries"], 0)
                    self.assertEqual(summary["dead_letters"], 0)
                    self.assertEqual(acknowledgments[-1]["outcome"], "requeue")
                    self.assertEqual(acknowledgments[-1]["retryAfterMs"], 60_000)

                self.assertEqual(set(scripts), {"state.py"})
                initialized = True
                summary, _results = process_claims(
                    [pending], Path(directory) / "results.json", Client(), 1, "live",
                    config_path=config,
                )

        self.assertEqual(summary["successes"], 1)
        self.assertEqual(summary["requeues"], 0)
        self.assertEqual(acknowledgments[-1]["outcome"], "success")
        self.assertIn("dashboard.py", scripts)
        self.assertIn("delivery.py", scripts)
        self.assertIn("publish_dashboard.py", scripts)

    def test_repository_failure_does_not_suppress_other_results(self) -> None:
        items = [
            WorkItem("bad", 1, (claim("bad#pr:1", "bad", pr_number=1),)),
            WorkItem("good", 1, (claim("good#pr:1", "good", pr_number=1),)),
        ]

        def process(repository: str, work: list[WorkItem]) -> list[dict[str, object]]:
            if repository == "bad":
                raise RuntimeError("failed")
            return [
                {
                    "itemKey": work[0].claims[0].item_key,
                    "claimGeneration": 1,
                    "outcome": "success",
                }
            ]

        results = process_batch(items, process)
        outcomes = {result["itemKey"]: result["outcome"] for result in results}
        self.assertEqual(outcomes, {"bad#pr:1": "retry", "good#pr:1": "success"})

    def test_completed_repository_results_are_reported_before_slow_repositories_finish(
        self,
    ) -> None:
        good_reported = threading.Event()
        slow_observed_report = False
        items = [
            WorkItem("good", 1, (claim("good#pr:1", "good", pr_number=1),)),
            WorkItem("slow", 1, (claim("slow#pr:1", "slow", pr_number=1),)),
        ]

        def process(repository: str, work: list[WorkItem]) -> list[dict[str, object]]:
            nonlocal slow_observed_report
            if repository == "slow":
                slow_observed_report = good_reported.wait(timeout=1)
            return [
                {
                    "itemKey": work[0].claims[0].item_key,
                    "claimGeneration": 1,
                    "outcome": "success",
                }
            ]

        def report(results: list[dict[str, object]]) -> None:
            if results[0]["itemKey"] == "good#pr:1":
                good_reported.set()

        process_batch(items, process, max_repositories=2, on_results=report)

        self.assertTrue(slow_observed_report)

    def test_delivery_error_still_publishes_committed_active_state(self) -> None:
        commands: list[str] = []
        delivery_commands: list[list[str]] = []

        def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            script = Path(command[1]).name
            commands.append(script)
            if script == "state.py":
                return subprocess.CompletedProcess(command, 0, stdout="true\n", stderr="")
            if script == "delivery.py":
                delivery_commands.append(command)
                output_path = Path(command[command.index("--github-output") + 1])
                output_path.write_text("active=true\n", encoding="utf-8")
                return subprocess.CompletedProcess(
                    command,
                    1,
                    stdout="",
                    stderr="status comments failed\n",
                )
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text(
                json.dumps([{"name": "example"}]),
                encoding="utf-8",
            )
            processor = process_queue_batch.DashboardBatchProcessor(
                config_path,
                run=run,
            )
            item = WorkItem(
                "example",
                1,
                (claim("example#pr:1", "example", pr_number=1),),
            )

            results = processor.process_repository("example", [item])

        self.assertEqual(results[0]["outcome"], "retry")
        self.assertIn("publish_dashboard.py", commands)
        self.assertIn("--delivery-state-branch", delivery_commands[0])
        self.assertIn(
            "otelbot/pull-request-dashboard-delivery/example",
            delivery_commands[0],
        )

    def test_repository_delivery_is_leased_without_blocking_calculation(self) -> None:
        lifecycle: list[str] = []

        @contextmanager
        def delivery_lease(repository: str):
            self.assertEqual(repository, "example")
            lifecycle.append("acquire")
            try:
                yield
            finally:
                lifecycle.append("release")

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text(
                json.dumps([{"name": "example"}]),
                encoding="utf-8",
            )
            processor = process_queue_batch.DashboardBatchProcessor(
                config_path, delivery_lease=delivery_lease
            )
            items = [
                WorkItem(
                    "example",
                    number,
                    (claim(f"example#pr:{number}", "example", pr_number=number),),
                )
                for number in (1, 2)
            ]
            with (
                mock.patch.object(
                    processor,
                    "_initial_backfill_complete",
                    return_value=True,
                ),
                mock.patch.object(
                    processor,
                    "_update_dashboard",
                    side_effect=lambda _repo, number, *_args: lifecycle.append(
                        f"update-{number}"
                    ),
                ),
                mock.patch.object(
                    processor,
                    "_deliver",
                    side_effect=lambda _repo, number, *_args: (
                        lifecycle.append(f"deliver-{number}") or (True, None, 0, False)
                    ),
                ),
                mock.patch.object(
                    processor,
                    "_publish",
                    side_effect=lambda *_args: lifecycle.append("publish"),
                ),
            ):
                results = processor.process_repository("example", items)

        self.assertEqual(
            lifecycle,
            [
                "update-1",
                "update-2",
                "acquire",
                "deliver-1",
                "deliver-2",
                "publish",
                "release",
            ],
        )
        self.assertEqual([result["outcome"] for result in results], ["success", "success"])

    def test_status_comment_follow_up_reuses_the_backfill_claim_without_repeating_backfill(self) -> None:
        lifecycle: list[str] = []

        @contextmanager
        def delivery_lease(_repository: str):
            lifecycle.append("acquire")
            yield
            lifecycle.append("release")

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"example"}]', encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config, delivery_lease=delivery_lease)

            def batch(continuation: bool | None, generation: int) -> list[dict[str, Any]]:
                work = Claim(
                    "example#backfill", generation, "example", None, "", 0,
                    kind="backfill", status_comment_continuation=continuation,
                )
                return processor.process_repository("example", [WorkItem("example", None, (work,), "backfill")])

            with (
                mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                mock.patch.object(processor, "_update_dashboard") as calculate,
                mock.patch.object(
                    processor, "_deliver",
                    side_effect=[
                        (True, None, 0, True), (True, None, 0, True),
                        (True, None, 0, False),
                    ],
                ) as deliver,
                mock.patch.object(processor, "_publish") as publish,
            ):
                first = batch(False, 1)
                second = batch(True, 2)
                last = batch(True, 3)

        self.assertEqual(["acquire", "release"] * 3, lifecycle)
        calculate.assert_called_once()
        publish.assert_called_once()
        self.assertEqual([{}, {"status_comments_only": True}, {"status_comments_only": True}],
                         [call.kwargs for call in deliver.call_args_list])
        self.assertEqual(
            [("continue", True), ("continue", True), ("success", None)],
            [(result["outcome"], result.get("continueStatusComments")) for result in first + second + last],
        )

    def test_status_comment_follow_up_is_not_sent_to_legacy_queue(self) -> None:
        legacy = Claim("example#backfill", 1, "example", None, "", 0, kind="backfill")
        result = process_queue_batch.status_comment_acknowledgment(legacy, True)
        self.assertEqual("success", result["outcome"])
        self.assertNotIn("continueStatusComments", result)

    def test_delivery_lease_release_failure_retries_instead_of_acknowledging_success(self) -> None:
        @contextmanager
        def delivery_lease(_repository: str):
            yield
            raise RuntimeError("delivery ownership lost")

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"example"}]', encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(
                config, delivery_lease=delivery_lease
            )
            item = WorkItem("example", 1, (claim("example#pr:1", "example", pr_number=1),))
            with (
                mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                mock.patch.object(processor, "_update_dashboard"),
                mock.patch.object(processor, "_deliver", return_value=(True, None, 0, False)),
                mock.patch.object(processor, "_publish"),
            ):
                results = process_queue_batch.coalesce_acknowledgments(
                    processor.process_repository("example", [item])
                )
        self.assertEqual(results[0]["outcome"], "retry")
        self.assertIn("ownership lost", results[0]["error"])

    def test_queue_skips_issue_publication_already_completed_by_full_delivery(self) -> None:
        for deliveries, expected_generations in (
            ([(True, None, 5, False)], [5]),
            ([(True, None, 0, False), (True, None, 5, False)], [5]),
            ([(True, None, 5, False), (True, None, 6, False)], [5, 6]),
        ):
            with self.subTest(deliveries=deliveries), tempfile.TemporaryDirectory() as directory:
                config_path = Path(directory) / "repositories.json"
                config_path.write_text(json.dumps([{"name": "example"}]), encoding="utf-8")
                processor = process_queue_batch.DashboardBatchProcessor(
                    config_path, env={"REPO_NAME": "example"},
                )
                items = [
                    WorkItem("example", number, (claim(f"example#pr:{number}", "example", pr_number=number),))
                    for number in range(1, len(deliveries) + 1)
                ]
                with (
                    mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                    mock.patch.object(processor, "_update_dashboard"),
                    mock.patch.object(processor, "_deliver", side_effect=deliveries),
                    mock.patch.object(
                        processor, "_publish",
                        side_effect=[None] * len(expected_generations) + [
                            RuntimeError("redundant publication failed"),
                        ],
                    ) as publish,
                    mock.patch.object(processor, "_complete_full_publish") as acknowledge,
                ):
                    results = processor.process_repository("example", items)
                self.assertEqual(["success"] * len(items), [result["outcome"] for result in results])
                self.assertEqual(len(expected_generations), publish.call_count)
                self.assertEqual(
                    expected_generations,
                    [call.args[2] for call in acknowledge.call_args_list],
                )

    def test_inactive_delivery_is_not_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repositories.json"
            config.write_text('[{"name":"example"}]', encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config)
            item = WorkItem("example", 1, (claim("example#pr:1", "example", pr_number=1),))
            with (
                mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                mock.patch.object(processor, "_update_dashboard"),
                mock.patch.object(processor, "_deliver", return_value=(False, None, 0, False)),
            ):
                results = processor.process_repository("example", [item])
        self.assertEqual(results[0]["outcome"], "retry")
        self.assertIn("versions", results[0]["error"])

    def test_queue_drains_full_obligation_once_before_next_targeted_item(self) -> None:
        lifecycle: list[str] = []
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text(json.dumps([{"name": "example"}]), encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config_path)
            items = [
                WorkItem("example", number, (claim(f"example#pr:{number}", "example", pr_number=number),))
                for number in (1, 2)
            ]
            with (
                mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                mock.patch.object(processor, "_update_dashboard"),
                mock.patch.object(
                    processor, "_deliver",
                    side_effect=lambda _repo, number, *_args: (
                        lifecycle.append(f"deliver-{number}") or (True, None, 5 if number == 1 else 0, False)
                    ),
                ),
                mock.patch.object(processor, "_publish", side_effect=lambda *_args: lifecycle.append("publish")),
                mock.patch.object(
                    processor, "_complete_full_publish",
                    side_effect=lambda *_args: lifecycle.append("acknowledge"),
                ) as acknowledge,
            ):
                results = processor.process_repository("example", items)
        self.assertEqual(
            ["deliver-1", "publish", "acknowledge", "deliver-2", "publish"],
            lifecycle,
        )
        acknowledge.assert_called_once()
        self.assertEqual(["success", "success"], [result["outcome"] for result in results])

    def test_queue_publishes_later_active_state_even_when_delivery_fails(self) -> None:
        lifecycle: list[str] = []
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text(json.dumps([{"name": "example"}]), encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(
                config_path, env={"REPO_NAME": "example"},
            )
            items = [
                WorkItem("example", number, (claim(f"example#pr:{number}", "example", pr_number=number),))
                for number in (1, 2)
            ]
            with (
                mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                mock.patch.object(processor, "_update_dashboard"),
                mock.patch.object(
                    processor, "_deliver",
                    side_effect=[(True, None, 5, False), (True, RuntimeError("status comments failed"), 0, False)],
                ),
                mock.patch.object(processor, "_publish", side_effect=lambda *_args: lifecycle.append("publish")),
                mock.patch.object(
                    processor, "_complete_full_publish",
                    side_effect=lambda *_args: lifecycle.append("acknowledge"),
                ),
            ):
                results = processor.process_repository("example", items)
        self.assertEqual(["publish", "acknowledge", "publish"], lifecycle)
        self.assertEqual(
            {"example#pr:1": "success", "example#pr:2": "retry"},
            {result["itemKey"]: result["outcome"] for result in results},
        )

    def test_queue_receipt_failure_retries_without_republishing_the_issue(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text(json.dumps([{"name": "example"}]), encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(
                config_path, env={"REPO_NAME": "example"},
            )
            item = WorkItem("example", 1, (claim("example#pr:1", "example", pr_number=1),))
            with (
                mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                mock.patch.object(processor, "_update_dashboard"),
                mock.patch.object(processor, "_deliver", return_value=(True, None, 5, False)),
                mock.patch.object(processor, "_publish") as publish,
                mock.patch.object(
                    processor, "_complete_full_publish", side_effect=RuntimeError("receipt push failed"),
                ) as acknowledge,
            ):
                results = processor.process_repository("example", [item])
        self.assertEqual("retry", results[0]["outcome"])
        self.assertEqual("receipt push failed", results[0]["error"])
        publish.assert_called_once()
        acknowledge.assert_called_once()

    def test_queue_does_not_acknowledge_failed_full_publication(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "repositories.json"
            config_path.write_text(json.dumps([{"name": "example"}]), encoding="utf-8")
            processor = process_queue_batch.DashboardBatchProcessor(config_path)
            item = WorkItem("example", 1, (claim("example#pr:1", "example", pr_number=1),))
            with (
                mock.patch.object(processor, "_initial_backfill_complete", return_value=True),
                mock.patch.object(processor, "_update_dashboard"),
                mock.patch.object(processor, "_deliver", return_value=(True, None, 5, False)),
                mock.patch.object(processor, "_publish", side_effect=RuntimeError("issue unavailable")),
                mock.patch.object(processor, "_complete_full_publish") as acknowledge,
            ):
                results = processor.process_repository("example", [item])
        self.assertEqual("retry", results[0]["outcome"])
        acknowledge.assert_not_called()

    def test_an_aborted_batch_still_records_decided_acknowledgments(self) -> None:
        lifecycle: list[str] = []

        class Client:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                pass

            def call(self, action: str, **_payload: object) -> dict[str, bool]:
                if action == "acknowledge":
                    lifecycle.append("acknowledge")
                return {"dispatcher": True}

        class Processor:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                pass

            def resolve_head(self, _repository: str, _head_sha: str) -> tuple[int, ...]:
                return ()

            def process_repository(
                self,
                _repository: str,
                _items: list[WorkItem],
            ) -> list[dict[str, object]]:
                raise AssertionError("unreachable")

        original_close = LeaseMonitor.close

        def close(monitor: LeaseMonitor) -> None:
            lifecycle.append("close")
            original_close(monitor)

        with tempfile.TemporaryDirectory() as directory:
            claims_path = Path(directory) / "claims.json"
            results_path = Path(directory) / "results.json"
            claims_path.write_text(
                json.dumps(
                    [
                        {
                            "itemKey": "example#head:abc",
                            "claimGeneration": 1,
                            "repository": "example",
                            "headSha": "a" * 40,
                            "attempts": 0,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            argv = [
                "process_queue_batch.py",
                "--claims",
                str(claims_path),
                "--results",
                str(results_path),
                # An invalid bound aborts the batch after head resolution has
                # already decided an acknowledgment.
                "--max-repositories",
                "0",
                "--queue-endpoint",
                "https://example.test/worker",
                "--dispatcher-generation",
                "1",
                "--worker-id",
                "worker",
            ]
            with (
                mock.patch.object(process_queue_batch, "QueueWorkerClient", Client),
                mock.patch.object(process_queue_batch, "DashboardBatchProcessor", Processor),
                mock.patch.object(LeaseMonitor, "close", new=close),
                mock.patch.object(sys, "argv", argv),
            ):
                with self.assertRaises(ValueError):
                    process_queue_batch.main()

            results = json.loads(results_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [(result["itemKey"], result["outcome"]) for result in results],
            [("example#head:abc", "success")],
        )
        self.assertEqual(lifecycle, ["acknowledge", "close"])

    def test_results_file_contains_only_accepted_acknowledgments(self) -> None:
        class Client:
            def call(self, action: str, **payload: object) -> dict[str, bool]:
                if action == "heartbeat":
                    return {"dispatcher": True}
                if payload["itemKey"] == "example#pr:1":
                    raise RuntimeError("acknowledgment unavailable")
                return {"dispatcher": True}

        class Processor:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                pass

            def resolve_head(self, _repository: str, _head_sha: str) -> tuple[int, ...]:
                raise AssertionError("unreachable")

            def process_repository(
                self,
                _repository: str,
                items: list[WorkItem],
            ) -> list[dict[str, object]]:
                return [
                    process_queue_batch.acknowledgment(item_claim, "success")
                    for item in items
                    for item_claim in item.claims
                ]

        claims = [
            claim("example#pr:1", "example", pr_number=1),
            claim("example#pr:2", "example", pr_number=2),
        ]
        with tempfile.TemporaryDirectory() as directory:
            results_path = Path(directory) / "results.json"
            with (
                mock.patch.object(
                    process_queue_batch,
                    "DashboardBatchProcessor",
                    Processor,
                ),
                self.assertRaisesRegex(
                    RuntimeError,
                    "1 incremental acknowledgment",
                ),
            ):
                process_claims(
                    claims,
                    results_path,
                    Client(),
                    1,
                    "worker",
                    config_path=Path(directory) / "repositories.json",
                )

            results = json.loads(results_path.read_text(encoding="utf-8"))

        self.assertEqual(
            [result["itemKey"] for result in results],
            ["example#pr:2"],
        )


if __name__ == "__main__":
    unittest.main()
