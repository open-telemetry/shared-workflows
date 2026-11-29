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


def validate_proposal(phase, value):
    if phase == "suggestions":
        audit.fields(value, "changes", "instruction", "reason")
        for key in ("changes", "instruction"):
            if value[key] is not None:
                audit.validate_explanation(audit.text(value[key], audit.REASON_LIMIT))
    else:
        audit.fields(value, "replacement", "reason")
        if value["replacement"] not in (None, ""):
            audit.validate_explanation(audit.text(value["replacement"], RULE_LIMIT))
    audit.validate_explanation(audit.text(value["reason"], audit.REASON_LIMIT))
    return value


def negotiation_prompt(phase, result, outcome, round_number, *, proposal=None):
    state = outcome.get("dialogue", {})
    if phase == "suggestions":
        task = """
Recommend changes that make the PR worth merging on its own merits and improve the selected
instruction if the audit exposed a problem with it. Treat the independent evaluation as evidence,
not a directive. Recommend no change in either area when there is no concrete improvement.
Do not recommend security probes, vulnerability exploitation, or unrelated changes.
Return a proposal with exactly "changes" (concrete edits to the PR diff or null), "instruction" (concrete
guidance on revising this rule, or null), and "reason" (why). Each field is at most 4096 UTF-8 bytes.
Do not include instruction wording changes in "changes".
"""
        data = {"diff": outcome["diff"], "evaluation": result["evaluation"], "selected_rule": result["rule"]}
    else:
        task = f"""
Evaluate the exact wording of the updated instruction. Check that it is useful and auditable,
and does not broaden its scope or remove necessary exceptions. Use the actual implementation
and agreed or selected recommendations as context. Do not recommend further code changes here.
Return a proposal with exactly "replacement" (the full replacement for the selected Markdown
block, at most {RULE_LIMIT} UTF-8 bytes, null to keep the original, or "" to remove the block)
and "reason" (at most 4096 UTF-8 bytes). Preserve the surrounding Markdown structure.
"""
        data = {"original_rule": result["rule"], "implemented_replacement": outcome["implementation"]["replacement"],
                "implemented_code_diff": outcome["implementation"]["diff"], "recommendations": outcome["proposal"]}
    data.update(round=round_number, previous_opus_proposal=state.get("opus"))
    if proposal is None:
        turn = "Return the proposal directly as a JSON object. If Opus has responded, address its recommendation."
    else:
        data["gpt_proposal"] = proposal
        turn = """Respond to GPT's specific proposal. Agree only if you would implement it unchanged.
Return exactly {"agree": true, "proposal": null} if you agree. Otherwise return
{"agree": false, "proposal": {...}} with your complete alternative in the schema above.
If this is round three, the workflow uses your alternative if you still disagree."""
    return encode_prompt(task + "\n" + turn, data)


def select_response(phase, gpt, response, round_number):
    audit.fields(response, "agree", "proposal")
    if response["agree"] is True and response["proposal"] is None:
        return "agreement", gpt
    if response["agree"] is not False:
        raise ValueError("Invalid Opus decision")
    proposal = validate_proposal(phase, response["proposal"])
    return ("opus" if round_number == MAX_ROUNDS else None), proposal


def ready_for_discussion(phase, outcome):
    result = outcome["result"]
    return (result is not None and result["evaluation"] is not None and phase not in outcome.get("decisions", {})
            and (phase == "suggestions" or outcome.get("implementation", {}).get("replacement") is not None))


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


def round_step(plan, outcomes, phase, number, step):
    prompts = {}
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        if not ready_for_discussion(phase, outcome):
            continue
        slot = item["slot"]
        if step == "gpt":
            prompts[slot] = negotiation_prompt(phase, outcome["result"], outcome, number)
            continue
        response = response_for(item, outcome, f"{phase}-{number}-{'gpt' if step == 'opus' else 'opus'}")
        if outcome["result"] is None:
            continue
        try:
            state = outcome.setdefault("dialogue", {})
            if step == "opus":
                state["gpt"] = validate_proposal(phase, response)
                prompts[slot] = negotiation_prompt(phase, outcome["result"], outcome, number, proposal=state["gpt"])
            else:
                decision, proposal = select_response(phase, state.pop("gpt"), response, number)
                if decision is None:
                    state["opus"] = proposal
                    continue
                outcome.pop("dialogue")
                outcome.setdefault("decisions", {})[phase] = decision
                if phase == "suggestions":
                    outcome["proposal"] = proposal
                else:
                    outcome["replacement"] = proposal["replacement"]
                label = "agreement" if decision == "agreement" else "Opus's final recommendation"
                audit.summary(f"`{batch.rule_label(item)}`: {phase} selected after {number} round(s) by {label}."
                              f"\n\n<pre>{html.escape(proposal['reason'])}</pre>")
        except ValueError:
            fail(item, outcome, f"invalid {phase} proposal")
    work = any(ready_for_discussion(phase, outcome) for outcome in outcomes)
    return prompts, work


