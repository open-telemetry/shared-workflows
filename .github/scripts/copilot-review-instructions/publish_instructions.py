import argparse
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from uuid import uuid4

from config import target_repository
from github_data import DataError, GitHub, GitHubError, run_command
from git_evidence import object_id
from incremental_instructions import verify_incremental_changes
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


def pr_body(mode):
    if mode == "incremental":
        return ("Add or update Copilot instruction rules supported by addressed human findings "
                "in the selected merge-date window. Unrelated instructions and the authoring guide are unchanged.")
    return (
        "Rebuild the repository's Copilot instructions. The rules draw "
        "on current repository guides and addressed human reviews and include the shared authoring guide.\n\n"
        "Instruction files not recreated here are deleted, including hand-written ones. `AGENTS.md` is "
        "unchanged. Review the deletions and carry over any rules you want to keep before merging."
    )


def apply_draft(repo, base, artifact, revision, directory, *, incremental=False, rules=()):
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
    changed = git("diff", "--cached", "--name-only", "--no-renames", "--ignore-submodules=none",
                  "-z", actual, "--", git_dir=path, binary=True)
    for name in changed.decode("utf-8", errors="surrogateescape").split("\0")[:-1]:
        if not is_instruction(name):
            raise DataError(f"Draft patch changes a non-instruction path: {name!r}")
        if incremental and name == AUTHORING_INSTRUCTIONS:
            raise DataError("An incremental patch cannot change the authoring guide")
    if incremental:
        deleted = git("diff", "--cached", "--diff-filter=D", "--name-only", actual, "--",
                      git_dir=path).strip()
        if deleted:
            raise DataError("An incremental patch cannot delete instruction files")
    tree = git("write-tree", git_dir=path).strip()
    if incremental:
        names = changed.decode("utf-8", errors="surrogateescape").split("\0")[:-1]
        existing = set(git("ls-tree", "-rz", "--name-only", actual, git_dir=path).split("\0")[:-1])
        before = {name: git("show", f"{actual}:{name}", git_dir=path, binary=True).decode("utf-8")
                  for name in names if name in existing}
        after = {name: git("show", f"{tree}:{name}", git_dir=path, binary=True).decode("utf-8") for name in names}
        verify_incremental_changes(before, after, rules)
    commit = git("-c", f"user.name={BOT}", "-c", f"user.email={BOT}@users.noreply.github.com",
                 "commit-tree", tree, "-p", actual, "-m", "Generate Copilot review instructions",
                 "-m", "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>",
                 git_dir=path).strip()
    return path, commit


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


def changed_lines(patch):
    result, path, line = {}, None, 0
    for text in patch.splitlines():
        if text.startswith("+++ b/"):
            path = text[6:]
            result.setdefault(path, set())
        elif match := re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", text):
            line = int(match[1])
        elif path is not None and text.startswith("+") and not text.startswith("+++"):
            result[path].add(line)
            line += 1
        elif text.startswith(" "):
            line += 1
    return result


def evidence_comments(github, repo, pull, commit, revision, directory, rules):
    patch = git("diff", "--unified=0", "--no-renames", revision, commit, "--", git_dir=directory)
    changed = changed_lines(patch)
    for row in rules:
        path = row["file"]
        text = git("show", f"{commit}:{path}", git_dir=directory).replace("\r\n", "\n")
        rendered = row.get("rendered")
        if rendered is None:
            first, *rest = row["rule"].split("\n")
            rendered = "\n".join([f"- {first}", *("  " + line if line.strip() else "" for line in rest)])
        rendered = rendered.replace("\r\n", "\n")
        matches = list(re.finditer(r"(?m)^" + re.escape(rendered) + r"(?=\n|$)", text))
        anchor = None
        if len(matches) == 1:
            start = text[:matches[0].start()].count("\n") + 1
            end = start + rendered.count("\n")
            anchor = next((line for line in sorted(changed.get(path, set())) if start <= line <= end), None)
        if anchor is None:
            print(f"::warning::No changed-line evidence anchor for {row['id']}; use the evidence artifact")
            continue
        urls = list(dict.fromkeys(url for source in row["sources"] for url in source["urls"]))
        body = "Evidence for this rule:\n\n" + "\n".join(f"- {url}" for url in urls)
        if row.get("contract"):
            body += "\n\n" + row["contract"]["quote"]
        try:
            github.write("POST", f"repos/{repo}/pulls/{pull}/comments", {
                "commit_id": commit, "path": path, "line": anchor, "side": "RIGHT", "body": body,
            })
        except GitHubError as error:
            print(f"::warning::Evidence comment failed for {row['id']}; use the evidence artifact. {error}")


def publish(name, directory, *, dry_run, incremental=False):
    repo, enabled = target_repository(name, incremental=incremental)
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
    if not patch:
        print("No change to Copilot instructions. No PR needed.")
        return
    if dry_run:
        print("Dry run: would open a ready-for-review PR on a fresh bot branch. No repository changes made.")
        return
    if not enabled:
        raise DataError(f"{repo} has not opted in to bot PRs")
    if github.get(f"repos/{repo}/git/ref/heads/{base}")["object"]["sha"] != data["revision"]:
        raise DataError("The target default branch advanced during generation; dispatch again")
    url = push_fork(repo, github)
    branch = f"{BRANCH}-{mode}-{uuid4().hex}"
    with TemporaryDirectory() as work:
        path, commit = apply_draft(repo, base, patch, data["revision"], Path(work),
                                   incremental=incremental, rules=data["rules"])
        git("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
            "push", f"--force-with-lease=refs/heads/{branch}:", url, f"{commit}:refs/heads/{branch}",
            git_dir=path)
        if fork_head(url, branch) != commit:
            raise DataError("The generated commit could not be confirmed on the fresh bot branch")
        pull = github.write("POST", f"repos/{repo}/pulls", {
            "title": "Update Copilot review instructions" if incremental else "Generate Copilot review instructions",
            "body": pr_body(mode), "head": f"{BOT}:{branch}", "base": base, "draft": False,
        })
        print(pull["html_url"], flush=True)
        evidence_comments(github, repo, pull["number"], commit, data["revision"], path, data["rules"])
        try:
            request_review(github, repo, pull["number"], commit)
        except DataError as error:
            print(f"::warning::{error}")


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
