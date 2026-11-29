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


MAX_BATCH_BYTES = 3 * audit.RESULT_LIMIT
PLAN = Path("audit-plan.json")
PROMPTS = Path("audit-prompts")
WORKERS = Path("audit-workers")
FINDINGS = Path("audit-findings.json")
FIXES = Path("audit-fixes.json")
RESULTS = Path("audit-results.json")


def select_rule(repo, checkout, saved):
    base, sha, tree, entries = audit.snapshot(repo, checkout)
    snapshot = dict(repo=repo, base=base, sha=sha, tree=tree)
    documents = {path: audit.read_blob(checkout, oid) for path, (_, oid) in entries.items()
                 if INSTRUCTIONS.fullmatch(path)}
    claimed = {worker["key"] for worker in saved.get("workers", {}).values()}
    occurrences = Counter()
    fresh, retries = [], []
    for rule, _ in remaining_rules(documents, saved["anchor"]):
        pair = (rule.path, rule.text)
        occurrences[pair] += 1
        key = hashlib.sha256(json.dumps((*pair, occurrences[pair])).encode()).hexdigest()
        if key in claimed:
            continue
        status = saved["rules"].get(key)
        if status is None:
            fresh.append((key, rule))
        elif status == "retry":
            retries.append((key, rule))
    queue = fresh + retries
    if not queue:
        return snapshot, None, None, 0
    key, rule = queue[0]
    return (snapshot, dict(slot="1", key=key, rule=rule.anchor, line=rule.first_line),
            audit.audit_prompt(rule, documents[rule.path]), len(queue) - 1)


def worker_response(directory, phase, slot):
    prefix = f"instruction-audit-{phase}"
    marker = directory / f"{prefix}-status-{slot}" / "worker-status.txt"
    status = marker.read_text(encoding="utf-8").strip() if marker.is_file() else "unavailable"
    if status == "unavailable":
        return status, None
    if status != "available":
        raise ValueError("Invalid trusted worker status")
    accepted = directory / f"{prefix}-accepted-{slot}" / "worker-accepted.txt"
    if not accepted.is_file():
        return "failed", None
    result = directory / f"{prefix}-result-{slot}" / "result.json"
    if result.is_symlink() or not result.is_file() or result.stat().st_size > audit.RESULT_LIMIT:
        raise ValueError("Missing or oversized worker result")
    return "accepted", json.loads(result.read_bytes())


def rule_label(item):
    return f"{item['rule']['path']}:{item['line']}"


def worker_results(plan, directory):
    outcomes = []
    prompts = {}
    for item in plan["work"]:
        slot = item["slot"]
        result = None
        try:
            status, response = worker_response(directory, "check", slot)
            if status == "accepted":
                result = audit.assess(plan["snapshot"], item["rule"], response)
                if plan["publish"] and result["status"] == "finding":
                    prompts[slot] = audit.fix_prompt(result)
        except ValueError:
            status = "failed"
            audit.summary(f"`{rule_label(item)}`: invalid audit judgment.")
        audit.summary(f"`{rule_label(item)}`: `{result['status'] if result else status}`."
                      + (f"\n\n<pre>{html.escape(result['reason'])}</pre>" if result else ""))
        outcomes.append({"status": status, "result": result})
    return outcomes, prompts


def validate_fixes(plan, outcomes, directory):
    prompts = {}
    if not plan["publish"]:
        return prompts
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        result = outcome["result"]
        if result is None or result["status"] != "finding":
            continue
        slot = item["slot"]
        try:
            status, response = worker_response(directory, "fix", slot)
            if status == "accepted":
                with tempfile.TemporaryDirectory(prefix="instruction-audit-validation-",
                                                 dir=os.environ["RUNNER_TEMP"]) as folder:
                    fixed, diff = audit.validate_fix(result, response, Path(folder))
                if diff is not None:
                    outcome["result"] = fixed
                    outcome["diff"] = diff
                    prompts[slot] = audit.review_prompt(diff, fixed["rule"])
            else:
                outcome.update(status=status, result=None)
                audit.summary(f"`{rule_label(item)}`: fixer {status}.")
        except audit.GitHubAPIError:
            raise
        except audit.UnsupportedPatch as error:
            audit.summary(f"`{rule_label(item)}`: proposed patch not published: {error}.")
        except ValueError:
            audit.summary(f"`{rule_label(item)}`: invalid proposed fix.")
    return prompts


