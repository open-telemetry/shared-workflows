from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from email.utils import parsedate_to_datetime
from fnmatch import fnmatchcase
from typing import Any, Callable, TypeVar
from urllib.parse import quote, urlparse


GH_RETRY_ATTEMPTS = 4
GH_RETRY_DELAY_SECONDS = 1.5
DEFAULT_OWNER = "open-telemetry"
COPILOT_REVIEWER_BOT_ID = "BOT_kgDOCnlnWA"
CODE_SCANNING_APP_ID = 57789  # github-advanced-security
GITHUB_ACTIONS_APP_ID = 15368


REQUEST_COPILOT_REVIEW_MUTATION = """
mutation($pullRequestId: ID!, $botId: ID!) {
    requestReviews(input: {
        pullRequestId: $pullRequestId
        botIds: [$botId]
        union: true
    }) {
        pullRequest {
            id
            headRefOid
        }
    }
}
"""


def normalize_repo(repo: str) -> str:
    return repo if "/" in repo else f"{DEFAULT_OWNER}/{repo}"


def repo_state_key(repo: str) -> str:
    return normalize_repo(repo).split("/", 1)[1]


class TransientGhError(RuntimeError):
    pass


class GhNotFoundError(RuntimeError):
    pass


class GhProcessStartError(RuntimeError):
    pass


class GhCommandError(RuntimeError):
    def __init__(self, message: str, *, stderr: str = "", stdout: str = "") -> None:
        super().__init__(message)
        self.stderr = stderr
        self.stdout = stdout


class GhQuotaError(GhCommandError):
    def __init__(
        self, message: str = "GitHub API quota exceeded", *,
        retry_after_seconds: float | None = None, stderr: str = "", stdout: str = "",
    ) -> None:
        super().__init__(message, stderr=stderr, stdout=stdout)
        self.retry_after_seconds = retry_after_seconds


class CopilotReviewRequestRejected(RuntimeError):
    pass


class GhReadOnlyConversationError(GhCommandError):
    pass


class GhGraphQLNodeNotFoundError(GhCommandError):
    def __init__(
        self, message: str, node_id: str, *, stderr: str = "", stdout: str = "",
    ) -> None:
        super().__init__(message, stderr=stderr, stdout=stdout)
        self.node_id = node_id


_RETRYABLE_GH_ERROR_FRAGMENTS = (
    "http 499",
    "http 5",
    "gateway timeout",
    "graphql: something went wrong while executing your query",
    "timeout",
    "temporarily unavailable",
    "connection reset",
    "connection refused",
    "error connecting to api.github.com",
    "x509: certificate is not valid for any names, but wanted to match api.github.com",
)


def is_retryable_gh_error(stderr: str) -> bool:
    text = stderr.lower()
    return any(fragment in text for fragment in _RETRYABLE_GH_ERROR_FRAGMENTS)


def sleep_for_retry(attempt: int) -> None:
    time.sleep(GH_RETRY_DELAY_SECONDS * (attempt + 1))


_T = TypeVar("_T")


def _quota_recovery_enabled() -> bool:
    return os.environ.get("PR_DASHBOARD_QUOTA_RECOVERY") == "true"


_HTTP_HEADERS = re.compile(
    r"HTTP/\d(?:\.\d)? ([1-5]\d\d)[^\r\n]*\r?\n"
    r"((?:[!#$%&'*+.^_`|~0-9A-Za-z-]+:[^\r\n]*\r?\n)*)\r?\n"
)


def _extract_gh_headers(stdout: str, slurp: bool) -> tuple[str, int | None, dict[str, str]]:
    """Remove gh --include headers at page boundaries, retaining only the last page."""
    position = 1 if slurp and stdout.startswith("[") else 0
    removed: list[tuple[int, int]] = []
    status = None
    headers: dict[str, str] = {}
    decoder = json.JSONDecoder()
    while True:
        match = _HTTP_HEADERS.match(stdout, position)
        if not match:
            break
        removed.append((position, match.end()))
        status = int(match.group(1))
        headers = {}
        for line in match.group(2).splitlines():
            name, value = line.split(":", 1)
            key = name.lower()
            headers[key] = value.strip() if key not in headers else ""
        position = match.end()
        if not slurp:
            break
        try:
            _, position = decoder.raw_decode(stdout, position)
        except json.JSONDecodeError:
            break
        while position < len(stdout) and stdout[position].isspace():
            position += 1
        if position >= len(stdout) or stdout[position] != ",":
            break
        position += 1
        while position < len(stdout) and stdout[position].isspace():
            position += 1
    for start, end in reversed(removed):
        stdout = stdout[:start] + stdout[end:]
    return stdout, status, headers


