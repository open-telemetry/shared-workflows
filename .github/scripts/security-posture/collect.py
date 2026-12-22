"""Collect public security posture signals across active OpenTelemetry repos.

This is Stage 1 of the security posture pipeline:

    collect.py -> evaluate.py -> report.py / propose_pr.py

Security boundary:
- Scans **only** active (non-archived, non-disabled) public repositories.
- Reads public GitHub REST metadata, raw repository files, org ``*-maintainers``
  team membership (matched against ``open-telemetry/community/people.yml``),
  and public OpenSSF Scorecard scores from ``api.scorecard.dev``.
- Does **not** read private repositories, private security advisories, or
  vulnerability-handling SLA timelines.

Authentication:
- Reads ``GH_TOKEN`` or ``GITHUB_TOKEN`` from the environment.
- Needs read-only repository ``Contents`` and ``Metadata`` plus organization
  ``Members: read`` to inspect ``*-maintainers`` teams. When org team scope is
  unavailable, collection still succeeds and records
  ``maintainer_teams_available: false``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import IncompleteRead
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import yaml

from config import (
    OTEL_SECURITY_PATH,
    SECURITY_INSIGHTS_PATHS,
    parse_otel_security_yaml,
    parse_security_insights_yaml,
)


API_ROOT = "https://api.github.com"
RAW_ROOT = "https://raw.githubusercontent.com"
SCORECARD_API_ROOT = "https://api.scorecard.dev/projects/github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "open-telemetry-security-posture-collector"
PAGE_SIZE = 100
SNAPSHOT_VERSION = 1

# Matches GitHub Actions `uses:` references (both job-level reusable workflows
# and step-level `- uses:` entries), capturing the action ref without quotes or
# trailing inline comments.
USES_LINE_RE = re.compile(
    r"^\s*(?:-\s+)?uses\s*:\s*['\"]?([^'\"#\s]+)['\"]?",
    re.MULTILINE,
)

# Full 40-hex-character Git commit SHA required for pinned action references.
SHA_PIN_RE = re.compile(r"^[0-9a-fA-F]{40}$")

# Detects workflows generating release attestations or signatures (GitHub
# Artifact Attestations via actions/attest* or `attestations: write`, or
# Sigstore Cosign).
ATTESTATION_WORKFLOW_RE = re.compile(
    r"(?:actions/attest(?:-build-provenance|-sbom)?\b|^\s*attestations\s*:\s*write\b|\bcosign\b)",
    re.IGNORECASE | re.MULTILINE,
)

# Detects an ATX Markdown heading (## through ######) containing "security".
README_SECURITY_HEADING_RE = re.compile(
    r"^#{2,6}\s+.*\bsecurity\b.*$",
    re.IGNORECASE | re.MULTILINE,
)

# Detects links to a local SECURITY.md, the org-default SECURITY.md,
# opentelemetry.io security docs, or GitHub's security advisory/policy tabs.
README_SECURITY_LINK_RE = re.compile(
    r"(?:SECURITY\.md|opentelemetry\.io/docs/security|open-telemetry/\.github/blob/[^/\s)]+/SECURITY\.md|/security/advisories|/security/policy)",
    re.IGNORECASE,
)

# Known repository paths indicating Renovate or Dependabot configuration.
RENOVATE_FILES = frozenset(
    {
        ".github/renovate.json",
        ".github/renovate.json5",
        "renovate.json",
        "renovate.json5",
        ".renovaterc",
        ".renovaterc.json",
    }
)
DEPENDABOT_FILES = frozenset(
    {
        ".github/dependabot.yml",
        ".github/dependabot.yaml",
    }
)
README_CANDIDATES = ("README.md", "readme.md", "Readme.md")

# Directories listed directly via the GitHub Contents API if the recursive
# git/trees response is truncated on very large monorepos.
TRUNCATED_TREE_FALLBACK_DIRS = ("", ".github", ".github/workflows")


class ApiError(RuntimeError):
    """Raised when an upstream HTTP request fails permanently."""


class TransientTransportError(ApiError):
    """Raised on retryable network, DNS, connection, or timeout failures."""


@dataclass(frozen=True)
class HttpResponse:
    """Minimal immutable HTTP response returned by a transport callable."""

    status: int
    headers: dict[str, str]
    body: bytes


Transport = Callable[[str, dict[str, str]], HttpResponse]


def _urlopen_transport(url: str, headers: dict[str, str]) -> HttpResponse:
    """Default HTTP GET transport backed by ``urllib.request.urlopen``.

    Converts HTTP error responses (4xx/5xx) into ``HttpResponse`` objects so
    ``PublicHttpClient`` can inspect status codes and ``Retry-After`` headers.
    Raises ``TransientTransportError`` on connection, DNS, or timeout failures
    so ``PublicHttpClient.get()`` retries them.
    """
    request = Request(url, headers=headers, method="GET")
    try:
        with urlopen(request, timeout=30) as response:
            return HttpResponse(
                status=response.status,
                headers={k.lower(): v for k, v in response.headers.items()},
                body=response.read(),
            )
    except HTTPError as error:
        return HttpResponse(
            status=error.code,
            headers={k.lower(): v for k, v in error.headers.items()},
            body=error.read(),
        )
    except (URLError, TimeoutError, IncompleteRead, ConnectionError) as error:
        raise TransientTransportError(
            f"HTTP request failed for {url}: {error}"
        ) from error


class PublicHttpClient:
    """Thin retrying HTTP client for GitHub REST, raw files, and Scorecard.

    Supports dependency injection of ``transport`` and ``sleep`` for offline
    unit testing, and tracks ``request_count`` in a thread-safe manner for
    concurrent repository collection.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        transport: Transport = _urlopen_transport,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
    ) -> None:
        """Initialize the HTTP client.

        Args:
            token: Optional GitHub Bearer token sent only to GitHub REST API
                requests (never sent to ``raw.githubusercontent.com`` or
                ``api.scorecard.dev``).
            transport: Callable executing an HTTP GET request.
            sleep: Sleep function used between retry attempts.
            max_retries: Maximum retries on transient network, 429, 403
                ``Retry-After``, or 5xx responses.
        """
        self._token = token or None
        self._transport = transport
        self._sleep = sleep
        self._max_retries = max_retries
        self._lock = threading.Lock()
        self.request_count = 0

    def _github_headers(self) -> dict[str, str]:
        """Build headers for GitHub REST API requests."""
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _plain_headers(self) -> dict[str, str]:
        """Build unauthenticated headers for raw file and Scorecard requests."""
        return {"User-Agent": USER_AGENT}

    def get(
        self,
        url: str,
        *,
        github_api: bool = False,
        allow_statuses: tuple[int, ...] = (),
    ) -> HttpResponse:
        """Perform an HTTP GET with exponential backoff on transient failures.

        Args:
            url: Absolute URL to fetch.
            github_api: If ``True``, send GitHub API headers and Bearer token.
            allow_statuses: Non-2xx status codes to return without raising.

        Returns:
            The ``HttpResponse`` on 2xx or an allowed status code.

        Raises:
            ApiError: If all retry attempts fail or an unexpected status is
                returned.
        """
        headers = self._github_headers() if github_api else self._plain_headers()
        for attempt in range(self._max_retries + 1):
            with self._lock:
                self.request_count += 1
            try:
                response = self._transport(url, headers)
            except (
                TransientTransportError,
                IncompleteRead,
                ConnectionError,
                TimeoutError,
            ) as error:
                if attempt < self._max_retries:
                    self._sleep(2**attempt)
                    continue
                raise ApiError(f"transport failed for {url}: {error}") from error

            if 200 <= response.status < 300 or response.status in allow_statuses:
                return response

            is_rate_limited = response.status == 429 or (
                response.status == 403 and "retry-after" in response.headers
            )
            if is_rate_limited and attempt < self._max_retries:
                retry_after = response.headers.get("retry-after", "")
                delay = (
                    float(retry_after)
                    if retry_after.isdigit()
                    else float(2 ** (attempt + 1))
                )
                self._sleep(min(delay, 30.0))
                continue

            if response.status >= 500 and attempt < self._max_retries:
                self._sleep(2**attempt)
                continue

            snippet = response.body.decode("utf-8", errors="replace")[:300]
            raise ApiError(f"HTTP {response.status} for {url}: {snippet}")

        raise AssertionError("unreachable")

    def get_github_json(
        self,
        path: str,
        query: dict[str, str] | None = None,
        *,
        allow_statuses: tuple[int, ...] = (),
    ) -> tuple[int, Any]:
        """Fetch and decode JSON from a GitHub REST API path.

        Args:
            path: API path starting with ``/`` (e.g., ``/orgs/open-telemetry/repos``).
            query: Optional query parameters to URL-encode.
            allow_statuses: Non-2xx status codes to return as ``(status, None)``.

        Returns:
            Tuple of ``(status_code, decoded_json_or_none)``.
        """
        url = f"{API_ROOT}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        response = self.get(url, github_api=True, allow_statuses=allow_statuses)
        if not (200 <= response.status < 300):
            return response.status, None
        try:
            return response.status, json.loads(response.body)
        except json.JSONDecodeError as error:
            raise ApiError(f"invalid JSON from {url}: {error}") from error

    def get_raw_text(self, org: str, repo: str, ref: str, path: str) -> str | None:
        """Fetch a UTF-8 file from ``raw.githubusercontent.com``, or ``None`` on 404."""
        encoded_path = "/".join(quote(part) for part in path.split("/"))
        url = f"{RAW_ROOT}/{quote(org)}/{quote(repo)}/{quote(ref)}/{encoded_path}"
        response = self.get(url, github_api=False, allow_statuses=(404,))
        if response.status == 404:
            return None
        return response.body.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Pure parsing and static inspection helpers
