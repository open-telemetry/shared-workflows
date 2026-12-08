import argparse
import json
import logging
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path
from subprocess import TimeoutExpired
from time import monotonic

from archive import Archive, encode
from github_data import BudgetExhausted, DataError, blob_url, time_remaining
from git_evidence import CommitUnavailable, object_id
from prepared import Evidence
from public_data import safe_payload


EXAMPLE_VERSION = 1


def validate_examples(pull, assessment, value):
    def invalid():
        raise DataError(f"Invalid saved fix examples for {pull['repo']}#{pull['number']}")

    if (not isinstance(value, dict) or set(value) != {"version", "input_digest", "evidence_digest", "threads"}
            or type(value["version"]) is not int or value["version"] != EXAMPLE_VERSION
            or value["input_digest"] != assessment["input_digest"]
            or value["evidence_digest"] != assessment["evidence_digest"]
            or not isinstance(value["threads"], list)):
        invalid()
    eligible = {thread["id"]: thread for thread, row in zip(pull["threads"], assessment["threads"], strict=True)
                if row["status"] == "addressed"}
    seen = set()
    for row in value["threads"]:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or row["id"] not in eligible or row["id"] in seen):
            invalid()
        seen.add(row["id"])
        if not isinstance(row.get("status"), str) or row["status"] not in {"changed", "unchanged", "unverifiable"}:
            invalid()
        if row["status"] != "changed":
            if set(row) != {"id", "status"}:
                invalid()
            continue
        if set(row) != {"id", "status", "example", "verification", "citations"}:
            invalid()
        example, proof = row["example"], row["verification"]
        thread = eligible[row["id"]]
        citations = next(item["evidence"] for item in assessment["threads"] if item["id"] == row["id"])
        if row["citations"] != citations:
            invalid()
        if (not isinstance(example, dict) or set(example) != {"path", "change", "urls"}
                or not isinstance(example["change"], str) or not example["change"].strip()
                or not isinstance(example["urls"], list) or not isinstance(proof, dict)
                or set(proof) != {"method", "reviewed", "merged"}
                or not isinstance(proof["method"], str) or proof["method"] not in {"snapshots", "git"}):
            invalid()
        urls = []
        for label, revision in (("reviewed", thread["reviewed"]), ("merged", pull["merge"])):
            endpoint = proof[label]
            if (not isinstance(endpoint, dict) or set(endpoint) != {"revision", "path", "url", "state"}
                    or not object_id(revision) or endpoint["revision"] != revision
                    or not isinstance(endpoint["path"], str)
                    or any(part in {"", ".", ".."} for part in endpoint["path"].split("/"))
                    or "\\" in endpoint["path"] or not endpoint["path"].isprintable()
                    or endpoint["url"] != blob_url(pull["repo"], revision, endpoint["path"])):
                invalid()
            state = endpoint["state"]
            if proof["method"] == "snapshots":
                if (not isinstance(state, dict) or not isinstance(state.get("state"), str)
                        or state["state"] not in {"absent", "text"}
                        or set(state) != ({"state", "text"} if state["state"] == "text" else {"state"})
                        or state["state"] == "text" and not isinstance(state["text"], str)):
                    invalid()
            elif state is not None and (
                not isinstance(state, list) or len(state) != 3 or any(not isinstance(item, str) for item in state)
                or state[0] not in {"100644", "100755", "120000"}
                or state[1] != "blob" or not object_id(state[2])
            ):
                invalid()
            urls.append(endpoint["url"])
        if (example["path"] != proof["merged"]["path"] or example["urls"][:3] != [thread["url"], *urls]
                or any(not isinstance(url, str) or url not in citations for url in example["urls"][3:])
                or len(example["urls"]) != len(set(example["urls"]))):
            invalid()
        if (proof["reviewed"]["path"] == proof["merged"]["path"]
                and proof["reviewed"]["state"] == proof["merged"]["state"]):
            invalid()
    if not safe_payload(value):
        invalid()
    return value


def saved_examples(archive, pull, assessment):
    value = archive.get_judgment(pull["repo"], pull["number"], "examples", assessment["input_digest"])
    return validate_examples(pull, assessment, value) if value is not None else None


def fix_survives(source, reviewed, merged, old, new, fix):
    parent = source.git.parent(fix)
    if parent is None:
        return False
    endpoints = ((reviewed, old), (merged, new))
    entries = [source.git.tree_entry(revision, path)
               for revision, path in (*endpoints, (parent, old), (fix, old))]
    if any(entry is None or entry[0] not in {"100644", "100755"} or entry[1] != "blob" for entry in entries):
        return False
    reviewed_blob, merged_blob, before, after = (entry[2] for entry in entries)
    if before == after or (reviewed_blob, merged_blob) != (before, after):
        return False
    for revision, path in endpoints:
        content = source.git.file(revision, path)
        if content is None or b"\0" in content:
            return False
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            logging.warning("Cannot verify cited fix across a rename with non-UTF-8 text: %s -> %s", old, new)
            return False
    return True


