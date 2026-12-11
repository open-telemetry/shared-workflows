import io
import unittest
from unittest.mock import Mock, patch

from monitor_queue import (
    MAX_ISSUE_IDS, dead_letter_id, dead_letter_updates, managed_issues, previous_reads,
    reconcile, validate_stats,
)

RUN = "https://github.com/open-telemetry/shared-workflows/actions/runs/99"


def record(pr=1, request_id="request"):
    return {
        "deadKey": f"example#pr:{pr}@1",
        "requestId": request_id,
        "failedAt": "2026-12-10T12:00:00Z",
    }


def stats(*records):
    return {
        "queued": 0, "inflight": 0, "deadLetters": len(records), "deadLetterRecords": list(records),
        "executionMode": "owned", "oldestRunnableAt": None, "longFailures": [],
        "dispatcher": {"phase": "idle"},
    }


class MonitorQueueTest(unittest.TestCase):
    def test_incomplete_bridge_response_cannot_be_a_successful_read(self):
        response = stats(record())
        validate_stats(response)
        response["deadLetterRecords"] = []
        with self.assertRaisesRegex(ValueError, "record for each retained dead letter"):
            validate_stats(response)

    def test_history_uses_read_steps_not_failed_runs_and_skips_unattempted_reads(self):
        github = Mock()
        runs = {"workflow_runs": [
            {"id": 99, "run_number": 9}, {"id": 80, "run_number": 8, "conclusion": "failure"},
            {"id": 70, "run_number": 7}, {"id": 60, "run_number": 6},
        ]}

        def job(live, maintenance):
            return {"jobs": [{"steps": [
                {"name": "Read live queue stats", "conclusion": live},
                {"name": "Read maintenance queue stats", "conclusion": maintenance},
                {"name": "Reconcile dashboard alerts", "conclusion": "failure"},
            ]}]}

        github.request.side_effect = [
            runs, job("skipped", "failure"), job("success", "failure"), job("failure", "failure"),
        ]
        self.assertEqual(previous_reads(github, 9, {"live", "maintenance"}), {
            "live": ["success"], "maintenance": ["failure", "failure"],
        })
        self.assertEqual(github.request.call_count, 3)

    def test_dead_letters_append_to_open_incident_without_repeating_closed_ids(self):
        old, closed, new = record(1), record(2), record(2, request_id="new")
        previous = [
            ({"number": 10, "state": "open"}, [dead_letter_id(old)]),
            ({"number": 5, "state": "closed"}, [dead_letter_id(closed)]),
        ]
        [(number, body)] = dead_letter_updates("live", [old, closed, new], previous, RUN)
        self.assertEqual(number, 10)
        self.assertIn(dead_letter_id(old), body)
        self.assertIn(dead_letter_id(new), body)
        self.assertNotIn(dead_letter_id(closed), body)
        issues = managed_issues(iter([{
            "number": 10, "state": "closed", "body": body, "user": {"login": "github-actions[bot]"},
        }]))
        self.assertEqual(list(dead_letter_updates(
            "live", [old, closed, new], [*previous, (issues[0][0], issues[0][3])], RUN,
        )), [])

    def test_evicted_dead_letter_leaves_open_issue_unchanged(self):
        evicted, retained, new = record(1), record(2), record(3)
        existing = [({"number": 10, "state": "open"}, [
            dead_letter_id(evicted), dead_letter_id(retained),
        ])]
        [(number, body)] = dead_letter_updates("live", [retained, new], existing, RUN)
        self.assertIsNone(number)
        self.assertIn("`example#pr:3@1`", body)
        self.assertNotIn(dead_letter_id(retained), body)

    def test_burst_is_split_and_lists_every_reported_dead_letter(self):
        records = [
            {**record(), "deadKey": f"{'r' * 100}#head:{pr:040x}@1"}
            for pr in range(1, MAX_ISSUE_IDS + 1)
        ]
        keys_by_id = {dead_letter_id(item): item["deadKey"] for item in records}
        updates = list(dead_letter_updates("live", records, [], RUN))
        self.assertGreater(len(updates), 1)
        marked = set()
        for number, body in updates:
            self.assertIsNone(number)
            self.assertLessEqual(len(body), 65_536)
            [(_, _, _, ids)] = managed_issues(iter([{
                "number": 1, "body": body, "user": {"login": "github-actions[bot]"},
            }]))
            self.assertTrue(marked.isdisjoint(ids))
            for key in ids:
                self.assertIn(f"`{keys_by_id[key]}` at 2026-12-10T12:00:00+00:00", body)
            marked.update(ids)
        self.assertEqual(marked, set(keys_by_id))

    def test_full_open_issue_keeps_its_entries_and_spills_to_a_new_issue(self):
        old, new = record(1), record(2)
        [(_, existing_body)] = dead_letter_updates("live", [old], [], RUN)
        existing = [({"number": 10, "state": "open"}, [dead_letter_id(old)])]
        with patch("monitor_queue.ISSUE_BODY_MAX_CHARS", len(existing_body)):
            [(number, body)] = dead_letter_updates("live", [old, new], existing, RUN)
        self.assertIsNone(number)
        self.assertIn("`example#pr:2@1`", body)
        self.assertNotIn(dead_letter_id(old), body)

    @patch("monitor_queue.previous_reads", return_value={"maintenance": ["failure", "failure"]})
    def test_failed_probe_can_alert_alongside_other_lane_and_dry_run_never_writes(self, _history):
        github = Mock()
        github.alert_issues.return_value = iter([])
        reads = {"live": "success", "maintenance": "failure"}
        summaries = io.StringIO()
        reconcile(github, {"live": stats(record())}, reads, 9, RUN, True, summaries)
        github.request.assert_not_called()
        self.assertIn("Open issue: Dashboard live queue dead letters", summaries.getvalue())
        self.assertIn("Open issue: Dashboard monitor can't read maintenance queue stats", summaries.getvalue())

        github.alert_issues.return_value = iter([])
        github.request.return_value = {
            "number": 1, "labels": [{"name": "dashboard-alert"}],
        }
        reconcile(github, {"live": stats(record())}, reads, 9, RUN, False, io.StringIO())
        self.assertEqual(
            [request.args[0] for request in github.request.call_args_list],
            ["/labels/dashboard-alert", "/issues", "/issues"],
        )
        posts = [call.args[2] for call in github.request.call_args_list if call.args[:2] == ("/issues", "POST")]
        for post in posts:
            self.assertNotIn("assignees", post)
        self.assertIn("This does not establish that the dashboard is down", posts[1]["body"])

    @patch("monitor_queue.previous_reads", side_effect=TimeoutError("Actions history timed out"))
    def test_dead_letters_are_reported_when_read_history_is_unavailable(self, _history):
        github = Mock()
        github.alert_issues.return_value = iter([])
        github.request.return_value = {"number": 1, "labels": [{"name": "dashboard-alert"}]}

        with self.assertRaisesRegex(TimeoutError, "Actions history timed out"):
            reconcile(
                github, {"live": stats(record())}, {"live": "success", "maintenance": "failure"},
                9, RUN, False, io.StringIO(),
            )

        [post] = [call.args[2] for call in github.request.call_args_list if call.args[:2] == ("/issues", "POST")]
        self.assertIn("`example#pr:1@1`", post["body"])

    @patch("monitor_queue.previous_reads", return_value={"live": ["success"]})
    def test_read_incident_closes_after_recovery(self, _history):
        github = Mock()
        github.alert_issues.return_value = iter([{
            "number": 3, "state": "open", "body": "<!-- dashboard-alert:v1 live read -->",
            "user": {"login": "github-actions[bot]"},
        }])
        reconcile(github, {"live": stats()}, {"live": "success"}, 9, RUN, False, io.StringIO())
        github.request.assert_called_once_with("/issues/3", "PATCH", {"state": "closed"})
