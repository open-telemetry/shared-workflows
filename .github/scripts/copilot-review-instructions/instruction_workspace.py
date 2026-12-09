import asyncio
import json
import logging
from subprocess import TimeoutExpired

from copilot_model import input_size
from github_data import DataError, blob_url
from public_data import copilot_credentials, safe_payload
from review_instructions import AUTHORING_GUIDE, AUTHORING_INSTRUCTIONS, is_instruction, is_repository_path


PAGE_BYTES = 12_000
FILE_BYTES = 100_000
PATCH_BYTES = 2_000_000
TOOL_LIMIT = 200
TOOL_BYTES = 480_000


def page(items, offset):
    if type(offset) is not int or not 0 <= offset <= len(items):
        raise DataError("Invalid page offset")
    result = []
    size = 0
    for item in items[offset:offset + 100]:
        size += input_size("", item)
        if size > PAGE_BYTES:
            if not result:
                raise DataError("The next item is too large to read")
            break
        result.append(item)
    end = offset + len(result)
    return {"items": result, "next_offset": end if end < len(items) else None}


def git_lines(text):
    *complete, tail = text.split("\n")
    return [line + "\n" for line in complete] + ([tail] if tail else [])


def page_lines(text, start_line):
    if type(start_line) is not int or start_line < 1:
        raise DataError("The start line must be a positive integer")
    lines = git_lines(text)
    start = start_line - 1
    result = page(lines, start)
    return {"start_line": start_line, "text": "".join(result["items"]),
            "next_line": result["next_offset"] + 1 if result["next_offset"] is not None else None}


