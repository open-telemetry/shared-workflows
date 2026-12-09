import argparse
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from uuid import uuid4

from config import target_repository
from github_data import BudgetExhausted, DataError, GitHub, GitHubError, run_command
from git_evidence import object_id
from public_data import safe_payload
from review_instructions import AUTHORING_INSTRUCTIONS, git, is_instruction


BOT = "opentelemetrybot"
BRANCH = "otelbot/copilot-review-instructions"


def push_fork(repo, github):
    if github.get("user")["login"].lower() != BOT:
        raise DataError(f"The publish credential must authenticate as {BOT}")
    fork = f"{BOT}/{repo.split('/')[1]}"
    path = f"repos/{fork}"
    try:
        info = github.get(path)
    except GitHubError as error:
        if "HTTP 404" not in str(error):
            raise
        github.write("POST", f"repos/{repo}/forks", {"default_branch_only": True})
        for attempt in range(6):
            try:
                info = github.get(path)
                break
            except GitHubError as pending:
                if "HTTP 404" not in str(pending) or attempt == 5:
                    raise
                sleep(5)
    if not info["fork"] or info.get("parent", {}).get("full_name", "").lower() != repo:
        raise DataError(f"{fork} is not a fork of {repo}")
    return f"https://github.com/{fork}.git"


def fork_head(url, branch):
    result = run_command(["git", "ls-remote", "--exit-code", url, f"refs/heads/{branch}"])
    if result.returncode == 2:
        return None
    head = result.stdout.partition("\t")[0]
    if result.returncode or not object_id(head):
        raise DataError(f"Could not resolve bot branch: {result.stderr.strip()}")
    return head


def pr_body(mode, edits=()):
    if mode == "incremental":
        body = ("Preserve useful requirements from addressed human findings in the selected merge-date window "
                "in review instructions or small edits to existing docs and comments. The authoring guide is unchanged.")
        for row in edits:
            reason = (row.get("reason") or row.get("rule")) if isinstance(row, dict) else None
            if (not isinstance(row, dict) or not isinstance(row.get("file"), str)
                    or not isinstance(row.get("sources"), list)
                    or not isinstance(reason, str) or not reason.strip()):
                raise DataError("Incremental PR evidence needs a destination, explanation, and review sources")
            for source in row["sources"]:
                if (not isinstance(source, dict) or not isinstance(source.get("urls"), list)
                        or not all(isinstance(url, str) for url in source["urls"])):
                    raise DataError("Incremental PR evidence has invalid source URLs")
            reviews = dict.fromkeys(url for source in row["sources"] if source.get("kind") == "review"
                                    for url in source["urls"][:1])
            if not reviews:
                raise DataError("Incremental PR edits must link an originating human review")
            reason = " ".join(reason.split())
            body += f"\n\n- `{row['file']}`: {reason} " + " ".join(
                f"[Originating review]({url})" for url in reviews
            )
        return body
    return (
        "Rebuild the repository's Copilot instructions. The rules draw "
        "on current repository guides and addressed human reviews and include the shared authoring guide.\n\n"
        "Instruction files not recreated here are deleted, including hand-written ones. `AGENTS.md` is "
        "unchanged. Review the deletions and carry over any rules you want to keep before merging."
    )