def example_proof(bundle, pull, thread, example, source):
    from review_instructions import cited_paths

    old_paths = cited_paths(pull["repo"], thread["reviewed"], example["urls"])
    old = next(iter(old_paths))
    new = example["path"]
    urls = [blob_url(pull["repo"], revision, path)
            for revision, path in ((thread["reviewed"], old), (pull["merge"], new))]
    records = {record["url"]: record for index in bundle["threads"][thread["id"]]["records"].values()
               if (record := bundle["records"][index])["url"] in urls}
    snapshots = [records.get(url, {}) for url in urls]
    states = [{key: record[key] for key in ("state", "text") if key in record} for record in snapshots]
    archived = (all(record.get("state") in {"absent", "text"} for record in snapshots)
                and (old != new or states[0] != states[1]))
    if not archived:
        states = [list(entry) if entry is not None else None for revision, path in
                  ((thread["reviewed"], old), (pull["merge"], new))
                  for entry in [source.git.tree_entry(revision, path)]]
        if (any(entry is not None and entry[1] != "blob" for entry in states)
                or old == new and states[0] == states[1]):
            logging.warning("Unsupported or unchanged Git proof for %s", thread["url"])
            return None
    proof = {"method": "snapshots" if archived else "git"}
    for label, revision, path, url, state in zip(
        ("reviewed", "merged"), (thread["reviewed"], pull["merge"]), (old, new), urls, states, strict=True
    ):
        proof[label] = {"revision": revision, "path": path, "url": url, "state": state}
    return proof


def build_example(bundle, pull, thread, decision, source):
    from review_instructions import cited_paths, paired_change

    example, status = paired_change(bundle, pull, thread, decision, evidence=source, strict=True)
    if example is None and status == "unverifiable":
        before = cited_paths(pull["repo"], thread["reviewed"], decision["evidence"])
        cited_fixes = {}
        commit_prefix = f"https://github.com/{pull['repo']}/commit/"
        for index in bundle["threads"][thread["id"]]["records"].values():
            record = bundle["records"][index]
            url = record["url"]
            if url not in decision["evidence"] or not url.startswith(commit_prefix):
                continue
            if fix := object_id(url[len(commit_prefix):]):
                for patch in record.get("patches", ()):
                    if patch.get("patch"):
                        cited_fixes.setdefault(patch["path"], []).append(fix)
        if before.keys() & cited_fixes:
            renames = source.git.renames(thread["reviewed"], pull["merge"], ())
            for old, new, _ in renames:
                if old not in before:
                    continue
                for fix in cited_fixes.get(old, ()):
                    try:
                        survives = fix_survives(source, thread["reviewed"], pull["merge"], old, new, fix)
                    except CommitUnavailable as error:
                        logging.warning("Cited rename evidence unavailable for %s: %s", thread["url"], error)
                        continue
                    if survives:
                        links = [before[old], blob_url(pull["repo"], pull["merge"], new)]
                        example, status = paired_change(bundle, pull, thread, {"evidence": links},
                                                        evidence=source, strict=True)
                        break
                if example is not None:
                    break
    if example is None:
        return {"id": thread["id"], "status": status}
    try:
        proof = example_proof(bundle, pull, thread, example, source)
    except CommitUnavailable as error:
        logging.warning("Archived commit unavailable for %s: %s", thread["url"], error)
        example, _ = paired_change(bundle, pull, thread, decision, snapshots_only=True)
        if example is None:
            return {"id": thread["id"], "status": "unverifiable"}
        proof = example_proof(bundle, pull, thread, example, source)
    if proof is None:
        return {"id": thread["id"], "status": "unverifiable"}
    urls = [proof[label]["url"] for label in ("reviewed", "merged")]
    return {
        "id": thread["id"], "status": "changed",
        "example": dict(example, urls=list(dict.fromkeys([thread["url"], *urls, *decision["evidence"]]))),
        "verification": proof, "citations": decision["evidence"],
    }


