"""Evaluate collected security posture signals against commitment levels.

Vulnerability-handling SLA checks are intentionally deferred (not evaluated) in
this prototype; only public structural, metadata, and supply-chain checks run.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

from config import LEVEL_RANK, LEVELS


SCORECARD_THRESHOLD = 8.0
DEFAULT_SCORECARD_WINDOW_DAYS = 30
DEFAULT_GRACE_DAYS = 14
DEFAULT_RETENTION_DAYS = 30
STREAK_STATE_VERSION = 1
SNAPSHOT_FILENAME_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})\.json$")


def _check(
    check_id: str,
    level: str,
    title: str,
    status: str,
    detail: str,
    remediation: str | None = None,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "level": level,
        "title": title,
        "status": status,  # pass | fail | unavailable | deferred
        "detail": detail,
        "remediation": remediation,
    }


def _rolling_scorecard(
    current_score: float | None,
    previous_scores: list[dict[str, Any]],
    date_str: str,
    window_days: int = DEFAULT_SCORECARD_WINDOW_DAYS,
) -> tuple[float | None, list[dict[str, Any]]]:
    entries = [
        item
        for item in previous_scores
        if isinstance(item, dict)
        and isinstance(item.get("date"), str)
        and isinstance(item.get("score"), (int, float))
        and item["date"] != date_str
    ]
    if isinstance(current_score, (int, float)):
        entries.append({"date": date_str, "score": round(float(current_score), 2)})
    entries.sort(key=lambda item: item["date"])
    entries = entries[-window_days:]
    if not entries:
        return None, []
    return round(float(median(item["score"] for item in entries)), 2), entries


def evaluate_repository(
    record: dict[str, Any],
    *,
    snapshot_date: str,
    prior_streak: dict[str, Any] | None = None,
    scorecard_window_days: int = DEFAULT_SCORECARD_WINDOW_DAYS,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Evaluate one repository record and return (evaluated_record, updated_streak)."""
    prior = prior_streak or {}
    otel_sec = record.get("otel_security") or {}
    insights = record.get("security_insights") or {}
    readme = record.get("readme") or {}
    workflows = record.get("workflows") or {}
    scorecard = record.get("scorecard") or {}
    maintainers = record.get("maintainers") or {}
    threat_model = record.get("threat_model") or {}
    dep_auto = record.get("dependency_automation") or {}

    declared_level = (
        otel_sec.get("commitment_level")
        if otel_sec.get("present") and otel_sec.get("valid")
        else "undeclared"
    )
    if declared_level not in LEVELS:
        declared_level = "undeclared"

    checks: list[dict[str, Any]] = []

    # ---- Baseline checks ----
    # 1. otel-security.yaml valid & declares a level above undeclared
    if not otel_sec.get("present"):
        checks.append(
            _check(
                "declared_level",
                "baseline",
                "Security commitment declared",
                "fail",
                "Missing .github/otel-security.yaml.",
                "Add .github/otel-security.yaml with commitment_level set to baseline, standard, or elevated.",
            )
        )
    elif not otel_sec.get("valid"):
        checks.append(
            _check(
                "declared_level",
                "baseline",
                "Security commitment declared",
                "fail",
                "Invalid .github/otel-security.yaml: "
                + "; ".join(otel_sec.get("errors") or ["schema error"]),
                "Fix validation errors in .github/otel-security.yaml.",
            )
        )
    elif declared_level == "undeclared":
        checks.append(
            _check(
                "declared_level",
                "baseline",
                "Security commitment declared",
                "fail",
                "commitment_level is currently undeclared.",
                "Update commitment_level in .github/otel-security.yaml to baseline, standard, or elevated.",
            )
        )
    else:
        checks.append(
            _check(
                "declared_level",
                "baseline",
                "Security commitment declared",
                "pass",
                f"Declares commitment_level: {declared_level}.",
            )
        )

    # 2. Maintainers slackMemberId in community/people.yml
    if not maintainers.get("teams_available"):
        checks.append(
            _check(
                "maintainers_slack_id",
                "baseline",
                "Maintainers have slackMemberId in community/people.yml",
                "unavailable",
                "Org *-maintainers teams could not be read with the current token.",
                "Run with a GitHub App or token with read:org membership scope.",
            )
        )
    elif maintainers.get("count", 0) == 0:
        checks.append(
            _check(
                "maintainers_slack_id",
                "baseline",
                "Maintainers have slackMemberId in community/people.yml",
                "fail",
                "No *-maintainers team members found for this repository.",
                "Ensure the repository has a GitHub *-maintainers team configured.",
            )
        )
    elif maintainers.get("missing_slack_member_id"):
        missing = maintainers["missing_slack_member_id"]
        handles = ", ".join(f"@{login}" for login in missing)
        checks.append(
            _check(
                "maintainers_slack_id",
                "baseline",
                "Maintainers have slackMemberId in community/people.yml",
                "fail",
                f"Missing slackMemberId in community/people.yml for: {handles}.",
                "Add slackMemberId entries in open-telemetry/community/people.yml for all repository maintainers.",
            )
        )
    else:
        checks.append(
            _check(
                "maintainers_slack_id",
                "baseline",
                "Maintainers have slackMemberId in community/people.yml",
                "pass",
                f"All {maintainers.get('count', 0)} maintainers have slackMemberId in people.yml.",
            )
        )

    # 3. Private vulnerability reporting enabled
    pvr = record.get("private_vulnerability_reporting_enabled")
    if pvr is True:
        checks.append(
            _check(
                "private_vulnerability_reporting",
                "baseline",
                "GitHub private vulnerability reporting enabled",
                "pass",
                "Anyone with a GitHub account can submit a private security advisory.",
            )
        )
    elif pvr is False:
        checks.append(
            _check(
                "private_vulnerability_reporting",
                "baseline",
                "GitHub private vulnerability reporting enabled",
                "fail",
                "Private vulnerability reporting is disabled on this repository.",
                "Enable Private Vulnerability Reporting in repository settings (or open-telemetry/admin).",
            )
        )
    else:
        checks.append(
            _check(
                "private_vulnerability_reporting",
                "baseline",
                "GitHub private vulnerability reporting enabled",
                "unavailable",
                "Could not read private-vulnerability-reporting setting.",
            )
        )

    # 4. Public issues enabled
    if record.get("has_issues"):
        checks.append(
            _check(
                "public_issues_enabled",
                "baseline",
                "Public GitHub issues enabled",
                "pass",
                "Public issues are enabled.",
            )
        )
    else:
        checks.append(
            _check(
                "public_issues_enabled",
                "baseline",
                "Public GitHub issues enabled",
                "fail",
                "Public issues are disabled on this repository.",
                "Enable Issues in repository settings.",
            )
        )

    # 5. README.md security section pointing to security policy
    if readme.get("has_security_section") and readme.get("has_security_policy_link"):
        checks.append(
            _check(
                "readme_security_section",
                "baseline",
                "README.md security section links to security policy",
                "pass",
                "README.md includes a Security section and policy link.",
            )
        )
    elif readme.get("has_security_section"):
        checks.append(
            _check(
                "readme_security_section",
                "baseline",
                "README.md security section links to security policy",
                "fail",
                "README.md has a Security section but no link to SECURITY.md or opentelemetry.io/docs/security.",
                "Add a link to the security policy in README.md's Security section.",
            )
        )
    else:
        checks.append(
            _check(
                "readme_security_section",
                "baseline",
                "README.md security section links to security policy",
                "fail",
                "README.md does not contain a Security section.",
                "Add a Security section to README.md linking to open-telemetry/.github/SECURITY.md.",
            )
        )

    # 6. Covered artifacts/services/websites scope documented
    has_scope = bool(otel_sec.get("scope_description")) or (
        insights.get("distribution_points_count", 0) > 0
    )
    if has_scope:
        detail = (
            "Covered scope documented in .github/otel-security.yaml."
            if otel_sec.get("scope_description")
            else f"{insights.get('distribution_points_count')} distribution point(s) listed in security-insights.yml."
        )
        checks.append(
            _check(
                "scope_documented",
                "baseline",
                "Covered artifacts/services/websites explained",
                "pass",
                detail,
            )
        )
    else:
        checks.append(
            _check(
                "scope_documented",
                "baseline",
                "Covered artifacts/services/websites explained",
                "fail",
                "No scope.description in .github/otel-security.yaml or distribution-points in security-insights.yml.",
                "Add scope.description to .github/otel-security.yaml.",
            )
        )

    # ---- Standard checks ----
    # 7. GitHub Actions pinned to commit SHAs
    unpinned = workflows.get("unpinned_actions") or []
    if workflows.get("workflow_count", 0) == 0:
        checks.append(
            _check(
                "pinned_actions",
                "standard",
                "All GitHub Actions use SHA-pinned versions",
                "pass",
                "No GitHub Actions workflows present.",
            )
        )
    elif len(unpinned) == 0:
        checks.append(
            _check(
                "pinned_actions",
                "standard",
                "All GitHub Actions use SHA-pinned versions",
                "pass",
                f"All {workflows.get('total_action_uses', 0)} external action references are pinned.",
            )
        )
    else:
        sample = ", ".join(item["uses"] for item in unpinned[:3])
        extra = f" (+{len(unpinned) - 3} more)" if len(unpinned) > 3 else ""
        checks.append(
            _check(
                "pinned_actions",
                "standard",
                "All GitHub Actions use SHA-pinned versions",
                "fail",
                f"{len(unpinned)} unpinned action reference(s): {sample}{extra}.",
                "Pin all GitHub Actions `uses:` references to full 40-character commit SHAs.",
            )
        )

    # 8. OpenSSF Scorecard >= 8.0 (rolling median over window)
    rolling_score, score_history = _rolling_scorecard(
        scorecard.get("score"),
        prior.get("scorecard_history") or [],
        snapshot_date,
        window_days=scorecard_window_days,
    )
    sc_status = scorecard.get("status")
    if rolling_score is not None:
        if rolling_score >= SCORECARD_THRESHOLD:
            checks.append(
                _check(
                    "scorecard_score",
                    "standard",
                    f"OpenSSF Scorecard >= {SCORECARD_THRESHOLD:.1f}",
                    "pass",
                    f"Rolling Scorecard median is {rolling_score:.1f} (latest: {scorecard.get('score')}).",
                )
            )
        else:
            checks.append(
                _check(
                    "scorecard_score",
                    "standard",
                    f"OpenSSF Scorecard >= {SCORECARD_THRESHOLD:.1f}",
                    "fail",
                    f"Rolling Scorecard median is {rolling_score:.1f} (< {SCORECARD_THRESHOLD:.1f}; latest: {scorecard.get('score')}).",
                    "Review OpenSSF Scorecard findings and remediate low-scoring checks.",
                )
            )
    elif sc_status == "not_onboarded":
        checks.append(
            _check(
                "scorecard_score",
                "standard",
                f"OpenSSF Scorecard >= {SCORECARD_THRESHOLD:.1f}",
                "fail",
                "Repository is not onboarded to OpenSSF Scorecard (404 on api.scorecard.dev).",
                "Enable open-telemetry/shared-workflows/.github/workflows/scorecard.yml.",
            )
        )
    else:
        checks.append(
            _check(
                "scorecard_score",
                "standard",
                f"OpenSSF Scorecard >= {SCORECARD_THRESHOLD:.1f}",
                "unavailable",
                f"Scorecard data unavailable ({scorecard.get('error') or sc_status}).",
            )
        )

    # 9. Reproducible & auditable release process (self-attested)
    attestations = otel_sec.get("attestations") or {}
    repro = attestations.get("reproducible_releases") or {}
    if repro.get("documented") and repro.get("url"):
        if record.get("reproducible_releases_url_exists") is False:
            checks.append(
                _check(
                    "reproducible_releases",
                    "standard",
                    "Reproducible and auditable release process",
                    "fail",
                    f"Attested release doc path does not exist in repo: {repro.get('url')}.",
                    "Update attestations.reproducible_releases.url in .github/otel-security.yaml.",
                )
            )
        else:
            checks.append(
                _check(
                    "reproducible_releases",
                    "standard",
                    "Reproducible and auditable release process",
                    "pass",
                    f"Attested with documentation link ({repro.get('url')}).",
                )
            )
    else:
        checks.append(
            _check(
                "reproducible_releases",
                "standard",
                "Reproducible and auditable release process",
                "fail",
                "Not attested in .github/otel-security.yaml.",
                "Document reproducible release steps and set attestations.reproducible_releases in .github/otel-security.yaml.",
            )
        )

    # 10. OIDC publishing (self-attested)
    oidc = attestations.get("oidc_publishing") or {}
    oidc_status = oidc.get("status")
    if oidc_status in ("enabled", "not_applicable"):
        checks.append(
            _check(
                "oidc_publishing",
                "standard",
                "OIDC used for publishing where available",
                "pass",
                f"Attested as {oidc_status}"
                + (
                    " (workflow id-token: write detected)."
                    if workflows.get("has_oidc_permission")
                    else "."
                ),
            )
        )
    else:
        checks.append(
            _check(
                "oidc_publishing",
                "standard",
                "OIDC used for publishing where available",
                "fail",
                f"OIDC publishing status is {oidc_status or 'not attested'}.",
                "Configure OIDC trusted publishing and set attestations.oidc_publishing.status to enabled or not_applicable.",
            )
        )

    # Deferred vulnerability-handling SLA placeholder (explicitly non-blocking in prototype)
    checks.append(
        _check(
            "vulnerability_slas",
            "standard",
            "Vulnerability acknowledgment, triage, and remediation SLAs",
            "deferred",
            "Not tracked in this prototype (requires anonymized SLA bridge).",
        )
    )

    # ---- Elevated checks ----
    two_person = attestations.get("two_person_release_approval") or {}
    if two_person.get("enabled") and two_person.get("evidence"):
        checks.append(
            _check(
                "two_person_release_approval",
                "elevated",
                "Two-person release approval required",
                "pass",
                f"Attested with evidence ({two_person.get('evidence')}).",
            )
        )
    elif two_person.get("enabled"):
        checks.append(
            _check(
                "two_person_release_approval",
                "elevated",
                "Two-person release approval required",
                "fail",
                "Attested enabled but missing evidence link.",
                "Add attestations.two_person_release_approval.evidence in .github/otel-security.yaml.",
            )
        )
    else:
        checks.append(
            _check(
                "two_person_release_approval",
                "elevated",
                "Two-person release approval required",
                "fail",
                "Two-person release approval not attested.",
                "Require approval from another maintainer/approver to release and attest in .github/otel-security.yaml.",
            )
        )

    # Compute highest observed eligible level (treating `pass` as satisfied;
    # `deferred` and `unavailable` do NOT fail a level in this prototype).
    def level_failing_checks(level_name: str) -> list[dict[str, Any]]:
        target_rank = LEVEL_RANK[level_name]
        return [
            item
            for item in checks
            if LEVEL_RANK[item["level"]] <= target_rank
            and item["status"] == "fail"
        ]

    # Note: eligible_level ignores `declared_level` so the dashboard can tell
    # an undeclared repo what level it is ALREADY ready to opt into!
    def technical_failing_checks(level_name: str) -> list[dict[str, Any]]:
        target_rank = LEVEL_RANK[level_name]
        return [
            item
            for item in checks
            if item["id"] != "declared_level"
            and LEVEL_RANK[item["level"]] <= target_rank
            and item["status"] == "fail"
        ]

    observed_level = "undeclared"
    for candidate in ("baseline", "standard", "elevated"):
        if not level_failing_checks(candidate):
            observed_level = candidate
        else:
            break

    eligible_level = "undeclared"
    for candidate in ("baseline", "standard", "elevated"):
        if not technical_failing_checks(candidate):
            eligible_level = candidate
        else:
            break

    declared_failures = (
        level_failing_checks(declared_level) if declared_level != "undeclared" else []
    )
    compliant = declared_level != "undeclared" and len(declared_failures) == 0

    if declared_level == "undeclared":
        dashboard_status = "undeclared"
    elif compliant:
        dashboard_status = "passing"
    else:
        dashboard_status = "failing"

    # Update consecutive non-compliant day streak for grace period enforcement.
    prior_days = int(prior.get("consecutive_failing_days", 0))
    prior_last_date = prior.get("last_evaluated_date")
    if dashboard_status == "failing":
        if prior_last_date == snapshot_date:
            consecutive_failing_days = max(1, prior_days)
        else:
            consecutive_failing_days = prior_days + 1
        first_failing_date = prior.get("first_failing_date") or snapshot_date
    else:
        consecutive_failing_days = 0
        first_failing_date = None

    updated_streak = {
        "last_evaluated_date": snapshot_date,
        "declared_level": declared_level,
        "observed_level": observed_level,
        "consecutive_failing_days": consecutive_failing_days,
        "first_failing_date": first_failing_date,
        "scorecard_history": score_history,
    }

    informational = {
        "has_threat_model": bool(threat_model.get("present")),
        "threat_model_path": threat_model.get("path"),
        "has_security_insights": bool(insights.get("present")),
        "security_insights_path": insights.get("path"),
        "security_insights_version": insights.get("schema_version"),
        "security_insights_last_reviewed": insights.get("last_reviewed"),
        "has_zizmor": bool(workflows.get("has_zizmor")),
        "has_codeql": bool(workflows.get("has_codeql")),
        "has_scorecard_workflow": bool(workflows.get("has_scorecard_workflow")),
        "has_renovate_or_dependabot": bool(
            dep_auto.get("has_renovate") or dep_auto.get("has_dependabot")
        ),
        "scorecard_latest": scorecard.get("score"),
        "scorecard_rolling_median": rolling_score,
        "scorecard_status": sc_status,
    }

    evaluated = {
        "repository": record["repository"],
        "full_name": record["full_name"],
        "html_url": record["html_url"],
        "default_branch": record["default_branch"],
        "otel_security_present": bool(otel_sec.get("present")),
        "declared_level": declared_level,
        "observed_level": observed_level,
        "eligible_level": eligible_level,
        "compliant": compliant,
        "dashboard_status": dashboard_status,
        "consecutive_failing_days": consecutive_failing_days,
        "first_failing_date": first_failing_date,
        "failing_check_ids": [item["id"] for item in declared_failures],
        "checks": checks,
        "informational": informational,
        "maintainers_count": maintainers.get("count", 0),
        "missing_slack_member_id": list(
            maintainers.get("missing_slack_member_id") or []
        ),
    }
    return evaluated, updated_streak


