"""Resolve an OpenTelemetry PR URL before creating target repository tokens."""

import json
import os
import re
from pathlib import Path


def review_target(pr_url: str) -> tuple[str, int]:
    match = re.fullmatch(
        r"https://github\.com/open-telemetry/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?",
        pr_url,
        flags=re.IGNORECASE | re.ASCII,
    )
    if not match or match[1] in (".", ".."):
        raise ValueError("Expected a GitHub PR URL: https://github.com/open-telemetry/REPO/pull/NUMBER")
    return match[1].lower(), int(match[2])


def main() -> None:
    name, pr = review_target(os.environ["PR_URL"])
    if not re.fullmatch(r"[0-9a-f]{40}", os.environ["PR_HEAD"]):
        raise ValueError("Expected a full PR head SHA")
    if not re.fullmatch(r"auto|[1-9][0-9]*", os.environ["PR_REVIEW_REQUEST"]):
        raise ValueError("Expected an automatic review or a dashboard command ID")
    config = json.loads(Path(__file__).resolve().parents[1].joinpath("repositories.json").read_text(encoding="utf-8"))
    branches = next(
        (entry.get("pre_handoff_review_branches") for entry in config if entry["name"] == name),
        None,
    )
    if not isinstance(branches, list) or not branches or not all(
        isinstance(branch, str) and branch for branch in branches
    ):
        raise ValueError(f"Dashboard reviews are not enabled for {name}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"repo_name={name}\npr_number={pr}\n")
        output.write(f"base_branches={json.dumps(branches)}\n")


if __name__ == "__main__":
    main()
