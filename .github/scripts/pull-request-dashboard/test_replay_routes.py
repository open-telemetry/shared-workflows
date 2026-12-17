from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from classification_test_support import FakeClassificationOperation
from dashboard_test_support import dashboard_facts, stored_dashboard_result
from replay_routes import collect, compare, replay
from pull_request_source import normalize_pull_request_source
from routing_snapshot import build_routing_snapshot
from state import encode_stored_result


def sample(*, checks=()):
    raw = {
        "pr": {
            "number": 7, "state": "OPEN", "headRefOid": "abc",
            "author": {"login": "author"}, "baseRefName": "main",
            "mergeable": "MERGEABLE", "createdAt": "2026-07-01T00:00:00Z",
            "url": "https://github.com/open-telemetry/shared-workflows/pull/7",
        },
        "commits": [{"sha": "abc", "commit": {"committer": {"date": "2026-07-01T01:00:00Z"}}}],
        "checks": list(checks), "issue_comments": [], "review_comments": [],
        "review_threads": [], "reviews": [], "review_requests": [],
        "non_blocking_check_failures": [],
    }
    snapshot = build_routing_snapshot(normalize_pull_request_source(raw))
    recorded = stored_dashboard_result(
        7, "approver", facts=dashboard_facts(
            head_sha="abc", routing_input_fingerprint=snapshot.routing_input_fingerprint,
        ),
    )
    return {
        "number": 7, "config": {"name": "shared-workflows"},
        "recorded": encode_stored_result(recorded), "handed_off": False,
        "captured_at": "2026-07-02T00:00:00+00:00", "reviewers": ["reviewer"],
        "source": raw,
    }


class RouteReplayTest(unittest.IsolatedAsyncioTestCase):
    async def test_collected_payload_round_trips_through_routing(self):
        case = sample()
        state = {"prs": {"7": case["recorded"]}, "reviewer_handoffs": [7]}

        def fetch(*args):
            import pull_request_source
            return pull_request_source.normalize_pull_request_source(case["source"], number=7)

        with (
            patch("replay_routes.run_gh_json", return_value=state),
            patch("replay_routes.load_reviewer_set", return_value={"reviewer"}),
            patch("pull_request_source.fetch_pull_request_source", side_effect=fetch),
        ):
            row, = collect("shared-workflows")
        self.assertTrue(row["handed_off"])
        self.assertEqual(case["source"], row["source"])
        result = await compare(json.loads(json.dumps(row)), FakeClassificationOperation(), "test")
        self.assertEqual("unchanged", result)

    async def test_failing_required_check_changes_the_route_to_author(self):
        case = sample(checks=[{"name": "CI", "state": "FAILURE", "bucket": "fail"}])
        self.assertEqual("author", await compare(case, FakeClassificationOperation(), "test"))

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
        output = StringIO()
        with TemporaryDirectory() as tmp, redirect_stdout(output):
            path = Path(tmp) / "routes.jsonl"
            path.write_text("\n".join(map(json.dumps, cases)), encoding="utf-8")
            await replay(path, "test")
        lines = output.getvalue().splitlines()
        self.assertIn("approver -> author", lines[0])
        self.assertEqual(
            {"compared": 2, "unchanged": 1, "changed": 1, "incomplete": 1},
            json.loads(lines[-1]),
        )
