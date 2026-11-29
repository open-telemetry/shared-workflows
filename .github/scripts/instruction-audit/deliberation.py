import html
import json
import os
import sys
import tempfile
from pathlib import Path

import audit
import batch
from rules import blocks


MAX_ROUNDS = 3
RULE_LIMIT = 16 * 1024
TASKS = Path("deliberation-tasks")


def encode_prompt(task, data):
    return f"{task.strip()}\n\nInput, encoded as data:\n{json.dumps(data, ensure_ascii=False)}\n"


def validate_proposal(value):
    audit.fields(value, "drop_fix", "changes", "replacement", "reason")
    if type(value["drop_fix"]) is not bool or (value["drop_fix"] and value["changes"] is not None):
        raise ValueError("Dropping the original fix cannot include code recommendations")
    if value["changes"] is not None:
        audit.validate_explanation(audit.text(value["changes"], audit.REASON_LIMIT))
    if value["replacement"] not in (None, ""):
        audit.validate_explanation(audit.text(value["replacement"], RULE_LIMIT))
    audit.validate_explanation(audit.text(value["reason"], audit.REASON_LIMIT))
    return value


def negotiation_prompt(result, outcome, round_number, *, proposal=None):
    state = outcome.get("dialogue", {})
    task = f"""
Review the staged patch (`git diff --cached`) as if the selected
rule did not exist. Explain what the changes improve or break.
Recommend dropping changes justified only by rule compliance.

Use the evidence to decide whether to keep, revise, or remove the
rule. Before proposing or accepting a rule rewrite, read
`.github/instructions/instruction-authoring.instructions.md` if present.
Check the rewrite against affected cases and look for a counterexample
in the checkout.

A proposal has exactly these keys:
- "drop_fix": true to discard the entire staged patch, otherwise false.
- "changes": code recommendations (max {audit.REASON_LIMIT} UTF-8 bytes) or
  null for no edits to the patch. Must be null when dropping the fix.
- "replacement": the exact replacement Markdown rule block
  (max {RULE_LIMIT} UTF-8 bytes), "" to remove it, or null to keep it.
- "reason": the concrete evidence for your decisions (max {audit.REASON_LIMIT} UTF-8 bytes).
"""
    data = {"selected_rule": result["rule"], "round": round_number, "previous_opus_proposal": state.get("opus")}
    if proposal is None:
        turn = "Return the proposal directly as a JSON object. If Opus has responded, address its recommendation."
    else:
        data["gpt_proposal"] = proposal
        turn = """Respond to GPT's specific proposal. Agree only if you would implement it unchanged.
Return exactly {"agree": true, "proposal": null} if you agree. Otherwise return
{"agree": false, "proposal": {...}} with your complete alternative in the schema above."""
    return encode_prompt(task + "\n" + turn, data)


def select_response(gpt, response, round_number):
    audit.fields(response, "agree", "proposal")
    if response["agree"] is True and response["proposal"] is None:
        return "agreement", gpt
    if response["agree"] is not False:
        raise ValueError("Invalid Opus decision")
    proposal = validate_proposal(response["proposal"])
    return ("opus" if round_number == MAX_ROUNDS else None), proposal


def ready_for_discussion(outcome):
    result = outcome["result"]
    return result is not None and result["fix"] is not None and "suggestions" not in outcome.get("decisions", {})


def response_for(item, outcome, phase):
    try:
        status, response = batch.worker_response(batch.WORKERS, phase, item["slot"])
        if status == "accepted":
            return response
        fail(item, outcome, f"{phase} worker {status}", status=status)
    except ValueError:
        fail(item, outcome, f"invalid {phase} response")
    return None


def fail(item, outcome, message, *, status="failed"):
    audit.summary(f"`{batch.rule_label(item)}`: {message}. No PR opened for this rule.")
    outcome.clear()
    outcome.update(result=None, status=status)