class InstructionWorkspace:
    def __init__(self, snapshot, index, repo, findings, *, incremental):
        self.snapshot = snapshot
        self.index = index
        self.repo = repo
        self.findings = findings
        self.incremental = incremental
        self.credentials = copilot_credentials()
        self._originals = {}
        self._read_ranges = {}
        self._findings_next = 0 if findings else None
        self._tool_lock = asyncio.Lock()
        self.initial = {}
        if not incremental and self.original(AUTHORING_INSTRUCTIONS) != AUTHORING_GUIDE:
            self.initial[AUTHORING_INSTRUCTIONS] = AUTHORING_GUIDE
        self.begin()

    def begin(self, peer=None, previous=None):
        self.changes = dict(peer.changes if peer is not None else self.initial)
        self.peer = peer
        self.previous = previous
        self.tool_calls = 0
        self.tool_bytes = 0
        self._peer_diff_next = 1
        self._peer_notes_next = 0
        self._patch = None

    @property
    def exhausted(self):
        return self.tool_calls > TOOL_LIMIT or self.tool_bytes > TOOL_BYTES

    @property
    def peer_inspected(self):
        return self._peer_diff_next is None and self._peer_notes_next is None

    @property
    def findings_inspected(self):
        return self._findings_next is None

    def safe(self, value):
        return safe_payload(value, credentials=self.credentials)

    def original(self, path):
        if not is_repository_path(path) or not self.safe(path):
            raise DataError("Expected a public repository-relative path")
        if path not in self.snapshot.entries:
            return None
        if path not in self._originals:
            text = self.snapshot.read([path]).get(path)
            if text is None or not self.safe(text):
                raise DataError("File is not readable as bounded public text")
            self._originals[path] = text
        return self._originals[path]

    def read_file(self, path, start_line=1, base=False):
        pinned = base or not isinstance(path, str) or path not in self.changes
        text = self.original(path) if pinned else self.changes[path]
        if text is None:
            raise DataError("File is absent from this revision")
        result = page_lines(text, start_line)
        if pinned:
            self._read_ranges.setdefault(path, []).append((start_line, start_line + len(git_lines(result["text"]))))
        return result

    def paths(self, prefix, instructions_only=False):
        if not isinstance(prefix, str) or prefix and not is_repository_path(prefix.removesuffix("/")):
            raise DataError("Expected an empty or repository-relative prefix")
        return sorted(path for path in (self.snapshot.entries.keys() | self.changes.keys())
                      if path.startswith(prefix) and self.safe(path) and (not instructions_only or is_instruction(path))
                      and (path not in self.changes or self.changes[path] is not None))

    def list_files(self, prefix="", offset=0, instructions_only=False):
        return page(self.paths(prefix, instructions_only), offset)

    def search_files(self, text, prefix="", offset=0):
        if not isinstance(text, str) or not 1 <= len(text) <= 200 or not text.isprintable():
            raise DataError("Expected a short literal search term")
        paths = self.paths(prefix)
        matches = set(self.snapshot.containing(text)) - self.changes.keys()
        matches.update(path for path, content in self.changes.items()
                       if content is not None and text.casefold() in content.casefold())
        return page([path for path in paths if path in matches], offset)

    def write_file(self, path, text, start_line=None, end_line=None):
        if (not is_repository_path(path) or path == AUTHORING_INSTRUCTIONS
                or not self.incremental and not is_instruction(path)):
            raise DataError("This mode cannot change that path")
        original = self.original(path)
        if start_line is not None or end_line is not None:
            current = self.changes.get(path, original)
            if (current is None or not isinstance(text, str) or type(start_line) is not int
                    or type(end_line) is not int):
                raise DataError("A line edit needs an existing draft file, text and both line numbers")
            lines = git_lines(current)
            if not 1 <= start_line <= end_line <= len(lines) + 1:
                raise DataError("Invalid line range")
            text = "".join(lines[:start_line - 1]) + text + "".join(lines[end_line - 1:])
        if text is not None and (not isinstance(text, str) or "\0" in text
                                 or len(text.encode("utf-8")) > FILE_BYTES or not self.safe(text)):
            raise DataError("An edit must be bounded public UTF-8 text or null to remove a file")
        if text == original:
            self.changes.pop(path, None)
        else:
            self.changes[path] = text
        self._patch = None
        return {"changed": path in self.changes}

    def patch(self):
        if self._patch is None:
            patch = self.snapshot.patch(self.changes, self.index)
            if self.changes and not patch:
                raise DataError("Git returned no patch for a changed draft")
            if len(patch) > PATCH_BYTES or not self.safe(patch.decode("utf-8")):
                raise DataError("The draft patch exceeds its size or public-data limit")
            self._patch = patch
        return self._patch

    def draft_diff(self, start_line=1, view="draft"):
        if view == "draft":
            patch = self.patch()
        elif view in ("peer", "previous") and (candidate := getattr(self, view)) is not None:
            patch = candidate.patch
        else:
            raise DataError("That candidate is not available in this turn")
        result = page_lines(patch.decode("utf-8"), start_line)
        if view == "peer" and start_line == self._peer_diff_next:
            self._peer_diff_next = result["next_line"]
        return result

    def review_findings(self, offset=0):
        result = page([{"id": ident, **finding} for ident, finding in self.findings.items()], offset)
        if offset == self._findings_next:
            self._findings_next = result["next_offset"]
        return result

    def peer_decisions(self, offset=0):
        if self.peer is None:
            raise DataError("No peer decisions are available in the independent draft")
        result = page(self.peer.notes, offset)
        if offset == self._peer_notes_next:
            self._peer_notes_next = result["next_offset"]
        return result

    def reset_draft(self, to):
        if to == "initial":
            self.changes = dict(self.initial)
        elif to == "previous" and self.previous is not None:
            self.changes = dict(self.previous.changes)
        else:
            raise DataError("Expected initial or an available previous draft")
        self._patch = None
        return {"changed_files": len(self.changes)}

    def reference(self, value, *, workflow=False):
        if not isinstance(value, dict) or value.keys() != {"path", "line"}:
            raise DataError("Expected a pinned evidence reference with a path and line")
        path, line = value["path"], value["line"]
        text = self.original(path)
        if (text is None or type(line) is not int
                or not any(start <= line < end for start, end in self._read_ranges.get(path, ()))
                or workflow and not (path.startswith(".github/workflows/") and path.endswith((".yaml", ".yml")))):
            raise DataError("Evidence must cite a line read from the pinned checkout")
        return f"{blob_url(self.repo, self.snapshot.revision, path)}#L{line}"

    def tools(self):
        from copilot import Tool, ToolResult

        def tool(method, description, fields=(), required=()):
            async def handle(invocation):
                async with self._tool_lock:
                    self.tool_calls += 1
                    if self.exhausted:
                        return ToolResult(result_type="failure", text_result_for_llm="Tool budget exhausted")
                    try:
                        args = invocation.arguments if invocation.arguments is not None else {}
                        if not isinstance(args, dict) or not self.safe([list(args), args]):
                            raise DataError("Invalid or unsafe tool arguments")
                        result = await asyncio.to_thread(method, **args)
                        if not self.safe(result):
                            raise DataError("The result failed the public-data check")
                        text = json.dumps(result, ensure_ascii=False)
                        self.tool_bytes += len(text.encode("utf-8"))
                        if self.exhausted:
                            return ToolResult(result_type="failure", text_result_for_llm="Tool budget exhausted")
                        return ToolResult(text_result_for_llm=text)
                    except DataError as error:
                        message = str(error)
                        return ToolResult(result_type="failure", text_result_for_llm=message
                                          if len(message) <= 512 and self.safe(message) else "Repository tool failed")
                    except (TypeError, UnicodeError):
                        return ToolResult(result_type="failure", text_result_for_llm="Invalid repository tool arguments")
                    except (OSError, TimeoutExpired) as error:
                        logging.warning("Repository tool %s failed: %s", method.__name__, type(error).__name__)
                        return ToolResult(result_type="failure", text_result_for_llm="Repository read or write failed")

            return Tool(name=method.__name__, description=description, handler=handle, skip_permission=True,
                        defer="never",
                        parameters={"type": "object", "properties": {key: {"type": typ} for key, typ in fields},
                                    "required": list(required), "additionalProperties": False})

        prefix = ("prefix", "string")
        offset = ("offset", "integer")
        start = ("start_line", "integer")
        path = ("path", "string")
        result = [
            tool(self.list_files, "Page through draft paths. Filter by prefix or list only Copilot instructions.",
                 (prefix, offset, ("instructions_only", "boolean"))),
            tool(self.search_files, "Find text files containing a case-insensitive literal. Page paths with offset.",
                 (("text", "string"), prefix, offset), ("text",)),
            tool(self.read_file, "Read draft text. Set base=true to read the pinned original. Follow next_line.",
                 (path, start, ("base", "boolean")), ("path",)),
            tool(self.write_file, "Write complete draft text, or null to remove a file. With start_line and "
                 "end_line, replace that half-open line range in the current draft. Equal numbers insert text.",
                 (path, ("text", ["string", "null"]), start, ("end_line", "integer")), ("path", "text")),
            tool(self.draft_diff, "Read the exact Git diff against base: view=draft, peer, or previous.",
                 (start, ("view", "string"))),
            tool(self.peer_decisions, "Page through the peer's decisions for the staged draft.", (offset,)),
            tool(self.reset_draft, "Restore the initial or previous draft.", (("to", "string"),), ("to",)),
        ]
        if self.incremental:
            result.append(tool(self.review_findings, "Page through the verified in-window review/fix examples.",
                               (offset,)))
        return result
