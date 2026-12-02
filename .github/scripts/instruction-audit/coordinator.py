import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

import audit
import hosted


RESERVATION_SECONDS = 30 * 60
TERMINAL = ("done", "unresolved")
BLOCKED = ("blocked", "blocked_retry")


def capacity(repo, config):
    if not config["publish_audit_fixes"]:
        return 1
    # The central installation token is for shared-workflows, not the public target's PRs.
    return min(config["max_audit_workers"], hosted.pr_slots(repo, config["max_open_audit_prs"], token=""))


def available(state):
    claimed = {worker["rule"] for worker in state["workers"].values()}
    fresh, retries = [], []
    for rule in state["rules"]:
        if rule in claimed:
            continue
        outcome = state["outcomes"].get(rule)
        if outcome is None:
            fresh.append(rule)
        elif outcome == "retry":
            retries.append(rule)
    return fresh + retries


def reserve(state, limit, now, eligible):
    workers = state["workers"]
    pending = sum(worker["run"] is None for worker in workers.values())
    tickets = [uuid.uuid4().hex for _ in range(max(0, min(limit - len(workers), eligible - pending)))]
    workers.update((ticket, dict(run=None, rule=None, issued=now, snapshot=None)) for ticket in tickets)
    return tickets


def block(state, worker):
    key = worker["rule"]
    state["outcomes"][key] = "blocked_retry" if state["outcomes"].get(key) == "retry" else "blocked"
    if state["publish"]:
        state["recovery"][key] = worker["snapshot"]


def reap(state, now):
    workers = state["workers"]
    for ticket, worker in list(workers.items()):
        if worker["run"] is None:
            if now - worker["issued"] < RESERVATION_SECONDS:
                continue
            audit.summary(f"Released expired launch reservation `{ticket}`.")
        else:
            run = worker["run"]
            if audit.api(hosted.CENTRAL, f"/actions/runs/{run}")["status"] != "completed":
                continue
            # A run without settlement may have reached the publisher. Retry only on a manual resume.
            block(state, worker)
            audit.summary(f"Released the unsettled claim from run `{run}`.")
        del workers[ticket]


def save(repo, head, state):
    workers = state["workers"]
    rules = set(state["rules"])
    retained = rules | {worker["rule"] for worker in workers.values()} | state["recovery"].keys()
    outcomes = state["outcomes"]
    for key in outcomes.keys() - retained:
        del outcomes[key]
    complete = (not any(worker["run"] for worker in workers.values())
                and all(outcomes.get(rule) in TERMINAL for rule in rules))
    if complete:
        workers.clear()
        unresolved = sum(outcomes[key] == "unresolved" for key in rules)
        audit.summary(f"All current rules handled. Rules set aside after two attempts: {unresolved}.")
    hosted.write_state(repo, head, state)
    return complete


def refresh_rules(repo, checkout, state):
    meta = audit.api(repo)
    if (meta["full_name"].lower() != repo or meta["visibility"] != "public"
            or meta["archived"] or meta["disabled"]):
        raise ValueError("Audit target must be an active public repository")
    snapshot, documents, rules = audit.read_rules(repo, checkout)
    state["rules"] = list(rules)
    return snapshot, documents, rules


def refill(repo, checkout, config, *, now):
    head, state = hosted.read_state(repo)
    if "version" not in state or state["publish"] != config["publish_audit_fixes"]:
        return []
    before = len(state["workers"]), state["rules"]
    reap(state, now)
    refresh_rules(repo, checkout, state)
    eligible = available(state)
    tickets = reserve(state, capacity(repo, config), now, len(eligible)) if eligible else []
    if tickets or (len(state["workers"]), state["rules"]) != before:
        save(repo, head, state)
    return tickets


