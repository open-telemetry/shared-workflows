import base64
import html
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from rules import FENCE, HEADING, INSTRUCTIONS, ITEM, NON_PROSE


STATE = "otelbot/instruction-audit-state"
FIX_PREFIX = "otelbot/instruction-audit-"
OPEN_AUDIT_PR_LIMIT = 5
JAVA_PILOT_OPEN_AUDIT_PR_LIMIT = 15
NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,99}")
REF = re.compile(r"[A-Za-z0-9_-]+(?:[./][A-Za-z0-9_-]+)*")
SHA = re.compile(r"[0-9a-f]{40}")
RULE_ID = re.compile(r"[0-9a-f]{64}")
WORKER_ID = re.compile(r"[0-9a-f]{32}")
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
STATE_VERSION = 2
MAX_WORKERS = 4
FILE_MODES = ("100644", "100755")
LIMIT = 128 * 1024
RESULT_LIMIT = 4 * 1024 * 1024
PROPOSAL_LIMIT = RESULT_LIMIT // 2
REASON_LIMIT = 4096
TITLE_LIMIT = 100
FOLLOWUP_SUMMARY_LIMIT = 160
RULE_RATIONALE_LIMIT = 1024


class UnsupportedPatch(ValueError):
    pass


class GitHubAPIError(ValueError):
    pass


class CapacityReached(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(repo, path="", *, method="GET", body=None, missing=False, token=None):
    request = Request(f"https://api.github.com/repos/{repo}{path}", method=method, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }, data=None if body is None else json.dumps(body).encode())
    request.add_header("Authorization", "Bearer " + (token if token is not None else os.environ["GH_TOKEN"]))
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as reply:
            return None if reply.status == 204 else json.load(reply)
    except HTTPError as error:
        if missing and error.code == 404:
            return None
        # Do not log upstream response bodies, which may contain model or repository text.
        raise GitHubAPIError(f"GitHub API {method} {repo}{path.split('?')[0]} returned HTTP {error.code}") from None


def target():
    repo = os.environ["GITHUB_REPOSITORY"].lower()
    owner, _, name = repo.partition("/")
    if not NAME.fullmatch(owner) or not NAME.fullmatch(name):
        raise ValueError("Invalid caller repository")
    return repo


def fields(value, *names):
    if type(value) is not dict or set(value) != set(names):
        raise ValueError("Unexpected JSON fields")


def text(value, limit, pattern=None):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit:
        raise ValueError("Missing or oversized text")
    if "\x00" in value or (pattern and not pattern.fullmatch(value)):
        raise ValueError("Invalid text")
    return value


def optional_sha(value):
    return None if value is None else text(value, 40, SHA)


