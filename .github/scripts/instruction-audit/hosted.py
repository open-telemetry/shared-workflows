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
STATE_VERSION = 2
MAX_WORKERS = 10
DEFAULT_SETTINGS = {"publish_audit_fixes": False, "max_open_audit_prs": 5, "max_audit_workers": 5}
TICKET = re.compile(r"[0-9a-f]{32}")
RUN = re.compile(r"[1-9][0-9]{0,19}")
STATE_LIMIT = audit.LIMIT * 2


class CapacityReached(ValueError):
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


def read_state(repo):
    branch = state_branch(repo)
    ref = audit.api(CENTRAL, "/git/ref/heads/" + branch, missing=True)
    if ref is None:
        return None, {"anchor": None, "sha": None, "offset": 0}
    head = audit.text(ref["object"]["sha"], 40, audit.SHA)
    data = audit.api(CENTRAL, "/contents/cursor.json?ref=" + head)
    if data["type"] != "file" or data["encoding"] != "base64" or data["size"] > STATE_LIMIT:
        raise ValueError("Invalid central audit state")
    state = json.loads(base64.b64decode("".join(data["content"].split()), validate=True))
    validate_state(state)
    return head, state


def validate_state(state):
    rolling = isinstance(state, dict) and "version" in state
    legacy = ("anchor", "sha", "offset")
    audit.fields(state, *legacy, *(("version", "base", "count", "workers", "outcomes", "unresolved", "publish")
                                  if rolling else ()))
    if state["anchor"] is not None:
        audit.validate_anchor(state["anchor"])
    audit.optional_sha(state["sha"])
    if (type(state["offset"]) is not int or not 0 <= state["offset"] <= 999999
            or (state["sha"] is None and state["offset"] != 0)):
        raise ValueError("Invalid central audit offset")
    if not rolling:
        return
    count, workers, outcomes = (state[key] for key in ("count", "workers", "outcomes"))
    if (type(state["version"]) is not int or state["version"] != STATE_VERSION or state["sha"] is None
            or type(count) is not int or not state["offset"] <= count <= 999999
            or type(state["unresolved"]) is not int or not 0 <= state["unresolved"] <= state["offset"]
            or type(state["publish"]) is not bool
            or type(workers) is not dict or len(workers) > MAX_WORKERS
            or type(outcomes) is not dict):
        raise ValueError("Invalid rolling audit state")
    audit.text(state["base"], 180, audit.REF)
    for ordinal, status in outcomes.items():
        if (not re.fullmatch(r"0|[1-9][0-9]{0,5}", ordinal)
                or not state["offset"] <= int(ordinal) < count
                or status not in ("retry", "done", "unresolved", "blocked", "blocked_retry")):
            raise ValueError("Invalid audit rule outcome")
    claimed, runs = set(), set()
    for ticket, worker in workers.items():
        audit.text(ticket, 32, TICKET)
        audit.fields(worker, "run", "ordinal", "issued")
        if type(worker["issued"]) is not int or worker["issued"] <= 0:
            raise ValueError("Invalid audit reservation time")
        run, ordinal = worker["run"], worker["ordinal"]
        if run is None and ordinal is None:
            continue
        audit.text(run, 20, RUN)
        if (type(ordinal) is not int or not state["offset"] <= ordinal < count
                or ordinal in claimed or run in runs or outcomes.get(str(ordinal)) not in (None, "retry")):
            raise ValueError("Invalid active audit claim")
        claimed.add(ordinal)
        runs.add(run)


def write_state(repo, expected, state):
    validate_state(state)
    data = json.dumps(state, ensure_ascii=False, separators=(",", ":")) + "\n"
    if len(data.encode()) > STATE_LIMIT:
        raise ValueError("Audit state exceeds its size limit")
    branch = state_branch(repo)
    current, _ = read_state(repo)
    if current != expected:
        raise ValueError("Central audit state changed during this run")
    tree = audit.api(CENTRAL, "/git/trees", method="POST", body={"tree": [{
        "path": "cursor.json", "mode": "100644", "type": "blob",
        "content": data,
    }]})
    commit = audit.api(CENTRAL, "/git/commits", method="POST", body={
        "message": "Save instruction audit for " + repo,
        "tree": audit.text(tree["sha"], 40, audit.SHA), "parents": [expected] if expected else [],
    })
    sha = audit.text(commit["sha"], 40, audit.SHA)
    if expected:
        audit.api(CENTRAL, "/git/refs/heads/" + branch, method="PATCH", body={"sha": sha, "force": False})
    else:
        audit.api(CENTRAL, "/git/refs", method="POST", body={"ref": "refs/heads/" + branch, "sha": sha})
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


def publish(repo, result):
    config = settings(repo.split("/")[1])
    if not config["publish_audit_fixes"] or result["fix"] is None:
        raise ValueError("This audit has no authorized publishable fix")
    fork = ensure_fork(repo)
    branch = fix_branch(result)
    marker = f"<!-- shared-workflows:instruction-audit {branch}"
    existing = list(pulls(repo, state="all", head=f"{BOT}:{branch}"))
    if existing:
        if len(existing) != 1:
            raise ValueError("Multiple PRs match the pending audit publication")
        pull = existing[0]
        ref = audit.api(fork, "/git/ref/heads/" + branch, missing=True)
        ownership = re.search(re.escape(marker) + r" ([0-9a-f]{40}) -->", pull.get("body") or "")
        if (pull["user"]["login"].lower() != BOT or not ownership or ownership[1] != pull["head"]["sha"]
                or (pull["head"].get("repo") or {}).get("full_name", "").lower() != fork
                or pull["base"]["ref"] != result["base"]
                or (ref and ref["object"]["sha"] != pull["head"]["sha"])):
            raise ValueError("Existing audit PR is unmanaged or changed")
        audit.summary("Audit PR already published: " + pull["html_url"])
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
        raise ValueError("Unconfirmed audit branch exists; inspect the bot fork before retrying")
    commit_sha, followup = create_fix_commits(fork, result)
    body = audit.pull_request_body(result, followup_commit=followup)
    body += f"\n\n{marker} {commit_sha} -->"
    if len(body) > 65_536:
        raise ValueError("The audit description and ownership marker exceed GitHub's PR limit")
    # Check before publishing the audit ref so a cap failure cannot strand the branch.
    check_cap(repo, config["max_open_audit_prs"])
    audit.api(fork, "/git/refs", method="POST", body={
        "ref": "refs/heads/" + branch, "sha": commit_sha,
    })
    pull = audit.api(repo, "/pulls", method="POST", body={
        "title": f"Instruction audit: {result['title']}",
        "body": body, "base": result["base"],
        "head": f"{BOT}:{branch}", "draft": False, "maintainer_can_modify": False,
    })
    if pull["draft"] is not False:
        raise ValueError("GitHub did not confirm a ready-for-review audit PR")
    audit.output("handled", "true")
    audit.summary("Audit PR: " + pull["html_url"])
