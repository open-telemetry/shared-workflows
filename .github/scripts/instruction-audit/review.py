import json
import re
from pathlib import Path

import audit
from rules import INSTRUCTIONS


ASTRA = "gpt-6.3-astra"
OPUS = "claude-opus-5.5"
TASKS = Path("review-tasks")
SESSION_ID = re.compile(r"[a-zA-Z0-9_-]+")
AGREEMENT = "No changes suggested"
TIE_BREAK = "Final decision: "
RULE_RATIONALE = "Rule change rationale"
PR_SUMMARY = "PR summary"


def prepare(result, diff):
    task = dict(snapshot=result["sha"], title=result["title"], explanation=result["explanation"],
                path=result["rule"]["path"], rule=result["rule"]["text"], line=result["first_line"])
    TASKS.mkdir()
    (TASKS / "task.txt").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    (TASKS / "fix.patch").write_bytes(diff.encode())


def validate_review(response):
    optional = ("astra",) if isinstance(response, dict) and "astra" in response else ()
    audit.fields(response, "patch", "tree", "originalTree", "decision", "reason",
                 "turns", "session", "messaging", *optional)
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
    sessions = []
    agreed = False
    for i, turn in enumerate(turns):
        side = i % 2
        audit.fields(turn, "round", "model", "session", "inputTree", "tree", "accepted", "response")
        audit.text(turn["tree"], 40, audit.SHA)
        audit.text(turn["response"], 32_000)
        audit.text(turn["session"], 64, SESSION_ID)
        if i < 2:
            sessions.append(turn["session"])
        expected_input = response["originalTree"] if i < 2 else turns[i - 1]["tree"]
        last_line = next(line for line in reversed(re.split(r"\r?\n", turn["response"])) if line.strip())
        accepted = last_line == AGREEMENT
        if (agreed or last_line.startswith("Review blocked:")
                or type(turn["round"]) is not int or turn["round"] != i // 2 + 1
                or turn["model"] != (OPUS if side else ASTRA)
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
    if ("astra" in response) != (not agreed and response["patch"] != ""):
        raise ValueError("A publishable Opus decision requires Astra's last proposal")
    if "astra" in response:
        astra = response["astra"]
        audit.fields(astra, "patch", "tree")
        if astra["tree"] != turns[-1]["inputTree"]:
            raise ValueError("The saved Astra proposal does not match the final Opus input")
        audit.text(astra["tree"], 40, audit.SHA)
        if astra["patch"] != "":
            audit.text(astra["patch"], audit.PROPOSAL_LIMIT)


def patch_between(checkout, start, end):
    return audit.git(checkout, "diff-tree", "--no-commit-id", "-r", "-p", "--text", "--no-renames",
                     "--no-color", "--no-ext-diff", "--no-textconv", start, end).decode("utf-8")


def final_tree_note(response, label):
    prefix = f"{label}: "
    for turn in reversed(response["turns"]):
        if turn["tree"] != response["tree"]:
            continue
        lines = [line.removeprefix(prefix) for line in turn["response"].splitlines() if line.startswith(prefix)]
        if lines:
            if len(lines) != 1:
                raise ValueError(f"Expected one {label.lower()} for the selected tree")
            return audit.validate_review_pr_text(lines[0], label.lower())
    raise ValueError(f"No {label.lower()} for the selected tree")


def finalize(result, response, checkout):
    validate_review(response)
    _, sha, base, _ = audit.snapshot(result["repo"], checkout, result["sha"])
    if (sha, base) != (result["sha"], result["tree"]):
        raise ValueError("The review snapshot does not match the audit")
    original = audit.tree_with_changes(checkout, base, result["fix"])
    if original != response["originalTree"]:
        raise ValueError("The reviewed patch did not start from the validated fix")
    changes = audit.patch_changes(checkout, sha, response["patch"]) if response["patch"] else []
    end = audit.tree_with_changes(checkout, base, changes) if changes else base
    if end != response["tree"]:
        raise ValueError("The patch does not reproduce the selected tree")
    if not changes:
        return None

    rationale = (final_tree_note(response, RULE_RATIONALE)
                 if any(INSTRUCTIONS.fullmatch(change["path"]) for change in changes) else None)
    if end != original:
        followup_changes = audit.patch_changes(checkout, original, patch_between(checkout, original, end))
        if audit.tree_with_changes(checkout, original, followup_changes) != end:
            raise ValueError("The follow-up does not reproduce the selected tree")
        if any(not INSTRUCTIONS.fullmatch(change["path"]) for change in followup_changes):
            result = result | dict(explanation=final_tree_note(response, PR_SUMMARY))
    followup = dict(original_tree=original, final=dict(changes=changes, tree=end), reason=response["reason"])
    if rationale is not None:
        followup["rationale"] = rationale
    if "astra" in response:
        astra = response["astra"]
        astra_changes = audit.patch_changes(checkout, sha, astra["patch"]) if astra["patch"] else []
        if audit.tree_with_changes(checkout, base, astra_changes) != astra["tree"]:
            raise ValueError("The patch does not reproduce Astra's last proposal")
        followup["astra"] = dict(changes=astra_changes, tree=astra["tree"])
    result = audit.validate_result(result | {"followup": followup})
    audit.pull_request_body(result)
    return result