def round_step(plan, outcomes, number, step):
    prompts = {}
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        if not ready_for_discussion(outcome):
            continue
        slot = item["slot"]
        if step == "gpt":
            prompts[slot] = negotiation_prompt(outcome["result"], outcome, number)
            continue
        response = response_for(item, outcome, f"suggestions-{number}-{'gpt' if step == 'opus' else 'opus'}")
        if outcome["result"] is None:
            continue
        try:
            state = outcome.setdefault("dialogue", {})
            if step == "opus":
                state["gpt"] = validate_proposal(response)
                prompts[slot] = negotiation_prompt(outcome["result"], outcome, number, proposal=state["gpt"])
            else:
                decision, proposal = select_response(state.pop("gpt"), response, number)
                if decision is None:
                    state["opus"] = proposal
                    continue
                outcome.pop("dialogue")
                outcome["decisions"] = {"suggestions": decision}
                outcome["proposal"] = proposal
                label = "agreement" if decision == "agreement" else "Opus's final recommendation"
                audit.summary(f"`{batch.rule_label(item)}`: suggestions selected after {number} round(s) by {label}."
                              f"\n\n<pre>{html.escape(proposal['reason'])}</pre>")
        except ValueError:
            fail(item, outcome, "invalid suggestions proposal")
    work = any(ready_for_discussion(outcome) for outcome in outcomes)
    return prompts, work


def implementation_tasks(plan, outcomes):
    prompts = {}
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        if not outcome["result"] or not outcome["result"]["fix"]:
            continue
        proposal = outcome["proposal"]
        if proposal["changes"] is None:
            continue
        prompts[item["slot"]] = encode_prompt(f"""
Implement only the selected code recommendations.
Apply the original fix with
`git apply --index /tmp/gh-aw/agent/base.patch`
and record its tree with `git write-tree`.
Stage your code changes. Leave the instruction file untouched.
The workflow applies the selected rule wording separately.

Return JSON with exactly these keys:
- patch: Raw Git diff from the recorded tree to the staged
  changes.
- explanation: A one-line verb phrase describing the code
  change, without final punctuation. Max {audit.FOLLOWUP_SUMMARY_LIMIT} UTF-8 bytes.
- reason: What you did or what blocked you.
  Max {audit.REASON_LIMIT} UTF-8 bytes.
If blocked, set patch and explanation to null.
""", {"recommendations": proposal["changes"], "selected_rule": outcome["result"]["rule"],
      "selected_replacement": proposal["replacement"]})
    return prompts


def validate_implementation(checkout, original_fix, rule_path, response):
    audit.fields(response, "patch", "explanation", "reason")
    reason = audit.text(response["reason"], audit.REASON_LIMIT)
    audit.summary(f"Follow-up implementation:\n\n<pre>{html.escape(reason)}</pre>")
    if response["patch"] is None:
        raise ValueError("Response did not implement the selected code recommendations")
    explanation = response["explanation"]
    audit.validate_followup_summary(explanation)
    changes, _ = audit.patch_changes(checkout, original_fix, response["patch"])
    if any(change["path"] == rule_path for change in changes):
        raise ValueError("Code patch changes the selected instruction file")
    return changes, explanation


def revised_document(anchor, line, document, replacement):
    path = anchor["path"]
    original_blocks = list(blocks(path, document))
    index = next((i for i, block in enumerate(original_blocks)
                  if block.first_line == line and block.anchor == anchor), None)
    if index is None:
        raise ValueError("Selected rule no longer matches the audited snapshot")
    old = original_blocks[index]
    if replacement == old.text:
        return document
    lines = document.splitlines(keepends=True)
    newline = "\r\n" if lines[line - 1].endswith("\r\n") else "\n"
    replacements = []
    if replacement:
        replacement_lines = replacement.splitlines()
        if (replacement.endswith(("\r", "\n"))
                or not replacement_lines[0].strip() or not replacement_lines[-1].strip()):
            raise ValueError("Replacement cannot start or end with a blank line")
        replacement = newline.join(replacement_lines)
        replacements = [block.text for block in blocks(path, replacement)]
        if [line for line in replacement_lines if line.strip()] != [
            line for block in replacements for line in block.splitlines() if line.strip()
        ]:
            raise ValueError("Replacement may contain rules but not headings or other surrounding content")
    suffix = lines[old.last_line - 1][len(lines[old.last_line - 1].rstrip("\r\n")):] if replacement else ""
    updated = "".join(lines[:line - 1]) + replacement + suffix + "".join(lines[old.last_line:])
    expected = [block.text for block in original_blocks]
    expected[index:index + 1] = replacements
    actual = [block.text for block in blocks(path, updated)]
    if actual != expected or len(updated.encode()) > audit.LIMIT:
        raise ValueError("Replacement changes the boundaries of the selected rule or surrounding rules")
    return updated


