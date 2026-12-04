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


def capacity(repo, config):
    if not config["publish_audit_fixes"]:
        return 1
    # The central installation token is for shared-workflows, not the public target's PRs.
    return min(config["max_audit_workers"], hosted.pr_slots(repo, config["max_open_audit_prs"], token=""))


def available(state):
    if state["publish"] and state["recovery"]:
        return []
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
    workers.update((ticket, dict(run=None, rule=None, issued=now, snapshot=None, branch=None)) for ticket in tickets)
    return tickets


def block(state, worker):
    key = worker["rule"]
    state["outcomes"][key] = "blocked_retry" if state["outcomes"].get(key) == "retry" else "blocked"
    state["recovery"][key] = hosted.worker_publication(worker)


def reconcile(repo, state):
    for key, publication in list(state["recovery"].items()):
        if state["outcomes"].get(key) not in ("blocked", "blocked_retry"):
            continue
        try:
            url = hosted.reconcile_publication(repo, publication)
        except (hosted.PublicationUnconfirmed, audit.GitHubAPIError, OSError) as error:
            audit.summary(f"Publication for `{publication['branch']}` remains on hold: {error}.")
            continue
        outcome = state["outcomes"].pop(key)
        del state["recovery"][key]
        if url is not None:
            state["outcomes"][key] = "done"
            audit.summary("Recovered published audit PR: " + url)
        else:
            if outcome == "blocked_retry":
                state["outcomes"][key] = "retry"
            audit.summary(f"No PR or ref found for `{publication['branch']}`. Current rules are eligible again.")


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
            if state["publish"]:
                block(state, worker)
            else:
                state["outcomes"][worker["rule"]] = "retry"
            audit.summary(f"Released the unsettled claim from run `{run}`.")
        del workers[ticket]


def save(repo, head, state):
    workers = state["workers"]
    rules = set(state["rules"])
    retained = rules | {worker["rule"] for worker in workers.values()} | state["recovery"].keys()
    outcomes = state["outcomes"]
    for key in outcomes.keys() - retained:
        del outcomes[key]
    complete = (not state["recovery"] and not any(worker["run"] for worker in workers.values())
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
    publish = config["publish_audit_fixes"]
    before = None
    if "version" in state:
        before = len(state["workers"]), state["rules"], len(state["recovery"]), state["publish"]
    else:
        if state:
            audit.summary("Starting a new pass because the legacy cursor has no per-rule outcomes.")
        state = dict(version=hosted.STATE_VERSION, rules=[], workers={}, outcomes={}, recovery={}, publish=publish)
    reap(state, now)
    if state["publish"] != publish and not any(worker["run"] for worker in state["workers"].values()):
        state["workers"].clear()
        state["publish"] = publish
    refresh_rules(repo, checkout, state)
    reconcile(repo, state)
    eligible = available(state) if state["publish"] == publish else []
    tickets = reserve(state, capacity(repo, config), now, len(eligible)) if eligible else []
    if tickets or before != (len(state["workers"]), state["rules"], len(state["recovery"]), state["publish"]):
        save(repo, head, state)
    return tickets


def start(repo, checkout, config, *, ticket, run, now):
    head, state = hosted.read_state(repo)
    publish = config["publish_audit_fixes"]
    workers = state.get("workers", {})
    if ticket not in workers or workers[ticket]["run"] is not None:
        audit.summary("This continuation no longer owns an unclaimed reservation.")
        return None, None, []
    reap(state, now)
    if ticket not in workers:
        save(repo, head, state)
        audit.summary("The launch reservation expired.")
        return None, None, []
    if any(worker["run"] == run for worker in workers.values()):
        raise ValueError("This run already owns an audit claim")
    if state["publish"] != publish:
        del workers[ticket]
        save(repo, head, state)
        audit.summary("Publication settings changed. The next scan can apply them once active workers finish.")
        return None, None, []
    if publish and state["recovery"]:
        del workers[ticket]
        save(repo, head, state)
        audit.summary("New publish work is on hold until the original publication is confirmed.")
        return None, None, []

    limit = capacity(repo, config)
    if len(workers) > limit:
        del workers[ticket]
        save(repo, head, state)
        audit.summary("No audit worker slot is available.")
        return None, None, []

    snapshot, documents, rules = refresh_rules(repo, checkout, state)

    queue = available(state)
    if not queue:
        del workers[ticket]
        if not save(repo, head, state):
            audit.summary("No eligible unclaimed rules.")
        return None, None, []

    key = queue[0]
    rule = rules[key]
    selection = snapshot | dict(rule=rule.descriptor, first_line=rule.first_line, last_line=rule.last_line)
    claim_snapshot = {field: snapshot[field] for field in ("base", "sha", "tree")}
    workers[ticket] = dict(run=run, rule=key, issued=now, snapshot=claim_snapshot, branch=hosted.fix_branch(selection))
    tickets = reserve(state, limit, now, len(queue) - 1)
    save(repo, head, state)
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
            or worker["branch"] != hosted.fix_branch(selection)
            or any(selection[field] != value for field, value in worker["snapshot"].items())):
        raise ValueError("This run no longer owns the selected audit claim")
    return head, state


