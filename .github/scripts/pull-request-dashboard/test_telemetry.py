# OpenTelemetry-dependent tests are skipped when the optional SDK is not installed.
# pyright: reportMissingImports=false
from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import telemetry

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPT = SCRIPT_DIR / "github_traceparent.sh"
WORKFLOWS = SCRIPT_DIR.parents[1] / "workflows"
ENTRY_POINTS = (
    "enqueue_dashboard", "drain_queue", "refresh_author_nudges", "report_rate_limits",
    "promote_rollout", "process_queue_batch", "dashboard", "delivery", "publish_dashboard",
    "state",
)
ENTRY_POINT_CALL = re.compile(
    r"\bpython3?\s+(?:\S*/)?(?:" + "|".join(ENTRY_POINTS) + r")\.py\b"
)
TRACEPARENT_EXPORT = re.compile(
    r'export TRACEPARENT="\$\(bash (?:\S*/)?github_traceparent\.sh\)"'
)
TEST_OR_INSTALL_RUN = re.compile(r"-m\s+(?:unittest|pip)\b")
try:
    import opentelemetry.sdk  # noqa: F401
except ImportError:
    OTEL_INSTALLED = False
else:
    OTEL_INSTALLED = True
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_SPAN_ID = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE_ID}-{PARENT_SPAN_ID}-01"
ENDPOINT = {"PR_DASHBOARD_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9"}