def start(repo, checkout, config, *, ticket, run, now):
    head, state = hosted.read_state(repo)
    publish = config["publish_audit_fixes"]
    rolling = "version" in state
    internal = bool(ticket)
    if internal and (not rolling or ticket not in state["workers"]
                     or state["workers"][ticket]["run"] is not None):
        audit.summary("This continuation no longer owns an unclaimed reservation.")
        return None, None, []
    if rolling:
        reap(state, now)
        workers = state["workers"]
        if internal and ticket not in workers:
            save(repo, head, state)
            audit.summary("The launch reservation expired. Dispatch manually to resume if needed.")
            return None, None, []
        if any(worker["run"] == run for worker in workers.values()):
            raise ValueError("This run already owns an audit claim")
        active = sum(worker["run"] is not None for worker in workers.values())
        if state["publish"] != publish:
            if active or internal:
                workers.pop(ticket, None)
                save(repo, head, state)
                audit.summary("Publication settings changed. Resume manually after active workers finish.")
                return None, None, []
            state["publish"] = publish
        if not internal and not active:
            # Delayed dispatches with these tickets cannot start a second worker.
            workers.clear()
    else:
        workers = {}

    limit = capacity(repo, config)
    # Pending continuations hold capacity too; the current run may use its own reservation.
    if limit <= len(workers) - int(internal):
        if internal:
            del workers[ticket]
        if rolling:
            save(repo, head, state)
        audit.summary("No audit worker slot is available. The saved pass can be resumed later.")
        return None, None, []

    if rolling:
        if not internal:
            for key, outcome in list(state["outcomes"].items()):
                if outcome == "blocked":
                    del state["outcomes"][key]
                elif outcome == "blocked_retry":
                    state["outcomes"][key] = "retry"
    else:
        if state:
            audit.summary("Starting a new pass because the legacy cursor has no per-rule outcomes.")
        state = dict(version=hosted.STATE_VERSION, workers=workers, outcomes={}, recovery={}, publish=publish)
    snapshot, documents, rules = refresh_rules(repo, checkout, state)

    queue = available(state)
    if not queue:
        workers.pop(ticket, None)
        if not save(repo, head, state):
            audit.summary("No eligible unclaimed rules. An unfinished pass can be resumed manually.")
        return None, None, []

    key = queue[0]
    recovery = state["recovery"].get(key) if publish else None
    claim_snapshot = {field: snapshot[field] for field in ("base", "sha", "tree")}
    if recovery and recovery != claim_snapshot:
        # Replay possible publication against the same snapshot so it can find the original PR.
        with tempfile.TemporaryDirectory(prefix="instruction-audit-recovery-") as directory:
            snapshot, documents, rules = audit.read_rules(repo, Path(directory), recovery["sha"])
        if any(snapshot[field] != value for field, value in recovery.items()) or key not in rules:
            raise ValueError("The original publication snapshot does not match the saved recovery claim")
        claim_snapshot = recovery
    rule = rules[key]
    ticket = ticket or uuid.uuid4().hex
    workers[ticket] = dict(run=run, rule=key, issued=now, snapshot=claim_snapshot)
    tickets = reserve(state, limit, now, len(queue) - 1)
    save(repo, head, state)
    selection = snapshot | dict(rule=rule.descriptor, first_line=rule.first_line, last_line=rule.last_line)
    audit.summary(f"Claimed `{rule.path}:{rule.first_line}-{rule.last_line}` on `{snapshot['sha']}`.")
    return (dict(ticket=ticket, rule=key, selection=selection, publish=publish),
            audit.audit_prompt(rule, documents[rule.path]), tickets)


def load_plan(repo):
    if audit.PLAN.is_symlink() or audit.PLAN.stat().st_size > hosted.STATE_LIMIT:
        raise ValueError("Invalid audit plan artifact")
    plan = json.loads(audit.PLAN.read_bytes())
    audit.fields(plan, "ticket", "rule", "selection", "publish")
    audit.text(plan["ticket"], 32, hosted.TICKET)
    hosted.validate_rule_id(plan["rule"])
    selection = plan["selection"]
    audit.fields(selection, "repo", "sha", "base", "tree", "rule", "first_line", "last_line")
    if selection["repo"] != repo or type(plan["publish"]) is not bool:
        raise ValueError("Invalid audit plan")
    return plan


def require_claim(repo, plan, run):
    head, state = hosted.read_state(repo)
    selection = plan["selection"]
    worker = state.get("workers", {}).get(plan["ticket"])
    if (not worker or worker["run"] != run or worker["rule"] != plan["rule"]
            or state["publish"] != plan["publish"]
            or any(selection[field] != value for field, value in worker["snapshot"].items())):
        raise ValueError("This run no longer owns the selected audit claim")
    return head, state