# ---------------------------------------------------------------------------


def parse_people_yml(content: str | None) -> dict[str, dict[str, Any]]:
    """Parse ``open-telemetry/community/people.yml`` into a case-insensitive map.

    Args:
        content: Raw YAML content of ``people.yml``, or ``None``.

    Returns:
        Dictionary mapping lowercased GitHub login (``login.casefold()``) to
        its metadata dictionary (which may include ``slackMemberId``).
    """
    if not content:
        return {}
    raw = yaml.safe_load(content)
    if not isinstance(raw, dict):
        return {}
    people = raw.get("people")
    if not isinstance(people, dict):
        return {}
    normalized: dict[str, dict[str, Any]] = {}
    for login, entry in people.items():
        if isinstance(login, str):
            normalized[login.casefold()] = entry if isinstance(entry, dict) else {}
    return normalized


def _is_pinned_action_ref(ref: str) -> bool | None:
    """Classify a GitHub Actions ``uses:`` target as pinned, unpinned, or ignored.

    Returns:
        ``None`` for local actions (``./...``) or references without ``@``;
        ``True`` if pinned to a ``@sha256:`` digest (for ``docker://``) or a
        40-hex-character commit SHA; ``False`` otherwise.
    """
    if ref.startswith("./") or ref.startswith(".\\"):
        return None
    if ref.startswith("docker://"):
        return "@sha256:" in ref
    if "@" not in ref:
        return None
    action_ref = ref.rsplit("@", 1)[1]
    return bool(SHA_PIN_RE.match(action_ref))


