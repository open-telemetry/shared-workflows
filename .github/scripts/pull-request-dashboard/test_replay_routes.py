from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from classification_policy import (
    ActionDecision, ClassificationDeferred, ClassificationDiagnostics,
    ClassificationFailure, DiscussionAction, DiscussionIdentity, DiscussionKind,
)
from dashboard_contracts import CopilotReviewCycle
from pre_handoff_review import REVIEW_STATE_FILE
from pull_request_evaluation import evaluate_pull_request
from classification_test_support import FakeClassificationOperation
from dashboard_test_support import dashboard_facts, stored_dashboard_result
from replay_routes import collect, compare, replay
from pull_request_source import normalize_pull_request_source
from routing_snapshot import build_routing_snapshot
from state import (
    COPILOT_REVIEW_DISPATCH_STATE_FILE, COPILOT_REVIEW_FALLBACK_STATE_VERSION,
    PRE_HANDOFF_REVIEW_STATE_VERSION, _encode_copilot_review_cycle, encode_stored_result,
)


def sample(*, checks=(), comments=(), reviews=(), author="author"):
    raw = {
        "pr": {
            "number": 7, "state": "OPEN", "headRefOid": "abc",
            "author": {"login": author}, "baseRefName": "main",
            "mergeable": "MERGEABLE", "createdAt": "2026-07-01T00:00:00Z",
            "url": "https://github.com/open-telemetry/shared-workflows/pull/7",
        },
        "commits": [{"sha": "abc", "commit": {"committer": {"date": "2026-07-01T01:00:00Z"}}}],
        "checks": list(checks), "issue_comments": list(comments), "review_comments": [],
        "review_threads": [], "reviews": list(reviews), "review_requests": [],
        "non_blocking_check_failures": [],
    }
    snapshot = build_routing_snapshot(normalize_pull_request_source(raw))
    recorded = stored_dashboard_result(
        7, "approver", facts=dashboard_facts(
            author=author, head_sha="abc", routing_input_fingerprint=snapshot.routing_input_fingerprint,
        ),
    )
    return {
        "number": 7, "config": {"name": "shared-workflows"},
        "recorded": encode_stored_result(recorded), "handed_off": False,
        "captured_at": "2026-07-02T00:00:00+00:00", "reviewers": ["reviewer"],
        "source": raw, "review_cycle": None, "dispatches": {},
    }


