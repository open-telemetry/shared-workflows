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
        "otel_security": {
            "present": True,
            "valid": True,
            "schema_version": 1,
            "commitment_level": "standard",
            "scope_description": "Covers core library.",
            "excluded_artifacts": [],
            "threat_model": "THREAT_MODEL.md",
            "attestations": {
                "attested_releases": {
                    "status": "enabled",
                    "url": "RELEASING.md",
                    "notes": "SLSA provenance and SBOM attestations.",
                },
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
            "has_release_attestation_workflow": True,
        },
        "dependency_automation": {"has_renovate": True, "has_dependabot": False},
        "attested_releases_url_exists": True,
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

    def test_attested_releases_single_flag_semantics(self) -> None:
        """Verify enabled+url, enabled without url, broken url, not_applicable, and disabled."""
        # not_applicable passes Standard without requiring a documentation URL.
        rec_na = _base_record()
        rec_na["otel_security"] = dict(
            rec_na["otel_security"],
            attestations={
                "attested_releases": {
                    "status": "not_applicable",
                    "url": None,
                    "notes": "Docs-only repo",
                }
            },
        )
        eval_na, _ = evaluate_repository(rec_na, snapshot_date="2026-12-11")
        self.assertEqual(eval_na["dashboard_status"], "passing")

        # enabled without url fails Standard.
        rec_no_url = _base_record()
        rec_no_url["otel_security"] = dict(
            rec_no_url["otel_security"],
            attestations={"attested_releases": {"status": "enabled", "url": None}},
        )
        eval_no_url, _ = evaluate_repository(rec_no_url, snapshot_date="2026-12-11")
        self.assertEqual(eval_no_url["dashboard_status"], "failing")
        self.assertIn("attested_releases", eval_no_url["failing_check_ids"])

        # enabled with nonexistent repo doc path fails Standard.
        rec_missing_doc = _base_record(attested_releases_url_exists=False)
        eval_missing, _ = evaluate_repository(
            rec_missing_doc, snapshot_date="2026-12-11"
        )
        self.assertEqual(eval_missing["dashboard_status"], "failing")
        self.assertIn("attested_releases", eval_missing["failing_check_ids"])

        # disabled fails Standard.
        rec_disabled = _base_record()
        rec_disabled["otel_security"] = dict(
            rec_disabled["otel_security"],
            attestations={"attested_releases": {"status": "disabled"}},
        )
        eval_disabled, _ = evaluate_repository(rec_disabled, snapshot_date="2026-12-11")
        self.assertEqual(eval_disabled["dashboard_status"], "failing")
        self.assertIn("attested_releases", eval_disabled["failing_check_ids"])

    def test_undeclared_missing_file_shows_red_and_plans_onboarding(self) -> None:
        """Missing otel-security.yaml yields undeclared status and an onboarding PR."""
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
        self.assertIn("#   attested_releases:", actions[0].file_content or "")

    def test_passing_repo_plans_close_if_open(self) -> None:
        """A compliant repository schedules close_if_open to clean up stale bot PRs."""
        evaluated, _ = evaluate_repository(_base_record(), snapshot_date="2026-12-11")
        actions = plan_actions({"repositories": [evaluated]}, grace_days=14)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action, "close_if_open")

    def test_elevated_requires_two_person_release_approval_with_evidence(self) -> None:
        """Elevated passes when two_person_release_approval has enabled=True and evidence."""
        rec = _base_record()
        rec["otel_security"] = dict(
            rec["otel_security"],
            commitment_level="elevated",
            attestations={
                "attested_releases": {
                    "status": "enabled",
                    "url": "RELEASING.md",
                    "notes": "SLSA provenance and SBOMs",
                },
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
            "scope:\n"
            "  description: Core SDK\n"
            "attestations:\n"
            "  attested_releases:\n"
            "    status: enabled\n"
            "    url: RELEASING.md\n"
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
        # Committed file must preserve comments, scope, and attestations.
        self.assertEqual(len(committed_content), 1)
        self.assertIn("# Maintainer notes\n", committed_content[0])
        self.assertIn("commitment_level: baseline  # target\n", committed_content[0])
        self.assertIn("description: Core SDK\n", committed_content[0])
        self.assertIn("attested_releases:\n", committed_content[0])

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
        """build_report emits summary.json, latest.json, and summary.md."""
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
            self.assertTrue((tmp_path / "out" / "latest.json").exists())
            self.assertTrue((tmp_path / "out" / "summary.md").exists())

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


if __name__ == "__main__":
    unittest.main()
