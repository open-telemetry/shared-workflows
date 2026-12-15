from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from author_nudge import plan_nudge
from dashboard_contracts import DashboardRoute, DashboardState
from dashboard_status import DASHBOARD_APP_SLUG, stale_close_marker
from dashboard_test_support import dashboard_facts, dashboard_state, stored_dashboard_result
from pull_request_evaluation import _assign_author_nudge_episode
from pull_request_source import normalize_pull_request_source
from routing_snapshot import build_routing_snapshot
import stale_pull_request as stale
import stale_close
from stale_policy import stale_policy_environment
import state
from utils import format_ts


NOW = datetime(2026, 7, 1, tzinfo=timezone.utc)
POLICY = {"warn_after_days": 21, "close_after_days": 7}


class StalePullRequestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.directory)
        self.enterContext(patch.object(state, "_state_dir", self.root))
        self.enterContext(patch.object(state, "_using_delivery_state", False))
        self.enterContext(patch.dict(os.environ, {
            "AUTHOR_STALE_JSON": "null",
            "REVIEWER_STALE_JSON": json.dumps(POLICY),
            "DRAFT_STALE_JSON": json.dumps(POLICY),
        }))
        self.now = NOW
        self.pr = {
            "state": "open", "draft": False, "head": {"sha": "head"},
            "labels": [], "updated_at": "2026-06-01T00:00:00Z",
            "user": {"login": "alice", "type": "User"},
        }
        self.route = "approver"
        self.nudge_id = "author-episode"
        self.nudges = {"1": {
            "episode_id": self.nudge_id, "nudged_at": "2026-06-01T00:00:00Z",
        }}
        self.reminder = {"id": 100, "created_at": "2026-06-01T00:00:00Z"}
        self.comments = []
        self.events = []
        self.commands = []
        self.fail_post_response = False
        self.fail_close = False
        self.fail_close_response = False
        self.fail_confirmation = False
        self.snapshot_override = None
        self.final_activity = None
        self.skew_activity = None
        self.enterContext(patch.object(stale, "gh_api", side_effect=self.api))
        self.enterContext(patch.object(stale, "gh_graphql", side_effect=self.activity_query))
        self.enterContext(patch.object(stale_close, "gh_api", side_effect=self.api))
        self.run_gh_json = self.enterContext(
            patch.object(stale_close, "run_gh_json", side_effect=self.write),
        )
        self.fetch_snapshot = self.enterContext(
            patch.object(stale_close, "fetch_routing_snapshot", side_effect=self.snapshot),
        )
        self.enterContext(patch.object(stale, "load_dashboard_state_cache", side_effect=self.dashboard))
        self.enterContext(patch.object(stale, "load_author_nudges", side_effect=lambda: self.nudges))
        self.enterContext(patch.object(stale, "existing_nudge_comment", side_effect=lambda *_: self.reminder))

    def dashboard(self):
        if self.route is None:
            return DashboardState(draft_pr_numbers=frozenset({1}) if self.pr["draft"] else frozenset())
        return dashboard_state(stored_dashboard_result(
            route=self.route,
            facts=dashboard_facts(
                head_sha="head", routing_input_fingerprint="fingerprint",
                author_nudge_episode_id=self.nudge_id,
            ),
        ))

    def snapshot(self, *_):
        if self.snapshot_override is not None:
            return self.snapshot_override
        return replace(build_routing_snapshot(normalize_pull_request_source({
            "pr": {"state": self.pr["state"], "isDraft": self.pr["draft"], "headRefOid": "head"},
            "checks": [],
        })), routing_input_fingerprint="fingerprint")

    def api(self, path, **_):
        if "/pulls/" in path:
            pr = deepcopy(self.pr)
            if self.final_activity and any("state=closed" not in cmd and "close-pending:" in cmd[-1] for cmd in self.commands):
                pr["updated_at"] = self.final_activity
            return pr
        if "/comments" in path:
            return deepcopy(self.comments)
        if "/events" in path:
            return deepcopy(self.events)
        raise AssertionError(f"unexpected API read: {path}")

    def activity_query(self, *_args, **_kwargs):
        return {"data": {"repository": {"pullRequest": deepcopy(self.skew_activity)}}}

    def skew_warning_update(self):
        warning = self.comments[-1]
        self.pr["updated_at"] = format_ts(self.now + timedelta(seconds=1))
        self.skew_activity = {
            "updatedAt": self.pr["updated_at"],
            "lastEditedAt": None,
            "timelineItems": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [{
                    "fullDatabaseId": str(warning["id"]),
                    "createdAt": warning["created_at"],
                    "updatedAt": warning["created_at"],
                }],
            },
        }

    def write(self, command, **_):
        self.commands.append(command)
        if command[3] == "POST":
            comment = {
                "id": max((comment["id"] for comment in self.comments), default=0) + 1,
                "created_at": format_ts(self.now),
                "body": command[-1].removeprefix("body="),
                "performed_via_github_app": {"slug": DASHBOARD_APP_SLUG},
            }
            self.comments.append(comment)
            self.pr["updated_at"] = comment["created_at"]
            if self.fail_post_response:
                self.fail_post_response = False
                raise RuntimeError("lost comment response")
            return deepcopy(comment)
        if "state=closed" in command:
            if self.fail_close:
                raise RuntimeError("close failed")
            self.pr["state"] = "closed"
            self.pr["updated_at"] = format_ts(self.now)
            self.events.append({"event": "closed", "created_at": format_ts(self.now)})
            if self.fail_close_response:
                self.fail_close_response = False
                raise RuntimeError("lost close response")
            return deepcopy(self.pr)
        if self.fail_confirmation:
            raise RuntimeError("confirmation failed")
        comment = next(c for c in self.comments if str(c["id"]) == command[4].split("/")[-1])
        comment["body"] = command[-1].removeprefix("body=")
        return deepcopy(comment)

    def deliver(self, *, excluded=None, pulls=None, retry=None):
        return stale.deliver_stale_pull_requests(
            "open-telemetry/example", self.now,
            [{"number": 1}] if pulls is None else pulls, excluded or set(), retry,
        )

    def entry(self):
        return json.loads(stale.stale_policy_state_path().read_text(encoding="utf-8"))["prs"]["1"]

    def advance(self, days=0, seconds=0):
        self.now += timedelta(days=days, seconds=seconds)

    def test_policies_are_disabled_by_default(self) -> None:
        for value in ("null", "{}"):
            with self.subTest(value=value), patch.dict(os.environ, {
                f"{mode}_STALE_JSON": value for mode in ("AUTHOR", "REVIEWER", "DRAFT")
            }):
                self.assertEqual([], self.deliver())
        self.assertEqual([], self.commands)
        self.assertFalse(stale.stale_policy_state_path().exists())

    def test_empty_policy_does_not_close_a_previously_warned_pr(self) -> None:
        for draft in (False, True):
            with self.subTest(draft=draft):
                self.reset_episode()
                self.pr["draft"] = draft
                self.assertEqual([], self.deliver())
                self.advance(days=7)
                self.fetch_snapshot.reset_mock()
                with patch.dict(os.environ, stale_policy_environment({
                    "reviewer_stale": {}, "draft_stale": {},
                })):
                    self.assertEqual([], self.deliver())

                self.fetch_snapshot.assert_not_called()
                self.assertEqual("open", self.pr["state"])
                self.assertEqual(1, len(self.comments))
                self.assertFalse(any("state=closed" in cmd for cmd in self.commands))

    def test_warns_at_exact_threshold_and_does_not_close_without_warning(self) -> None:
        self.pr["updated_at"] = format_ts(NOW - timedelta(days=21) + timedelta(seconds=1))
        self.assertEqual([], self.deliver())
        self.assertEqual([], self.commands)
        self.advance(seconds=1)
        self.assertEqual([], self.deliver())
        self.assertEqual(1, len(self.comments))
        self.assertEqual("open", self.pr["state"])
        self.assertIn("21 days and will close in 7 days", self.comments[0]["body"])

    def test_routing_reads_wait_until_warning_or_close_is_due(self) -> None:
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            for draft, route in ((False, "author"), (False, "approver"), (True, None)):
                with self.subTest(draft=draft, route=route):
                    self.reset_episode()
                    self.snapshot_override = None
                    self.fetch_snapshot.reset_mock()
                    self.pr["draft"], self.route = draft, route
                    self.pr["updated_at"] = format_ts(
                        self.now - timedelta(days=21) + timedelta(seconds=1),
                    )

                    self.assertEqual([], self.deliver())
                    self.fetch_snapshot.assert_not_called()
                    self.assertEqual([], self.commands)

                    self.advance(seconds=1)
                    self.assertEqual([], self.deliver())
                    self.fetch_snapshot.assert_called()
                    self.assertEqual(1, len(self.comments))
                    self.fetch_snapshot.reset_mock()

                    self.advance(days=7, seconds=-1)
                    self.assertEqual([], self.deliver())
                    self.fetch_snapshot.assert_not_called()
                    self.assertEqual("open", self.pr["state"])

                    self.snapshot_override = replace(self.snapshot(), head_sha="new-head")
                    self.advance(seconds=1)
                    self.assertEqual([], self.deliver())
                    self.fetch_snapshot.assert_called()
                    self.assertEqual("open", self.pr["state"])
                    self.assertNotIn("warned_at", self.entry())

    def test_own_warning_does_not_restart_inactivity_and_close_waits_seven_days(self) -> None:
        self.assertEqual([], self.deliver())
        episode = self.entry()["episode_id"]
        self.advance(days=7, seconds=-1)
        self.assertEqual([], self.deliver())
        self.assertEqual("open", self.pr["state"])
        self.assertEqual(episode, self.entry()["episode_id"])
        self.advance(seconds=1)
        self.assertEqual([], self.deliver())
        self.assertEqual("closed", self.pr["state"])
        self.assertEqual(2, len(self.comments))
        self.assertIn(stale_close_marker(episode), self.comments[-1]["body"])

    def test_warning_survives_github_recording_pr_update_one_second_later(self) -> None:
        for state_on_disk in ("saved", "lost_response", "missing"):
            with self.subTest(state_on_disk=state_on_disk):
                self.reset_episode()
                self.pr["draft"], self.route = True, None
                self.fail_post_response = state_on_disk == "lost_response"
                if self.fail_post_response:
                    self.assertIn("lost comment response", self.deliver()[0])
                else:
                    self.assertEqual([], self.deliver())
                if state_on_disk == "missing":
                    stale.stale_policy_state_path().unlink()
                self.skew_warning_update()
                episode = stale.warning_context(self.comments[0])["episode_id"]

                self.advance(days=7, seconds=-1)
                self.assertEqual([], self.deliver())
                self.assertEqual("open", self.pr["state"])
                self.assertEqual(episode, self.entry()["episode_id"])
                self.assertEqual(self.comments[0]["created_at"], self.entry()["warned_at"])

                self.advance(seconds=1)
                self.assertEqual([], self.deliver())
                self.assertEqual("closed", self.pr["state"])
                self.assertEqual(2, len(self.comments))
                self.assertIn(stale_close_marker(episode), self.comments[-1]["body"])

    def test_activity_near_a_warning_still_restarts_inactivity(self) -> None:
        for activity in ("comment", "earlier_comment_edit", "timeline_event", "body_edit", "later_update"):
            with self.subTest(activity=activity):
                self.reset_episode()
                self.pr["draft"], self.route = True, None
                self.assertEqual([], self.deliver())
                episode = self.entry()["episode_id"]
                self.skew_warning_update()
                if activity == "comment":
                    self.comments.append({"id": 2, "created_at": self.pr["updated_at"]})
                elif activity == "earlier_comment_edit":
                    self.comments.append({
                        "id": 2, "created_at": "2026-06-01T00:00:00Z",
                        "updated_at": self.pr["updated_at"],
                    })
                elif activity == "timeline_event":
                    self.skew_activity["timelineItems"]["nodes"].append({"__typename": "LabeledEvent"})
                elif activity == "body_edit":
                    self.skew_activity["lastEditedAt"] = self.pr["updated_at"]
                else:
                    self.pr["updated_at"] = format_ts(self.now + timedelta(seconds=2))

                self.advance(days=7)
                self.assertEqual([], self.deliver())
                self.assertEqual("open", self.pr["state"])
                self.assertNotEqual(episode, self.entry()["episode_id"])
                self.assertNotIn("warned_at", self.entry())

    def test_fresh_activity_invalidates_warning_and_restarts_twenty_one_days(self) -> None:
        self.deliver()
        original_episode = self.entry()["episode_id"]
        self.advance(days=6)
        self.pr["updated_at"] = format_ts(self.now)
        self.fetch_snapshot.reset_mock()
        self.deliver()
        self.fetch_snapshot.assert_not_called()
        self.assertNotEqual(original_episode, self.entry()["episode_id"])
        self.advance(days=21, seconds=-1)
        self.deliver()
        self.assertEqual(1, len(self.comments))
        self.advance(seconds=1)
        self.deliver()
        self.assertEqual(2, len(self.comments))
        self.assertEqual("open", self.pr["state"])
        self.advance(days=7)
        self.deliver()
        self.assertEqual("closed", self.pr["state"])

    def test_draft_needs_no_routed_result_or_status_comment(self) -> None:
        self.pr["draft"] = True
        self.route = None
        self.assertEqual([], self.deliver())
        self.assertIn("This draft pull request", self.comments[0]["body"])
        self.advance(days=7)
        self.assertEqual([], self.deliver())
        self.assertEqual("closed", self.pr["state"])

    def test_author_warning_waits_for_the_delivered_nudge_then_closes_after_fourteen_days(self) -> None:
        self.route = "author"
        self.reminder["created_at"] = format_ts(self.now)
        with patch.dict(os.environ, stale_policy_environment({
            "author_stale": {"warn_after_days": 7, "close_after_days": 14},
        })):
            self.assertEqual([], self.deliver())
            self.advance(days=7, seconds=-1)
            self.assertEqual([], self.deliver())
            self.assertEqual([], self.comments)
            self.advance(seconds=1)
            self.assertEqual([], self.deliver())
            self.assertIn("still waiting on its author", self.comments[0]["body"])
            self.assertIn("will close in 14 days", self.comments[0]["body"])
            self.advance(days=14, seconds=-1)
            self.assertEqual([], self.deliver())
            self.assertEqual("open", self.pr["state"])
            self.advance(seconds=1)
            self.assertEqual([], self.deliver())
            self.assertEqual("closed", self.pr["state"])
            self.assertEqual(2, len(self.comments))

    def test_author_activity_invalidates_warning_without_restarting_the_friendly_nudge(self) -> None:
        self.route = "author"
        with patch.dict(os.environ, stale_policy_environment({
            "close_stale_after_days": 14,
            "author_stale": {"warn_after_days": 7},
        })):
            self.deliver()
            episode = self.entry()["episode_id"]
            self.advance(days=13)
            self.pr["updated_at"] = format_ts(self.now)
            self.assertEqual([], self.deliver())
            self.assertNotEqual(episode, self.entry()["episode_id"])
            self.assertEqual("2026-06-01T00:00:00Z", self.nudges["1"]["nudged_at"])
            self.advance(days=7, seconds=-1)
            self.deliver()
            self.assertEqual(1, len(self.comments))
            self.advance(seconds=1)
            self.deliver()
            self.assertEqual(2, len(self.comments))
            self.assertEqual("open", self.pr["state"])
            self.advance(days=14)
            self.assertEqual([], self.deliver())
            self.assertEqual("closed", self.pr["state"])

    def test_author_warning_cannot_be_reused_after_a_state_or_reminder_episode_change(self) -> None:
        for draft, route in ((False, "maintainer"), (False, "approver"), (False, None), (True, None)):
            with self.subTest(draft=draft, route=route):
                self.reset_episode()
                self.route = "author"
                with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
                    self.deliver()
                    episode = self.entry()["episode_id"]
                    self.advance(days=7)
                    self.pr["draft"], self.route = draft, route
                    self.deliver()
                    self.pr["draft"], self.route = False, "author"
                    self.advance(days=7)
                    self.assertEqual([], self.deliver())
                    self.assertNotEqual(episode, self.entry()["episode_id"])
                    self.assertEqual("open", self.pr["state"])

        self.reset_episode()
        self.route = "author"
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.deliver()
            episode = self.entry()["episode_id"]
            self.nudge_id = "new-author-episode"
            self.nudges["1"]["episode_id"] = self.nudge_id
            self.advance(days=7)
            self.assertEqual([], self.deliver())
            self.assertNotEqual(episode, self.entry()["episode_id"])
            self.assertEqual("open", self.pr["state"])

    def test_author_policy_requires_a_matching_delivered_reminder(self) -> None:
        for nudge in (
            {}, {"episode_id": "wrong", "nudged_at": "2026-06-01T00:00:00Z"},
            {"episode_id": self.nudge_id, "nudged_at": "invalid"},
            {"episode_id": self.nudge_id, "nudged_at": "2026-06-01T00:00:00Z", "pending_at": "pending"},
        ):
            with self.subTest(nudge=nudge):
                self.nudges = {"1": nudge}
                self.route = "author"
                with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
                    self.assertEqual([], self.deliver())
                    self.assertEqual([], self.commands)

    def test_author_warning_never_uses_an_unconfirmed_reminder_timestamp(self) -> None:
        self.route = "author"
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            for reminder in ({"created_at": "invalid"}, {"created_at": "2026-06-01T00:00:00"}):
                with self.subTest(reminder=reminder):
                    self.reminder = reminder
                    self.assertIn("delivered author reminder timestamp is unavailable", self.deliver()[0])
                    self.assertEqual([], self.commands)

    def test_removed_author_reminder_skips_due_closure_without_delivery_error(self) -> None:
        self.route = "author"
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.assertEqual([], self.deliver())
            self.reminder = None
            self.advance(days=7)
            for _ in range(2):
                self.assertEqual([], self.deliver())
                self.advance(days=1)

        self.assertEqual("open", self.pr["state"])
        self.assertEqual(1, len(self.commands))

    def test_author_warning_recovers_delivery_and_close_failures(self) -> None:
        self.route = "author"
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.fail_post_response = True
            self.assertIn("lost comment response", self.deliver()[0])
            stale.stale_policy_state_path().unlink()
            self.assertEqual([], self.deliver())
            self.assertEqual(1, len(self.comments))
            self.advance(days=7)
            self.fail_close = True
            self.assertIn("close failed", self.deliver()[0])
            self.fail_close = False
            self.advance(seconds=1)
            self.assertEqual([], self.deliver())
            self.assertEqual("closed", self.pr["state"])
            self.assertEqual(2, len(self.comments))

    def test_author_close_starts_a_fresh_reminder_when_reopened_before_refresh(self) -> None:
        self.route = "author"
        previous = self.dashboard().result_for(1)
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.assertEqual([], self.deliver())
            episode = self.entry()["episode_id"]
            self.advance(days=7)
            self.assertEqual([], self.deliver())

        self.assertIn(stale_close_marker(episode), self.comments[-1]["body"])
        self.assertIn(stale_close_marker(self.nudge_id), self.comments[-1]["body"])
        self.assertEqual({"completions": [{
            "episode_id": self.nudge_id,
            "completed_at": format_ts(self.now),
            "kind": "routing_changed",
        }]}, self.nudges["1"])

        self.advance(seconds=1)
        self.pr.update(state="open", updated_at=format_ts(self.now))
        facts = _assign_author_nudge_episode(
            dashboard_facts(), DashboardRoute.AUTHOR, previous, self.comments,
        )
        self.assertNotEqual(self.nudge_id, facts.author_nudge_episode_id)
        result = stored_dashboard_result(route="author", facts=facts)
        due, waiting = plan_nudge(result, self.nudges["1"], self.now)
        self.assertFalse(due)
        self.assertEqual(format_ts(self.now), waiting["waiting_since"])
        self.assertEqual("", waiting["nudged_at"])
        self.assertEqual(facts.author_nudge_episode_id, waiting["episode_id"])
        self.assertFalse(plan_nudge(
            result, waiting, self.now + timedelta(days=2, seconds=-1),
        )[0])
        self.assertTrue(plan_nudge(
            result, waiting, self.now + timedelta(days=2),
        )[0])

    def test_failed_author_close_does_not_retire_the_reminder(self) -> None:
        self.route = "author"
        previous = self.dashboard().result_for(1)
        nudges = deepcopy(self.nudges)
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.deliver()
            self.advance(days=7)
            self.fail_close = True
            self.assertIn("close failed", self.deliver()[0])

        self.assertEqual(nudges, self.nudges)
        self.assertNotIn(stale_close_marker(self.nudge_id), self.comments[-1]["body"])
        facts = _assign_author_nudge_episode(
            dashboard_facts(), DashboardRoute.AUTHOR, previous, self.comments,
        )
        self.assertEqual(self.nudge_id, facts.author_nudge_episode_id)

    def test_author_close_confirmation_and_reminder_cleanup_retry_after_reopen(self) -> None:
        self.route = "author"
        previous = self.dashboard().result_for(1)
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.deliver()
            self.advance(days=7)
            self.fail_confirmation = True
            self.assertIn("confirmation failed", self.deliver()[0])
            self.assertEqual("closed", self.pr["state"])
            path = stale.stale_policy_state_path()
            stored = json.loads(path.read_text(encoding="utf-8"))
            stored["version"] = 3
            stored["prs"]["1"].pop("author_nudge_episode_id")
            path.write_text(json.dumps(stored), encoding="utf-8")
            self.fail_confirmation = False
            self.advance(days=1)
            self.pr.update(state="open", updated_at=format_ts(self.now))
            self.assertEqual([], self.deliver())

        self.assertEqual("open", self.pr["state"])
        self.assertEqual(2, len(self.comments))
        self.assertNotIn("nudged_at", self.nudges["1"])
        self.assertIn(stale_close_marker(self.nudge_id), self.comments[-1]["body"])
        facts = _assign_author_nudge_episode(
            dashboard_facts(), DashboardRoute.AUTHOR, previous, self.comments,
        )
        self.assertNotEqual(self.nudge_id, facts.author_nudge_episode_id)

    def test_author_close_cleanup_preserves_a_newer_reminder_episode(self) -> None:
        self.route = "author"
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.deliver()
            self.advance(days=7)
            self.fail_confirmation = True
            self.assertIn("confirmation failed", self.deliver()[0])
            self.fail_confirmation = False
            old_id = self.nudge_id
            self.nudge_id = "new-author-episode"
            self.advance(days=1)
            waiting = {
                "episode_id": self.nudge_id,
                "waiting_since": format_ts(self.now),
                "nudged_at": "",
            }
            self.nudges["1"] = deepcopy(waiting)
            self.nudges["2"] = {"episode_id": "another-pr", "waiting_since": "2026-07-01T00:00:00Z"}
            self.pr.update(state="open", updated_at=format_ts(self.now))

            self.assertEqual([], self.deliver())

        self.assertEqual("open", self.pr["state"])
        self.assertEqual(waiting, {key: self.nudges["1"][key] for key in waiting})
        self.assertEqual(old_id, self.nudges["1"]["completions"][0]["episode_id"])
        self.assertEqual("another-pr", self.nudges["2"]["episode_id"])
        self.assertIn(stale_close_marker(old_id), self.comments[-1]["body"])
        self.assertNotIn(stale_close_marker(self.nudge_id), self.comments[-1]["body"])

    def test_lost_author_close_response_is_recovered_after_reopen(self) -> None:
        self.route = "author"
        previous = self.dashboard().result_for(1)
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.deliver()
            self.advance(days=7)
            self.fail_close_response = True
            self.assertIn("lost close response", self.deliver()[0])
            self.assertNotIn("closed", self.entry())
            self.assertIn("nudged_at", self.nudges["1"])
            self.advance(days=1)
            self.pr.update(state="open", updated_at=format_ts(self.now))
            self.assertEqual([], self.deliver())

        self.assertEqual("open", self.pr["state"])
        self.assertEqual(1, sum("state=closed" in command for command in self.commands))
        self.assertNotIn("nudged_at", self.nudges["1"])
        facts = _assign_author_nudge_episode(
            dashboard_facts(), DashboardRoute.AUTHOR, previous, self.comments,
        )
        self.assertNotEqual(self.nudge_id, facts.author_nudge_episode_id)

    def test_interrupted_author_close_recovers_without_saved_pending_receipt(self) -> None:
        self.route = "author"
        previous = self.dashboard().result_for(1)
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            self.assertEqual([], self.deliver())
            path = stale.stale_policy_state_path()
            saved = path.read_bytes()
            self.advance(days=7)

            def interrupted_write(command, **_):
                response = self.write(command)
                if "state=closed" in command:
                    raise SystemExit("worker stopped")
                return response

            with patch.object(stale_close, "run_gh_json", side_effect=interrupted_write):
                with self.assertRaises(SystemExit):
                    self.deliver()

            self.assertEqual("closed", self.pr["state"])
            self.assertEqual(saved, path.read_bytes())
            self.assertNotIn("pending_at", self.entry())
            self.advance(seconds=1)
            self.pr.update(state="open", updated_at=format_ts(self.now))
            self.assertEqual([], self.deliver())

        self.assertEqual("open", self.pr["state"])
        self.assertEqual(1, sum("state=closed" in command for command in self.commands))
        self.assertNotIn("nudged_at", self.nudges["1"])
        self.assertIn(stale_close_marker(self.nudge_id), self.comments[-1]["body"])
        facts = _assign_author_nudge_episode(
            dashboard_facts(), DashboardRoute.AUTHOR, previous, self.comments,
        )
        self.assertNotEqual(self.nudge_id, facts.author_nudge_episode_id)
        due, waiting = plan_nudge(
            stored_dashboard_result(route="author", facts=facts), self.nudges["1"], self.now,
        )
        self.assertFalse(due)
        self.assertEqual(format_ts(self.now), waiting["waiting_since"])

    def test_no_policy_for_maintainer_author_or_unknown_evaluation(self) -> None:
        for route in ("maintainer", "author", None):
            with self.subTest(route=route):
                self.route = route
                self.assertEqual([], self.deliver())
                self.assertEqual([], self.commands)

    def test_bot_authors_are_exempt_from_warning_and_closure_in_all_policy_states(self) -> None:
        self.enterContext(patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}))
        for draft, route in ((False, "author"), (False, "approver"), (True, None)):
            with self.subTest(draft=draft, route=route):
                self.reset_episode()
                self.pr["draft"] = draft
                self.route = route
                self.pr["user"] = {"login": "automation", "type": "Bot"}
                self.assertEqual([], self.deliver())
                self.assertEqual([], self.commands)
                self.pr["user"] = {"login": "alice", "type": "User"}
                self.deliver()
                self.pr["user"] = {"login": "automation", "type": "Bot"}
                self.advance(days=7)
                self.assertEqual([], self.deliver())
                self.assertEqual(1, len(self.comments))
                self.assertEqual("open", self.pr["state"])

    def test_machine_user_authors_are_not_implicitly_exempt(self) -> None:
        for draft in (False, True):
            with self.subTest(draft=draft):
                self.reset_episode()
                self.pr["draft"] = draft
                self.pr["user"] = {"login": "automation", "type": "User"}
                self.assertEqual([], self.deliver())
                self.assertEqual(1, len(self.comments))
                self.advance(days=7)
                self.assertEqual([], self.deliver())
                self.assertEqual("closed", self.pr["state"])

    def test_failed_backfill_does_not_use_retained_routed_result(self) -> None:
        state.save_state_file(
            self.root / state.BACKFILL_STATE_FILE,
            {"failed_pr_numbers": [1]}, state.BACKFILL_STATE_VERSION,
        )
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            for route in ("author", "approver"):
                with self.subTest(route=route):
                    self.route = route
                    self.assertEqual([], self.deliver())
                    self.assertEqual([], self.commands)

    def test_warning_is_not_reused_after_maintainer_or_author_route(self) -> None:
        for route in ("maintainer", "author", None):
            with self.subTest(route=route):
                self.reset_episode()
                self.deliver()
                original = self.entry()["episode_id"]
                self.advance(days=3)
                self.route = route
                self.fetch_snapshot.reset_mock()
                self.deliver()
                self.fetch_snapshot.assert_not_called()
                self.advance(days=1)
                self.route = "approver"
                self.deliver()
                self.fetch_snapshot.assert_not_called()
                self.assertNotEqual(original, self.entry()["episode_id"])
                self.advance(days=7)
                self.deliver()
                self.assertEqual(1, len(self.comments))
                self.assertEqual("open", self.pr["state"])

    def reset_episode(self):
        stale.stale_policy_state_path().unlink(missing_ok=True)
        self.now = NOW
        self.route = "approver"
        self.pr.update(state="open", draft=False, labels=[], updated_at="2026-06-01T00:00:00Z")
        self.pr["user"] = {"login": "alice", "type": "User"}
        self.comments.clear()
        self.commands.clear()
        self.events.clear()

    def test_warning_is_not_reused_between_draft_and_reviewer(self) -> None:
        for start_draft in (True, False):
            with self.subTest(start_draft=start_draft):
                self.reset_episode()
                self.pr["draft"] = start_draft
                self.deliver()
                original = self.entry()["episode_id"]
                self.advance(days=3)
                self.pr["draft"] = not start_draft
                self.pr["updated_at"] = format_ts(self.now)
                self.deliver()
                self.advance(days=7)
                self.deliver()
                self.assertNotEqual(original, self.entry()["episode_id"])
                self.assertEqual(1, len(self.comments))
                self.assertEqual("open", self.pr["state"])

    def test_both_never_stale_spellings_prevent_warning_and_close(self) -> None:
        self.enterContext(patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}))
        for draft, route in ((False, "author"), (False, "approver"), (True, None)):
            for label in ("never-stale", "never stale", "Never-Stale", "Never Stale"):
                with self.subTest(draft=draft, route=route, label=label):
                    self.reset_episode()
                    self.pr["draft"] = draft
                    self.route = route
                    self.pr["labels"] = [{"name": label}]
                    self.deliver()
                    self.assertEqual([], self.commands)
                    self.pr["labels"] = []
                    self.deliver()
                    self.advance(days=7)
                    self.pr["labels"] = [{"name": label}]
                    self.deliver()
                    self.assertEqual("open", self.pr["state"])
                    self.assertEqual(1, len(self.comments))

    def test_other_labels_do_not_exempt_reviewer_or_draft_closure(self) -> None:
        for draft in (False, True):
            for label in ("dependencies", "keep-open", "do-not-stale", "never_stale"):
                with self.subTest(draft=draft, label=label):
                    self.reset_episode()
                    self.pr["draft"] = draft
                    self.pr["labels"] = [{"name": label}]
                    self.deliver()
                    self.advance(days=7)
                    self.deliver()
                    self.assertEqual("closed", self.pr["state"])

    def test_markdown_overrides_are_only_used_by_their_policy(self) -> None:
        warning = "Custom warning.\n\n[Discuss](https://example.test/discuss)\n"
        close = "Custom close.\n\nAnother paragraph.\n"
        with patch.dict(os.environ, {"REVIEWER_STALE_JSON": json.dumps({
            **POLICY, "warning_message": warning, "close_message": close,
        })}):
            self.deliver()
            self.assertTrue(self.comments[0]["body"].endswith(warning))
            self.advance(days=7)
            self.deliver()
            self.assertTrue(self.comments[-1]["body"].endswith(close))
            self.reset_episode()
            self.pr["draft"] = True
            self.deliver()
            self.assertNotIn("Custom warning", self.comments[0]["body"])

    def test_warning_response_loss_is_recovered_without_duplicate(self) -> None:
        self.fail_post_response = True
        self.assertIn("lost comment response", self.deliver()[0])
        self.run_gh_json.assert_called_once()
        self.assertIs(False, self.run_gh_json.call_args.kwargs["retry"])
        self.advance(days=1)
        self.assertEqual([], self.deliver())
        self.assertEqual(1, len(self.comments))
        self.assertEqual("open", self.pr["state"])
        self.advance(days=6)
        self.assertEqual([], self.deliver())
        self.assertEqual("closed", self.pr["state"])

    def test_warning_recovers_when_process_died_before_saving_any_state(self) -> None:
        self.deliver()
        stale.stale_policy_state_path().unlink()
        self.advance(days=1)
        self.assertEqual([], self.deliver())
        self.assertEqual(1, len(self.comments))
        self.advance(days=6)
        self.assertEqual([], self.deliver())
        self.assertEqual("closed", self.pr["state"])

    def test_deleted_or_untrusted_warning_cannot_authorize_close(self) -> None:
        for deleted in (True, False):
            with self.subTest(deleted=deleted):
                self.reset_episode()
                self.deliver()
                if deleted:
                    self.comments.clear()
                else:
                    self.comments[0]["performed_via_github_app"] = {"slug": "someone-else"}
                self.advance(days=7)
                self.assertEqual([], self.deliver())
                self.assertEqual("open", self.pr["state"])
                self.assertIn("will close in 7 days", self.comments[-1]["body"])

    def test_changed_live_routing_head_or_draft_prevents_delivery(self) -> None:
        for override in (
            {"routing_input_fingerprint": "changed"},
            {"head_sha": "new-head"},
            {"is_draft": True},
            {"state": "CLOSED"},
            {"checks": None},
        ):
            with self.subTest(override=override):
                self.reset_episode()
                self.fetch_snapshot.reset_mock()
                self.snapshot_override = replace(self.snapshot(), **override)
                self.assertEqual([], self.deliver())
                self.fetch_snapshot.assert_called()
                self.assertEqual([], self.commands)
                self.snapshot_override = None

    def test_missing_or_invalid_live_timestamp_skips_safely(self) -> None:
        for timestamp in (None, "", "invalid", "2026-06-01T00:00:00", 123):
            with self.subTest(timestamp=timestamp):
                self.pr["updated_at"] = timestamp
                self.assertIn("invalid live updated_at", self.deliver()[0])
                self.assertEqual([], self.commands)

    def test_close_checks_eligibility_once_and_sends_each_write_without_retry(self) -> None:
        with patch.dict(os.environ, {"AUTHOR_STALE_JSON": json.dumps(POLICY)}):
            for mode in ("draft", "reviewer", "author"):
                self.reset_episode()
                self.pr["draft"] = mode == "draft"
                if mode == "author":
                    self.route = "author"
                with self.subTest(mode=mode):
                    self.assertEqual([], self.deliver())
                    self.advance(days=7)
                    self.fetch_snapshot.reset_mock()
                    self.run_gh_json.reset_mock()
                    self.final_activity = format_ts(self.now + timedelta(seconds=1))
                    self.assertEqual([], self.deliver())
                    self.assertEqual("closed", self.pr["state"])
                    self.fetch_snapshot.assert_called_once_with("open-telemetry/example", 1)
                    explanation, close, _confirmation = self.run_gh_json.call_args_list
                    self.assertEqual("POST", explanation.args[0][3])
                    self.assertIn("state=closed", close.args[0])
                    self.assertIs(False, explanation.kwargs["retry"])
                    self.assertIs(False, close.kwargs["retry"])

    def test_changed_live_route_before_close_restarts_warning_without_posting_explanation(self) -> None:
        self.assertEqual([], self.deliver())
        episode = self.entry()["episode_id"]
        self.advance(days=7)
        self.snapshot_override = replace(self.snapshot(), routing_input_fingerprint="changed")
        self.assertEqual([], self.deliver())
        self.assertEqual("open", self.pr["state"])
        self.assertEqual(1, len(self.comments))
        self.assertNotEqual(episode, self.entry()["episode_id"])

    def test_warning_without_valid_delivery_timestamp_cannot_close(self) -> None:
        self.deliver()
        self.comments[0]["created_at"] = "invalid"
        self.advance(days=7)
        self.assertIn("warning timestamp is unavailable", self.deliver()[0])
        self.assertEqual("open", self.pr["state"])

    def test_custom_intervals_control_warning_and_close_thresholds(self) -> None:
        self.pr["updated_at"] = format_ts(self.now)
        with patch.dict(os.environ, {"REVIEWER_STALE_JSON": json.dumps({
            "warn_after_days": 2, "close_after_days": 3,
        })}):
            self.advance(days=2, seconds=-1)
            self.deliver()
            self.assertEqual([], self.comments)
            self.advance(seconds=1)
            self.deliver()
            self.assertEqual(1, len(self.comments))
            self.advance(days=3, seconds=-1)
            self.deliver()
            self.assertEqual("open", self.pr["state"])
            self.advance(seconds=1)
            self.deliver()
            self.assertEqual("closed", self.pr["state"])

    def test_failed_close_retries_pending_explanation_without_reposting(self) -> None:
        self.deliver()
        self.advance(days=7)
        self.fail_close = True
        self.assertIn("close failed", self.deliver()[0])
        self.assertEqual("open", self.pr["state"])
        self.fail_close = False
        self.advance(days=1)
        self.assertEqual([], self.deliver())
        self.assertEqual("closed", self.pr["state"])
        self.assertEqual(2, len(self.comments))

    def test_lost_close_explanation_response_stops_attempt_and_is_recovered(self) -> None:
        self.assertEqual([], self.deliver())
        self.advance(days=7)
        self.fail_post_response = True
        self.assertIn("lost comment response", self.deliver()[0])
        self.assertEqual("open", self.pr["state"])
        self.assertEqual(2, len(self.comments))
        self.assertFalse(any("state=closed" in cmd for cmd in self.commands))

        self.advance(seconds=1)
        self.assertEqual([], self.deliver())
        self.assertEqual("closed", self.pr["state"])
        self.assertEqual(2, len(self.comments))

    def test_replacement_warning_does_not_reuse_an_earlier_close_explanation(self) -> None:
        self.deliver()
        self.advance(days=7)
        self.fail_close = True
        self.deliver()
        self.comments.pop(0)
        self.advance(days=1)
        self.fail_close = False
        self.assertEqual([], self.deliver())
        self.assertEqual("open", self.pr["state"])
        self.advance(days=7)
        self.assertEqual([], self.deliver())
        self.assertEqual("closed", self.pr["state"])

    def test_delivered_warning_keeps_its_deadline_after_interval_changes(self) -> None:
        for policy, lose_state in (
            ({"warn_after_days": 21, "close_after_days": 3}, False),
            ({"warn_after_days": 60, "close_after_days": 14}, True),
        ):
            with self.subTest(policy=policy, lose_state=lose_state):
                self.reset_episode()
                self.assertEqual([], self.deliver())
                if lose_state:
                    stale.stale_policy_state_path().unlink()
                with patch.dict(os.environ, {"REVIEWER_STALE_JSON": json.dumps(policy)}):
                    self.advance(days=3)
                    self.assertEqual([], self.deliver())
                    self.assertEqual("open", self.pr["state"])
                    self.assertEqual(1, len(self.comments))
                    self.advance(days=4, seconds=-1)
                    self.assertEqual([], self.deliver())
                    self.assertEqual("open", self.pr["state"])
                    self.advance(seconds=1)
                    self.assertEqual([], self.deliver())
                    self.assertEqual("closed", self.pr["state"])
                    self.assertIn("7 days since the inactivity warning", self.comments[-1]["body"])

    def test_warning_without_a_recorded_interval_starts_a_new_warning_period(self) -> None:
        self.assertEqual([], self.deliver())
        warning = self.comments[0]
        context = stale.warning_context(warning)
        assert context is not None
        del context["close_after_days"]
        warning["body"] = stale.WARNING_CONTEXT_RE.sub(
            lambda _: f"<!-- pull-request-dashboard-stale-context:{json.dumps(context)} -->",
            warning["body"],
        )
        self.advance(days=7)
        self.assertEqual([], self.deliver())
        self.assertEqual("open", self.pr["state"])
        self.assertEqual(1, len(self.comments))

        self.advance(days=21)
        self.assertEqual([], self.deliver())
        self.assertEqual("open", self.pr["state"])
        self.assertEqual(2, len(self.comments))
        self.advance(days=7)
        self.assertEqual([], self.deliver())
        self.assertEqual("closed", self.pr["state"])

    def test_invalid_recorded_close_interval_cannot_authorize_closure(self) -> None:
        self.assertEqual([], self.deliver())
        self.comments[0]["body"] = self.comments[0]["body"].replace(
            '"close_after_days": 7', '"close_after_days": true',
        )
        self.advance(days=7)
        self.assertIn("delivered warning close interval must be a positive integer", self.deliver()[0])
        self.assertEqual("open", self.pr["state"])

    def test_reopened_after_unconfirmed_close_does_not_reclose(self) -> None:
        for draft in (False, True):
            for failure in ("fail_confirmation", "fail_close_response"):
                with self.subTest(draft=draft, failure=failure):
                    self.reset_episode()
                    self.pr["draft"] = draft
                    self.assertEqual([], self.deliver())
                    episode = self.entry()["episode_id"]
                    self.advance(days=7)
                    setattr(self, failure, True)
                    self.assertEqual(1, len(self.deliver()))
                    self.advance(days=1)
                    self.pr.update(state="open", updated_at=format_ts(self.now))
                    setattr(self, failure, False)

                    self.assertEqual([], self.deliver())
                    self.assertEqual("open", self.pr["state"])
                    self.assertEqual(2, len(self.comments))
                    self.assertIn(stale_close_marker(episode), self.comments[-1]["body"])
                    self.assertEqual(1, sum("state=closed" in cmd for cmd in self.commands))
                    self.assertNotEqual(episode, self.entry()["episode_id"])
                    self.assertNotIn("warned_at", self.entry())

    def test_delivery_exclusions_and_empty_scope_do_not_write(self) -> None:
        self.assertEqual([], self.deliver(excluded={1}))
        self.assertEqual([], self.deliver(pulls=[]))
        self.assertEqual([], self.commands)

    def test_retry_snapshot_keeps_delivered_warning_receipt(self) -> None:
        self.deliver()
        retry = self.root / "retry.json"
        retry.write_bytes(stale.stale_policy_state_path().read_bytes())
        stale.stale_policy_state_path().unlink()
        self.advance(days=7)
        self.assertEqual([], self.deliver(retry=retry))
        self.assertEqual("closed", self.pr["state"])
        self.assertEqual(2, len(self.comments))

    def test_previous_state_version_keeps_delivered_warning_receipt(self) -> None:
        for version, use_retry in (
            (version, use_retry) for version in (2, 3, 4, 5, 6, 7, 8, 9, 10) for use_retry in (False, True)
        ):
            with self.subTest(version=version, use_retry=use_retry):
                self.reset_episode()
                self.deliver()
                path = stale.stale_policy_state_path()
                stored = json.loads(path.read_text(encoding="utf-8"))
                stored["version"] = version
                retry = self.root / "previous.json" if use_retry else None
                (retry or path).write_text(json.dumps(stored), encoding="utf-8")
                if use_retry:
                    path.unlink()
                self.advance(days=7)

                self.assertEqual([], self.deliver(retry=retry))
                self.assertEqual("closed", self.pr["state"])
                self.assertEqual(2, len(self.comments))


if __name__ == "__main__":
    unittest.main()
