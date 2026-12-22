"""Plan and optionally publish security posture onboarding and downgrade PRs.

This is Stage 4 of the security posture pipeline:

    collect.py -> evaluate.py -> propose_pr.py

By default, ``propose_pr.py`` runs in **dry-run** mode and only prints a
summary (optionally writing the full plan to ``--plan-output``). Passing
``--publish`` executes planned actions through ``opentelemetrybot``'s fork so
no write permissions on target OpenTelemetry repositories are required.

Built-in guardrails to avoid noisy PR churn:
- **Single bot branch:** Every repo uses ``automation/security-commitment-level``
  on the bot's fork, updating an open PR in place rather than opening duplicates.
- **Grace period:** Downgrade PRs are only planned once a repository has failed
  verifiable checks for at least ``--grace-days`` consecutive days (default 14).
- **Surgical downgrade edits:** Downgrade PRs always read the live
  ``.github/otel-security.yaml`` from upstream HEAD and update only
  ``commitment_level``, preserving ``scope``, ``attestations``, and comments.
- **Auto-close:** When a previously failing repository returns to compliance,
  any open bot PR is automatically commented on and closed.
- **Cooldown:** If maintainers close a bot PR without merging, the publisher
  waits ``--cooldown-days`` (default 30) before opening another PR.
- **Pilot allowlist:** ``--allowlist`` restricts actions to named repositories.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from config import (
    LEVEL_RANK,
    OTEL_SECURITY_PATH,
    parse_otel_security_yaml,
    render_minimal_otel_security_yaml,
    update_commitment_level_yaml,
)


API_ROOT = "https://api.github.com"
RAW_ROOT = "https://raw.githubusercontent.com"
API_VERSION = "2022-11-28"
USER_AGENT = "open-telemetry-security-posture-pr-bot"
PR_BRANCH = "automation/security-commitment-level"
DEFAULT_GRACE_DAYS = 14
DEFAULT_COOLDOWN_DAYS = 30
DEFAULT_FORK_READY_ATTEMPTS = 10
COMMITMENTS_DOC_URL = (
    "https://github.com/open-telemetry/sig-security/blob/main/"
    "docs/security-commitments-level.md"
)
PROPOSAL_URL = "https://github.com/open-telemetry/community/issues/3925"

RequestFn = Callable[[str, str, dict[str, Any] | None, tuple[int, ...]], tuple[int, Any]]


@dataclass(frozen=True)
class PlannedAction:
    """Single pull-request lifecycle action planned for a target repository.

    Attributes:
        repository: Short repository name within the GitHub organization.
        action: One of ``"onboard"``, ``"downgrade"``, ``"close_if_open"``, or
            ``"none"``.
        current_level: Repository's currently declared commitment level.
        proposed_level: Commitment level proposed by the PR (equals
            ``current_level`` for ``onboard`` and ``close_if_open``).
        title: Pull request title and commit message (empty for
            ``close_if_open``).
        body: Pull request description, or closing comment body for
            ``close_if_open``.
        file_path: Target file path updated by the PR
            (``.github/otel-security.yaml``).
        file_content: Desired file contents to commit, or ``None`` for
            ``close_if_open``.
        reason: Concise explanation for audit logs and ``--plan-output``.
    """

    repository: str
    action: str
    current_level: str
    proposed_level: str
    title: str
    body: str
    file_path: str
    file_content: str | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this action into a JSON-compatible dictionary."""
        return {
            "repository": self.repository,
            "action": self.action,
            "current_level": self.current_level,
            "proposed_level": self.proposed_level,
            "title": self.title,
            "body": self.body,
            "file_path": self.file_path,
            "file_content": self.file_content,
            "reason": self.reason,
        }


def _format_check_checklist(checks: list[dict[str, Any]], max_level: str) -> str:
    """Render a Markdown task list of public checks up through ``max_level``.

    Excludes ``declared_level`` itself since onboarding PRs are intended to
    show maintainers which technical checks already pass before they opt in.
    """
    max_rank = LEVEL_RANK[max_level]
    lines: list[str] = []
    for item in checks:
        if item["id"] == "declared_level":
            continue
        if LEVEL_RANK[item["level"]] > max_rank:
            continue
        status = item["status"]
        marker = "x" if status == "pass" else " "
        suffix = ""
        if status == "fail":
            suffix = f" - {item['detail']}"
            if item.get("remediation"):
                suffix += f" ({item['remediation']})"
        elif status in ("deferred", "unavailable"):
            suffix = f" - *{status}*: {item['detail']}"
        lines.append(f"- [{marker}] (`{item['level']}`) {item['title']}{suffix}")
    return "\n".join(lines)