def capture_examples(archive, pull, assessment, bundle, git_root, *, deadline=None, retry_unverifiable=False):
    value = saved_examples(archive, pull, assessment) or {
        "version": EXAMPLE_VERSION, "input_digest": assessment["input_digest"],
        "evidence_digest": assessment["evidence_digest"], "threads": [],
    }
    rows = {row["id"]: row for row in value["threads"]}
    source = None
    for thread, decision in zip(pull["threads"], assessment["threads"], strict=True):
        if decision["status"] != "addressed":
            continue
        previous = rows.get(thread["id"])
        if previous is not None and not (retry_unverifiable and previous["status"] == "unverifiable"):
            continue
        time_remaining(deadline)
        if source is None:
            source = Evidence(git_root, pull, deadline=deadline)
        try:
            row = build_example(bundle, pull, thread, decision, source)
        except BudgetExhausted:
            raise
        except CommitUnavailable as error:
            logging.warning("Archived commit unavailable for %s: %s", thread["url"], error)
            row = {"id": thread["id"], "status": "unverifiable"}
        except (DataError, UnicodeError, TimeoutExpired) as error:
            logging.warning("Could not capture fix example for %s: %s", thread["url"], error)
            # Leave transient failures pending so the next run can resume.
            continue
        candidate = {**value, "threads": list({**rows, thread["id"]: row}.values())}
        from shared_data import RecordRejected, SharedData, check_record
        try:
            check_record(thread["url"], SharedData.text_record(candidate), candidate)
        except RecordRejected as error:
            logging.warning("Fix example withheld for %s: %s", thread["url"], error)
            continue
        try:
            validate_examples(pull, assessment, candidate)
        except DataError as error:
            logging.warning("Fix example rejected for %s: %s", thread["url"], error)
            continue
        rows[thread["id"]] = row
        value = candidate
        with archive.db:
            archive.db.execute("INSERT OR REPLACE INTO judgments VALUES (?, ?, 'examples', ?, ?)",
                                (pull["repo"], pull["number"], assessment["input_digest"], encode(value)))
    return value


def backfill(archive, pulls, git_root, *, deadline=None, retry_unverifiable=False):
    from review_instructions import saved_review
    from scorecard import COMMAND_ERRORS

    counts = Counter()
    gaps = []
    paused = None
    deferred = archive.collection_retries("examples")
    pulls = sorted(pulls, key=lambda pull: (
        (pull["repo"], str(pull["number"])) in deferred,
        deferred.get((pull["repo"], str(pull["number"])), 0),
    ))
    for pull in pulls:
        try:
            assessment, bundle = saved_review(archive, pull)
            if assessment is None:
                counts["unassessed_prs"] += 1
                continue
            value = capture_examples(archive, pull, assessment, bundle, git_root, deadline=deadline,
                                     retry_unverifiable=retry_unverifiable)
            rows = {row["id"]: row for row in value["threads"]}
            missing = False
            for thread, decision in zip(pull["threads"], assessment["threads"], strict=True):
                if decision["status"] != "addressed":
                    continue
                status = rows.get(thread["id"], {}).get("status", "missing")
                counts[status] += 1
                missing |= status == "missing"
                if status != "changed":
                    gaps.append({"url": thread["url"], "status": status})
            if missing:
                archive.defer_retry(pull["repo"], "examples", pull["number"])
            else:
                archive.clear_retry(pull["repo"], "examples", pull["number"])
        except BudgetExhausted as error:
            archive.defer_retry(pull["repo"], "examples", pull["number"])
            paused = str(error)
            break
        except COMMAND_ERRORS as error:
            logging.warning("Could not backfill fix examples for %s#%s: %s", pull["repo"], pull["number"], error)
            archive.defer_retry(pull["repo"], "examples", pull["number"])
            counts["failed_prs"] += 1
            gaps.append({"url": f"https://github.com/{pull['repo']}/pull/{pull['number']}", "status": "error"})
    return {"counts": dict(counts), "gaps": gaps, "pause": paused}


def main():
    parser = argparse.ArgumentParser(description="Backfill fix examples locally without models or publication.")
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--git-root", required=True, type=Path)
    parser.add_argument("--repo", required=True, action="append")
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--work-seconds", type=int, default=1500)
    parser.add_argument("--retry-unverifiable", action="store_true")
    args = parser.parse_args()
    if args.start > args.end or args.work_seconds < 1:
        parser.error("Use ordered inclusive UTC dates and a positive time budget")
    with closing(Archive(args.archive)) as archive:
        pulls = (pull for repo in args.repo for pull in archive.pulls(repo, args.start, args.end))
        result = backfill(archive, pulls, args.git_root, deadline=monotonic() + args.work_seconds,
                          retry_unverifiable=args.retry_unverifiable)
    print(json.dumps(result, indent=2))
    return int(bool(result["pause"] or result["gaps"]))


if __name__ == "__main__":
    raise SystemExit(main())