def settle(repo, config, plan, *, run, now, outcome):
    head, state = require_claim(repo, plan, run)
    key = plan["rule"]
    if key in state["recovery"] and outcome != "blocked":
        raise ValueError("Cannot settle a pending publication as " + outcome)
    worker = state["workers"].pop(plan["ticket"])
    pause = False
    if outcome == "report":
        if plan["publish"] or state["workers"]:
            raise ValueError("A report must not stop a publish-mode or concurrent pass")
        state["outcomes"][key] = "done"
        pause = True
        audit.summary("Audit-only check reported a finding. No immediate continuation was reserved.")
    elif outcome in ("clean", "not_auditable", "published", "discarded"):
        state["outcomes"][key] = "done"
    elif outcome == "capacity" and plan["publish"]:
        audit.summary("The rule remains eligible when an audit PR slot opens.")
    elif outcome == "deferred" and plan["publish"]:
        audit.summary("The rule remains eligible after publication recovery.")
    elif outcome == "blocked" and plan["publish"]:
        block(state, worker)
        audit.summary("Publication was not confirmed. The next scan will check the original bot branch and PR.")
    elif outcome in ("unavailable", "unresolved"):
        if not plan["publish"]:
            state["outcomes"][key] = "retry"
            pause = True
            audit.summary("The audit-only check could not finish. No immediate continuation was reserved.")
        elif state["outcomes"].get(key) == "retry":
            state["outcomes"][key] = "unresolved"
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


def publish(repo, plan, run):
    head, state = require_claim(repo, plan, run)
    result = audit.load_result()
    if not plan["publish"] or "followup" not in result or any(
        result[key] != value for key, value in plan["selection"].items()
    ):
        raise ValueError("The reviewed fix does not match the active audit claim")
    recovery = state["recovery"]
    if recovery:
        audit.output("deferred", "true")
        audit.summary("No new PR opened while a prior publication is unconfirmed.")
        return

    key = plan["rule"]
    central_token = os.environ["GH_TOKEN"]

    def mark_pending():
        nonlocal head
        recovery[key] = hosted.worker_publication(state["workers"][plan["ticket"]])
        head = hosted.write_state(repo, head, state, token=central_token)

    os.environ["GH_TOKEN"] = audit.text(os.environ.pop("PUBLISH_TOKEN"), 512)
    try:
        hosted.publish(repo, result, before_publish=mark_pending)
    except hosted.CapacityReached as error:
        audit.summary(str(error))
        audit.output("at_capacity", "true")
    except hosted.PublicationUnconfirmed:
        if key not in recovery:
            mark_pending()
        raise
    finally:
        os.environ["GH_TOKEN"] = central_token
    if key in recovery:
        del recovery[key]
        hosted.write_state(repo, head, state)


def dispatch(repo, tickets):
    if type(tickets) is not list or len(tickets) > hosted.MAX_WORKERS or len(set(tickets)) != len(tickets):
        raise ValueError("Invalid launch reservation list")
    for ticket in tickets:
        audit.text(ticket, 32, hosted.TICKET)
    failed = []
    for ticket in tickets:
        try:
            response = audit.api(hosted.CENTRAL, "/actions/workflows/instruction-audit.yml/dispatches",
                                 method="POST", body={"ref": "trask-instruction-audit-pilot", "return_run_details": True,
                                                      "inputs": {"repository": repo.split("/")[1],
                                                                 "continuation": ticket}})
            if response is not None:
                run = audit.text(str(response["workflow_run_id"]), 20, hosted.RUN)
                audit.summary(f"Dispatched continuation: https://github.com/{hosted.CENTRAL}/actions/runs/{run}")
        except (audit.GitHubAPIError, OSError, ValueError, KeyError):
            audit.summary(f"Could not confirm dispatch for reservation `{ticket}`.")
            failed.append(ticket)
    if failed:
        raise ValueError("Some dispatches were not confirmed. Unclaimed reservations expire after 30 minutes.")


def main(command):
    if command == "refill-targets":
        targets = list(hosted.enrollment()) if os.environ["GITHUB_EVENT_NAME"] == "schedule" else [
            hosted.target().split("/")[1]
        ]
        audit.output("repositories", json.dumps(targets))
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
        audit.summary(f"Scan reserved {len(tickets)} workers.")
        dispatch(repo, tickets)
    elif command == "start":
        ticket = audit.text(os.environ["AUDIT_CONTINUATION"], 32, hosted.TICKET)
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
        publish(repo, load_plan(repo), run)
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
