import re

from github_data import DataError, blob_url
from git_evidence import object_id
from public_data import safe_payload


SIDES = ("reviewed", "merged")
MAX_EXCERPT = 2_000
EXCERPT_MARKER = re.compile(r"\[(?:excerpts|truncated|lines \d+-\d+ of \d+|excerpt near line \d+)\]")


def example_body(thread):
    body = thread["body"].strip()
    return body if body and not body.lower().startswith("@copilot") else None


def source_excerpt(record, quote):
    state = record.get("state")
    if state == "absent" and quote is None:
        return None
    text = record.get("text")
    if state not in {"text", "truncated"} or not isinstance(text, str) or not isinstance(quote, str):
        raise DataError("Example needs quoted code or a confirmed absent file")
    if state == "text" and text == quote == "":
        return ""
    lines, wanted = text.splitlines(), quote.splitlines()
    if (not quote.strip() or len(quote) > MAX_EXCERPT
            or state == "truncated" and any(EXCERPT_MARKER.fullmatch(line) for line in wanted)):
        raise DataError("Example quote is empty, oversized, or contains an excerpt marker")
    for start in range(len(lines) - len(wanted) + 1):
        selected = lines[start:start + len(wanted)]
        if selected == wanted:
            return "\n".join(selected)
    raise DataError("Example quote does not match consecutive lines of the cited snapshot")


def validate_example(example, pull, thread, links, *, records=None):
    if not isinstance(example, dict) or example.keys() != set(SIDES):
        raise DataError("Example needs reviewed and merged snapshots")
    reviewed, merged = object_id(thread.get("reviewed")), object_id(pull.get("merge"))
    if not reviewed or not merged or reviewed == merged:
        raise DataError("Example needs distinct reviewed and merged revisions")
    for side, revision in zip(SIDES, (reviewed, merged), strict=True):
        endpoint = example[side]
        if not isinstance(endpoint, dict) or endpoint.keys() != {"source", "path", "url", "excerpt"}:
            raise DataError("Invalid example snapshot")
        source, path, url, excerpt = (endpoint[key] for key in ("source", "path", "url", "excerpt"))
        if (not isinstance(source, str) or not re.fullmatch(rf"{side}-(?:lookup-)?\d+(?:-\d+)?", source)
                or not isinstance(path, str) or not path.isprintable() or "\\" in path
                or any(part in ("", ".", "..") for part in path.split("/"))
                or url != blob_url(pull["repo"], revision, path) or url not in links
                or excerpt is not None and (not isinstance(excerpt, str) or len(excerpt) > MAX_EXCERPT)):
            raise DataError("Example snapshot does not match a cited path and revision")
        if records is not None:
            record = records.get(source, {})
            if (record.get("path") != path or record.get("url") != url
                    or source_excerpt(record, excerpt) != excerpt):
                raise DataError("Example snapshot does not match the source evidence")
    before, after = (example[side] for side in SIDES)
    if before["excerpt"] == after["excerpt"] or (
        None in (before["excerpt"], after["excerpt"]) and before["path"] != after["path"]
    ):
        raise DataError("Example must show different code or a file added or removed at the same path")
    if records is not None and before["path"] == after["path"]:
        left, right = (records[endpoint["source"]] for endpoint in (before, after))
        if left["state"] == right["state"] == "text" and left["text"] == right["text"]:
            raise DataError("Example snapshots are identical")
    if not safe_payload(example):
        raise DataError("Example did not pass the public-data check")


def select_example(selection, pull, thread, ids, records):
    if not isinstance(selection, dict) or selection.keys() != set(SIDES):
        raise DataError("Select one reviewed and one merged excerpt")
    example = {}
    for side in SIDES:
        item = selection[side]
        if not isinstance(item, dict) or item.keys() != {"id", "quote"}:
            raise DataError("Select each excerpt by evidence ID and exact quote")
        source = item["id"]
        if not isinstance(source, str) or not source.startswith(side + "-") or source not in ids:
            raise DataError("Example uses an uncited or wrong-side evidence ID")
        record = records[source]
        example[side] = {"source": source, "path": record.get("path"), "url": record["url"],
                         "excerpt": source_excerpt(record, item["quote"])}
    validate_example(example, pull, thread, [records[key]["url"] for key in ids], records=records)
    return example


def render_example(example, thread):
    before, after = (example[side] for side in SIDES)
    lines = []
    if before["path"] != after["path"]:
        lines.extend((f"--- reviewed/{before['path']}", f"+++ merged/{after['path']}"))
    for sign, endpoint in (("-", before), ("+", after)):
        quote = endpoint["excerpt"]
        text = "[File absent]" if quote is None else quote or "[Empty file]"
        lines.extend(sign + line for line in text.split("\n"))
    return {"path": after["path"], "change": "\n".join(lines),
            "urls": [thread["url"], before["url"], after["url"]]}
