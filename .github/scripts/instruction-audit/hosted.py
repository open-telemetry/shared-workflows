import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlencode

import audit


CENTRAL = "open-telemetry/shared-workflows"
BOT = "opentelemetrybot"
CONFIG = Path(__file__).with_name("repositories.json")
STATE_VERSION = 7
MAX_WORKERS = 10
DEFAULT_SETTINGS = {"publish_audit_fixes": False, "max_open_audit_prs": 5, "max_audit_workers": 5}
TICKET = re.compile(r"[0-9a-f]{32}")
RUN = re.compile(r"[1-9][0-9]{0,19}")
RULE_ID = re.compile(r"[0-9a-f]{64}")
FIX_BRANCH = re.compile(re.escape(audit.FIX_PREFIX) + r"[0-9a-f]{32}")
STATE_LIMIT = audit.LIMIT * 2


class CapacityReached(ValueError):
    pass


class PublicationUnconfirmed(ValueError):
    pass


def enrollment(path=CONFIG):
    repositories = json.loads(path.read_text(encoding="utf-8"))["repositories"]
    if type(repositories) is not dict:
        raise ValueError("Invalid instruction audit enrollment")
    configs = {}
    for repository, entry in repositories.items():
        audit.text(repository, 100, audit.NAME)
        if type(entry) is not dict or entry.keys() - DEFAULT_SETTINGS.keys():
            raise ValueError("Invalid instruction audit enrollment")
        config = DEFAULT_SETTINGS | entry
        if (type(config["publish_audit_fixes"]) is not bool
                or type(config["max_open_audit_prs"]) is not int or config["max_open_audit_prs"] < 1
                or type(config["max_audit_workers"]) is not int or not 1 <= config["max_audit_workers"] <= MAX_WORKERS):
            raise ValueError("Invalid instruction audit enrollment")
        configs[repository] = config
    return configs


def settings(name, path=CONFIG):
    audit.text(name, 100, audit.NAME)
    configs = enrollment(path)
    if name not in configs:
        raise ValueError("Repository is not enrolled in instruction audits")
    return configs[name]


def target():
    if os.environ["GITHUB_REPOSITORY"].lower() != CENTRAL:
        raise ValueError("Run central audits only from shared-workflows")
    name = os.environ["TARGET_REPOSITORY"]
    settings(name)
    return "open-telemetry/" + name


def state_branch(repo):
    return audit.STATE + "-" + repo.split("/")[1]


def read_state(repo, *, token=None):
    branch = state_branch(repo)
    ref = audit.api(CENTRAL, "/git/ref/heads/" + branch, missing=True, token=token)
    if ref is None:
        return None, {}
    head = audit.text(ref["object"]["sha"], 40, audit.SHA)
    data = audit.api(CENTRAL, "/contents/cursor.json?ref=" + head, token=token)
    if data["type"] != "file" or data["encoding"] != "base64" or data["size"] > STATE_LIMIT:
        raise ValueError("Invalid central audit state")
    state = json.loads(base64.b64decode("".join(data["content"].split()), validate=True))
    validate_state(state)
    return head, state


def validate_rule_id(value):
    audit.text(value, 64, RULE_ID)


def validate_worker_snapshot(snapshot):
    audit.fields(snapshot, "base", "sha", "tree")
    audit.text(snapshot["base"], 180, audit.REF)
    for field in ("sha", "tree"):
        audit.text(snapshot[field], 40, audit.SHA)


def worker_publication(worker):
    return dict(base=worker["snapshot"]["base"], branch=worker["branch"])


