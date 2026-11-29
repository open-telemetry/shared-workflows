import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import audit
import batch
from rules import INSTRUCTIONS


SOL = "gpt-6.1-sol"
OPUS = "claude-opus-5.5"
TASKS = Path("review-tasks")


def prepare(plan, outcomes):
    item, = plan["work"]
    outcome, = outcomes
    result = outcome["result"]
    if item["slot"] != "1" or not result or not result["fix"] or not outcome.get("diff"):
        raise ValueError("Expected one validated fix to review")
    task = dict(snapshot=result["sha"], title=result["title"], explanation=result["explanation"],
                path=item["rule"]["path"], rule=item["rule"]["text"], line=item["line"])
    if plan.get("opus_control") is True:
        if plan["publish"] is not False or "replay_run" not in plan:
            raise ValueError("The fresh Opus control is only available in a replay")
        task["opusControl"] = True
    batch.write_tasks(TASKS, {"1": json.dumps(task, ensure_ascii=False)})
    (TASKS / "1.patch").write_bytes(outcome["diff"].encode())


def validate_review(response):
    optional = ("control",) if "control" in response else ()
    audit.fields(response, "patch", "tree", "originalTree", "decision", "turns", "session", *optional)
    for key in ("tree", "originalTree"):
        audit.text(response[key], 40, audit.SHA)
    audit.text(response["session"], 64, re.compile(r"[a-zA-Z0-9_-]+"))
    turns = response["turns"]
    if not isinstance(turns, list) or not 3 <= len(turns) <= 12:
        raise ValueError("Expected a complete review from both models")
    approvals = set()
    tree = response["originalTree"]
    expected = (1, SOL, "assessment")
    for turn in turns:
        audit.fields(turn, "round", "model", "phase", "tree", "accepted", "response")
        audit.text(turn["tree"], 40, audit.SHA)
        audit.text(turn["response"], 32_000)
        number, model, phase = turn["round"], turn["model"], turn["phase"]
        last_line = next(line for line in reversed(turn["response"].split("\n")) if line.strip()).removesuffix("\r")
        accepted = phase == "review" and last_line == "No changes suggested"
        if type(number) is not int or (number, model, phase) != expected or turn["accepted"] is not accepted:
            raise ValueError("Invalid review turn sequence")
        if turn["tree"] != tree:
            approvals.clear()
            tree = turn["tree"]
        if phase == "review":
            approvals.discard(model)
            if accepted:
                approvals.add(model)
        if phase != "apply" and not accepted:
            expected = (number, model, "apply")
        elif approvals == {SOL, OPUS}:
            expected = None
        elif model == SOL:
            expected = (number, OPUS, "review")
        else:
            expected = (number + 1, SOL, "review") if number < 3 else None
    if expected is not None:
        raise ValueError("Expected a complete review from both models")
    if tree != response["tree"]:
        raise ValueError("The selected tree is not the final staged candidate")
    if response["decision"] != ("agreement" if approvals == {SOL, OPUS} else "opus"):
        raise ValueError("The review turns do not support the recorded decision")


def patch_between(checkout, start, end):
    return audit.git(checkout, "diff-tree", "--no-commit-id", "-r", "-p", "--text", "--no-renames",
                     "--no-color", "--no-ext-diff", "--no-textconv", start, end).decode("utf-8")


