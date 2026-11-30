import hashlib
import os
import sys
import tempfile
from pathlib import Path

import audit
import batch
from rules import blocks


def replay_input(value):
    run, separator, extra = value.partition(":")
    if separator and extra not in ("opus-control", "draft"):
        raise ValueError("Invalid replay option")
    return audit.text(run, 20, audit.RUN_ID), extra


def verify_source(run, *, publish, continuation, option=""):
    if continuation:
        raise ValueError("A replay cannot continue an audit pass")
    if publish != (option == "draft"):
        raise ValueError("Draft replay publication requires both :draft and publish=true")
    audit.text(run, 20, audit.RUN_ID)
    repo = audit.target()
    workflow, _, ref = os.environ["GITHUB_WORKFLOW_REF"].partition("@")
    source = audit.api(repo, f"/actions/runs/{run}")
    if (source["event"] != "workflow_dispatch" or source["conclusion"] != "success"
            or source["run_attempt"] != 1
            or f"{repo}/{source['path']}" != workflow
            or f"refs/heads/{source['head_branch']}" != ref
            or (source["head_repository"] or {}).get("full_name", "").lower() != repo):
        raise ValueError("Replay source must be a successful first attempt of this caller workflow and branch")


def prepare_replay(data, run, checkout, *, option=""):
    plan, outcomes = batch.decode_batch(data)
    item, = plan["work"]
    outcome, = outcomes
    result = outcome["result"]
    audit.fields(item, "slot", "key", "rule", "line")
    audit.fields(outcome, "status", "result", "diff")
    if (plan["publish"] is not True or item["slot"] != "1" or outcome["status"] != "accepted"
            or not result or not result["fix"] or "followup" in result or item["rule"] != result["rule"]):
        raise ValueError("Expected one validated fix before review")

    snapshot = plan["snapshot"]
    if snapshot != {key: result[key] for key in ("repo", "base", "sha", "tree")}:
        raise ValueError("Replay fix does not match the audit plan")
    repo = plan["repo"]
    _, sha, tree, entries = audit.snapshot(repo, checkout, snapshot["sha"])
    if (sha, tree) != (snapshot["sha"], snapshot["tree"]):
        raise ValueError("Replay snapshot does not match the original audit")
    anchor = item["rule"]
    path = anchor["path"]
    document = audit.read_blob(checkout, entries[path][1])
    if not any(block.first_line == item["line"] and block.anchor == anchor for block in blocks(path, document)):
        raise ValueError("Replay rule does not match the audited snapshot")
    changes, _ = audit.patch_changes(checkout, sha, outcome["diff"])
    if changes != result["fix"] or any(change["path"] == path for change in changes):
        raise ValueError("Replay patch does not match the original validated fix")

    digest = hashlib.sha256(outcome["diff"].encode()).hexdigest()
    publication = "may open one draft but does not update" if option == "draft" else "does not publish or update"
    audit.summary(f"Replaying the validated patch for `{batch.rule_label(item)}` from "
                  f"[run {run}](https://github.com/{repo}/actions/runs/{run}) at `{sha}`. "
                  f"Staged patch SHA-256: `{digest}`. This run {publication} audit state.")
    replay_plan = dict(repo=repo, publish=False, snapshot=snapshot, work=[item], replay_run=run)
    if option == "opus-control":
        replay_plan["opus_control"] = True
    elif option == "draft":
        replay_plan["draft"] = True
    return replay_plan, outcomes


def final_patch(plan, outcome, checkout):
    if "replay_run" not in plan or plan["publish"] is not False:
        raise ValueError("Expected a replay outcome without a live audit claim")
    if outcome["status"] == "discarded":
        audit.summary("The reviewers discarded the original fix and kept the rule. No patch.")
        return None
    result = outcome["result"]
    if outcome["status"] != "accepted" or result is None or "followup" not in result:
        raise ValueError(f"Replay ended without a validated decision ({outcome['status']})")
    _, _, tree, _ = audit.snapshot(result["repo"], checkout, result["sha"])
    if tree != result["tree"]:
        raise ValueError("Replay output snapshot does not match the original audit")

    followup = result["followup"]
    start = tree if followup["drop_fix"] else audit.tree_with_changes(checkout, tree, result["fix"])
    end = audit.tree_with_changes(checkout, start, followup["changes"]) if followup["changes"] else start
    if end != followup["tree"]:
        raise ValueError("Replay output does not match the reviewed tree")
    diff = audit.git(checkout, "diff-tree", "--no-commit-id", "-r", "-p", "--text", "--no-renames",
                     "--no-color", "--no-ext-diff", "--no-textconv", tree, end)
    if not diff:
        raise ValueError("Accepted replay produced no change")
    audit.summary("The final patch is available in the `instruction-audit-replay-patch` artifact.")
    return diff


def publish_draft(plan, outcome):
    run = audit.text(plan.get("replay_run"), 20, audit.RUN_ID)
    if plan.get("draft") is not True or plan["publish"] is not False or "ticket" in plan:
        raise ValueError("Expected an explicitly enabled draft replay without a live audit claim")
    if outcome["status"] == "discarded":
        audit.summary("The selected review produced no patch. No draft PR was opened.")
        return
    result = outcome["result"]
    if outcome["status"] != "accepted" or result is None or "followup" not in result:
        raise ValueError("No validated review is available for draft publication")
    if plan["snapshot"] != {key: result[key] for key in ("repo", "base", "sha", "tree")}:
        raise ValueError("The draft result does not match its replay snapshot")
    batch.publish_once(result, f"{audit.FIX_PREFIX}replay-{run}", draft=True)


def main(command):
    if command == "verify":
        run, option = replay_input(os.environ["AUDIT_REPLAY_RUN"])
        verify_source(run, publish=os.environ["AUDIT_PUBLISH"] == "true",
                      continuation=os.environ["AUDIT_CONTINUATION"], option=option)
        audit.output("run", run)
        audit.output("option", option)
        return
    if command == "publish-draft":
        plan, (outcome,) = batch.load_batch(batch.RESULTS)
        publish_draft(plan, outcome)
        return
    with tempfile.TemporaryDirectory(prefix="instruction-audit-replay-", dir=os.environ["RUNNER_TEMP"]) as folder:
        checkout = Path(folder)
        if command == "prepare":
            source = Path(os.environ["RUNNER_TEMP"]) / "instruction-audit-replay" / batch.RESULTS
            run = audit.text(os.environ["AUDIT_REPLAY_RUN"], 20, audit.RUN_ID)
            plan, outcomes = prepare_replay(batch.read_batch(source), run, checkout,
                                            option=os.environ["AUDIT_REPLAY_OPTION"])
            batch.write_batch(batch.RESULTS, plan, outcomes)
            audit.output("snapshot", plan["snapshot"]["sha"])
            audit.output("work", "true")
        elif command == "report":
            plan, outcomes = batch.load_batch(batch.RESULTS)
            outcome, = outcomes
            diff = final_patch(plan, outcome, checkout)
            if diff is not None:
                Path("review.patch").write_bytes(diff)
                audit.output("patch", "true")
        else:
            raise ValueError("Unknown replay phase")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, ValueError) else "Incomplete replay input") from None