def validate_state(state):
    if state == {}:
        return
    if isinstance(state, dict) and "version" not in state:
        audit.fields(state, "anchor", "sha", "offset")
        if state["anchor"] is not None:
            audit.validate_rule(state["anchor"])
        audit.optional_sha(state["sha"])
        if (type(state["offset"]) is not int or not 0 <= state["offset"] <= 999999
                or (state["sha"] is None and state["offset"] != 0)):
            raise ValueError("Invalid legacy audit offset")
        return
    audit.fields(state, "version", "rules", "workers", "outcomes", "recovery", "publish")
    rules, workers, outcomes, recovery = (state[key] for key in ("rules", "workers", "outcomes", "recovery"))
    if (type(state["version"]) is not int or state["version"] != STATE_VERSION
            or type(state["publish"]) is not bool
            or type(rules) is not list
            or type(workers) is not dict or len(workers) > MAX_WORKERS
            or type(outcomes) is not dict or type(recovery) is not dict):
        raise ValueError("Invalid rolling audit state")
    for rule in rules:
        validate_rule_id(rule)
    if len(set(rules)) != len(rules):
        raise ValueError("Duplicate rule in current audit inventory")
    for key, status in outcomes.items():
        validate_rule_id(key)
        if status not in ("retry", "done", "unresolved", "blocked", "blocked_retry"):
            raise ValueError("Invalid audit rule outcome")
    for key, publication in recovery.items():
        validate_rule_id(key)
        audit.fields(publication, "base", "branch")
        audit.text(publication["base"], 180, audit.REF)
        audit.text(publication["branch"], 100, FIX_BRANCH)
    if any(status in ("blocked", "blocked_retry") and key not in recovery for key, status in outcomes.items()):
        raise ValueError("Blocked rule is missing its publication recovery")
    claimed, runs = set(), set()
    for ticket, worker in workers.items():
        audit.text(ticket, 32, TICKET)
        audit.fields(worker, "run", "rule", "issued", "snapshot", "branch")
        if type(worker["issued"]) is not int or worker["issued"] <= 0:
            raise ValueError("Invalid audit reservation time")
        run, rule = worker["run"], worker["rule"]
        if run is None and rule is None and worker["snapshot"] is None and worker["branch"] is None:
            continue
        audit.text(run, 20, RUN)
        validate_rule_id(rule)
        validate_worker_snapshot(worker["snapshot"])
        audit.text(worker["branch"], 100, FIX_BRANCH)
        if rule in claimed or run in runs or outcomes.get(rule) not in (None, "retry"):
            raise ValueError("Invalid active audit claim")
        if rule in recovery and (not state["publish"] or recovery[rule] != worker_publication(worker)):
            raise ValueError("Pending publication does not match the active audit claim")
        claimed.add(rule)
        runs.add(run)
    if any(outcomes.get(key) not in ("blocked", "blocked_retry") for key in recovery.keys() - claimed):
        raise ValueError("Publication recovery requires a pending claim or a blocked rule")


def write_state(repo, expected, state, *, token=None):
    validate_state(state)
    data = json.dumps(state, ensure_ascii=False, separators=(",", ":")) + "\n"
    if len(data.encode()) > STATE_LIMIT:
        raise ValueError("Audit state exceeds its size limit")
    branch = state_branch(repo)
    current, _ = read_state(repo, token=token)
    if current != expected:
        raise ValueError("Central audit state changed during this run")
    tree = audit.api(CENTRAL, "/git/trees", method="POST", token=token, body={"tree": [{
        "path": "cursor.json", "mode": "100644", "type": "blob",
        "content": data,
    }]})
    commit = audit.api(CENTRAL, "/git/commits", method="POST", token=token, body={
        "message": "Save instruction audit for " + repo,
        "tree": audit.text(tree["sha"], 40, audit.SHA), "parents": [expected] if expected else [],
    })
    sha = audit.text(commit["sha"], 40, audit.SHA)
    if expected:
        audit.api(CENTRAL, "/git/refs/heads/" + branch, method="PATCH", token=token,
                  body={"sha": sha, "force": False})
    else:
        audit.api(CENTRAL, "/git/refs", method="POST", token=token,
                  body={"ref": "refs/heads/" + branch, "sha": sha})
    return sha


def fix_branch(result):
    key = json.dumps([result["sha"], result["rule"], result["first_line"], result["last_line"]],
                     sort_keys=True).encode()
    return audit.FIX_PREFIX + hashlib.sha256(key).hexdigest()[:32]


def pulls(repo, *, token=None, **params):
    query = "/pulls?" + urlencode({**params, "per_page": 100})
    for page in range(1, 21):
        items = audit.api(repo, query + f"&page={page}", token=token)
        yield from items
        if len(items) < 100:
            return
    raise ValueError("Could not inspect every audit PR")


def pr_slots(repo, maximum, *, token=None):
    count = sum(
        1 for pr in pulls(repo, state="open", token=token)
        if pr["head"]["ref"].startswith(audit.FIX_PREFIX)
        and (pr["head"].get("repo") or {}).get("full_name", "").lower() in {
            repo, f"{BOT}/{repo.split('/')[1]}"
        }
    )
    return max(0, maximum - count)


def check_cap(repo, maximum):
    if not pr_slots(repo, maximum):
        raise CapacityReached(f"Open audit PR limit reached ({maximum}). No PR opened.")


def ensure_fork(repo):
    # Reuse the instruction generator's identity and fork-parent checks.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "copilot-review-instructions"))
    from github_data import GitHub
    from publish_instructions import push_fork

    push_fork(repo, GitHub(max_rate_wait=10, max_requests=30))
    return f"{BOT}/{repo.split('/')[1]}"


