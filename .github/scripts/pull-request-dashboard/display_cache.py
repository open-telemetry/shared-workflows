"""Versioned cache of display-only pull request facts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any
from uuid import uuid4

from dashboard_contracts import DashboardFacts, ReviewerSummary
from state import DISPLAY_CACHE_STATE_VERSION


DISPLAY_CACHE_FILE = "display-cache.json"
DISPLAY_CACHE_TTL = timedelta(hours=24)
MAX_TTL_REFRESHES_PER_PUBLISH = 12
TTL_RETRY_REFRESH_SHARE = 3

_FACT_FIELDS = (
    "author",
    "head_sha",
    "is_draft",
    "reviewers",
    "copilot_review_requested",
    "copilot_review_outstanding",
    "copilot_review_unreported",
    "copilot_review_request_needed",
    "copilot_review_request_in_flight",
    "route_held_for_gates",
    "ci_failing_count",
    "ci_pending_count",
    "ci_maintainer_action_required_count",
    "conflicts",
)


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("display cache timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _encode_facts(facts: DashboardFacts) -> dict[str, Any]:
    return {
        "author": facts.author,
        "head_sha": facts.head_sha,
        "is_draft": facts.is_draft,
        "reviewers": [
            {
                "login": reviewer.login,
                "approved": reviewer.approved,
                "approved_non_team": reviewer.approved_non_team,
                "pending_review": reviewer.pending_review,
                "changes_requested": reviewer.changes_requested,
                "open_thread": reviewer.open_thread,
                "unresolved_thread": reviewer.unresolved_thread,
                "top_level_feedback": reviewer.top_level_feedback,
            }
            for reviewer in facts.reviewers
        ],
        "copilot_review_requested": facts.copilot_review_requested,
        "copilot_review_outstanding": facts.copilot_review_outstanding,
        "copilot_review_unreported": facts.copilot_review_unreported,
        "copilot_review_request_needed": facts.copilot_review_request_needed,
        "copilot_review_request_in_flight": facts.copilot_review_request_in_flight,
        "route_held_for_gates": facts.route_held_for_gates,
        "ci_failing_count": facts.ci_failing_count,
        "ci_pending_count": facts.ci_pending_count,
        "ci_maintainer_action_required_count": facts.ci_maintainer_action_required_count,
        "conflicts": facts.conflicts,
    }


def _decode_facts(value: Any) -> DashboardFacts:
    if not isinstance(value, dict) or set(value) != set(_FACT_FIELDS):
        raise ValueError("invalid display cache facts")
    reviewers = value["reviewers"]
    if not isinstance(reviewers, list):
        raise ValueError("invalid display cache reviewers")
    reviewer_fields = {
        "login", "approved", "approved_non_team", "pending_review",
        "changes_requested", "open_thread", "unresolved_thread",
        "top_level_feedback",
    }
    decoded_reviewers = []
    for reviewer in reviewers:
        if (
            not isinstance(reviewer, dict)
            or set(reviewer) != reviewer_fields
            or not isinstance(reviewer["login"], str)
            or any(type(reviewer[field]) is not bool for field in reviewer_fields - {"login"})
        ):
            raise ValueError("invalid display cache reviewer")
        decoded_reviewers.append(ReviewerSummary(**reviewer))
    for field in (
        "author", "head_sha", "conflicts",
    ):
        if not isinstance(value[field], str):
            raise ValueError(f"invalid display cache {field}")
    if type(value["is_draft"]) is not bool:
        raise ValueError("invalid display cache draft status")
    for field in (
        "copilot_review_requested",
        "copilot_review_outstanding",
        "copilot_review_unreported",
        "copilot_review_request_needed",
        "copilot_review_request_in_flight",
        "route_held_for_gates",
    ):
        if type(value[field]) is not bool:
            raise ValueError(f"invalid display cache {field}")
    counts = (
        "ci_failing_count",
        "ci_pending_count",
        "ci_maintainer_action_required_count",
    )
    for field in counts:
        if value[field] is not None and (
            type(value[field]) is not int or value[field] < 0
        ):
            raise ValueError(f"invalid display cache {field}")
    return DashboardFacts(
        **{
            field: value[field]
            for field in _FACT_FIELDS
            if field != "reviewers"
        },
        reviewers=tuple(decoded_reviewers),
    )


@dataclass(frozen=True)
class DisplayCacheEntry:
    head_sha: str
    is_draft: bool
    approver_logins: tuple[str, ...]
    fetched_at: str
    title: str
    draft_since: str
    effective_author: str
    facts: DashboardFacts


class DisplayCache:
    """In-memory cache transaction; callers persist only after publishing succeeds."""

    def __init__(
        self,
        path: Path,
        entries: dict[int, DisplayCacheEntry] | None = None,
        dirty_pr_numbers: set[int] | None = None,
        ttl_last_attempt: dict[int, str] | None = None,
    ) -> None:
        self.path = path
        self.entries = entries or {}
        self.dirty_pr_numbers = dirty_pr_numbers or set()
        self.ttl_last_attempt = ttl_last_attempt or {}
        self.dirty_tokens: dict[int, str] = {
            number: "legacy" for number in self.dirty_pr_numbers
        }

    @classmethod
    def load(cls, path: Path, invalidated: set[int] | None = None) -> DisplayCache:
        entries: dict[int, DisplayCacheEntry] = {}
        dirty: set[int] = set(invalidated or ())
        dirty_tokens: dict[int, str] = {}
        last_attempt: dict[int, str] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if (
                    not isinstance(data, dict)
                    or data.get("version") != DISPLAY_CACHE_STATE_VERSION
                    or not isinstance(data.get("entries"), dict)
                    or not isinstance(data.get("dirty_pr_numbers"), list)
                    or not isinstance(data.get("dirty_tokens", {}), dict)
                    or not isinstance(data.get("ttl_last_attempt", {}), dict)
                ):
                    raise ValueError("unsupported display cache format")
                for raw_number in data["dirty_pr_numbers"]:
                    if type(raw_number) is not int or raw_number <= 0:
                        raise ValueError("invalid dirty display cache PR number")
                    dirty.add(raw_number)
                for raw_number, token in data.get("dirty_tokens", {}).items():
                    number = int(raw_number)
                    if (
                        number <= 0 or str(number) != raw_number
                        or not isinstance(token, str) or not token
                    ):
                        raise ValueError("invalid display cache dirty token")
                    dirty_tokens[number] = token
                for raw_number, attempt_stamp in data.get("ttl_last_attempt", {}).items():
                    number = int(raw_number)
                    if (
                        number <= 0 or str(number) != raw_number
                        or not isinstance(attempt_stamp, str)
                    ):
                        raise ValueError("invalid display cache TTL attempt")
                    _timestamp(attempt_stamp)
                    last_attempt[number] = attempt_stamp
                for raw_number, raw in data["entries"].items():
                    number = int(raw_number)
                    if (
                        number <= 0 or str(number) != raw_number
                        or not isinstance(raw, dict)
                    ):
                        raise ValueError("invalid display cache entry")
                    head_sha = raw["head_sha"]
                    is_draft = raw["is_draft"]
                    approvers = raw["approver_logins"]
                    fetched_at = raw["fetched_at"]
                    title = raw["title"]
                    draft_since = raw["draft_since"]
                    effective_author = raw["effective_author"]
                    if (
                        not isinstance(head_sha, str) or not head_sha
                        or type(is_draft) is not bool
                        or not isinstance(approvers, list)
                        or any(not isinstance(login, str) for login in approvers)
                        or not isinstance(fetched_at, str)
                        or not isinstance(title, str)
                        or not isinstance(draft_since, str)
                        or not isinstance(effective_author, str)
                    ):
                        raise ValueError("invalid display cache entry fields")
                    _timestamp(fetched_at)
                    entries[number] = DisplayCacheEntry(
                        head_sha=head_sha,
                        is_draft=is_draft,
                        approver_logins=tuple(approvers),
                        fetched_at=fetched_at,
                        title=title,
                        draft_since=draft_since,
                        effective_author=effective_author,
                        facts=_decode_facts(raw["facts"]),
                    )
            except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                print(
                    "warning: ignoring unreadable display cache (invalid cache data)",
                    file=sys.stderr,
                )
                entries = {}
        dirty_tokens = {
            number: dirty_tokens.get(number, "legacy")
            for number in dirty
        }
        cache = cls(path, entries, dirty, last_attempt)
        cache.dirty_tokens = dirty_tokens
        for number in invalidated or ():
            cache.mark_dirty(number)
        return cache

    def matching(
        self,
        number: int,
        head_sha: str,
        is_draft: bool,
        approver_logins: frozenset[str],
    ) -> DisplayCacheEntry | None:
        entry = self.entries.get(number)
        if (
            entry is None
            or entry.head_sha != head_sha
            or entry.is_draft != is_draft
            or entry.approver_logins != tuple(sorted(approver_logins))
        ):
            return None
        return entry

    def ttl_refresh_numbers(
        self,
        identities: dict[int, tuple[str, bool]],
        approver_logins: frozenset[str],
        *,
        now: datetime | None = None,
    ) -> set[int]:
        current_time = now or datetime.now(timezone.utc)
        never_attempted = []
        attempted = []
        for number, (head_sha, is_draft) in identities.items():
            entry = self.matching(number, head_sha, is_draft, approver_logins)
            if (
                entry is not None
                and number not in self.dirty_pr_numbers
                and self.is_expired(entry, now=current_time)
            ):
                fetched_at = _timestamp(entry.fetched_at)
                attempt_stamp = self.ttl_last_attempt.get(number)
                attempt_at = _timestamp(attempt_stamp) if attempt_stamp else (
                    datetime.min.replace(tzinfo=timezone.utc)
                )
                if attempt_at > current_time:
                    attempt_at = datetime.min.replace(tzinfo=timezone.utc)
                if fetched_at > current_time:
                    fetched_at = datetime.min.replace(tzinfo=timezone.utc)
                if number in self.ttl_last_attempt:
                    attempted.append((attempt_at, fetched_at, number))
                else:
                    never_attempted.append((fetched_at, number))
        never_attempted.sort()
        attempted.sort()

        retry_slots = min(TTL_RETRY_REFRESH_SHARE, len(attempted))
        selected = [number for _, _, number in attempted[:retry_slots]]
        never_slots = min(
            len(never_attempted),
            MAX_TTL_REFRESHES_PER_PUBLISH - len(selected),
        )
        selected.extend(number for _, number in never_attempted[:never_slots])
        remaining = MAX_TTL_REFRESHES_PER_PUBLISH - len(selected)
        if remaining:
            selected.extend(
                number
                for _, _, number in attempted[retry_slots:retry_slots + remaining]
            )
            remaining = MAX_TTL_REFRESHES_PER_PUBLISH - len(selected)
        if remaining:
            selected.extend(
                number
                for _, number in never_attempted[never_slots:never_slots + remaining]
            )
        return set(selected)

    @staticmethod
    def is_expired(
        entry: DisplayCacheEntry,
        *,
        now: datetime | None = None,
    ) -> bool:
        current_time = now or datetime.now(timezone.utc)
        fetched_at = _timestamp(entry.fetched_at)
        return fetched_at > current_time or current_time - fetched_at >= DISPLAY_CACHE_TTL

    def mark_ttl_failed(
        self,
        number: int,
        *,
        now: datetime | None = None,
    ) -> None:
        attempted_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        self.ttl_last_attempt[number] = attempted_at.isoformat().replace(
            "+00:00", "Z",
        )

    def oldest_overdue_seconds(
        self,
        *,
        now: datetime | None = None,
    ) -> int | None:
        """Age of remaining refresh debt; dirty entries are due immediately."""
        current_time = now or datetime.now(timezone.utc)
        ages = []
        for number, entry in self.entries.items():
            age = max(0, (current_time - _timestamp(entry.fetched_at)).total_seconds())
            if number in self.dirty_pr_numbers:
                ages.append(age)
            elif self.is_expired(entry, now=current_time):
                ages.append(max(0, age - DISPLAY_CACHE_TTL.total_seconds()))
        if not ages and self.dirty_pr_numbers - self.entries.keys():
            # A cold invalidation has no successful-fetch clock to age.
            return None
        return int(max(ages, default=0))

    def store(
        self,
        number: int,
        *,
        head_sha: str,
        is_draft: bool,
        approver_logins: frozenset[str],
        title: str,
        draft_since: str,
        effective_author: str,
        facts: DashboardFacts,
        fetched_at: datetime | None = None,
    ) -> None:
        stamp = (fetched_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
        self.entries[number] = DisplayCacheEntry(
            head_sha=head_sha,
            is_draft=is_draft,
            approver_logins=tuple(sorted(approver_logins)),
            fetched_at=stamp.isoformat().replace("+00:00", "Z"),
            title=title,
            draft_since=draft_since,
            effective_author=effective_author,
            facts=facts,
        )
        self.dirty_pr_numbers.discard(number)
        self.dirty_tokens.pop(number, None)
        self.ttl_last_attempt.pop(number, None)

    def mark_dirty(self, number: int) -> None:
        self.dirty_pr_numbers.add(number)
        self.dirty_tokens[number] = uuid4().hex

    def clear_dirty(self, number: int) -> None:
        self.dirty_pr_numbers.discard(number)
        self.dirty_tokens.pop(number, None)

    def prune(self, keep: set[int]) -> None:
        for number in set(self.entries) - keep:
            del self.entries[number]
            self.ttl_last_attempt.pop(number, None)
        self.dirty_pr_numbers.intersection_update(keep)
        self.dirty_tokens = {
            number: token
            for number, token in self.dirty_tokens.items()
            if number in self.dirty_pr_numbers
        }

    def apply_delta(self, source: DisplayCache, baseline: DisplayCache) -> None:
        numbers = (
            baseline.entries.keys()
            | source.entries.keys()
            | baseline.dirty_pr_numbers
            | source.dirty_pr_numbers
            | baseline.ttl_last_attempt.keys()
            | source.ttl_last_attempt.keys()
        )
        for number in numbers:
            before_entry = baseline.entries.get(number)
            after_entry = source.entries.get(number)
            before_dirty_token = baseline.dirty_tokens.get(number)
            after_dirty_token = source.dirty_tokens.get(number)
            before_attempt = baseline.ttl_last_attempt.get(number)
            after_attempt = source.ttl_last_attempt.get(number)
            if (
                before_entry == after_entry
                and before_dirty_token == after_dirty_token
                and before_attempt == after_attempt
            ):
                continue
            latest_entry = self.entries.get(number)
            latest_dirty_token = self.dirty_tokens.get(number)
            latest_attempt = self.ttl_last_attempt.get(number)
            if (
                latest_entry != before_entry
                or latest_dirty_token != before_dirty_token
                or latest_attempt != before_attempt
            ):
                # Another publisher changed this PR after our render snapshot.
                # Never overwrite a newer cache entry or clear its invalidation.
                continue
            if after_entry is None:
                self.entries.pop(number, None)
            else:
                self.entries[number] = after_entry
            if after_dirty_token:
                self.dirty_pr_numbers.add(number)
                self.dirty_tokens[number] = after_dirty_token
            else:
                self.dirty_pr_numbers.discard(number)
                self.dirty_tokens.pop(number, None)
            if after_attempt is None:
                self.ttl_last_attempt.pop(number, None)
            else:
                self.ttl_last_attempt[number] = after_attempt

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": DISPLAY_CACHE_STATE_VERSION,
            "dirty_pr_numbers": sorted(self.dirty_pr_numbers),
            "dirty_tokens": {
                str(number): token
                for number, token in sorted(self.dirty_tokens.items())
            },
            "ttl_last_attempt": {
                str(number): stamp
                for number, stamp in sorted(self.ttl_last_attempt.items())
            },
            "entries": {
                str(number): {
                    "head_sha": entry.head_sha,
                    "is_draft": entry.is_draft,
                    "approver_logins": list(entry.approver_logins),
                    "fetched_at": entry.fetched_at,
                    "title": entry.title,
                    "draft_since": entry.draft_since,
                    "effective_author": entry.effective_author,
                    "facts": _encode_facts(entry.facts),
                }
                for number, entry in sorted(self.entries.items())
            },
        }
        temporary = self.path.with_name(f".{self.path.name}.new")
        temporary.write_text(json.dumps(data, sort_keys=True, indent=2), encoding="utf-8")
        temporary.replace(self.path)
