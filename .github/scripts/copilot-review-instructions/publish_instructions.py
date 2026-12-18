import argparse
import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from uuid import uuid4

from config import target_repository
from github_data import BudgetExhausted, DataError, GitHub, GitHubError, run_command
from git_evidence import object_id
from public_data import copilot_credentials, safe_payload
from review_instructions import (
    ASTRA_PATCH_NAME, AUTHORING_INSTRUCTIONS, DRAFT_VERSION, git, is_instruction, is_repository_path,
)


BOT = "opentelemetrybot"
BRANCH = "otelbot/copilot-review-instructions"
WORKFLOW_REPO = "open-telemetry/shared-workflows"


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


def evidence_text(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise DataError("The draft is missing its PR-description evidence")
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", " ".join(value.split()))


def review_link(value, repo):
    if not isinstance(value, str) or not re.fullmatch(
        rf"https://github\.com/{re.escape(repo)}/pull/[1-9][0-9]*(?:#discussion_r[1-9][0-9]*)?", value
    ):
        raise DataError("The draft has an invalid motivating review link")
    return f"[review]({value})"


def pr_body(data, *, incremental):
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise DataError("Publishing requires a valid GitHub Actions run ID")
    run_url = f"https://github.com/{WORKFLOW_REPO}/actions/runs/{run_id}"
    workflow = "Update" if incremental else "Generate"
    source = f"The [{workflow} Copilot review instructions]({run_url}) workflow in `{WORKFLOW_REPO}` opened this PR."
    if incremental:
        window = data.get("window")
        if not isinstance(window, list) or len(window) != 2 or not all(isinstance(day, str) for day in window):
            raise DataError("The draft is missing its UTC merge dates")
        start, end = map(date.fromisoformat, window)
        if start > end:
            raise DataError("The draft's UTC merge dates are out of order")
        edits, skipped = data.get("edits"), data.get("skipped")
        if not isinstance(edits, list) or not edits or not isinstance(skipped, list):
            raise DataError("The draft is missing its PR-description evidence")
        bullets, simpler = [], []
        for row in edits:
            if not isinstance(row, dict) or not is_repository_path(row.get("file")):
                raise DataError("The draft has an invalid edit destination")
            sources = row.get("sources")
            if not isinstance(sources, list) or not sources:
                raise DataError("The draft is missing its motivating reviews")
            links = []
            for evidence_source in sources:
                urls = evidence_source.get("urls") if isinstance(evidence_source, dict) else None
                if not isinstance(urls, list) or not urls:
                    raise DataError("The draft is missing its motivating reviews")
                links.append(review_link(urls[0], data["repo"]))
            bullets.append(
                f"- {evidence_text(row['file'])}: {evidence_text(row.get('problem'))} "
                f"{evidence_text(row.get('change'))} {', '.join(dict.fromkeys(links))}."
            )
        for row in skipped:
            if not isinstance(row, dict) or type(row.get("simpler_change")) is not bool:
                raise DataError("The draft has an invalid skipped finding disposition")
            if row["simpler_change"]:
                simpler.append(
                    f"- {evidence_text(row.get('reason'))} {review_link(row.get('review_url'), data['repo'])}."
                )
        body = (
            f"{source}\n\n"
            f"The edits use human review feedback addressed in PRs merged from {start} through {end}, inclusive "
            f"(UTC).\n\n" + "\n".join(bullets)
        )
        if simpler:
            body += "\n\n### May be simpler to change than to document\n\n" + "\n".join(simpler)
        return body
    return (
        f"{source}\n\n"
        "This PR applies the bundled authoring guide to the existing Copilot instructions. It keeps their "
        "requirements unless the cited PR checks already enforce them. It does not use PR history or change `AGENTS.md`."
    )


def draft_tree(path, patch, revision, *, incremental):
    git("read-tree", revision, git_dir=path)
    if patch:
        git("apply", "--cached", "--check", "-", git_dir=path, binary=True, input=patch)
        git("apply", "--cached", "-", git_dir=path, binary=True, input=patch)
    records = git("diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "--ignore-submodules=none",
                  "-z", revision, "--", git_dir=path, binary=True).decode("utf-8").split("\0")[:-1]
    for metadata, name in zip(records[::2], records[1::2], strict=True):
        if not is_repository_path(name) or not safe_payload(name):
            raise DataError("A draft path failed the public-data check")
        if not incremental and not is_instruction(name):
            raise DataError(f"Draft patch changes a non-instruction path: {name!r}")
        if incremental and name == AUTHORING_INSTRUCTIONS:
            raise DataError("An incremental patch cannot change the authoring guide")
        old_mode, mode, _, oid, status = metadata.split()
        if any(value != "000000" and not value.startswith("100") for value in (old_mode[1:], mode)):
            raise DataError(f"Draft files must be regular files: {name!r}")
        if status == "D":
            continue
        text = git("cat-file", "blob", oid, git_dir=path, binary=True).decode("utf-8")
        if "\0" in text or not safe_payload(text):
            raise DataError(f"Draft files failed the text or public-data check: {name!r}")
    return git("write-tree", git_dir=path).strip()


def draft_commit(path, tree, parent, message):
    return git("-c", f"user.name={BOT}", "-c", f"user.email={BOT}@users.noreply.github.com",
               "commit-tree", tree, "-p", parent, "-m", message,
               "-m", "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>",
               git_dir=path).strip()


def apply_draft(repo, patch, revision, directory, *, incremental=False, astra_patch=None):
    path = directory / "draft.git"
    git("init", "--bare", "--quiet", str(path))
    git("fetch", "--quiet", "--no-tags", "--depth=1", f"https://github.com/{repo}.git",
        revision, git_dir=path)
    if git("rev-parse", "--verify", "FETCH_HEAD^{commit}", git_dir=path).strip() != revision:
        raise DataError("The fetched commit does not match the draft revision")
    selected = draft_tree(path, patch, revision, incremental=incremental)
    if astra_patch is None:
        return path, draft_commit(path, selected, revision, "Generate Copilot review instructions")
    proposed = draft_tree(path, astra_patch, revision, incremental=incremental)
    parent = draft_commit(path, proposed, revision, "Record Astra's last instruction proposal")
    return path, draft_commit(path, selected, parent, "Apply Opus's final instruction selection")


def validate_incremental_destinations(directory, revision, commit, edits):
    paths = set(git("diff", "--name-only", "-z", revision, commit, "--", git_dir=directory).split("\0")) - {""}
    if not any(is_instruction(path) for path in paths) and not any(
        row.get("file") in paths and row.get("kind") in ("instruction", "docs", "comment") for row in edits
    ):
        raise DataError("Incremental patch has no accepted destinations")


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


def diff_lines(directory, revision, commit, path, *, side):
    patch = git("diff", "--unified=3", "--inter-hunk-context=0", "--no-renames", "--no-color", "--no-ext-diff",
                "--no-textconv", revision, commit, "--", f":(literal){path}", git_dir=directory)
    changed, hunks = set(), []
    marker = "-" if side == "LEFT" else "+"
    line = 0
    for text in patch.split("\n"):
        if match := re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: |$)", text):
            before, removed, after, added = match.groups()
            start, count = (before, removed) if side == "LEFT" else (after, added)
            line = int(start)
            hunks.append(range(line, line + int(count or "1")))
        elif hunks and text.startswith((marker, " ")):
            if text.startswith(marker):
                changed.add(line)
            line += 1
    return changed, hunks


