"""Collect public security posture signals across active OpenTelemetry repos.

Does NOT read private security advisories or vulnerability reporting data.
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

USES_LINE_RE = re.compile(
    r"^\s*(?:-\s+)?uses\s*:\s*['\"]?([^'\"#\s]+)['\"]?",
    re.MULTILINE,
)
SHA_PIN_RE = re.compile(r"^[0-9a-fA-F]{40}$")
ID_TOKEN_WRITE_RE = re.compile(r"^\s*id-token\s*:\s*write\b", re.MULTILINE)
README_SECURITY_HEADING_RE = re.compile(
    r"^#{2,6}\s+.*\bsecurity\b.*$",
    re.IGNORECASE | re.MULTILINE,
)
README_SECURITY_LINK_RE = re.compile(
    r"(?:SECURITY\.md|opentelemetry\.io/docs/security|open-telemetry/\.github/blob/[^/\s)]+/SECURITY\.md|/security/advisories|/security/policy)",
    re.IGNORECASE,
)
RENOVATE_FILES = {
    ".github/renovate.json",
    ".github/renovate.json5",
    "renovate.json",
    "renovate.json5",
    ".renovaterc",
    ".renovaterc.json",
}
DEPENDABOT_FILES = {
    ".github/dependabot.yml",
    ".github/dependabot.yaml",
}


class ApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


Transport = Callable[[str, dict[str, str]], HttpResponse]


def _urlopen_transport(url: str, headers: dict[str, str]) -> HttpResponse:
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
    except URLError as error:
        raise ApiError(f"HTTP request failed for {url}: {error}") from error


class PublicHttpClient:
    """Thin HTTP client for GitHub REST, raw.githubusercontent.com, and Scorecard."""

    def __init__(
        self,
        token: str | None = None,
        *,
        transport: Transport = _urlopen_transport,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
    ) -> None:
        self._token = token or None
        self._transport = transport
        self._sleep = sleep
        self._max_retries = max_retries
        self._lock = threading.Lock()
        self.request_count = 0

    def _github_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _plain_headers(self) -> dict[str, str]:
        return {"User-Agent": USER_AGENT}

    def get(
        self,
        url: str,
        *,
        github_api: bool = False,
        allow_statuses: tuple[int, ...] = (),
    ) -> HttpResponse:
        headers = self._github_headers() if github_api else self._plain_headers()
        for attempt in range(self._max_retries + 1):
            with self._lock:
                self.request_count += 1
            try:
                response = self._transport(url, headers)
            except (IncompleteRead, ConnectionError) as error:
                if attempt < self._max_retries:
                    self._sleep(2**attempt)
                    continue
                raise ApiError(f"transport failed for {url}: {error}") from error

            if 200 <= response.status < 300 or response.status in allow_statuses:
                return response

            if response.status == 429 or (
                response.status == 403
                and "retry-after" in response.headers
            ):
                if attempt < self._max_retries:
                    retry_after = response.headers.get("retry-after", "")
                    delay = float(retry_after) if retry_after.isdigit() else float(2 ** (attempt + 1))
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
        encoded_path = "/".join(quote(part) for part in path.split("/"))
        url = f"{RAW_ROOT}/{quote(org)}/{quote(repo)}/{quote(ref)}/{encoded_path}"
        response = self.get(url, github_api=False, allow_statuses=(404,))
        if response.status == 404:
            return None
        return response.body.decode("utf-8", errors="replace")


def parse_people_yml(content: str | None) -> dict[str, dict[str, Any]]:
    """Parse open-telemetry/community/people.yml into lowercase-keyed map."""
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


def inspect_workflows(workflows: dict[str, str]) -> dict[str, Any]:
    """Analyze workflow YAML files for SHA pinning, OIDC, and security scanners."""
    total_uses = 0
    unpinned: list[dict[str, str]] = []
    has_zizmor = False
    has_codeql = False
    has_scorecard = False
    has_oidc_permission = False

    for path, content in sorted(workflows.items()):
        lower = content.lower()
        if "zizmor" in lower:
            has_zizmor = True
        if "codeql" in lower:
            has_codeql = True
        if "scorecard-action" in lower or "/workflows/scorecard.yml" in lower:
            has_scorecard = True
        if ID_TOKEN_WRITE_RE.search(content):
            has_oidc_permission = True

        for match in USES_LINE_RE.finditer(content):
            ref = match.group(1)
            if ref.startswith("./") or ref.startswith(".\\"):
                continue
            if ref.startswith("docker://"):
                total_uses += 1
                if "@sha256:" not in ref:
                    unpinned.append({"workflow": path, "uses": ref})
                continue
            if "@" not in ref:
                continue
            total_uses += 1
            action_ref = ref.rsplit("@", 1)[1]
            if not SHA_PIN_RE.match(action_ref):
                unpinned.append({"workflow": path, "uses": ref})

    return {
        "workflow_count": len(workflows),
        "total_action_uses": total_uses,
        "all_actions_pinned": len(unpinned) == 0,
        "unpinned_actions": unpinned,
        "has_zizmor": has_zizmor,
        "has_codeql": has_codeql,
        "has_scorecard_workflow": has_scorecard,
        "has_oidc_permission": has_oidc_permission,
    }


def inspect_readme(content: str | None) -> dict[str, Any]:
    """Check whether README.md has a Security section and policy link."""
    if content is None:
        return {
            "present": False,
            "has_security_section": False,
            "has_security_policy_link": False,
        }
    has_heading = bool(README_SECURITY_HEADING_RE.search(content))
    has_link = bool(README_SECURITY_LINK_RE.search(content))
    return {
        "present": True,
        "has_security_section": has_heading,
        "has_security_policy_link": has_link,
    }


class SecurityPostureCollector:
    def __init__(
        self,
        client: PublicHttpClient,
        *,
        org: str = "open-telemetry",
        skip_scorecard: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._org = org
        self._skip_scorecard = skip_scorecard
        self._now = now

    def list_active_repositories(
        self,
        selected: list[str] | None = None,
    ) -> list[dict[str, Any]]:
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
        """Map repo name -> list of GitHub logins in org *-maintainers teams.

        Returns (available, repo_to_maintainers). When the token lacks org
        Members: read permission (or is unauthenticated), returns (False, {}).
        """
        status, first_page = self._client.get_github_json(
            f"/orgs/{quote(self._org)}/teams",
            {"per_page": str(PAGE_SIZE), "page": "1"},
            allow_statuses=(401, 403, 404),
        )
        if status != 200 or not isinstance(first_page, list):
            return False, {}

        teams = list(first_page)
        page = 2
        while len(first_page) == PAGE_SIZE:
            status, next_page = self._client.get_github_json(
                f"/orgs/{quote(self._org)}/teams",
                {"per_page": str(PAGE_SIZE), "page": str(page)},
                allow_statuses=(401, 403),
            )
            if status != 200 or not isinstance(next_page, list):
                break
            teams.extend(next_page)
            if len(next_page) < PAGE_SIZE:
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
            team_repos = self._list_paginated_github(
                f"/orgs/{quote(self._org)}/teams/{quote(slug)}/repos"
            )
            matched_repos = [
                item["name"]
                for item in team_repos
                if isinstance(item.get("name"), str)
                and item["name"] in target_repos
            ]
            if not matched_repos:
                continue
            members = self._list_paginated_github(
                f"/orgs/{quote(self._org)}/teams/{quote(slug)}/members"
            )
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

    def _list_paginated_github(self, path: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        page = 1
        while True:
            status, batch = self._client.get_github_json(
                path,
                {"per_page": str(PAGE_SIZE), "page": str(page)},
                allow_statuses=(403, 404),
            )
            if status != 200 or not isinstance(batch, list):
                break
            results.extend(batch)
            if len(batch) < PAGE_SIZE:
                break
            page += 1
        return results

    def fetch_scorecard(self, repo_name: str) -> dict[str, Any]:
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

    def collect_repository(
        self,
        repo_meta: dict[str, Any],
        *,
        people: dict[str, dict[str, Any]],
        teams_available: bool,
        maintainers: list[str],
    ) -> dict[str, Any]:
        name = repo_meta["name"]
        default_branch = repo_meta.get("default_branch") or "main"

        pvr_status, pvr_body = self._client.get_github_json(
            f"/repos/{quote(self._org)}/{quote(name)}/private-vulnerability-reporting",
            allow_statuses=(403, 404),
        )
        pvr_enabled: bool | None = (
            bool(pvr_body.get("enabled"))
            if pvr_status == 200 and isinstance(pvr_body, dict)
            else None
        )

        # Fetch top-level and .github file tree in one call where possible.
        tree_status, tree_body = self._client.get_github_json(
            f"/repos/{quote(self._org)}/{quote(name)}/git/trees/{quote(default_branch)}",
            {"recursive": "1"},
            allow_statuses=(404, 409),
        )
        blob_paths: set[str] = set()
        if tree_status == 200 and isinstance(tree_body, dict):
            for entry in tree_body.get("tree") or []:
                if entry.get("type") == "blob" and isinstance(entry.get("path"), str):
                    blob_paths.add(entry["path"])

        def read_if_present(path: str) -> str | None:
            if blob_paths and path not in blob_paths:
                return None
            return self._client.get_raw_text(self._org, name, default_branch, path)

        otel_security_raw = read_if_present(OTEL_SECURITY_PATH)
        otel_security = parse_otel_security_yaml(otel_security_raw)

        insights_path: str | None = None
        insights_raw: str | None = None
        for candidate in SECURITY_INSIGHTS_PATHS:
            content = read_if_present(candidate)
            if content is not None:
                insights_path = candidate
                insights_raw = content
                break
        security_insights = parse_security_insights_yaml(
            insights_raw, path=insights_path
        )

        readme_content = None
        for candidate in ("README.md", "readme.md", "Readme.md"):
            readme_content = read_if_present(candidate)
            if readme_content is not None:
                break
        readme_info = inspect_readme(readme_content)

        threat_model_path = otel_security.threat_model or "THREAT_MODEL.md"
        threat_model_present = (
            threat_model_path in blob_paths
            if blob_paths
            else read_if_present(threat_model_path) is not None
        )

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
                self._org, name, default_branch, wf_path
            )
            if wf_content is not None:
                workflows[wf_path] = wf_content
        workflow_info = inspect_workflows(workflows)

        has_renovate = bool(blob_paths & RENOVATE_FILES)
        has_dependabot = bool(blob_paths & DEPENDABOT_FILES)

        scorecard = self.fetch_scorecard(name)

        # Check reproducible release link if relative path inside repo.
        repro_url = otel_security.reproducible_releases_url
        repro_url_exists: bool | None = None
        if repro_url:
            if repro_url.startswith(("http://", "https://")):
                repro_url_exists = True
            else:
                normalized_path = repro_url.lstrip("./")
                repro_url_exists = (
                    normalized_path in blob_paths
                    if blob_paths
                    else read_if_present(normalized_path) is not None
                )

        missing_slack: list[str] = []
        if teams_available:
            for login in maintainers:
                entry = people.get(login.casefold())
                slack_id = entry.get("slackMemberId") if entry else None
                if not isinstance(slack_id, str) or not slack_id.strip():
                    missing_slack.append(login)

        return {
            "repository": name,
            "full_name": f"{self._org}/{name}",
            "html_url": repo_meta.get("html_url")
            or f"https://github.com/{self._org}/{name}",
            "default_branch": default_branch,
            "has_issues": bool(repo_meta.get("has_issues", False)),
            "private_vulnerability_reporting_enabled": pvr_enabled,
            "otel_security": otel_security.to_dict(),
            "security_insights": security_insights.to_dict(),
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
            "reproducible_releases_url_exists": repro_url_exists,
            "scorecard": scorecard,
            "maintainers": {
                "teams_available": teams_available,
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
        collected_at = (
            self._now().astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect public OpenTelemetry repository security posture signals."
    )
    parser.add_argument("--org", default="open-telemetry")
    parser.add_argument(
        "--repo",
        action="append",
        dest="repos",
        help="Collect only the named repository (repeatable).",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-workers", type=int, default=4)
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
    args = parser.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    teams_override = None
    if args.teams_json:
        teams_override = json.loads(args.teams_json.read_text(encoding="utf-8"))

    client = PublicHttpClient(token=token)
    collector = SecurityPostureCollector(
        client,
        org=args.org,
        skip_scorecard=args.skip_scorecard,
    )
    snapshot = collector.collect_all(
        selected_repositories=args.repos,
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
