import argparse
import json
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from itertools import chain, zip_longest
from pathlib import Path
from time import monotonic

from archive import Archive
from assessment import RETRIEVAL_VERSION
from config import collection_config
from copilot_model import AssessmentError, AssessmentSetupError, Copilot
from github_data import (BudgetExhausted, DataError, DeadlineExhausted, GitHub, RateLimitError, instant, run_command,
                         time_remaining)
from git_evidence import object_id
from model_trace import ModelTrace
from prepared import Evidence, json_bytes, prepare
from review_examples import example_body
from review_instructions import git
from scorecard import COMMAND_ERRORS, REPOS, assess_cached, identity, is_bot_pr_author, log
from shared_data import SHARED_REMOTE, SNAPSHOT_REF, RecordRejected, SharedData, check_record


SEED_REMOTE = "https://github.com/trask/otel-pr-review-metrics.git"
SEED_SHA = "a1e882d35cd3ef2a8c0dd9ec1a085b51363bf7c2"
BUNDLE_REF = "refs/heads/copilot-review-instructions-snapshot"
STAGING_REF = "refs/copilot-review-instructions/staged-data"
ASSESSOR = "gpt-6.2-sol"
LIVE_DAYS = 2
ADMISSION_SECONDS = 30 * 60
EARLY_RETRY_SECONDS = 300


def remote_tip(remote=SHARED_REMOTE):
    result = run_command(["git", "--no-pager", "ls-remote", "--exit-code", remote, SNAPSHOT_REF])
    if result.returncode == 2:
        return ""
    if result.returncode or not object_id(result.stdout.partition("\t")[0]):
        raise DataError(f"Could not read the review evidence data ref: {result.stderr.strip()}")
    return result.stdout.partition("\t")[0]


def open_snapshot(archive, expected, git_root, repositories):
    shared = SharedData(archive, repositories, ref=SNAPSHOT_REF, snapshot=True, retrieval_git_root=git_root,
                        remote=SHARED_REMOTE if expected else SEED_REMOTE)
    shared.load(expected or SEED_SHA)
    return shared


def capture_days(archive, start, today, max_backfill):
    live_start = max(start, today - timedelta(days=LIVE_DAYS - 1))
    for repo in REPOS:
        yield repo, live_start, today
    historical_end = live_start - timedelta(days=1)
    deferred = archive.collection_retries("backfill")

    def priority(repo, day):
        attempted_at = deferred.get((repo, day.isoformat()))
        return attempted_at is not None, attempted_at or 0, -day.toordinal()

    pending = {repo: sorted(archive.pending_days(repo, start, historical_end),
                            key=lambda day: priority(repo, day)) for repo in REPOS}
    for offset in range(max_backfill):
        for repo, days in pending.items():
            if offset < len(days):
                day = days[offset]
                yield repo, day, day


def eligible_pulls(archive, start, today):
    recent = max(start, today - timedelta(days=LIVE_DAYS - 1))
    for first, last in ((recent, today), (start, recent - timedelta(days=1))):
        for cohort in zip_longest(*(archive.pulls(repo, first, last, newest_first=True) for repo in REPOS)):
            for pull in cohort:
                if pull is None:
                    continue
                author = archive.db.execute(
                    "SELECT login, kind FROM pull_authors WHERE repo = ? AND number = ?",
                    (pull["repo"], pull["number"]),
                ).fetchone()
                if author is not None and pull["threads"] and not is_bot_pr_author(*author):
                    yield pull


def count_examples(pull, rows, stats):
    if not rows:
        return
    for thread, row in zip(pull["threads"], rows, strict=True):
        if identity(thread["author"], set(), set()) != "human" or not example_body(thread):
            continue
        if row["status"] == "addressed":
            key = "verified_human_examples" if row["example"] is not None else "unverifiable_human_examples"
            stats[key] += 1
        elif row["status"] == "unclear":
            stats["unclear_human_findings"] += 1


