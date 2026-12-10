import json
import os
import re
import string
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

MAX_RERUNS = 2
REPORT_DAYS = 30
RUN_SEARCH_LIMIT = 1000
PAGE_SIZE = 100
REPORT_ROWS = 100
GITHUB_ACTIONS_BOT = "github-actions[bot]"
REQUIRED_STATUS_SUFFIX = "required-status-check"


class Actions:
    def __init__(self, repository: str):
        self.repository = repository

    def get(self, path: str, **query):
        return json.loads(self.request(path, **query))

    def request(self, path: str, method: str = "GET", **query) -> str:
        endpoint = f"repos/{self.repository}/actions/{path}"
        if query:
            endpoint += "?" + urlencode(query)
        return subprocess.run(
            ["gh", "api", "--method", method, endpoint],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ).stdout

    def pages(self, path: str, key: str, first_page: dict | None = None, **query) -> Iterator[dict]:
        page = 1
        response = first_page if first_page is not None else self.get(
            path, page=page, per_page=PAGE_SIZE, **query
        )
        while True:
            items = response[key]
            yield from items
            if len(items) < PAGE_SIZE:
                return
            page += 1
            response = self.get(path, page=page, per_page=PAGE_SIZE, **query)

    def workflow_runs(self, workflow: str, start: datetime, end: datetime) -> Iterator[dict]:
        path = f"workflows/{workflow}/runs"
        created = f"{start.isoformat()}..{end.isoformat()}"
        first_page = self.get(path, created=created, page=1, per_page=PAGE_SIZE)
        # GitHub caps filtered searches at 1,000 runs. Split the window before paging.
        if first_page["total_count"] >= RUN_SEARCH_LIMIT:
            if start == end:
                raise RuntimeError(f"Run search limit reached for {workflow} at {start.isoformat()}")
            middle = start + timedelta(seconds=int((end - start).total_seconds()) // 2)
            yield from self.workflow_runs(workflow, start, middle)
            yield from self.workflow_runs(workflow, middle + timedelta(seconds=1), end)
            return
        yield from self.pages(path, "workflow_runs", first_page, created=created)


def is_required_status(job: dict) -> bool:
    return job["name"].endswith(REQUIRED_STATUS_SUFFIX)


def is_current_failure(run: dict, attempt: int) -> bool:
    return (
        run["run_attempt"] == attempt
        and run["status"] == "completed"
        and run["conclusion"] == "failure"
    )


@dataclass(frozen=True)
class RetryResult:
    outcome: str
    message: str


def rerun_failed_jobs(api: Actions, run_id: int, attempt: int, failed_job_limit: int) -> RetryResult:
    label = f"Run {run_id}, attempt {attempt}"
    if attempt > MAX_RERUNS:
        return RetryResult("skipped", f"{label}: retry limit reached.")
    path = f"runs/{run_id}"
    if not is_current_failure(api.get(path), attempt):
        return RetryResult("skipped", f"{label}: no longer the latest completed failure.")

    failed = sum(
        job["conclusion"] == "failure" and not is_required_status(job)
        for job in api.pages(f"{path}/jobs", "jobs", filter="latest")
    )
    if failed == 0:
        return RetryResult("skipped", f"{label}: no eligible failed jobs.")
    if not is_current_failure(api.get(path), attempt):
        return RetryResult("skipped", f"{label}: run changed while checking its jobs.")
    if failed > failed_job_limit:
        return RetryResult(
            "failed-job-limit-exceeded",
            f"{label}: {failed} eligible failed jobs; expected 1 to {failed_job_limit}.",
        )

    api.request(f"{path}/rerun-failed-jobs", method="POST")
    return RetryResult(
        "rerun-requested", f"{label}: requested a retry for {failed} eligible failed jobs."
    )


@dataclass(frozen=True)
class Recovery:
    workflow_filename: str
    job: str
    run_id: int
    failed_job_id: int
    passed_job_id: int


def recoveries(api: Actions, workflow_filename: str, run: dict) -> Iterator[Recovery]:
    if run["run_attempt"] < 2:
        return
    path = f"runs/{run['id']}"
    jobs_by_attempt = defaultdict(list)
    for job in api.pages(f"{path}/jobs", "jobs", filter="all"):
        jobs_by_attempt[job["run_attempt"]].append(job)

    for number in sorted(jobs_by_attempt.keys() - {1}):
        previous = jobs_by_attempt.get(number - 1, ())
        current = jobs_by_attempt[number]
        previous_names = Counter(job["name"] for job in previous)
        current_names = Counter(job["name"] for job in current)
        failed = {
            job["name"]: job["id"]
            for job in previous
            if job["conclusion"] == "failure"
            and previous_names[job["name"]] == 1
            and not is_required_status(job)
        }
        passed = [
            job
            for job in current
            if job["conclusion"] == "success"
            and job["name"] in failed
            and current_names[job["name"]] == 1
        ]
        if not passed:
            continue
        attempt = api.get(f"{path}/attempts/{number}")
        actor = attempt["triggering_actor"]
        if not actor or actor["login"] != GITHUB_ACTIONS_BOT:
            continue
        for job in passed:
            yield Recovery(workflow_filename, job["name"], run["id"], failed[job["name"]], job["id"])


def summary_cell(value: str) -> str:
    return "".join(
        f"&#{ord(char)};" if char in string.punctuation else char
        for char in " ".join(value.split())
    )


def render_report(recoveries: Iterator[Recovery], repository: str) -> str:
    groups = defaultdict(list)
    for recovery in recoveries:
        groups[recovery.workflow_filename, recovery.job].append(recovery)

    lines = [
        "# CI flake report",
        "",
        f"Workflow runs started in the last {REPORT_DAYS} days. A recovery is a job that failed "
        "and then passed on a GitHub Actions bot retry of the same run.",
        "",
    ]
    if not groups:
        return "\n".join([*lines, "No jobs recovered on an automatic retry.", ""])

    lines += [
        "| Workflow file | Job | Recoveries | Recent examples |",
        "| --- | --- | ---: | --- |",
    ]
    ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
    for (workflow, job), events in ordered[:REPORT_ROWS]:
        examples = []
        for event in sorted(events, key=lambda e: (e.run_id, e.passed_job_id), reverse=True)[:3]:
            url = f"https://github.com/{repository}/actions/runs/{event.run_id}/job"
            examples.append(f"[Fail]({url}/{event.failed_job_id}) / [Pass]({url}/{event.passed_job_id})")
        lines.append(
            f"| {summary_cell(workflow)} | {summary_cell(job)} | {len(events)} | {'; '.join(examples)} |"
        )
    if len(ordered) > REPORT_ROWS:
        lines += ["", f"Showing the {REPORT_ROWS} most frequent of {len(ordered)} workflow/job pairs."]
    return "\n".join([*lines, ""])


def report(api: Actions, workflows: list[str], now: datetime) -> str:
    end = now.replace(microsecond=0)
    start = end - timedelta(days=REPORT_DAYS)
    return render_report(
        (
            recovery
            for workflow in workflows
            for run in api.workflow_runs(workflow, start, end)
            for recovery in recoveries(api, workflow, run)
        ),
        api.repository,
    )


def parse_workflows(value: str) -> list[str]:
    workflows = json.loads(value)
    if not isinstance(workflows, list) or not workflows or any(
        not isinstance(name, str) or not re.fullmatch(r"[\w.-]+\.ya?ml", name, re.ASCII)
        for name in workflows
    ):
        raise ValueError("workflows must be a nonempty JSON array of workflow filenames")
    return list(dict.fromkeys(workflows))


def main() -> None:
    api = Actions(os.environ["GITHUB_REPOSITORY"])
    command = sys.argv[1]
    if command == "rerun":
        limit = os.environ["FAILED_JOB_LIMIT"]
        if not limit.isdecimal() or int(limit) < 1:
            raise ValueError("failed-job-limit must be a positive integer")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        run = event["workflow_run"]
        result = rerun_failed_jobs(api, run["id"], run["run_attempt"], int(limit))
        print(result.message)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write(f"outcome={result.outcome}\n")
    elif command == "report":
        workflows = parse_workflows(os.environ["WORKFLOWS"])
        summary = report(api, workflows, datetime.now(UTC))
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
            output.write(summary)
    else:
        raise ValueError(f"Unknown command: {command}")


if __name__ == "__main__":
    main()
