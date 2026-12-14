#!/usr/bin/env python3
"""Render and publish the accepted PR dashboard state to the dashboard issue."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

from github_cli import (
    GhCommandError,
    GhNotFoundError,
    TransientGhError,
    detect_repo,
    fetch_latest_draft_transitions,
    gh_api,
    gh_graphql,
    list_open_prs,
    load_team_members,
    normalize_repo,
    repo_state_key,
    run_gh,
)
from dashboard_contracts import DashboardFacts, StoredDashboardResult
from display_cache import DISPLAY_CACHE_FILE, DisplayCache
from display_facts import display_facts
from native_stacks import NativeStack, list_native_stacks
from pull_request_author import effective_author, is_copilot_author
from pull_request_source import (
    PullRequestMetadata,
    fetch_pull_request_source,
    normalize_commits,
    normalize_pull_request,
)
from render import ISSUE_BODY_MAX_CHARS, render_pr_tables
from state import (
    dashboard_markdown_path,
    load_dashboard_state_cache,
    results_from_dashboard_state,
    set_state_dir,
)
import state_branch
import state
from telemetry import session as telemetry_session


DASHBOARD_TITLE = "Pull Request Dashboard"
DASHBOARD_LABEL = "dashboard"
DASHBOARD_LABEL_COLOR = "cfd3d7"
DASHBOARD_LABEL_DESCRIPTION = "Pull request dashboard"


def _parse_string_list_json(raw: str, source: str) -> list[str]:
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"{source} must be valid JSON: {e.msg} at char {e.pos}"
        ) from e
    if not isinstance(values, list) or any(
        not isinstance(value, str) or not value.strip()
        for value in values
    ):
        raise RuntimeError(
            f"{source} must be a JSON array of non-blank strings"
        )
    return values


def parse_labels_to_display_json(raw: str) -> list[str]:
    return _parse_string_list_json(raw, "--labels-to-display-json")


# The queue processor already passes approver teams to every command through
# the environment, so stable-channel scripts need no new flag.
APPROVER_TEAMS_ENV = "APPROVER_TEAMS_JSON"


def parse_approver_teams_json(raw: str) -> list[str]:
    return _parse_string_list_json(raw, APPROVER_TEAMS_ENV)


# GraphQL is used instead of the REST `/repos/{repo}/issues` list endpoint
# because that endpoint has been observed to sometimes omit the existing
# open, `dashboard`-labeled issue from its results (across every sort, page
# size, and `since` variant), even though `GET /repos/{repo}/issues/<n>` and
# the GraphQL `repository.issues` connection both still return it. When that
# happens via REST, this script would create a duplicate dashboard issue
# instead of updating the existing one.
_FIND_DASHBOARD_ISSUE_QUERY = """
query ($owner: String!, $name: String!, $label: String!, $after: String) {
  rateLimit { cost }
  repository(owner: $owner, name: $name) {
    issues(
      first: 100
      after: $after
      states: OPEN
      filterBy: { labels: [$label] }
      orderBy: { field: CREATED_AT, direction: ASC }
    ) {
      pageInfo { hasNextPage endCursor }
      nodes { number title }
    }
  }
}
"""


def find_dashboard_issue(repo: str) -> int | None:
    owner, _, name = repo.partition("/")
    after: str | None = None
    while True:
        data = gh_graphql(
            _FIND_DASHBOARD_ISSUE_QUERY,
            {"owner": owner, "name": name, "label": DASHBOARD_LABEL, "after": after},
            operation="find_dashboard_issue",
        )
        connection = data["data"]["repository"]["issues"]
        for node in connection["nodes"]:
            if node["title"] == DASHBOARD_TITLE:
                return node["number"]
        page_info = connection["pageInfo"]
        if not page_info["hasNextPage"]:
            return None
        after = page_info["endCursor"] or ""


def ensure_dashboard_label(repo: str) -> None:
    label = run_gh([
        "gh",
        "label",
        "list",
        "--repo",
        repo,
        "--limit",
        "1000",
        "--json",
        "name",
        "--jq",
        f'.[] | select(.name == "{DASHBOARD_LABEL}") | .name',
    ]).strip()
    if label:
        return

    print("creating dashboard label", file=sys.stderr)
    run_gh([
        "gh",
        "label",
        "create",
        DASHBOARD_LABEL,
        "--repo",
        repo,
        "--color",
        DASHBOARD_LABEL_COLOR,
        "--description",
        DASHBOARD_LABEL_DESCRIPTION,
    ])


def publish_dashboard(repo: str, dashboard_body: Path) -> None:
    if not dashboard_body.exists():
        raise RuntimeError(f"dashboard markdown not found: {dashboard_body}")

    number = find_dashboard_issue(repo)
    if number is not None:
        print(f"publishing dashboard issue #{number}", file=sys.stderr)
        run_gh([
            "gh",
            "issue",
            "edit",
            str(number),
            "--repo",
            repo,
            "--body-file",
            str(dashboard_body),
        ])
        return

    print("creating dashboard issue", file=sys.stderr)
    ensure_dashboard_label(repo)
    run_gh([
        "gh",
        "issue",
        "create",
        "--repo",
        repo,
        "--title",
        DASHBOARD_TITLE,
        "--label",
        DASHBOARD_LABEL,
        "--body-file",
        str(dashboard_body),
    ])


def publishable_prs(
    prs: list[dict[str, Any]],
    results: Iterable[StoredDashboardResult],
) -> list[dict[str, Any]]:
    result_numbers = {result.pr_number for result in results}
    return [
        pr
        for pr in prs
        if pr.get("isDraft") or pr.get("number") in result_numbers
    ]


def _display_author(repo: str, metadata: PullRequestMetadata) -> str:
    author = effective_author(metadata)
    if not is_copilot_author(author):
        return author
    commits = normalize_commits(
        gh_api(f"/repos/{repo}/pulls/{metadata.number}/commits?per_page=1")
    )
    return effective_author(metadata, commits)


def add_draft_authors(repo: str, prs: list[dict[str, Any]]) -> None:
    for pr in prs:
        if pr.get("isDraft"):
            pr["effectiveAuthor"] = _display_author(repo, normalize_pull_request(pr))


def add_draft_since(repo: str, prs: list[dict[str, Any]]) -> None:
    drafts = [pr for pr in prs if pr.get("isDraft")]
    if not drafts:
        return
    transitions = fetch_latest_draft_transitions(
        repo,
        [pr["number"] for pr in drafts],
    )
    for pr in drafts:
        pr["draftSince"] = transitions.get(pr["number"]) or pr.get("createdAt")


def collect_display_metadata(
    repo: str,
    prs: list[dict[str, Any]],
    results: Iterable[StoredDashboardResult],
    approver_logins: frozenset[str],
    display_cache: DisplayCache | None = None,
) -> tuple[tuple[NativeStack, ...], dict[int, DashboardFacts]]:
    by_number = {pr["number"]: pr for pr in prs}
    stacks: tuple[NativeStack, ...] = ()
    stack_metadata_available = True
    if prs:
        try:
            stacks = list_native_stacks(repo, set(by_number))
        except (GhCommandError, GhNotFoundError, TransientGhError, ValueError):
            stack_metadata_available = False
            print(
                "warning: native stack metadata unavailable; "
                "publishing the regular dashboard",
                file=sys.stderr,
            )
    titles = {number: pr.get("title", "") for number, pr in by_number.items()}
    cached_numbers = {result.pr_number for result in results}
    needed = {pr["number"] for pr in prs if pr.get("isDraft")}
    needed.update(
        member.number
        for stack in stacks
        for member in stack.members
        if member.number not in cached_numbers
    )
    if display_cache is not None:
        result = _collect_cached_display_metadata(
            repo, prs, stacks, titles, needed, approver_logins, display_cache,
        )
        if stack_metadata_available:
            display_cache.prune(needed)
        return result
    facts: dict[int, DashboardFacts] = {}
    owner, name = repo.split("/", 1)
    for number in sorted(needed):
        try:
            source = fetch_pull_request_source(
                repo, owner, name, number,
                include_commits=False,
                include_display_details=True,
            )
            titles[number] = source.pull_request.title
            listed = by_number.get(number) or {}
            author = listed.get("effectiveAuthor") or _display_author(repo, source.pull_request)
        except (GhCommandError, GhNotFoundError, TransientGhError) as error:
            print(
                f"warning: display facts unavailable for PR #{number}: {error}",
                file=sys.stderr,
            )
            continue
        facts[number] = display_facts(source, author, approver_logins)
    return (
        tuple(replace(
            stack,
            members=tuple(
                replace(member, title=titles.get(member.number, ""))
                for member in stack.members
            ),
        ) for stack in stacks),
        facts,
    )


def _collect_cached_display_metadata(
    repo: str,
    prs: list[dict[str, Any]],
    stacks: tuple[NativeStack, ...],
    titles: dict[int, str],
    needed: set[int],
    approver_logins: frozenset[str],
    cache: DisplayCache,
) -> tuple[tuple[NativeStack, ...], dict[int, DashboardFacts]]:
    by_number = {pr["number"]: pr for pr in prs}
    owner, name = repo.split("/", 1)
    identities: dict[int, tuple[str, bool]] = {}
    identity_errors: set[int] = set()
    for number in sorted(needed):
        listed = by_number.get(number)
        head_sha = (listed or {}).get("headRefOid")
        is_draft = bool((listed or {}).get("isDraft"))
        if not isinstance(head_sha, str) or not head_sha:
            try:
                # The open PR listing carries its REST head SHA. Closed stack
                # members are resolved with the lightweight REST pull endpoint.
                pull = gh_api(f"/repos/{repo}/pulls/{number}")
                head = pull.get("head") if isinstance(pull, dict) else None
                head_sha = head.get("sha") if isinstance(head, dict) else None
                if not isinstance(head_sha, str) or not head_sha:
                    raise ValueError(f"PR #{number} has no live head SHA")
                is_draft = pull.get("draft") is True
            except (GhCommandError, GhNotFoundError, TransientGhError, ValueError):
                cache.mark_dirty(number)
                identity_errors.add(number)
                print(
                    f"warning: display cache identity unavailable for PR #{number}",
                    file=sys.stderr,
                )
                continue
        identities[number] = (head_sha, is_draft)

    ttl_due = cache.ttl_refresh_numbers(identities, approver_logins)
    refresh: set[int] = set()
    for number, (head_sha, is_draft) in identities.items():
        if (
            cache.matching(number, head_sha, is_draft, approver_logins) is None
            or number in cache.dirty_pr_numbers
            or number in ttl_due
        ):
            refresh.add(number)

    facts: dict[int, DashboardFacts] = {}
    cache_hits: set[int] = set()
    stale: set[int] = set()
    successful_refreshes: set[int] = set()
    deferred: set[int] = set()
    for number, (head_sha, is_draft) in identities.items():
        if number in refresh:
            continue
        entry = cache.matching(number, head_sha, is_draft, approver_logins)
        if entry is not None:
            cache_hits.add(number)
            if cache.is_expired(entry):
                stale.add(number)
                deferred.add(number)
                print(
                    f"warning: using stale same-head display cache for PR #{number}",
                    file=sys.stderr,
                )
            facts[number] = entry.facts
            if number not in by_number:
                titles[number] = entry.title
            if number in by_number and is_draft:
                by_number[number]["effectiveAuthor"] = entry.effective_author
                by_number[number]["draftSince"] = entry.draft_since

    fetched: dict[int, tuple[Any, str, DashboardFacts]] = {}
    for number in sorted(refresh):
        try:
            source = fetch_pull_request_source(
                repo, owner, name, number,
                include_commits=False,
                include_display_details=True,
            )
            # The detailed snapshot must still describe the live head used to
            # select the cache entry; never attach facts to a different head.
            identity = identities[number]
            if (
                source.pull_request.head_sha != identity[0]
                or source.pull_request.is_draft != identity[1]
            ):
                cache.mark_dirty(number)
                identity_errors.add(number)
                print(
                    f"warning: display facts changed head or draft status for PR #{number}; "
                    "leaving refresh due",
                    file=sys.stderr,
                )
                continue
            titles[number] = source.pull_request.title
            if source.checks is None:
                raise TransientGhError("display checks unavailable")
            author = _display_author(repo, source.pull_request)
            fetched[number] = (
                source,
                author,
                display_facts(source, author, approver_logins),
            )
        except (GhCommandError, GhNotFoundError, TransientGhError) as error:
            if number in ttl_due and number not in cache.dirty_pr_numbers:
                cache.mark_ttl_failed(number)
            else:
                cache.mark_dirty(number)
            print(
                f"warning: display facts unavailable for PR #{number} "
                f"({type(error).__name__})",
                file=sys.stderr,
            )

    draft_numbers = [
        number
        for number, (source, _, _) in fetched.items()
        if source.pull_request.is_draft
    ]
    transitions: dict[int, str] = {}
    transition_error: Exception | None = None
    if draft_numbers:
        try:
            transitions = fetch_latest_draft_transitions(repo, draft_numbers)
        except (GhCommandError, GhNotFoundError, TransientGhError) as error:
            transition_error = error

    for number, (source, author, pr_facts) in fetched.items():
        metadata = source.pull_request
        draft_since = ""
        if metadata.is_draft:
            if transition_error is not None:
                stale.add(number)
                if number in ttl_due and number not in cache.dirty_pr_numbers:
                    cache.mark_ttl_failed(number)
                else:
                    cache.mark_dirty(number)
                print(
                    f"warning: draft transition unavailable for PR #{number} "
                    f"({type(transition_error).__name__})",
                    file=sys.stderr,
                )
                entry = cache.matching(
                    number, metadata.head_sha, metadata.is_draft, approver_logins,
                )
                draft_since = (entry.draft_since if entry else "") or metadata.created_at
            else:
                draft_since = transitions.get(number) or metadata.created_at
            if number in by_number:
                by_number[number]["effectiveAuthor"] = author
                by_number[number]["draftSince"] = draft_since
        facts[number] = pr_facts
        if not metadata.is_draft or transition_error is None:
            cache.store(
                number,
                head_sha=metadata.head_sha,
                is_draft=metadata.is_draft,
                approver_logins=approver_logins,
                title=metadata.title,
                draft_since=draft_since,
                effective_author=author,
                facts=pr_facts,
            )
            successful_refreshes.add(number)

    for number in refresh - set(fetched) - identity_errors:
        entry = cache.matching(
            number, identities[number][0], identities[number][1], approver_logins,
        )
        if entry is not None:
            cache_hits.add(number)
            stale.add(number)
            print(
                f"warning: using stale same-head display cache for PR #{number}",
                file=sys.stderr,
            )
            facts[number] = entry.facts
            if number not in by_number:
                titles.setdefault(number, entry.title)
            if number in by_number and entry.is_draft:
                by_number[number]["effectiveAuthor"] = entry.effective_author
                by_number[number]["draftSince"] = entry.draft_since

    _report_display_cache_metrics(
        repo,
        cache,
        cache_hits=len(cache_hits),
        refresh_attempted=len(refresh),
        refresh_success=len(successful_refreshes),
        refresh_failed=len(refresh - successful_refreshes),
        stale=len(stale),
        unavailable=len(needed - facts.keys()),
        deferred=len(deferred),
    )
    return (
        tuple(replace(
            stack,
            members=tuple(
                replace(member, title=titles.get(member.number, ""))
                for member in stack.members
            ),
        ) for stack in stacks),
        facts,
    )


def _report_display_cache_metrics(
    repo: str,
    cache: DisplayCache,
    **counts: int,
) -> None:
    print(json.dumps({
        "event": "dashboard_display_cache",
        "repo": repo,
        **counts,
        "oldest_overdue_seconds": cache.oldest_overdue_seconds(),
        "oldest_overdue_partial": bool(cache.dirty_pr_numbers - cache.entries.keys()),
    }, sort_keys=True), file=sys.stderr)


def _parse_display_invalidations(raw: str) -> set[int]:
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError(
            f"PR_DASHBOARD_DISPLAY_INVALIDATE_JSON must be valid JSON: {error.msg}"
        ) from error
    if (
        not isinstance(values, list)
        or any(type(number) is not int or number <= 0 for number in values)
    ):
        raise RuntimeError(
            "PR_DASHBOARD_DISPLAY_INVALIDATE_JSON must be an array of positive PR numbers"
        )
    return set(values)


def render_dashboard_markdown(
    repo: str,
    labels_to_display: list[str] | None = None,
    approver_teams: list[str] | None = None,
    display_cache: DisplayCache | None = None,
    markdown_path: Path | None = None,
) -> Path:
    dashboard_state = load_dashboard_state_cache()
    if dashboard_state is None:
        raise RuntimeError("dashboard state not found")

    approver_logins = frozenset(
        load_team_members(repo.split("/", 1)[0], approver_teams)
        if approver_teams
        else ()
    )
    open_prs = list_open_prs(repo)
    open_non_draft_pr_numbers = {p["number"] for p in open_prs if not p.get("isDraft")}
    results = results_from_dashboard_state(dashboard_state, open_non_draft_pr_numbers)
    prs = publishable_prs(open_prs, results)
    skip_drafts = False
    stacks: tuple[NativeStack, ...] = ()
    facts: dict[int, DashboardFacts] = {}
    if any(pr.get("isDraft") for pr in prs):
        non_draft_md = render_pr_tables(
            [pr for pr in prs if not pr.get("isDraft")],
            results,
            max_chars=None,
            labels_to_display=labels_to_display,
            approver_logins=approver_logins,
            repo=repo,
        )
        skip_drafts = len(non_draft_md) >= ISSUE_BODY_MAX_CHARS
        if not skip_drafts:
            if display_cache is None:
                add_draft_authors(repo, prs)
                add_draft_since(repo, prs)
    if not skip_drafts:
        stacks, facts = collect_display_metadata(
            repo, open_prs, results, approver_logins, display_cache,
        )
    elif display_cache is not None:
        _report_display_cache_metrics(
            repo, display_cache,
            cache_hits=0, refresh_attempted=0, refresh_success=0, refresh_failed=0,
            stale=0, unavailable=0, deferred=len(display_cache.entries),
        )
    md = render_pr_tables(
        prs,
        results,
        skip_drafts=skip_drafts,
        labels_to_display=labels_to_display,
        approver_logins=approver_logins,
        repo=repo,
        stacks=stacks,
        display_facts=facts,
    )
    output_path = markdown_path or dashboard_markdown_path()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(md, encoding="utf-8")
    print(
        f"rendered dashboard markdown to {output_path.resolve()} "
        f"({len(md)} chars, GitHub issue-body limit is {ISSUE_BODY_MAX_CHARS})",
        file=sys.stderr,
    )
    if len(md) > ISSUE_BODY_MAX_CHARS:
        raise RuntimeError(
            f"rendered dashboard markdown is {len(md)} chars, which exceeds "
            f"GitHub's {ISSUE_BODY_MAX_CHARS}-character issue-body limit"
        )
    return output_path


def publish_accepted_dashboard(
    repo: str,
    state_branch_name: str,
    labels_to_display: list[str] | None = None,
    approver_teams: list[str] | None = None,
) -> None:
    with state_branch.accepted_state_dir(state_branch_name, required=True) as state_dir:
        if state_dir is None:
            raise RuntimeError(f"required state branch not found: {state_branch_name}")
        accepted_repo_dir = state_dir / repo_state_key(repo)
        set_state_dir(accepted_repo_dir)
        delivery_branch = os.environ.get("PR_DASHBOARD_DISPLAY_DELIVERY_BRANCH")
        invalidations_json = os.environ.get("PR_DASHBOARD_DISPLAY_INVALIDATE_JSON")
        if not delivery_branch or invalidations_json is None:
            publish_dashboard(
                repo,
                render_dashboard_markdown(repo, labels_to_display, approver_teams),
            )
            return

        invalidated = _parse_display_invalidations(invalidations_json)
        with state_branch.temporary_state_dir() as delivery_checkout:
            repo_delivery_dir = delivery_checkout / repo_state_key(repo)

            def prepare_invalidations() -> int:
                repo_delivery_dir = delivery_checkout / repo_state_key(repo)
                state.set_delivery_state_dirs(repo_delivery_dir, accepted_repo_dir)
                if not state.claim_delivery_versions():
                    raise RuntimeError(
                        "newer dashboard delivery versions are active; display cache update skipped"
                    )
                if invalidated:
                    cache = DisplayCache.load(repo_delivery_dir / DISPLAY_CACHE_FILE)
                    for number in invalidated:
                        cache.mark_dirty(number)
                    cache.save()
                return 0

            status = state_branch.push_state_changes(
                delivery_checkout,
                "Record pull request dashboard display invalidations",
                prepare_invalidations,
                state_branch=delivery_branch,
                add_paths=[repo_state_key(repo)],
            )
            if status != 0:
                raise RuntimeError(
                    f"display cache invalidations could not be durably saved: status {status}"
                )

            state.set_delivery_state_dirs(repo_delivery_dir, accepted_repo_dir)
            cache = DisplayCache.load(repo_delivery_dir / DISPLAY_CACHE_FILE)
            baseline = DisplayCache.load(repo_delivery_dir / DISPLAY_CACHE_FILE)
            body = render_dashboard_markdown(
                repo,
                labels_to_display,
                approver_teams,
                cache,
                markdown_path=accepted_repo_dir / "pull-request-dashboard.md",
            )
            publish_dashboard(repo, body)

            def persist_display_cache() -> int:
                state.set_delivery_state_dirs(repo_delivery_dir, accepted_repo_dir)
                if not state.claim_delivery_versions():
                    raise RuntimeError(
                        "newer dashboard delivery versions are active; display cache write skipped"
                    )
                latest = DisplayCache.load(repo_delivery_dir / DISPLAY_CACHE_FILE)
                latest.apply_delta(cache, baseline)
                latest.save()
                return 0

            status = state_branch.push_state_changes(
                delivery_checkout,
                "Update pull request dashboard display cache",
                persist_display_cache,
                state_branch=delivery_branch,
                add_paths=[repo_state_key(repo)],
            )
            if status != 0:
                raise RuntimeError(f"display cache could not be durably saved: status {status}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", help="target repository name, e.g. opentelemetry-java-instrumentation")
    parser.add_argument(
        "--state-branch",
        required=True,
        help="git branch used for workflow state",
    )
    parser.add_argument(
        "--large-repo",
        action="store_true",
        help="deprecated compatibility flag; dashboard sizing is always automatic",
    )
    parser.add_argument(
        "--labels-to-display-json",
        default="[]",
        help="JSON array of label name patterns to display",
    )
    args = parser.parse_args()

    repo = normalize_repo(args.repo) if args.repo else detect_repo()
    publish_accepted_dashboard(
        repo,
        args.state_branch,
        parse_labels_to_display_json(args.labels_to_display_json),
        parse_approver_teams_json(os.environ.get(APPROVER_TEAMS_ENV) or "[]"),
    )
    return 0


if __name__ == "__main__":
    with telemetry_session(name="publish_dashboard.py"):
        sys.exit(main())
