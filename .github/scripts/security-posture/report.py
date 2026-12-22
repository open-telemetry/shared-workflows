"""Build dashboard JSON artifacts and a Markdown summary from evaluated data.

This is Stage 3 of the security posture pipeline:

    collect.py -> evaluate.py -> report.py

Given a daily evaluated snapshot JSON file, ``report.py`` writes three files
into ``--output-dir``:

- ``summary.json`` — org-wide counts by compliance status, commitment level,
  and informational indicator adoption.
- ``latest.json`` — combined summary and per-repository array loaded by the
  static dashboard in ``security-posture/dashboard/``.
- ``summary.md`` — human-readable Markdown table appended to the GitHub
  Actions step summary and committed to the data branch.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from config import LEVELS


REPORT_VERSION = 1

# Boolean keys inside each repository's `informational` block to aggregate
# across the organization in summary.json.
INFORMATIONAL_BOOLEAN_FIELDS = (
    "has_threat_model",
    "has_security_insights",
    "has_zizmor",
    "has_codeql",
    "has_scorecard_workflow",
    "has_renovate_or_dependabot",
)


def build_summary(evaluated: dict[str, Any]) -> dict[str, Any]:
    """Compute org-wide aggregate counts from an evaluated posture snapshot.

    Args:
        evaluated: Evaluated snapshot dictionary emitted by ``evaluate.py``.

    Returns:
        Summary dictionary suitable for writing to ``summary.json`` and
        embedding in ``latest.json``.
    """
    repos = evaluated.get("repositories") or []
    declared_counts = Counter(repo["declared_level"] for repo in repos)
    observed_counts = Counter(repo["observed_level"] for repo in repos)
    eligible_counts = Counter(repo["eligible_level"] for repo in repos)
    status_counts = Counter(repo["dashboard_status"] for repo in repos)
    review_tier_counts = Counter(
        (repo.get("informational") or {}).get(
            "main_branch_required_reviews_status", "unknown"
        )
        for repo in repos
    )

    informational_counts = {
        field: sum(
            1 for repo in repos if (repo.get("informational") or {}).get(field)
        )
        for field in INFORMATIONAL_BOOLEAN_FIELDS
    }

    return {
        "version": REPORT_VERSION,
        "org": evaluated.get("org", "open-telemetry"),
        "collected_at": evaluated.get("collected_at"),
        "snapshot_date": evaluated.get("snapshot_date"),
        "repository_count": len(repos),
        "maintainer_teams_available": evaluated.get(
            "maintainer_teams_available", False
        ),
        "vulnerability_sla_tracking": evaluated.get(
            "vulnerability_sla_tracking", "deferred"
        ),
        "by_status": {
            "passing": status_counts.get("passing", 0),
            "failing": status_counts.get("failing", 0),
            "undeclared": status_counts.get("undeclared", 0),
        },
        "by_declared_level": {
            level: declared_counts.get(level, 0) for level in LEVELS
        },
        "by_observed_level": {
            level: observed_counts.get(level, 0) for level in LEVELS
        },
        "by_eligible_level": {
            level: eligible_counts.get(level, 0) for level in LEVELS
        },
        "by_main_branch_reviews": {
            "green": review_tier_counts.get("green", 0),
            "yellow": review_tier_counts.get("yellow", 0),
            "red": review_tier_counts.get("red", 0),
            "unknown": review_tier_counts.get("unknown", 0),
        },
        "informational": informational_counts,
    }


def _format_security_insights_cell(info: dict[str, Any]) -> str:
    """Format the Security Insights table cell (e.g., ``v2.0.0``, ``yes``, or ``no``)."""
    if not info.get("has_security_insights"):
        return "no"
    version = info.get("security_insights_version")
    return f"v{version}" if version else "yes"


def _format_main_reviews_cell(info: dict[str, Any]) -> str:
    """Format the main-branch required approving reviews cell (0=red, 1=yellow, 2+=green)."""
    count = info.get("main_branch_required_approving_review_count")
    tier = info.get("main_branch_required_reviews_status")
    if isinstance(count, int) and not isinstance(count, bool) and tier in (
        "red",
        "yellow",
        "green",
    ):
        return f"`{count}` ({tier})"
    return "-"


def render_markdown_summary(
    evaluated: dict[str, Any],
    summary: dict[str, Any],
) -> str:
    """Render an org-wide Markdown summary and per-repository posture table.

    Args:
        evaluated: Evaluated snapshot dictionary emitted by ``evaluate.py``.
        summary: Aggregate summary dictionary returned by ``build_summary``.

    Returns:
        GitHub-flavored Markdown string ending with a trailing newline.
    """
    repos = evaluated.get("repositories") or []
    repo_count = summary["repository_count"]
    by_status = summary["by_status"]
    by_reviews = summary.get("by_main_branch_reviews") or {}
    info_totals = summary["informational"]

    lines = [
        "# OpenTelemetry Security Posture Summary",
        "",
        f"- **Collected at:** `{summary['collected_at']}`",
        f"- **Active public repositories:** {repo_count}",
        f"- **Passing:** {by_status['passing']} | "
        f"**Failing (drift):** {by_status['failing']} | "
        f"**Undeclared:** {by_status['undeclared']}",
        f"- **Main branch required reviews:** "
        f"{by_reviews.get('green', 0)} green (2+) | "
        f"{by_reviews.get('yellow', 0)} yellow (1) | "
        f"{by_reviews.get('red', 0)} red (0)",
        f"- **Threat models (`THREAT_MODEL.md` / self-assessment):** {info_totals['has_threat_model']}/{repo_count}",
        f"- **OpenSSF Security Insights:** {info_totals['has_security_insights']}/{repo_count}",
        f"- **Vulnerability SLA tracking:** `{summary['vulnerability_sla_tracking']}`",
        "",
        "| Repository | Declared | Status | Eligible (public checks) | Scorecard | Main Reviews | Threat Model | Security Insights | Zizmor |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    for repo in repos:
        info = repo.get("informational") or {}
        score = info.get("scorecard_rolling_median")
        score_str = f"{score:.1f}" if isinstance(score, (int, float)) else "-"
        main_reviews = _format_main_reviews_cell(info)
        threat_model = "yes" if info.get("has_threat_model") else "no"
        security_insights = _format_security_insights_cell(info)
        zizmor = "yes" if info.get("has_zizmor") else "no"
        status = repo["dashboard_status"]

        lines.append(
            f"| [{repo['repository']}]({repo['html_url']}) "
            f"| `{repo['declared_level']}` "
            f"| `{status}` "
            f"| `{repo['eligible_level']}` "
            f"| {score_str} "
            f"| {main_reviews} "
            f"| {threat_model} "
            f"| {security_insights} "
            f"| {zizmor} |"
        )

    lines.append("")
    return "\n".join(lines)


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Write compact sorted JSON atomically via a temporary sibling file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp")
    tmp.write_text(
        json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def build_report(
    evaluated_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Generate ``summary.json``, ``latest.json``, and ``summary.md``.

    Args:
        evaluated_path: Path to an evaluated snapshot JSON file from
            ``evaluate.py``.
        output_dir: Destination directory for generated report artifacts.

    Returns:
        The computed org-wide summary dictionary.
    """
    evaluated = json.loads(evaluated_path.read_text(encoding="utf-8"))
    summary = build_summary(evaluated)
    markdown = render_markdown_summary(evaluated, summary)

    output_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(output_dir / "summary.json", summary)
    _atomic_write_json(
        output_dir / "latest.json",
        {
            "version": REPORT_VERSION,
            "summary": summary,
            "repositories": evaluated.get("repositories") or [],
        },
    )
    (output_dir / "summary.md").write_text(markdown, encoding="utf-8")
    return summary


def main() -> None:
    """CLI entrypoint for building dashboard and Markdown reports."""
    parser = argparse.ArgumentParser(
        description="Build security posture dashboard JSON and Markdown reports."
    )
    parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Path to the evaluated snapshot JSON produced by evaluate.py.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory where summary.json, latest.json, and summary.md are written.",
    )
    args = parser.parse_args()

    summary = build_report(args.input, args.output_dir)
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
