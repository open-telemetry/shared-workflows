"""Build dashboard JSON artifacts and a Markdown summary from evaluated data."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from config import LEVELS


REPORT_VERSION = 1


def build_summary(evaluated: dict[str, Any]) -> dict[str, Any]:
    repos = evaluated.get("repositories") or []
    declared_counts = Counter(repo["declared_level"] for repo in repos)
    observed_counts = Counter(repo["observed_level"] for repo in repos)
    eligible_counts = Counter(repo["eligible_level"] for repo in repos)
    status_counts = Counter(repo["dashboard_status"] for repo in repos)

    informational_counts = {
        "has_threat_model": sum(
            1 for r in repos if (r.get("informational") or {}).get("has_threat_model")
        ),
        "has_security_insights": sum(
            1
            for r in repos
            if (r.get("informational") or {}).get("has_security_insights")
        ),
        "has_zizmor": sum(
            1 for r in repos if (r.get("informational") or {}).get("has_zizmor")
        ),
        "has_codeql": sum(
            1 for r in repos if (r.get("informational") or {}).get("has_codeql")
        ),
        "has_scorecard_workflow": sum(
            1
            for r in repos
            if (r.get("informational") or {}).get("has_scorecard_workflow")
        ),
        "has_renovate_or_dependabot": sum(
            1
            for r in repos
            if (r.get("informational") or {}).get("has_renovate_or_dependabot")
        ),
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
        "informational": informational_counts,
    }


def render_markdown_summary(
    evaluated: dict[str, Any],
    summary: dict[str, Any],
) -> str:
    repos = evaluated.get("repositories") or []
    lines = [
        "# OpenTelemetry Security Posture Summary",
        "",
        f"- **Collected at:** `{summary['collected_at']}`",
        f"- **Active public repositories:** {summary['repository_count']}",
        f"- **Passing:** {summary['by_status']['passing']} | "
        f"**Failing (drift):** {summary['by_status']['failing']} | "
        f"**Undeclared:** {summary['by_status']['undeclared']}",
        f"- **Threat models (`THREAT_MODEL.md`):** {summary['informational']['has_threat_model']}/{summary['repository_count']}",
        f"- **OpenSSF Security Insights:** {summary['informational']['has_security_insights']}/{summary['repository_count']}",
        f"- **Vulnerability SLA tracking:** `{summary['vulnerability_sla_tracking']}`",
        "",
        "| Repository | Declared | Status | Eligible (public checks) | Scorecard | Threat Model | Security Insights | Zizmor |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    for repo in repos:
        info = repo.get("informational") or {}
        score = info.get("scorecard_rolling_median")
        score_str = f"{score:.1f}" if isinstance(score, (int, float)) else "-"
        tm = "yes" if info.get("has_threat_model") else "no"
        si = (
            f"v{info['security_insights_version']}"
            if info.get("has_security_insights")
            and info.get("security_insights_version")
            else ("yes" if info.get("has_security_insights") else "no")
        )
        zizmor = "yes" if info.get("has_zizmor") else "no"
        status = repo["dashboard_status"]
        lines.append(
            f"| [{repo['repository']}]({repo['html_url']}) "
            f"| `{repo['declared_level']}` "
            f"| `{status}` "
            f"| `{repo['eligible_level']}` "
            f"| {score_str} "
            f"| {tm} "
            f"| {si} "
            f"| {zizmor} |"
        )

    lines.append("")
    return "\n".join(lines)


def _atomic_write_json(path: Path, payload: Any) -> None:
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
    parser = argparse.ArgumentParser(
        description="Build security posture dashboard JSON and Markdown reports."
    )
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    summary = build_report(args.input, args.output_dir)
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