def create_fix_commits(fork, result):
    def tree(base_tree, changes):
        if not changes:
            return base_tree
        response = audit.api(fork, "/git/trees", method="POST",
                             body={"base_tree": base_tree, "tree": changes})
        return audit.text(response["sha"], 40, audit.SHA)

    def commit(parent, tree_sha, message):
        response = audit.api(fork, "/git/commits", method="POST",
                             body={"message": message, "tree": tree_sha, "parents": [parent]})
        return audit.text(response["sha"], 40, audit.SHA)

    base = result["tree"]
    original = tree(base, result["fix"])
    review = result.get("followup")
    if review and original != review["original_tree"]:
        raise ValueError("Fork tree does not match the validated fixer tree")
    head = commit(result["sha"], original, audit.fix_commit_message(result))
    if not review:
        return head, None
    if "sol" in review:
        proposal = review["sol"]
        proposed = tree(base, proposal["changes"])
        if proposed != proposal["tree"]:
            raise ValueError("Fork tree does not match Sol's proposal")
        head = commit(head, proposed, "Record Sol's last instruction audit proposal")
    final = review["final"]
    selected = tree(base, final["changes"])
    if selected != final["tree"]:
        raise ValueError("Fork tree does not match the reviewed selection")
    if "sol" in review or selected != original:
        head = commit(head, selected, "Apply the independent instruction audit review")
        return head, head
    return head, None


def request_copilot_review(repo, url, commit):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "copilot-review-instructions"))
    from github_data import GitHub
    from publish_instructions import request_review

    request_review(GitHub(max_rate_wait=10, max_requests=30), repo, int(url.rsplit("/", 1)[1]), commit)


def publication_marker(branch):
    return f"<!-- shared-workflows:instruction-audit {branch}"


def existing_publication(repo, fork, branch, base, *, token=None):
    existing = list(pulls(repo, token=token, state="all", head=f"{BOT}:{branch}"))
    if not existing:
        return None
    if len(existing) != 1:
        raise PublicationUnconfirmed("Multiple PRs match the pending audit publication")
    pull = existing[0]
    ref = audit.api(fork, "/git/ref/heads/" + branch, missing=True, token=token)
    ownership = re.search(re.escape(publication_marker(branch)) + r" ([0-9a-f]{40}) -->", pull.get("body") or "")
    if (pull["user"]["login"].lower() != BOT or not ownership or ownership[1] != pull["head"]["sha"]
            or (pull["head"].get("repo") or {}).get("full_name", "").lower() != fork
            or pull["base"]["ref"] != base
            or (ref and ref["object"]["sha"] != pull["head"]["sha"])):
        raise PublicationUnconfirmed("Existing audit PR is unmanaged or changed")
    return pull["html_url"]


def reconcile_publication(repo, publication):
    fork = f"{BOT}/{repo.split('/')[1]}"
    branch = publication["branch"]
    url = existing_publication(repo, fork, branch, publication["base"], token="")
    if url is None and audit.api(fork, "/git/ref/heads/" + branch, missing=True, token="") is not None:
        raise PublicationUnconfirmed("Unconfirmed audit branch exists; inspect the bot fork before retrying")
    return url


def publish(repo, result, *, before_publish):
    config = settings(repo.split("/")[1])
    if not config["publish_audit_fixes"] or result["fix"] is None:
        raise ValueError("This audit has no authorized publishable fix")
    fork = ensure_fork(repo)
    branch = fix_branch(result)
    url = existing_publication(repo, fork, branch, result["base"])
    if url is not None:
        audit.summary("Audit PR already published: " + url)
        audit.output("handled", "true")
        return
    check_cap(repo, config["max_open_audit_prs"])
    meta = audit.api(repo)
    if (meta["visibility"] != "public" or meta["archived"] or meta["disabled"]
            or meta["default_branch"] != result["base"]):
        raise ValueError("Target repository is no longer an active public audit target")
    # Fork Git objects are shared with their parent, including the pinned base tree.
    ref = audit.api(fork, "/git/ref/heads/" + branch, missing=True)
    if ref is not None:
        raise PublicationUnconfirmed("Unconfirmed audit branch exists; inspect the bot fork before retrying")
    commit_sha, followup = create_fix_commits(fork, result)
    body = audit.pull_request_body(result, followup_commit=followup)
    body += f"\n\n{publication_marker(branch)} {commit_sha} -->"
    if len(body) > 65_536:
        raise ValueError("The audit description and ownership marker exceed GitHub's PR limit")
    before_publish()
    # Check before publishing the audit ref so a cap failure cannot strand the branch.
    check_cap(repo, config["max_open_audit_prs"])
    audit.api(fork, "/git/refs", method="POST", body={
        "ref": "refs/heads/" + branch, "sha": commit_sha,
    })
    pull = audit.api(repo, "/pulls", method="POST", body={
        "title": f"Instruction audit: {result['title']}",
        "body": body, "base": result["base"],
        "head": f"{BOT}:{branch}", "draft": True, "maintainer_can_modify": False,
    })
    if pull["draft"] is not True:
        raise ValueError("GitHub did not confirm a draft audit PR")
    request_copilot_review(repo, pull["html_url"], commit_sha)
    audit.output("handled", "true")
    audit.summary("Audit PR: " + pull["html_url"])