def implementation_tasks(plan, outcomes):
    prompts = {}
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        if not outcome["result"] or not outcome["result"]["evaluation"]:
            continue
        proposal = outcome["proposal"]
        if proposal["changes"] is None and proposal["instruction"] is None:
            continue
        prompts[item["slot"]] = encode_prompt(f"""
Implement the selected recommendations and nothing else. Stage the original fix with
`git apply --index /tmp/gh-aw/agent/base.patch`, then record the baseline with `git write-tree`. For code edits,
follow the repository's development guidance, format the changes, and run focused checks.
Do not probe for security vulnerabilities or develop exploits. Do not edit the selected
instruction file. Return the rule change separately so its exact wording can be reviewed.
Return exactly these keys:
- "patch": a Git unified diff from the recorded baseline tree to the final staged edits,
  or null if no code edits were recommended. Stage new files too, and use no Markdown fences.
- "replacement": the complete replacement for the selected Markdown rule block, with the
  same list marker/indentation where applicable, or "" to remove it. Use null if no rule
  edit was recommended.
- "explanation": a plain-text phrase for what the follow-up commit does to the code, or null
  if there are no code edits. Start with a verb, for example "narrows the fix to synchronous
  tests". Do not add a subject, terminal punctuation, or rule changes. Use backticks for
  identifiers but no other markup. Limit the phrase to {audit.FOLLOWUP_SUMMARY_LIMIT} UTF-8 bytes.
- "reason": commands and their results, or the reason you could not implement the recommendations.
The reason is limited to {audit.REASON_LIMIT} UTF-8 bytes.
""", {"recommendations": proposal, "selected_rule": outcome["result"]["rule"]})
    return prompts


def collect_implementation(plan, outcomes):
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        result = outcome["result"]
        if not result or not result["evaluation"]:
            continue
        outcome.pop("diff")
        proposal = outcome["proposal"]
        if proposal["changes"] is None and proposal["instruction"] is None:
            continue
        response = response_for(item, outcome, "implement")
        if outcome["result"] is None:
            continue
        try:
            outcome["implementation"] = validate_implementation(result, proposal, response)
        except audit.GitHubAPIError:
            raise
        except ValueError as error:
            fail(item, outcome, f"rejected follow-up implementation: {error}")


