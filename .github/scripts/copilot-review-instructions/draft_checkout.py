import json
import os
import shutil
import stat
from pathlib import Path

from github_data import DataError, blob_url
from public_data import copilot_credentials, safe_payload
from review_instructions import AUTHORING_GUIDE, AUTHORING_INSTRUCTIONS, is_instruction, is_repository_path


PATCH_BYTES = 2_000_000


def line_count(text):
    return text.count("\n") + (bool(text) and not text.endswith("\n"))


def regular_entry(path, kind):
    info = path.lstat()
    return kind(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def raise_walk_error(error):
    raise error


class DraftCheckout:
    def __init__(self, snapshot, base, root, repo, findings, *, incremental):
        self.snapshot = snapshot
        self.base = base.resolve()
        root = root.resolve()
        self.path = root / "checkout"
        self.evidence = root / "evidence"
        self.index = root / "draft.index"
        self.repo = repo
        self.findings = findings
        self.incremental = incremental
        self.credentials = copilot_credentials()
        self.initial = {}
        if not incremental:
            guide = base / AUTHORING_INSTRUCTIONS
            if not guide.is_file() or guide.read_bytes() != AUTHORING_GUIDE.encode("utf-8"):
                self.initial[AUTHORING_INSTRUCTIONS] = AUTHORING_GUIDE

        shutil.copytree(base, self.path)
        self.evidence.mkdir()
        if findings:
            self.write_evidence("findings.json", [{"id": ident, **finding} for ident, finding in findings.items()])
        self.changes = {}
        self.stage(self.initial)

    def safe(self, value):
        return safe_payload(value, credentials=self.credentials)

    def write_evidence(self, name, value):
        (self.evidence / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                                         encoding="utf-8", newline="")

    def stage(self, changes):
        for name in self.changes.keys() | changes.keys():
            target = self.path / name
            if name in changes:
                text = changes[name]
                content = None if text is None else text.encode("utf-8")
            else:
                content = (self.base / name).read_bytes() if name in self.snapshot.files else None
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
        self.changes = dict(changes)

    def begin(self, peer, previous):
        if peer is not None:
            self.stage(peer.changes)
            (self.evidence / "peer.patch").write_bytes(peer.patch)
            (self.evidence / "previous.patch").write_bytes(previous.patch)
            self.write_evidence("peer.json", peer.notes)

    def allows_read(self, value):
        try:
            path = (self.path / Path(value)).resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        return path.is_relative_to(self.base) or path.is_relative_to(self.evidence)

    def original(self, name):
        if not is_repository_path(name) or not self.safe(name):
            raise DataError("Expected a public repository-relative path")
        if name in self.snapshot.files:
            return self.public_text((self.base / name).read_bytes())
        return None

    def public_text(self, content):
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise DataError("Expected public UTF-8 draft text") from error
        if "\0" in text or not self.safe(text):
            raise DataError("Expected public UTF-8 draft text")
        return text

    def capture(self):
        changes = {}
        removed = self.snapshot.files.copy()
        for directory, dirs, files in os.walk(self.path, onerror=raise_walk_error):
            folder = Path(directory)
            for name in dirs:
                if not regular_entry(folder / name, stat.S_ISDIR):
                    raise DataError("Draft checkouts cannot contain linked directories")
            for name in files:
                entry = folder / name
                if not regular_entry(entry, stat.S_ISREG):
                    raise DataError("Draft checkouts must contain only regular files")
                path = entry.relative_to(self.path).as_posix()
                content = entry.read_bytes()
                if path in removed:
                    removed.remove(path)
                    original = (self.base / path).read_bytes()
                    if content == original:
                        continue
                    self.public_text(original)
                text = self.public_text(content)
                # An empty existing instruction file is also a deletion in Generate.
                changes[path] = None if not self.incremental and not text and path in self.snapshot.files else text
        for path in removed:
            self.original(path)
        changes.update(dict.fromkeys(removed))
        missing = object()
        if changes.get(AUTHORING_INSTRUCTIONS, missing) != self.initial.get(AUTHORING_INSTRUCTIONS, missing):
            raise DataError("The bundled authoring guide cannot be changed by a draft")
        if any(not is_repository_path(path) or not self.safe(path) or (
            not self.incremental and not is_instruction(path)
        ) for path in changes):
            raise DataError("This mode cannot change that path")
        self.changes = changes
        return changes

    def patch(self, changes):
        patch = self.snapshot.patch(changes, self.index)
        if changes and not patch:
            raise DataError("Git returned no patch for a changed draft")
        if len(patch) > PATCH_BYTES or not self.safe(patch.decode("utf-8")):
            raise DataError("The draft patch exceeds its size or public-data limit")
        return patch

    def reference(self, value, *, workflow=False):
        if not isinstance(value, dict) or value.keys() != {"path", "line"}:
            raise DataError("Expected a pinned evidence reference with a path and line")
        path, line = value["path"], value["line"]
        text = self.original(path)
        if (text is None or type(line) is not int or not 1 <= line <= line_count(text)
                or workflow and not (path.startswith(".github/workflows/") and path.endswith((".yaml", ".yml")))):
            raise DataError("Evidence must cite a valid line from the pinned checkout")
        return f"{blob_url(self.repo, self.snapshot.revision, path)}#L{line}"