def collect_reviews(plan, outcomes, directory):
    for item, outcome in zip(plan["work"], outcomes, strict=True):
        result = outcome["result"]
        if result is None or result["fix"] is None:
            continue
        try:
            status, response = worker_response(directory, "review", item["slot"])
            if status == "accepted":
                reviewed = audit.attach_evaluation(result, response)
                audit.pull_request_body(reviewed)
                audit.summary(f"Independent evaluation:\n\n<pre>{html.escape(reviewed['evaluation'])}</pre>")
                outcome["result"] = reviewed
                continue
        except ValueError:
            status = "failed"
        outcome.update(status=status, result=None)
        outcome.pop("diff", None)
        audit.summary(f"`{rule_label(item)}`: independent evaluation {status}; no PR opened for this rule.")


def publish_once(result, branch):
    repo = result["repo"]
    query = urlencode({"state": "all", "head": f"{repo.split('/')[0]}:{branch}"})
    prs = audit.api(repo, f"/pulls?{query}", token=os.environ["PR_TOKEN"])
    if prs:
        if len(prs) != 1 or prs[0]["head"]["ref"] != branch or prs[0]["head"]["repo"]["full_name"].lower() != repo:
            raise ValueError("Could not verify the previously published audit PR")
        audit.summary(f"Previously opened PR: https://github.com/{repo}/pull/{int(prs[0]['number'])}")
        return
    head = audit.create_branch(result, branch)
    audit.publish(result, branch, followup_commit=head)


def write_tasks(directory, prompts):
    directory.mkdir()
    for slot, prompt in prompts.items():
        (directory / f"{slot}.txt").write_text(prompt, encoding="utf-8")
    audit.output("work", str(bool(prompts)).lower())


def write_batch(path, plan, outcomes):
    data = json.dumps({"plan": plan, "outcomes": outcomes}, ensure_ascii=False).encode()
    if len(data) > MAX_BATCH_BYTES:
        raise ValueError("Batch artifact exceeds the size limit")
    path.write_bytes(data)
    audit.output("digest", hashlib.sha256(data).hexdigest())


def load_batch(path):
    if path.is_symlink() or path.stat().st_size > MAX_BATCH_BYTES:
        raise ValueError("Invalid batch artifact")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != os.environ["RESULT_DIGEST"]:
        raise ValueError("Batch artifact digest mismatch")
    batch = json.loads(data)
    if batch["plan"]["repo"] != audit.target():
        raise ValueError("Audit plan is for a different repository")
    for outcome in batch["outcomes"]:
        if outcome["result"] is not None:
            audit.validate_result(outcome["result"])
    return batch["plan"], batch["outcomes"]


def main(command):
    if command == "assess":
        plan = json.loads(PLAN.read_bytes())
        outcomes, prompts = worker_results(plan, WORKERS)
        write_tasks(Path("fix-prompts"), prompts)
        write_batch(FINDINGS, plan, outcomes)
    elif command == "validate":
        plan, outcomes = load_batch(FINDINGS)
        prompts = validate_fixes(plan, outcomes, WORKERS)
        write_tasks(Path("review-prompts"), prompts)
        write_batch(FIXES, plan, outcomes)
    elif command == "evaluate":
        plan, outcomes = load_batch(FIXES)
        collect_reviews(plan, outcomes, WORKERS)
        write_batch(RESULTS, plan, outcomes)
        audit.output("fix", str(any((outcome["result"] or {}).get("evaluation") for outcome in outcomes)).lower())
    else:
        raise ValueError("Unknown audit phase")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except audit.GitHubAPIError as error:
        raise SystemExit(str(error)) from None
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error) if type(error) is ValueError else "Malformed audit or GitHub response") from None