def evidence_comments(github, repo, pull, commit, revision, directory, edits):
    diffs = {}
    by_anchor = {}
    for row in edits:
        path, start, end, side = row["file"], row["line"], row["end_line"], row["side"]
        if not row.get("sources") and not row.get("ci"):
            continue
        if (path, side) not in diffs:
            diffs[path, side] = diff_lines(directory, revision, commit, path, side=side)
        lines, hunks = diffs[path, side]
        anchor = min((line for line in lines if start is not None and start <= line <= end), default=None)
        if anchor is None:
            print(f"::warning::No changed-line evidence anchor for {row['id']}; use the evidence artifact")
            continue
        left_context_endpoint = side == "LEFT" and (start not in lines or end not in lines)
        if left_context_endpoint or not any(start in hunk and end in hunk for hunk in hunks):
            start = end = anchor
        by_anchor.setdefault((path, start, end, side), []).append(row)

    for (path, start, end, side), rows in by_anchor.items():
        urls = dict.fromkeys(source["urls"][0] for row in rows for source in row.get("sources", []))
        urls.update(dict.fromkeys(claim[key] for row in rows for claim in row.get("ci", [])
                                 for key in ("workflow", "check")))
        reasons = dict.fromkeys(" ".join(row["reason"].split()) for row in rows if row.get("reason"))
        body = "\n\n".join(["Evidence for this change:", *reasons, "\n".join(f"- {url}" for url in urls)])
        comment = {"commit_id": commit, "path": path, "line": end, "side": side, "body": body}
        if start != end:
            comment.update(start_line=start, start_side=side)
        try:
            github.write("POST", f"repos/{repo}/pulls/{pull}/comments", comment)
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
    if not isinstance(data, dict) or data.get("repo") != repo or not object_id(data.get("revision")):
        raise DataError("The draft does not match the dispatch repository")
    mode = "incremental" if incremental else "generate"
    if (data.get("version") != DRAFT_VERSION or data.get("mode") != mode
            or data.get("generation_complete") is not True
            or incremental and data.get("collection_complete") is not True):
        raise DataError("The artifact has the wrong version or mode, or generation is incomplete")
    if data.get("patch_sha256") != hashlib.sha256(patch).hexdigest():
        raise DataError("The patch does not match the selected draft")
    resolution = data.get("resolution")
    if resolution not in ("agreement", "opus", "no findings") or (patch and resolution == "no findings"):
        raise DataError("The artifact has an invalid draft resolution")
    astra_path = directory / ASTRA_PATCH_NAME
    astra_patch = None
    if resolution == "opus" and patch:
        if not astra_path.is_file():
            raise DataError("The artifact is missing Astra's last proposal")
        astra_patch = astra_path.read_bytes()
        if data.get("astra_patch_sha256") != hashlib.sha256(astra_patch).hexdigest():
            raise DataError("The patch does not match Astra's last proposal")
    elif astra_path.exists() or "astra_patch_sha256" in data:
        raise DataError("The artifact has an unexpected Astra proposal")
    if not isinstance(data.get("edits"), list) or not safe_payload(
        [data, patch.decode("utf-8"), astra_patch.decode("utf-8") if astra_patch is not None else ""],
        credentials=copilot_credentials(),
    ):
        raise DataError("The draft artifact failed the public-data check")
    if not patch:
        print("No qualifying changes. No PR needed.")
        return
    body = pr_body(data, incremental=incremental)
    if dry_run:
        print("Dry run: would open a ready-for-review PR on a fresh bot branch. No repository changes made.")
        return
    title = ("Update review guidance based on merged PRs" if incremental
             else "[shared-workflows] Align Copilot review instructions with the authoring guide")
    branch = f"{BRANCH}-{mode}-{uuid4().hex}"
    with TemporaryDirectory() as work:
        path, commit = apply_draft(repo, patch, data["revision"], Path(work),
                                   incremental=incremental, astra_patch=astra_patch)
        if incremental:
            validate_incremental_destinations(path, data["revision"], commit, data["edits"])
        url = push_fork(repo, github)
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
            evidence_comments(github, repo, pull["number"], commit, data["revision"], path, data["edits"])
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