def build_onboarding_pr(repo: dict[str, Any]) -> PlannedAction:
    """Build an onboarding PR adding ``.github/otel-security.yaml``.

    The file is initialized to ``commitment_level: undeclared`` with
    plain-language guidance and a copy-pasteable OpenSSF Security Insights v2
    (``.github/security-insights.yml``) example. The PR body lists Baseline and
    Standard public check results so maintainers can either merge as
    ``undeclared`` or opt in directly on the PR.
    """
    name = repo["repository"]
    checklist = _format_check_checklist(repo.get("checks") or [], "standard")
    file_content = render_minimal_otel_security_yaml("undeclared")
    title = "chore(security): add .github/otel-security.yaml (undeclared)"
    body = (
        f"This PR adds `{OTEL_SECURITY_PATH}` initialized to `commitment_level: undeclared`, "
        f"enrolling `{name}` in OpenTelemetry's automated security posture tracking "
        f"([proposal]({PROPOSAL_URL}), [security commitment levels]({COMMITMENTS_DOC_URL})).\n\n"
        "Starting at `undeclared` is the default for every active repository and is not a "
        "negative judgment on the repo's security practices. `.github/otel-security.yaml` "
        "only tracks your OpenTelemetry commitment level; comments inside the file include "
        "a ready-to-use OpenSSF Security Insights v2 (`.github/security-insights.yml`) "
        "example for scope, release/SBOM attestations, threat model links, and governance "
        "policies. You can:\n\n"
        "- **Merge this PR as-is** to keep the repository explicitly marked `undeclared` "
        "(recommended for non-software/meta repositories or while preparing for `baseline`).\n"
        "- **Opt into `baseline`, `standard`, or `elevated`** by updating `commitment_level` "
        "here and adding `.github/security-insights.yml` (v2) before merging.\n\n"
        "### Current public check status\n\n"
        f"{checklist}\n\n"
        "*(Vulnerability-handling SLA metrics are not yet included in this prototype.)*\n"
    )
    return PlannedAction(
        repository=name,
        action="onboard",
        current_level="undeclared",
        proposed_level="undeclared",
        title=title,
        body=body,
        file_path=OTEL_SECURITY_PATH,
        file_content=file_content,
        reason="Missing .github/otel-security.yaml.",
    )


def build_downgrade_pr(
    repo: dict[str, Any],
    *,
    existing_yaml: str | None = None,
) -> PlannedAction:
    """Build a PR proposing to lower ``commitment_level`` to ``observed_level``.

    Args:
        repo: Evaluated repository record from ``evaluate.py``.
        existing_yaml: Existing ``.github/otel-security.yaml`` text, if
            available, so ``commitment_level`` can be updated surgically while
            preserving comments and other fields. When ``None`` in dry-run
            plans, ``file_content`` is left ``None`` so ``GitHubPrPublisher``
            always reads and updates the live file from upstream rather than
            wiping existing settings.

    Returns:
        A ``PlannedAction`` with ``action="downgrade"``.
    """
    name = repo["repository"]
    current = repo["declared_level"]
    proposed = repo["observed_level"]
    days = repo.get("consecutive_failing_days", 0)
    first_date = repo.get("first_failing_date") or "unknown"

    failing_ids = set(repo.get("failing_check_ids") or [])
    failing_lines: list[str] = []
    for item in repo.get("checks") or []:
        if item["id"] in failing_ids:
            line = f"- **{item['title']}** (`{item['level']}`): {item['detail']}"
            if item.get("remediation"):
                line += f" Remediation: {item['remediation']}"
            failing_lines.append(line)

    file_content = (
        update_commitment_level_yaml(existing_yaml, proposed)
        if existing_yaml
        else None
    )

    title = (
        f"chore(security): propose moving security commitment level "
        f"from {current} to {proposed}"
    )
    body = (
        f"`{name}` currently declares `commitment_level: {current}` in `{OTEL_SECURITY_PATH}`, "
        f"but has failed one or more automated checks for **{days} consecutive day(s)** "
        f"(since `{first_date}`).\n\n"
        f"This PR proposes updating `commitment_level` to `{proposed}`, which is the highest "
        f"level currently met according to [security-commitments-level.md]({COMMITMENTS_DOC_URL}).\n\n"
        "### Failing checks\n\n"
        + "\n".join(failing_lines)
        + "\n\n"
        "### Next steps\n\n"
        "- **Fix the gaps above:** Once all checks pass again, this PR will be closed automatically.\n"
        "- **Accept the level change:** Merge this PR to reflect the repository's current posture.\n"
        "- **Close without merging:** The bot will wait 30 days before opening another PR, while "
        "the security posture dashboard continues to report the current check status.\n"
    )
    return PlannedAction(
        repository=name,
        action="downgrade",
        current_level=current,
        proposed_level=proposed,
        title=title,
        body=body,
        file_path=OTEL_SECURITY_PATH,
        file_content=file_content,
        reason=(
            f"Declared {current} failed checks for {days} consecutive day(s); "
            f"observed level is {proposed}."
        ),
    )