def followup_changes(result, line, proposal, response):
    replacement = proposal["replacement"]
    has_code = proposal["changes"] is not None
    changes, explanation = [], None
    if not has_code and replacement is None:
        return changes, explanation
    rule = result["rule"]
    with tempfile.TemporaryDirectory(prefix="instruction-audit-followup-", dir=os.environ["RUNNER_TEMP"]) as folder:
        checkout = Path(folder)
        _, _, tree, entries = audit.snapshot(result["repo"], checkout, result["sha"])
        if tree != result["tree"]:
            raise ValueError("Follow-up snapshot does not match the audit plan")
        if has_code:
            original_fix = audit.tree_with_changes(checkout, tree, result["fix"])
            changes, explanation = validate_implementation(checkout, original_fix, rule["path"], response)
            if replacement is None and audit.tree_with_changes(checkout, original_fix, changes) == tree:
                raise ValueError("Follow-up leaves no change against the audited snapshot")
        if replacement is not None:
            path = rule["path"]
            mode, oid = entries[path]
            document = audit.read_blob(checkout, oid)
            updated = revised_document(rule, line, document, replacement)
            if updated == document:
                raise ValueError("The selected replacement leaves the rule unchanged")
            changes.append(dict(path=path, mode=mode, type="blob", content=updated))
            note = "updates the rule" if replacement else "removes the rule"
            explanation = f"{explanation} and {note}" if explanation else note
    return changes, explanation


def finalize_followups(plan, outcomes):
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        result = outcome["result"]
        if not result or not result["fix"]:
            continue
        try:
            decisions = outcome.get("decisions", {})
            if "suggestions" not in decisions:
                raise ValueError("Missing negotiation decision")
            proposal = outcome["proposal"]
            if proposal["drop_fix"] and proposal["replacement"] is None:
                audit.summary(f"`{batch.rule_label(item)}`: reviewers discarded the original fix "
                              "and kept the rule. No PR will be opened.")
                outcome.clear()
                outcome.update(result=None, status="discarded", decisions=decisions, reason=proposal["reason"])
                continue
            response = response_for(item, outcome, "implement") if proposal["changes"] is not None else None
            if outcome["result"] is None:
                continue
            changes, explanation = followup_changes(result, item["line"], proposal, response)
            followup = dict(changes=changes, explanation=explanation, decisions=decisions,
                            drop_fix=proposal["drop_fix"])
            if proposal["drop_fix"]:
                title = "Revise audited rule" if proposal["replacement"] else "Remove audited rule"
                result = result | dict(title=title, explanation=proposal["reason"])
            result = audit.validate_result(result | {"followup": followup})
            audit.pull_request_body(result)
            outcome.clear()
            outcome.update(result=result, status="accepted", reason=proposal["reason"])
        except audit.GitHubAPIError:
            raise
        except ValueError as error:
            fail(item, outcome, f"rejected follow-up: {error}")


def main(command):
    plan, outcomes = batch.load_batch(batch.RESULTS)
    if command in ("gpt", "opus", "select"):
        number = int(os.environ["AUDIT_ROUND"])
        if not 1 <= number <= MAX_ROUNDS:
            raise ValueError("Invalid deliberation round")
        prompts, work = round_step(plan, outcomes, number, command)
        if command == "select":
            audit.output("work", str(work).lower())
        else:
            batch.write_tasks(TASKS, prompts)
            for item, outcome in zip(plan["work"], outcomes, strict=True):
                if (slot := item["slot"]) in prompts:
                    (TASKS / f"{slot}.patch").write_bytes(outcome["diff"].encode())
    elif command == "implement":
        prompts = implementation_tasks(plan, outcomes)
        batch.write_tasks(TASKS, prompts)
        for slot in prompts:
            outcome = next(outcome for item, outcome in zip(plan["work"], outcomes, strict=True)
                           if item["slot"] == slot)
            (TASKS / f"{slot}.patch").write_bytes(outcome["diff"].encode())
    elif command == "finish":
        finalize_followups(plan, outcomes)
    else:
        raise ValueError("Unknown deliberation command")
    batch.write_batch(batch.RESULTS, plan, outcomes)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, ValueError) else "Incomplete audit deliberation") from None
