"""Unit tests for ``evaluate.py``, ``report.py``, and ``propose_pr.py``."""

import base64
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evaluate import evaluate_repository, evaluate_snapshot, prune_old_snapshots
from propose_pr import GitHubPrPublisher, in_cooldown, plan_actions
from report import build_report


def _base_record(**overrides: Any) -> dict[str, Any]:
    """Return a valid Standard-passing collected repository fixture."""
    record: dict[str, Any] = {
        "repository": "demo-repo",
        "full_name": "open-telemetry/demo-repo",
        "html_url": "https://github.com/open-telemetry/demo-repo",
        "default_branch": "main",
        "has_issues": True,
        "private_vulnerability_reporting_enabled": True,
        "main_branch_reviews": {
            "available": True,
            "required_approving_review_count": 1,
            "require_code_owner_review": True,
            "dismiss_stale_reviews_on_push": False,
            "require_last_push_approval": False,
        },
        "otel_security": {
            "present": True,
            "valid": True,
            "schema_version": 1,
            "commitment_level": "standard",
            "errors": [],
        },
        "security_insights": {
            "present": True,
            "path": ".github/security-insights.yml",
            "schema_version": "2.2.0",
            "major_version": 2,
            "last_reviewed": "2026-12-18",
            "last_updated": "2026-12-18",
            "distribution_points_count": 1,
            "automated_pipeline": True,
            "release_attestations": [
                {
                    "name": "SLSA Build Provenance",
                    "predicate_uri": "https://slsa.dev/provenance/v1",
                    "location": "https://github.com/open-telemetry/demo-repo/attestations",
                    "comment": "gh attestation verify",
                }
            ],
            "release_attestations_count": 1,
            "security_policy": "https://github.com/open-telemetry/.github/blob/main/SECURITY.md",
            "governance_url": None,
            "review_policy_url": None,
            "self_assessment_name": "Threat Model",
            "self_assessment_date": "2026-12-01",
            "self_assessment_evidence": "https://github.com/open-telemetry/demo-repo/blob/main/THREAT_MODEL.md",
            "errors": [],
        },
        "readme": {
            "present": True,
            "has_security_section": True,
            "has_security_policy_link": True,
        },
        "threat_model": {"path": "THREAT_MODEL.md", "present": True},
        "workflows": {
            "workflow_count": 1,
            "total_action_uses": 2,
            "all_actions_pinned": True,
            "unpinned_actions": [],
            "has_zizmor": True,
            "has_codeql": True,
            "has_scorecard_workflow": True,
            "has_release_attestation_workflow": True,
        },
        "dependency_automation": {"has_renovate": True, "has_dependabot": False},
        "scorecard": {"status": "ok", "score": 8.5, "date": "2026-12-10", "checks": {}},
        "maintainers": {
            "teams_available": True,
            "count": 2,
            "logins": ["alice", "bob"],
            "missing_slack_member_id": [],
        },
    }
    record.update(overrides)
    return record


