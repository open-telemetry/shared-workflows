"""Publish the validated result to the PR."""

import json
import os
import tempfile
from pathlib import Path

from common import COMMIT_SHA, gh_json, progress, write_json

EXPERIMENT_NOTICE = (
    "> [!NOTE]\n"
    "> This is an experimental automated review from the OpenTelemetry "
    "[PR dashboard](https://github.com/open-telemetry/shared-workflows/tree/main/pull-request-dashboard). "
    "It can miss problems or flag things that are fine, so treat its findings as suggestions."
)


def publish_result(
    repo: str, pr: int, result_path: Path, *, request: str = "",
    expected_head: str = "", expected_base: str = "", failed: bool = False,
) -> None:
    marker = f"\n\n<!-- pull-request-dashboard-review:{request} -->" if request else ""

    def post_comment(body: str) -> None:
        comment = gh_json(
            ["api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments", "-f", f"body={body}{marker}"]
        )
        progress(f"Posted {comment['html_url']}")

    if failed:
        run_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        post_comment(f"The dashboard review could not be completed. See the [workflow run]({run_url}).")
        return
    result = json.loads(result_path.read_text(encoding="utf-8"))
    if result["pr"] != pr or result["repository"] != repo:
        raise RuntimeError("Review result targets a different PR")
    review = result["review"]
    commit_id = review.get("commit_id")
    if not isinstance(commit_id, str) or not COMMIT_SHA.fullmatch(commit_id):
        raise ValueError("Review result must include a full commit SHA")
    if expected_head and commit_id != expected_head:
        raise ValueError("Review result does not match the requested PR head")
    if expected_base and result.get("base_sha") != expected_base:
        raise ValueError("Review result does not match the requested base SHA")
    if not review["comments"]:
        post_comment(f"{EXPERIMENT_NOTICE}\n\nNo findings to report for commit `{commit_id}`.")
        return

    with tempfile.TemporaryDirectory() as directory:
        payload = Path(directory) / "review.json"
        write_json(payload, {**review, "body": EXPERIMENT_NOTICE + marker, "event": "COMMENT"})
        response = gh_json(
            ["api", f"repos/{repo}/pulls/{pr}/reviews", "--method", "POST", "--input", str(payload)]
        )
    progress(f"Published review {response['html_url']}")