def _extract_workflow_uses(content: str) -> list[str]:
    """Extract all ``uses`` targets from a GitHub Actions workflow YAML document.

    Parses the workflow with ``yaml.safe_load`` so flow-style steps (e.g.
    ``steps: [{uses: actions/checkout@v7}]``) are caught and ``uses:`` strings
    inside ``run:`` shell blocks or comments are ignored. Falls back to
    ``USES_LINE_RE`` only if the YAML file fails to parse.
    """
    try:
        parsed = yaml.safe_load(content)
    except yaml.YAMLError:
        return [match.group(1) for match in USES_LINE_RE.finditer(content)]

    if not isinstance(parsed, dict):
        return []

    refs: list[str] = []
    jobs = parsed.get("jobs")
    if not isinstance(jobs, dict):
        return refs

    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        job_uses = job.get("uses")
        if isinstance(job_uses, str) and job_uses.strip():
            refs.append(job_uses.strip())
        steps = job.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, dict):
                    continue
                step_uses = step.get("uses")
                if isinstance(step_uses, str) and step_uses.strip():
                    refs.append(step_uses.strip())
    return refs


def inspect_workflows(workflows: dict[str, str]) -> dict[str, Any]:
    """Analyze workflow YAML files for SHA pinning, attestations, and scanners.

    Args:
        workflows: Mapping of workflow path (e.g., ``.github/workflows/ci.yml``)
            to raw YAML file text.

    Returns:
        Summary dictionary with workflow count, external action counts, list of
        unpinned references, and boolean adoption flags for zizmor, CodeQL,
        Scorecard, and release attestation tooling (``actions/attest`` / Cosign).
    """
    total_uses = 0
    unpinned: list[dict[str, str]] = []
    has_zizmor = False
    has_codeql = False
    has_scorecard = False
    has_release_attestation = False

    for path, content in sorted(workflows.items()):
        lower = content.lower()
        if "zizmor" in lower:
            has_zizmor = True
        if "codeql" in lower:
            has_codeql = True
        if "scorecard-action" in lower or "/workflows/scorecard.yml" in lower:
            has_scorecard = True
        if ATTESTATION_WORKFLOW_RE.search(content):
            has_release_attestation = True

        for ref in _extract_workflow_uses(content):
            pinned = _is_pinned_action_ref(ref)
            if pinned is None:
                continue
            total_uses += 1
            if not pinned:
                unpinned.append({"workflow": path, "uses": ref})

    return {
        "workflow_count": len(workflows),
        "total_action_uses": total_uses,
        "all_actions_pinned": len(unpinned) == 0,
        "unpinned_actions": unpinned,
        "has_zizmor": has_zizmor,
        "has_codeql": has_codeql,
        "has_scorecard_workflow": has_scorecard,
        "has_release_attestation_workflow": has_release_attestation,
    }