def _retry_after_seconds(headers: dict[str, str]) -> float | None:
    value = headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]{1,12}", value):
        return float(value)
    if value:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is not None:
                return max(0.0, date.timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    reset = headers.get("x-ratelimit-reset", "")
    if headers.get("x-ratelimit-remaining") == "0" and re.fullmatch(r"[0-9]{1,12}", reset):
        return max(0.0, float(reset) - time.time())
    return None


def _graphql_rate_limited(stdout: str) -> bool:
    try:
        response = json.loads(stdout)
    except json.JSONDecodeError:
        return False
    errors = response.get("errors") if isinstance(response, dict) else None
    return isinstance(errors, list) and any(
        isinstance(error, dict) and error.get("type") == "RATE_LIMITED"
        for error in errors
    )


def _is_quota_failure(
    cmd: list[str], stderr: str, stdout: str, status: int | None, headers: dict[str, str],
) -> bool:
    if re.fullmatch(
        r"gh: API rate limit already exceeded for installation ID [0-9]+\.?(?: \(HTTP 403\))?",
        stderr,
    ):
        return True
    if cmd[1:3] == ["api", "graphql"] and _graphql_rate_limited(stdout):
        return True
    return status == 429 or status == 403 and (
        _retry_after_seconds({"retry-after": headers.get("retry-after", "")}) is not None
        or headers.get("x-ratelimit-remaining") == "0"
    )


def _run_gh_process(
    cmd: list[str],
    env: dict[str, str] | None,
    input_text: str | None,
) -> subprocess.CompletedProcess[str]:
    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, ValueError) as error:
        raise GhProcessStartError(f"Could not start gh: {error}") from error
    with process:
        try:
            stdout, stderr = process.communicate(input=input_text)
        except BaseException:
            process.kill()
            raise
        return subprocess.CompletedProcess(cmd, process.wait(), stdout, stderr)


def _run_gh(
    cmd: list[str],
    token: str | None,
    input_text: str | None,
    allowed_exit_codes: frozenset[int] | set[int],
    parse_stdout: Callable[[str], _T],
    *,
    retry: bool = True,
    graphql_operation: str | None = None,
) -> _T:
    env = {**os.environ, "GH_TOKEN": token} if token else None
    command_name = f"gh api graphql ({graphql_operation})" if graphql_operation else " ".join(cmd)
    capture_headers = _quota_recovery_enabled() and cmd[:2] == ["gh", "api"]
    process_cmd = [*cmd, "--include"] if capture_headers else cmd
    last_stderr = ""
    attempts = GH_RETRY_ATTEMPTS if retry else 1
    for attempt in range(attempts):
        cost = None
        try:
            proc = _run_gh_process(process_cmd, env, input_text)
            status, headers = None, {}
            if capture_headers:
                stdout, status, headers = _extract_gh_headers(
                    proc.stdout, "--slurp" in cmd,
                )
                proc = subprocess.CompletedProcess(cmd, proc.returncode, stdout, proc.stderr)
            if (
                capture_headers and proc.returncode == 0
                and cmd[1:3] == ["api", "graphql"]
                and _graphql_rate_limited(proc.stdout)
            ):
                raise GhQuotaError(
                    retry_after_seconds=_retry_after_seconds(headers),
                    stderr=proc.stderr.strip(), stdout=proc.stdout,
                )
            if proc.returncode in allowed_exit_codes:
                parsed = parse_stdout(proc.stdout)
                if graphql_operation is not None:
                    cost = _graphql_cost(parsed)
                return parsed
        except json.JSONDecodeError as error:
            if attempt == attempts - 1:
                message = f"{command_name} returned invalid JSON after {attempts} attempts: {error}"
                raise TransientGhError(message) from error
        else:
            last_stderr = proc.stderr.strip()
            if capture_headers and _is_quota_failure(cmd, last_stderr, proc.stdout, status, headers):
                raise GhQuotaError(
                    retry_after_seconds=_retry_after_seconds(
                        headers if status in (403, 429) or cmd[1:3] == ["api", "graphql"] else {},
                    ),
                    stderr=last_stderr, stdout=proc.stdout,
                )
            if attempt == attempts - 1 or not is_retryable_gh_error(last_stderr):
                break
        finally:
            if graphql_operation is not None:
                value = cost if cost is not None else "unavailable"
                sys.stderr.write(f"GitHub GraphQL operation={graphql_operation} cost={value}\n")
        sleep_for_retry(attempt)
    message = f"{command_name} failed: {last_stderr}"
    if is_retryable_gh_error(last_stderr):
        raise TransientGhError(message)
    if last_stderr.strip().lower() == "gh: not found (http 404)":
        raise GhNotFoundError(message)
    read_only_message = "pull request is archived and its conversation is read-only."
    if cmd[1:3] == ["api", "graphql"]:
        try:
            response = json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise GhCommandError(message, stderr=last_stderr, stdout=proc.stdout) from None
        errors = response.get("errors") if isinstance(response, dict) else None
        if isinstance(errors, list) and len(errors) == 1:
            error = errors[0]
            if isinstance(error, dict):
                error_message = error.get("message") or ""
                if error_message.lower() == read_only_message:
                    raise GhReadOnlyConversationError(
                        message, stderr=last_stderr, stdout=proc.stdout,
                    )
                if error.get("type") == "NOT_FOUND":
                    match = re.fullmatch(
                        r"Could not resolve to a node with the global id of '([^']+)'\.",
                        error_message,
                    )
                    if match:
                        raise GhGraphQLNodeNotFoundError(
                            message, match[1], stderr=last_stderr, stdout=proc.stdout,
                        )
    elif last_stderr.lower() == f"gh: {read_only_message} (http 403)":
        raise GhReadOnlyConversationError(message, stderr=last_stderr, stdout=proc.stdout)
    raise GhCommandError(message, stderr=last_stderr, stdout=proc.stdout)


