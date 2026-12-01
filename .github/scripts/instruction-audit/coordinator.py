import json
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path

import audit
import batch


RESERVATION_SECONDS = 30 * 60
PREVIOUS_MAX_WORKERS = 8


def new_ticket():
    return uuid.uuid4().hex


def capacity(repo, publish):
    return min(audit.MAX_WORKERS, audit.pr_slots(repo)) if publish else 1


def active_workers(repo, workers, now, workflow_sha):
    active = {}
    prior_revision_active = False
    for ticket, worker in workers.items():
        if worker["run"] is None:
            if now - worker["issued"] < RESERVATION_SECONDS:
                active[ticket] = worker
            else:
                audit.summary(f"Released an expired launch reservation `{ticket}`.")
        else:
            run = audit.api(repo, f"/actions/runs/{worker['run']}")
            if run["status"] == "completed":
                audit.summary(f"Released the unfinished claim from run `{worker['run']}`.")
            else:
                active[ticket] = worker
                prior_revision_active |= not any(
                    workflow.get("sha") == workflow_sha
                    and workflow.get("path", "").split("@", 1)[0].endswith("/.github/workflows/instruction-audit.yml")
                    for workflow in run.get("referenced_workflows") or ()
                )
    return active, prior_revision_active


def launch_limit(saved, limit, prior_revision_active):
    if saved["paused"]:
        return 0
    workers = saved["workers"]
    # Workers on the previous revision cannot read a larger pool. Treat unclaimed
    # reservations as potentially belonging to that revision until they are claimed or expire.
    if prior_revision_active or (len(workers) <= PREVIOUS_MAX_WORKERS
                                 and any(worker["run"] is None for worker in workers.values())):
        return min(limit, PREVIOUS_MAX_WORKERS)
    return limit


def reserve(saved, limit, now, available):
    workers = saved["workers"]
    queued = sum(worker["run"] is None for worker in workers.values())
    needed = max(0, min(limit - len(workers), available - queued))
    tickets = [new_ticket() for _ in range(needed)]
    workers.update((ticket, dict(run=None, key=None, issued=now)) for ticket in tickets)
    return tickets


def finish_pass(repo, head, blob, saved):
    audit.write_state(repo, head, blob, None)
    unresolved = sum(status == "unresolved" for status in saved["rules"].values())
    audit.summary(f"Pass complete. Unresolved rules set aside: {unresolved}. "
                  "The next manual dispatch starts at the beginning.")


def refill(repo, checkout, head, blob, saved, *, now, workflow_sha):
    workers, prior_revision_active = active_workers(repo, saved["workers"], now, workflow_sha)
    pruned = workers != saved["workers"]
    saved["workers"] = workers
    limit = launch_limit(saved, capacity(repo, publish=True), prior_revision_active)
    tickets = []
    if len(workers) < limit:
        _, rule, _, remaining = batch.select_rule(repo, checkout, saved)
        if rule is None and not workers:
            finish_pass(repo, head, blob, saved)
            return []
        tickets = reserve(saved, limit, now, remaining + 1 if rule is not None else 0)
    if pruned or tickets:
        audit.write_state(repo, head, blob, saved)
    audit.summary(f"Refill reserved {len(tickets)} replacement workers.")
    return tickets