def finalize(result, response, checkout):
    validate_review(response)
    _, sha, base, _ = audit.snapshot(result["repo"], checkout, result["sha"])
    if (sha, base) != (result["sha"], result["tree"]):
        raise ValueError("The review snapshot does not match the audit")
    original = audit.tree_with_changes(checkout, base, result["fix"])
    if original != response["originalTree"]:
        raise ValueError("The reviewed patch did not start from the validated fix")
    changes, _ = audit.patch_changes(checkout, sha, response["patch"]) if response["patch"] != "" else ([], "")
    end = audit.tree_with_changes(checkout, base, changes) if changes else base
    if end != response["tree"]:
        raise ValueError("The patch does not reproduce the selected tree")
    if not changes:
        return None

    drop_fix = end != original and all(INSTRUCTIONS.fullmatch(change["path"]) for change in changes)
    if drop_fix:
        result = result | dict(title="Revise audited instructions",
                               explanation="The reviewers kept only changes to the repository instructions. "
                                           "See the audit run for their reasoning.")
    elif end == original:
        changes = []
    else:
        changes, _ = audit.patch_changes(checkout, original, patch_between(checkout, original, end))
        if audit.tree_with_changes(checkout, original, changes) != end:
            raise ValueError("The follow-up does not reproduce the selected tree")

    explanation = None
    if changes:
        instructions = sum(bool(INSTRUCTIONS.fullmatch(change["path"])) for change in changes)
        if instructions == len(changes):
            explanation = "updates the repository instructions"
        elif instructions:
            explanation = "revises the fix and updates the repository instructions"
        else:
            explanation = "revises the fix"
    followup = dict(changes=changes, explanation=explanation, decisions={"suggestions": response["decision"]},
                    drop_fix=drop_fix, tree=end)
    result = audit.validate_result(result | {"followup": followup})
    audit.pull_request_body(result)
    return result


def complete(plan, outcomes):
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        result = outcome["result"]
        if result is None or not result["fix"]:
            continue
        label = f"`{batch.rule_label(item)}`"
        try:
            status, response = batch.worker_response(batch.WORKERS, "review", item["slot"])
            if status != "accepted":
                outcome.clear()
                outcome.update(status=status, result=None)
                audit.summary(f"{label}: review {status}. No PR will be opened.")
                continue
            with tempfile.TemporaryDirectory(prefix="instruction-audit-review-", dir=os.environ["RUNNER_TEMP"]) as folder:
                final = finalize(result, response, Path(folder))
        except audit.GitHubAPIError:
            raise
        except ValueError as error:
            outcome.clear()
            outcome.update(status="failed", result=None)
            audit.summary(f"{label}: rejected review: {html.escape(str(error))}. No PR will be opened.")
            continue

        outcome.clear()
        outcome.update(status="accepted" if final else "discarded", result=final,
                       review={key: value for key, value in response.items() if key not in ("patch", "control")})
        decision = "Sol and Opus accepted the same staged diff" if response["decision"] == "agreement" else (
            "Opus selected the final diff after three rounds")
        audit.summary(f"{label}: {decision}. Session `{response['session']}`, tree `{response['tree']}`."
                      + ("" if final else " No changes remain. No PR will be opened."))
        for turn in response["turns"]:
            audit.summary(f"\n**Round {turn['round']}, {turn['model']} {turn['phase']}** "
                          f"(`{turn['tree']}`)\n\n<pre>{html.escape(turn['response'])}</pre>")
        if plan.get("opus_control") is True:
            control = response.get("control")
            try:
                audit.fields(control, "status", "session", "tree", "model", "response")
                audit.text(control["session"], 64, re.compile(r"[a-zA-Z0-9_-]+"))
                audit.text(control["response"], 32_000)
                if (control["status"] != "completed" or control["session"] == response["session"]
                        or control["model"] != OPUS or control["tree"] != response["turns"][1]["tree"]):
                    raise ValueError("The control did not review the first Opus tree in a fresh session")
            except ValueError:
                outcome["control"] = {"status": "failed"}
                audit.summary("The fresh Opus control did not produce a verified response.")
            else:
                outcome["control"] = control
                audit.summary(f"\n**Fresh Opus control** (`{control['tree']}`)\n\n"
                              f"<pre>{html.escape(control['response'])}</pre>")


def main(command):
    plan, outcomes = batch.load_batch(batch.RESULTS)
    if command == "prepare":
        prepare(plan, outcomes)
    elif command == "complete":
        complete(plan, outcomes)
        batch.write_batch(batch.RESULTS, plan, outcomes)
    else:
        raise ValueError("Unknown review phase")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, ValueError) else "Incomplete review input") from None