def run_gh(
    cmd: list[str],
    token: str | None = None,
    input_text: str | None = None,
    allowed_exit_codes: frozenset[int] | set[int] = frozenset({0}),
) -> str:
    return _run_gh(cmd, token, input_text, allowed_exit_codes, lambda stdout: stdout)


def run_gh_json(
    cmd: list[str],
    token: str | None = None,
    input_text: str | None = None,
    *,
    retry: bool = True,
    graphql_operation: str | None = None,
) -> Any:
    return _run_gh(
        cmd,
        token,
        input_text,
        frozenset({0}),
        lambda stdout: json.loads(stdout or "null"),
        retry=retry,
        graphql_operation=graphql_operation,
    )


def gh_api(path: str, paginate: bool = False, token: str | None = None) -> Any:
    cmd = ["gh", "api", "-H", "Accept: application/vnd.github+json"]
    if paginate:
        cmd += ["--paginate", "--slurp"]
    cmd.append(path)
    data = run_gh_json(cmd, token=token)
    if paginate and isinstance(data, list):
        flat: list[Any] = []
        for page in data:
            if isinstance(page, list):
                flat.extend(page)
            else:
                flat.append(page)
        return flat
    return data


def _copilot_request_rejected_response(response: Any) -> bool:
    if not isinstance(response, dict):
        return False
    data = response.get("data") or {}
    if isinstance(data, dict) and data.get("requestReviews") is not None:
        return False
    errors = response.get("errors")
    return (
        isinstance(errors, list)
        and bool(errors)
        and all(
            isinstance(error, dict)
            and error.get("type") in (
                "FORBIDDEN", "UNAUTHORIZED", "NOT_FOUND", "UNPROCESSABLE",
                "GRAPHQL_VALIDATION_FAILED",
            )
            for error in errors
        )
    )


def request_copilot_review(pull_request_id: str, token: str | None = None) -> str:
    # A transport failure can follow acceptance, so mutations are not retried
    # internally. The caller persists an attempt before sending it.
    try:
        response = gh_graphql(
            REQUEST_COPILOT_REVIEW_MUTATION,
            {
                "pullRequestId": pull_request_id,
                "botId": COPILOT_REVIEWER_BOT_ID,
            },
            token=token,
            operation="request_copilot_review",
            retry=False,
        )
    except (GhNotFoundError, GhProcessStartError) as error:
        raise CopilotReviewRequestRejected(str(error)) from error
    except GhCommandError as error:
        try:
            response = json.loads(error.stdout)
        except json.JSONDecodeError:
            response = None
        if (
            re.search(r"\bhttp (400|401|403|404|405|422)\b", error.stderr, re.IGNORECASE)
            or _copilot_request_rejected_response(response)
        ):
            raise CopilotReviewRequestRejected(str(error)) from error
        raise
    if _copilot_request_rejected_response(response):
        raise CopilotReviewRequestRejected(
            f"GitHub rejected the Copilot review request: {response['errors']}"
        )
    data = response.get("data") if isinstance(response, dict) else None
    request = data.get("requestReviews") if isinstance(data, dict) else None
    pr = request.get("pullRequest") if isinstance(request, dict) else None
    head_sha = pr.get("headRefOid") if isinstance(pr, dict) else None
    if (
        not isinstance(pr, dict) or pr.get("id") != pull_request_id
        or not isinstance(head_sha, str) or not head_sha
    ):
        raise TransientGhError("GitHub did not return the requested pull request head")
    return head_sha


def _graphql_cost(response: object) -> int | None:
    data = response.get("data") if isinstance(response, dict) and not response.get("errors") else None
    rate_limit = data.get("rateLimit") if isinstance(data, dict) else None
    cost = rate_limit.get("cost") if isinstance(rate_limit, dict) else None
    return cost if type(cost) is int and cost >= 0 else None


def gh_graphql(
    query: str,
    fields: dict[str, str | int | None],
    token: str | None = None,
    *,
    operation: str,
    retry: bool = True,
) -> dict[str, Any]:
    """Run one GraphQL operation and log only its fixed label and reported cost."""
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in fields.items():
        if value is None:
            continue
        cmd.extend(["-f" if isinstance(value, str) else "-F", f"{name}={value}"])
    return run_gh_json(
        cmd, token=token, retry=retry, graphql_operation=operation,
    )