def apply_draft(repo, base, artifact, revision, directory, *, incremental=False):
    path = directory / "draft.git"
    git("init", "--bare", "--quiet", str(path))
    git("fetch", "--quiet", "--no-tags", "--depth=1", f"https://github.com/{repo}.git",
        f"refs/heads/{base}:refs/heads/upstream", git_dir=path)
    actual = git("rev-parse", "refs/heads/upstream", git_dir=path).strip()
    if actual != revision:
        raise DataError("The target default branch advanced during generation; dispatch again")
    git("read-tree", actual, git_dir=path)
    git("apply", "--cached", "--check", "-", git_dir=path, binary=True, input=artifact)
    git("apply", "--cached", "-", git_dir=path, binary=True, input=artifact)
    records = git("diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "--ignore-submodules=none",
                  "-z", actual, "--", git_dir=path, binary=True).decode("utf-8").split("\0")[:-1]
    for metadata, name in zip(records[::2], records[1::2], strict=True):
        if not safe_payload(name):
            raise DataError("A draft path failed the public-data check")
        if not incremental and not is_instruction(name):
            raise DataError(f"Draft patch changes a non-instruction path: {name!r}")
        if incremental and name == AUTHORING_INSTRUCTIONS:
            raise DataError("An incremental patch cannot change the authoring guide")
        _, mode, _, oid, status = metadata.split()
        if status == "D":
            continue
        if not mode.startswith("100"):
            raise DataError(f"Draft files must be regular files: {name!r}")
        text = git("cat-file", "blob", oid, git_dir=path, binary=True).decode("utf-8")
        if "\0" in text or not safe_payload(text):
            raise DataError(f"Draft files failed the text or public-data check: {name!r}")
    tree = git("write-tree", git_dir=path).strip()
    commit = git("-c", f"user.name={BOT}", "-c", f"user.email={BOT}@users.noreply.github.com",
                 "commit-tree", tree, "-p", actual, "-m", "Generate Copilot review instructions",
                 "-m", "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>",
                 git_dir=path).strip()
    return path, commit


def incremental_title(directory, revision, commit, edits):
    paths = git("diff", "--name-only", "-z", revision, commit, "--", git_dir=directory).split("\0")
    kinds = []
    if any(is_instruction(path) for path in paths if path):
        kinds.append("review instructions")
    if any(row.get("kind") == "docs" for row in edits):
        kinds.append("docs")
    if any(row.get("kind") == "comment" for row in edits):
        kinds.append("comments")
    if not kinds:
        raise DataError("Incremental patch has no accepted destinations")
    return "Update " + ", ".join(kinds[:-1]) + (" and " if len(kinds) > 1 else "") + kinds[-1]


def request_review(github, repo, number, commit):
    version = run_command(["gh", "--version"])
    match = re.search(r"^gh version (\d+)\.(\d+)\.", version.stdout)
    if not match:
        raise DataError("Could not identify the GitHub CLI version")
    if tuple(map(int, match.groups())) >= (2, 88):
        requested = run_command(["gh", "pr", "edit", str(number), "--repo", repo, "--add-reviewer", "@copilot"])
        if requested.returncode:
            raise DataError(f"Copilot review request failed: {requested.stderr.strip()}")
    else:
        github.write("POST", f"repos/{repo}/pulls/{number}/requested_reviewers",
                     {"reviewers": ["copilot-pull-request-reviewer[bot]"]})
    copilot = {"copilot-pull-request-reviewer", "copilot-pull-request-reviewer[bot]", "Copilot"}
    result = github.get(f"repos/{repo}/pulls/{number}/requested_reviewers")
    if any(user["login"] in copilot for user in result["users"]):
        return
    if any(review["commit_id"] == commit and (review.get("user") or {}).get("login") in copilot
           for review in github.rest_pages(f"repos/{repo}/pulls/{number}/reviews")):
        return
    raise DataError("GitHub did not confirm the Copilot review request")


def changed_lines(directory, revision, commit, path):
    patch = git("diff", "--unified=0", "--inter-hunk-context=0", "--no-renames", "--no-color", "--no-ext-diff",
                "--no-textconv", revision, commit, "--", f":(literal){path}", git_dir=directory)
    result = set()
    for start, count in re.findall(r"(?m)^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@(?: |$)", patch):
        first = int(start)
        result.update(range(first, first + int(count or "1")))
    return result


