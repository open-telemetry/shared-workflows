import logging
import os
from pathlib import Path

from archive import decode
from assessment import ASSESSMENT_VERSION, RETRIEVAL_VERSION
from github_data import DataError, GitHub, run_command
from prepared import SUPPORTED_PREPARED_VERSIONS, bounded, digest
from review_examples import example_body, render_example
from shared_data import public_assessment


DRAFT_VERSION = 1
ROOT_INSTRUCTIONS = ".github/copilot-instructions.md"
SCOPED_INSTRUCTIONS = ".github/instructions/"
AUTHORING_INSTRUCTIONS = SCOPED_INSTRUCTIONS + "instruction-authoring.instructions.md"
AUTHORING_GUIDE = (Path(__file__).with_name("templates") / Path(AUTHORING_INSTRUCTIONS).name).read_text(
    encoding="utf-8",
)


def is_repository_path(path):
    return (isinstance(path, str) and path.isprintable() and "\\" not in path
            and all(part not in {"", ".", ".."} for part in path.split("/")))


def is_instruction(path):
    return is_repository_path(path) and (path == ROOT_INSTRUCTIONS or (
        path.startswith(SCOPED_INSTRUCTIONS) and path.endswith(".instructions.md")
    ))


def git(*args, git_dir=None, binary=False, input=None, index=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    command = ["git", "--no-pager"]
    if git_dir is not None:
        command.extend(["--git-dir", str(git_dir)])
    result = run_command([*command, *args], binary=binary, input=input, env=env)
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace") if binary else result.stderr
        raise DataError(f"Git {args[0]} failed: {message.strip()}")
    return result.stdout


class Snapshot:
    def __init__(self, path):
        self.path = path
        self.revision = self.git("rev-parse", "HEAD").strip()
        self.entries = {}
        for row in self.git("ls-tree", "-rlz", self.revision).split("\0")[:-1]:
            metadata, _, name = row.partition("\t")
            mode, kind, oid, size = metadata.split()
            self.entries[name] = (mode, oid, int(size) if kind == "blob" else None)

    def git(self, *args, **kwargs):
        return git(*args, git_dir=self.path, **kwargs)

    @classmethod
    def fetch(cls, repo, path):
        GitHub().public(repo)
        git("clone", "--quiet", "--bare", "--depth=1", "--no-tags",
            f"https://github.com/{repo}.git", str(path))
        return cls(path)

    def read(self, paths):
        records = [(path, oid) for path in dict.fromkeys(paths) if path in self.entries
                   for mode, oid, size in [self.entries[path]]
                   if mode.startswith("100") and size <= 100_000]
        if not records:
            return {}
        request = "".join(f"{oid}\n" for _, oid in records).encode("ascii")
        blobs = self.git("cat-file", "--batch", binary=True, input=request)
        result, offset = {}, 0
        for path, oid in records:
            size = self.entries[path][2]
            head = f"{oid} blob {size}\n".encode("ascii")
            end = offset + len(head) + size
            if not blobs.startswith(head, offset) or blobs[end:end + 1] != b"\n":
                raise DataError("Unexpected Git blob in the pinned repository")
            try:
                text = blobs[offset + len(head):end].decode("utf-8")
            except UnicodeDecodeError:
                logging.warning("Skipping a non-UTF-8 blob in the pinned repository")
            else:
                if "\0" not in text:
                    result[path] = text
                else:
                    logging.warning("Skipping a binary blob in the pinned repository")
            offset = end + 1
        return result

    def containing(self, literal):
        result = run_command([
            "git", "--no-pager", "--git-dir", str(self.path), "grep", "-ilzF", "-I", "-e",
            literal, self.revision, "--",
        ])
        if result.returncode == 1:
            return []
        if result.returncode:
            raise DataError("Git could not search the pinned repository")
        prefix = self.revision + ":"
        return [path.removeprefix(prefix) for path in result.stdout.split("\0") if path]

    def patch(self, changes, index):
        if not changes:
            return b""
        self.git("read-tree", self.revision, index=index)
        updates = []
        for path, text in sorted(changes.items()):
            if not is_repository_path(path):
                raise DataError("Invalid draft path")
            entry = self.entries.get(path)
            if entry is not None and not entry[0].startswith("100"):
                raise DataError("Draft changes must target regular files")
            if text is None:
                updates.append(f"0 {'0' * len(self.revision)}\t{path}\0")
                continue
            oid = self.git("hash-object", "-w", "--stdin", binary=True,
                           input=text.encode("utf-8")).decode("ascii").strip()
            mode = entry[0] if entry is not None else "100644"
            updates.append(f"{mode} {oid}\t{path}\0")
        self.git("update-index", "-z", "--index-info", index=index, binary=True,
                 input="".join(updates).encode("utf-8"))
        return self.git("diff", "--cached", "--binary", "--full-index", "--no-color", "--no-ext-diff",
                        "--no-textconv", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", self.revision, "--",
                        index=index, binary=True)

    def check_patch(self, patch, index):
        self.git("read-tree", self.revision, index=index)
        self.git("apply", "--cached", "--check", "-", index=index, binary=True, input=patch)


def saved_review(archive, pull):
    artifacts = list(archive.db.execute("""
        SELECT stage, fingerprint, payload FROM judgments
        WHERE repo = ? AND number = ? AND stage IN ('published', 'complete')
        ORDER BY stage DESC, fingerprint
    """, (pull["repo"], pull["number"])))
    if not artifacts:
        return None
    bundle_digests = {digest(bundle) for version in SUPPORTED_PREPARED_VERSIONS
                      if (bundle := archive.get_prepared(pull, version)) is not None}
    for version in (RETRIEVAL_VERSION, ASSESSMENT_VERSION):
        for _, key, payload in artifacts:
            result = decode(payload)
            if result["assessment_version"] == version and result["evidence_digest"] in bundle_digests:
                return public_assessment(pull, result, key)
    return None


def archived_examples(archive, repo, dates, *, human, bot_pr, require_complete=False):
    if require_complete:
        pending = archive.pending_days(repo, *dates)
        if pending:
            raise DataError(f"Incomplete collection: {repo} has {len(pending)} unconfirmed merge days")
    authors = archive.pull_authors(repo, *dates)
    examples, addressed = [], 0
    for pull in archive.pulls(repo, *dates):
        if bot_pr(*authors[pull["number"]]):
            continue
        if require_complete and pull.get("missing_roots"):
            raise DataError(f"Incomplete collection: {repo}#{pull['number']} has missing review roots")
        if not pull["threads"]:
            continue
        result = saved_review(archive, pull)
        if result is None:
            if require_complete and any(human(thread["author"]) for thread in pull["threads"]):
                raise DataError(f"Incomplete collection: {repo}#{pull['number']} needs a current assessment")
            continue
        for thread, decision in zip(pull["threads"], result["threads"], strict=True):
            if decision["status"] != "addressed" or not human(thread["author"]):
                continue
            addressed += 1
            if not (body := example_body(thread)):
                continue
            if decision["example"] is not None:
                examples.append(dict(render_example(decision["example"], thread), review=bounded(body, 1_000),
                                     pr=pull["number"], thread_id=thread["id"]))
            elif require_complete:
                message = ("Skipping addressed review finding with no verified fix example. "
                           f"Inspect the archived thread: {thread['url']}")
                if os.environ.get("GITHUB_ACTIONS") == "true":
                    print(f"::warning::{message}", flush=True)
                else:
                    logging.warning("%s", message)
    return examples, addressed
