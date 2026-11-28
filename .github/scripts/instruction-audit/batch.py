import hashlib
import html
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode

import audit
from rules import INSTRUCTIONS, remaining_rules


MAX_WORKERS = 4
PLAN = Path("audit-plan.json")
PROMPTS = Path("audit-prompts")
WORKERS = Path("audit-workers")
RESULTS = Path("audit-results.json")


def prepare(repo, checkout, *, publish, continuation):
    head, blob, saved = audit.read_state(repo)
    if continuation and (head is None or continuation != f"batch:{head}"):
        raise ValueError("Audit state changed since the preceding batch")
    saved = saved or {"version": 1, "pass": head or "initial", "anchor": None, "rules": {}}
    plan = dict(repo=repo, head=head, blob=blob, state=saved, publish=publish,
                snapshot=None, work=[], more=False, capacity=False)
    slots = min(MAX_WORKERS, audit.pr_slots(repo)) if publish else 1
    if not slots:
        audit.summary("Open audit PR limit reached. No workers started.")
        plan["capacity"] = True
        return plan, {}

    base, sha, tree, entries = audit.snapshot(repo, checkout)
    plan["snapshot"] = dict(repo=repo, base=base, sha=sha, tree=tree)
    documents = {path: audit.read_blob(checkout, oid) for path, (_, oid) in entries.items()
                 if INSTRUCTIONS.fullmatch(path)}
    occurrences = Counter()
    fresh, retries = [], []
    for rule, _ in remaining_rules(documents, saved["anchor"]):
        pair = (rule.path, rule.text)
        occurrences[pair] += 1
        key = hashlib.sha256(json.dumps((*pair, occurrences[pair])).encode()).hexdigest()
        status = saved["rules"].get(key)
        if status is None:
            fresh.append((key, rule))
        elif status == "retry":
            retries.append((key, rule))
    queue = fresh + retries
    plan["more"] = len(queue) > slots
    prompts = {}
    for slot, (key, rule) in enumerate(queue[:slots], 1):
        plan["work"].append(dict(slot=str(slot), key=key, rule=rule.anchor, line=rule.first_line))
        prompts[str(slot)] = audit.audit_prompt(rule, documents[rule.path], publish_fixes=publish)
    audit.summary(f"Selected {len(prompts)} rule(s) on `{sha}`.")
    return plan, prompts


def worker_results(plan, directory):
    outcomes = []
    for item in plan["work"]:
        slot = item["slot"]
        label = f"{item['rule']['path']}:{item['line']}"
        marker = directory / f"instruction-audit-worker-status-{slot}" / "worker-status.txt"
        status = marker.read_text(encoding="utf-8").strip() if marker.is_file() else "unavailable"
        if status not in ("available", "unavailable"):
            raise ValueError("Invalid trusted worker status")
        if status == "available":
            accepted = directory / f"instruction-audit-worker-accepted-{slot}" / "worker-accepted.txt"
            status = "accepted" if accepted.is_file() else "failed"
        result = None
        if status == "accepted":
            judgment = directory / f"instruction-audit-judgment-{slot}" / "instruction-audit.json"
            try:
                if judgment.is_symlink() or not judgment.is_file() or judgment.stat().st_size > audit.RESULT_LIMIT:
                    raise ValueError("Missing or oversized worker judgment")
                with tempfile.TemporaryDirectory(prefix="instruction-audit-validation-",
                                                 dir=os.environ["RUNNER_TEMP"]) as folder:
                    result = audit.assess(plan["snapshot"], item["rule"], json.loads(judgment.read_bytes()),
                                          Path(folder), publish_fixes=plan["publish"])
                if result["fix"] is not None:
                    audit.pull_request_body(result)
                if len(json.dumps(result, ensure_ascii=False).encode()) > audit.RESULT_LIMIT:
                    raise ValueError("Audit result exceeds the size limit")
            except audit.GitHubAPIError:
                raise
            except ValueError:
                result, status = None, "failed"
                audit.summary(f"`{label}`: invalid audit judgment or fix.")
        audit.summary(f"`{label}`: `{result['status'] if result else status}`."
                      + (f"\n\n<pre>{html.escape(result['reason'])}</pre>" if result else ""))
        outcomes.append({"status": status, "result": result})
    return outcomes


def publish_once(result, branch):
    repo = result["repo"]
    query = urlencode({"state": "all", "head": f"{repo.split('/')[0]}:{branch}"})
    prs = audit.api(repo, f"/pulls?{query}", token=os.environ["PR_TOKEN"])
    if prs:
        if len(prs) != 1 or prs[0]["head"]["ref"] != branch or prs[0]["head"]["repo"]["full_name"].lower() != repo:
            raise ValueError("Could not verify the previously published audit PR")
        audit.summary(f"Previously opened PR: https://github.com/{repo}/pull/{int(prs[0]['number'])}")
        return
    audit.create_branch(result, branch)
    audit.publish(result, branch)


