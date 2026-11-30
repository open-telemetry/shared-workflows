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


SOL = ("gpt-6.2-sol", "gpt-6.1-sol")
OPUS = "claude-opus-5.5"
TASKS = Path("review-tasks")
SESSION_ID = re.compile(r"[a-zA-Z0-9_-]+")
AGREEMENT = "No changes suggested"
TIE_BREAK = "Final decision: "
RULE_RATIONALE = "Rule change rationale: "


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
    optional = [key for key in ("control", "sol") if key in response]
    audit.fields(response, "patch", "tree", "originalTree", "decision", "reason",
                 "drafts", "turns", "session", "messaging", *optional)
    for key in ("tree", "originalTree"):
        audit.text(response[key], 40, audit.SHA)
    audit.text(response["session"], 64, SESSION_ID)
    if response["patch"] != "":
        audit.text(response["patch"], audit.PROPOSAL_LIMIT)
    if response["messaging"] != "relay":
        raise ValueError("Invalid reviewer message delivery")
    turns = response["turns"]
    if not isinstance(turns, list) or not 2 <= len(turns) <= 6:
        raise ValueError("Expected a complete review from both models")
    drafts = response["drafts"]
    if not isinstance(drafts, list) or len(drafts) != 2:
        raise ValueError("Expected both independent first drafts")
    sessions = []
    initial_model = None
    agreed = False
    for i, turn in enumerate(turns):
        side = i % 2
        audit.fields(turn, "round", "model", "session", "inputTree", "tree", "accepted", "response")
        audit.text(turn["tree"], 40, audit.SHA)
        audit.text(turn["response"], 32_000)
        audit.text(turn["session"], 64, SESSION_ID)
        if i < 2:
            sessions.append(turn["session"])
            if i == 0:
                initial_model = turn["model"]
                if initial_model not in SOL:
                    raise ValueError("Unexpected Sol reviewer model")
            draft = drafts[i]
            audit.fields(draft, "model", "tree", "patch")
            if (draft["model"], draft["tree"]) != (turn["model"], turn["tree"]):
                raise ValueError("First draft does not match the independent review turn")
            if draft["patch"] != "":
                audit.text(draft["patch"], audit.PROPOSAL_LIMIT)
        expected_input = response["originalTree"] if i < 2 else turns[i - 1]["tree"]
        last_line = next(line for line in reversed(re.split(r"\r?\n", turn["response"])) if line.strip())
        accepted = last_line == AGREEMENT
        if (agreed or last_line.startswith("Review blocked:")
                or type(turn["round"]) is not int or turn["round"] != i // 2 + 1
                or turn["model"] != (OPUS if side else initial_model)
                or turn["session"] != sessions[side] or turn["inputTree"] != expected_input
                or turn["accepted"] is not accepted):
            raise ValueError("Invalid review turn sequence")
        if i == 1:
            agreed = accepted and turns[0]["accepted"] and turns[0]["tree"] == turn["tree"]
        elif i >= 2:
            agreed = accepted and turn["tree"] == expected_input
    if len(set(sessions + [response["session"]])) != 3:
        raise ValueError("The moderator and reviewers must have distinct sessions")
    if turns[-1]["tree"] != response["tree"]:
        raise ValueError("The selected tree is not the final staged candidate")
    if response["decision"] != ("agreement" if agreed else "opus"):
        raise ValueError("The review turns do not support the recorded decision")
    if agreed:
        if response["reason"] is not None:
            raise ValueError("An agreement must not report an Opus tie-break")
    else:
        reason = audit.text(response["reason"], 512)
        if len(turns) != 6 or not reason.isprintable() or reason != reason.strip() or last_line != TIE_BREAK + reason:
            raise ValueError("Opus did not explicitly select the final staged diff after three rounds")
    if ("sol" in response) != (not agreed and response["patch"] != ""):
        raise ValueError("A publishable Opus decision requires Sol's last proposal")
    if "sol" in response:
        sol = response["sol"]
        audit.fields(sol, "patch", "tree")
        if sol["tree"] != turns[-1]["inputTree"]:
            raise ValueError("The saved Sol proposal does not match the final Opus input")
        if sol["patch"] != "":
            audit.text(sol["patch"], audit.PROPOSAL_LIMIT)


def patch_between(checkout, start, end):
    return audit.git(checkout, "diff-tree", "--no-commit-id", "-r", "-p", "--text", "--no-renames",
                     "--no-color", "--no-ext-diff", "--no-textconv", start, end).decode("utf-8")


def rule_change_rationale(response):
    for turn in reversed(response["turns"]):
        if turn["tree"] != response["tree"]:
            continue
        lines = [line.removeprefix(RULE_RATIONALE) for line in turn["response"].splitlines()
                 if line.startswith(RULE_RATIONALE)]
        if lines:
            if len(lines) != 1:
                raise ValueError("Expected one rule change rationale for the selected tree")
            return audit.validate_rule_rationale(lines[0])
    raise ValueError("No rule change rationale for the selected tree")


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

    rationale = (rule_change_rationale(response)
                 if any(INSTRUCTIONS.fullmatch(change["path"]) for change in changes) else None)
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
    decisions = {"suggestions": response["decision"]}
    if response["decision"] == "opus":
        decisions["reason"] = response["reason"]
    followup = dict(changes=changes, explanation=explanation, decisions=decisions,
                    drop_fix=drop_fix, tree=end)
    if rationale is not None:
        followup["rule_rationale"] = rationale
    if "sol" in response:
        sol = response["sol"]
        sol_changes, _ = audit.patch_changes(checkout, sha, sol["patch"]) if sol["patch"] else ([], "")
        if audit.tree_with_changes(checkout, base, sol_changes) != sol["tree"]:
            raise ValueError("The patch does not reproduce Sol's last proposal")
        followup["sol"] = dict(changes=sol_changes, tree=sol["tree"])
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
                       review={key: value for key, value in response.items()
                               if key not in ("patch", "control", "drafts", "sol")})
        decision = "Sol and Opus accepted the same staged diff" if response["decision"] == "agreement" else (
            "Opus selected the final diff after three rounds")
        audit.summary(f"{label}: {decision}. Moderator `{response['session']}`, tree `{response['tree']}`. "
                      "Reviewer messages were relayed verbatim between independent sessions."
                      + ("" if final else " No changes remain. No PR will be opened."))
        for turn in response["turns"]:
            audit.summary(f"\n**Round {turn['round']}, {turn['model']}** (session `{turn['session']}`) "
                          f"(`{turn['tree']}`)\n\n<pre>{html.escape(turn['response'])}</pre>")
        if plan.get("opus_control") is True:
            control = response.get("control")
            try:
                audit.fields(control, "status", "session", "tree", "model", "response")
                audit.text(control["session"], 64, SESSION_ID)
                audit.text(control["response"], 32_000)
                if (control["status"] != "completed" or control["session"] == response["session"]
                        or control["session"] in {turn["session"] for turn in response["turns"]}
                        or control["model"] != OPUS or control["tree"] != response["originalTree"]):
                    raise ValueError("The control did not review the original tree in a fresh session")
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
