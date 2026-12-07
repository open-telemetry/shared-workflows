import html
import json
import os
import sys
import tempfile
from pathlib import Path

import audit
import hosted
import review
from coordinator import load_plan


WORKERS = Path("audit-workers")


def worker_response(phase):
    prefix = f"instruction-audit-{phase}"
    accepted = WORKERS / f"{prefix}-accepted" / "worker-accepted.txt"
    if accepted.is_symlink() or not accepted.is_file() or accepted.read_bytes() != b"accepted\n":
        raise ValueError(f"No accepted {phase} response; see the worker and detection jobs")
    response = WORKERS / f"{prefix}-result" / "result.json"
    if response.is_symlink() or not response.is_file() or response.stat().st_size > audit.RESULT_LIMIT:
        raise ValueError(f"Missing or oversized {phase} response")
    return json.loads(response.read_bytes())


def main(command):
    repo = hosted.target()
    os.environ["AUDIT_ORCHESTRATOR"] = hosted.CENTRAL
    os.environ["GITHUB_REPOSITORY"] = repo
    if command == "assess":
        plan = load_plan(repo)
        result = audit.assess(plan["selection"], worker_response("check"))
        audit.summary(f"Audit outcome: `{result['status']}`.\n\n<pre>{html.escape(result['reason'])}</pre>")
        if result["status"] != "finding":
            audit.output("outcome", result["status"])
        elif not plan["publish"]:
            audit.output("outcome", "report")
        else:
            audit.write_result(result)
            Path("task.txt").write_text(audit.fix_prompt(result), encoding="utf-8")
            audit.output("work", "true")
    elif command == "validate":
        result = audit.load_result()
        with tempfile.TemporaryDirectory(prefix="instruction-audit-validation-") as directory:
            result, diff = audit.validate_fix(result, worker_response("fix"), Path(directory))
        if diff is None:
            audit.summary("The fixer did not propose a patch.")
            audit.output("outcome", "unresolved")
        else:
            review.prepare(result, diff)
            audit.write_result(result)
            audit.output("work", "true")
    elif command == "complete":
        result = audit.load_result()
        response = worker_response("review")
        with tempfile.TemporaryDirectory(prefix="instruction-audit-review-") as directory:
            result = review.finalize(result, response, Path(directory))
        decision = "Sol and Opus accepted the same staged diff" if response["decision"] == "agreement" else (
            "Opus selected the final diff after three rounds")
        audit.summary(f"{decision}. Moderator `{response['session']}`, selected tree `{response['tree']}`.")
        for turn in response["turns"]:
            audit.summary(f"\n**Round {turn['round']}, {turn['model']}** (session `{turn['session']}`) "
                          f"(`{turn['tree']}`)\n\n<pre>{html.escape(turn['response'])}</pre>")
        if result is None:
            audit.summary("The independent review discarded the patch. No PR will be opened.")
            audit.output("outcome", "discarded")
        else:
            audit.write_result(result)
            audit.output("work", "true")
    else:
        raise ValueError("Unknown instruction audit stage")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error) if type(error) is ValueError or isinstance(error, audit.GitHubAPIError)
                         else "Malformed model or GitHub response") from None