def evaluate_snapshot(
    snapshot: dict[str, Any],
    *,
    streaks_state: dict[str, Any] | None = None,
    scorecard_window_days: int = DEFAULT_SCORECARD_WINDOW_DAYS,
) -> tuple[dict[str, Any], dict[str, Any]]:
    collected_at = snapshot.get("collected_at") or datetime.now(UTC).isoformat()
    snapshot_date = collected_at[:10]
    prior_repos = (streaks_state or {}).get("repositories") or {}

    evaluated_repos: list[dict[str, Any]] = []
    updated_repos: dict[str, Any] = {}
    for record in snapshot.get("repositories") or []:
        repo_name = record["repository"]
        evaluated, streak = evaluate_repository(
            record,
            snapshot_date=snapshot_date,
            prior_streak=prior_repos.get(repo_name),
            scorecard_window_days=scorecard_window_days,
        )
        evaluated_repos.append(evaluated)
        updated_repos[repo_name] = streak

    evaluated_repos.sort(key=lambda item: item["repository"].casefold())
    evaluated_snapshot = {
        "version": snapshot.get("version", 1),
        "org": snapshot.get("org", "open-telemetry"),
        "collected_at": collected_at,
        "snapshot_date": snapshot_date,
        "people_yml_loaded": snapshot.get("people_yml_loaded", False),
        "maintainer_teams_available": snapshot.get(
            "maintainer_teams_available", False
        ),
        "vulnerability_sla_tracking": snapshot.get(
            "vulnerability_sla_tracking", "deferred"
        ),
        "repository_count": len(evaluated_repos),
        "repositories": evaluated_repos,
    }
    new_streaks_state = {
        "version": STREAK_STATE_VERSION,
        "updated_at": collected_at,
        "repositories": updated_repos,
    }
    return evaluated_snapshot, new_streaks_state