def inspect_readme(content: str | None) -> dict[str, Any]:
    """Check whether ``README.md`` has a Security heading and a policy link.

    Args:
        content: Raw UTF-8 text of ``README.md``, or ``None`` if absent.

    Returns:
        Dictionary with ``present``, ``has_security_section``, and
        ``has_security_policy_link`` booleans.
    """
    if content is None:
        return {
            "present": False,
            "has_security_section": False,
            "has_security_policy_link": False,
        }
    return {
        "present": True,
        "has_security_section": bool(README_SECURITY_HEADING_RE.search(content)),
        "has_security_policy_link": bool(README_SECURITY_LINK_RE.search(content)),
    }


def _normalize_repo_relative_path(raw_path: str) -> str:
    """Strip leading ``./`` segments and ``/`` without corrupting dotfiles like ``.github/``."""
    normalized = raw_path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


# ---------------------------------------------------------------------------
# Organization and per-repository collector
# ---------------------------------------------------------------------------


class SecurityPostureCollector:
    """Orchestrates public security posture collection across an organization."""

    def __init__(
        self,
        client: PublicHttpClient,
        *,
        org: str = "open-telemetry",
        skip_scorecard: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Initialize the collector.

        Args:
            client: ``PublicHttpClient`` used for all upstream HTTP requests.
            org: GitHub organization name to scan (default ``open-telemetry``).
            skip_scorecard: If ``True``, skip ``api.scorecard.dev`` lookups.
            now: Clock callable returning current UTC ``datetime`` (injectable
                for deterministic tests).
        """
        self._client = client
        self._org = org
        self._skip_scorecard = skip_scorecard
        self._now = now

    def list_active_repositories(
        self,
        selected: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List active (non-archived, non-disabled) public repositories.

        Args:
            selected: Optional list of specific repository names to fetch
                instead of enumerating the entire organization.

        Returns:
            Sorted list of GitHub repository metadata dictionaries.

        Raises:
            ApiError: If an explicitly selected repository is private or an
                API response has an unexpected shape.
        """
        if selected:
            repos: list[dict[str, Any]] = []
            for name in sorted(set(selected)):
                _, repo = self._client.get_github_json(
                    f"/repos/{quote(self._org)}/{quote(name)}"
                )
                if not isinstance(repo, dict):
                    raise ApiError(f"unexpected response for {self._org}/{name}")
                if repo.get("private") is not False:
                    raise ApiError(f"{self._org}/{name} is not public")
                if repo.get("archived") is True or repo.get("disabled") is True:
                    continue
                repos.append(repo)
            return repos

        repos = []
        page = 1
        while True:
            _, batch = self._client.get_github_json(
                f"/orgs/{quote(self._org)}/repos",
                {
                    "type": "public",
                    "sort": "full_name",
                    "direction": "asc",
                    "per_page": str(PAGE_SIZE),
                    "page": str(page),
                },
            )
            if not isinstance(batch, list):
                raise ApiError("org repos response is not a list")
            for repo in batch:
                if (
                    repo.get("private") is False
                    and repo.get("archived") is not True
                    and repo.get("disabled") is not True
                ):
                    repos.append(repo)
            if len(batch) < PAGE_SIZE:
                break
            page += 1
        repos.sort(key=lambda item: item["name"].casefold())
        return repos

    def load_people_yml(self) -> tuple[bool, dict[str, dict[str, Any]]]:
        """Fetch and parse ``{org}/community/people.yml``.

        Returns:
            Tuple of ``(loaded, people_map)``.
        """
        content = self._client.get_raw_text(
            self._org, "community", "main", "people.yml"
        )
        if content is None:
            return False, {}
        return True, parse_people_yml(content)

    def load_maintainer_teams(
        self,
        target_repos: set[str],
    ) -> tuple[bool, dict[str, list[str]]]:
        """Map repository name to sorted GitHub logins from ``*-maintainers`` teams.

        Args:
            target_repos: Set of active public repository names being scanned;
                teams that do not grant access to any target repo are skipped.

        Returns:
            Tuple of ``(available, repo_to_maintainers)``. Returns
            ``(False, {})`` when the token lacks org ``Members: read`` scope
            (or is unauthenticated).
        """
        teams: list[dict[str, Any]] = []
        page = 1
        while True:
            allow = (401, 403, 404) if page == 1 else (401, 403)
            status, batch = self._client.get_github_json(
                f"/orgs/{quote(self._org)}/teams",
                {"per_page": str(PAGE_SIZE), "page": str(page)},
                allow_statuses=allow,
            )
            if status != 200 or not isinstance(batch, list):
                return False, {}
            teams.extend(batch)
            if len(batch) < PAGE_SIZE:
                break
            page += 1

        maintainer_teams = [
            team["slug"]
            for team in teams
            if isinstance(team.get("slug"), str)
            and team["slug"].endswith("-maintainers")
        ]

        repo_maintainers: dict[str, set[str]] = {}
        for slug in maintainer_teams:
            repos_ok, team_repos = self._list_paginated_github(
                f"/orgs/{quote(self._org)}/teams/{quote(slug)}/repos"
            )
            if not repos_ok:
                return False, {}
            matched_repos = [
                item["name"]
                for item in team_repos
                if isinstance(item.get("name"), str)
                and item["name"] in target_repos
            ]
            if not matched_repos:
                continue
            members_ok, members = self._list_paginated_github(
                f"/orgs/{quote(self._org)}/teams/{quote(slug)}/members"
            )
            if not members_ok:
                return False, {}
            logins = {
                member["login"]
                for member in members
                if isinstance(member.get("login"), str)
            }
            for repo_name in matched_repos:
                repo_maintainers.setdefault(repo_name, set()).update(logins)

        return True, {
            repo_name: sorted(logins, key=str.casefold)
            for repo_name, logins in repo_maintainers.items()
        }

    def _list_paginated_github(self, path: str) -> tuple[bool, list[dict[str, Any]]]:
        """Collect all pages of a paginated GitHub REST list endpoint.

        Returns ``(False, [])`` if any page is denied or returns a non-list
        payload so callers never treat partial results as complete.
        """
        results: list[dict[str, Any]] = []
        page = 1
        while True:
            status, batch = self._client.get_github_json(
                path,
                {"per_page": str(PAGE_SIZE), "page": str(page)},
                allow_statuses=(401, 403, 404),
            )
            if status != 200 or not isinstance(batch, list):
                return False, []
            results.extend(batch)
            if len(batch) < PAGE_SIZE:
                break
            page += 1
        return True, results

    def fetch_scorecard(self, repo_name: str) -> dict[str, Any]:
        """Fetch latest OpenSSF Scorecard summary from ``api.scorecard.dev``.

        Returns a dict with ``status`` (``ok``, ``not_onboarded``,
        ``unavailable``, or ``skipped``), ``score``, ``date``, and ``checks``.
        Never raises on upstream Scorecard outages so collection can continue.
        """
        if self._skip_scorecard:
            return {"status": "skipped", "score": None, "date": None, "checks": {}}

        url = f"{SCORECARD_API_ROOT}/{quote(self._org)}/{quote(repo_name)}"
        try:
            response = self._client.get(
                url,
                github_api=False,
                allow_statuses=(403, 404),
            )
        except ApiError as error:
            return {
                "status": "unavailable",
                "error": str(error),
                "score": None,
                "date": None,
                "checks": {},
            }

        if response.status == 404:
            return {
                "status": "not_onboarded",
                "score": None,
                "date": None,
                "checks": {},
            }
        if response.status == 403:
            return {
                "status": "unavailable",
                "error": "HTTP 403 from api.scorecard.dev",
                "score": None,
                "date": None,
                "checks": {},
            }

        try:
            data = json.loads(response.body)
        except json.JSONDecodeError:
            return {
                "status": "unavailable",
                "error": "invalid JSON from api.scorecard.dev",
                "score": None,
                "date": None,
                "checks": {},
            }

        checks: dict[str, int] = {}
        for check in data.get("checks") or []:
            name = check.get("name")
            score = check.get("score")
            if isinstance(name, str) and isinstance(score, int):
                checks[name] = score

        return {
            "status": "ok",
            "score": data.get("score"),
            "date": data.get("date"),
            "checks": checks,
        }

    # --- Per-repository signal helpers ---

    def _fetch_default_branch_review_rules(
        self,
        repo_name: str,
        default_branch: str,
    ) -> dict[str, Any]:
        """Fetch active PR review ruleset settings for ``default_branch``.

        Uses ``GET /repos/{org}/{repo}/rules/branches/{default_branch}``, which
        returns active repository and organization ruleset rules on public
        repositories without requiring ``Administration: read`` permission.
        """
        status, rules = self._client.get_github_json(
            f"/repos/{quote(self._org)}/{quote(repo_name)}/rules/branches/{quote(default_branch)}",
            allow_statuses=(403, 404),
        )
        if status != 200 or not isinstance(rules, list):
            return {
                "available": False,
                "required_approving_review_count": None,
                "require_code_owner_review": None,
                "dismiss_stale_reviews_on_push": None,
                "require_last_push_approval": None,
            }

        pr_params = [
            rule["parameters"]
            for rule in rules
            if isinstance(rule, dict)
            and rule.get("type") == "pull_request"
            and isinstance(rule.get("parameters"), dict)
        ]
        review_counts = [
            int(params["required_approving_review_count"])
            for params in pr_params
            if isinstance(params.get("required_approving_review_count"), int)
            and not isinstance(params.get("required_approving_review_count"), bool)
        ]
        return {
            "available": True,
            "required_approving_review_count": max(review_counts, default=0),
            "require_code_owner_review": any(
                bool(params.get("require_code_owner_review")) for params in pr_params
            ),
            "dismiss_stale_reviews_on_push": any(
                bool(params.get("dismiss_stale_reviews_on_push"))
                for params in pr_params
            ),
            "require_last_push_approval": any(
                bool(params.get("require_last_push_approval")) for params in pr_params
            ),
        }

    def _fetch_private_vulnerability_reporting(self, repo_name: str) -> bool | None:
        """Query whether GitHub Private Vulnerability Reporting is enabled."""
        status, body = self._client.get_github_json(
            f"/repos/{quote(self._org)}/{quote(repo_name)}/private-vulnerability-reporting",
            allow_statuses=(403, 404),
        )
        if status == 200 and isinstance(body, dict):
            return bool(body.get("enabled"))
        return None

    def _list_directory_files(
        self,
        repo_name: str,
        default_branch: str,
        directory: str,
    ) -> set[str]:
        """List direct file paths in ``directory`` via the GitHub Contents API."""
        suffix = f"/{quote(directory, safe='/')}" if directory else ""
        status, entries = self._client.get_github_json(
            f"/repos/{quote(self._org)}/{quote(repo_name)}/contents{suffix}",
            {"ref": default_branch},
            allow_statuses=(403, 404),
        )
        if status != 200 or not isinstance(entries, list):
            return set()
        return {
            entry["path"]
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("type") == "file"
            and isinstance(entry.get("path"), str)
        }

    def _fetch_default_branch_blobs(
        self,
        repo_name: str,
        default_branch: str,
    ) -> tuple[set[str], bool]:
        """Fetch blob paths on ``default_branch``, handling GitHub tree truncation.

        On large monorepos (e.g., ``opentelemetry-collector-contrib``),
        ``git/trees?recursive=1`` sets ``"truncated": true`` and omits entries.
        When truncated, this method supplements the tree with exact Contents API
        listings of root, ``.github``, and ``.github/workflows`` so security
        metadata, workflows, and Renovate/Dependabot files are never missed.

        Returns:
            Tuple of ``(blob_paths, tree_truncated)``. When ``tree_truncated``
            is ``True``, callers must not treat absence from ``blob_paths`` as
            proof that an arbitrary nested path does not exist.
        """
        status, body = self._client.get_github_json(
            f"/repos/{quote(self._org)}/{quote(repo_name)}/git/trees/{quote(default_branch)}",
            {"recursive": "1"},
            allow_statuses=(404, 409),
        )
        blob_paths: set[str] = set()
        truncated = True
        if status == 200 and isinstance(body, dict):
            truncated = bool(body.get("truncated", False))
            for entry in body.get("tree") or []:
                if entry.get("type") == "blob" and isinstance(entry.get("path"), str):
                    blob_paths.add(entry["path"])

        if truncated and status == 200:
            for directory in TRUNCATED_TREE_FALLBACK_DIRS:
                blob_paths.update(
                    self._list_directory_files(repo_name, default_branch, directory)
                )

        return blob_paths, truncated

    def _read_repo_file(
        self,
        repo_name: str,
        default_branch: str,
        path: str,
        blob_paths: set[str],
        *,
        tree_truncated: bool = False,
    ) -> str | None:
        """Fetch a file from ``raw.githubusercontent.com``.

        When the recursive tree listing is complete (``not tree_truncated``),
        skips the HTTP request if ``path`` is not in ``blob_paths``.
        """
        if blob_paths and not tree_truncated and path not in blob_paths:
            return None
        return self._client.get_raw_text(self._org, repo_name, default_branch, path)

    def _repo_file_exists(
        self,
        repo_name: str,
        default_branch: str,
        path: str,
        blob_paths: set[str],
        *,
        tree_truncated: bool = False,
    ) -> bool:
        """Return whether ``path`` exists on ``default_branch``."""
        if path in blob_paths:
            return True
        if blob_paths and not tree_truncated:
            return False
        return (
            self._client.get_raw_text(self._org, repo_name, default_branch, path)
            is not None
        )

    def _load_security_insights(
        self,
        repo_name: str,
        default_branch: str,
        blob_paths: set[str],
        *,
        tree_truncated: bool = False,
    ) -> dict[str, Any]:
        """Locate and parse ``.github/security-insights.yml`` or ``SECURITY-INSIGHTS.yml``."""
        insights_path: str | None = None
        insights_raw: str | None = None
        for candidate in SECURITY_INSIGHTS_PATHS:
            content = self._read_repo_file(
                repo_name,
                default_branch,
                candidate,
                blob_paths,
                tree_truncated=tree_truncated,
            )
            if content is not None:
                insights_path = candidate
                insights_raw = content
                break
        return parse_security_insights_yaml(insights_raw, path=insights_path).to_dict()

    def _load_readme_info(
        self,
        repo_name: str,
        default_branch: str,
        blob_paths: set[str],
        *,
        tree_truncated: bool = False,
    ) -> dict[str, Any]:
        """Locate the top-level README and inspect its Security section."""
        readme_content = None
        for candidate in README_CANDIDATES:
            readme_content = self._read_repo_file(
                repo_name,
                default_branch,
                candidate,
                blob_paths,
                tree_truncated=tree_truncated,
            )
            if readme_content is not None:
                break
        return inspect_readme(readme_content)

    def _collect_workflows(
        self,
        repo_name: str,
        default_branch: str,
        blob_paths: set[str],
    ) -> dict[str, Any]:
        """Fetch all top-level ``.github/workflows/*.yml|yaml`` files and analyze them."""
        workflow_paths = sorted(
            path
            for path in blob_paths
            if path.startswith(".github/workflows/")
            and (path.endswith(".yml") or path.endswith(".yaml"))
            and path.count("/") == 2
        )
        workflows: dict[str, str] = {}
        for wf_path in workflow_paths:
            wf_content = self._client.get_raw_text(
                self._org, repo_name, default_branch, wf_path
            )
            if wf_content is not None:
                workflows[wf_path] = wf_content
        return inspect_workflows(workflows)

    @staticmethod
    def _find_missing_slack_ids(
        maintainers: list[str],
        people: dict[str, dict[str, Any]],
        *,
        teams_available: bool,
        people_loaded: bool = True,
    ) -> list[str]:
        """Return maintainer logins lacking a non-empty ``slackMemberId`` in ``people.yml``."""
        if not teams_available or not people_loaded:
            return []
        missing: list[str] = []
        for login in maintainers:
            entry = people.get(login.casefold())
            slack_id = entry.get("slackMemberId") if entry else None
            if not isinstance(slack_id, str) or not slack_id.strip():
                missing.append(login)
        return missing

    def collect_repository(
        self,
        repo_meta: dict[str, Any],
        *,
        people: dict[str, dict[str, Any]],
        people_loaded: bool = True,
        teams_available: bool,
        maintainers: list[str],
    ) -> dict[str, Any]:
        """Collect all public security posture signals for a single repository.

        Args:
            repo_meta: Repository object from GitHub's ``/orgs/{org}/repos``
                or ``/repos/{org}/{name}`` endpoint.
            people: Parsed ``community/people.yml`` map (lowercased login keys).
            teams_available: Whether org ``*-maintainers`` teams were readable.
            maintainers: GitHub logins belonging to this repo's maintainer team(s).

        Returns:
            Raw per-repository signal dictionary consumed by ``evaluate.py``.
        """
        name = repo_meta["name"]
        default_branch = repo_meta.get("default_branch") or "main"

        pvr_enabled = self._fetch_private_vulnerability_reporting(name)
        main_branch_reviews = self._fetch_default_branch_review_rules(
            name, default_branch
        )
        blob_paths, tree_truncated = self._fetch_default_branch_blobs(
            name, default_branch
        )

        otel_security_raw = self._read_repo_file(
            name,
            default_branch,
            OTEL_SECURITY_PATH,
            blob_paths,
            tree_truncated=tree_truncated,
        )
        otel_security = parse_otel_security_yaml(otel_security_raw)

        security_insights = self._load_security_insights(
            name, default_branch, blob_paths, tree_truncated=tree_truncated
        )
        readme_info = self._load_readme_info(
            name, default_branch, blob_paths, tree_truncated=tree_truncated
        )

        threat_model_path = "THREAT_MODEL.md"
        threat_model_present = self._repo_file_exists(
            name,
            default_branch,
            threat_model_path,
            blob_paths,
            tree_truncated=tree_truncated,
        )

        workflow_info = self._collect_workflows(name, default_branch, blob_paths)
        has_renovate = bool(blob_paths & RENOVATE_FILES)
        has_dependabot = bool(blob_paths & DEPENDABOT_FILES)
        scorecard = self.fetch_scorecard(name)
        missing_slack = self._find_missing_slack_ids(
            maintainers,
            people,
            teams_available=teams_available,
            people_loaded=people_loaded,
        )

        return {
            "repository": name,
            "full_name": f"{self._org}/{name}",
            "html_url": repo_meta.get("html_url")
            or f"https://github.com/{self._org}/{name}",
            "default_branch": default_branch,
            "has_issues": bool(repo_meta.get("has_issues", False)),
            "private_vulnerability_reporting_enabled": pvr_enabled,
            "main_branch_reviews": main_branch_reviews,
            "otel_security": otel_security.to_dict(),
            "security_insights": security_insights,
            "readme": readme_info,
            "threat_model": {
                "path": threat_model_path,
                "present": threat_model_present,
            },
            "workflows": workflow_info,
            "dependency_automation": {
                "has_renovate": has_renovate,
                "has_dependabot": has_dependabot,
            },
            "scorecard": scorecard,
            "maintainers": {
                "teams_available": teams_available,
                "people_yml_loaded": people_loaded,
                "count": len(maintainers),
                "logins": list(maintainers),
                "missing_slack_member_id": missing_slack,
            },
        }

    def collect_all(
        self,
        *,
        selected_repositories: list[str] | None = None,
        max_workers: int = 4,
        teams_override: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        """Collect raw security posture signals across all target repositories.

        Args:
            selected_repositories: Optional subset of repository names to scan.
            max_workers: Thread pool concurrency for per-repository collection.
            teams_override: Optional mapping of repo name to maintainer logins,
                bypassing GitHub org team API calls.

        Returns:
            Full organization raw snapshot dictionary ready for ``evaluate.py``.
        """
        collected_at = (
            self._now()
            .astimezone(UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        repos = self.list_active_repositories(selected=selected_repositories)
        people_loaded, people = self.load_people_yml()

        if teams_override is not None:
            teams_available = True
            maintainer_map = teams_override
        else:
            teams_available, maintainer_map = self.load_maintainer_teams(
                {repo["name"] for repo in repos}
            )

        collected: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
            futures = {
                executor.submit(
                    self.collect_repository,
                    repo,
                    people=people,
                    people_loaded=people_loaded,
                    teams_available=teams_available,
                    maintainers=maintainer_map.get(repo["name"], []),
                ): repo["name"]
                for repo in repos
            }
            for future in as_completed(futures):
                collected.append(future.result())

        collected.sort(key=lambda item: item["repository"].casefold())
        return {
            "version": SNAPSHOT_VERSION,
            "org": self._org,
            "collected_at": collected_at,
            "people_yml_loaded": people_loaded,
            "maintainer_teams_available": teams_available,
            "vulnerability_sla_tracking": "deferred",
            "repository_count": len(collected),
            "repositories": collected,
        }


def load_repositories_file(path: Path) -> list[str]:
    """Load an opt-in repository list from a ``repositories.json`` file.

    Accepts either ``{"repositories": ["repo-a", ...]}`` or a top-level JSON
    array of repository name strings. Raises ``ValueError`` if the file is
    malformed or contains no repository names so an empty opt-in file never
    accidentally falls back to scanning the entire organization.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("repositories")
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError(
            f"{path} must be a JSON object with a 'repositories' list or a JSON list"
        )

    if not isinstance(items, list) or not all(
        isinstance(item, str) and item.strip() for item in items
    ):
        raise ValueError(f"{path} 'repositories' must be a list of non-empty strings")

    repos = [item.strip() for item in items]
    if not repos:
        raise ValueError(f"{path} must list at least one repository")
    return repos


def _build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``collect.py``."""
    parser = argparse.ArgumentParser(
        description="Collect public OpenTelemetry repository security posture signals."
    )
    parser.add_argument(
        "--org",
        default="open-telemetry",
        help="GitHub organization to scan (default: open-telemetry).",
    )
    parser.add_argument(
        "--repo",
        action="append",
        dest="repos",
        help="Collect only the named repository (repeatable).",
    )
    parser.add_argument(
        "--repositories-file",
        type=Path,
        help="Path to repositories.json listing opted-in repository names to scan.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Destination path for the raw snapshot JSON.",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=4,
        help="Maximum concurrent worker threads for per-repo collection.",
    )
    parser.add_argument(
        "--skip-scorecard",
        action="store_true",
        help="Skip api.scorecard.dev lookups.",
    )
    parser.add_argument(
        "--teams-json",
        type=Path,
        help="Optional JSON file mapping repo name to maintainer GitHub logins.",
    )
    return parser


def main() -> None:
    """CLI entrypoint for collecting public repository security posture signals."""
    args = _build_arg_parser().parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    teams_override = None
    if args.teams_json:
        teams_override = json.loads(args.teams_json.read_text(encoding="utf-8"))

    selected_repositories = args.repos
    if not selected_repositories and args.repositories_file:
        selected_repositories = load_repositories_file(args.repositories_file)

    client = PublicHttpClient(token=token)
    collector = SecurityPostureCollector(
        client,
        org=args.org,
        skip_scorecard=args.skip_scorecard,
    )
    snapshot = collector.collect_all(
        selected_repositories=selected_repositories,
        max_workers=args.max_workers,
        teams_override=teams_override,
    )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(snapshot, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "org": snapshot["org"],
                "collected_at": snapshot["collected_at"],
                "repository_count": snapshot["repository_count"],
                "maintainer_teams_available": snapshot["maintainer_teams_available"],
                "requests": client.request_count,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