PR_METADATA_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
    rateLimit { cost }
    repository(owner: $owner, name: $name) {
        defaultBranchRef { name }
        pullRequest(number: $number) {
            id
            number
            title
            body
            url
            author { login ... on User { id name } }
            state
            isDraft
            mergeable
            mergeStateStatus
            createdAt
            updatedAt
            headRefOid
            headRefName
            headRepository { id name nameWithOwner }
            reviewDecision
            assignees(first: 100) { nodes { id login name databaseId } totalCount }
            baseRefName
            baseRefOid
            labels(first: 100) { nodes { id name description color } totalCount }
        }
    }
}
"""


def gh_pr_view(repo: str, number: int) -> dict[str, Any]:
    owner, name = normalize_repo(repo).split("/", 1)
    last: dict[str, Any] = {}
    for attempt in range(GH_RETRY_ATTEMPTS):
        response = gh_graphql(
            PR_METADATA_QUERY, {"owner": owner, "name": name, "number": number},
            operation="pr_metadata",
        )
        repository = (response.get("data") or {}).get("repository") or {}
        last = repository.get("pullRequest")
        if not isinstance(last, dict):
            raise TransientGhError("GitHub did not return pull request metadata")
        last["defaultBranchName"] = (repository.get("defaultBranchRef") or {}).get("name") or ""
        if last.get("mergeable") not in (None, "", "UNKNOWN"):
            break
        if attempt < GH_RETRY_ATTEMPTS - 1:
            sleep_for_retry(attempt)
    # Match gh pr view --json, including app/<login> and empty strings for null names.
    author = last.get("author") or {}
    last["author"] = (
        {**author, "is_bot": False, "name": author.get("name") or ""}
        if author.get("id")
        else {"is_bot": True, "login": f"app/{author.get('login') or ''}"}
    )
    for connection in ("assignees", "labels"):
        last[connection] = (last.get(connection) or {}).get("nodes") or []
    for assignee in last["assignees"]:
        assignee["name"] = assignee.get("name") or ""
    for label in last["labels"]:
        label["description"] = label.get("description") or ""
    last["reviewDecision"] = last.get("reviewDecision") or ""
    return last


PR_REVIEWS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
    rateLimit { cost }
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            reviews(first: 100, after: $after) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    fullDatabaseId
                    commit {
                        oid
                    }
                    comments {
                        totalCount
                    }
                    url
                    body
                    state
                    submittedAt
                    updatedAt
                    lastEditedAt
                    author {
                        __typename
                        login
                    }
                }
            }
        }
    }
}
"""


