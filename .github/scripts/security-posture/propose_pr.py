"""Plan and optionally publish security posture onboarding and downgrade PRs.

Runs in --dry-run mode by default. Publishing uses a fork owned by the bot
account (e.g., opentelemetrybot) so no write permissions on target repositories
are required.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from config import (
    LEVEL_RANK,
    OTEL_SECURITY_PATH,
    render_minimal_otel_security_yaml,
    update_commitment_level_yaml,
)


API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "open-telemetry-security-posture-pr-bot"
PR_BRANCH = "automation/security-commitment-level"
DEFAULT_GRACE_DAYS = 14
DEFAULT_COOLDOWN_DAYS = 30
COMMITMENTS_DOC_URL = (
    "https://github.com/open-telemetry/sig-security/blob/main/"
    "docs/security-commitments-level.md"
)
PROPOSAL_URL = "https://github.com/open-telemetry/community/issues/3925"


@dataclass(frozen=True)
class PlannedAction:
    repository: str
    action: str  # onboard | downgrade | close_if_open | none
    current_level: str
    proposed_level: str
    title: str
    body: str
    file_path: str
    file_content: str | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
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
    name = repo["repository"]
    checklist = _format_check_checklist(repo.get("checks") or [], "standard")
    file_content = render_minimal_otel_security_yaml("undeclared")
    title = "chore(security): add .github/otel-security.yaml (undeclared)"
    body = (
        f"This PR adds `{OTEL_SECURITY_PATH}` initialized to `commitment_level: undeclared`, "
        f"enrolling `{name}` in OpenTelemetry's automated security posture tracking "
        f"([proposal]({PROPOSAL_URL}), [security commitment levels]({COMMITMENTS_DOC_URL})).\n\n"
        "Starting at `undeclared` is the default for every active repository and is not a "
        "negative judgment on the repo's security practices. You can:\n\n"
        "- **Merge this PR as-is** to keep the repository explicitly marked `undeclared` "
        "(recommended for non-software/meta repositories or while preparing for `baseline`).\n"
        "- **Opt into `baseline`, `standard`, or `elevated`** by updating `commitment_level` "
        "and adding `scope.description` (and attestations for higher levels) before merging.\n\n"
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

    if existing_yaml:
        file_content = update_commitment_level_yaml(existing_yaml, proposed)
    else:
        file_content = render_minimal_otel_security_yaml(proposed)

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


def plan_actions(
    evaluated: dict[str, Any],
    *,
    grace_days: int = DEFAULT_GRACE_DAYS,
    include_onboarding: bool = True,
    allowlist: set[str] | None = None,
    existing_yaml_by_repo: dict[str, str] | None = None,
) -> list[PlannedAction]:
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
            actions.append(
                PlannedAction(
                    repository=name,
                    action="close_if_open",
                    current_level=repo["declared_level"],
                    proposed_level=repo["declared_level"],
                    title="",
                    body=(
                        "All verifiable checks for "
                        f"`commitment_level: {repo['declared_level']}` are passing again. "
                        "Closing this PR automatically."
                    ),
                    file_path=OTEL_SECURITY_PATH,
                    file_content=None,
                    reason="Repository returned to compliance.",
                )
            )
            continue

        if (
            status == "failing"
            and repo.get("consecutive_failing_days", 0) >= grace_days
            and LEVEL_RANK[repo["observed_level"]] < LEVEL_RANK[repo["declared_level"]]
        ):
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


class GitHubPrPublisher:
    """Publishes or updates fork-based PRs using a bot token."""

    def __init__(self, token: str, *, org: str, bot_login: str) -> None:
        self._token = token
        self._org = org
        self._bot_login = bot_login

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        allow_statuses: tuple[int, ...] = (),
    ) -> tuple[int, Any]:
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

    def apply(
        self,
        action: PlannedAction,
        *,
        default_branch: str,
        now: datetime,
        cooldown_days: int = DEFAULT_COOLDOWN_DAYS,
    ) -> dict[str, Any]:
        repo = action.repository
        head_filter = f"{self._bot_login}:{PR_BRANCH}"
        _, open_prs = self._request(
            "GET",
            f"/repos/{quote(self._org)}/{quote(repo)}/pulls?state=open&head={quote(head_filter)}",
        )
        open_pr = open_prs[0] if isinstance(open_prs, list) and open_prs else None

        if action.action == "close_if_open":
            if not open_pr:
                return {"repository": repo, "result": "noop"}
            number = open_pr["number"]
            self._request(
                "POST",
                f"/repos/{quote(self._org)}/{quote(repo)}/issues/{number}/comments",
                {"body": action.body},
            )
            self._request(
                "PATCH",
                f"/repos/{quote(self._org)}/{quote(repo)}/pulls/{number}",
                {"state": "closed"},
            )
            return {"repository": repo, "result": "closed", "pr_number": number}

        if open_pr is None:
            _, closed_prs = self._request(
                "GET",
                f"/repos/{quote(self._org)}/{quote(repo)}/pulls?state=closed&head={quote(head_filter)}&per_page=10",
            )
            if isinstance(closed_prs, list) and in_cooldown(
                closed_prs, now=now, cooldown_days=cooldown_days
            ):
                return {"repository": repo, "result": "skipped_cooldown"}

        # Ensure fork exists and reset bot branch to upstream default branch HEAD.
        self._ensure_fork(repo)
        _, upstream_ref = self._request(
            "GET",
            f"/repos/{quote(self._org)}/{quote(repo)}/git/ref/heads/{quote(default_branch)}",
        )
        base_sha = upstream_ref["object"]["sha"]
        self._sync_fork_branch(repo, base_sha)

        # Create or update .github/otel-security.yaml on the fork branch.
        assert action.file_content is not None
        status, existing_file = self._request(
            "GET",
            f"/repos/{quote(self._bot_login)}/{quote(repo)}/contents/{action.file_path}?ref={quote(PR_BRANCH)}",
            allow_statuses=(404,),
        )
        put_payload: dict[str, Any] = {
            "message": action.title,
            "content": base64.b64encode(action.file_content.encode("utf-8")).decode(
                "ascii"
            ),
            "branch": PR_BRANCH,
        }
        if status == 200 and isinstance(existing_file, dict):
            put_payload["sha"] = existing_file["sha"]
        self._request(
            "PUT",
            f"/repos/{quote(self._bot_login)}/{quote(repo)}/contents/{action.file_path}",
            put_payload,
        )

        if open_pr is not None:
            number = open_pr["number"]
            self._request(
                "PATCH",
                f"/repos/{quote(self._org)}/{quote(repo)}/pulls/{number}",
                {"title": action.title, "body": action.body},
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
                "title": action.title,
                "head": head_filter,
                "base": default_branch,
                "body": action.body,
            },
        )
        return {
            "repository": repo,
            "result": "created",
            "pr_number": created["number"],
            "html_url": created.get("html_url"),
        }

    def _ensure_fork(self, repo: str) -> None:
        status, _ = self._request(
            "GET",
            f"/repos/{quote(self._bot_login)}/{quote(repo)}",
            allow_statuses=(404,),
        )
        if status == 404:
            self._request(
                "POST",
                f"/repos/{quote(self._org)}/{quote(repo)}/forks",
                {"default_branch_only": True},
            )

    def _sync_fork_branch(self, repo: str, sha: str) -> None:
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Plan or publish security posture onboarding/downgrade PRs."
    )
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--org", default="open-telemetry")
    parser.add_argument("--bot-login", default="opentelemetrybot")
    parser.add_argument("--grace-days", type=int, default=DEFAULT_GRACE_DAYS)
    parser.add_argument("--cooldown-days", type=int, default=DEFAULT_COOLDOWN_DAYS)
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
    args = parser.parse_args()

    evaluated = json.loads(args.input.read_text(encoding="utf-8"))
    allowlist = (
        {item.strip() for item in args.allowlist.split(",") if item.strip()}
        if args.allowlist
        else None
    )
    actions = plan_actions(
        evaluated,
        grace_days=args.grace_days,
        include_onboarding=not args.no_onboarding,
        allowlist=allowlist,
    )

    if args.plan_output:
        args.plan_output.parent.mkdir(parents=True, exist_ok=True)
        args.plan_output.write_text(
            json.dumps([a.to_dict() for a in actions], indent=2, sort_keys=True) + "\n",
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
        r["repository"]: r.get("default_branch") or "main"
        for r in evaluated.get("repositories") or []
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