class TestEvaluateReportAndPr(unittest.TestCase):
    """Verify level evaluation, rolling Scorecard/streaks, reporting, and PR planning."""

    def test_standard_passing_repo(self) -> None:
        """A repo meeting all Baseline and Standard checks reports passing."""
        evaluated, streak = evaluate_repository(
            _base_record(), snapshot_date="2026-12-11"
        )
        self.assertEqual(evaluated["declared_level"], "standard")
        self.assertEqual(evaluated["observed_level"], "standard")
        self.assertEqual(evaluated["dashboard_status"], "passing")
        self.assertTrue(evaluated["compliant"])
        self.assertEqual(streak["consecutive_failing_days"], 0)

    def test_attested_releases_from_security_insights_v2(self) -> None:
        """Standard attested_releases requires automated-pipeline=true and release.attestations."""
        # Missing automated-pipeline: true -> fail.
        rec_no_auto = _base_record()
        rec_no_auto["security_insights"] = dict(
            rec_no_auto["security_insights"],
            automated_pipeline=False,
        )
        eval_no_auto, _ = evaluate_repository(rec_no_auto, snapshot_date="2026-12-11")
        self.assertEqual(eval_no_auto["dashboard_status"], "failing")
        self.assertIn("attested_releases", eval_no_auto["failing_check_ids"])

        # Empty release_attestations -> fail.
        rec_no_att = _base_record()
        rec_no_att["security_insights"] = dict(
            rec_no_att["security_insights"],
            release_attestations=[],
            release_attestations_count=0,
        )
        eval_no_att, _ = evaluate_repository(rec_no_att, snapshot_date="2026-12-11")
        self.assertEqual(eval_no_att["dashboard_status"], "failing")
        self.assertIn("attested_releases", eval_no_att["failing_check_ids"])

    def test_self_assessment_evidence_counts_as_threat_model(self) -> None:
        """security-insights self-assessment evidence satisfies informational has_threat_model."""
        rec = _base_record(threat_model={"path": "THREAT_MODEL.md", "present": False})
        evaluated, _ = evaluate_repository(rec, snapshot_date="2026-12-11")
        self.assertTrue(evaluated["informational"]["has_threat_model"])
        self.assertIn(
            "THREAT_MODEL.md", evaluated["informational"]["threat_model_path"]
        )

    def test_main_branch_required_reviews_red_yellow_green_tiers(self) -> None:
        """0 required reviews -> red, 1 -> yellow, 2+ -> green, missing -> unknown."""
        for count, expected in ((0, "red"), (1, "yellow"), (2, "green"), (3, "green")):
            rec = _base_record(
                main_branch_reviews={
                    "available": True,
                    "required_approving_review_count": count,
                }
            )
            evaluated, _ = evaluate_repository(rec, snapshot_date="2026-12-11")
            self.assertEqual(
                evaluated["informational"]["main_branch_required_approving_review_count"],
                count,
            )
            self.assertEqual(
                evaluated["informational"]["main_branch_required_reviews_status"],
                expected,
            )

        rec_unavail = _base_record(
            main_branch_reviews={
                "available": False,
                "required_approving_review_count": None,
            }
        )
        eval_unavail, _ = evaluate_repository(rec_unavail, snapshot_date="2026-12-11")
        self.assertEqual(
            eval_unavail["informational"]["main_branch_required_reviews_status"],
            "unknown",
        )

    def test_undeclared_missing_file_shows_red_and_plans_onboarding(self) -> None:
        """Missing otel-security.yaml yields undeclared status and an onboarding PR."""
        rec = _base_record(
            otel_security={"present": False, "valid": True},
            security_insights={"present": False, "distribution_points_count": 0},
        )
        evaluated, _ = evaluate_repository(rec, snapshot_date="2026-12-11")
        self.assertEqual(evaluated["dashboard_status"], "undeclared")
        self.assertEqual(evaluated["declared_level"], "undeclared")
        self.assertEqual(evaluated["eligible_level"], "undeclared")

        # When security-insights.yml supplies distribution-points + attestations, repo is eligible for standard.
        rec_with_insights = _base_record(
            otel_security={"present": False, "valid": True},
        )
        eval_with_insights, _ = evaluate_repository(
            rec_with_insights, snapshot_date="2026-12-11"
        )
        self.assertEqual(eval_with_insights["eligible_level"], "standard")

        actions = plan_actions(
            {"repositories": [evaluated]}, grace_days=14, include_onboarding=True
        )
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, "onboard")
        self.assertIn("commitment_level: undeclared", actions[0].file_content or "")
        self.assertIn(".github/security-insights.yml", actions[0].file_content or "")

    def test_passing_repo_plans_close_if_open(self) -> None:
        """A compliant repository schedules close_if_open to clean up stale bot PRs."""
        evaluated, _ = evaluate_repository(_base_record(), snapshot_date="2026-12-11")
        actions = plan_actions({"repositories": [evaluated]}, grace_days=14)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, "close_if_open")

    def test_elevated_requires_explicit_release_approval_attestation(
        self,
    ) -> None:
        """Generic governance/review-policy URLs alone do not pass Elevated; approval attestation is required."""
        rec = _base_record()
        rec["otel_security"] = dict(rec["otel_security"], commitment_level="elevated")
        rec["security_insights"] = dict(
            rec["security_insights"],
            governance_url="https://github.com/open-telemetry/demo-repo/blob/main/RELEASING.md",
            review_policy_url="https://github.com/open-telemetry/demo-repo/blob/main/CONTRIBUTING.md",
        )
        eval_links_only, _ = evaluate_repository(rec, snapshot_date="2026-12-11")
        self.assertEqual(eval_links_only["dashboard_status"], "failing")
        self.assertIn("two_person_release_approval", eval_links_only["failing_check_ids"])
        self.assertEqual(
            eval_links_only["informational"]["security_insights_governance_url"],
            "https://github.com/open-telemetry/demo-repo/blob/main/RELEASING.md",
        )

        # Adding an explicit release approval attestation passes Elevated.
        rec["security_insights"] = dict(
            rec["security_insights"],
            release_attestations=[
                *rec["security_insights"]["release_attestations"],
                {
                    "name": "Two-Person Release Approval",
                    "predicate_uri": "https://opentelemetry.io/attestations/two-person-release-approval/v1",
                    "location": "https://github.com/open-telemetry/demo-repo/attestations",
                    "comment": "Release requires independent maintainer approval",
                },
            ],
            release_attestations_count=2,
        )
        evaluated, _ = evaluate_repository(rec, snapshot_date="2026-12-11")
        self.assertEqual(evaluated["observed_level"], "elevated")
        self.assertEqual(evaluated["dashboard_status"], "passing")

    def test_people_yml_unavailable_marks_slack_check_unavailable(self) -> None:
        """When community/people.yml failed to load, maintainers_slack_id is unavailable, not fail."""
        rec = _base_record(
            maintainers={
                "teams_available": True,
                "people_yml_loaded": False,
                "count": 2,
                "logins": ["alice", "bob"],
                "missing_slack_member_id": [],
            }
        )
        evaluated, _ = evaluate_repository(rec, snapshot_date="2026-12-11")
        checks = {c["id"]: c for c in evaluated["checks"]}
        self.assertEqual(checks["maintainers_slack_id"]["status"], "unavailable")
        self.assertEqual(evaluated["dashboard_status"], "passing")

    def test_scorecard_window_expires_stale_scores_by_calendar_date(self) -> None:
        """Scores older than 30 calendar days expire when Scorecard is unavailable/404."""
        prior = {
            "consecutive_failing_days": 0,
            "last_evaluated_date": "2026-10-01",
            "scorecard_history": [
                {"date": "2026-10-01", "score": 9.2},
            ],
        }
        rec = _base_record(
            scorecard={"status": "not_onboarded", "score": None, "checks": {}}
        )
        evaluated, streak = evaluate_repository(
            rec, snapshot_date="2026-12-11", prior_streak=prior
        )
        self.assertEqual(streak["scorecard_history"], [])
        self.assertIn("scorecard_score", evaluated["failing_check_ids"])

    def test_failing_streak_resets_across_collection_gap(self) -> None:
        """A multi-day gap restarts the consecutive failing streak at 1."""
        rec = _base_record(scorecard={"status": "ok", "score": 6.8, "checks": {}})
        prior = {
            "consecutive_failing_days": 13,
            "first_failing_date": "2026-11-01",
            "last_evaluated_date": "2026-11-13",
            "scorecard_history": [{"date": "2026-11-13", "score": 6.8}],
        }
        evaluated, streak = evaluate_repository(
            rec, snapshot_date="2026-12-11", prior_streak=prior
        )
        self.assertEqual(evaluated["consecutive_failing_days"], 1)
        self.assertEqual(evaluated["first_failing_date"], "2026-12-11")
        self.assertEqual(streak["consecutive_failing_days"], 1)

    def test_scorecard_rolling_median_smooths_transient_dip(self) -> None:
        """A single low Scorecard reading does not fail Standard if the median stays >= 8.0."""
        prior = {
            "consecutive_failing_days": 0,
            "last_evaluated_date": "2026-12-10",
            "scorecard_history": [
                {"date": "2026-12-08", "score": 8.4},
                {"date": "2026-12-09", "score": 8.3},
                {"date": "2026-12-10", "score": 8.2},
            ],
        }
        rec = _base_record(scorecard={"status": "ok", "score": 7.4, "checks": {}})
        evaluated, streak = evaluate_repository(
            rec, snapshot_date="2026-12-11", prior_streak=prior
        )
        # Median of [7.4, 8.2, 8.3, 8.4] is 8.25 -> still passes.
        self.assertEqual(evaluated["dashboard_status"], "passing")
        self.assertEqual(streak["consecutive_failing_days"], 0)

    def test_sustained_failure_triggers_downgrade_pr_after_grace_period(self) -> None:
        """Reaching grace_days consecutive failing days plans a downgrade PR."""
        rec = _base_record(scorecard={"status": "ok", "score": 6.8, "checks": {}})
        prior = {
            "consecutive_failing_days": 13,
            "first_failing_date": "2026-11-28",
            "last_evaluated_date": "2026-12-10",
            "scorecard_history": [{"date": "2026-12-10", "score": 6.8}],
        }
        evaluated, streak = evaluate_repository(
            rec, snapshot_date="2026-12-11", prior_streak=prior
        )
        self.assertEqual(evaluated["dashboard_status"], "failing")
        self.assertEqual(evaluated["observed_level"], "baseline")
        self.assertEqual(streak["consecutive_failing_days"], 14)

        actions = plan_actions(
            {"repositories": [evaluated]},
            grace_days=14,
            existing_yaml_by_repo={
                "demo-repo": "schema_version: 1\ncommitment_level: standard\n"
            },
        )
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, "downgrade")
        self.assertEqual(actions[0].proposed_level, "baseline")
        self.assertIn("commitment_level: baseline", actions[0].file_content or "")

    def test_publisher_fork_poll_merge_upstream_and_surgical_downgrade(self) -> None:
        """Publisher waits for async fork creation, syncs upstream, and preserves existing YAML."""
        existing_yaml = (
            "# Maintainer notes\n"
            "schema_version: 1\n"
            "commitment_level: standard  # target\n"
            "# Keep this comment\n"
        )
        rec = _base_record(scorecard={"status": "ok", "score": 6.8, "checks": {}})
        prior = {
            "consecutive_failing_days": 13,
            "first_failing_date": "2026-11-28",
            "last_evaluated_date": "2026-12-10",
            "scorecard_history": [{"date": "2026-12-10", "score": 6.8}],
        }
        evaluated, _ = evaluate_repository(
            rec, snapshot_date="2026-12-11", prior_streak=prior
        )
        # Deliberately omit existing_yaml_by_repo so action.file_content is None.
        action = plan_actions({"repositories": [evaluated]}, grace_days=14)[0]
        self.assertIsNone(action.file_content)

        calls: list[tuple[str, str, dict[str, Any] | None]] = []
        fork_ref_polls = 0
        committed_content: list[str] = []

        def fake_request(
            method: str,
            path: str,
            payload: dict[str, Any] | None,
            allow_statuses: tuple[int, ...],
        ) -> tuple[int, Any]:
            nonlocal fork_ref_polls
            calls.append((method, path, payload))
            if method == "GET" and "/pulls?state=open" in path:
                return 200, []
            if method == "GET" and "/pulls?state=closed" in path:
                return 200, []
            if (
                method == "GET"
                and path
                == "/repos/open-telemetry/demo-repo/contents/.github/otel-security.yaml?ref=main"
            ):
                return 200, {
                    "sha": "upstreamsha999",
                    "content": base64.b64encode(existing_yaml.encode("utf-8")).decode(
                        "ascii"
                    ),
                }
            if method == "GET" and path == "/repos/opentelemetrybot/demo-repo":
                return 404, None
            if method == "POST" and path == "/repos/open-telemetry/demo-repo/forks":
                return 202, {"full_name": "opentelemetrybot/demo-repo"}
            if (
                method == "GET"
                and path == "/repos/opentelemetrybot/demo-repo/git/ref/heads/main"
            ):
                fork_ref_polls += 1
                if fork_ref_polls == 1:
                    return 404, None  # First poll: fork still initializing.
                return 200, {"object": {"sha": "abc123forksynced"}}
            if (
                method == "POST"
                and path == "/repos/opentelemetrybot/demo-repo/merge-upstream"
            ):
                return 200, {"message": "Successfully fetched and fast-forwarded"}
            if (
                method == "GET"
                and path
                == "/repos/opentelemetrybot/demo-repo/git/ref/heads/automation/security-commitment-level"
            ):
                return 404, None
            if method == "POST" and path == "/repos/opentelemetrybot/demo-repo/git/refs":
                return 201, {"ref": "refs/heads/automation/security-commitment-level"}
            if (
                method == "GET"
                and path
                == "/repos/opentelemetrybot/demo-repo/contents/.github/otel-security.yaml?ref=automation/security-commitment-level"
            ):
                return 200, {
                    "sha": "blobsha999",
                    "content": base64.b64encode(existing_yaml.encode("utf-8")).decode(
                        "ascii"
                    ),
                }
            if (
                method == "PUT"
                and path
                == "/repos/opentelemetrybot/demo-repo/contents/.github/otel-security.yaml"
            ):
                assert payload is not None
                committed_content.append(
                    base64.b64decode(payload["content"]).decode("utf-8")
                )
                return 200, {"content": {"sha": "newblobsha"}}
            if method == "POST" and path == "/repos/open-telemetry/demo-repo/pulls":
                return 201, {
                    "number": 42,
                    "html_url": "https://github.com/open-telemetry/demo-repo/pull/42",
                }
            raise AssertionError(f"Unexpected API call: {method} {path}")

        sleeps: list[float] = []
        publisher = GitHubPrPublisher(
            "fake-token",
            org="open-telemetry",
            bot_login="opentelemetrybot",
            request_fn=fake_request,
            sleep=sleeps.append,
        )
        result = publisher.apply(
            action,
            default_branch="main",
            now=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
        )
        self.assertEqual(result["result"], "created")
        self.assertEqual(result["pr_number"], 42)
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(
            any(
                method == "POST" and path.endswith("/merge-upstream")
                for method, path, _ in calls
            )
        )
        # Committed file must preserve comments and update only commitment_level.
        self.assertEqual(len(committed_content), 1)
        self.assertIn("# Maintainer notes\n", committed_content[0])
        self.assertIn("commitment_level: baseline  # target\n", committed_content[0])
        self.assertIn("# Keep this comment\n", committed_content[0])

    def test_cooldown_detects_recent_unmerged_close(self) -> None:
        """Only recent unmerged closes trigger cooldown; merged or old closes do not."""
        now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
        self.assertTrue(
            in_cooldown(
                [{"merged_at": None, "closed_at": "2026-12-01T00:00:00Z"}],
                now=now,
                cooldown_days=30,
            )
        )
        self.assertFalse(
            in_cooldown(
                [{"merged_at": None, "closed_at": "2026-10-01T00:00:00Z"}],
                now=now,
                cooldown_days=30,
            )
        )
        self.assertFalse(
            in_cooldown(
                [
                    {
                        "merged_at": "2026-12-05T00:00:00Z",
                        "closed_at": "2026-12-05T00:00:00Z",
                    }
                ],
                now=now,
                cooldown_days=30,
            )
        )

    def test_report_generation(self) -> None:
        """build_report emits summary.json, latest.json, and summary.md including review tiers."""
        snapshot = {
            "version": 1,
            "org": "open-telemetry",
            "collected_at": "2026-12-11T12:00:00Z",
            "repositories": [_base_record()],
        }
        evaluated, _ = evaluate_snapshot(snapshot)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            eval_file = tmp_path / "evaluated.json"
            eval_file.write_text(json.dumps(evaluated), encoding="utf-8")
            summary = build_report(eval_file, tmp_path / "out")
            self.assertEqual(summary["by_status"]["passing"], 1)
            self.assertEqual(summary["by_main_branch_reviews"]["yellow"], 1)
            self.assertTrue((tmp_path / "out" / "latest.json").exists())
            summary_md = (tmp_path / "out" / "summary.md").read_text(encoding="utf-8")
            self.assertIn("`1` (yellow)", summary_md)

    def test_prune_old_snapshots_enforces_30_day_retention(self) -> None:
        """Retention deletes date=YYYY-MM-DD.json older than 30 inclusive days only."""
        with tempfile.TemporaryDirectory() as tmp:
            snaps = Path(tmp)
            # Reference date: 2026-12-11 -> 30-day inclusive window starts 2026-11-12.
            for name in (
                "date=2026-11-10.json",  # 31 days before -> prune
                "date=2026-11-11.json",  # 30 days before -> prune
                "date=2026-11-12.json",  # 29 days before (30th inclusive day) -> keep
                "date=2026-12-11.json",  # today -> keep
                "README.md",  # unrelated file -> keep
            ):
                (snaps / name).write_text("{}", encoding="utf-8")

            pruned = prune_old_snapshots(
                snaps, reference_date="2026-12-11", retention_days=30
            )
            self.assertEqual(
                pruned, ["date=2026-11-10.json", "date=2026-11-11.json"]
            )
            remaining = sorted(p.name for p in snaps.iterdir())
            self.assertEqual(
                remaining,
                ["README.md", "date=2026-11-12.json", "date=2026-12-11.json"],
            )

    def test_prune_old_snapshots_zero_disables_pruning(self) -> None:
        """Passing retention_days=0 leaves dated snapshots untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            snaps = Path(tmp)
            (snaps / "date=2020-01-01.json").write_text("{}", encoding="utf-8")
            pruned = prune_old_snapshots(
                snaps, reference_date="2026-12-11", retention_days=0
            )
            self.assertEqual(pruned, [])
            self.assertTrue((snaps / "date=2020-01-01.json").exists())

    def test_publisher_skips_stale_downgrade_and_onboarding(self) -> None:
        """Publisher skips when live upstream declaration diverged from the snapshot."""
        rec = _base_record(scorecard={"status": "ok", "score": 6.8, "checks": {}})
        rec["otel_security"] = dict(rec["otel_security"], commitment_level="elevated")
        prior = {
            "consecutive_failing_days": 13,
            "first_failing_date": "2026-11-28",
            "last_evaluated_date": "2026-12-10",
            "scorecard_history": [{"date": "2026-12-10", "score": 6.8}],
        }
        evaluated, _ = evaluate_repository(
            rec, snapshot_date="2026-12-11", prior_streak=prior
        )
        downgrade_action = plan_actions({"repositories": [evaluated]}, grace_days=14)[0]

        # Live upstream was already lowered by maintainers to baseline.
        live_baseline = "schema_version: 1\ncommitment_level: baseline\n"

        def stale_downgrade_request(
            method: str,
            path: str,
            payload: dict[str, Any] | None,
            allow_statuses: tuple[int, ...],
        ) -> tuple[int, Any]:
            if method == "GET" and "/pulls?state=" in path:
                return 200, []
            if (
                method == "GET"
                and path
                == "/repos/open-telemetry/demo-repo/contents/.github/otel-security.yaml?ref=main"
            ):
                return 200, {
                    "sha": "sha1",
                    "content": base64.b64encode(live_baseline.encode("utf-8")).decode(
                        "ascii"
                    ),
                }
            raise AssertionError(f"Unexpected write/request on stale downgrade: {method} {path}")

        publisher = GitHubPrPublisher(
            "tok", org="open-telemetry", bot_login="opentelemetrybot", request_fn=stale_downgrade_request
        )
        res = publisher.apply(
            downgrade_action,
            default_branch="main",
            now=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
        )
        self.assertEqual(res["result"], "skipped_stale_declaration")

        # Onboarding should also skip if the file now exists upstream.
        rec_onboard = _base_record(otel_security={"present": False, "valid": True})
        eval_onboard, _ = evaluate_repository(rec_onboard, snapshot_date="2026-12-11")
        onboard_action = plan_actions(
            {"repositories": [eval_onboard]}, include_onboarding=True
        )[0]
        res_onboard = publisher.apply(
            onboard_action,
            default_branch="main",
            now=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
        )
        self.assertEqual(res_onboard["result"], "skipped_stale_declaration")

    def test_publisher_preserves_maintainer_edited_and_existing_onboarding_pr_branches(
        self,
    ) -> None:
        """Open onboarding PRs never force-reset maintainer commits or existing branches."""
        rec_onboard = _base_record(otel_security={"present": False, "valid": True})
        eval_onboard, _ = evaluate_repository(rec_onboard, snapshot_date="2026-12-11")
        onboard_action = plan_actions(
            {"repositories": [eval_onboard]}, include_onboarding=True
        )[0]

        # Case 1: Maintainer added a commit / security-insights.yml -> skip entirely.
        def maintainer_edited_request(
            method: str,
            path: str,
            payload: dict[str, Any] | None,
            allow_statuses: tuple[int, ...],
        ) -> tuple[int, Any]:
            if method == "GET" and "/pulls?state=open" in path:
                return 200, [{"number": 99, "html_url": "https://github.com/open-telemetry/demo-repo/pull/99"}]
            if (
                method == "GET"
                and path
                == "/repos/open-telemetry/demo-repo/contents/.github/otel-security.yaml?ref=main"
            ):
                return 404, None
            if method == "GET" and path.endswith("/pulls/99/commits?per_page=100"):
                return 200, [
                    {"author": {"login": "opentelemetrybot"}},
                    {"author": {"login": "jsuereth"}},
                ]
            raise AssertionError(f"Unexpected call when maintainer edited PR: {method} {path}")

        pub1 = GitHubPrPublisher(
            "tok",
            org="open-telemetry",
            bot_login="opentelemetrybot",
            request_fn=maintainer_edited_request,
        )
        res1 = pub1.apply(
            onboard_action,
            default_branch="main",
            now=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
        )
        self.assertEqual(res1["result"], "skipped_maintainer_edits")
        self.assertEqual(res1["pr_number"], 99)

        # Case 2: Untouched bot-only onboarding PR -> refresh PR body only, no force-reset.
        patched_prs: list[dict[str, Any]] = []

        def bot_only_open_request(
            method: str,
            path: str,
            payload: dict[str, Any] | None,
            allow_statuses: tuple[int, ...],
        ) -> tuple[int, Any]:
            if method == "GET" and "/pulls?state=open" in path:
                return 200, [{"number": 100, "html_url": "https://github.com/open-telemetry/demo-repo/pull/100"}]
            if (
                method == "GET"
                and path
                == "/repos/open-telemetry/demo-repo/contents/.github/otel-security.yaml?ref=main"
            ):
                return 404, None
            if method == "GET" and path.endswith("/pulls/100/commits?per_page=100"):
                return 200, [{"author": {"login": "opentelemetrybot"}}]
            if method == "GET" and path.endswith("/pulls/100/files?per_page=100"):
                return 200, [{"filename": ".github/otel-security.yaml"}]
            if method == "PATCH" and path == "/repos/open-telemetry/demo-repo/pulls/100":
                assert payload is not None
                patched_prs.append(payload)
                return 200, {"number": 100}
            raise AssertionError(f"Unexpected branch reset on open onboarding PR: {method} {path}")

        pub2 = GitHubPrPublisher(
            "tok",
            org="open-telemetry",
            bot_login="opentelemetrybot",
            request_fn=bot_only_open_request,
        )
        res2 = pub2.apply(
            onboard_action,
            default_branch="main",
            now=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
        )
        self.assertEqual(res2["result"], "updated")
        self.assertEqual(len(patched_prs), 1)


if __name__ == "__main__":
    unittest.main()
