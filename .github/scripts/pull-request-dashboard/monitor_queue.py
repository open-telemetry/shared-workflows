from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TextIO

from queue_worker_client import QueueWorkerClient

LANES = {"live": 90, "maintenance": 180}
WORKFLOW = "pull-request-dashboard-monitor.yml"
LABEL = "dashboard-alert"
PROBE_STEPS = {f"Read {lane} queue stats": lane for lane in LANES}
READ_OUTCOMES = {"success", "failure"}
MAX_ISSUE_IDS = 600
ITEM_KEY = r"[A-Za-z0-9._-]+#(?:pr:[1-9][0-9]*|head:[a-f0-9]{40}|backfill|reminders)"
MARKER = re.compile(
    r"<!-- dashboard-alert:v1 (live|maintenance) (read|dead-letters)"
    r"((?: [0-9a-f]{64})*) -->"
)


class GitHub:
    def __init__(self) -> None:
        self.base = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}"
        self.token = os.environ["GH_TOKEN"]

    def request(self, path: str, method: str = "GET", data: Any = None) -> Any:
        request = urllib.request.Request(
            self.base + path,
            method=method,
            data=None if data is None else json.dumps(data).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "pull-request-dashboard-monitor",
            },
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            return None if response.status == 204 else json.load(response)

    def alert_issues(self) -> Iterator[dict[str, Any]]:
        page = 1
        while True:
            issues = self.request(
                f"/issues?state=all&labels={LABEL}&sort=created&direction=asc&per_page=100&page={page}"
            )
            yield from issues
            if len(issues) < 100:
                return
            page += 1


def timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("queue stats timestamp must be a string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("queue stats timestamp is not an ISO 8601 date") from None
    if parsed.tzinfo is None:
        raise ValueError("queue stats timestamp must include a time zone")
    return parsed


def validate_stats(stats: dict[str, Any]) -> None:
    for field in ("queued", "inflight", "deadLetters"):
        if type(stats.get(field)) is not int or stats[field] < 0:
            raise ValueError(f"queue stats must include a non-negative {field} count")
    if stats.get("executionMode") not in ("owned", "paused"):
        raise ValueError("queue stats must include the bridge execution mode")
    records = stats.get("deadLetterRecords")
    if not isinstance(records, list) or len(records) != stats["deadLetters"]:
        raise ValueError("queue stats must include a record for each retained dead letter")
    for record in records:
        validate_key(record, "deadKey", rf"{ITEM_KEY}@[1-9][0-9]*")
        if "requestId" not in record or (
            record["requestId"] is not None and
            (not isinstance(record["requestId"], str) or not record["requestId"])
        ):
            raise ValueError("dead-letter request ID must be a non-empty string or null")
        timestamp(record.get("failedAt"))
    failures = stats.get("longFailures")
    if not isinstance(failures, list):
        raise ValueError("queue stats must include the long failure list")
    for failure in failures:
        validate_key(failure, "itemKey", ITEM_KEY)
        if timestamp(failure.get("lastFailedAt")) < timestamp(failure.get("firstFailedAt")):
            raise ValueError("queue stats failure timestamps are out of order")
    dispatcher = stats.get("dispatcher")
    if not isinstance(dispatcher, dict) or dispatcher.get("phase") not in (
        "idle", "requested", "active",
    ):
        raise ValueError("queue stats must include the dispatcher phase")
    if dispatcher["phase"] == "active":
        timestamp(dispatcher.get("leaseExpiresAt"))
    if stats["oldestRunnableAt"] is not None:
        timestamp(stats["oldestRunnableAt"])


def validate_key(record: Any, field: str, pattern: str) -> None:
    key = record.get(field) if isinstance(record, dict) else None
    if not isinstance(key, str) or len(key) > 160 or not re.fullmatch(pattern, key):
        raise ValueError(f"queue stats contains an invalid {field}")


def previous_reads(
    github: GitHub, run_number: int, needed: set[str],
) -> dict[str, list[str]]:
    outcomes: dict[str, list[str]] = {lane: [] for lane in needed}
    pending = needed.copy()
    if not pending:
        return outcomes
    runs = github.request(
        f"/actions/workflows/{WORKFLOW}/runs?branch=main&status=completed&per_page=20"
    )["workflow_runs"]
    for run in sorted(runs, key=lambda run: run["run_number"], reverse=True):
        if run["run_number"] >= run_number:
            continue
        jobs = github.request(f"/actions/runs/{run['id']}/attempts/1/jobs")["jobs"]
        for job in jobs:
            for step in job.get("steps") or []:
                lane = PROBE_STEPS.get(step["name"])
                if lane in pending and step["conclusion"] in READ_OUTCOMES:
                    outcomes[lane].append(step["conclusion"])
                    if step["conclusion"] == "success" or len(outcomes[lane]) == 2:
                        pending.remove(lane)
        if not pending:
            break
    return outcomes


def managed_issues(issues: Iterator[dict[str, Any]]) -> list[tuple[dict[str, Any], str, str, list[str]]]:
    result = []
    for issue in issues:
        if "pull_request" in issue or issue["user"]["login"] != "github-actions[bot]":
            continue
        header = (issue["body"] or "").partition("\n")[0]
        if not header.startswith("<!-- dashboard-alert:"):
            continue
        marker = MARKER.fullmatch(header)
        if not marker:
            raise ValueError(f"invalid dashboard alert marker on issue #{issue['number']}")
        lane, kind, ids = marker.groups()
        result.append((issue, lane, kind, ids.split()))
    return result


def dead_letter_id(record: dict[str, Any]) -> str:
    identity = [record["deadKey"], record["requestId"]]
    if record["requestId"] is None:
        identity.append(record["failedAt"])
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def dead_letter_updates(
    lane: str, records: list[dict[str, Any]], issues: list[tuple[dict[str, Any], list[str]]],
    links: str,
) -> Iterator[tuple[int | None, str]]:
    reported = {key for _, ids in issues for key in ids}
    by_id = {
        dead_letter_id(record): record
        for record in sorted(records, key=lambda record: timestamp(record["failedAt"]), reverse=True)
    }
    new = [key for key in by_id if key not in reported]
    if not new:
        return
    open_issues = [(issue["number"], ids) for issue, ids in issues if issue["state"] == "open"]
    number, prior = max(open_issues, default=(None, []), key=lambda entry: entry[0])
    # Keep retained IDs on the open issue. Closed issues remain deduplication records.
    prior = [key for key in prior if key in by_id]
    while new:
        space = MAX_ISSUE_IDS - len(prior)
        if space > 0:
            ids = prior + new[:space]
            new = new[space:]
            included = set(ids)
            visible = [record for key, record in by_id.items() if key in included][:25]
            body = (
                f"<!-- dashboard-alert:v1 {lane} dead-letters {' '.join(ids)} -->\n\n"
                f"The {lane} dashboard queue has {len(ids)} retained dead letter(s) in this issue. "
                "The worker or lease recovery stopped retrying them.\n\n"
                + "\n".join(
                    f"- `{record['deadKey']}` at {timestamp(record['failedAt']).isoformat()}"
                    for record in visible
                )
                + (f"\n- {len(ids) - len(visible)} more." if len(ids) > len(visible) else "")
                + f"\n\n{links}\n"
            )
            yield number, body
        number, prior = None, []


def diagnostics(lane: str, stats: dict[str, Any], now: datetime) -> list[str]:
    lines = [
        f"{lane}: {stats['queued']} queued, {stats['inflight']} in flight, "
        f"{stats['deadLetters']} retained dead letters. Bridge: {stats['executionMode']}."
    ]
    if stats["executionMode"] == "paused":
        return lines
    failures = sorted(stats["longFailures"], key=lambda failure: timestamp(failure["firstFailedAt"]))
    if failures:
        lines.append(f"{lane}: {len(failures)} ongoing failure streak(s). Examples:")
        for failure in failures[:10]:
            first = timestamp(failure["firstFailedAt"]).isoformat()
            last = timestamp(failure["lastFailedAt"]).isoformat()
            lines.append(f"- `{failure['itemKey']}`: {first} to {last}")
    dispatcher = stats["dispatcher"]
    active = dispatcher["phase"] == "active" and timestamp(dispatcher["leaseExpiresAt"]) > now
    runnable = stats["oldestRunnableAt"]
    if not active and runnable and now - timestamp(runnable) >= timedelta(minutes=LANES[lane]):
        lines.append(
            f"{lane}: no active dispatcher at read time. "
            f"The oldest eligible queued work dates to {timestamp(runnable).isoformat()}."
        )
    return lines


def reconcile(
    github: GitHub, stats: dict[str, dict[str, Any]], outcomes: dict[str, str],
    run_number: int, run_url: str, dry_run: bool, summary: TextIO, assignee: str,
) -> None:
    now = datetime.now(timezone.utc)
    for lane, outcome in outcomes.items():
        lines = diagnostics(lane, stats[lane], now) if outcome == "success" else [
            f"{lane}: queue stats read {outcome}."
        ]
        summary.write("\n".join(lines) + "\n\n")

    issues = managed_issues(github.alert_issues())
    open_reads = {
        lane: issue["number"]
        for issue, lane, kind, _ in issues if kind == "read" and issue["state"] == "open"
    }
    history = previous_reads(github, run_number, {
        lane for lane, outcome in outcomes.items()
        if (outcome == "failure" and lane not in open_reads) or
        (outcome == "success" and lane in open_reads)
    })
    issue_setup_checked = False
    repository_url = run_url.partition("/actions/runs/")[0]
    links = (
        f"[Monitor run]({run_url}) | "
        f"[Triage steps]({repository_url}/blob/main/pull-request-dashboard/operations.md#queue-alerts)"
    )

    def write_alert(number: int | None, title: str, body: str) -> None:
        nonlocal issue_setup_checked
        action = f"Update issue #{number}" if number else "Open issue"
        summary.write(f"- {action}: {title}\n")
        if dry_run:
            summary.write("\n" + body.partition("\n\n")[2] + "\n")
            return
        if number is not None:
            github.request(f"/issues/{number}", "PATCH", {"body": body})
            return
        if not issue_setup_checked:
            github.request(f"/labels/{LABEL}")
            github.request(f"/assignees/{assignee}")
            issue_setup_checked = True
        issue = github.request("/issues", "POST", {
            "title": title, "body": body, "labels": [LABEL], "assignees": [assignee],
        })
        if LABEL not in {label["name"] for label in issue["labels"]}:
            raise RuntimeError(f"issue #{issue['number']} was created without the deduplication label")
        if assignee.casefold() not in {user["login"].casefold() for user in issue["assignees"]}:
            raise RuntimeError(f"issue #{issue['number']} was created without assignment to {assignee}")

    summary.write(f"### Alert reconciliation ({'dry run' if dry_run else 'issue mode'})\n\n")
    for lane, outcome in outcomes.items():
        recent = history.get(lane, [])
        if outcome == "failure" and lane not in open_reads and recent == ["failure", "failure"]:
            write_alert(None, f"Dashboard monitor can't read {lane} queue stats", (
                f"<!-- dashboard-alert:v1 {lane} read -->\n\n"
                f"Three consecutive probes could not read the {lane} queue. "
                "This does not establish that the dashboard is down.\n\n"
                f"{links}\n"
            ))
        if outcome != "success":
            continue
        if lane in open_reads and recent[:1] == ["success"]:
            number = open_reads[lane]
            summary.write(f"- Close issue #{number}: two successful {lane} reads\n")
            if not dry_run:
                github.request(f"/issues/{number}", "PATCH", {"state": "closed"})

        lane_issues = [
            (issue, ids) for issue, issue_lane, kind, ids in issues
            if issue_lane == lane and kind == "dead-letters"
        ]
        for number, body in dead_letter_updates(
            lane, stats[lane]["deadLetterRecords"], lane_issues, links,
        ):
            write_alert(number, f"Dashboard {lane} queue dead letters", body)


def main() -> None:
    parser = argparse.ArgumentParser(description="Monitor the dashboard queue.")
    commands = parser.add_subparsers(dest="command", required=True)
    probe = commands.add_parser("probe")
    probe.add_argument("lane", choices=LANES)
    probe.add_argument("output", type=Path)
    alerts = commands.add_parser("reconcile")
    alerts.add_argument("directory", type=Path)
    alerts.add_argument("mode", choices=("dry-run", "issues"))
    args = parser.parse_args()

    if args.command == "probe":
        client = QueueWorkerClient(os.environ["PR_DASHBOARD_QUEUE_ENDPOINT"], lane=args.lane)
        stats = client.call("stats")
        validate_stats(stats)
        args.output.write_text(json.dumps(stats), encoding="utf-8")
        return

    outcomes = {lane: os.environ[f"{lane.upper()}_READ"] for lane in LANES}
    stats = {
        lane: json.loads((args.directory / f"{lane}-queue-stats.json").read_text(encoding="utf-8"))
        for lane, outcome in outcomes.items() if outcome == "success"
    }
    repository_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
    run_url = f"{repository_url}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        reconcile(GitHub(), stats, outcomes, int(os.environ["GITHUB_RUN_NUMBER"]),
                  run_url, args.mode == "dry-run", summary, os.environ["ALERT_ASSIGNEE"])


if __name__ == "__main__":
    main()