def _build_close_if_open_action(repo: dict[str, Any]) -> PlannedAction:
    """Build an action to auto-close any open bot PR for a compliant repo."""
    declared = repo["declared_level"]
    return PlannedAction(
        repository=repo["repository"],
        action="close_if_open",
        current_level=declared,
        proposed_level=declared,
        title="",
        body=(
            "All verifiable checks for "
            f"`commitment_level: {declared}` are passing again. "
            "Closing this PR automatically."
        ),
        file_path=OTEL_SECURITY_PATH,
        file_content=None,
        reason="Repository returned to compliance.",
    )


def _is_downgrade_candidate(repo: dict[str, Any], *, grace_days: int) -> bool:
    """Return ``True`` when ``repo`` qualifies for a downgrade PR."""
    return (
        bool(repo.get("otel_security_present"))
        and repo.get("dashboard_status") == "failing"
        and repo.get("consecutive_failing_days", 0) >= grace_days
        and LEVEL_RANK[repo["observed_level"]] < LEVEL_RANK[repo["declared_level"]]
    )


def plan_actions(
    evaluated: dict[str, Any],
    *,
    grace_days: int = DEFAULT_GRACE_DAYS,
    include_onboarding: bool = True,
    allowlist: set[str] | None = None,
    existing_yaml_by_repo: dict[str, str] | None = None,
) -> list[PlannedAction]:
    """Determine PR lifecycle actions from an evaluated security posture snapshot.

    Decision rules per repository:
    1. Missing ``.github/otel-security.yaml`` -> ``onboard`` (if
       ``include_onboarding`` is enabled).
    2. ``dashboard_status == "passing"`` -> ``close_if_open`` so any stale
       downgrade PR is closed automatically.
    3. ``dashboard_status == "failing"`` for at least ``grace_days`` days and
       ``observed_level < declared_level`` -> ``downgrade``.
    4. Otherwise (``undeclared`` with file present, or still inside grace
       period) -> no action emitted.

    Args:
        evaluated: Evaluated snapshot dictionary from ``evaluate.py``.
        grace_days: Consecutive failing days required before downgrading.
        include_onboarding: Whether to emit ``onboard`` PRs for repos lacking
            ``.github/otel-security.yaml``.
        allowlist: Optional set of repository names to restrict actions to.
        existing_yaml_by_repo: Optional map of repository name to existing
            ``.github/otel-security.yaml`` text for surgical downgrade edits.

    Returns:
        List of ``PlannedAction`` objects in repository iteration order.
    """
    existing_map = existing_yaml_by_repo or {}
    actions: list[PlannedAction] = []

    for repo in evaluated.get("repositories") or []:
        name = repo["repository"]
        if allowlist is not None and name not in allowlist:
            continue

        if not repo.get("otel_security_present"):
            if include_onboarding:
                actions.append(build_onboarding_pr(repo))
            continue

        status = repo.get("dashboard_status")
        if status == "passing":
            actions.append(_build_close_if_open_action(repo))
            continue

        if _is_downgrade_candidate(repo, grace_days=grace_days):
            actions.append(
                build_downgrade_pr(
                    repo,
                    existing_yaml=existing_map.get(name),
                )
            )

    return actions


