from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4
import os

import publish_dashboard
import state
from dashboard_contracts import DashboardFacts
from dashboard_test_support import (
    actor,
    dashboard_state,
    pull_request_metadata,
    pull_request_source,
    stored_dashboard_result,
)
from display_cache import DisplayCache
from github_cli import TransientGhError
from native_stacks import NativeStack, NativeStackMember


class CachedDisplayCollectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tag = uuid4().hex
        self.output_paths = [
            Path(__file__).with_name(f".dashboard-cache-parity-{self.tag}-{i}.md")
            for i in range(2)
        ]
        self.cache_path = Path(__file__).with_name(f".display-cache-{self.tag}.json")

    def tearDown(self) -> None:
        for path in self.output_paths:
            path.unlink(missing_ok=True)
        self.cache_path.unlink(missing_ok=True)
        self.cache_path.with_name(f".{self.cache_path.name}.new").unlink(missing_ok=True)

    def test_aggregate_metrics_report_refresh_debt_without_request_content(self) -> None:
        cache = DisplayCache(self.cache_path)
        self._cache_entry(cache, 1, head="head-1", draft=True)
        for number in (2, 3, 4):
            self._cache_entry(
                cache, number, head=f"head-{number}", draft=True,
                fetched_at="2026-12-01T00:00:00Z",
            )
        cache.mark_dirty(2)
        prs = [
            {
                "number": number, "isDraft": True, "headRefOid": f"head-{number}",
                "title": "private title",
            }
            for number in range(1, 6)
        ]

        def fetch(_repo, _owner, _name, number, **_kwargs):
            if number in (2, 5):
                raise TransientGhError("credential-and-request-content")
            return pull_request_source(pull_request=pull_request_metadata(
                number=number, head_sha=f"head-{number}", is_draft=True,
            ))

        with (
            patch.object(publish_dashboard, "list_native_stacks", return_value=()),
            patch("display_cache.MAX_TTL_REFRESHES_PER_PUBLISH", 1),
            patch.object(publish_dashboard, "fetch_pull_request_source", side_effect=fetch),
            patch.object(publish_dashboard, "fetch_latest_draft_transitions", return_value={}),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            publish_dashboard.collect_display_metadata(
                "owner/repo", prs, (), frozenset({"approver"}), cache,
            )

        aggregates = [
            json.loads(line) for line in stderr.getvalue().splitlines()
            if line.startswith("{")
        ]
        self.assertEqual(1, len(aggregates))
        metrics = aggregates[0]
        self.assertEqual({
            "event": "dashboard_display_cache",
            "repo": "owner/repo",
            "cache_hits": 3,
            "refresh_attempted": 3,
            "refresh_success": 1,
            "refresh_failed": 2,
            "stale": 2,
            "unavailable": 1,
            "deferred": 1,
            "oldest_overdue_partial": True,
        }, {key: value for key, value in metrics.items() if key != "oldest_overdue_seconds"})
        self.assertGreater(metrics["oldest_overdue_seconds"], 24 * 3600)
        self.assertNotIn("credential-and-request-content", stderr.getvalue())
        self.assertNotIn("private title", stderr.getvalue())

    def _cache_entry(
        self,
        cache: DisplayCache,
        number: int,
        *,
        head: str,
        draft: bool,
        fetched_at: str | None = None,
    ) -> None:
        cache.store(
            number,
            head_sha=head,
            is_draft=draft,
            approver_logins=frozenset({"approver"}),
            title=f"Cached title {number}",
            draft_since="2026-12-02T00:00:00Z" if draft else "",
            effective_author=f"author-{number}",
            facts=DashboardFacts(
                author=f"author-{number}",
                head_sha=head,
                is_draft=draft,
                conflicts="no",
                ci_failing_count=0,
                ci_pending_count=0,
                ci_maintainer_action_required_count=0,
            ),
            fetched_at=(
                datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
                if fetched_at
                else datetime.now(timezone.utc)
            ),
        )

    def test_cached_and_uncached_rendering_match_and_reuse_persisted_facts(self) -> None:
        source = pull_request_source(
            pull_request=pull_request_metadata(
                number=7,
                title="Draft PR",
                is_draft=True,
                head_sha="head-7",
            ),
        )
        prs = [{
            "number": 7,
            "title": "Draft PR",
            "isDraft": True,
            "headRefOid": "head-7",
            "createdAt": "2026-12-01T00:00:00Z",
            "author": {"login": "author-7"},
        }]
        cache = DisplayCache(Path("unused-cache.json"))
        with (
            patch.object(publish_dashboard, "load_dashboard_state_cache", return_value=dashboard_state()),
            patch.object(publish_dashboard, "list_open_prs", return_value=prs),
            patch.object(publish_dashboard, "list_native_stacks", return_value=()),
            patch.object(publish_dashboard, "load_team_members", return_value={"approver"}),
            patch.object(publish_dashboard, "fetch_pull_request_source", return_value=source) as fetch,
            patch.object(
                publish_dashboard,
                "fetch_latest_draft_transitions",
                return_value={7: "2026-12-02T00:00:00Z"},
            ) as transitions,
        ):
            uncached = publish_dashboard.render_dashboard_markdown(
                "owner/repo", ["size/*"], ["approvers"], markdown_path=self.output_paths[0],
            ).read_text(encoding="utf-8")
            cache.store(
                7,
                head_sha="head-7",
                is_draft=True,
                approver_logins=frozenset({"approver"}),
                title="Draft PR",
                draft_since="2026-12-02T00:00:00Z",
                effective_author="author-7",
                facts=publish_dashboard.display_facts(
                    source, "author-7", frozenset({"approver"}),
                ),
                fetched_at=datetime.now(timezone.utc),
            )
            cached = publish_dashboard.render_dashboard_markdown(
                "owner/repo",
                ["size/*"],
                ["approvers"],
                display_cache=DisplayCache(cache.path, dict(cache.entries)),
                markdown_path=self.output_paths[1],
            ).read_text(encoding="utf-8")

        self.assertEqual(uncached, cached)
        fetch.assert_called_once()
        transitions.assert_called_once()

    def test_closed_members_are_never_looked_up_in_either_path(self) -> None:
        stack = NativeStack(50, (
            NativeStackMember(1, "closed", False, True),
            NativeStackMember(2, "closed", False, False),
            NativeStackMember(3, "open", False, False),
            NativeStackMember(4, "open", True, False),
        ))
        prs = [
            {"number": 1, "title": "Merged", "isDraft": True, "headRefOid": "head-1"},
            {"number": 2, "title": "Closed", "isDraft": True, "headRefOid": "head-2"},
            {"number": 3, "title": "Ready", "headRefOid": "head-3"},
            {"number": 4, "title": "Draft", "isDraft": True, "headRefOid": "head-4"},
        ]
        for use_cache in (False, True):
            with self.subTest(use_cache=use_cache):
                cache = DisplayCache(self.cache_path) if use_cache else None
                if cache:
                    self._cache_entry(cache, 1, head="head-1", draft=True)
                    cache.mark_dirty(2)
                with (
                    patch.object(publish_dashboard, "list_native_stacks", return_value=(stack,)),
                    patch.object(publish_dashboard, "gh_api") as rest,
                    patch.object(
                        publish_dashboard, "fetch_pull_request_source",
                        side_effect=lambda _repo, _owner, _name, number, **_: pull_request_source(
                            pull_request=pull_request_metadata(
                                number=number, head_sha=f"head-{number}", is_draft=number == 4,
                            ),
                        ),
                    ) as fetch,
                    patch.object(publish_dashboard, "fetch_latest_draft_transitions", return_value={}),
                    patch.object(DisplayCache, "matching", wraps=cache.matching if cache else None) as matching,
                ):
                    stacks, facts = publish_dashboard.collect_display_metadata(
                        "owner/repo", [dict(pr) for pr in prs], (), frozenset({"approver"}), cache,
                    )
                rest.assert_not_called()
                self.assertEqual([3, 4], [call.args[3] for call in fetch.call_args_list])
                self.assertEqual({3, 4}, set(facts))
                self.assertEqual([1, 2, 3, 4], [member.number for member in stacks[0].members])
                self.assertFalse(any(call.args[0] in (1, 2) for call in matching.call_args_list))
                if cache:
                    self.assertNotIn(1, cache.entries)
                    self.assertNotIn(2, cache.dirty_pr_numbers)

    def test_stale_drafts_are_not_enriched_during_rendering(self) -> None:
        stack = NativeStack(50, (
            NativeStackMember(1, "closed", False, True),
            NativeStackMember(2, "closed", False, False),
            NativeStackMember(3, "open", False, False),
            NativeStackMember(4, "open", True, False),
        ))
        prs = [
            {
                "number": number, "title": f"Layer {number}",
                "isDraft": number != 3, "headRefOid": f"head-{number}",
                "author": {"login": "Copilot"},
                "createdAt": "2026-12-01T00:00:00Z",
            }
            for number in range(1, 5)
        ]
        for use_cache in (False, True):
            with self.subTest(use_cache=use_cache):
                cache = DisplayCache(self.cache_path) if use_cache else None
                if cache:
                    self._cache_entry(cache, 1, head="head-1", draft=True)
                listed = [dict(pr) for pr in prs]
                with (
                    patch.object(publish_dashboard, "load_dashboard_state_cache", return_value=dashboard_state()),
                    patch.object(publish_dashboard, "list_open_prs", return_value=listed),
                    patch.object(publish_dashboard, "results_from_dashboard_state", return_value=(stored_dashboard_result(3),)),
                    patch.object(publish_dashboard, "list_native_stacks", return_value=(stack,)) as list_stacks,
                    patch.object(publish_dashboard, "gh_api", return_value=[{"committer": {"login": "human"}}]) as rest,
                    patch.object(
                        publish_dashboard, "fetch_pull_request_source",
                        return_value=pull_request_source(pull_request=pull_request_metadata(
                            number=4, head_sha="head-4", is_draft=True, author=actor("Copilot"),
                        )),
                    ) as fetch,
                    patch.object(
                        publish_dashboard, "fetch_latest_draft_transitions",
                        return_value={4: "2026-12-02T00:00:00Z"},
                    ) as transitions,
                    patch.object(DisplayCache, "matching", wraps=cache.matching if cache else None) as matching,
                ):
                    markdown = publish_dashboard.render_dashboard_markdown(
                        "owner/repo", display_cache=cache, markdown_path=self.output_paths[0],
                    ).read_text(encoding="utf-8")
                list_stacks.assert_called_once_with("owner/repo", {1, 2, 3, 4})
                self.assertEqual([4], [call.args[3] for call in fetch.call_args_list])
                rest.assert_called_once_with("/repos/owner/repo/pulls/4/commits?per_page=1")
                transitions.assert_called_once_with("owner/repo", [4])
                self.assertFalse(any(call.args[0] in (1, 2) for call in matching.call_args_list))
                self.assertEqual("human", listed[3]["effectiveAuthor"])
                self.assertEqual("2026-12-02T00:00:00Z", listed[3]["draftSince"])
                self.assertNotIn("draftSince", listed[0])
                self.assertNotIn("draftSince", listed[1])
                self.assertNotIn("effectiveAuthor", listed[0])
                self.assertNotIn("effectiveAuthor", listed[1])
                self.assertIn("[Stack 3/4]", markdown)
                self.assertIn("[Stack 4/4]", markdown)
                self.assertLess(markdown.index("| 4/4 |"), markdown.index("| 3/4 |"))
                self.assertNotIn("| 1/4 |", markdown)
                self.assertNotIn("| 2/4 |", markdown)

    def test_uncached_draft_enrichment_survives_missing_stack_metadata(self) -> None:
        for error in (None, TransientGhError("unavailable")):
            with self.subTest(error=error):
                prs = [{"number": 7, "isDraft": True, "title": "Draft"}]
                with (
                    patch.object(publish_dashboard, "load_dashboard_state_cache", return_value=dashboard_state()),
                    patch.object(publish_dashboard, "list_open_prs", return_value=prs),
                    patch.object(publish_dashboard, "list_native_stacks", return_value=(), side_effect=error),
                    patch.object(publish_dashboard, "add_draft_authors") as authors,
                    patch.object(publish_dashboard, "add_draft_since") as since,
                    patch.object(publish_dashboard, "fetch_pull_request_source", return_value=pull_request_source()) as fetch,
                ):
                    publish_dashboard.render_dashboard_markdown(
                        "owner/repo", markdown_path=self.output_paths[0],
                    )
                authors.assert_called_once_with("owner/repo", prs)
                since.assert_called_once_with("owner/repo", prs)
                self.assertEqual([7], [call.args[3] for call in fetch.call_args_list])

    def test_missing_open_list_identity_stays_due_without_rest_lookup(self) -> None:
        cache = DisplayCache(self.cache_path)
        self._cache_entry(cache, 7, head="head-7", draft=True)
        with (
            patch.object(publish_dashboard, "list_native_stacks", return_value=()),
            patch.object(publish_dashboard, "gh_api") as rest,
            patch.object(publish_dashboard, "fetch_pull_request_source") as fetch,
        ):
            _, facts = publish_dashboard.collect_display_metadata(
                "owner/repo", [{"number": 7, "isDraft": True}], (),
                frozenset({"approver"}), cache,
            )
        self.assertEqual({}, facts)
        self.assertIn(7, cache.dirty_pr_numbers)
        rest.assert_not_called()
        fetch.assert_not_called()

    def test_open_member_keeps_current_listed_title_on_cache_hit(self) -> None:
        cache = DisplayCache(Path("unused-cache.json"))
        self._cache_entry(cache, 7, head="head-7", draft=False)
        with patch.object(
            publish_dashboard,
            "list_native_stacks",
            return_value=(NativeStack(50, (
                NativeStackMember(7, "open", False, False),
                NativeStackMember(8, "open", False, False),
            )),),
        ):
            stacks, _ = publish_dashboard.collect_display_metadata(
                "owner/repo",
                [{"number": 7, "title": "Live title", "headRefOid": "head-7"}],
                (stored_dashboard_result(8),),
                frozenset({"approver"}),
                cache,
            )

        self.assertEqual("Live title", stacks[0].members[0].title)

    def test_same_head_invalidation_failure_uses_stale_and_leaves_dirty(self) -> None:
        cache = DisplayCache(self.cache_path)
        for number in (7, 8):
            self._cache_entry(cache, number, head=f"head-{number}", draft=True)
        cache.mark_dirty(7)
        prs = [
            {
                "number": number,
                "title": f"Live {number}",
                "isDraft": True,
                "headRefOid": f"head-{number}",
            }
            for number in (7, 8)
        ]
        with (
            patch.object(
                publish_dashboard, "list_native_stacks",
                return_value=(NativeStack(50, tuple(
                    NativeStackMember(number, "open", True, False)
                    for number in (7, 8)
                )),),
            ),
            patch.object(
                publish_dashboard,
                "fetch_pull_request_source",
                side_effect=TransientGhError("sensitive source details"),
            ) as fetch,
        ):
            stacks, facts = publish_dashboard.collect_display_metadata(
                "owner/repo", prs, (), frozenset({"approver"}), cache,
            )

        self.assertEqual([7], [call.args[3] for call in fetch.call_args_list])
        self.assertEqual({7, 8}, set(facts))
        self.assertEqual("Live 7", stacks[0].members[0].title)
        self.assertIn(7, cache.dirty_pr_numbers)
        cache.save()
        persisted = DisplayCache.load(self.cache_path)
        self.assertIn(7, persisted.dirty_pr_numbers)
        self.assertIn(7, persisted.entries)

    def test_failed_cold_draft_refresh_renders_listed_human_assignee(self) -> None:
        metadata = pull_request_metadata(number=7, head_sha="head-7", is_draft=True)
        for result in (
            TransientGhError("unavailable"),
            pull_request_source(pull_request=metadata, checks=None),
        ):
            for cached_head in (None, "old-head"):
                with self.subTest(result=type(result).__name__, cached_head=cached_head):
                    cache = DisplayCache(self.cache_path)
                    if cached_head:
                        self._cache_entry(cache, 7, head=cached_head, draft=True)
                    old_entry = cache.entries.get(7)
                    prs = [{
                        "number": 7, "title": "Draft", "isDraft": True,
                        "headRefOid": "head-7", "createdAt": "2026-01-01T00:00:00Z",
                        "author": {"login": "Copilot"},
                        "assignees": [{"login": "human"}],
                    }]
                    with (
                        patch.object(publish_dashboard, "load_dashboard_state_cache", return_value=dashboard_state()),
                        patch.object(publish_dashboard, "list_open_prs", return_value=prs),
                        patch.object(publish_dashboard, "list_native_stacks", return_value=()),
                        patch.object(publish_dashboard, "gh_api") as rest,
                        patch.object(
                            publish_dashboard, "fetch_pull_request_source",
                            side_effect=result if isinstance(result, Exception) else None,
                            return_value=result,
                        ) as fetch,
                        patch.object(publish_dashboard, "fetch_latest_draft_transitions") as transitions,
                    ):
                        markdown = publish_dashboard.render_dashboard_markdown(
                            "owner/repo", display_cache=cache, markdown_path=self.output_paths[0],
                        ).read_text(encoding="utf-8")
                    self.assertIn("| #7 Draft | human |", markdown)
                    self.assertEqual("human", prs[0]["effectiveAuthor"])
                    self.assertIn(7, cache.dirty_pr_numbers)
                    self.assertEqual(old_entry, cache.entries.get(7))
                    fetch.assert_called_once()
                    rest.assert_not_called()
                    transitions.assert_not_called()

    def test_unavailable_checks_preserve_only_compatible_cache_and_retry(self) -> None:
        for cached_head in ("head-7", "old-head", None):
            with self.subTest(cached_head=cached_head):
                cache = DisplayCache(self.cache_path)
                if cached_head:
                    self._cache_entry(cache, 7, head=cached_head, draft=True)
                    entry = cache.entries[7]
                    cache.entries[7] = replace(
                        entry, facts=replace(entry.facts, ci_failing_count=3),
                    )
                old_entry = cache.entries.get(7)
                cache.mark_dirty(7)
                prs = [{
                    "number": 7, "title": "Draft", "isDraft": True,
                    "headRefOid": "head-7", "createdAt": "2026-01-01T00:00:00Z",
                }]
                metadata = pull_request_metadata(
                    number=7, head_sha="head-7", is_draft=True,
                )
                with (
                    patch.object(publish_dashboard, "list_native_stacks", return_value=()),
                    patch.object(
                        publish_dashboard, "fetch_pull_request_source",
                        side_effect=[
                            pull_request_source(pull_request=metadata, checks=None),
                            pull_request_source(pull_request=metadata, checks=()),
                        ],
                    ) as fetch,
                    patch.object(
                        publish_dashboard, "fetch_latest_draft_transitions", return_value={},
                    ) as transitions,
                ):
                    _, facts = publish_dashboard.collect_display_metadata(
                        "owner/repo", prs, (), frozenset({"approver"}), cache,
                    )
                    self.assertEqual({7} if cached_head == "head-7" else set(), set(facts))
                    if cached_head == "head-7":
                        self.assertEqual(3, facts[7].ci_failing_count)
                        self.assertEqual("author-7", prs[0]["effectiveAuthor"])
                    self.assertEqual(old_entry, cache.entries.get(7))
                    self.assertIn(7, cache.dirty_pr_numbers)
                    transitions.assert_not_called()
                    _, facts = publish_dashboard.collect_display_metadata(
                        "owner/repo", prs, (), frozenset({"approver"}), cache,
                    )
                self.assertEqual(2, fetch.call_count)
                self.assertEqual(0, facts[7].ci_failing_count)
                self.assertNotIn(7, cache.dirty_pr_numbers)
                self.assertEqual("head-7", cache.entries[7].head_sha)
                transitions.assert_called_once()

    def test_source_head_or_draft_mismatch_never_uses_old_cache(self) -> None:
        for changes in (
            {"head_sha": "new-head", "is_draft": True},
            {"head_sha": "listed-head", "is_draft": False},
        ):
            with self.subTest(changes=changes):
                cache = DisplayCache(Path("unused-cache.json"))
                self._cache_entry(cache, 7, head="listed-head", draft=True)
                cache.mark_dirty(7)
                source = pull_request_source(
                    pull_request=pull_request_metadata(
                        number=7,
                        head_sha=changes["head_sha"],
                        is_draft=changes["is_draft"],
                    ),
                )
                with (
                    patch.object(publish_dashboard, "list_native_stacks", return_value=()),
                    patch.object(
                        publish_dashboard, "fetch_pull_request_source", return_value=source,
                    ),
                ):
                    _, facts = publish_dashboard.collect_display_metadata(
                        "owner/repo",
                        [{
                            "number": 7,
                            "title": "Draft",
                            "isDraft": True,
                            "headRefOid": "listed-head",
                        }],
                        (),
                        frozenset({"approver"}),
                        cache,
                    )

                self.assertEqual({}, facts)
                self.assertIn(7, cache.dirty_pr_numbers)

    def test_draft_transition_failure_keeps_invalidation_dirty(self) -> None:
        cache = DisplayCache(self.cache_path)
        self._cache_entry(cache, 7, head="head-7", draft=True)
        old_stamp = cache.entries[7].fetched_at
        cache.mark_dirty(7)
        source = pull_request_source(
            pull_request=pull_request_metadata(
                number=7, title="Draft", head_sha="head-7", is_draft=True,
                created_at="2025-01-01T00:00:00Z",
            ),
        )
        prs = [{
            "number": 7, "title": "Draft", "isDraft": True,
            "headRefOid": "head-7", "createdAt": "2025-01-01T00:00:00Z",
        }]
        with (
            patch.object(publish_dashboard, "list_native_stacks", return_value=()),
            patch.object(publish_dashboard, "fetch_pull_request_source", return_value=source) as fetch,
            patch.object(
                publish_dashboard,
                "fetch_latest_draft_transitions",
                side_effect=[TransientGhError("sensitive timeline details"), {7: "2026-12-03T00:00:00Z"}],
            ) as transitions,
        ):
            _, facts = publish_dashboard.collect_display_metadata(
                "owner/repo", prs, (), frozenset({"approver"}), cache,
            )

            self.assertIn(7, facts)
            self.assertEqual("2026-12-02T00:00:00Z", prs[0]["draftSince"])
            with patch("render.activity_age", side_effect=lambda value: value.isoformat()):
                markdown = publish_dashboard.render_pr_tables(
                    prs + [{
                        "number": 8, "title": "Earlier draft", "isDraft": True,
                        "draftSince": "2026-11-01T00:00:00Z",
                    }], (), display_facts=facts,
                )
            self.assertLess(markdown.index("#8 Earlier draft"), markdown.index("#7 Draft"))
            self.assertIn("2026-12-02T00:00:00+00:00", markdown)
            self.assertIn(7, cache.dirty_pr_numbers)
            self.assertEqual(old_stamp, cache.entries[7].fetched_at)
            cache.save()
            cache = DisplayCache.load(self.cache_path)
            self.assertIn(7, cache.dirty_pr_numbers)
            publish_dashboard.collect_display_metadata(
                "owner/repo", prs, (), frozenset({"approver"}), cache,
            )
        self.assertEqual(2, fetch.call_count)
        self.assertEqual(2, transitions.call_count)
        self.assertEqual("2026-12-03T00:00:00Z", prs[0]["draftSince"])
        self.assertEqual("2026-12-03T00:00:00Z", cache.entries[7].draft_since)
        self.assertNotIn(7, cache.dirty_pr_numbers)

    def test_draft_transition_failure_does_not_reuse_incompatible_dates(self) -> None:
        for cached_head, cached_draft, approvers in (
            ("old-head", True, frozenset({"approver"})),
            ("head-7", False, frozenset({"approver"})),
            ("head-7", True, frozenset({"other"})),
            (None, True, frozenset({"approver"})),
        ):
            with self.subTest(head=cached_head, draft=cached_draft, approvers=approvers):
                cache = DisplayCache(self.cache_path)
                if cached_head:
                    self._cache_entry(cache, 7, head=cached_head, draft=cached_draft)
                prs = [{
                    "number": 7, "title": "Draft", "isDraft": True,
                    "headRefOid": "head-7", "createdAt": "2025-01-01T00:00:00Z",
                }]
                source = pull_request_source(pull_request=pull_request_metadata(
                    number=7, head_sha="head-7", is_draft=True,
                    created_at="2025-01-01T00:00:00Z",
                ))
                with (
                    patch.object(publish_dashboard, "list_native_stacks", return_value=()),
                    patch.object(publish_dashboard, "fetch_pull_request_source", return_value=source),
                    patch.object(
                        publish_dashboard, "fetch_latest_draft_transitions",
                        side_effect=[TransientGhError("unavailable"), {}],
                    ),
                ):
                    publish_dashboard.collect_display_metadata("owner/repo", prs, (), approvers, cache)
                    self.assertEqual("2025-01-01T00:00:00Z", prs[0]["draftSince"])
                    self.assertIn(7, cache.dirty_pr_numbers)
                    publish_dashboard.collect_display_metadata("owner/repo", prs, (), approvers, cache)
                self.assertEqual("2025-01-01T00:00:00Z", cache.entries[7].draft_since)
                self.assertNotIn(7, cache.dirty_pr_numbers)

    def test_expired_refresh_failures_remain_due_and_retry(self) -> None:
        for failed_checks in (True, False):
            with self.subTest(failed_checks=failed_checks):
                cache = DisplayCache(self.cache_path)
                self._cache_entry(
                    cache, 7, head="head-7", draft=True,
                    fetched_at="2025-01-01T00:00:00Z",
                )
                old_entry = cache.entries[7]
                prs = [{"number": 7, "title": "Draft", "isDraft": True, "headRefOid": "head-7"}]
                metadata = pull_request_metadata(
                    number=7, head_sha="head-7", is_draft=True,
                    created_at="2024-01-01T00:00:00Z",
                )
                sources = [
                    pull_request_source(pull_request=metadata, checks=None if failed_checks else ()),
                    pull_request_source(pull_request=metadata, checks=()),
                ]
                timeline = [{}] if failed_checks else [TransientGhError("unavailable"), {}]
                with (
                    patch.object(publish_dashboard, "list_native_stacks", return_value=()),
                    patch.object(publish_dashboard, "fetch_pull_request_source", side_effect=sources),
                    patch.object(publish_dashboard, "fetch_latest_draft_transitions", side_effect=timeline),
                ):
                    publish_dashboard.collect_display_metadata(
                        "owner/repo", prs, (), frozenset({"approver"}), cache,
                    )
                    self.assertEqual(old_entry, cache.entries[7])
                    self.assertIn(7, cache.ttl_last_attempt)
                    self.assertNotIn(7, cache.dirty_pr_numbers)
                    self.assertEqual("2026-12-02T00:00:00Z", prs[0]["draftSince"])
                    cache.save()
                    cache = DisplayCache.load(self.cache_path)
                    publish_dashboard.collect_display_metadata(
                        "owner/repo", prs, (), frozenset({"approver"}), cache,
                    )
                self.assertEqual("2024-01-01T00:00:00Z", prs[0]["draftSince"])
                self.assertEqual("2024-01-01T00:00:00Z", cache.entries[7].draft_since)
                self.assertNotIn(7, cache.ttl_last_attempt)

    def test_head_and_draft_transitions_refresh_cached_entries(self) -> None:
        cache = DisplayCache(Path("unused-cache.json"))
        self._cache_entry(cache, 7, head="old-head", draft=False)
        self._cache_entry(cache, 8, head="head-8", draft=True)
        prs = [
            {"number": 7, "title": "Ready 7", "isDraft": False, "headRefOid": "new-head"},
            {"number": 8, "title": "Ready 8", "isDraft": False, "headRefOid": "head-8"},
        ]
        with (
            patch.object(
                publish_dashboard,
                "list_native_stacks",
                return_value=(NativeStack(50, (
                    NativeStackMember(7, "open", False, False),
                    NativeStackMember(8, "open", False, False),
                )),),
            ),
            patch.object(
                publish_dashboard,
                "fetch_pull_request_source",
                side_effect=lambda _repo, _owner, _name, number, **_: pull_request_source(
                    pull_request=pull_request_metadata(
                        number=number,
                        title=f"Refreshed {number}",
                        is_draft=False,
                        head_sha="new-head" if number == 7 else "head-8",
                    ),
                ),
            ) as fetch,
        ):
            _, facts = publish_dashboard.collect_display_metadata(
                "owner/repo", prs, (), frozenset({"approver"}), cache,
            )

        self.assertEqual([7, 8], [call.args[3] for call in fetch.call_args_list])
        self.assertEqual("new-head", cache.entries[7].head_sha)
        self.assertFalse(cache.entries[8].is_draft)
        self.assertEqual("new-head", facts[7].head_sha)

    def test_stack_discovery_failure_preserves_existing_cache_and_dirty_markers(self) -> None:
        cache = DisplayCache(Path("unused-cache.json"))
        self._cache_entry(cache, 7, head="head-7", draft=False)
        cache.mark_dirty(9)
        with (
            patch.object(
                publish_dashboard, "list_native_stacks",
                side_effect=ValueError("private response"),
            ),
        ):
            publish_dashboard.collect_display_metadata(
                "owner/repo",
                [{"number": 7, "title": "Ready"}],
                (),
                frozenset({"approver"}),
                cache,
            )

        self.assertIn(7, cache.entries)
        self.assertIn(9, cache.dirty_pr_numbers)

    def test_successful_stack_discovery_prunes_no_longer_needed_entries(self) -> None:
        cache = DisplayCache(Path("unused-cache.json"))
        self._cache_entry(cache, 7, head="head-7", draft=False)
        cache.mark_dirty(9)
        with patch.object(publish_dashboard, "list_native_stacks", return_value=()):
            publish_dashboard.collect_display_metadata(
                "owner/repo",
                [{"number": 8, "title": "Ready"}],
                (stored_dashboard_result(8),),
                frozenset({"approver"}),
                cache,
            )

        self.assertNotIn(7, cache.entries)
        self.assertNotIn(9, cache.dirty_pr_numbers)

    def test_overdue_metrics_exclude_pruned_stack_members(self) -> None:
        cache = DisplayCache(self.cache_path)
        now = datetime.now(timezone.utc)
        for number, days in ((1, 10), (3, 2)):
            self._cache_entry(
                cache, number, head=f"head-{number}", draft=True,
                fetched_at=(now - timedelta(days=days)).isoformat(),
            )
            cache.mark_dirty(number)
        cache.mark_dirty(2)
        stack = NativeStack(50, (
            NativeStackMember(1, "closed", False, True),
            NativeStackMember(2, "closed", False, False),
            NativeStackMember(3, "open", True, False),
        ))
        prs = [
            {"number": number, "isDraft": True, "headRefOid": f"head-{number}"}
            for number in (1, 2, 3)
        ]
        with (
            patch.object(publish_dashboard, "list_native_stacks", return_value=(stack,)),
            patch.object(
                publish_dashboard, "fetch_pull_request_source",
                side_effect=TransientGhError("unavailable"),
            ) as fetch,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            _, facts = publish_dashboard.collect_display_metadata(
                "owner/repo", prs, (), frozenset({"approver"}), cache,
            )

        metrics = next(
            json.loads(line) for line in stderr.getvalue().splitlines()
            if line.startswith("{")
        )
        self.assertGreaterEqual(metrics["oldest_overdue_seconds"], 2 * 24 * 3600)
        self.assertLess(metrics["oldest_overdue_seconds"], 3 * 24 * 3600)
        self.assertFalse(metrics["oldest_overdue_partial"])
        self.assertEqual({3}, set(facts))
        self.assertEqual({3}, set(cache.entries))
        self.assertEqual({3}, cache.dirty_pr_numbers)
        self.assertEqual([3], [call.args[3] for call in fetch.call_args_list])

    def test_size_omitted_drafts_do_not_prune_or_refresh_cache(self) -> None:
        cache = DisplayCache(Path("unused-cache.json"))
        self._cache_entry(cache, 7, head="head-7", draft=True)
        cached_entry = cache.entries[7]
        output = Path(__file__).with_name(f".dashboard-cache-omitted-{self.tag}.md")
        try:
            with (
                patch.object(
                    publish_dashboard, "load_dashboard_state_cache",
                    return_value=dashboard_state(),
                ),
                patch.object(
                    publish_dashboard, "list_open_prs",
                    return_value=[
                        {
                            "number": 1,
                            "title": "x" * publish_dashboard.ISSUE_BODY_MAX_CHARS,
                            "isDraft": False,
                        },
                        {
                            "number": 7,
                            "title": "Draft",
                            "isDraft": True,
                            "headRefOid": "head-7",
                        },
                    ],
                ),
                patch.object(
                    publish_dashboard,
                    "results_from_dashboard_state",
                    return_value=(stored_dashboard_result(1),),
                ),
                patch.object(
                    publish_dashboard,
                    "render_pr_tables",
                    side_effect=[
                        "x" * publish_dashboard.ISSUE_BODY_MAX_CHARS,
                        "short",
                    ],
                ),
                patch.object(publish_dashboard, "fetch_pull_request_source") as fetch,
                patch.object(publish_dashboard, "list_native_stacks") as stacks,
            ):
                publish_dashboard.render_dashboard_markdown(
                    "owner/repo", display_cache=cache, markdown_path=output,
                )
            self.assertEqual(cached_entry, cache.entries[7])
            fetch.assert_not_called()
            stacks.assert_not_called()
        finally:
            output.unlink(missing_ok=True)


class DisplayCachePublisherTest(unittest.TestCase):
    def test_invalidations_survive_failed_publish_and_cache_reuse_across_calls(self) -> None:
        repo = "owner/repo"
        accepted = Path("accepted-dashboard-state")
        delivery = Path("delivery-dashboard-state")
        branch = "otelbot/pull-request-dashboard-delivery/repo"
        persistent = DisplayCache(Path("memory-cache"))
        publish_count = 0
        render_observations: list[tuple[set[int], set[int]]] = []
        push_messages: list[str] = []

        def load_cache(path: Path, invalidated: set[int] | None = None) -> DisplayCache:
            clone = DisplayCache(
                path,
                dict(persistent.entries),
                set(persistent.dirty_pr_numbers),
                dict(persistent.ttl_last_attempt),
            )
            clone.dirty_tokens = dict(persistent.dirty_tokens)
            clone.dirty_pr_numbers.update(invalidated or ())
            return clone

        def save_cache(cache: DisplayCache) -> None:
            persistent.entries = dict(cache.entries)
            persistent.dirty_pr_numbers = set(cache.dirty_pr_numbers)
            persistent.ttl_last_attempt = dict(cache.ttl_last_attempt)
            persistent.dirty_tokens = dict(cache.dirty_tokens)

        def fake_push(_root, message, update, **_kwargs) -> int:
            push_messages.append(message)
            if "invalidations" in message:
                self.assertEqual(publish_count, len(render_observations))
            if "display cache" in message:
                self.assertEqual(publish_count, len(render_observations))
            return update()

        def render(_repo, _labels=None, _teams=None, display_cache=None, **_kwargs):
            render_observations.append((
                set(display_cache.entries),
                set(display_cache.dirty_pr_numbers),
            ))
            if 7 not in display_cache.entries or 7 in display_cache.dirty_pr_numbers:
                display_cache.store(
                    7,
                    head_sha="head-7",
                    is_draft=False,
                    approver_logins=frozenset(),
                    title="PR 7",
                    draft_since="",
                    effective_author="author-7",
                    facts=DashboardFacts(head_sha="head-7"),
                )
            return Path("rendered-body.md")

        def publish(*_args) -> None:
            nonlocal publish_count
            publish_count += 1
            if publish_count == 1:
                raise RuntimeError("issue publication failed")

        environment = {
            "PR_DASHBOARD_DISPLAY_DELIVERY_BRANCH": branch,
            "PR_DASHBOARD_DISPLAY_INVALIDATE_JSON": "[7]",
        }
        with (
            patch.dict("os.environ", environment),
            patch.object(state, "_state_dir", None),
            patch.object(state, "_accepted_state_dir", None),
            patch.object(state, "_using_delivery_state", False),
            patch.object(
                publish_dashboard.state_branch,
                "accepted_state_dir",
                side_effect=lambda *_args, **_kwargs: nullcontext(accepted),
            ),
            patch.object(
                publish_dashboard.state_branch,
                "temporary_state_dir",
                side_effect=lambda: nullcontext(delivery),
            ),
            patch.object(
                publish_dashboard.state_branch,
                "push_state_changes",
                side_effect=fake_push,
            ),
            patch.object(state, "claim_delivery_versions", return_value=True),
            patch.object(DisplayCache, "load", side_effect=load_cache),
            patch.object(DisplayCache, "save", autospec=True, side_effect=save_cache),
            patch.object(publish_dashboard, "render_dashboard_markdown", side_effect=render),
            patch.object(publish_dashboard, "publish_dashboard", side_effect=publish),
            patch.object(publish_dashboard, "set_state_dir"),
        ):
            with self.assertRaisesRegex(RuntimeError, "issue publication failed"):
                publish_dashboard.publish_accepted_dashboard(repo, "accepted-branch")
            self.assertEqual({7}, persistent.dirty_pr_numbers)
            self.assertEqual({}, persistent.entries)

            os.environ["PR_DASHBOARD_DISPLAY_INVALIDATE_JSON"] = "[]"
            publish_dashboard.publish_accepted_dashboard(repo, "accepted-branch")
            self.assertEqual(set(), persistent.dirty_pr_numbers)
            self.assertIn(7, persistent.entries)

            publish_dashboard.publish_accepted_dashboard(repo, "accepted-branch")
            os.environ["PR_DASHBOARD_DISPLAY_INVALIDATE_JSON"] = "[7]"
            publish_dashboard.publish_accepted_dashboard(repo, "accepted-branch")

        self.assertEqual(
            [(set(), {7}), (set(), {7}), ({7}, set()), ({7}, {7})],
            render_observations,
        )
        self.assertEqual(4, publish_count)
        self.assertEqual(7, len(push_messages))


if __name__ == "__main__":
    unittest.main()