def evidence_comments(github, repo, pull, commit, revision, directory, rules):
    changed = {path: changed_lines(directory, revision, commit, path) for path in dict.fromkeys(
        row["file"] for row in rules
    )}
    by_anchor = {}
    for row in rules:
        path = row["file"]
        lines = changed[path]
        anchor = row.get("line")
        if anchor is None and lines:
            text = git("show", f"{commit}:{path}", git_dir=directory).replace("\r\n", "\n")
            first, *rest = row["rule"].split("\n")
            rendered = "\n".join([f"- {first}", *("  " + line if line.strip() else "" for line in rest)])
            matches = list(re.finditer(r"(?m)^" + re.escape(rendered) + r"(?=\n|$)", text))
            if len(matches) == 1:
                start = text[:matches[0].start()].count("\n") + 1
                end = start + rendered.count("\n")
                anchor = min((line for line in lines if start <= line <= end), default=None)
        if anchor not in lines:
            print(f"::warning::No changed-line evidence anchor for {row['id']}; use the evidence artifact")
            continue
        by_anchor.setdefault((path, anchor), []).append(row)

    for (path, anchor), rows in by_anchor.items():
        urls = dict.fromkeys(url for row in rows for source in row["sources"] for url in source["urls"])
        body = "Evidence for this rule:\n\n" + "\n".join(f"- {url}" for url in urls)
        quotes = dict.fromkeys(row["contract"]["quote"] for row in rows if row.get("contract"))
        for quote in quotes:
            body += "\n\n" + quote
        try:
            github.write("POST", f"repos/{repo}/pulls/{pull}/comments", {
                "commit_id": commit, "path": path, "line": anchor, "side": "RIGHT", "body": body,
            })
        except GitHubError as error:
            ids = ", ".join(dict.fromkeys(row["id"] for row in rows))
            print(f"::warning::Evidence comment failed for {ids}; use the evidence artifact. {error}")


def publish(name, directory, *, dry_run, incremental=False):
    repo = target_repository(name)
    github = GitHub(max_rate_wait=10, max_requests=250)
    info = github.public(repo)
    if info["archived"] or info["disabled"]:
        raise DataError(f"{repo} is archived or disabled")
    base = info["default_branch"]
    patch = (directory / "copilot-instructions.patch").read_bytes()
    data = json.loads((directory / "copilot-instructions.evidence.json").read_text(encoding="utf-8"))
    if data["repo"] != repo or not object_id(data["revision"]):
        raise DataError("The draft does not match the dispatch repository")
    mode = "incremental" if incremental else "full"
    if data.get("mode") != mode or data.get("collection_complete") is not True:
        raise DataError("The artifact has the wrong mode or incomplete collection")
    if not isinstance(data["rules"], list) or not safe_payload(data["rules"]):
        raise DataError("The evidence artifact failed the public-data check")
    body = pr_body(mode, data["rules"]) if incremental else pr_body(mode)
    if not safe_payload(body):
        raise DataError("The generated PR body failed the public-data check")
    if not patch:
        print("No qualifying changes. No PR needed.")
        return
    if dry_run:
        print("Dry run: would open a ready-for-review PR on a fresh bot branch. No repository changes made.")
        return
    if github.get(f"repos/{repo}/git/ref/heads/{base}")["object"]["sha"] != data["revision"]:
        raise DataError("The target default branch advanced during generation; dispatch again")
    url = push_fork(repo, github)
    branch = f"{BRANCH}-{mode}-{uuid4().hex}"
    with TemporaryDirectory() as work:
        path, commit = apply_draft(repo, base, patch, data["revision"], Path(work), incremental=incremental)
        title = (incremental_title(path, data["revision"], commit, data["rules"])
                 if incremental else "Generate Copilot review instructions")
        git("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
            "push", f"--force-with-lease=refs/heads/{branch}:", url, f"{commit}:refs/heads/{branch}",
            git_dir=path)
        if fork_head(url, branch) != commit:
            raise DataError("The generated commit could not be confirmed on the fresh bot branch")
        pull = github.write("POST", f"repos/{repo}/pulls", {
            "title": title,
            "body": body,
            "head": f"{BOT}:{branch}", "base": base, "draft": False,
        })
        print(pull["html_url"], flush=True)
        try:
            request_review(github, repo, pull["number"], commit)
        except DataError as error:
            print(f"::warning::{error}")
        try:
            evidence_comments(github, repo, pull["number"], commit, data["revision"], path, data["rules"])
        except BudgetExhausted as error:
            print(f"::warning::{error}; use the evidence artifact for remaining citations")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--incremental", action="store_true")
    args = parser.parse_args()
    try:
        publish(args.repository, args.artifact, dry_run=args.dry_run, incremental=args.incremental)
    except (DataError, OSError, ValueError) as error:
        parser.exit(1, f"Instruction publishing stopped: {error}\n")


if __name__ == "__main__":
    main()