def assessment_queue(archive, model, start, today, *, settled_end=None):
    if settled_end is None:
        settled_end = today - timedelta(days=LIVE_DAYS)
    settled_days = max(0, (settled_end - start).days + 1)
    coverage = {
        repo: {
            "settled_capture_days": settled_days,
            "confirmed_capture_days": settled_days - len(archive.pending_days(repo, start, settled_end)),
            "prs_missing_author": len(archive.pending_authors(repo, start, today)),
            "eligible_prs": 0, "assessed_prs": 0, "pending_prs": 0,
            "verified_human_examples": 0, "unverifiable_human_examples": 0, "unclear_human_findings": 0,
            "oldest_pending_at": None, "oldest_pending_age_days": None,
        } for repo in REPOS
    }
    deferred = archive.collection_retries("assessments")
    fresh, retries = [], []
    for pull in eligible_pulls(archive, start, today):
        repo, number = pull["repo"], pull["number"]
        coverage[repo]["eligible_prs"] += 1
        bundle = archive.get_prepared(pull)
        saved, _ = assess_cached(archive, bundle, model, pull, None, False, RETRIEVAL_VERSION)
        if saved is not None:
            coverage[repo]["assessed_prs"] += 1
            count_examples(pull, saved, coverage[repo])
        elif (repo, str(number)) in deferred:
            retries.append(pull)
        else:
            fresh.append(pull)
    retries.sort(key=lambda pull: (deferred[pull["repo"], str(pull["number"])], pull["repo"], pull["number"]))
    return fresh, retries, coverage


def collect_batch(archive, args, start, today, git_root, *, admit_until, trace=None):
    def check_admission():
        if monotonic() >= admit_until:
            raise BudgetExhausted("30-minute collection admission window elapsed")

    github = GitHub(max_rate_wait=0, max_requests=args.max_requests, before_request=check_admission)
    failures = 0
    rejected_prs = []
    capture_pause = None

    def accept_pull(pull, day):
        path = SharedData.pull_file(pull["repo"], day.isoformat(), pull["number"])
        try:
            check_record(path, SharedData.text_record(pull), pull)
        except RecordRejected as error:
            log(f"Skipping PR record: {error}")
            log(f"::warning::PR record withheld: {path}")
            rejected_prs.append(path)
            return False
        return True

    def capture_for(repo, label, operation, *params, **kwargs):
        nonlocal failures
        try:
            check_admission()
            return operation(github, repo, *params, **kwargs)
        except (BudgetExhausted, RateLimitError):
            raise
        except COMMAND_ERRORS as error:
            log(f"{repo}: {label} failed: {error}")
            failures += 1
            return None

    try:
        for repo, first, last in capture_days(archive, start, today, args.max_backfill_days):
            added = capture_for(repo, f"capture for {first} to {last}", archive.capture,
                                first, last, today, accept_pull=accept_pull)
            if added is not None:
                log(f"{repo}: {first} to {last}, {added} new merged PRs")
        for repo in REPOS:
            capture_for(repo, "author capture", archive.capture_authors, start, today)
    except (BudgetExhausted, RateLimitError) as error:
        capture_pause = str(error)
        log(f"Capture paused: {error}")

    details = assess_batch(archive, args, start, today, git_root, check_admission=check_admission, trace=trace)
    details["failures"] += failures
    details["public_data_rejections"].update(pr_records=len(rejected_prs), pr_paths=rejected_prs)
    return dict(details, api_requests=github.requests, capture_pause=capture_pause)