def settle(repo, config, plan, *, run, now, outcome):
    head, state = require_claim(repo, plan, run)
    worker = state["workers"].pop(plan["ticket"])
    key = plan["rule"]
    pause = False
    if outcome == "report":
        if plan["publish"] or state["workers"]:
            raise ValueError("A report must not stop a publish-mode or concurrent pass")
        state["outcomes"][key] = "done"
        state["recovery"].pop(key, None)
        pause = True
        audit.summary("Audit-only check reported a finding. No immediate continuation was reserved.")
    elif outcome in ("clean", "not_auditable", "published", "discarded"):
        state["outcomes"][key] = "done"
        state["recovery"].pop(key, None)
    elif outcome == "capacity" and plan["publish"]:
        audit.summary("The rule remains eligible when an audit PR slot opens.")
    elif outcome == "blocked":
        block(state, worker)
        audit.summary("Publication was not confirmed. The rule is held for a manual resume.")
    elif outcome in ("unavailable", "unresolved"):
        if not plan["publish"]:
            block(state, worker)
            pause = True
            audit.summary("The audit-only check could not finish. The rule waits for a manual retry.")
        elif state["outcomes"].get(key) == "retry":
            state["outcomes"][key] = "unresolved"
            state["recovery"].pop(key, None)
            audit.summary(f"Rule {key} is unresolved after two attempts and is set aside for this pass.")
        else:
            state["outcomes"][key] = "retry"
            audit.summary(f"Rule {key} is eligible for one retry after unattempted rules.")
    else:
        raise ValueError("Unknown audit settlement outcome")

    reap(state, now)
    eligible = available(state)
    tickets = []
    if not pause and eligible and state["publish"] == config["publish_audit_fixes"]:
        tickets = reserve(state, capacity(repo, config), now, len(eligible))
    save(repo, head, state)
    return tickets


def dispatch(repo, tickets):
    if type(tickets) is not list or len(tickets) > hosted.MAX_WORKERS or len(set(tickets)) != len(tickets):
        raise ValueError("Invalid launch reservation list")
    for ticket in tickets:
        audit.text(ticket, 32, hosted.TICKET)
    failed = []
    for ticket in tickets:
        try:
            response = audit.api(hosted.CENTRAL, "/actions/workflows/instruction-audit.yml/dispatches",
                                 method="POST", body={"ref": "main", "return_run_details": True,
                                                      "inputs": {"repository": repo.split("/")[1],
                                                                 "continuation": ticket}})
            if response is not None:
                run = audit.text(str(response["workflow_run_id"]), 20, hosted.RUN)
                audit.summary(f"Dispatched continuation: https://github.com/{hosted.CENTRAL}/actions/runs/{run}")
        except (audit.GitHubAPIError, OSError, ValueError, KeyError):
            audit.summary(f"Could not confirm dispatch for reservation `{ticket}`.")
            failed.append(ticket)
    if failed:
        raise ValueError("Some dispatches were not confirmed. Reservations were saved; resume manually if needed.")


def main(command):
    if command == "refill-targets":
        audit.output("repositories", json.dumps(list(hosted.enrollment())))
        return
    repo = hosted.target()
    config = hosted.settings(repo.split("/")[1])
    os.environ["AUDIT_ORCHESTRATOR"] = hosted.CENTRAL
    os.environ["GITHUB_REPOSITORY"] = repo
    run = audit.text(os.environ["GITHUB_RUN_ID"], 20, hosted.RUN)
    now = int(time.time())
    if command == "refill":
        with tempfile.TemporaryDirectory(prefix="instruction-audit-refill-") as directory:
            tickets = refill(repo, Path(directory), config, now=now)
        audit.summary(f"Hourly refill reserved {len(tickets)} workers.")
        dispatch(repo, tickets)
    elif command == "start":
        ticket = os.environ.get("AUDIT_CONTINUATION", "")
        if ticket:
            audit.text(ticket, 32, hosted.TICKET)
        with tempfile.TemporaryDirectory(prefix="instruction-audit-") as directory:
            plan, prompt, tickets = start(repo, Path(directory), config, ticket=ticket, run=run, now=now)
        work = plan is not None
        if work:
            audit.PLAN.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            Path("task.txt").write_text(prompt, encoding="utf-8")
            audit.output("snapshot", plan["selection"]["sha"])
        audit.output("repository", repo)
        audit.output("work", str(work).lower())
        audit.output("continuations", json.dumps(tickets))
    elif command == "settle":
        plan = load_plan(repo)
        tickets = settle(repo, config, plan, run=run, now=now, outcome=os.environ["AUDIT_OUTCOME"])
        audit.output("continuations", json.dumps(tickets))
    elif command == "publish":
        plan = load_plan(repo)
        require_claim(repo, plan, run)
        result = audit.load_result()
        if not plan["publish"] or "followup" not in result or any(
            result[key] != value for key, value in plan["selection"].items()
        ):
            raise ValueError("The reviewed fix does not match the active audit claim")
        os.environ["GH_TOKEN"] = audit.text(os.environ.pop("PUBLISH_TOKEN"), 512)
        try:
            hosted.publish(repo, result)
        except hosted.CapacityReached as error:
            audit.summary(str(error))
            audit.output("at_capacity", "true")
    elif command == "dispatch":
        dispatch(repo, json.loads(os.environ["AUDIT_TICKETS"]))
    else:
        raise ValueError("Unknown central audit command")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error) if type(error) is ValueError or isinstance(error, audit.GitHubAPIError)
                         else "Malformed audit response") from None