class TelemetryEnabledTest(unittest.TestCase):
    def test_requires_the_dashboard_flag_and_an_otlp_endpoint(self) -> None:
        cases = (
            ({}, False),
            ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}, False),
            ({"PR_DASHBOARD_OTEL_ENABLED": "true"}, False),
            ({"PR_DASHBOARD_OTEL_ENABLED": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"}, False),
            ({"PR_DASHBOARD_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_ENDPOINT": " "}, False),
            ({**ENDPOINT, "OTEL_SDK_DISABLED": "TRUE"}, False),
            (ENDPOINT, True),
            ({"PR_DASHBOARD_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c"}, True),
            ({"PR_DASHBOARD_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://c"}, True),
        )
        for env, expected in cases:
            with self.subTest(env=env):
                self.assertEqual(expected, telemetry.telemetry_enabled(env))


class ResourceAttributesTest(unittest.TestCase):
    def test_maps_github_actions_environment_to_vcs_and_cicd_conventions(self) -> None:
        attributes = telemetry.resource_attributes({
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "open-telemetry/shared-workflows",
            "GITHUB_REPOSITORY_OWNER": "open-telemetry",
            "GITHUB_REF_NAME": "main",
            "GITHUB_REF_TYPE": "branch",
            "GITHUB_SHA": "abc123",
            "GITHUB_WORKFLOW": "Pull request dashboard queue drain",
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "2",
        })
        instance_id = attributes.pop("service.instance.id")

        self.assertEqual(36, len(instance_id))
        self.assertEqual(
            {
                "service.name": "pull-request-dashboard",
                "vcs.provider.name": "github",
                "vcs.repository.url.full": "https://github.com/open-telemetry/shared-workflows",
                "vcs.repository.name": "shared-workflows",
                "vcs.owner.name": "open-telemetry",
                "vcs.ref.head.name": "main",
                "vcs.ref.head.type": "branch",
                "vcs.ref.head.revision": "abc123",
                "cicd.pipeline.name": "Pull request dashboard queue drain",
                "cicd.pipeline.run.id": "42",
                "cicd.pipeline.run.url.full": (
                    "https://github.com/open-telemetry/shared-workflows/actions/runs/42/attempts/2"
                ),
            },
            attributes,
        )

    def test_outside_actions_only_service_identity_is_set(self) -> None:
        attributes = telemetry.resource_attributes({"OTEL_SERVICE_NAME": "custom"})
        self.assertEqual({"service.name", "service.instance.id"}, set(attributes))
        self.assertEqual("custom", attributes["service.name"])

    def test_pull_request_head_ref_wins_and_unknown_ref_types_are_omitted(self) -> None:
        attributes = telemetry.resource_attributes({
            "GITHUB_HEAD_REF": "feature",
            "GITHUB_REF_NAME": "7/merge",
            "GITHUB_REF_TYPE": "other",
        })
        self.assertEqual("feature", attributes["vcs.ref.head.name"])
        self.assertNotIn("vcs.ref.head.type", attributes)


class SessionDisabledTest(unittest.TestCase):
    def test_disabled_session_creates_no_providers_and_writes_nothing(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("telemetry._setup_providers") as setup,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
            telemetry.session({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}),
        ):
            pass
        setup.assert_not_called()
        self.assertEqual("", stdout.getvalue())
        self.assertEqual("", stderr.getvalue())

    def test_session_does_not_change_the_wrapped_outcome(self) -> None:
        with self.assertRaises(SystemExit) as raised, telemetry.session({}):
            raise SystemExit(3)
        self.assertEqual(3, raised.exception.code)
        with self.assertRaisesRegex(ValueError, "boom"), telemetry.session({}):
            raise ValueError("boom")

    def test_child_environment_keeps_existing_keys(self) -> None:
        env = {"PATH": "/bin", "TRACEPARENT": TRACEPARENT}
        with telemetry.session({}):
            child = telemetry.child_environment(env)
        self.assertEqual(env, child)
        self.assertIsNot(env, child)


@unittest.skipUnless(OTEL_INSTALLED, "OpenTelemetry SDK is not installed")
class PropagationTest(unittest.TestCase):
    def test_parent_context_from_environment_is_injected_into_children(self) -> None:
        env = {"TRACEPARENT": TRACEPARENT, "TRACESTATE": "vendor=value"}
        with telemetry.session(env):
            child = telemetry.child_environment({"PATH": "/bin"})
        self.assertEqual(TRACEPARENT, child["TRACEPARENT"])
        self.assertEqual("vendor=value", child["TRACESTATE"])
        self.assertEqual("/bin", child["PATH"])

    def test_context_is_detached_when_the_session_ends(self) -> None:
        with telemetry.session({"TRACEPARENT": TRACEPARENT}):
            pass
        self.assertNotIn("TRACEPARENT", telemetry.propagation_environment())

    def test_without_parent_context_no_keys_are_added(self) -> None:
        with telemetry.session({}):
            self.assertEqual({}, telemetry.propagation_environment())

    def test_invalid_traceparent_is_ignored(self) -> None:
        with telemetry.session({"TRACEPARENT": "not-a-traceparent"}):
            self.assertNotIn("TRACEPARENT", telemetry.propagation_environment())


@unittest.skipUnless(OTEL_INSTALLED, "OpenTelemetry SDK is not installed")
class ProviderSetupTest(unittest.TestCase):
    def test_enabled_session_sets_up_and_shuts_down_traces_and_logs(self) -> None:
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk.trace import TracerProvider

        with (
            patch("opentelemetry.trace.set_tracer_provider") as set_tracer,
            patch("opentelemetry._logs.set_logger_provider") as set_logger,
            patch.object(TracerProvider, "shutdown") as tracer_shutdown,
            patch.object(LoggerProvider, "shutdown") as logger_shutdown,
            telemetry.session(ENDPOINT),
        ):
            pass

        tracer = set_tracer.call_args.args[0]
        self.assertIsInstance(tracer, TracerProvider)
        self.assertIsInstance(set_logger.call_args.args[0], LoggerProvider)
        self.assertEqual("pull-request-dashboard", tracer.resource.attributes["service.name"])
        tracer_shutdown.assert_called_once_with()
        logger_shutdown.assert_called_once_with()

    def test_signal_specific_endpoint_only_sets_up_that_signal(self) -> None:
        env = {"PR_DASHBOARD_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://127.0.0.1:9"}
        with (
            patch("opentelemetry.trace.set_tracer_provider") as set_tracer,
            patch("opentelemetry._logs.set_logger_provider") as set_logger,
            telemetry.session(env),
        ):
            pass
        set_tracer.assert_not_called()
        set_logger.assert_called_once()

    def test_setup_failure_is_reported_on_stderr_and_does_not_raise(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("telemetry._tracer_provider", side_effect=RuntimeError("secret detail")),
            patch("telemetry._logger_provider", side_effect=RuntimeError("secret detail")),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
            telemetry.session(ENDPOINT),
        ):
            pass
        self.assertEqual("", stdout.getvalue())
        self.assertEqual(
            "pull-request-dashboard telemetry: traces setup failed: RuntimeError\n"
            "pull-request-dashboard telemetry: logs setup failed: RuntimeError\n",
            stderr.getvalue(),
        )


@contextlib.contextmanager
def recorded_spans():
    """Route spans to an in-memory exporter without setting the set-once global provider."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with patch("opentelemetry.trace.get_tracer_provider", return_value=provider):
        yield exporter


@unittest.skipUnless(OTEL_INSTALLED, "OpenTelemetry SDK is not installed")
class SpanTest(unittest.TestCase):
    def test_execution_span_follows_cli_conventions_and_continues_the_parent_trace(self) -> None:
        from opentelemetry.trace import SpanKind, StatusCode

        with (
            recorded_spans() as exporter,
            telemetry.session({"TRACEPARENT": TRACEPARENT}, name="dashboard.py"),
        ):
            child = telemetry.child_environment({})
        (span,) = exporter.get_finished_spans()

        self.assertEqual(("dashboard.py", SpanKind.INTERNAL), (span.name, span.kind))
        self.assertEqual(TRACE_ID, format(span.context.trace_id, "032x"))
        self.assertEqual(PARENT_SPAN_ID, format(span.parent.span_id, "016x"))
        self.assertEqual(
            {
                "process.executable.name": Path(sys.executable).name,
                "process.pid": os.getpid(),
                "process.exit.code": 0,
            },
            dict(span.attributes),
        )
        self.assertEqual(StatusCode.UNSET, span.status.status_code)
        self.assertEqual(f"00-{TRACE_ID}-{format(span.context.span_id, '016x')}-01", child["TRACEPARENT"])

    def test_non_zero_exit_code_is_an_error_and_still_exits(self) -> None:
        from opentelemetry.trace import StatusCode

        with (
            recorded_spans() as exporter,
            self.assertRaises(SystemExit) as raised,
            telemetry.session({}, name="state.py"),
        ):
            sys.exit(2)
        (span,) = exporter.get_finished_spans()

        self.assertEqual(2, raised.exception.code)
        self.assertEqual(2, span.attributes["process.exit.code"])
        self.assertEqual("2", span.attributes["error.type"])
        self.assertEqual(StatusCode.ERROR, span.status.status_code)

    def test_zero_exit_code_is_not_an_error(self) -> None:
        from opentelemetry.trace import StatusCode

        with (
            recorded_spans() as exporter,
            self.assertRaises(SystemExit),
            telemetry.session({}, name="state.py"),
        ):
            sys.exit(0)
        (span,) = exporter.get_finished_spans()
        self.assertEqual(0, span.attributes["process.exit.code"])
        self.assertNotIn("error.type", span.attributes)
        self.assertEqual(StatusCode.UNSET, span.status.status_code)

    def test_exception_records_only_its_class_and_propagates(self) -> None:
        from opentelemetry.trace import StatusCode

        class PromotionError(Exception):
            pass

        with (
            recorded_spans() as exporter,
            self.assertRaisesRegex(PromotionError, "secret"),
            telemetry.session({}, name="x.py"),
        ):
            raise PromotionError("secret token")
        (span,) = exporter.get_finished_spans()

        self.assertEqual(1, span.attributes["process.exit.code"])
        self.assertEqual(f"{__name__}.{PromotionError.__qualname__}", span.attributes["error.type"])
        self.assertEqual(StatusCode.ERROR, span.status.status_code)
        self.assertIsNone(span.status.description)
        self.assertEqual((), span.events)
        self.assertNotIn("secret", repr(dict(span.attributes)))

    def test_child_process_span_is_a_client_span_and_the_child_parent(self) -> None:
        from opentelemetry.trace import SpanKind, StatusCode

        dashboard_command = ["/venv/bin/python", "/x/dashboard.py", "--repo", "r"]
        with (
            recorded_spans() as exporter,
            telemetry.session({"TRACEPARENT": TRACEPARENT}, name="process_queue_batch.py"),
        ):
            with telemetry.child_process_span(dashboard_command) as record_exit:
                child = telemetry.child_environment({})
                record_exit(3)
            with telemetry.child_process_span(["gh", "api", "rate_limit"]) as record_exit:
                record_exit(0)
        dashboard, gh, parent = exporter.get_finished_spans()

        self.assertEqual(("dashboard.py", SpanKind.CLIENT), (dashboard.name, dashboard.kind))
        self.assertEqual(parent.context.span_id, dashboard.parent.span_id)
        self.assertEqual(
            {"process.executable.name": "python", "process.exit.code": 3, "error.type": "3"},
            dict(dashboard.attributes),
        )
        self.assertEqual(StatusCode.ERROR, dashboard.status.status_code)
        dashboard_span_id = format(dashboard.context.span_id, "016x")
        self.assertEqual(f"00-{TRACE_ID}-{dashboard_span_id}-01", child["TRACEPARENT"])
        self.assertEqual(
            ("gh", {"process.executable.name": "gh", "process.exit.code": 0}),
            (gh.name, dict(gh.attributes)),
        )
        self.assertEqual(StatusCode.UNSET, gh.status.status_code)

    def test_child_process_span_records_a_spawn_failure(self) -> None:
        with (
            recorded_spans() as exporter,
            self.assertRaises(OSError),
            telemetry.child_process_span(["missing"]),
        ):
            raise FileNotFoundError("missing")
        (span,) = exporter.get_finished_spans()
        self.assertEqual(
            {"process.executable.name": "missing", "error.type": "FileNotFoundError"},
            dict(span.attributes),
        )

    def test_disabled_default_keeps_the_parent_context_for_children(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
            telemetry.session({"TRACEPARENT": TRACEPARENT}, name="dashboard.py"),
            telemetry.child_process_span(["gh"]) as record_exit,
        ):
            child = telemetry.child_environment({})
            record_exit(1)
        self.assertEqual(TRACEPARENT, child["TRACEPARENT"])
        self.assertEqual(("", ""), (stdout.getvalue(), stderr.getvalue()))

    def test_true_exit_code_is_recorded_as_one(self) -> None:
        with (
            recorded_spans() as exporter,
            self.assertRaises(SystemExit),
            telemetry.session({}, name="x.py"),
        ):
            raise SystemExit(True)
        (span,) = exporter.get_finished_spans()
        exit_code = span.attributes["process.exit.code"]
        self.assertIs(int, type(exit_code))
        self.assertEqual((1, "1"), (exit_code, span.attributes["error.type"]))

    def test_span_failure_is_reported_and_does_not_change_the_outcome(self) -> None:
        stderr = io.StringIO()
        ran = []
        with (
            patch("opentelemetry.trace.get_tracer", side_effect=RuntimeError("secret")),
            contextlib.redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
            telemetry.session({}, name="dashboard.py"),
        ):
            ran.append(True)
            sys.exit(4)
        self.assertEqual(([True], 4), (ran, raised.exception.code))
        self.assertEqual("pull-request-dashboard telemetry: span failed: RuntimeError\n", stderr.getvalue())


@unittest.skipIf(sys.platform == "win32", "bash helper is used on Linux runners")
class GithubTraceparentScriptTest(unittest.TestCase):
    def run_script(self, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT)], env={"PATH": os.environ.get("PATH", ""), **env},
            capture_output=True, text=True, check=False,
        )

    def test_matches_githubreceiver_step_span_ids(self) -> None:
        result = self.run_script({
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "OTEL_GITHUB_CHECK_RUN_ID": "456",
            "OTEL_GITHUB_STEP_NAME": "Process owned queue work",
        })
        trace_id = hashlib.sha256(b"1231t").hexdigest()[:32]
        span_id = hashlib.sha256(b"456-Process owned queue work-s").hexdigest()[16:32]
        self.assertEqual(0, result.returncode)
        self.assertEqual(f"00-{trace_id}-{span_id}-01\n", result.stdout)

    def test_missing_inputs_print_nothing_and_succeed(self) -> None:
        result = self.run_script({"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"})
        self.assertEqual((0, "", ""), (result.returncode, result.stdout, result.stderr))


class WithoutOpenTelemetryTest(unittest.TestCase):
    def test_missing_packages_make_session_and_propagation_silent_no_ops(self) -> None:
        code = f"""
import os, sys
sys.modules["opentelemetry"] = None
sys.path.insert(0, os.getcwd())
import telemetry
with telemetry.session({{"TRACEPARENT": "{TRACEPARENT}"}}, name="dashboard.py"):
    with telemetry.child_process_span(["gh", "api"]) as record_exit:
        child = telemetry.child_environment({{"PATH": "/bin"}})
        propagation = telemetry.propagation_environment()
        record_exit(0)
if child != {{"PATH": "/bin"}} or propagation != {{}}:
    sys.exit(f"unexpected child={{child!r}} propagation={{propagation!r}}")
"""
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"TRACEPARENT", "TRACESTATE", "BAGGAGE", "PR_DASHBOARD_OTEL_ENABLED"}
        }
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=SCRIPT_DIR, env=env,
            capture_output=True, text=True, check=False,
        )
        self.assertEqual((0, "", ""), (result.returncode, result.stdout, result.stderr))


@unittest.skipUnless(OTEL_INSTALLED, "OpenTelemetry SDK is not installed")
class MisconfiguredPropagatorsTest(unittest.TestCase):
    def test_unknown_propagator_is_reported_and_does_not_stop_the_program(self) -> None:
        # opentelemetry.propagate loads OTEL_PROPAGATORS at import time, so use a fresh interpreter.
        code = f"""
import os, sys
sys.path.insert(0, os.getcwd())
import telemetry
with telemetry.session({{"TRACEPARENT": "{TRACEPARENT}"}}):
    child = telemetry.child_environment({{"PATH": "/bin"}})
    print("body ran")
if child != {{"PATH": "/bin"}}:
    sys.exit(f"unexpected child={{child!r}}")
"""
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"TRACEPARENT", "TRACESTATE", "BAGGAGE", "PR_DASHBOARD_OTEL_ENABLED"}
        }
        env["OTEL_PROPAGATORS"] = "not-a-real-propagator"
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=SCRIPT_DIR, env=env,
            capture_output=True, text=True, check=False,
        )
        self.assertEqual((0, "body ran\n"), (result.returncode, result.stdout), result.stderr)
        self.assertIn("telemetry: extract failed: ValueError", result.stderr)
        self.assertIn("telemetry: inject failed: ValueError", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


def workflow_steps(text: str) -> list[list[str]]:
    """Split workflow text into the lines of each item under every `steps:` key."""
    steps: list[list[str]] = []
    current: list[str] | None = None
    steps_indent: int | None = None
    item_indent: int | None = None
    for line in text.splitlines():
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if steps_indent is not None and stripped and not stripped.startswith("#"):
            if indent <= steps_indent:
                steps_indent = item_indent = current = None
            elif stripped.startswith("- ") and indent == (item_indent or indent):
                item_indent = indent
                current = [line]
                steps.append(current)
                continue
        if steps_indent is None:
            header = re.match(r"^( *)steps:\s*$", line)
            if header:
                steps_indent = len(header.group(1))
            continue
        if current is not None:
            current.append(line)
    return steps


def step_sections(lines: list[str]) -> dict[str, str]:
    """Return each top-level step key with its inline value and nested lines."""
    indent = len(lines[0]) - len(lines[0].lstrip(" "))
    key_line = re.compile(rf"^ {{{indent + 2}}}([A-Za-z][\w-]*):\s*(.*?)\s*$")
    sections: dict[str, list[str]] = {}
    section: list[str] | None = None
    for line in [lines[0].replace("- ", "  ", 1), *lines[1:]]:
        match = key_line.match(line)
        if match:
            section = sections.setdefault(str(match.group(1)), [])
            section.append(str(match.group(2)))
        elif section is not None:
            section.append(line)
    return {key: "\n".join(value) for key, value in sections.items()}


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def step_env(section: str) -> dict[str, str]:
    return {
        match.group(1): unquote(match.group(2))
        for match in re.finditer(r"^\s+([A-Z_][A-Z0-9_]*):\s*(.*?)\s*$", section, re.MULTILINE)
    }


def scope_env(text: str) -> dict[str, str]:
    """Return the `env:` entries of a workflow or job, not of its steps."""
    indent = min(len(line) - len(line.lstrip(" ")) for line in text.splitlines() if line.strip())
    header = re.search(rf"^ {{{indent}}}env:\s*\n((?: {{{indent + 1},}}\S.*\n?|\s*\n)*)", text, re.MULTILINE)
    return step_env(header.group(1)) if header else {}


def first_entry_point_call(run: str) -> re.Match[str] | None:
    """Return the first entry-point call on a line that does not run unittest or pip."""
    for call in ENTRY_POINT_CALL.finditer(run):
        line_start = run.rfind("\n", 0, call.start()) + 1
        line_end = run.find("\n", call.end())
        line = run[line_start:] if line_end == -1 else run[line_start:line_end]
        if not TEST_OR_INSTALL_RUN.search(line):
            return call
    return None


class WorkflowTraceparentWiringTest(unittest.TestCase):
    def workflow_steps(self) -> list[tuple[str, dict[str, str]]]:
        return [
            (path.name, step_sections(lines))
            for path in sorted(WORKFLOWS.glob("*.yml"))
            for lines in workflow_steps(path.read_text(encoding="utf-8"))
        ]

    def test_dashboard_entry_point_steps_export_the_step_traceparent(self) -> None:
        checked = 0
        for workflow, sections in self.workflow_steps():
            run = sections.get("run", "")
            call = first_entry_point_call(run)
            if call is None:
                continue
            checked += 1
            name = unquote(sections.get("name", ""))
            with self.subTest(workflow=workflow, step=name):
                env = step_env(sections.get("env", ""))
                self.assertTrue(name)
                self.assertEqual(name, env.get("OTEL_GITHUB_STEP_NAME"))
                self.assertEqual("${{ job.check_run_id }}", env.get("OTEL_GITHUB_CHECK_RUN_ID"))
                export = TRACEPARENT_EXPORT.search(run)
                self.assertIsNotNone(export)
                assert export is not None
                self.assertLess(export.start(), call.start())
        self.assertGreaterEqual(checked, 6)

    def test_every_traceparent_step_names_itself(self) -> None:
        checked = 0
        for workflow, sections in self.workflow_steps():
            if "github_traceparent.sh" not in sections.get("run", ""):
                continue
            checked += 1
            name = unquote(sections.get("name", ""))
            with self.subTest(workflow=workflow, step=name):
                self.assertTrue(name)
                env = step_env(sections.get("env", ""))
                self.assertEqual(name, env.get("OTEL_GITHUB_STEP_NAME"))
        self.assertGreaterEqual(checked, 6)


def workflow_jobs(text: str) -> dict[str, str]:
    """Return the text of each job under the top-level `jobs:` key, by job ID."""
    jobs: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_jobs = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if re.match(r"^\S", line):
            in_jobs = line.rstrip() == "jobs:"
            current = None
            continue
        if not in_jobs:
            continue
        header = re.match(r"^  ([\w-]+):\s*$", line)
        if header:
            current = jobs.setdefault(header.group(1), [])
        elif current is not None:
            current.append(line)
    return {job: "\n".join(lines) for job, lines in jobs.items()}


def dashboard_env_scopes(text: str) -> dict[str, str]:
    jobs = {
        job: block for job, block in workflow_jobs(text).items()
        if any(first_entry_point_call(step_sections(lines).get("run", "")) is not None
               for lines in workflow_steps(block))
    }
    return {"<workflow>": text, **jobs} if jobs else {}


OTLP_EXPORT_ENV = {
    "PR_DASHBOARD_OTEL_ENABLED": "true",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "${{ secrets.GHA_OTLP_ENDPOINT }}",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
    "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer%20${{ secrets.GHA_OTLP_TOKEN }}",
}
OTLP_EXPORT_STEPS = {
    ("pull-request-dashboard-drain.yml", "owned-drain", "Process owned queue work"),
    ("pull-request-dashboard.yml", "enqueue", "Accept work or report request progress"),
    ("pull-request-dashboard-refresh-author-nudges.yml", "enqueue", "Accept author reminder sweep"),
    ("pull-request-dashboard-refresh-author-nudges.yml", "sweep", "Refresh author reminders"),
    ("pull-request-dashboard-refresh-author-nudges.yml", "sweep", "Report GitHub App rate limits"),
}
TELEMETRY_INSTALL = re.compile(
    r"^env -u ACTIONS_ID_TOKEN_REQUEST_TOKEN -u ACTIONS_ID_TOKEN_REQUEST_URL"
    r" uv sync --locked --no-build && echo \"\$PWD/\.venv/bin\" >> \"\$GITHUB_PATH\"$"
)
SETUP_UV = "astral-sh/setup-uv@"
SCRIPT_WORKING_DIRECTORY = ".github/scripts/pull-request-dashboard"


class WorkflowOtlpExportWiringTest(unittest.TestCase):
    def job_steps(self) -> list[tuple[str, str, list[dict[str, str]]]]:
        return [
            (path.name, job, [step_sections(lines) for lines in workflow_steps(text)])
            for path in sorted(WORKFLOWS.glob("*.yml"))
            for job, text in workflow_jobs(path.read_text(encoding="utf-8")).items()
        ]

    def exporting_steps(self) -> list[tuple[tuple[str, str, str], list[dict[str, str]], int]]:
        return [
            ((workflow, job, unquote(sections.get("name", ""))), steps, index)
            for workflow, job, steps in self.job_steps()
            for index, sections in enumerate(steps)
            if "PR_DASHBOARD_OTEL_ENABLED" in step_env(sections.get("env", ""))
        ]

    def test_exporting_steps_are_the_expected_steps(self) -> None:
        self.assertEqual(OTLP_EXPORT_STEPS, {key for key, _, _ in self.exporting_steps()})

    def test_exporting_steps_use_the_exact_export_settings(self) -> None:
        for key, steps, index in self.exporting_steps():
            with self.subTest(step=key):
                env = step_env(steps[index].get("env", ""))
                self.assertEqual(OTLP_EXPORT_ENV, {name: env.get(name) for name in OTLP_EXPORT_ENV})

    def test_exporting_steps_install_the_sdk_first_in_the_same_job(self) -> None:
        for key, steps, index in self.exporting_steps():
            with self.subTest(step=key):
                earlier = steps[:index]
                setup = [i for i, s in enumerate(earlier) if "actions/setup-python@" in s.get("uses", "")]
                setup_uv = [i for i, s in enumerate(earlier) if SETUP_UV in s.get("uses", "")]
                install = [
                    i for i, s in enumerate(earlier)
                    if TELEMETRY_INSTALL.search(unquote(s.get("run", "")))
                    and unquote(s.get("working-directory", "")) == SCRIPT_WORKING_DIRECTORY
                ]
                self.assertTrue(setup, "no actions/setup-python before the step")
                self.assertTrue(setup_uv, "no astral-sh/setup-uv before the step")
                self.assertTrue(install, "no locked uv telemetry install before the step")
                self.assertLess(setup[0], install[0])
                self.assertLess(setup_uv[0], install[0])
                for i in setup_uv:
                    # A uv outage must not fail the job, and the install is gated on the setup outcome.
                    self.assertEqual("setup-uv", unquote(earlier[i].get("id", "")))
                    self.assertEqual("true", unquote(earlier[i].get("continue-on-error", "")))
                    self.assertRegex(earlier[i].get("with", ""), r"(?m)^\s*version:\s*\d+\.\d+\.\d+\s*$")
                for i in install:
                    self.assertEqual("true", unquote(earlier[i].get("continue-on-error", "")))
                    self.assertEqual(
                        "steps.setup-uv.outcome == 'success'", unquote(earlier[i].get("if", ""))
                    )
                    self.assertNotIn("secrets.", earlier[i].get("env", ""))

    def test_otlp_secrets_appear_only_in_the_exporting_steps(self) -> None:
        texts = [path.read_text(encoding="utf-8") for path in sorted(WORKFLOWS.glob("*.yml"))]
        for secret in ("secrets.GHA_OTLP_TOKEN", "secrets.GHA_OTLP_ENDPOINT"):
            with self.subTest(secret=secret):
                self.assertEqual(len(OTLP_EXPORT_STEPS), sum(text.count(secret) for text in texts))

    def test_workflow_and_job_env_do_not_set_export_settings(self) -> None:
        for path in sorted(WORKFLOWS.glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            for scope, block in dashboard_env_scopes(text).items():
                with self.subTest(workflow=path.name, scope=scope):
                    self.assertFalse(set(OTLP_EXPORT_ENV) & set(scope_env(block)))

    def test_other_workflows_can_configure_their_own_exporter(self) -> None:
        text = """env:
  OTEL_EXPORTER_OTLP_ENDPOINT: ${{ vars.GH_AW_DEFAULT_OTLP_ENDPOINT }}
jobs:
  worker:
    steps:
      - run: echo "Run the audit"
"""
        self.assertFalse(dashboard_env_scopes(text))

    def test_dashboard_scopes_still_detect_inherited_export_settings(self) -> None:
        text = """env:
  OTEL_EXPORTER_OTLP_ENDPOINT: https://example.com
jobs:
  dashboard:
    env:
      OTEL_EXPORTER_OTLP_HEADERS: Authorization=example
    steps:
      - run: python3 drain_queue.py
  other:
    env:
      OTEL_EXPORTER_OTLP_PROTOCOL: http/protobuf
    steps:
      - run: echo "Run something else"
"""
        scopes = dashboard_env_scopes(text)
        self.assertEqual({"<workflow>", "dashboard"}, set(scopes))
        self.assertEqual({"OTEL_EXPORTER_OTLP_ENDPOINT"},
                         set(OTLP_EXPORT_ENV) & set(scope_env(scopes["<workflow>"])))
        self.assertEqual({"OTEL_EXPORTER_OTLP_HEADERS"},
                         set(OTLP_EXPORT_ENV) & set(scope_env(scopes["dashboard"])))


class TelemetryRequirementsTest(unittest.TestCase):
    def test_every_setup_uv_step_disables_the_shared_cache(self) -> None:
        import re

        workflows = sorted((SCRIPT_DIR.parents[1] / "workflows").glob("*.yml"))
        total = 0
        for workflow in workflows:
            text = workflow.read_text(encoding="utf-8")
            for match in re.finditer(r"uses: astral-sh/setup-uv@\S+[^\n]*\n((?:[ ]{8,}[^\n]*\n)+)", text):
                total += 1
                with self.subTest(workflow=workflow.name, line=text[: match.start()].count("\n") + 1):
                    self.assertIn("enable-cache: false", match.group(1))
        self.assertGreaterEqual(total, 6)

    def test_pyproject_includes_telemetry_dependencies(self) -> None:
        import re
        import tomllib

        pyproject = tomllib.loads((SCRIPT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
        declared = {
            re.split(r"[\s<>=!~;\[]", dependency, maxsplit=1)[0].lower()
            for dependency in pyproject["project"]["dependencies"]
        }
        for dep in (
            "opentelemetry-api",
            "opentelemetry-sdk",
            "opentelemetry-exporter-otlp-proto-http",
        ):
            with self.subTest(dependency=dep):
                self.assertIn(dep, declared)

    def test_uv_lock_pins_and_hashes_every_package(self) -> None:
        import tomllib
        
        lock_content = (SCRIPT_DIR / "uv.lock").read_bytes()
        lock = tomllib.loads(lock_content.decode("utf-8"))
        
        # Verify lock file structure
        self.assertIn("package", lock)
        packages = lock["package"]
        self.assertIsInstance(packages, list)
        self.assertGreater(len(packages), 3, "Lock should contain multiple packages")
        
        # Verify each registry package has version and hashes
        registry_packages = [
            pkg for pkg in packages 
            if pkg.get("source", {}).get("registry") is not None
        ]
        self.assertGreater(len(registry_packages), 0, "Should have registry packages")
        
        for pkg in registry_packages:
            name = pkg.get("name")
            with self.subTest(package=name):
                # Each package must have a name and version
                self.assertIsNotNone(name)
                self.assertIn("version", pkg)
                
                # Every artifact (sdist and each wheel) must carry a SHA256 digest.
                artifacts = list(pkg.get("wheels", []))
                if "sdist" in pkg:
                    artifacts.append(pkg["sdist"])
                self.assertTrue(artifacts, f"Package {name} must have at least one artifact")
                for artifact in artifacts:
                    self.assertRegex(
                        artifact.get("hash", ""),
                        r"^sha256:[0-9a-f]{64}$",
                        f"{name} artifact {artifact.get('url')} must have a SHA256 hash",
                    )

        # Verify telemetry packages are present in lock
        package_names = {pkg["name"] for pkg in packages}
        telemetry_packages = ["opentelemetry-api", "opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-http"]
        for package in telemetry_packages:
            with self.subTest(telemetry_package=package):
                self.assertIn(package, package_names)

    def test_uv_lock_has_hash_verification(self) -> None:
        # Verify uv.lock format includes hash verification
        lock_text = (SCRIPT_DIR / "uv.lock").read_text(encoding="utf-8")
        self.assertIn("sha256", lock_text)
        # Basic sanity check that multiple packages have hashes
        hash_count = lock_text.count("sha256")
        self.assertGreater(hash_count, 10, "uv.lock should contain hashes for all dependencies")


if __name__ == "__main__":
    unittest.main()