def assess_batch(archive, args, start, end, git_root, *, deadline=None, settled_end=None,
                 check_admission=None, trace=None):
    failures = 0
    rejected_evidence = []
    assessment_pause = None
    prepared, attempted, completed = set(), set(), set()
    model = Copilot(ASSESSOR, deadline=deadline, max_requests=args.max_model_requests,
                    trace=trace, limit_request_time=deadline is not None)
    fresh, retries, coverage = assessment_queue(archive, model, start, end, settled_end=settled_end)
    resume = []
    retry_slice = None
    ordered = chain(
        ((pull, "fresh") for pull in fresh[:1]),
        ((pull, "early") for pull in retries[:1]),
        ((pull, "fresh") for pull in fresh[1:]),
        iter(resume),
        ((pull, "later") for pull in retries[1:]),
    )
    try:
        for pull, slot in ordered:
            repo, number = key = pull["repo"], pull["number"]
            if args.max_assessments is not None and len(attempted) >= args.max_assessments and key not in attempted:
                assessment_pause = "PR assessment attempt limit reached"
                continue
            attempting = False
            item_deadline = deadline
            try:
                if check_admission is not None:
                    check_admission()
                time_remaining(deadline)
                bundle = archive.get_prepared(pull)
                if (bundle is None and args.max_evidence is not None and len(prepared) >= args.max_evidence
                        and key not in prepared):
                    assessment_pause = "Evidence preparation attempt limit reached"
                    continue
                if slot == "early" and deadline is not None and len(fresh) > 1:
                    item_deadline = min(deadline, monotonic() + EARLY_RETRY_SECONDS)
                    if item_deadline < deadline:
                        retry_slice = {"repository": repo, "pr": number, "expired": False,
                                       "resumed": False, "completed": False}
                elif slot == "resume":
                    retry_slice["resumed"] = True
                model.deadline = item_deadline
                if bundle is None:
                    prepared.add(key)
                    attempting = True
                    bundle = prepare(pull, Evidence(git_root, pull, deadline=item_deadline))
                    check_record(f"{repo}#{number} prepared evidence", json_bytes(bundle), bundle)
                    archive.put_prepared(repo, number, bundle)
                time_remaining(item_deadline)
                attempted.add(key)
                attempting = True
                rows, created = assess_cached(archive, bundle, model, pull, args.work / "audit", True,
                                             RETRIEVAL_VERSION, git_root=git_root, deadline=item_deadline)
                if created:
                    completed.add(key)
                    coverage[repo]["assessed_prs"] += 1
                    count_examples(pull, rows, coverage[repo])
                    if slot in {"early", "resume"} and retry_slice is not None:
                        retry_slice["completed"] = True
                archive.clear_retry(repo, "assessments", number)
            except BudgetExhausted as error:
                if attempting:
                    archive.defer_retry(repo, "assessments", number)
                if (isinstance(error, DeadlineExhausted) and deadline is not None
                        and item_deadline < deadline and monotonic() < deadline):
                    retry_slice["expired"] = True
                    resume.append((pull, "resume"))
                    log(f"{repo}#{number}: early retry ran out of time; continuing with fresh PRs")
                    continue
                assessment_pause = str(error)
                log(f"Assessment paused: {error}")
                break
            except AssessmentSetupError as error:
                assessment_pause = "Assessment setup failed"
                log(f"Assessment setup failed: {error}")
                failures += 1
                break
            except RecordRejected as error:
                archive.defer_retry(repo, "assessments", number)
                log(f"::warning::{error}")
                if key in attempted:
                    failures += 1
                else:
                    rejected_evidence.append(f"{repo}#{number}")
            except COMMAND_ERRORS as error:
                if attempting:
                    archive.defer_retry(repo, "assessments", number)
                log(f"{repo}#{number}: evidence or assessment failed: {error}")
                failures += 1
            finally:
                model.deadline = deadline
    finally:
        try:
            model.close()
        except AssessmentError as error:
            log(f"Assessment shutdown failed: {error}")
            failures += 1
    for pull in chain(fresh, retries):
        if (pull["repo"], pull["number"]) in completed:
            continue
        stats = coverage[pull["repo"]]
        stats["pending_prs"] += 1
        merged = instant(pull["merged"]).astimezone(timezone.utc)
        if stats["oldest_pending_at"] is None or merged.isoformat() < stats["oldest_pending_at"]:
            stats["oldest_pending_at"] = merged.isoformat()
            stats["oldest_pending_age_days"] = (end - merged.date()).days
    return {"model_requests": model.requests, "prepared_attempts": len(prepared),
            "assessment_attempts": len(attempted), "completed_assessments": len(completed),
            "early_retry_slice": retry_slice,
            "assessment_pause": assessment_pause, "failures": failures,
            "public_data_rejections": {"prepared_evidence": len(rejected_evidence),
                                       "evidence_prs": rejected_evidence},
            "repositories": coverage}


def reassess_snapshot(args):
    path = args.work / "archive.sqlite3"
    if not path.is_file():
        raise DataError(f"Load a snapshot into {path} before reassessment")
    with closing(Archive(path)) as archive:
        details = assess_batch(archive, args, args.start, args.end, args.work / "git",
                               deadline=monotonic() + args.work_seconds, settled_end=args.end)
    print(json.dumps(dict(details, window=[args.start.isoformat(), args.end.isoformat()])))
    return int(bool(details["failures"]))


