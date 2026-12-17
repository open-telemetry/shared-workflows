"""Evaluate collected security posture signals against commitment levels.

This is Stage 2 of the security posture pipeline:

    collect.py -> evaluate.py -> report.py / propose_pr.py

For every active public repository in a raw snapshot, ``evaluate.py``:

1. Runs public structural, metadata, and supply-chain checks grouped by
   commitment tier (``baseline``, ``standard``, ``elevated``).
2. Smooths OpenSSF Scorecard scores using a rolling median window stored in
   ``history/streaks.json`` so transient dependency dips do not immediately
   cause failures.
3. Computes three distinct level fields per repository:
   - ``declared_level`` — what the repo declares in ``.github/otel-security.yaml``
     (or ``undeclared`` if missing/invalid).
   - ``observed_level`` — highest level currently satisfied *including*
     ``declared_level`` (used to decide downgrade targets).
   - ``eligible_level`` — highest level whose technical/attested checks pass,
     *ignoring* ``declared_level`` (so ``undeclared`` repos can see readiness).
4. Tracks consecutive non-compliant days in ``streaks.json`` for grace-period
   enforcement before ``propose_pr.py`` opens a downgrade PR.
5. Optionally prunes dated snapshot files (``date=YYYY-MM-DD.json``) older
   than ``--retention-days`` from the output directory.

Check status semantics:
- ``pass`` — requirement is satisfied.
- ``fail`` — requirement is violated; blocks compliance for its level and above.
- ``unavailable`` — upstream signal could not be fetched (e.g., token lacked
  org team scope or Scorecard API failed); does **not** fail a level in this
  prototype.
- ``deferred`` — check is not yet implemented in this prototype (currently
  ``vulnerability_slas``, which requires an anonymized private-to-public SLA
  bridge); does **not** fail a level.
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


# Minimum rolling OpenSSF Scorecard median required for Standard and above.
SCORECARD_THRESHOLD = 8.0
DEFAULT_SCORECARD_WINDOW_DAYS = 30
DEFAULT_GRACE_DAYS = 14
DEFAULT_RETENTION_DAYS = 30
STREAK_STATE_VERSION = 1

# Matches daily evaluated snapshot filenames pruned by prune_old_snapshots().
SNAPSHOT_FILENAME_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})\.json$")


def _check(
    check_id: str,
    level: str,
    title: str,
    status: str,
    detail: str,
    remediation: str | None = None,
) -> dict[str, Any]:
    """Construct a standardized check result dictionary.

    Args:
        check_id: Stable machine identifier for the check.
        level: Commitment tier that introduces this check
            (``baseline``, ``standard``, or ``elevated``).
        title: Human-readable check name for dashboards and PR bodies.
        status: One of ``pass``, ``fail``, ``unavailable``, or ``deferred``.
        detail: Explanation of the observed state for this repository.
        remediation: Actionable fix guidance when ``status`` is not ``pass``.
    """
    return {
        "id": check_id,
        "level": level,
        "title": title,
        "status": status,
        "detail": detail,
        "remediation": remediation,
    }


def _rolling_scorecard(
    current_score: float | None,
    previous_scores: list[dict[str, Any]],
    date_str: str,
    window_days: int = DEFAULT_SCORECARD_WINDOW_DAYS,
) -> tuple[float | None, list[dict[str, Any]]]:
    """Compute a rolling median OpenSSF Scorecard score and updated history.

    Deduplicates any existing entry for ``date_str`` so re-running evaluation
    on the same day is idempotent, appends ``current_score`` when numeric,
    keeps the most recent ``window_days`` entries, and returns their median.

    Args:
        current_score: Latest Scorecard score from ``api.scorecard.dev``, or
            ``None`` if unavailable/not onboarded.
        previous_scores: Historical ``[{"date": "YYYY-MM-DD", "score": float}]``
            entries loaded from ``streaks.json``.
        date_str: Snapshot date in ``YYYY-MM-DD`` format.
        window_days: Maximum number of entries retained in the rolling window.

    Returns:
        Tuple of ``(rolling_median, updated_entries)``. ``rolling_median`` is
        ``None`` when no numeric scores are available.
    """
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


# ---------------------------------------------------------------------------
# Baseline checks
# ---------------------------------------------------------------------------


def _check_declared_level(
    otel_sec: dict[str, Any],
    declared_level: str,
) -> dict[str, Any]:
    """Verify ``.github/otel-security.yaml`` exists, is valid, and opts in."""
    if not otel_sec.get("present"):
        return _check(
            "declared_level",
            "baseline",
            "Security commitment declared",
            "fail",
            "Missing .github/otel-security.yaml.",
            "Add .github/otel-security.yaml with commitment_level set to baseline, standard, or elevated.",
        )
    if not otel_sec.get("valid"):
        errors = "; ".join(otel_sec.get("errors") or ["schema error"])
        return _check(
            "declared_level",
            "baseline",
            "Security commitment declared",
            "fail",
            f"Invalid .github/otel-security.yaml: {errors}",
            "Fix validation errors in .github/otel-security.yaml.",
        )
    if declared_level == "undeclared":
        return _check(
            "declared_level",
            "baseline",
            "Security commitment declared",
            "fail",
            "commitment_level is currently undeclared.",
            "Update commitment_level in .github/otel-security.yaml to baseline, standard, or elevated.",
        )
    return _check(
        "declared_level",
        "baseline",
        "Security commitment declared",
        "pass",
        f"Declares commitment_level: {declared_level}.",
    )


def _check_maintainers_slack_id(maintainers: dict[str, Any]) -> dict[str, Any]:
    """Verify every maintainer in ``*-maintainers`` has a ``slackMemberId``."""
    title = "Maintainers have slackMemberId in community/people.yml"
    if not maintainers.get("teams_available"):
        return _check(
            "maintainers_slack_id",
            "baseline",
            title,
            "unavailable",
            "Org *-maintainers teams could not be read with the current token.",
            "Run with a GitHub App or token with read:org membership scope.",
        )
    if maintainers.get("count", 0) == 0:
        return _check(
            "maintainers_slack_id",
            "baseline",
            title,
            "fail",
            "No *-maintainers team members found for this repository.",
            "Ensure the repository has a GitHub *-maintainers team configured.",
        )
    missing = maintainers.get("missing_slack_member_id")
    if missing:
        handles = ", ".join(f"@{login}" for login in missing)
        return _check(
            "maintainers_slack_id",
            "baseline",
            title,
            "fail",
            f"Missing slackMemberId in community/people.yml for: {handles}.",
            "Add slackMemberId entries in open-telemetry/community/people.yml for all repository maintainers.",
        )
    return _check(
        "maintainers_slack_id",
        "baseline",
        title,
        "pass",
        f"All {maintainers.get('count', 0)} maintainers have slackMemberId in people.yml.",
    )


def _check_private_vulnerability_reporting(record: dict[str, Any]) -> dict[str, Any]:
    """Verify GitHub Private Vulnerability Reporting is enabled on the repo."""
    title = "GitHub private vulnerability reporting enabled"
    pvr = record.get("private_vulnerability_reporting_enabled")
    if pvr is True:
        return _check(
            "private_vulnerability_reporting",
            "baseline",
            title,
            "pass",
            "Anyone with a GitHub account can submit a private security advisory.",
        )
    if pvr is False:
        return _check(
            "private_vulnerability_reporting",
            "baseline",
            title,
            "fail",
            "Private vulnerability reporting is disabled on this repository.",
            "Enable Private Vulnerability Reporting in repository settings (or open-telemetry/admin).",
        )
    return _check(
        "private_vulnerability_reporting",
        "baseline",
        title,
        "unavailable",
        "Could not read private-vulnerability-reporting setting.",
    )


def _check_public_issues_enabled(record: dict[str, Any]) -> dict[str, Any]:
    """Verify public GitHub Issues are enabled on the repository."""
    title = "Public GitHub issues enabled"
    if record.get("has_issues"):
        return _check(
            "public_issues_enabled",
            "baseline",
            title,
            "pass",
            "Public issues are enabled.",
        )
    return _check(
        "public_issues_enabled",
        "baseline",
        title,
        "fail",
        "Public issues are disabled on this repository.",
        "Enable Issues in repository settings.",
    )


def _check_readme_security_section(readme: dict[str, Any]) -> dict[str, Any]:
    """Verify ``README.md`` has a Security heading and a policy link."""
    title = "README.md security section links to security policy"
    if readme.get("has_security_section") and readme.get("has_security_policy_link"):
        return _check(
            "readme_security_section",
            "baseline",
            title,
            "pass",
            "README.md includes a Security section and policy link.",
        )
    if readme.get("has_security_section"):
        return _check(
            "readme_security_section",
            "baseline",
            title,
            "fail",
            "README.md has a Security section but no link to SECURITY.md or opentelemetry.io/docs/security.",
            "Add a link to the security policy in README.md's Security section.",
        )
    return _check(
        "readme_security_section",
        "baseline",
        title,
        "fail",
        "README.md does not contain a Security section.",
        "Add a Security section to README.md linking to open-telemetry/.github/SECURITY.md.",
    )


def _check_scope_documented(
    otel_sec: dict[str, Any],
    insights: dict[str, Any],
) -> dict[str, Any]:
    """Verify covered artifacts are explained via otel-security.yaml or Security Insights."""
    title = "Covered artifacts/services/websites explained"
    has_scope_desc = bool(otel_sec.get("scope_description"))
    dist_points = insights.get("distribution_points_count", 0)
    if has_scope_desc or dist_points > 0:
        detail = (
            "Covered scope documented in .github/otel-security.yaml."
            if has_scope_desc
            else f"{dist_points} distribution point(s) listed in security-insights.yml."
        )
        return _check("scope_documented", "baseline", title, "pass", detail)
    return _check(
        "scope_documented",
        "baseline",
        title,
        "fail",
        "No scope.description in .github/otel-security.yaml or distribution-points in security-insights.yml.",
        "Add scope.description to .github/otel-security.yaml.",
    )


# ---------------------------------------------------------------------------
# Standard checks
# ---------------------------------------------------------------------------


def _check_pinned_actions(workflows: dict[str, Any]) -> dict[str, Any]:
    """Verify all external GitHub Actions ``uses:`` references are SHA-pinned."""
    title = "All GitHub Actions use SHA-pinned versions"
    unpinned = workflows.get("unpinned_actions") or []
    if workflows.get("workflow_count", 0) == 0:
        return _check(
            "pinned_actions",
            "standard",
            title,
            "pass",
            "No GitHub Actions workflows present.",
        )
    if not unpinned:
        return _check(
            "pinned_actions",
            "standard",
            title,
            "pass",
            f"All {workflows.get('total_action_uses', 0)} external action references are pinned.",
        )
    sample = ", ".join(item["uses"] for item in unpinned[:3])
    extra = f" (+{len(unpinned) - 3} more)" if len(unpinned) > 3 else ""
    return _check(
        "pinned_actions",
        "standard",
        title,
        "fail",
        f"{len(unpinned)} unpinned action reference(s): {sample}{extra}.",
        "Pin all GitHub Actions `uses:` references to full 40-character commit SHAs.",
    )


def _check_scorecard_score(
    scorecard: dict[str, Any],
    rolling_score: float | None,
) -> dict[str, Any]:
    """Verify rolling OpenSSF Scorecard median meets ``SCORECARD_THRESHOLD``."""
    title = f"OpenSSF Scorecard >= {SCORECARD_THRESHOLD:.1f}"
    sc_status = scorecard.get("status")
    if rolling_score is not None:
        if rolling_score >= SCORECARD_THRESHOLD:
            return _check(
                "scorecard_score",
                "standard",
                title,
                "pass",
                f"Rolling Scorecard median is {rolling_score:.1f} (latest: {scorecard.get('score')}).",
            )
        return _check(
            "scorecard_score",
            "standard",
            title,
            "fail",
            f"Rolling Scorecard median is {rolling_score:.1f} (< {SCORECARD_THRESHOLD:.1f}; latest: {scorecard.get('score')}).",
            "Review OpenSSF Scorecard findings and remediate low-scoring checks.",
        )
    if sc_status == "not_onboarded":
        return _check(
            "scorecard_score",
            "standard",
            title,
            "fail",
            "Repository is not onboarded to OpenSSF Scorecard (404 on api.scorecard.dev).",
            "Enable open-telemetry/shared-workflows/.github/workflows/scorecard.yml.",
        )
    return _check(
        "scorecard_score",
        "standard",
        title,
        "unavailable",
        f"Scorecard data unavailable ({scorecard.get('error') or sc_status}).",
    )


def _check_attested_releases(
    record: dict[str, Any],
    workflows: dict[str, Any],
    attestations: dict[str, Any],
) -> dict[str, Any]:
    """Verify release artifacts are attested with verification docs (or ``not_applicable``).

    Satisfied when ``attestations.attested_releases.status`` is:
    - ``"enabled"`` with a valid ``url`` pointing to release verification /
      reproducibility documentation (e.g., ``gh attestation verify``, Cosign,
      and SBOM verification instructions), OR
    - ``"not_applicable"`` for repositories that do not publish consumer-facing
      release artifacts.
    """
    title = "Attested releases with verification docs"
    attested = attestations.get("attested_releases") or {}
    status = attested.get("status")
    doc_url = attested.get("url")
    notes = attested.get("notes")

    if status == "not_applicable":
        detail = "Attested as not_applicable (no consumer-facing release artifacts published)."
        if notes:
            detail = f"Attested as not_applicable ({notes})."
        return _check("attested_releases", "standard", title, "pass", detail)

    if status == "enabled":
        if not doc_url:
            return _check(
                "attested_releases",
                "standard",
                title,
                "fail",
                "Attested releases enabled but missing verification/release documentation URL.",
                "Add attestations.attested_releases.url in .github/otel-security.yaml pointing to verification/release instructions.",
            )
        if record.get("attested_releases_url_exists") is False:
            return _check(
                "attested_releases",
                "standard",
                title,
                "fail",
                f"Attested release documentation path does not exist in repo: {doc_url}.",
                "Update attestations.attested_releases.url in .github/otel-security.yaml.",
            )
        workflow_hint = (
            " (release attestation workflow detected)."
            if workflows.get("has_release_attestation_workflow")
            else "."
        )
        return _check(
            "attested_releases",
            "standard",
            title,
            "pass",
            f"Attested as enabled with documentation link ({doc_url}){workflow_hint}",
        )

    return _check(
        "attested_releases",
        "standard",
        title,
        "fail",
        f"Attested releases status is {status or 'not attested'}.",
        "Publish provenance/SBOM attestations with verification docs and set attestations.attested_releases.status to enabled (or not_applicable) in .github/otel-security.yaml.",
    )


def _check_vulnerability_slas() -> dict[str, Any]:
    """Return the non-blocking placeholder check for deferred vulnerability SLAs."""
    return _check(
        "vulnerability_slas",
        "standard",
        "Vulnerability acknowledgment, triage, and remediation SLAs",
        "deferred",
        "Not tracked in this prototype (requires anonymized SLA bridge).",
    )


# ---------------------------------------------------------------------------
# Elevated checks
# ---------------------------------------------------------------------------


def _check_two_person_release_approval(
    attestations: dict[str, Any],
) -> dict[str, Any]:
    """Verify two-person release approval is attested with supporting evidence."""
    title = "Two-person release approval required"
    two_person = attestations.get("two_person_release_approval") or {}
    if two_person.get("enabled") and two_person.get("evidence"):
        return _check(
            "two_person_release_approval",
            "elevated",
            title,
            "pass",
            f"Attested with evidence ({two_person.get('evidence')}).",
        )
    if two_person.get("enabled"):
        return _check(
            "two_person_release_approval",
            "elevated",
            title,
            "fail",
            "Attested enabled but missing evidence link.",
            "Add attestations.two_person_release_approval.evidence in .github/otel-security.yaml.",
        )
    return _check(
        "two_person_release_approval",
        "elevated",
        title,
        "fail",
        "Two-person release approval not attested.",
        "Require approval from another maintainer/approver to release and attest in .github/otel-security.yaml.",
    )


# ---------------------------------------------------------------------------
# Level, streak, and informational aggregation
# ---------------------------------------------------------------------------


def _failing_checks_for_level(
    checks: list[dict[str, Any]],
    level_name: str,
    *,
    ignore_declared_level: bool = False,
) -> list[dict[str, Any]]:
    """Return all checks with ``status == 'fail'`` at or below ``level_name``.

    ``unavailable`` and ``deferred`` checks are intentionally excluded so
    missing external data or unimplemented SLA checks do not cause false fails.
    """
    target_rank = LEVEL_RANK[level_name]
    return [
        item
        for item in checks
        if (not ignore_declared_level or item["id"] != "declared_level")
        and LEVEL_RANK[item["level"]] <= target_rank
        and item["status"] == "fail"
    ]


def _highest_passing_level(
    checks: list[dict[str, Any]],
    *,
    ignore_declared_level: bool = False,
) -> str:
    """Walk commitment levels upward and return the highest with zero failures."""
    achieved = "undeclared"
    for candidate in ("baseline", "standard", "elevated"):
        if not _failing_checks_for_level(
            checks, candidate, ignore_declared_level=ignore_declared_level
        ):
            achieved = candidate
        else:
            break
    return achieved


def _update_failing_streak(
    prior: dict[str, Any],
    dashboard_status: str,
    snapshot_date: str,
) -> tuple[int, str | None]:
    """Advance or reset a repository's consecutive non-compliant day counter.

    Re-evaluating on the same ``snapshot_date`` is idempotent (the streak count
    is not incremented twice for the same day).
    """
    if dashboard_status != "failing":
        return 0, None

    prior_days = int(prior.get("consecutive_failing_days", 0))
    prior_last_date = prior.get("last_evaluated_date")
    if prior_last_date == snapshot_date:
        consecutive_days = max(1, prior_days)
    else:
        consecutive_days = prior_days + 1
    first_failing_date = prior.get("first_failing_date") or snapshot_date
    return consecutive_days, first_failing_date


def _build_informational_summary(
    *,
    threat_model: dict[str, Any],
    insights: dict[str, Any],
    workflows: dict[str, Any],
    dep_auto: dict[str, Any],
    scorecard: dict[str, Any],
    rolling_score: float | None,
) -> dict[str, Any]:
    """Assemble non-gating informational security posture indicators."""
    return {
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
        "scorecard_status": scorecard.get("status"),
    }


def evaluate_repository(
    record: dict[str, Any],
    *,
    snapshot_date: str,
    prior_streak: dict[str, Any] | None = None,
    scorecard_window_days: int = DEFAULT_SCORECARD_WINDOW_DAYS,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Evaluate one collected repository record against all commitment levels.

    Args:
        record: Raw per-repository dictionary produced by ``collect.py``.
        snapshot_date: Snapshot date (``YYYY-MM-DD``) used for Scorecard
            history and consecutive-failure tracking.
        prior_streak: Previous streak entry for this repository from
            ``streaks.json``, or ``None`` if evaluating for the first time.
        scorecard_window_days: Rolling Scorecard window length in entries.

    Returns:
        Tuple of ``(evaluated_record, updated_streak)`` ready to store in the
        daily evaluated snapshot and ``history/streaks.json`` respectively.
    """
    prior = prior_streak or {}
    otel_sec = record.get("otel_security") or {}
    insights = record.get("security_insights") or {}
    readme = record.get("readme") or {}
    workflows = record.get("workflows") or {}
    scorecard = record.get("scorecard") or {}
    maintainers = record.get("maintainers") or {}
    threat_model = record.get("threat_model") or {}
    dep_auto = record.get("dependency_automation") or {}
    attestations = otel_sec.get("attestations") or {}

    declared_level = (
        otel_sec.get("commitment_level")
        if otel_sec.get("present") and otel_sec.get("valid")
        else "undeclared"
    )
    if declared_level not in LEVELS:
        declared_level = "undeclared"

    rolling_score, score_history = _rolling_scorecard(
        scorecard.get("score"),
        prior.get("scorecard_history") or [],
        snapshot_date,
        window_days=scorecard_window_days,
    )

    checks = [
        # Baseline checks
        _check_declared_level(otel_sec, declared_level),
        _check_maintainers_slack_id(maintainers),
        _check_private_vulnerability_reporting(record),
        _check_public_issues_enabled(record),
        _check_readme_security_section(readme),
        _check_scope_documented(otel_sec, insights),
        # Standard checks
        _check_pinned_actions(workflows),
        _check_scorecard_score(scorecard, rolling_score),
        _check_attested_releases(record, workflows, attestations),
        _check_vulnerability_slas(),
        # Elevated checks
        _check_two_person_release_approval(attestations),
    ]

    # observed_level requires declared_level to pass; eligible_level ignores it
    # so undeclared repos can see which level they are already ready to adopt.
    observed_level = _highest_passing_level(checks, ignore_declared_level=False)
    eligible_level = _highest_passing_level(checks, ignore_declared_level=True)

    declared_failures = (
        _failing_checks_for_level(checks, declared_level)
        if declared_level != "undeclared"
        else []
    )
    compliant = declared_level != "undeclared" and len(declared_failures) == 0

    if declared_level == "undeclared":
        dashboard_status = "undeclared"
    elif compliant:
        dashboard_status = "passing"
    else:
        dashboard_status = "failing"

    consecutive_failing_days, first_failing_date = _update_failing_streak(
        prior, dashboard_status, snapshot_date
    )

    updated_streak = {
        "last_evaluated_date": snapshot_date,
        "declared_level": declared_level,
        "observed_level": observed_level,
        "consecutive_failing_days": consecutive_failing_days,
        "first_failing_date": first_failing_date,
        "scorecard_history": score_history,
    }

    informational = _build_informational_summary(
        threat_model=threat_model,
        insights=insights,
        workflows=workflows,
        dep_auto=dep_auto,
        scorecard=scorecard,
        rolling_score=rolling_score,
    )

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
    """Evaluate every repository in a raw snapshot and update streak state.

    Args:
        snapshot: Raw organization snapshot JSON produced by ``collect.py``.
        streaks_state: Prior contents of ``history/streaks.json``, or ``None``.
        scorecard_window_days: Rolling Scorecard median window size.

    Returns:
        Tuple of ``(evaluated_snapshot, new_streaks_state)``.
    """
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
    """Delete dated snapshot files older than ``retention_days``.

    Keeps files with ``date >= (reference_date - (retention_days - 1) days)``,
    i.e., at most ``retention_days`` calendar days inclusive of
    ``reference_date``. Unrelated files that do not match
    ``date=YYYY-MM-DD.json`` are left untouched.

    Args:
        snapshots_dir: Directory containing dated snapshot JSON files.
        reference_date: Current snapshot date in ``YYYY-MM-DD`` format.
        retention_days: Inclusive number of days to keep. Values ``<= 0``
            disable pruning.

    Returns:
        Sorted list of filenames deleted from ``snapshots_dir``.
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
    """CLI entrypoint for evaluating snapshots and updating streak state."""
    parser = argparse.ArgumentParser(
        description="Evaluate collected security posture signals against commitment levels."
    )
    parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Path to raw snapshot JSON emitted by collect.py.",
    )
    parser.add_argument(
        "--streaks",
        type=Path,
        required=True,
        help="Path to persistent streaks.json state file (read if present, then overwritten).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Destination path for the evaluated snapshot JSON.",
    )
    parser.add_argument(
        "--scorecard-window-days",
        type=int,
        default=DEFAULT_SCORECARD_WINDOW_DAYS,
        help="Number of Scorecard observations kept for the rolling median.",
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
        status: sum(
            1
            for repo in evaluated["repositories"]
            if repo["dashboard_status"] == status
        )
        for status in ("passing", "failing", "undeclared")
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