def prune_old_snapshots(
    snapshots_dir: Path,
    *,
    reference_date: str,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> list[str]:
    """Delete dated snapshot files older than retention_days relative to reference_date.

    Keeps files with date >= (reference_date - (retention_days - 1) days), i.e.,
    at most `retention_days` calendar days inclusive of `reference_date`.
    Ignores files that do not match `date=YYYY-MM-DD.json`.
    """
    if retention_days <= 0 or not snapshots_dir.exists():
        return []
    ref = date.fromisoformat(reference_date)
    cutoff = ref - timedelta(days=retention_days - 1)
    pruned: list[str] = []
    for entry in sorted(snapshots_dir.iterdir()):
        if not entry.is_file():
            continue
        match = SNAPSHOT_FILENAME_RE.match(entry.name)
        if not match:
            continue
        try:
            file_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if file_date < cutoff:
            entry.unlink()
            pruned.append(entry.name)
    return pruned


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate collected security posture signals against commitment levels."
    )
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--streaks", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--scorecard-window-days",
        type=int,
        default=DEFAULT_SCORECARD_WINDOW_DAYS,
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=DEFAULT_RETENTION_DAYS,
        help="Days of dated snapshots (date=YYYY-MM-DD.json) to retain in output directory (0 disables pruning).",
    )
    args = parser.parse_args()

    snapshot = json.loads(args.input.read_text(encoding="utf-8"))
    streaks_state = (
        json.loads(args.streaks.read_text(encoding="utf-8"))
        if args.streaks.exists()
        else None
    )

    evaluated, updated_streaks = evaluate_snapshot(
        snapshot,
        streaks_state=streaks_state,
        scorecard_window_days=args.scorecard_window_days,
    )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(evaluated, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    args.streaks.parent.mkdir(parents=True, exist_ok=True)
    args.streaks.write_text(
        json.dumps(updated_streaks, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    pruned: list[str] = []
    if args.retention_days > 0 and SNAPSHOT_FILENAME_RE.match(args.output.name):
        pruned = prune_old_snapshots(
            args.output.parent,
            reference_date=evaluated["snapshot_date"],
            retention_days=args.retention_days,
        )

    counts = {
        "passing": sum(
            1 for r in evaluated["repositories"] if r["dashboard_status"] == "passing"
        ),
        "failing": sum(
            1 for r in evaluated["repositories"] if r["dashboard_status"] == "failing"
        ),
        "undeclared": sum(
            1
            for r in evaluated["repositories"]
            if r["dashboard_status"] == "undeclared"
        ),
    }
    print(
        json.dumps(
            {
                "snapshot_date": evaluated["snapshot_date"],
                "pruned_snapshots": len(pruned),
                **counts,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