def export_snapshot(args, *, trace=None):
    admit_until = monotonic() + ADMISSION_SECONDS
    start, _ = collection_config()
    today = datetime.now(timezone.utc).date()
    expected = remote_tip()
    args.work.mkdir(parents=True, exist_ok=True)
    args.artifact.mkdir(parents=True, exist_ok=True)
    git_root = args.work / "git"
    with closing(Archive(args.work / "archive.sqlite3")) as archive:
        shared = open_snapshot(archive, expected, git_root, REPOS)
        details = collect_batch(archive, args, start, today, git_root, admit_until=admit_until, trace=trace)
        details["repository_snapshot_rejections"] = []

        def reject_repository(repo, error):
            log(f"Keeping the previous snapshot for {repo}: {error}")
            details["repository_snapshot_rejections"].append(repo)
            details["failures"] += 1

        shared.prepare_commit(STAGING_REF, include_assessments=True, on_rejected_repository=reject_repository)
        tree = git("rev-parse", f"{STAGING_REF}^{{tree}}").strip()
        if expected and tree == git("rev-parse", f"{expected}^{{tree}}").strip():
            print(json.dumps({**details, "updated": False}))
            return int(bool(details["failures"]))
        commit = git("commit-tree", tree, "-m", "Snapshot public PR review evidence").strip()
        git("update-ref", BUNDLE_REF, commit)
        git("bundle", "create", str(args.artifact / "data.bundle"), BUNDLE_REF)
        (args.artifact / "snapshot.json").write_text(
            json.dumps({"expected": expected, "revision": commit}) + "\n", encoding="utf-8")
    print(json.dumps({**details, "updated": True}))
    return int(bool(details["failures"]))


def publish_snapshot(artifact):
    metadata = json.loads((artifact / "snapshot.json").read_text(encoding="utf-8"))
    expected, revision = metadata["expected"], metadata["revision"]
    if (expected != "" and not object_id(expected)) or not object_id(revision):
        raise DataError("Invalid review evidence snapshot identity")
    bundle = str(artifact / "data.bundle")
    git("bundle", "verify", bundle)
    git("fetch", "--quiet", "--no-tags", bundle, f"{BUNDLE_REF}:{STAGING_REF}")
    if git("rev-list", "--parents", "-1", STAGING_REF).split() != [revision]:
        raise DataError("The metrics artifact does not contain its expected parentless snapshot")
    git("cat-file", "-e", f"{revision}:schema.json")
    git("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
        "push", f"--force-with-lease={SNAPSHOT_REF}:{expected}", SHARED_REMOTE, f"{revision}:{SNAPSHOT_REF}")
    if remote_tip() != revision:
        raise DataError("The published metrics snapshot could not be confirmed")
    print(revision)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("collect")
    snapshot.add_argument("--artifact", type=Path, required=True)
    snapshot.add_argument("--trace-file", type=Path, help="save the checked Copilot trace to this file")
    snapshot.add_argument("--max-requests", type=int, default=180)
    snapshot.add_argument("--max-backfill-days", type=int, default=3)
    reassess = commands.add_parser("reassess", help="reassess a staged archive without capture or publication")
    reassess.add_argument("--start", type=date.fromisoformat, required=True)
    reassess.add_argument("--end", type=date.fromisoformat, required=True)
    reassess.add_argument("--work-seconds", type=int, default=1500)
    for command in (snapshot, reassess):
        command.add_argument("--work", type=Path, required=True)
        command.add_argument("--max-evidence", type=int)
        command.add_argument("--max-assessments", type=int, default=25 if command is reassess else None)
        command.add_argument("--max-model-requests", type=int)
    publisher = commands.add_parser("publish")
    publisher.add_argument("--artifact", type=Path, required=True)
    args = parser.parse_args()
    if args.command in {"collect", "reassess"} and any(
        limit is not None and limit < 0 for limit in (
            args.max_evidence, args.max_assessments, args.max_model_requests,
        )
    ):
        parser.error("Assessment limits must be nonnegative")
    if args.command == "collect" and (args.max_backfill_days < 0 or args.max_requests < 1):
        parser.error("Collection budgets require nonnegative backfill days and a positive request limit")
    if args.command == "reassess":
        if args.work_seconds < 1:
            parser.error("Reassessment requires a positive time limit")
        if not args.start <= args.end <= datetime.now(timezone.utc).date() - timedelta(days=2):
            parser.error("Reassessment dates must be in order and no later than two UTC days before today")
    try:
        if args.command == "collect":
            if args.trace_file is None:
                return export_snapshot(args)
            with ModelTrace.temporary(args.trace_file) as trace:
                complete = False
                try:
                    result = export_snapshot(args, trace=trace)
                    complete = result == 0
                    return result
                finally:
                    trace.write_summary(complete=complete, operation="Collection")
        if args.command == "reassess":
            return reassess_snapshot(args)
        publish_snapshot(args.artifact)
    except COMMAND_ERRORS as error:
        log(f"Review evidence {args.command} stopped: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