def output(name, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
        file.write(f"{name}={value}\n")


def summary(message):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        file.write(message + "\n")


def state_path(repo):
    return repo.split("/")[1] + ".json"


def state_head(repo):
    ref = api(repo, "/git/ref/heads/" + STATE, missing=True)
    return optional_sha(ref["object"]["sha"]) if ref else None


def validate_anchor(anchor):
    fields(anchor, "path", "text")
    text(anchor["path"], 512, INSTRUCTIONS)
    text(anchor["text"], LIMIT)


def validate_workers(saved):
    workers = saved["workers"]
    if type(saved["publish"]) is not bool or type(saved["paused"]) is not bool:
        raise ValueError("Invalid audit run mode")
    if type(workers) is not dict or len(workers) > (MAX_WORKERS if saved["publish"] else 1):
        raise ValueError("Invalid audit worker reservations")
    keys, runs = set(), set()
    for ticket, worker in workers.items():
        text(ticket, 32, WORKER_ID)
        fields(worker, "run", "key", "issued")
        if type(worker["issued"]) is not int or worker["issued"] <= 0:
            raise ValueError("Invalid audit reservation time")
        run, key = worker["run"], worker["key"]
        if run is None and key is None:
            continue
        text(run, 20, RUN_ID)
        text(key, 64, RULE_ID)
        if run in runs or key in keys or saved["rules"].get(key) in ("done", "unresolved"):
            raise ValueError("Invalid or duplicate audit claim")
        keys.add(key)
        runs.add(run)


def read_state(repo):
    head = state_head(repo)
    if head is None:
        return head, None, None
    data = api(repo, "/contents/" + state_path(repo) + "?ref=" + head, missing=True)
    if data is None:
        return head, None, None
    if data["type"] != "file" or data["encoding"] != "base64" or data["size"] > LIMIT * 4:
        raise ValueError("Invalid audit state file")
    saved = json.loads(base64.b64decode(data["content"]))
    if isinstance(saved, dict) and "version" in saved:
        if type(saved["version"]) is not int or saved["version"] not in (1, STATE_VERSION):
            raise ValueError("Unsupported audit state version")
        extra = ("publish", "paused", "workers") if saved["version"] == STATE_VERSION else ()
        fields(saved, "version", "pass", "anchor", "rules", *extra)
        text(saved["pass"], 40, re.compile(r"initial|[0-9a-f]{40}"))
        if saved["anchor"] is not None:
            validate_anchor(saved["anchor"])
        if not isinstance(saved["rules"], dict) or any(
            not RULE_ID.fullmatch(key) or value not in ("done", "retry", "unresolved")
            for key, value in saved["rules"].items()
        ):
            raise ValueError("Invalid audit rule progress")
        if saved["version"] == STATE_VERSION:
            validate_workers(saved)
    else:
        validate_anchor(saved)
        saved = {"version": 1, "pass": head, "anchor": saved, "rules": {}}
    return head, text(data["sha"], 40, SHA), saved


def git(root, *args, index=None, data=None, http_token=None):
    env = {key: value for key, value in os.environ.items()
           if key not in {"GH_TOKEN", "PR_TOKEN", "COPILOT_GITHUB_TOKEN", "GIT_CURL_VERBOSE"}
           and not key.startswith(("GIT_CONFIG", "GIT_TRACE"))}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if http_token is not None:
        auth = base64.b64encode(f"x-access-token:{http_token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}")
    return subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.symlinks=false", *args],
        cwd=root, env={**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                      "GIT_LFS_SKIP_SMUDGE": "1", "GIT_TERMINAL_PROMPT": "0"},
        check=True, input=data, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if data is not None else None,
        timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def snapshot(repo, checkout, pinned=None):
    meta = api(repo)
    if meta["full_name"].lower() != repo:
        raise ValueError("Repository metadata does not match the caller")
    base = text(meta["default_branch"], 180, REF)
    git(checkout, "init", "--quiet", "--template=")
    git(checkout, "-c", "http.followRedirects=false", "fetch", "--quiet", "--depth=1", "--no-tags",
        f"https://github.com/{repo}.git", optional_sha(pinned) or f"refs/heads/{base}",
        http_token=os.environ["GH_TOKEN"])
    sha, tree = git(checkout, "show", "-s", "--format=%H %T", "FETCH_HEAD").decode().split()
    if pinned and sha != pinned:
        raise ValueError("Fetched commit does not match the audit snapshot")
    git(checkout, "checkout", "--quiet", "--detach", sha)
    entries = {}
    for record in git(checkout, "ls-tree", "-rz", sha).split(b"\0"):
        if record:
            metadata, name = record.split(b"\t", 1)
            mode, kind, oid = metadata.decode().split()
            if kind == "blob" and mode in FILE_MODES:
                entries[name.decode(errors="surrogateescape")] = (mode, oid)
    return base, sha, tree, entries


def read_blob(checkout, oid, limit=LIMIT):
    if int(git(checkout, "cat-file", "-s", oid)) > limit:
        raise ValueError("Snapshot blob exceeds audit size limit")
    return git(checkout, "cat-file", "blob", oid).decode("utf-8")


def validate_changes(changes):
    if not isinstance(changes, list) or not changes:
        raise ValueError("Patch makes no changes")
    paths = set()
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError("Invalid patch tree entry")
        fields(change, "path", "mode", "type", "sha" if "sha" in change else "content")
        path = text(change["path"], REASON_LIMIT)
        if (re.search(r"[\x00-\x1f\x7f\\]", path)
                or any(part.lower() in ("", ".", "..", ".git") for part in path.split("/"))
                or path in paths):
            raise ValueError("Invalid or repeated patch path")
        paths.add(path)
        if change["mode"] not in FILE_MODES or change["type"] != "blob":
            raise ValueError("Patch must change regular files")
        if "sha" in change:
            if change["sha"] is not None:
                raise ValueError("Invalid file deletion")
        elif not isinstance(change["content"], str) or "\x00" in change["content"]:
            raise ValueError("Patch must use UTF-8 text")


def patch_changes(checkout, sha, patch):
    try:
        data = text(patch, PROPOSAL_LIMIT).encode()
    except ValueError:
        raise UnsupportedPatch("Expected a Git patch within the proposal size limit") from None
    with tempfile.TemporaryDirectory(prefix="instruction-audit-index-") as folder:
        index = Path(folder) / "index"
        git(checkout, "read-tree", sha, index=index)
        try:
            git(checkout, "apply", "--cached", "--recount", "--whitespace=nowarn", index=index, data=data)
        except subprocess.CalledProcessError:
            raise UnsupportedPatch("Git could not apply the patch to the audited snapshot") from None
        raw = git(checkout, "diff-index", "--cached", "--raw", "-z", "--no-abbrev", "--no-renames", sha,
                  index=index).split(b"\0")
        diff = git(checkout, "diff-index", "--cached", "-p", "--text", "--no-renames", "--no-color", "--no-ext-diff",
                   "--no-textconv", sha, index=index)
    changes = []
    total = 0
    try:
        for header, name in zip(raw[:-1:2], raw[1:-1:2], strict=True):
            old_mode, new_mode, _, oid, status = header[1:].decode().split()
            if any(mode not in (*FILE_MODES, "000000") for mode in (old_mode, new_mode)):
                raise ValueError("Patch must change regular files")
            change = {"path": name.decode(), "type": "blob", "mode": old_mode if status == "D" else new_mode}
            if status == "D":
                change["sha"] = None
            else:
                change["content"] = read_blob(checkout, oid, limit=PROPOSAL_LIMIT - total)
            total += len(json.dumps(change, ensure_ascii=False).encode()) + 2
            if total > PROPOSAL_LIMIT:
                raise ValueError("Changed files exceed the publication size limit")
            changes.append(change)
        validate_changes(changes)
        if len(diff) > PROPOSAL_LIMIT:
            raise ValueError("Rendered diff exceeds the publication size limit")
        review_diff = diff.decode("utf-8")
    except ValueError:
        raise UnsupportedPatch("Patch must produce publishable UTF-8 file changes within the size limit") from None
    return changes, review_diff


def tree_with_changes(checkout, base_tree, changes):
    with tempfile.TemporaryDirectory(prefix="instruction-audit-index-") as folder:
        index = Path(folder) / "index"
        git(checkout, "read-tree", base_tree, index=index)
        records = []
        for change in changes:
            path = change["path"].encode()
            if "sha" in change:
                records.append(b"0 " + b"0" * 40 + b"\t" + path + b"\0")
            else:
                oid = git(checkout, "hash-object", "-w", "--stdin", data=change["content"].encode()).strip()
                records.append(change["mode"].encode() + b" " + oid + b"\t" + path + b"\0")
        git(checkout, "update-index", "-z", "--index-info", index=index, data=b"".join(records))
        return git(checkout, "write-tree", index=index).decode().strip()


def validate_title(value):
    if (not isinstance(value, str) or not value or value != value.strip() or not value.isprintable()
            or len(value.encode()) > TITLE_LIMIT
            or re.search(r"[@#]|://|\b(?:GH-\d|www\.)", value, flags=re.IGNORECASE)):
        raise ValueError("Expected a short, plain-text PR title without mentions, issue references, or links")


def validate_explanation(value):
    if (not isinstance(value, str) or not value.strip()
            or any(not char.isprintable() and char not in "\r\n\t" for char in value)):
        raise ValueError("Expected a non-empty PR explanation in plain text")


def validate_followup_summary(value, limit=FOLLOWUP_SUMMARY_LIMIT):
    text(value, limit)
    if not value.isprintable() or value != value.strip() or value.endswith((".", "!", "?")):
        raise ValueError("Expected a single-line follow-up phrase without terminal punctuation")


def validate_rule_rationale(value):
    text(value, RULE_RATIONALE_LIMIT)
    if not value.isprintable() or value != value.strip():
        raise ValueError("Expected a single-line rule change rationale")
    return value


def validate_result(result):
    optional_fields = ("followup",) if "followup" in result else ()
    fields(result, "repo", "base", "sha", "tree", "rule", "status", "reason", "fix", "title", "explanation",
           *optional_fields)
    if result["repo"] != target():
        raise ValueError("Result is for a different repository")
    text(result["base"], 180, REF)
    for key in ("sha", "tree"):
        text(result[key], 40, SHA)
    status = result["status"]
    if status not in ("clean", "not_auditable", "finding"):
        raise ValueError("Unknown audit outcome")
    text(result["reason"], REASON_LIMIT)
    validate_anchor(result["rule"])
    if (fix := result["fix"]) is not None:
        if status != "finding":
            raise ValueError("Only a finding can supply a fix")
        validate_changes(fix)
        validate_title(result["title"])
        validate_explanation(result["explanation"])
    elif any(result[key] is not None for key in ("title", "explanation")):
        raise ValueError("Only a fix can supply a PR title or explanation")
    if "followup" in result:
        followup = result["followup"]
        optional = tuple(key for key in ("sol", "rule_rationale") if isinstance(followup, dict) and key in followup)
        fields(followup, "changes", "explanation", "decisions", "drop_fix", "tree", *optional)
        if "rule_rationale" in followup:
            validate_rule_rationale(followup["rule_rationale"])
        text(followup["tree"], 40, SHA)
        if not fix or not isinstance(followup["changes"], list):
            raise ValueError("A follow-up requires a fix")
        if followup["changes"]:
            validate_changes(followup["changes"])
            validate_followup_summary(followup["explanation"], FOLLOWUP_SUMMARY_LIMIT + len(" and removes the rule"))
        elif followup["explanation"] is not None:
            raise ValueError("A follow-up explanation requires changes")
        if type(followup["drop_fix"]) is not bool:
            raise ValueError("The original fix decision must be a boolean")
        if followup["drop_fix"] and (not followup["changes"] or any(
            not INSTRUCTIONS.fullmatch(change["path"]) for change in followup["changes"]
        )):
            raise ValueError("Only instruction changes may be published after discarding the fix")
        decisions = followup["decisions"]
        details = ("reason",) if isinstance(decisions, dict) and "reason" in decisions else ()
        fields(decisions, "suggestions", *details)
        if decisions["suggestions"] not in ("agreement", "opus"):
            raise ValueError("Invalid negotiation decision")
        if details:
            reason = text(decisions["reason"], 512)
            if decisions["suggestions"] != "opus" or not reason.isprintable() or reason != reason.strip():
                raise ValueError("Invalid Opus tie-break reason")
        if ("sol" in followup) != (decisions["suggestions"] == "opus"):
            raise ValueError("An Opus tie-break requires Sol's last proposal")
        if "sol" in followup:
            sol = followup["sol"]
            fields(sol, "changes", "tree")
            text(sol["tree"], 40, SHA)
            if sol["changes"] != []:
                validate_changes(sol["changes"])
    return result


def audit_prompt(rule, document):
    return f"""
Audit only the selected rule across its full applicable scope. Honor its applyTo,
conditions, and exceptions. Use the full document as context. Do not apply
guidance for new or changed code retroactively.

Instruction selection, encoded as data:
{json.dumps(dict(path=rule.path, first_line=rule.first_line, last_line=rule.last_line,
                 selected_rule=rule.text, full_document=document), ensure_ascii=False)}

Return only JSON with exactly "status" ("clean", "finding", or "not_auditable")
and "reason" (at most {REASON_LIMIT} UTF-8 bytes). Use "not_auditable" if the rule
cannot be assessed on this snapshot. Say what you checked and what you couldn't
cover. For each verified violation, cite the file and explain what should change.
"""


def fix_prompt(result):
    return f"""
Fix only the verified finding. Leave the selected rule's
instruction file unchanged. Follow the repo's development
guidance, format the changes, and run focused checks.

{json.dumps(dict(rule=result["rule"], finding=result["reason"]), ensure_ascii=False)}

Return only JSON with exactly these keys:
- "reason": commands, results, and blockers ({REASON_LIMIT} UTF-8
  bytes max).
- "patch": final Git unified diff against the audited
  snapshot, with a trailing newline and no fences.
- "title": one line of plain text ({TITLE_LIMIT} UTF-8 bytes max),
  with no mentions, issue references, or links.
- "explanation": briefly say what the audit found and what the fix changes.
  Leave the instruction wording and whether it changes to the review.

If you can't propose a fix, explain why in "reason" and
set the other three fields to null.
"""


def assess(snapshot_info, rule, judgment):
    fields(judgment, "status", "reason")
    if judgment["status"] not in ("clean", "not_auditable", "finding"):
        raise ValueError("Invalid Copilot judgment")
    return validate_result(dict(snapshot_info, rule=rule, status=judgment["status"],
                                reason=text(judgment["reason"], REASON_LIMIT), fix=None, title=None,
                                explanation=None))


def validate_fix(result, proposal_result, checkout):
    fields(proposal_result, "reason", "patch", "title", "explanation")
    reason = text(proposal_result["reason"], REASON_LIMIT)
    if result["status"] != "finding":
        raise ValueError("Only a finding can supply a patch")
    proposal, title, explanation = (proposal_result[key] for key in ("patch", "title", "explanation"))
    if proposal is None and (title is not None or explanation is not None):
        raise ValueError("Only a patch can supply a PR title or explanation")
    summary(f"Fix validation:\n\n<pre>{html.escape(reason)}</pre>")
    if proposal is None:
        return result, None
    validate_title(title)
    validate_explanation(explanation)
    _, sha, tree, _ = snapshot(result["repo"], checkout, result["sha"])
    if tree != result["tree"]:
        raise ValueError("Validation snapshot does not match the audit plan")
    fix, diff = patch_changes(checkout, sha, proposal)
    if any(change["path"] == result["rule"]["path"] for change in fix):
        raise UnsupportedPatch("Changes to the selected instruction file belong in the evaluated follow-up")
    return validate_result(result | dict(fix=fix, title=title, explanation=explanation)), diff


def fix_commit_message(result):
    title = "Fix instruction audit finding"
    if len(result["fix"]) == 1:
        path = result["fix"][0]["path"]
        if len(path) <= 200 and not re.search(r"[@#]|\bGH-\d", path, flags=re.IGNORECASE):
            return f"{title} in {path}"
    return title


def pr_slots(repo, *, limit=None):
    if limit is None:
        limit = (JAVA_PILOT_OPEN_AUDIT_PR_LIMIT if repo == "open-telemetry/opentelemetry-java-instrumentation"
                 else OPEN_AUDIT_PR_LIMIT)
    query = "/pulls?" + urlencode({"state": "open", "per_page": 100})
    open_audit_prs = 0
    for page in range(1, 21):
        prs = api(repo, query + f"&page={page}", token=os.environ["PR_TOKEN"])
        for pr in prs:
            head = pr["head"]
            if (head.get("repo") or {}).get("full_name", "").lower() == repo and head["ref"].startswith(FIX_PREFIX):
                open_audit_prs += 1
                if open_audit_prs == limit:
                    return 0
        if len(prs) < 100:
            break
    else:
        raise ValueError("Could not check every open PR against the audit PR limit")
    return limit - open_audit_prs


def create_branch(result, branch):
    repo = result["repo"]
    if not pr_slots(repo):
        raise CapacityReached("Open audit PR limit reached. No PR opened.")
    followup = result.get("followup")

    def reviewed_tree(base, revision):
        tree = base
        if revision["changes"]:
            response = api(repo, "/git/trees", method="POST",
                           body={"base_tree": base, "tree": revision["changes"]})
            tree = text(response["sha"], 40, SHA)
        if tree != revision["tree"]:
            raise ValueError("GitHub tree does not match the reviewed tree")
        return tree

    def commit_tree(tree, parent, message):
        commit = api(repo, "/git/commits", method="POST",
                     body={"message": message, "tree": tree, "parents": [parent]})
        return text(commit["sha"], 40, SHA)

    tree = api(repo, "/git/trees", method="POST", body={
        "base_tree": result["tree"],
        "tree": result["fix"],
    })
    tree_sha = text(tree["sha"], 40, SHA)
    if followup:
        rule_only = followup["drop_fix"]
        final_tree = reviewed_tree(result["tree"] if rule_only else tree_sha, followup)
        sol = followup.get("sol")
        if sol is not None:
            sol_tree = reviewed_tree(result["tree"], sol)
    head = commit_tree(tree_sha, result["sha"], fix_commit_message(result))
    if followup:
        if sol is not None:
            head = commit_tree(sol_tree, head, "Apply Sol's final instruction audit proposal")
            head = commit_tree(final_tree, head, "Apply Opus's instruction audit tie-break decision")
        elif followup["changes"]:
            head = commit_tree(final_tree, head, "Replace audit fix with instruction changes" if rule_only
                               else "Apply instruction audit evaluation follow-up")
        if sol is not None or followup["changes"]:
            pull_request_body(result, followup_commit=head)
    api(repo, "/git/refs", method="POST", body={"ref": "refs/heads/" + branch, "sha": head})
    return head


def inline_markdown(value, *, table_cell=False):
    # Render inline code, but keep model-supplied links, mentions, and other markup inert.
    escapes = {ord(char): f"&#{ord(char)};" for char in r"\`*_{}[]()<>#+!~|@$&:-="}
    # GitHub links issue references and mentions even after decoding HTML entities.
    escapes.update({ord("#"): "&#35;&#8203;", ord("@"): "&#64;&#8203;"})

    def prose(part):
        if table_cell:
            parts = re.split(r"(\\+\|)", part)
            part = "".join(piece if i % 2 else piece.translate(escapes) for i, piece in enumerate(parts))
        else:
            part = part.translate(escapes)
        part = re.sub(r"\bwww\.", lambda m: m[0][:-1] + "&#46;", part, flags=re.IGNORECASE)
        return re.sub(r"\b(GH&#45;)(?=\d)", r"\1&#8203;", part, flags=re.IGNORECASE)

    parts = re.split(r"((?<!`)`[^`\r\n]+`(?!`))", value)
    return "".join(part if i % 2 else prose(part) for i, part in enumerate(parts))


def explanation_markdown(explanation):
    paragraphs = re.split(r"\n[ \t]*\n", explanation.replace("\r\n", "\n").replace("\r", "\n"))
    return "\n\n".join(inline_markdown(" ".join(paragraph.split())) for paragraph in paragraphs if paragraph.strip())


def table_cells(line):
    if line.startswith("    ") or line.lstrip(" ").startswith("\t"):
        return []
    cells = re.split(r"(?<!\\)\|", line.strip(" \t"))
    if len(cells) < 2:
        return []
    start = int(not cells[0])
    end = len(cells) - int(not cells[-1])
    return [cell.strip(" \t") for cell in cells[start:end]]


def rule_table(lines, start):
    if start + 1 >= len(lines) or not (header := table_cells(lines[start])):
        return []
    delimiter = table_cells(lines[start + 1])
    if len(header) != len(delimiter) or not all(re.fullmatch(r":?-+:?", cell) for cell in delimiter):
        return []

    def row(cells):
        return "| " + " | ".join(cells) + " |"

    def content_row(cells):
        return row(inline_markdown(cell, table_cell=True) for cell in cells)

    rows = [content_row(header), row(delimiter)]
    for i in range(start + 2, len(lines)):
        if not (cells := table_cells(lines[i])):
            break
        rows.append(content_row(cells))
    return rows


def rule_quote(rule):
    lines = rule.splitlines()
    if lines and (item := ITEM.match(lines[0])):
        # A selected list item is quoted as a standalone rule.
        lines[0] = lines[0][item.end():]
        indent = " " * item.end()
        lines[1:] = [line.removeprefix(indent) for line in lines[1:]]
    quoted = []

    def quote_line(line):
        return f"> {line}" if line else ">"

    def is_prose(line):
        return (line.strip() and not (NON_PROSE.match(line) or ITEM.match(line)
                                     or HEADING.match(line) or FENCE.match(line)))

    i = 0
    while i < len(lines):
        line = lines[i]
        if fence := re.fullmatch(r" {0,3}(`{3,}|~{3,})[ \t]*[A-Za-z0-9_+-]*[ \t]*", line):
            marker = fence[1]
            close = re.compile(r" {0,3}" + marker[0] + r"{" + str(len(marker)) + r",}[ \t]*")
            end = i + 1
            while end < len(lines) and not close.fullmatch(lines[end]):
                end += 1
            if end < len(lines):
                code = lines[i + 1:end]
                # The output fence must not close on any line of the quoted code.
                longest = max((len(run) for part in code for run in re.findall(marker[0] + "+", part)), default=0)
                delimiter = marker[0] * max(len(marker), longest + 1)
                quoted.append(quote_line(line.replace(marker, delimiter, 1)))
                quoted.extend(quote_line(part) for part in code)
                quoted.append(quote_line(delimiter))
                i = end + 1
                continue
            quoted.extend(quote_line(inline_markdown(line)) for line in lines[i:])
            break
        if table := rule_table(lines, i):
            quoted.extend(quote_line(row) for row in table)
            i += len(table)
            continue
        i += 1
        if not line.strip():
            quoted.append(quote_line(""))
            continue
        content = line.lstrip(" \t")
        indent = line[:len(line) - len(content)]
        if is_prose(line):
            paragraph = [content]
            while i < len(lines) and not paragraph[-1].endswith("  "):
                continuation = lines[i].lstrip(" \t")
                if (not is_prose(lines[i]) or lines[i][:len(lines[i]) - len(continuation)] != indent
                        or rule_table(lines, i)):
                    break
                paragraph[-1] = paragraph[-1].rstrip(" \t")
                paragraph.append(continuation)
                i += 1
            content = " ".join(paragraph)
        indent = indent.translate({ord(" "): "&#32;", ord("\t"): "&#9;"})
        quoted.append(quote_line(indent + inline_markdown(content)))
    return "\n".join(quoted)


def pull_request_body(result, *, followup_commit=None):
    repo = result["repo"]
    run_url = f"https://github.com/{repo}/actions/runs/{int(os.environ['GITHUB_RUN_ID'])}"
    rule_url = f"https://github.com/{repo}/blob/{result['sha']}/{quote(result['rule']['path'])}"
    followup = result.get("followup")
    rule_only = followup is not None and followup["drop_fix"]
    intro = ("This PR updates repository instructions following an" if rule_only else "This PR fixes a finding from an")
    body = (f"{intro} [instruction audit run]({run_url}) "
            f"that checked the following [repository rule]({rule_url}):\n\n"
            f"{rule_quote(result['rule']['text'])}\n\n"
            f"{explanation_markdown(result['explanation'])}")
    if followup is not None:
        if "rule_rationale" in followup:
            body += "\n\n### Why the rule changed\n\n" + explanation_markdown(followup["rule_rationale"])
        body += ("\n\n### Independent evaluation\n\n"
                 "Sol and Opus reviewed the fix and the instructions in separate worktrees.")
        opus_decided = followup["decisions"]["suggestions"] == "opus"
        if followup["changes"] or opus_decided:
            label = "Opus's final decision" if opus_decided else "follow-up commit"
            if followup_commit is not None:
                sha = text(followup_commit, 40, SHA)
                label = f"[{label}](https://github.com/{repo}/commit/{sha})"
            if opus_decided:
                body += (" After three rounds without agreement, the commit history shows Sol's last proposal"
                         f" followed by {label}.")
            else:
                explanation = ("backs out the original fix and keeps only instruction changes" if rule_only
                               else inline_markdown(followup["explanation"]))
                body += f" The {label} {explanation}."
        else:
            body += " The original patch is unchanged."
        if opus_decided and (reason := followup["decisions"].get("reason")):
            body += "\n\n" + explanation_markdown(reason)
    if len(body) > 65_536:
        raise ValueError("The complete rule and explanation exceed GitHub's PR description limit")
    return body


def publish(result, branch, *, followup_commit=None, draft=False):
    repo = result["repo"]
    if not (followup := result.get("followup")):
        raise ValueError("A fix needs a completed review before publication")
    if followup["changes"] or "sol" in followup:
        text(followup_commit, 40, SHA)
    body = pull_request_body(result, followup_commit=followup_commit)
    try:
        pr = api(repo, "/pulls", method="POST", body={
            "title": f"Instruction audit: {result['title']}",
            "body": body,
            "base": result["base"], "head": branch, "draft": draft,
            "maintainer_can_modify": False,
        }, token=os.environ["PR_TOKEN"])
    except ValueError:
        summary(f"PR creation was not confirmed. Inspect `{branch}` in `{repo}` before another dispatch.")
        raise
    if pr["draft"] is not draft:
        expected = "draft" if draft else "ready-for-review"
        raise ValueError(f"GitHub did not confirm a {expected} pull request")
    summary(f"PR: https://github.com/{repo}/pull/{int(pr['number'])}")


def write_state(repo, head, blob, saved):
    if state_head(repo) != head:
        raise ValueError("Audit state branch changed while the audit ran")
    path = "/contents/" + state_path(repo)
    message = "Advance instruction audit for " + repo
    if saved is None:
        if blob:
            api(repo, path, method="DELETE",
                body={"message": message, "branch": STATE, "sha": blob})
        return
    content = json.dumps(saved, ensure_ascii=False, separators=(",", ":")) + "\n"
    if len(content.encode()) > LIMIT * 4:
        raise ValueError("Audit rule progress exceeds the size limit")
    if head is None:
        tree = api(repo, "/git/trees", method="POST", body={"tree": [{
            "path": state_path(repo), "mode": "100644", "type": "blob", "content": content,
        }]})
        commit = api(repo, "/git/commits", method="POST",
                     body={"message": message, "tree": text(tree["sha"], 40, SHA), "parents": []})
        commit_sha = text(commit["sha"], 40, SHA)
        api(repo, "/git/refs", method="POST", body={"ref": "refs/heads/" + STATE, "sha": commit_sha})
        return commit_sha
    body = {"message": message, "branch": STATE, "content": base64.b64encode(content.encode()).decode()}
    if blob:
        body["sha"] = blob
    return text(api(repo, path, method="PUT", body=body)["commit"]["sha"], 40, SHA)