def finalize(plan, outcomes):
    if plan["capacity"]:
        return None
    repo, saved = plan["repo"], plan["state"]
    if audit.state_head(repo) != plan["head"]:
        raise ValueError("Audit state changed before batch publication")
    progress = dict(saved["rules"])
    paused = report_finding = at_capacity = False
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        key = item["key"]
        old = progress.get(key)
        status, result = outcome["status"], outcome["result"]
        if status == "unavailable":
            paused = True
            continue
        if result is not None:
            if result["status"] in ("clean", "not_auditable"):
                progress[key] = "done"
                continue
            if not plan["publish"]:
                report_finding = True
                continue
            if result["fix"] is not None:
                branch = f"{audit.FIX_PREFIX}{saved['pass']}-{key}"
                try:
                    publish_once(result, branch)
                except audit.CapacityReached:
                    at_capacity = True
                else:
                    progress[key] = "done"
                continue
        progress[key] = "unresolved" if old == "retry" else "retry"
        label = f"{item['rule']['path']}:{item['line']}"
        if old == "retry":
            audit.summary(f"`{label}`: unresolved after two attempts; set aside for this pass.")
        else:
            audit.summary(f"`{label}`: eligible for one retry in a later batch.")

    more = plan["more"] or any(progress.get(item["key"]) not in ("done", "unresolved") for item in plan["work"])
    if not more:
        audit.write_state(repo, plan["head"], plan["blob"], None)
        unresolved = sum(status == "unresolved" for status in progress.values())
        audit.summary(f"Pass complete. Unresolved rules set aside: {unresolved}. "
                      "The next manual dispatch starts at the beginning.")
        return None
    head = (audit.write_state(repo, plan["head"], plan["blob"], saved | {"rules": progress})
            if progress != saved["rules"] else plan["head"])
    if paused:
        audit.summary("Paused: a worker was unavailable. Its retry allowance was not used.")
    if not at_capacity and any((outcome["result"] or {}).get("fix") is not None for outcome in outcomes):
        at_capacity = not audit.pr_slots(repo)
    if at_capacity:
        audit.summary("Open audit PR limit reached. Unpublished findings remain pending.")
    if paused or report_finding or at_capacity:
        return None
    if head is None or head == plan["head"]:
        raise ValueError("No audit progress saved; refusing to dispatch another batch")
    return f"batch:{head}"


def main(command):
    if command == "prepare":
        with tempfile.TemporaryDirectory(prefix="instruction-audit-snapshot-", dir=os.environ["RUNNER_TEMP"]) as folder:
            plan, prompts = prepare(audit.target(), Path(folder), publish=os.environ["AUDIT_PUBLISH"] == "true",
                                    continuation=os.environ["AUDIT_CONTINUATION"])
        PLAN.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        PROMPTS.mkdir()
        for slot, prompt in prompts.items():
            (PROMPTS / f"{slot}.txt").write_text(prompt, encoding="utf-8")
        audit.output("snapshot", (plan["snapshot"] or {}).get("sha", ""))
        audit.output("slots", json.dumps(list(prompts)))
        audit.output("work", str(bool(prompts)).lower())
    elif command == "assess":
        plan = json.loads(PLAN.read_bytes())
        outcomes = worker_results(plan, WORKERS)
        data = json.dumps({"plan": plan, "outcomes": outcomes}, ensure_ascii=False).encode()
        RESULTS.write_bytes(data)
        audit.output("digest", hashlib.sha256(data).hexdigest())
        audit.output("fix", str(any((outcome["result"] or {}).get("fix") is not None
                                    for outcome in outcomes)).lower())
    elif command == "finalize":
        if RESULTS.is_symlink() or RESULTS.stat().st_size > (MAX_WORKERS + 1) * audit.RESULT_LIMIT:
            raise ValueError("Invalid batch artifact")
        data = RESULTS.read_bytes()
        if hashlib.sha256(data).hexdigest() != os.environ["RESULT_DIGEST"]:
            raise ValueError("Batch artifact digest mismatch")
        batch = json.loads(data)
        if batch["plan"]["repo"] != audit.target():
            raise ValueError("Audit plan is for a different repository")
        for outcome in batch["outcomes"]:
            if outcome["result"] is not None:
                audit.validate_result(outcome["result"])
        audit.output("next", finalize(batch["plan"], batch["outcomes"]) or "")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except audit.GitHubAPIError as error:
        raise SystemExit(str(error)) from None
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error) if type(error) is ValueError else "Malformed audit or GitHub response") from None
