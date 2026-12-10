import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


WORKFLOW = Path(__file__).resolve().parents[2] / "workflows" / "workflow-failure-issue.yml"


class WorkflowFailureIssueTest(unittest.TestCase):
    def run_notification(self, *, triggering=False, success=False, issue="", event_name="workflow_run",
                         event=None, gh_status=0):
        if event is None:
            event = {
                "action": "completed",
                "workflow_run": {
                    "name": "Build pull request", "run_number": 123, "id": 456,
                    "status": "completed",
                },
            }
        script = textwrap.dedent(WORKFLOW.read_text(encoding="utf-8").split("        run: |\n")[1])
        mock = """
gh() {
  printf '%s\\0' "---" "$@" >> "$MOCK_CALLS"
  if [[ "$MOCK_GH_STATUS" != "0" ]]; then
    return "$MOCK_GH_STATUS"
  fi
  if [[ "$1 $2" == "issue list" ]]; then
    printf '%s' "$MOCK_ISSUE"
  fi
}
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            event_path = root / "event.json"
            event_path.write_text(json.dumps(event), encoding="utf-8")
            calls_path = root / "calls"
            env = {
                **os.environ,
                "GITHUB_WORKFLOW": "Rerun failed CI",
                "GITHUB_RUN_NUMBER": "789",
                "GITHUB_RUN_ID": "987",
                "GITHUB_REPOSITORY": "open-telemetry/example",
                "GITHUB_EVENT_NAME": event_name,
                "GITHUB_EVENT_PATH": event_path.as_posix(),
                "USE_TRIGGERING_RUN": str(triggering).lower(),
                "INPUT_SUCCESS": str(success).lower(),
                "MOCK_CALLS": calls_path.as_posix(),
                "MOCK_ISSUE": issue,
                "MOCK_GH_STATUS": str(gh_status),
            }
            result = subprocess.run(
                [shutil.which("bash") or "bash", "-c", mock + script],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            calls = []
            if calls_path.exists():
                for arg in calls_path.read_text(encoding="utf-8").split("\0")[:-1]:
                    if arg == "---":
                        calls.append([])
                    else:
                        calls[-1].append(arg)
            return result, calls

    def test_default_tracks_the_calling_workflow_without_requiring_workflow_run(self):
        result, calls = self.run_notification(event_name="schedule", event={})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("in:title Workflow failed: Rerun failed CI", calls[0])
        self.assertEqual(calls[1], [
            "issue", "create", "--title", "Workflow failed: Rerun failed CI (#789)",
            "--body", "See [Rerun failed CI #789](https://github.com/open-telemetry/example/actions/runs/987).",
        ])

    def test_triggering_run_opens_comments_and_closes_the_watched_workflow_issue(self):
        for success, issue, action in [(False, "", "create"), (False, "12", "comment"),
                                       (True, "12", "close"), (True, "", None)]:
            with self.subTest(success=success, issue=issue):
                result, calls = self.run_notification(triggering=True, success=success, issue=issue)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("in:title Workflow failed: Build pull request", calls[0])
                if action is None:
                    self.assertEqual(len(calls), 1)
                else:
                    self.assertEqual(calls[1][:2], ["issue", action])
                    if action == "create":
                        self.assertIn("Workflow failed: Build pull request (#123)", calls[1])
                    if action != "close":
                        self.assertIn(
                            "See [Build pull request #123](https://github.com/open-telemetry/example/actions/runs/456).",
                            calls[1],
                        )

    def test_default_success_closes_the_calling_workflow_issue(self):
        result, calls = self.run_notification(
            success=True, issue="12", event_name="schedule", event={},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("in:title Workflow failed: Rerun failed CI", calls[0])
        self.assertEqual(calls[1], ["issue", "close", "12"])

    def test_triggering_mode_rejects_other_events_and_incomplete_run_data_before_gh(self):
        run = {"name": "CI", "run_number": 123, "id": 456, "status": "completed"}
        cases = [
            ("push", {"action": "completed", "workflow_run": run}),
            ("workflow_run", {}),
            ("workflow_run", {"action": "requested", "workflow_run": run}),
            *[("workflow_run", {"action": "completed", "workflow_run": {**run, key: value}})
              for key, value in [
                  ("status", "in_progress"), ("name", ""), ("id", None),
                  ("run_number", "123"), ("id", -1), ("run_number", 1.5),
              ]],
        ]
        for event_name, event in cases:
            with self.subTest(event_name=event_name, event=event):
                result, calls = self.run_notification(
                    triggering=True, event_name=event_name, event=event,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::use-triggering-run requires", result.stdout)
                self.assertEqual(calls, [])

    def test_workflow_name_is_data_not_shell_code(self):
        name = 'CI $(exit 91) `exit 92` "; exit 93; #'
        result, calls = self.run_notification(triggering=True, event={
            "action": "completed", "workflow_run": {
                "name": name, "run_number": 123, "id": 456, "status": "completed",
            },
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Workflow failed: {name} (#123)", calls[1])

    def test_github_errors_fail_the_job(self):
        result, calls = self.run_notification(triggering=True, gh_status=7)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