PR_ISSUE_COMMENTS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
    rateLimit { cost }
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            comments(first: 100, after: $after) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    fullDatabaseId
                    url
                    body
                    author {
                        __typename
                        login
                    }
                    createdAt
                    lastEditedAt
                    isMinimized
                }
            }
        }
    }
}
"""


def fetch_pr_issue_comments(
    owner: str,
    repo_name: str,
    number: int,
) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        data = gh_graphql(
            PR_ISSUE_COMMENTS_QUERY,
            {"owner": owner, "name": repo_name, "number": number, "after": after},
            operation="pr_issue_comments",
        )
        pull_request = (((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
        connection = pull_request.get("comments") or {}
        for comment in connection.get("nodes") or []:
            try:
                database_id = int(comment.get("fullDatabaseId"))
            except (TypeError, ValueError):
                continue
            created_at = comment.get("createdAt") or ""
            content_updated_at = comment.get("lastEditedAt") or created_at
            author = comment.get("author") or {}
            author_login = author.get("login") or ""
            if author.get("__typename") == "Bot" and not author_login.endswith("[bot]"):
                author_login = f"{author_login}[bot]"
            comments.append({
                "id": database_id,
                "html_url": comment.get("url") or "",
                "created_at": created_at,
                "updated_at": content_updated_at,
                "content_updated_at": content_updated_at,
                "minimized": bool(comment.get("isMinimized")),
                "user": {"login": author_login} if author_login else {},
                "body": comment.get("body") or "",
            })
        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return comments
        after = page_info.get("endCursor") or None
        if after is None:
            raise TransientGhError(
                "issue-comment pagination hasNextPage without endCursor"
            )


def fetch_pr_reviews(owner: str, repo_name: str, number: int) -> list[dict[str, Any]]:
    reviews: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        data = gh_graphql(
            PR_REVIEWS_QUERY,
            {"owner": owner, "name": repo_name, "number": number, "after": after},
            operation="pr_reviews",
        )
        pull_request = (((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
        connection = pull_request.get("reviews") or {}
        for review in connection.get("nodes") or []:
            # The numeric database id is the stable `source_id` used downstream
            # to build discussion ids and exclusion keys, all of which require an
            # int. `fullDatabaseId` is only null for unsubmitted PENDING reviews,
            # which the API never returns for a token that is not their author,
            # so a review without a usable id is dropped rather than given a
            # synthetic id that would be filtered back out (or collide).
            try:
                database_id = int(review.get("fullDatabaseId"))
            except (TypeError, ValueError):
                continue
            reviews.append({
                "id": database_id,
                "commit_id": ((review.get("commit") or {}).get("oid") or ""),
                "finding_count": int(
                    (review.get("comments") or {}).get("totalCount") or 0
                ),
                "url": review.get("url") or "",
                "user": review.get("author") or {},
                "state": review.get("state") or "",
                "body": review.get("body") or "",
                "submitted_at": review.get("submittedAt") or "",
                "updated_at": review.get("updatedAt") or "",
                "content_updated_at": (
                    review.get("lastEditedAt")
                    or review.get("submittedAt")
                    or ""
                ),
            })
        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor") or None
        if after is None:
            break
    return reviews


PR_CHECKS_QUERY = """
query($id: ID!, $after: String) {
    rateLimit { cost }
    node(id: $id) {
        ... on PullRequest {
            commits(last: 1) {
                nodes {
                    commit {
                        oid
                        statusCheckRollup {
                            contexts(first: 100, after: $after) {
                                nodes {
                                    __typename
                                    ... on StatusContext {
                                        context
                                        state
                                        targetUrl
                                        createdAt
                                        description
                                        isRequired(pullRequestId: $id)
                                    }
                                    ... on CheckRun {
                                        name
                                        status
                                        conclusion
                                        startedAt
                                        completedAt
                                        detailsUrl
                                        url
                                        isRequired(pullRequestId: $id)
                                        checkSuite {
                                            app {
                                                databaseId
                                            }
                                            workflowRun {
                                                databaseId
                                                workflow {
                                                    name
                                                }
                                            }
                                        }
                                    }
                                }
                                pageInfo {
                                    hasNextPage
                                    endCursor
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
"""


def check_bucket(
    state: str,
    *,
    integration_id: int | None = None,
    workflow_run_id: int | None = None,
) -> str:
    if state == "SUCCESS":
        return "pass"
    if state in ("SKIPPED", "NEUTRAL"):
        return "skipping"
    if state == "ACTION_REQUIRED":
        if (
            integration_id == GITHUB_ACTIONS_APP_ID
            and workflow_run_id is not None
        ):
            return "maintainer_action_required"
        return "action_required"
    if state in ("ERROR", "FAILURE", "TIMED_OUT", "STARTUP_FAILURE"):
        return "fail"
    if state == "CANCELLED":
        return "cancel"
    return "pending"


def normalize_check(node: dict[str, Any]) -> dict[str, Any]:
    is_status = node.get("__typename") == "StatusContext"
    suite = node.get("checkSuite") or {}
    app = suite.get("app") or {}
    workflow_run = suite.get("workflowRun") or {}
    workflow = workflow_run.get("workflow") or {}
    integration_id = None if is_status else app.get("databaseId")
    workflow_run_id = None if is_status else workflow_run.get("databaseId")
    state = (
        node.get("state")
        if is_status
        else node.get("conclusion") or node.get("status")
    ) or ""
    return {
        "name": (node.get("context") if is_status else node.get("name")) or "",
        "state": state,
        "bucket": check_bucket(
            state,
            integration_id=integration_id,
            workflow_run_id=workflow_run_id,
        ),
        "workflow": workflow.get("name") or "",
        "workflow_run_id": workflow_run_id,
        "description": node.get("description") or "",
        "link": (node.get("targetUrl") if is_status else node.get("detailsUrl")) or "",
        "started_at": (node.get("createdAt") if is_status else node.get("startedAt")) or "",
        "completed_at": (node.get("createdAt") if is_status else node.get("completedAt")) or "",
        "check_run_id": None if is_status else check_run_id(node["url"]),
        "integration_id": integration_id,
        "status_context": is_status,
    }


def check_run_id(url: str) -> int:
    return int(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1])


def check_attempt_order(check: dict[str, Any]) -> tuple[int, int | str]:
    if check["status_context"]:
        return 0, check["started_at"]
    return 1, check["check_run_id"] or 0


def check_identity(check: dict[str, Any]) -> tuple[str, str, int | None]:
    # Separate workflows can name a job identically, so the workflow keeps their
    # checks apart while rerun attempts of one check still collapse.
    return check["workflow"], check["name"], check["integration_id"]


def check_execution_identity(check: dict[str, Any]) -> tuple[int | None, str, int | None]:
    # Two runs of one workflow can be in flight for the same commit, so a check
    # that finished in one run must not hide the one still running in another.
    return check["workflow_run_id"], check["name"], check["integration_id"]


def gh_pr_check_rollup(
    repo: str,
    pr_id: str,
    non_blocking_check_patterns: list[str],
) -> dict[str, Any] | None:
    del repo
    checks_by_identity: dict[
        tuple[str, str, int | None, bool], tuple[dict[str, Any], bool]
    ] = {}
    latest_by_execution: dict[tuple[int | None, str, int | None], dict[str, Any]] = {}
    code_scanning_executions: set[tuple[int | None, str, int | None]] = set()
    after: str | None = None
    head_oid = ""
    try:
        while True:
            data = gh_graphql(
                PR_CHECKS_QUERY, {"id": pr_id, "after": after}, operation="pr_check_rollup",
            )
            pull_request = (data.get("data") or {}).get("node") or {}
            commits = pull_request.get("commits") or {}
            commit_nodes = commits.get("nodes") or []
            commit = (commit_nodes[0] if commit_nodes else {}).get("commit") or {}
            page_oid = commit.get("oid") or ""
            if head_oid and page_oid and page_oid != head_oid:
                # The pages describe two different commits, so neither is whole.
                return None
            head_oid = page_oid or head_oid
            rollup = commit.get("statusCheckRollup") or {}
            contexts = rollup.get("contexts") or {}
            for node in contexts.get("nodes") or []:
                is_required = bool(node.get("isRequired"))
                app = ((node.get("checkSuite") or {}).get("app") or {})
                check = normalize_check(node)
                identity = check_identity(check)
                execution = check_execution_identity(check)
                latest_attempt = latest_by_execution.get(execution)
                if latest_attempt is None or check_attempt_order(
                    check
                ) >= check_attempt_order(latest_attempt):
                    latest_by_execution[execution] = check
                if app.get("databaseId") == CODE_SCANNING_APP_ID:
                    code_scanning_executions.add(execution)
                required_identity = (*identity, is_required)
                previous = checks_by_identity.get(required_identity)
                if previous is None or check_attempt_order(check) >= check_attempt_order(previous[0]):
                    checks_by_identity[required_identity] = (check, is_required)
            page_info = contexts.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            after = page_info.get("endCursor") or None
            if after is None:
                break
    except RuntimeError as error:
        if _quota_recovery_enabled() and isinstance(error, GhQuotaError):
            raise
        return None
    checks = list(checks_by_identity.values())
    return {
        "head_oid": head_oid,
        "required": [check for check, is_required in checks if is_required],
        "optional": [check for check, is_required in checks if not is_required],
        "non_blocking_failures": [
            check
            for check, is_required in checks
            if not is_required
            and check.get("bucket") in ("fail", "cancel")
            and any(
                fnmatchcase(check["name"], pattern)
                for pattern in non_blocking_check_patterns
            )
        ],
        "code_scanning": [
            check
            for execution, check in latest_by_execution.items()
            if execution in code_scanning_executions
        ],
        # Every check at the head, not just the required ones, because the
        # optional job that uploads a code scanning analysis is what decides
        # whether an undetermined result is final.
        "pending": [
            check
            for check in latest_by_execution.values()
            if check["bucket"] == "pending"
        ],
    }


def gh_pr_checks(repo: str, pr_id: str) -> list[dict[str, Any]] | None:
    rollup = gh_pr_check_rollup(repo, pr_id, [])
    return None if rollup is None else rollup["required"]


def gh_branch_rules(repo: str, base_branch: str) -> list[dict[str, Any]] | None:
    encoded_branch = quote(base_branch, safe="")
    try:
        rules = gh_api(
            f"/repos/{repo}/rules/branches/{encoded_branch}?per_page=100",
            paginate=True,
        )
    except RuntimeError as error:
        if _quota_recovery_enabled() and isinstance(error, GhQuotaError):
            raise
        return None
    return list(rules or [])


def has_open_pull_request_for_head(repo: str, branch: str, exclude_number: int) -> bool:
    repo = normalize_repo(repo)
    owner = repo.split("/", 1)[0]
    head = quote(f"{owner}:{branch}", safe="")
    pulls = gh_api(
        f"/repos/{repo}/pulls?state=open&head={head}&per_page=100",
        paginate=True,
    )
    return any(
        pull["number"] != exclude_number
        and pull["head"]["ref"] == branch
        and (pull["head"]["repo"] or {}).get("full_name", "").lower() == repo.lower()
        for pull in pulls
    )


def required_check_contexts(
    rules: list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    if rules is None:
        return None
    contexts: list[dict[str, Any]] = []
    for rule in rules:
        if rule.get("type") != "required_status_checks":
            continue
        parameters = rule.get("parameters") or {}
        for check in parameters.get("required_status_checks") or []:
            context = check.get("context") or ""
            requirement = {
                "context": context,
                "integration_id": check.get("integration_id"),
            }
            if context and requirement not in contexts:
                contexts.append(requirement)
    return contexts


def code_scanning_tools(rules: list[dict[str, Any]] | None) -> list[str]:
    tools: list[str] = []
    for rule in rules or []:
        if rule.get("type") != "code_scanning":
            continue
        parameters = rule.get("parameters") or {}
        for tool in parameters.get("code_scanning_tools") or []:
            name = tool.get("tool") or ""
            if name and name not in tools:
                tools.append(name)
    return tools


def required_code_scanning_checks(
    code_scanning_checks: list[dict[str, Any]],
    tools: list[str],
    checks_still_running: bool,
) -> list[dict[str, Any]]:
    # A code_scanning ruleset rule holds the merge on a check named after the
    # tool, but GitHub never reports that check as required. NEUTRAL there means
    # the alerts introduced by the PR could not be determined, which also holds
    # the merge, so it cannot be treated as a skip. While other checks are still
    # running that NEUTRAL is usually a placeholder for an analysis that has not
    # been uploaded yet, and code scanning replaces it in place without any
    # event that would refresh a stale failure.
    required: list[dict[str, Any]] = []
    for check in code_scanning_checks:
        if check["name"] not in tools:
            continue
        if check["bucket"] == "skipping":
            check = {
                **check,
                "bucket": "pending" if checks_still_running else "fail",
            }
        required.append(check)
    return required


def merge_code_scanning_checks(
    checks: list[dict[str, Any]],
    code_scanning_checks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    # The same check can also be a configured required context, in which case
    # the code scanning bucket wins because it accounts for NEUTRAL.
    identities = {
        (check["name"], check["integration_id"]) for check in code_scanning_checks
    }
    return [
        check
        for check in checks
        if (check.get("name"), check.get("integration_id")) not in identities
    ] + code_scanning_checks


def settled_check_suite_app_ids(repo: str, head_sha: str) -> set[int]:
    # An app is settled once every check suite it created for this head has
    # completed, which means it has reported every context it is going to.
    if not head_sha:
        return set()
    try:
        pages = gh_api(
            f"/repos/{repo}/commits/{head_sha}/check-suites?per_page=100",
            paginate=True,
        )
    except RuntimeError as error:
        if _quota_recovery_enabled() and isinstance(error, GhQuotaError):
            raise
        return set()
    settled: dict[int, bool] = {}
    for page in pages or []:
        for suite in page.get("check_suites") or []:
            app_id = (suite.get("app") or {}).get("id")
            if app_id is None:
                continue
            completed = suite.get("status") == "completed"
            settled[app_id] = settled.get(app_id, True) and completed
    return {app_id for app_id, completed in settled.items() if completed}


def check_matches_required_context(
    check: dict[str, Any],
    requirement: dict[str, Any],
    required_contexts: list[dict[str, Any]],
) -> bool:
    context = requirement["context"]
    name = check.get("name")
    workflow = check.get("workflow")
    if name != context and not (workflow and f"{workflow} / {name}" == context):
        return False
    integration_id = requirement.get("integration_id")
    if integration_id is None or check.get("integration_id") == integration_id:
        return True
    # Legacy statuses have no integration ID, so use them only when the
    # requirement name is unambiguous.
    return bool(check.get("status_context")) and sum(
        candidate["context"] == context for candidate in required_contexts
    ) == 1


def unreported_required_contexts(
    checks: list[dict[str, Any]],
    required_contexts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        requirement for requirement in required_contexts
        if not any(
            check_matches_required_context(check, requirement, required_contexts)
            for check in checks
        )
    ]


def include_missing_required_checks(
    checks: list[dict[str, Any]] | None,
    required_contexts: list[dict[str, Any]] | None,
    settled_app_ids: set[int] | None = None,
) -> list[dict[str, Any]] | None:
    if checks is None or required_contexts is None:
        return None
    complete = list(checks)
    for requirement in unreported_required_contexts(checks, required_contexts):
        context = requirement["context"]
        integration_id = requirement.get("integration_id")
        # A settled app will never report this context, so it cannot be pending.
        if integration_id is not None and integration_id in (settled_app_ids or set()):
            continue
        complete.append({
            "name": context,
            "state": "EXPECTED",
            "bucket": "pending",
            "workflow": "",
            "description": "Required check has not reported yet.",
            "link": "",
            "started_at": "",
            "completed_at": "",
            "integration_id": integration_id,
            "status_context": False,
        })
    return complete


def _list_open_pulls(repo: str) -> list[dict[str, Any]]:
    return gh_api(
        f"/repos/{repo}/pulls?state=open&per_page=100",
        paginate=True,
    ) or []


_DRAFT_TRANSITION_BATCH_SIZE = 50


def fetch_latest_draft_transitions(
    repo: str,
    pr_numbers: list[int],
) -> dict[int, str]:
    if any(
        not isinstance(number, int) or isinstance(number, bool) or number <= 0
        for number in pr_numbers
    ):
        raise ValueError("pull request numbers must be positive integers")

    owner, repo_name = repo.split("/", 1)
    numbers = sorted(set(pr_numbers))
    transitions: dict[int, str] = {}
    for start in range(0, len(numbers), _DRAFT_TRANSITION_BATCH_SIZE):
        batch = numbers[start:start + _DRAFT_TRANSITION_BATCH_SIZE]
        selections = " ".join(
            f"pr_{n}: pullRequest(number: {n})"
            f" {{timelineItems(last: 1, itemTypes: [CONVERT_TO_DRAFT_EVENT])"
            f" {{nodes {{... on ConvertToDraftEvent {{createdAt}}}}}}}}"
            for n in batch
        )
        query = (
            f"query($owner: String!, $name: String!)"
            f" {{rateLimit {{ cost }} repository(owner: $owner, name: $name) {{{selections}}}}}"
        )
        data = gh_graphql(
            query, {"owner": owner, "name": repo_name}, operation="pr_draft_transitions",
        )
        repository = ((data.get("data") or {}).get("repository") or {})
        for number in batch:
            pull_request = repository.get(f"pr_{number}") or {}
            nodes = ((pull_request.get("timelineItems") or {}).get("nodes") or [])
            if nodes and nodes[0].get("createdAt"):
                transitions[number] = nodes[0]["createdAt"]
    return transitions


def list_open_prs(repo: str) -> list[dict[str, Any]]:
    return [
        {
            "number": pull["number"],
            "title": pull["title"],
            "author": pull.get("user"),
            "authorAssociation": pull.get("author_association") or "",
            "assignees": pull.get("assignees") or [],
            "isDraft": pull.get("draft", False),
            "headRefOid": ((pull.get("head") or {}).get("sha") or ""),
            "createdAt": pull.get("created_at"),
            "url": pull.get("html_url"),
            "labels": [
                {"name": label["name"], "color": label.get("color")}
                for label in pull.get("labels") or []
                if (
                    isinstance(label, dict)
                    and isinstance(label.get("name"), str)
                    and label["name"].strip()
                )
            ],
        }
        for pull in _list_open_pulls(repo)
    ]


def detect_repo() -> str:
    proc = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout.strip()


def load_team_members(org: str, team_slugs: list[str]) -> set[str]:
    token = os.environ.get("PR_DASHBOARD_TOKEN") or None
    logins: set[str] = set()
    for slug in team_slugs:
        members = gh_api(
            f"/orgs/{org}/teams/{slug}/members?per_page=100",
            paginate=True,
            token=token,
        )
        logins.update(m["login"].lower() for m in members)
    return logins


def load_reviewer_set(org: str, approver_team_slugs: list[str]) -> set[str]:
    reviewers = load_team_members(org, approver_team_slugs)
    if not reviewers:
        raise RuntimeError(
            f"no reviewers found in teams {approver_team_slugs}; "
            f"the dashboard app token must have org members read permission"
        )
    return reviewers


REVIEW_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
    rateLimit { cost }
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            # Keep this page small to limit GitHub GraphQL rate-limit cost;
            # pagination still fetches every review thread.
            reviewThreads(first: 10, after: $after) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    id
                    isResolved
                    isOutdated
                    path
                    line
                    # Keep this page small to limit GitHub GraphQL rate-limit cost;
                    # pagination still fetches every comment for long threads.
                    comments(first: 10) {
                        pageInfo {
                            hasNextPage
                            endCursor
                        }
                        nodes {
                            id
                            url
                            body
                            createdAt
                            lastEditedAt
                            author {
                                __typename
                                login
                            }
                            pullRequestReview {
                                fullDatabaseId
                            }
                            reactionGroups {
                                content
                                # Keep this page small to limit GitHub GraphQL
                                # rate-limit cost for this nested connection.
                                users(first: 10) {
                                    nodes {
                                        login
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
"""

REVIEW_THREAD_COMMENTS_QUERY = """
query($thread_id: ID!, $after: String) {
    rateLimit { cost }
    node(id: $thread_id) {
        ... on PullRequestReviewThread {
            comments(first: 100, after: $after) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    id
                    url
                    body
                    createdAt
                    lastEditedAt
                    author {
                        __typename
                        login
                    }
                    pullRequestReview {
                        fullDatabaseId
                    }
                    reactionGroups {
                        content
                        # This paginated path is uncommon; keep the same cap
                        # used by the initial review-thread comment query.
                        users(first: 10) {
                            nodes {
                                login
                            }
                        }
                    }
                }
            }
        }
    }
}
"""


def fetch_remaining_review_thread_comments(thread_id: str, after: str | None) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    while after:
        data = gh_graphql(
            REVIEW_THREAD_COMMENTS_QUERY,
            {"thread_id": thread_id, "after": after},
            operation="pr_review_thread_comments",
        )
        connection = (((data.get("data") or {}).get("node") or {}).get("comments") or {})
        comments.extend(connection.get("nodes") or [])
        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor") or ""
    return comments


def fetch_review_threads(owner: str, repo_name: str, number: int) -> list[dict[str, Any]]:
    threads: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        data = gh_graphql(
            REVIEW_THREADS_QUERY,
            {"owner": owner, "name": repo_name, "number": number, "after": after},
            operation="pr_review_threads",
        )
        page = (((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
        for thread in page.get("nodes") or []:
            comments = thread.get("comments") or {}
            page_info = comments.get("pageInfo") or {}
            if page_info.get("hasNextPage"):
                nodes = list(comments.get("nodes") or [])
                nodes.extend(fetch_remaining_review_thread_comments(
                    thread.get("id") or "",
                    page_info.get("endCursor") or "",
                ))
                comments["nodes"] = nodes
                comments["pageInfo"] = {"hasNextPage": False, "endCursor": ""}
                thread["comments"] = comments
            threads.append(thread)
        page_info = page.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return threads
        after = page_info.get("endCursor") or ""


REVIEW_REQUESTS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
    rateLimit { cost }
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            reviewRequests(first: 100, after: $after) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    requestedReviewer {
                        __typename
                        ... on Bot {
                            login
                        }
                        ... on User {
                            login
                        }
                        ... on Team {
                            slug
                        }
                    }
                }
            }
        }
    }
}
"""


REVIEW_REQUEST_EVENTS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
    rateLimit { cost }
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            timelineItems(first: 100, after: $after, itemTypes: [REVIEW_REQUESTED_EVENT]) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    ... on ReviewRequestedEvent {
                        createdAt
                        requestedReviewer {
                            ... on User {
                                login
                            }
                        }
                    }
                }
            }
        }
    }
}
"""


def _review_request_times(owner: str, repo_name: str, number: int) -> dict[str, str]:
    requested_at: dict[str, str] = {}
    after: str | None = None
    while True:
        data = gh_graphql(
            REVIEW_REQUEST_EVENTS_QUERY,
            {"owner": owner, "name": repo_name, "number": number, "after": after},
            operation="pr_review_request_events",
        )
        page = (((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {}).get("timelineItems") or {}
        for event in page.get("nodes") or []:
            login = (event.get("requestedReviewer") or {}).get("login")
            timestamp = event.get("createdAt")
            if login and timestamp:
                key = login.casefold()
                requested_at[key] = max(timestamp, requested_at.get(key, ""))
        page_info = page.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return requested_at
        after = page_info.get("endCursor") or ""


def fetch_review_requests(owner: str, repo_name: str, number: int) -> list[dict[str, Any]]:
    # `gh pr view --json reviewRequests` silently drops Bot reviewers, so a
    # pending Copilot request looks absent. Ask GraphQL for the Bot node
    # directly instead.
    reviewers: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        data = gh_graphql(
            REVIEW_REQUESTS_QUERY,
            {"owner": owner, "name": repo_name, "number": number, "after": after},
            operation="pr_review_requests",
        )
        page = (((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {}).get("reviewRequests") or {}
        for node in page.get("nodes") or []:
            reviewer = node.get("requestedReviewer")
            if reviewer:
                reviewers.append(reviewer)
        page_info = page.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor") or ""
    human_reviewers = [
        reviewer for reviewer in reviewers
        if reviewer.get("__typename") == "User" and reviewer.get("login")
    ]
    if human_reviewers:
        requested_at = _review_request_times(owner, repo_name, number)
        for reviewer in human_reviewers:
            timestamp = requested_at.get(reviewer["login"].casefold())
            if timestamp:
                reviewer["requested_at"] = timestamp
    return reviewers