class RouteReplayTest(unittest.IsolatedAsyncioTestCase):
    async def test_collected_payload_round_trips_through_routing(self):
        case = sample()
        state = {"prs": {"7": case["recorded"]}, "reviewer_handoffs": [7]}

        started = "2026-07-01T02:00:00Z"
        cycle = CopilotReviewCycle(
            head_sha="abc", phase="accepted", request_count=1,
            dispatch_id="request", started_at=started, sent_at=started,
        )
        files = [
            {"name": COPILOT_REVIEW_DISPATCH_STATE_FILE, "sha": "cycle"},
            {"name": REVIEW_STATE_FILE, "sha": "dispatch"},
        ]
        journal = {
            "version": COPILOT_REVIEW_FALLBACK_STATE_VERSION,
            "prs": {"7": _encode_copilot_review_cycle(cycle)},
        }
        receipts = {
            "version": PRE_HANDOFF_REVIEW_STATE_VERSION,
            "dispatches": {"7:auto": started, "7:12": started, "70:13": started},
        }

        def fetch(*args):
            import pull_request_source
            return pull_request_source.normalize_pull_request_source(case["source"], number=7)

        with (
            patch("replay_routes.run_gh_json", side_effect=[state, files, journal, receipts]),
            patch("replay_routes.load_reviewer_set", return_value={"reviewer"}),
            patch("pull_request_source.fetch_pull_request_source", side_effect=fetch),
        ):
            row, = collect("shared-workflows")
        self.assertTrue(row["handed_off"])
        self.assertEqual(case["source"], row["source"])
        row["captured_at"] = "2026-07-01T03:00:00Z"
        with patch("replay_routes.evaluate_pull_request", wraps=evaluate_pull_request) as evaluate:
            result = await compare(json.loads(json.dumps(row)), FakeClassificationOperation(), "test")
        settings, inputs, _ = evaluate.await_args.args
        self.assertEqual(cycle, settings.copilot_review_cycle)
        self.assertEqual(started, inputs.automatic_review_started_at)
        self.assertEqual({"auto", "12"}, inputs.dispatched_review_commands)
        self.assertEqual("unchanged", result)

    async def test_failing_required_check_changes_the_route_to_author(self):
        case = sample(checks=[{"name": "CI", "state": "FAILURE", "bucket": "fail"}])
        self.assertEqual("author", await compare(case, FakeClassificationOperation(), "test"))

    async def test_new_human_assignee_changes_effective_author(self):
        case = sample(author="Copilot", checks=[{"name": "CI", "state": "FAILURE", "bucket": "fail"}])
        case["source"]["pr"]["assignees"] = [{"login": "alice"}]
        snapshot = build_routing_snapshot(normalize_pull_request_source(case["source"]))
        self.assertEqual(
            case["recorded"]["facts"]["routing_input_fingerprint"],
            snapshot.routing_input_fingerprint,
        )
        self.assertEqual("changed_inputs", await compare(case, FakeClassificationOperation(), "test"))

    async def test_pending_ci_hold_crosses_deadline(self):
        case = sample(checks=[{"name": "CI", "state": "PENDING", "bucket": "pending"}])
        case["recorded"]["route"] = "author"
        facts = case["recorded"]["facts"]
        facts.update(route_held_since="2026-07-01T02:00:00Z", route_held_for_gates=True)
        case["captured_at"] = "2026-07-01T05:59:59Z"
        self.assertEqual("unchanged", await compare(case, FakeClassificationOperation(), "test"))
        case["captured_at"] = "2026-07-01T06:00:00Z"
        self.assertEqual("timer_elapsed", await compare(case, FakeClassificationOperation(), "test"))
        facts.update(route_hold_expired=True, route_held_for_gates=False)
        case["recorded"]["route"] = "approver"
        self.assertEqual("unchanged", await compare(case, FakeClassificationOperation(), "test"))

    async def test_pre_handoff_review_hold_expires(self):
        case = sample()
        case["config"]["pre_handoff_review_branches"] = ["main"]
        case["recorded"]["route"] = "author"
        case["recorded"]["facts"].update(
            pre_handoff_review_since="2026-07-01T02:00:00Z", pre_handoff_review_pending=True,
        )
        self.assertEqual("timer_elapsed", await compare(case, FakeClassificationOperation(), "test"))

    async def test_in_flight_review_times_out(self):
        case = sample()
        started = "2026-07-01T02:00:00Z"
        case["review_cycle"] = _encode_copilot_review_cycle(CopilotReviewCycle(
            head_sha="abc", phase="accepted", request_count=1,
            dispatch_id="request", started_at=started, sent_at=started,
        ))
        self.assertEqual("timer_elapsed", await compare(case, FakeClassificationOperation(), "test"))

    async def test_missing_and_changed_inputs_are_not_route_differences(self):
        for key, value, expected in (
            ("commits", [], "incomplete"),
            ("checks", None, "incomplete"),
            ("checks", [{"name": "CI", "bucket": "fail"}], "changed_inputs"),
            ("commits", [{"sha": "old"}], "changed_inputs"),
        ):
            with self.subTest(key=key, value=value):
                case = sample()
                case["source"][key] = value
                self.assertEqual(expected, await compare(case, FakeClassificationOperation(), "test"))

    async def test_report_counts_only_comparable_routes(self):
        cases = [sample(), sample(checks=[{"name": "CI", "bucket": "fail", "state": "FAILURE"}]), sample()]
        cases[-1]["source"]["commits"] = []
        expired = sample()
        expired["recorded"]["facts"]["pre_handoff_review_pending"] = True
        expired["dispatches"]["auto"] = "2026-07-01T02:00:00Z"
        cases.append(expired)
        output = StringIO()
        with TemporaryDirectory() as tmp, redirect_stdout(output):
            path = Path(tmp) / "routes.jsonl"
            path.write_text("\n".join(map(json.dumps, cases)), encoding="utf-8")
            await replay(path, "test")
        lines = output.getvalue().splitlines()
        self.assertIn("approver -> author", lines[0])
        self.assertEqual(
            {"compared": 2, "unchanged": 1, "changed": 1, "incomplete": 1, "timer_elapsed": 1},
            json.loads(lines[-1]),
        )

    async def test_older_captures_without_delivery_inputs_are_incomplete(self):
        for key in ("review_cycle", "dispatches"):
            case = sample()
            del case[key]
            self.assertEqual("incomplete", await compare(case, FakeClassificationOperation(), "test"))

    async def test_unsuccessful_handoff_feedback_is_not_comparable(self):
        case = sample(
            comments=[{
                "id": 102, "user": {"login": "author"}, "body": "/dashboard route:reviewers",
                "created_at": "2026-07-01T02:00:00Z",
            }],
            reviews=[{
                "id": 501, "user": {"login": "reviewer"}, "state": "COMMENTED",
                "body": "Please update this.", "submitted_at": "2026-07-01T03:00:00Z",
            }],
        )
        identity = DiscussionIdentity("pr-review-501", DiscussionKind.TOP_LEVEL_FEEDBACK)
        decision = ActionDecision(DiscussionAction.AUTHOR, "Please update this.")
        for outcome in (
            ClassificationFailure(identity, decision, ClassificationDiagnostics(error="model failed")),
            ClassificationDeferred(identity, decision),
        ):
            with self.subTest(outcome=outcome):
                service = FakeClassificationOperation(reviewer_feedback_result=(outcome,))
                result = await compare(case, service, "test")
                self.assertEqual(1, len(service.reviewer_feedback_requests))
                self.assertEqual("failed", result)
