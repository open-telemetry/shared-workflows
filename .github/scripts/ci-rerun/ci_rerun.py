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
from urllib.parse import quote, urlencode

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
        return self._request(f"actions/{path}", method, **query)

    def repository_get(self, path: str, **query):
        return json.loads(self._request(path, **query))

    def _request(self, path: str, method: str = "GET", **query) -> str:
        endpoint = f"repos/{self.repository}/{path}"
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


def retry_target_skip_reason(api: Actions, run: dict) -> str | None:
    event = run.get("event")
    if event not in ("pull_request", "push"):
        return f"unsupported retry event {event!r}; cannot verify its live head."
    sha = run.get("head_sha")
    branch = run.get("head_branch")
    repository = run.get("head_repository") or {}
    if not sha or not branch or not repository.get("full_name"):
        return "missing head commit, branch, or repository; cannot verify its live head."

    try:
        if event == "pull_request":
            associations = run.get("pull_requests") or []
            if not associations:
                owner = (repository.get("owner") or {}).get("login")
                if not owner:
                    return "missing head repository owner; cannot find the pull request."
                associations = api.repository_get(
                    "pulls", state="open", head=f"{owner}:{branch}", per_page=2
                )
            if len(associations) != 1 or not associations[0].get("number"):
                return "cannot identify a unique open pull request."
            pull = api.repository_get(f"pulls/{associations[0]['number']}")
            head = pull.get("head") or {}
            if (
                pull.get("state") != "open"
                or head.get("ref") != branch
                or (head.get("repo") or {}).get("full_name") != repository["full_name"]
                or not head.get("sha")
            ):
                return "pull request is closed or its head cannot be verified."
            current_sha = head["sha"]
        else:
            if repository["full_name"] != api.repository:
                return "push repository does not match the retry repository."
            encoded_branch = quote(branch, safe="")
            # Workflow runs do not distinguish a branch push from a same-named tag push.
            tags = api.repository_get(f"git/matching-refs/tags/{encoded_branch}")
            if any(tag["ref"] == f"refs/tags/{branch}" for tag in tags):
                return "push ref matches a tag; cannot verify a branch push."
            current = api.repository_get(f"git/ref/heads/{encoded_branch}")
            current_sha = (current.get("object") or {}).get("sha")
            if current.get("ref") != f"refs/heads/{branch}" or not current_sha:
                return "branch head cannot be verified."
    except subprocess.CalledProcessError:
        return "GitHub API lookup failed; cannot verify the live head."

    if current_sha != sha:
        return "head commit is stale; the live PR or branch head has changed."
    return None


def rerun_failed_jobs(api: Actions, run_id: int, attempt: int, failed_job_limit: int) -> str:
    label = f"Run {run_id}, attempt {attempt}"
    if attempt > MAX_RERUNS:
        return f"{label}: retry limit reached."
    path = f"runs/{run_id}"
    if not is_current_failure(api.get(path), attempt):
        return f"{label}: no longer the latest completed failure."

    failed = sum(
        job["conclusion"] == "failure" and not is_required_status(job)
        for job in api.pages(f"{path}/jobs", "jobs", filter="latest")
    )
    if not 1 <= failed <= failed_job_limit:
        return f"{label}: {failed} eligible failed jobs; expected 1 to {failed_job_limit}."
    run = api.get(path)
    if not is_current_failure(run, attempt):
        return f"{label}: run changed while checking its jobs."
    reason = retry_target_skip_reason(api, run)
    if reason:
        return f"{label}: {reason}"

    api.request(f"{path}/rerun-failed-jobs", method="POST")
    return f"{label}: requested a retry for {failed} eligible failed jobs."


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
        print(rerun_failed_jobs(api, run["id"], run["run_attempt"], int(limit)))
    elif command == "report":
        workflows = parse_workflows(os.environ["WORKFLOWS"])
        summary = report(api, workflows, datetime.now(UTC))
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
            output.write(summary)
    else:
        raise ValueError(f"Unknown command: {command}")


if __name__ == "__main__":
    main()