def in_cooldown(
    closed_prs: list[dict[str, Any]],
    *,
    now: datetime,
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS,
) -> bool:
    """Return ``True`` if a bot PR was closed without merging within cooldown.

    Merged PRs do **not** trigger a cooldown because merging indicates the
    maintainers accepted the previous proposal.

    Args:
        closed_prs: Closed pull request objects from GitHub's REST API.
        now: Current UTC timestamp.
        cooldown_days: Cooldown duration in days after an unmerged close.
    """
    cutoff = now - timedelta(days=cooldown_days)
    for pr in closed_prs:
        if pr.get("merged_at") is not None:
            continue
        closed_at = pr.get("closed_at")
        if not isinstance(closed_at, str):
            continue
        moment = datetime.fromisoformat(closed_at.replace("Z", "+00:00")).astimezone(UTC)
        if moment >= cutoff:
            return True
    return False


def _fetch_raw_otel_security_yaml(
    org: str,
    repo: str,
    default_branch: str,
) -> str | None:
    """Best-effort fetch of live ``.github/otel-security.yaml`` for dry-run plans."""
    url = (
        f"{RAW_ROOT}/{quote(org)}/{quote(repo)}/"
        f"{quote(default_branch)}/{OTEL_SECURITY_PATH}"
    )
    req = Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    try:
        with urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                return resp.read().decode("utf-8", errors="replace")
    except (HTTPError, URLError):
        return None
    return None


def _collect_existing_yaml_for_downgrades(
    evaluated: dict[str, Any],
    *,
    org: str,
    grace_days: int,
    allowlist: set[str] | None,
) -> dict[str, str]:
    """Fetch existing ``.github/otel-security.yaml`` for downgrade candidates."""
    existing_by_repo: dict[str, str] = {}
    for repo in evaluated.get("repositories") or []:
        name = repo["repository"]
        if allowlist is not None and name not in allowlist:
            continue
        if not _is_downgrade_candidate(repo, grace_days=grace_days):
            continue
        default_branch = repo.get("default_branch") or "main"
        content = _fetch_raw_otel_security_yaml(org, name, default_branch)
        if content is not None:
            existing_by_repo[name] = content
    return existing_by_repo