def start(repo, checkout, *, publish, continuation, run, now, workflow_sha):
    head, blob, original = audit.read_state(repo)
    rolling = original and original["version"] == audit.STATE_VERSION
    empty = dict(repo=repo, publish=publish, snapshot=None, work=[])
    if continuation == "refill":
        if not publish or not rolling or not original["publish"] or original["paused"]:
            audit.summary("No resumable publish-mode audit pass. Nothing to refill.")
            return empty, {}, []
        return empty, {}, refill(repo, checkout, head, blob, original, now=now, workflow_sha=workflow_sha)
    internal = continuation.startswith("worker:")
    ticket = continuation.removeprefix("worker:") if internal else new_ticket()
    if internal:
        audit.text(ticket, 32, audit.WORKER_ID)
        if not rolling or ticket not in original["workers"]:
            audit.summary("This continuation no longer owns a launch reservation. No rule started.")
            return empty, {}, []
        if publish != original["publish"]:
            raise ValueError("Continuation mode does not match the reservation")
        if original["workers"][ticket]["run"] is not None:
            audit.summary("This continuation was already claimed. No rule started.")
            return empty, {}, []
    elif continuation and (
        rolling or head is None or original is None or continuation != f"batch:{head}"
    ):
        raise ValueError("Audit state changed since the preceding batch")

    saved = original or {"pass": head or "initial", "anchor": None, "rules": {}}
    workers, prior_revision_active = active_workers(repo, saved.get("workers", {}), now, workflow_sha)
    if not internal:
        if any(worker["run"] for worker in workers.values()):
            audit.summary("An instruction audit pass is already active. No rule started.")
            return empty, {}, []
        # A manual resume may replace unclaimed dispatches; their old tickets cannot claim a rule.
        workers = {}
    if internal and ticket not in workers:
        audit.write_state(repo, head, blob, saved | {"workers": workers})
        audit.summary("The launch reservation expired. Dispatch manually to resume if the pass has stopped.")
        return empty, {}, []

    saved = saved | dict(version=audit.STATE_VERSION, publish=publish, workers=workers,
                         paused=internal and saved.get("paused", False))
    limit = 0 if saved["paused"] else capacity(repo, publish)
    claimed = sum(worker["run"] is not None for worker in workers.values())
    if limit <= claimed:
        if internal:
            del workers[ticket]
        if saved != original and (original is not None or workers):
            audit.write_state(repo, head, blob, saved)
        if saved["paused"]:
            audit.summary("The audit is paused. No rule started.")
        elif not limit:
            audit.summary("Open audit PR limit reached. No rule started.")
        else:
            audit.summary("All available PR slots are reserved by active workers. No rule started.")
        return empty, {}, []

    snapshot, rule, prompt, remaining = batch.select_rule(repo, checkout, saved)
    if rule is None:
        workers.pop(ticket, None)
        if workers:
            audit.write_state(repo, head, blob, saved)
            audit.summary("No unclaimed rules remain. Other audit workers are still active.")
        else:
            finish_pass(repo, head, blob, saved)
        return empty, {}, []

    workers[ticket] = dict(run=run, key=rule["key"], issued=now)
    tickets = reserve(saved, launch_limit(saved, limit, prior_revision_active), now, remaining)
    audit.write_state(repo, head, blob, saved)
    audit.summary(f"Claimed `{batch.rule_label(rule)}` on `{snapshot['sha']}`.")
    return empty | dict(ticket=ticket, snapshot=snapshot, work=[rule], remaining=remaining), {"1": prompt}, tickets


def settle(repo, *, ticket, run, now, workflow_sha, plan=None, outcome=None):
    head, blob, saved = audit.read_state(repo)
    if not saved or saved["version"] != audit.STATE_VERSION:
        raise ValueError("The audit worker's state version changed")
    claim = saved["workers"].get(ticket)
    if claim is None or claim["run"] != run:
        raise ValueError("This run no longer owns its audit claim")
    key = claim["key"]
    if plan is not None:
        if (plan["ticket"] != ticket or plan["publish"] != saved["publish"]
                or len(plan["work"]) != 1 or plan["work"][0]["key"] != key):
            raise ValueError("The result does not match the claimed audit rule")
    elif outcome is not None:
        raise ValueError("An audit outcome requires a matching plan")

    status, result = (outcome["status"], outcome["result"]) if outcome is not None else ("unavailable", None)
    if status == "unavailable":
        if result is not None:
            raise ValueError("An unavailable worker cannot supply a result")
        audit.summary("This worker could not finish. Its attempt counts against the rule's retry allowance.")
    blocked = False
    if status == "discarded" or (result is not None and result["status"] in ("clean", "not_auditable")):
        saved["rules"][key] = "done"
    elif result is not None and not saved["publish"]:
        saved["paused"] = True
        audit.summary("Report-only audit stopped at a verified finding.")
    elif result is not None and result["fix"] is not None and result.get("followup"):
        branch = f"{audit.FIX_PREFIX}{saved['pass']}-{key}"
        try:
            batch.publish_once(result, branch)
        except audit.CapacityReached:
            blocked = True
            audit.summary("Open audit PR limit reached. This finding remains pending.")
        else:
            saved["rules"][key] = "done"
    else:
        label = batch.rule_label(plan["work"][0]) if plan is not None else key
        if saved["rules"].get(key) == "retry":
            saved["rules"][key] = "unresolved"
            audit.summary(f"`{label}`: unresolved after two attempts; set aside for this pass.")
        else:
            saved["rules"][key] = "retry"
            audit.summary(f"`{label}`: eligible for one retry after unattempted rules.")

    workers = saved["workers"]
    del workers[ticket]
    saved["workers"], prior_revision_active = active_workers(repo, workers, now, workflow_sha)
    if blocked or saved["paused"]:
        tickets = []
    else:
        limit = capacity(repo, saved["publish"])
        if not limit:
            audit.summary("Open audit PR limit reached. No replacement worker started.")
        # A picker can resume without a result artifact and confirm exhaustion against the current snapshot.
        tickets = reserve(saved, launch_limit(saved, limit, prior_revision_active), now,
                          max(1, plan["remaining"]) if plan is not None else 1)
    audit.write_state(repo, head, blob, saved)
    return tickets


