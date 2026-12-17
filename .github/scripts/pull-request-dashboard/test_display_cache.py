from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from dashboard_contracts import DashboardFacts
from display_cache import (
    DISPLAY_CACHE_FILE,
    MAX_TTL_REFRESHES_PER_PUBLISH,
    DisplayCache,
)


class DisplayCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(__file__).with_name(
            f".display-cache-test-{uuid4().hex}.json",
        )

    def tearDown(self) -> None:
        self.path.unlink(missing_ok=True)
        self.path.with_name(f".{self.path.name}.new").unlink(missing_ok=True)

    def _store(
        self,
        cache: DisplayCache,
        number: int,
        fetched_at: datetime,
    ) -> None:
        cache.store(
            number,
            head_sha=f"head-{number}",
            is_draft=False,
            approver_logins=frozenset({"approver"}),
            title=f"PR {number}",
            draft_since="",
            effective_author=f"author-{number}",
            facts=DashboardFacts(
                head_sha=f"head-{number}",
                ci_failing_count=2,
                ci_pending_count=1,
                ci_maintainer_action_required_count=0,
            ),
            fetched_at=fetched_at,
        )

    def test_round_trip_stores_only_display_facts_and_dirty_invalidations(self) -> None:
        cache = DisplayCache.load(self.path, invalidated={7})
        self._store(cache, 7, datetime(2026, 12, 1, tzinfo=timezone.utc))
        cache.save()

        payload = self.path.read_text(encoding="utf-8")
        self.assertNotIn("raw_source", payload)
        self.assertNotIn("comments", payload)
        restored = DisplayCache.load(self.path)
        entry = restored.matching(7, "head-7", False, frozenset({"approver"}))
        self.assertIsNotNone(entry)
        self.assertEqual("PR 7", entry.title)
        self.assertEqual(2, entry.facts.ci_failing_count)
        self.assertEqual(set(), restored.dirty_pr_numbers)

    def test_matching_requires_head_draft_and_approver_identity(self) -> None:
        cache = DisplayCache.load(self.path)
        self._store(cache, 7, datetime(2026, 12, 1, tzinfo=timezone.utc))

        self.assertIsNone(cache.matching(7, "different", False, frozenset({"approver"})))
        self.assertIsNone(cache.matching(7, "head-7", True, frozenset({"approver"})))
        self.assertIsNone(cache.matching(7, "head-7", False, frozenset({"other"})))

    def test_invalid_persisted_fetched_at_recovers_as_unreadable_cache(self) -> None:
        cache = DisplayCache(self.path)
        self._store(cache, 7, datetime(2026, 12, 1, tzinfo=timezone.utc))
        cache.save()
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        for value in (None, 123, "invalid", "2026-12-01T00:00:00"):
            with self.subTest(fetched_at=value):
                payload["entries"]["7"]["fetched_at"] = value
                self.path.write_text(json.dumps(payload), encoding="utf-8")
                with patch("sys.stderr") as stderr:
                    restored = DisplayCache.load(self.path, invalidated={8})
                self.assertEqual({}, restored.entries)
                self.assertIn(8, restored.dirty_pr_numbers)
                self.assertIn("ignoring unreadable display cache", "".join(
                    call.args[0] for call in stderr.write.call_args_list
                ))

    def test_overdue_age_includes_dirty_failures_before_ttl_expires(self) -> None:
        now = datetime(2026, 12, 14, tzinfo=timezone.utc)
        cache = DisplayCache(self.path)
        self._store(cache, 7, now - timedelta(hours=2))
        cache.mark_dirty(7)
        self.assertEqual(7200, cache.oldest_overdue_seconds(now=now))
        cache.mark_ttl_failed(7, now=now)
        self.assertEqual(7200, cache.oldest_overdue_seconds(now=now))

    def test_ttl_is_oldest_first_and_future_timestamps_are_due(self) -> None:
        now = datetime(2026, 12, 14, tzinfo=timezone.utc)
        cache = DisplayCache.load(self.path)
        for number in range(1, MAX_TTL_REFRESHES_PER_PUBLISH + 3):
            fetched = now - timedelta(hours=25 + number)
            self._store(cache, number, fetched)
        # A future timestamp is due immediately rather than escaping expiry.
        self._store(cache, 99, now + timedelta(days=30))
        due = cache.ttl_refresh_numbers(
            {
                number: (f"head-{number}", False)
                for number in range(1, MAX_TTL_REFRESHES_PER_PUBLISH + 3)
            } | {99: ("head-99", False)},
            frozenset({"approver"}),
            now=now,
        )

        self.assertEqual(MAX_TTL_REFRESHES_PER_PUBLISH, len(due))
        self.assertIn(99, due)
        self.assertIn(MAX_TTL_REFRESHES_PER_PUBLISH + 2, due)
        self.assertNotIn(1, due)

    def test_ttl_order_uses_normalized_timezone_aware_timestamps(self) -> None:
        cache = DisplayCache.load(self.path)
        self._store(
            cache, 1,
            datetime.fromisoformat("2026-12-15T23:00:00-02:00"),
        )
        self._store(
            cache, 2,
            datetime.fromisoformat("2026-12-16T00:00:00+00:00"),
        )
        with patch("display_cache.MAX_TTL_REFRESHES_PER_PUBLISH", 1):
            due = cache.ttl_refresh_numbers(
                {1: ("head-1", False), 2: ("head-2", False)},
                frozenset({"approver"}),
                now=datetime(2026, 12, 17, 12, tzinfo=timezone.utc),
            )

        self.assertEqual({2}, due)

    def test_ttl_failure_rotates_oldest_overdue_entries_without_clearing_due_state(self) -> None:
        now = datetime(2026, 12, 14, tzinfo=timezone.utc)
        cache = DisplayCache.load(self.path)
        for number in range(1, MAX_TTL_REFRESHES_PER_PUBLISH + 3):
            self._store(cache, number, now - timedelta(days=2, minutes=number))
        identities = {
            number: (f"head-{number}", False)
            for number in range(1, MAX_TTL_REFRESHES_PER_PUBLISH + 3)
        }

        first = cache.ttl_refresh_numbers(
            identities, frozenset({"approver"}), now=now,
        )
        failed = min(first)
        cache.mark_ttl_failed(failed, now=now)
        second = cache.ttl_refresh_numbers(
            identities,
            frozenset({"approver"}),
            now=now,
        )

        self.assertIn(failed, second)
        self.assertEqual(MAX_TTL_REFRESHES_PER_PUBLISH, len(second))
        self.assertNotIn(failed, cache.dirty_pr_numbers)
        self.assertIn(failed, cache.ttl_last_attempt)

    def test_ttl_budget_reserves_refreshes_for_failed_attempts_fairly(self) -> None:
        now = datetime(2026, 12, 14, tzinfo=timezone.utc)
        cache = DisplayCache.load(self.path)
        identities = {}
        for number in range(1, 25):
            self._store(cache, number, now - timedelta(days=2))
            identities[number] = (f"head-{number}", False)
        for number in range(1, 13):
            attempt = now - timedelta(hours=13 - number)
            cache.ttl_last_attempt[number] = attempt.isoformat().replace("+00:00", "Z")

        first = cache.ttl_refresh_numbers(
            identities, frozenset({"approver"}), now=now,
        )
        for number in first & cache.ttl_last_attempt.keys():
            cache.mark_ttl_failed(number, now=now)
        second = cache.ttl_refresh_numbers(
            identities, frozenset({"approver"}), now=now,
        )

        self.assertEqual(MAX_TTL_REFRESHES_PER_PUBLISH, len(first))
        self.assertEqual(MAX_TTL_REFRESHES_PER_PUBLISH, len(second))
        self.assertEqual({1, 2, 3}, first & set(range(1, 13)))
        self.assertEqual({4, 5, 6}, second & set(range(1, 13)))

    def test_cas_delta_preserves_concurrent_invalidation_and_persists_pruning(self) -> None:
        stamp = datetime(2026, 12, 1, tzinfo=timezone.utc)
        baseline = DisplayCache.load(self.path)
        self._store(baseline, 7, stamp)
        self._store(baseline, 8, stamp)
        baseline.mark_dirty(7)
        source = DisplayCache.load(self.path)
        source.entries = dict(baseline.entries)
        source.prune({7})
        source.store(
            7,
            head_sha="head-7",
            is_draft=False,
            approver_logins=frozenset({"approver"}),
            title="refreshed",
            draft_since="",
            effective_author="author-7",
            facts=DashboardFacts(head_sha="head-7"),
            fetched_at=stamp,
        )
        latest = DisplayCache.load(self.path)
        latest.entries = dict(baseline.entries)
        latest.dirty_pr_numbers.add(7)
        latest.dirty_tokens[7] = "concurrent-invalidation"

        latest.apply_delta(source, baseline)

        self.assertIn(7, latest.dirty_pr_numbers)
        self.assertIn(7, latest.entries)
        self.assertNotIn(8, latest.entries)
        self.assertEqual("concurrent-invalidation", latest.dirty_tokens[7])

    def test_repeated_invalidation_changes_cas_token_even_when_already_dirty(self) -> None:
        cache = DisplayCache.load(self.path)
        cache.mark_dirty(7)
        baseline_token = cache.dirty_tokens[7]
        baseline = DisplayCache(
            self.path,
            dict(cache.entries),
            set(cache.dirty_pr_numbers),
            dict(cache.ttl_last_attempt),
        )
        baseline.dirty_tokens = dict(cache.dirty_tokens)
        cache.mark_dirty(7)

        self.assertIn(7, cache.dirty_pr_numbers)
        self.assertNotEqual(baseline_token, cache.dirty_tokens[7])

        latest = DisplayCache(
            self.path,
            dict(baseline.entries),
            set(baseline.dirty_pr_numbers),
            dict(baseline.ttl_last_attempt),
        )
        latest.dirty_tokens = {7: "later-invalidation"}
        latest.apply_delta(cache, baseline)
        self.assertEqual("later-invalidation", latest.dirty_tokens[7])


if __name__ == "__main__":
    unittest.main()
