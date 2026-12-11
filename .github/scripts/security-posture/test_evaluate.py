import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from evaluate import evaluate_repository, evaluate_snapshot, prune_old_snapshots
from propose_pr import in_cooldown, plan_actions
from report import build_report


def _base_record(**overrides):
    record = {
        "repository": "demo-repo",
        "full_name": "open-telemetry/demo-repo",
        "html_url": "https://github.com/open-telemetry/demo-repo",
        "default_branch": "main",
        "has_issues": True,
        "private_vulnerability_reporting_enabled": True,
        "otel_security": {
            "present": True,
            "valid": True,
            "schema_version": 1,
            "commitment_level": "standard",
            "scope_description": "Covers core library.",
            "excluded_artifacts": [],
            "threat_model": "THREAT_MODEL.md",
            "attestations": {
                "reproducible_releases": {"documented": True, "url": "RELEASING.md"},
                "oidc_publishing": {"status": "enabled", "notes": "OIDC"},
                "two_person_release_approval": {"enabled": False, "evidence": None},
            },
            "errors": [],
        },
        "security_insights": {"present": False, "distribution_points_count": 0},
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
            "has_oidc_permission": True,
        },
        "dependency_automation": {"has_renovate": True, "has_dependabot": False},
        "reproducible_releases_url_exists": True,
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
    def test_standard_passing_repo(self) -> None:
        evaluated, streak = evaluate_repository(
            _base_record(), snapshot_date="2026-12-11"
        )
        self.assertEqual(evaluated["declared_level"], "standard")
        self.assertEqual(evaluated["observed_level"], "standard")
        self.assertEqual(evaluated["dashboard_status"], "passing")
        self.assertTrue(evaluated["compliant"])
        self.assertEqual(streak["consecutive_failing_days"], 0)

    def test_undeclared_missing_file_shows_red_and_plans_onboarding(self) -> None:
        rec = _base_record(otel_security={"present": False, "valid": True})
        evaluated, _ = evaluate_repository(rec, snapshot_date="2026-12-11")
        self.assertEqual(evaluated["dashboard_status"], "undeclared")
        self.assertEqual(evaluated["declared_level"], "undeclared")
        self.assertEqual(evaluated["eligible_level"], "undeclared")

        # When security-insights.yml supplies distribution-points, repo is eligible for baseline.
        rec_with_insights = _base_record(
            otel_security={"present": False, "valid": True},
            security_insights={"present": True, "distribution_points_count": 2},
        )
        eval_with_insights, _ = evaluate_repository(
            rec_with_insights, snapshot_date="2026-12-11"
        )
        self.assertEqual(eval_with_insights["eligible_level"], "baseline")

        actions = plan_actions(
            {"repositories": [evaluated]}, grace_days=14, include_onboarding=True
        )
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, "onboard")
        self.assertIn("commitment_level: undeclared", actions[0].file_content or "")

    def test_passing_repo_plans_close_if_open(self) -> None:
        evaluated, _ = evaluate_repository(_base_record(), snapshot_date="2026-12-11")
        actions = plan_actions({"repositories": [evaluated]}, grace_days=14)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, "close_if_open")

    def test_elevated_requires_two_person_release_approval_with_evidence(self) -> None:
        rec = _base_record()
        rec["otel_security"] = dict(
            rec["otel_security"],
            commitment_level="elevated",
            attestations={
                "reproducible_releases": {"documented": True, "url": "RELEASING.md"},
                "oidc_publishing": {"status": "enabled", "notes": "OIDC"},
                "two_person_release_approval": {
                    "enabled": True,
                    "evidence": "RELEASING.md",
                },
            },
        )
        evaluated, _ = evaluate_repository(rec, snapshot_date="2026-12-11")
        self.assertEqual(evaluated["observed_level"], "elevated")
        self.assertEqual(evaluated["dashboard_status"], "passing")

    def test_scorecard_rolling_median_smooths_transient_dip(self) -> None:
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
        # Median of [7.4, 8.2, 8.3, 8.4] is 8.25 -> still passes!
        self.assertEqual(evaluated["dashboard_status"], "passing")
        self.assertEqual(streak["consecutive_failing_days"], 0)

    def test_sustained_failure_triggers_downgrade_pr_after_grace_period(self) -> None:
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

    def test_cooldown_detects_recent_unmerged_close(self) -> None:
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
            eval_file.write_text(
                __import__("json").dumps(evaluated), encoding="utf-8"
            )
            summary = build_report(eval_file, tmp_path / "out")
            self.assertEqual(summary["by_status"]["passing"], 1)
            self.assertTrue((tmp_path / "out" / "latest.json").exists())
            self.assertTrue((tmp_path / "out" / "summary.md").exists())

    def test_prune_old_snapshots_enforces_30_day_retention(self) -> None:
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
        with tempfile.TemporaryDirectory() as tmp:
            snaps = Path(tmp)
            (snaps / "date=2020-01-01.json").write_text("{}", encoding="utf-8")
            pruned = prune_old_snapshots(
                snaps, reference_date="2026-12-11", retention_days=0
            )
            self.assertEqual(pruned, [])
            self.assertTrue((snaps / "date=2020-01-01.json").exists())


if __name__ == "__main__":
    unittest.main()