def dispatch(repo, tickets, publish):
    if not tickets:
        return
    workflow_ref = os.environ["GITHUB_WORKFLOW_REF"].split("@", 1)[0]
    caller, _, workflow = workflow_ref.partition("/.github/workflows/")
    if caller.lower() != repo or not re.fullmatch(r"[a-z0-9_.-]+\.ya?ml", workflow):
        raise ValueError("Could not verify the caller workflow for continuation")
    failures = []
    for ticket in tickets:
        try:
            reply = audit.api(repo, f"/actions/workflows/{workflow}/dispatches", method="POST", body={
                "ref": os.environ["GITHUB_REF_NAME"],
                "inputs": {"publish": str(publish).lower(), "continuation": f"worker:{ticket}"},
                "return_run_details": True,
            })
            if reply is not None:
                audit.fields(reply, "workflow_run_id", "run_url", "html_url")
                run = audit.text(str(reply["workflow_run_id"]), 20, audit.RUN_ID)
        except (audit.GitHubAPIError, OSError, json.JSONDecodeError):
            failures.append(ticket)
            continue
        except ValueError:
            failures.append(ticket)
            audit.summary(f"Could not verify the dispatch receipt for reservation `{ticket}`.")
            continue
        if reply is not None:
            audit.summary(f"Dispatched continuation: https://github.com/{repo}/actions/runs/{run}")
            print(f"https://github.com/{repo}/actions/runs/{run}")
        else:
            audit.summary(f"Dispatched continuation for reservation `{ticket}`.")
    if failures:
        raise ValueError("A continuation dispatch could not be confirmed. Reservations were saved; "
                         "do not retry individual dispatches. Resume manually once active runs have finished.")


def main(command):
    repo = audit.target()
    run = audit.text(os.environ["GITHUB_RUN_ID"], 20, audit.RUN_ID)
    now = int(time.time())
    if command == "start":
        publish = os.environ["AUDIT_PUBLISH"] == "true"
        workflow_sha = audit.text(os.environ["AUDIT_WORKFLOW_SHA"], 40, audit.SHA)
        with tempfile.TemporaryDirectory(prefix="instruction-audit-snapshot-", dir=os.environ["RUNNER_TEMP"]) as folder:
            plan, prompts, tickets = start(repo, Path(folder), publish=publish,
                                            continuation=os.environ["AUDIT_CONTINUATION"], run=run, now=now,
                                            workflow_sha=workflow_sha)
        batch.PLAN.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        batch.write_tasks(batch.PROMPTS, prompts)
        audit.output("snapshot", (plan["snapshot"] or {}).get("sha", ""))
        audit.output("ticket", plan.get("ticket", ""))
        audit.output("continuations", json.dumps(tickets))
    elif command == "settle":
        workflow_sha = audit.text(os.environ["AUDIT_WORKFLOW_SHA"], 40, audit.SHA)
        plan = outcome = None
        if os.environ["RESULT_DIGEST"]:
            plan, outcomes = batch.load_batch(batch.RESULTS)
            if len(outcomes) != 1:
                raise ValueError("An audit worker must produce exactly one outcome")
            outcome = outcomes[0]
        ticket = audit.text(os.environ["AUDIT_TICKET"], 32, audit.WORKER_ID)
        tickets = settle(repo, ticket=ticket, run=run, now=now, workflow_sha=workflow_sha, plan=plan, outcome=outcome)
        audit.output("continuations", json.dumps(tickets))
    elif command == "dispatch":
        tickets = json.loads(os.environ["AUDIT_TICKETS"])
        if type(tickets) is not list or len(tickets) > audit.MAX_WORKERS:
            raise ValueError("Invalid audit launch reservations")
        for ticket in tickets:
            audit.text(ticket, 32, audit.WORKER_ID)
        dispatch(repo, tickets, os.environ["AUDIT_PUBLISH"] == "true")
    else:
        raise ValueError("Unknown coordinator command")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error) if isinstance(error, ValueError) else "Incomplete audit coordinator data") from None