class GitHubPrPublisher:
    """Publishes, updates, or closes fork-based PRs using a bot account token.

    All commits are pushed to ``{bot_login}/{repo}`` on ``PR_BRANCH`` so the
    token never needs write permissions on upstream ``{org}/{repo}``.
    """

    def __init__(
        self,
        token: str,
        *,
        org: str,
        bot_login: str,
        request_fn: RequestFn | None = None,
        sleep: Callable[[float], None] = time.sleep,
        fork_ready_attempts: int = DEFAULT_FORK_READY_ATTEMPTS,
    ) -> None:
        """Initialize the publisher.

        Args:
            token: GitHub token for ``bot_login`` with fork write access and
                permission to open PRs upstream.
            org: Target GitHub organization (e.g., ``"open-telemetry"``).
            bot_login: GitHub username owning the forks (e.g.,
                ``"opentelemetrybot"``).
            request_fn: Optional HTTP request callable for offline unit tests.
            sleep: Sleep function used while polling for asynchronous fork
                creation to complete.
            fork_ready_attempts: Maximum polls waiting for a newly created
                fork's default branch ref to appear.
        """
        self._token = token
        self._org = org
        self._bot_login = bot_login
        self._request_fn = request_fn
        self._sleep = sleep
        self._fork_ready_attempts = max(1, fork_ready_attempts)

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        allow_statuses: tuple[int, ...] = (),
    ) -> tuple[int, Any]:
        """Execute an authenticated GitHub REST API request.

        Args:
            method: HTTP verb (``GET``, ``POST``, ``PUT``, ``PATCH``).
            path: API path starting with ``/`` (may include query string).
            payload: Optional JSON-serializable request body.
            allow_statuses: Non-2xx status codes to return as ``(status, None)``
                instead of raising ``RuntimeError``.

        Returns:
            Tuple of ``(status_code, decoded_json_or_none)``.
        """
        if self._request_fn is not None:
            return self._request_fn(method, path, payload, allow_statuses)

        url = f"{API_ROOT}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except HTTPError as error:
            raw = error.read()
            if error.code in allow_statuses:
                return error.code, None
            raise RuntimeError(
                f"GitHub API {method} {path} returned {error.code}: "
                f"{raw.decode('utf-8', errors='replace')[:300]}"
            ) from error
        except URLError as error:
            raise RuntimeError(f"GitHub API {method} {path} failed: {error}") from error

    def _find_open_bot_pr(self, repo: str, head_filter: str) -> dict[str, Any] | None:
        """Return the existing open bot PR for ``repo``, if one exists."""
        _, open_prs = self._request(
            "GET",
            f"/repos/{quote(self._org)}/{quote(repo)}/pulls?state=open&head={quote(head_filter)}",
        )
        return open_prs[0] if isinstance(open_prs, list) and open_prs else None

    def _close_pr_with_comment(
        self,
        repo: str,
        pr_number: int,
        comment_body: str,
    ) -> dict[str, Any]:
        """Post a closing explanation comment and close ``pr_number``."""
        self._request(
            "POST",
            f"/repos/{quote(self._org)}/{quote(repo)}/issues/{pr_number}/comments",
            {"body": comment_body},
        )
        self._request(
            "PATCH",
            f"/repos/{quote(self._org)}/{quote(repo)}/pulls/{pr_number}",
            {"state": "closed"},
        )
        return {"repository": repo, "result": "closed", "pr_number": pr_number}

    def _is_in_cooldown(
        self,
        repo: str,
        head_filter: str,
        *,
        now: datetime,
        cooldown_days: int,
    ) -> bool:
        """Check whether recent closed PRs on the bot branch are in cooldown."""
        _, closed_prs = self._request(
            "GET",
            f"/repos/{quote(self._org)}/{quote(repo)}/pulls?state=closed&head={quote(head_filter)}&per_page=10",
        )
        return isinstance(closed_prs, list) and in_cooldown(
            closed_prs, now=now, cooldown_days=cooldown_days
        )

    def _read_repo_file(
        self,
        owner: str,
        repo: str,
        file_path: str,
        ref: str,
    ) -> tuple[str | None, str | None]:
        """Read ``file_path`` at ``ref`` in ``owner/repo``.

        Returns:
            Tuple of ``(blob_sha, decoded_utf8_content)``, or ``(None, None)``
            if the file does not exist at ``ref``.
        """
        status, existing_file = self._request(
            "GET",
            f"/repos/{quote(owner)}/{quote(repo)}/contents/{file_path}?ref={quote(ref)}",
            allow_statuses=(404,),
        )
        if status != 200 or not isinstance(existing_file, dict):
            return None, None
        sha = existing_file.get("sha")
        encoded = existing_file.get("content")
        decoded = (
            base64.b64decode(encoded).decode("utf-8")
            if isinstance(encoded, str)
            else None
        )
        return sha, decoded

    def _read_fork_file(
        self,
        repo: str,
        file_path: str,
    ) -> tuple[str | None, str | None]:
        """Read ``file_path`` from ``PR_BRANCH`` in the bot's fork."""
        return self._read_repo_file(self._bot_login, repo, file_path, PR_BRANCH)

    def _pr_has_maintainer_edits(
        self,
        repo: str,
        pr_number: int,
        file_path: str,
    ) -> bool:
        """Return True if maintainers have edited commits or extra files on an open PR."""
        _, commits = self._request(
            "GET",
            f"/repos/{quote(self._org)}/{quote(repo)}/pulls/{pr_number}/commits?per_page=100",
        )
        if isinstance(commits, list):
            for commit in commits:
                author = commit.get("author") if isinstance(commit, dict) else None
                login = author.get("login") if isinstance(author, dict) else None
                if not isinstance(login, str) or login.casefold() != self._bot_login.casefold():
                    return True

        _, files = self._request(
            "GET",
            f"/repos/{quote(self._org)}/{quote(repo)}/pulls/{pr_number}/files?per_page=100",
        )
        if isinstance(files, list):
            for entry in files:
                filename = entry.get("filename") if isinstance(entry, dict) else None
                if isinstance(filename, str) and filename != file_path:
                    return True

        return False

    def _commit_file_to_fork_branch(
        self,
        repo: str,
        file_path: str,
        content: str,
        commit_message: str,
        *,
        existing_sha: str | None = None,
    ) -> None:
        """Create or update ``file_path`` on ``PR_BRANCH`` in the bot's fork."""
        put_payload: dict[str, Any] = {
            "message": commit_message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": PR_BRANCH,
        }
        if existing_sha is not None:
            put_payload["sha"] = existing_sha
        self._request(
            "PUT",
            f"/repos/{quote(self._bot_login)}/{quote(repo)}/contents/{file_path}",
            put_payload,
        )

    def _create_or_update_pr(
        self,
        repo: str,
        *,
        open_pr: dict[str, Any] | None,
        head_filter: str,
        default_branch: str,
        title: str,
        body: str,
    ) -> dict[str, Any]:
        """Update an existing open PR's metadata or open a new PR upstream."""
        if open_pr is not None:
            number = open_pr["number"]
            self._request(
                "PATCH",
                f"/repos/{quote(self._org)}/{quote(repo)}/pulls/{number}",
                {"title": title, "body": body},
            )
            return {
                "repository": repo,
                "result": "updated",
                "pr_number": number,
                "html_url": open_pr.get("html_url"),
            }

        _, created = self._request(
            "POST",
            f"/repos/{quote(self._org)}/{quote(repo)}/pulls",
            {
                "title": title,
                "head": head_filter,
                "base": default_branch,
                "body": body,
            },
        )
        return {
            "repository": repo,
            "result": "created",
            "pr_number": created["number"],
            "html_url": created.get("html_url"),
        }

    def apply(
        self,
        action: PlannedAction,
        *,
        default_branch: str,
        now: datetime,
        cooldown_days: int = DEFAULT_COOLDOWN_DAYS,
    ) -> dict[str, Any]:
        """Execute a single ``PlannedAction`` against GitHub.

        Args:
            action: Planned onboarding, downgrade, or auto-close action.
            default_branch: Upstream repository's default branch name.
            now: Current UTC timestamp for cooldown evaluation.
            cooldown_days: Cooldown window after an unmerged bot PR close.

        Returns:
            Result dictionary with ``repository``, ``result`` (``noop``,
            ``closed``, ``skipped_cooldown``, ``updated``, or ``created``),
            and PR metadata when applicable.
        """
        repo = action.repository
        head_filter = f"{self._bot_login}:{PR_BRANCH}"
        open_pr = self._find_open_bot_pr(repo, head_filter)

        if action.action == "close_if_open":
            if not open_pr:
                return {"repository": repo, "result": "noop"}
            return self._close_pr_with_comment(repo, open_pr["number"], action.body)

        if open_pr is None and self._is_in_cooldown(
            repo, head_filter, now=now, cooldown_days=cooldown_days
        ):
            return {"repository": repo, "result": "skipped_cooldown"}

        # Revalidate the live upstream declaration before touching any PR branch
        # so stale snapshots cannot overwrite a newly added file or turn a
        # planned downgrade into an upgrade.
        _, upstream_content = self._read_repo_file(
            self._org, repo, action.file_path, default_branch
        )
        if action.action == "onboard":
            if upstream_content is not None:
                return {
                    "repository": repo,
                    "result": "skipped_stale_declaration",
                    "reason": f"{action.file_path} already exists on {default_branch}",
                }
        elif action.action == "downgrade":
            if upstream_content is None:
                return {
                    "repository": repo,
                    "result": "skipped_stale_declaration",
                    "reason": f"{action.file_path} no longer exists on {default_branch}",
                }
            live_cfg = parse_otel_security_yaml(upstream_content)
            if not live_cfg.valid or live_cfg.commitment_level != action.current_level:
                return {
                    "repository": repo,
                    "result": "skipped_stale_declaration",
                    "reason": (
                        f"live commitment_level on {default_branch} is "
                        f"{live_cfg.commitment_level!r} (valid={live_cfg.valid}), "
                        f"expected {action.current_level!r}"
                    ),
                }

        # Never force-reset an open PR branch that maintainers have edited
        # (e.g., updating commitment_level or adding .github/security-insights.yml).
        if open_pr is not None:
            if self._pr_has_maintainer_edits(repo, open_pr["number"], action.file_path):
                return {
                    "repository": repo,
                    "result": "skipped_maintainer_edits",
                    "pr_number": open_pr["number"],
                    "html_url": open_pr.get("html_url"),
                }
            if action.action == "onboard":
                # Keep the existing onboarding branch intact and only refresh
                # the PR body checklist.
                return self._create_or_update_pr(
                    repo,
                    open_pr=open_pr,
                    head_filter=head_filter,
                    default_branch=default_branch,
                    title=action.title,
                    body=action.body,
                )

        # Ensure the fork exists, sync its default branch with upstream so all
        # upstream commits exist in the fork's object DB, and reset PR_BRANCH.
        self._ensure_fork(repo, default_branch)
        base_sha = self._sync_fork_default_branch(repo, default_branch)
        self._sync_fork_branch(repo, base_sha)

        existing_sha, existing_content = self._read_fork_file(repo, action.file_path)
        if action.action == "downgrade":
            # Always apply a surgical commitment_level update to the live
            # upstream file so comments and formatting are preserved.
            if existing_content is None:
                raise RuntimeError(
                    f"Cannot downgrade {repo}: {action.file_path} was not found on {default_branch}"
                )
            file_content = update_commitment_level_yaml(
                existing_content, action.proposed_level
            )
        else:
            if action.file_content is None:
                raise RuntimeError(
                    f"Missing file_content for {action.action} action on {repo}"
                )
            file_content = action.file_content

        self._commit_file_to_fork_branch(
            repo,
            action.file_path,
            file_content,
            action.title,
            existing_sha=existing_sha,
        )

        return self._create_or_update_pr(
            repo,
            open_pr=open_pr,
            head_filter=head_filter,
            default_branch=default_branch,
            title=action.title,
            body=action.body,
        )

    def _ensure_fork(self, repo: str, default_branch: str) -> None:
        """Ensure a bot fork exists and wait for asynchronous fork setup."""
        status, _ = self._request(
            "GET",
            f"/repos/{quote(self._bot_login)}/{quote(repo)}",
            allow_statuses=(404,),
        )
        if status != 404:
            return

        self._request(
            "POST",
            f"/repos/{quote(self._org)}/{quote(repo)}/forks",
            {"default_branch_only": True},
        )
        # GitHub creates forks asynchronously (HTTP 202); poll until the
        # fork's default branch ref is readable before touching Git refs.
        for attempt in range(self._fork_ready_attempts):
            ref_status, _ = self._request(
                "GET",
                f"/repos/{quote(self._bot_login)}/{quote(repo)}/git/ref/heads/{quote(default_branch)}",
                allow_statuses=(404, 409),
            )
            if ref_status == 200:
                return
            if attempt + 1 < self._fork_ready_attempts:
                self._sleep(min(float(2**attempt), 10.0))

        raise RuntimeError(
            f"Fork {self._bot_login}/{repo} did not become ready on branch "
            f"{default_branch} after {self._fork_ready_attempts} attempts"
        )

    def _sync_fork_default_branch(self, repo: str, default_branch: str) -> str:
        """Sync the bot fork's default branch with upstream and return its HEAD SHA.

        Calls GitHub's ``merge-upstream`` endpoint first so upstream commits
        are copied into the fork's Git object database before updating
        ``PR_BRANCH``.
        """
        self._request(
            "POST",
            f"/repos/{quote(self._bot_login)}/{quote(repo)}/merge-upstream",
            {"branch": default_branch},
        )
        _, fork_ref = self._request(
            "GET",
            f"/repos/{quote(self._bot_login)}/{quote(repo)}/git/ref/heads/{quote(default_branch)}",
        )
        return fork_ref["object"]["sha"]

    def _sync_fork_branch(self, repo: str, sha: str) -> None:
        """Create or force-reset ``PR_BRANCH`` on the bot fork to ``sha``."""
        status, _ = self._request(
            "GET",
            f"/repos/{quote(self._bot_login)}/{quote(repo)}/git/ref/heads/{quote(PR_BRANCH)}",
            allow_statuses=(404,),
        )
        if status == 404:
            self._request(
                "POST",
                f"/repos/{quote(self._bot_login)}/{quote(repo)}/git/refs",
                {"ref": f"refs/heads/{PR_BRANCH}", "sha": sha},
            )
        else:
            self._request(
                "PATCH",
                f"/repos/{quote(self._bot_login)}/{quote(repo)}/git/refs/heads/{quote(PR_BRANCH)}",
                {"sha": sha, "force": True},
            )