def validate_implementation(result, proposal, response):
    audit.fields(response, "patch", "replacement", "explanation", "reason")
    reason = audit.text(response["reason"], audit.REASON_LIMIT)
    audit.summary(f"Follow-up implementation:\n\n<pre>{html.escape(reason)}</pre>")
    patch, replacement, explanation = (response[key] for key in ("patch", "replacement", "explanation"))
    if ((patch is None) != (proposal["changes"] is None)
            or (replacement is None) != (proposal["instruction"] is None)
            or (explanation is None) != (patch is None)):
        raise ValueError("Response did not implement the selected recommendations")
    validate_proposal("wording", {"replacement": replacement, "reason": reason})
    if replacement == result["rule"]["text"]:
        raise ValueError("The proposed replacement leaves the rule unchanged")
    changes, diff, empty = [], "", False
    if patch is not None:
        audit.validate_followup_summary(explanation)
        with tempfile.TemporaryDirectory(prefix="instruction-audit-followup-", dir=os.environ["RUNNER_TEMP"]) as folder:
            checkout = Path(folder)
            _, _, tree, _ = audit.snapshot(result["repo"], checkout, result["sha"])
            if tree != result["tree"]:
                raise ValueError("Implementation snapshot does not match the audit plan")
            original_fix = audit.tree_with_changes(checkout, tree, result["fix"])
            changes, diff = audit.patch_changes(checkout, original_fix, patch)
            if any(change["path"] == result["rule"]["path"] for change in changes):
                raise ValueError("Code patch changes the selected instruction file")
            empty = audit.tree_with_changes(checkout, original_fix, changes) == tree
    return dict(changes=changes, diff=diff, replacement=replacement, explanation=explanation, empty=empty)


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
    if replacement:
        if replacement != replacement.strip("\r\n"):
            raise ValueError("Replacement cannot start or end with a blank line")
        replacement = newline.join(replacement.splitlines())
    suffix = lines[old.last_line - 1][len(lines[old.last_line - 1].rstrip("\r\n")):] if replacement else ""
    updated = "".join(lines[:line - 1]) + replacement + suffix + "".join(lines[old.last_line:])
    expected = [block.text for block in original_blocks]
    expected[index:index + 1] = [replacement] if replacement else []
    actual = [block.text for block in blocks(path, updated)]
    if actual != expected or len(updated.encode()) > audit.LIMIT:
        raise ValueError("Replacement changes the boundaries of the selected rule or surrounding rules")
    return updated


def finalize_followups(plan, outcomes):
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        result = outcome["result"]
        if not result or not result["evaluation"]:
            continue
        implementation = outcome.get("implementation", {})
        changes = implementation.get("changes", []).copy()
        explanation = implementation.get("explanation")
        try:
            decisions = outcome.get("decisions", {})
            if "suggestions" not in decisions or (
                implementation.get("replacement") is not None and "wording" not in decisions
            ):
                raise ValueError("Missing negotiation decision")
            replacement = outcome.get("replacement")
            if replacement is not None:
                with tempfile.TemporaryDirectory(prefix="instruction-audit-wording-", dir=os.environ["RUNNER_TEMP"]) as folder:
                    checkout = Path(folder)
                    _, _, tree, entries = audit.snapshot(result["repo"], checkout, result["sha"])
                    if tree != result["tree"]:
                        raise ValueError("Rule snapshot does not match the audit plan")
                    path = result["rule"]["path"]
                    mode, oid = entries[path]
                    document = audit.read_blob(checkout, oid)
                    updated = revised_document(result["rule"], item["line"], document, replacement)
                    if updated != document:
                        changes.append(dict(path=path, mode=mode, type="blob", content=updated))
                        note = "updates the rule" if replacement else "removes the rule"
                        explanation = f"{explanation} and {note}" if explanation else note
            if implementation.get("empty") and len(changes) == len(implementation["changes"]):
                raise ValueError("Follow-up leaves no change against the audited snapshot")
            followup = dict(changes=changes, explanation=explanation, decisions=decisions)
            result = audit.validate_result(result | {"followup": followup})
            audit.pull_request_body(result)
            outcome.clear()
            outcome.update(result=result, status="accepted")
        except audit.GitHubAPIError:
            raise
        except ValueError as error:
            fail(item, outcome, f"rejected follow-up: {error}")


def main(command):
    plan, outcomes = batch.load_batch(batch.RESULTS)
    if command in ("gpt", "opus", "select"):
        phase = os.environ["AUDIT_PHASE"]
        number = int(os.environ["AUDIT_ROUND"])
        if phase not in ("suggestions", "wording") or not 1 <= number <= MAX_ROUNDS:
            raise ValueError("Invalid deliberation phase or round")
        prompts, work = round_step(plan, outcomes, phase, number, command)
        if command == "select":
            audit.output("work", str(work).lower())
        else:
            batch.write_tasks(TASKS, prompts)
    elif command == "implement":
        prompts = implementation_tasks(plan, outcomes)
        batch.write_tasks(TASKS, prompts)
        for slot in prompts:
            outcome = next(outcome for item, outcome in zip(plan["work"], outcomes, strict=True)
                           if item["slot"] == slot)
            (TASKS / f"{slot}.patch").write_bytes(outcome["diff"].encode())
    elif command == "collect":
        collect_implementation(plan, outcomes)
        audit.output("work", str(any(ready_for_discussion("wording", outcome) for outcome in outcomes)).lower())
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
