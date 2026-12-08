"""Resolve an OpenTelemetry PR URL before creating target repository tokens."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from common import pr_metadata
from prepare import check_review_target


CONFIG = Path(__file__).resolve().parents[1] / "repositories.json"
HEAD_SHA = re.compile(r"[0-9a-f]{40}")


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
    event = os.environ["GITHUB_EVENT_NAME"]
    branches = None
    if event == "workflow_dispatch":
        request = "manual"
        expected_head = ""
    elif event == "repository_dispatch":
        expected_head = os.environ["PR_HEAD"]
        request = os.environ["PR_REVIEW_REQUEST"]
        if not HEAD_SHA.fullmatch(expected_head):
            raise ValueError("Expected a full PR head SHA")
        if not re.fullmatch(r"auto|comment-[1-9][0-9]*", request):
            raise ValueError("Expected an automatic review or an authorized dashboard command")
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
        enabled = next(
            (entry.get("pre_handoff_review_branches") for entry in config if entry["name"] == name),
            None,
        )
        if not isinstance(enabled, list) or not enabled or not all(
            isinstance(branch, str) and branch for branch in enabled
        ):
            raise ValueError(f"Dashboard reviews are not enabled for {name}")
        if request == "auto":
            branches = enabled
    else:
        raise ValueError("Unsupported dashboard review event")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"repo_name={name}\npr_number={pr}\n")
        output.write(f"base_branches={json.dumps(branches)}\n")
        output.write(f"expected_head={expected_head}\nrequest={request}\n")


def pin_head() -> None:
    metadata = pr_metadata(os.environ["PR_REPO"], int(os.environ["PR_NUMBER"]))
    check_review_target(
        metadata, expected_head=os.environ["PR_HEAD"],
        base_branches=json.loads(os.environ["PR_REVIEW_BRANCHES"]),
    )
    head_sha = metadata["head"]["sha"]
    if not HEAD_SHA.fullmatch(head_sha):
        raise ValueError("GitHub did not return a full PR head SHA")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"head_sha={head_sha}\n")


if __name__ == "__main__":
    try:
        args = sys.argv[1:]
        if not args:
            main()
        elif args == ["pin-head"]:
            pin_head()
        else:
            raise ValueError("Expected no arguments or pin-head")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Review target rejected: {error}")