def _build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``propose_pr.py``."""
    parser = argparse.ArgumentParser(
        description="Plan or publish security posture onboarding/downgrade PRs."
    )
    parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Path to the evaluated snapshot JSON emitted by evaluate.py.",
    )
    parser.add_argument(
        "--org",
        default="open-telemetry",
        help="Target GitHub organization (default: open-telemetry).",
    )
    parser.add_argument(
        "--bot-login",
        default="opentelemetrybot",
        help="GitHub account that owns the forks used to open PRs.",
    )
    parser.add_argument(
        "--grace-days",
        type=int,
        default=DEFAULT_GRACE_DAYS,
        help="Consecutive failing days required before opening a downgrade PR.",
    )
    parser.add_argument(
        "--cooldown-days",
        type=int,
        default=DEFAULT_COOLDOWN_DAYS,
        help="Days to wait after an unmerged PR close before reopening.",
    )
    parser.add_argument(
        "--no-onboarding",
        action="store_true",
        help="Do not plan onboarding PRs for repos missing .github/otel-security.yaml.",
    )
    parser.add_argument(
        "--allowlist",
        help="Comma-separated repository names to restrict PR actions to (for pilots).",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Actually create/update PRs via GitHub API (default is dry-run).",
    )
    parser.add_argument(
        "--plan-output",
        type=Path,
        help="Optional path to write planned PR actions as JSON.",
    )
    return parser


def main() -> None:
    """CLI entrypoint for planning or publishing security posture PRs."""
    args = _build_arg_parser().parse_args()

    evaluated = json.loads(args.input.read_text(encoding="utf-8"))
    allowlist = (
        {item.strip() for item in args.allowlist.split(",") if item.strip()}
        if args.allowlist
        else None
    )
    existing_yaml_by_repo = _collect_existing_yaml_for_downgrades(
        evaluated,
        org=args.org,
        grace_days=args.grace_days,
        allowlist=allowlist,
    )
    actions = plan_actions(
        evaluated,
        grace_days=args.grace_days,
        include_onboarding=not args.no_onboarding,
        allowlist=allowlist,
        existing_yaml_by_repo=existing_yaml_by_repo,
    )

    if args.plan_output:
        args.plan_output.parent.mkdir(parents=True, exist_ok=True)
        args.plan_output.write_text(
            json.dumps([action.to_dict() for action in actions], indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )

    if not args.publish:
        summary = {
            "mode": "dry-run",
            "planned_onboard": sum(1 for a in actions if a.action == "onboard"),
            "planned_downgrade": sum(1 for a in actions if a.action == "downgrade"),
            "planned_close_if_open": sum(
                1 for a in actions if a.action == "close_if_open"
            ),
        }
        print(json.dumps(summary, sort_keys=True))
        return

    token = os.environ.get("OPENTELEMETRYBOT_GITHUB_TOKEN") or os.environ.get(
        "GH_TOKEN"
    )
    if not token:
        raise SystemExit(
            "OPENTELEMETRYBOT_GITHUB_TOKEN (or GH_TOKEN) is required with --publish"
        )

    repo_branches = {
        repo["repository"]: repo.get("default_branch") or "main"
        for repo in evaluated.get("repositories") or []
    }
    publisher = GitHubPrPublisher(token, org=args.org, bot_login=args.bot_login)
    now = datetime.now(UTC)
    results = [
        publisher.apply(
            action,
            default_branch=repo_branches.get(action.repository, "main"),
            now=now,
            cooldown_days=args.cooldown_days,
        )
        for action in actions
    ]
    print(json.dumps({"mode": "publish", "results": results}, sort_keys=True))


if __name__ == "__main__":
    main()
