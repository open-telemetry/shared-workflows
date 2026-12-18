from __future__ import annotations

from contextlib import nullcontext
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

import publish_dashboard
from dashboard_test_support import (
    actor,
    dashboard_state,
    pull_request_metadata,
    pull_request_source,
    review_source,
    stored_dashboard_result,
)
from github_cli import GhNotFoundError, TransientGhError
from native_stacks import NativeStack, NativeStackMember


class PublishablePrsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.list_stacks = self.enterContext(patch.object(
            publish_dashboard, "list_native_stacks", return_value=(),
        ))
        self.fetch_display = self.enterContext(patch.object(
            publish_dashboard, "fetch_pull_request_source",
            return_value=pull_request_source(),
        ))

    def test_display_metadata_reuses_routes_and_fetches_each_other_layer_once(self) -> None:
        self.list_stacks.return_value = (NativeStack(21885, (
            NativeStackMember(1, "closed", False, True),
            NativeStackMember(2, "open", False, False),
            NativeStackMember(3, "open", True, False),
        )),)
        self.fetch_display.side_effect = lambda _repo, _owner, _name, number, **_: (
            pull_request_source(pull_request=pull_request_metadata(
                number=number, title=f"Layer {number}",
                state="MERGED" if number == 1 else "OPEN",
                is_draft=number == 3,
            ))
        )
        prs = [
            {"number": 2, "title": "Ready"},
            {"number": 3, "title": "Draft", "isDraft": True},
        ]

        stacks, facts = publish_dashboard.collect_display_metadata(
            "owner/repo", prs, (stored_dashboard_result(2),), frozenset(),
        )

        self.list_stacks.assert_called_once_with("owner/repo", {2, 3})
        self.assertEqual([3], [call.args[3] for call in self.fetch_display.call_args_list])
        self.assertEqual({3}, set(facts))
        self.assertEqual(["", "Ready", "Draft"], [
            member.title for member in stacks[0].members
        ])
        for call in self.fetch_display.call_args_list:
            self.assertEqual(
                {"include_commits": False, "include_display_details": True},
                call.kwargs,
            )

    def test_unavailable_stacks_leave_draft_collection_and_regular_dashboard_intact(self) -> None:
        for error in (GhNotFoundError("unavailable"), ValueError("invalid metadata")):
            with self.subTest(error=error):
                self.list_stacks.side_effect = error
                with patch("sys.stderr") as stderr:
                    stacks, facts = publish_dashboard.collect_display_metadata(
                        "owner/repo",
                        [{"number": 7, "isDraft": True}],
                        (), frozenset(),
                    )
                self.assertEqual((), stacks)
                self.assertEqual({7}, set(facts))
                self.assertIn("publishing the regular dashboard", str(stderr.write.call_args_list))

    def test_failed_display_fetch_keeps_member_and_leaves_facts_unavailable(self) -> None:
        self.list_stacks.return_value = (NativeStack(21885, (
            NativeStackMember(1, "closed", False, True),
            NativeStackMember(2, "open", False, False),
        )),)
        self.fetch_display.side_effect = TransientGhError("temporary")
        with patch("sys.stderr"):
            stacks, facts = publish_dashboard.collect_display_metadata(
                "owner/repo", [{"number": 2, "title": "Ready"}],
                (), frozenset(),
            )
        self.assertEqual({}, facts)
        self.assertEqual([1, 2], [member.number for member in stacks[0].members])
        self.assertEqual([2], [call.args[3] for call in self.fetch_display.call_args_list])

    @patch.object(publish_dashboard, "gh_api")
    def test_stack_reviewer_facts_exclude_recovered_authors(self, api) -> None:
        self.list_stacks.return_value = (NativeStack(21885, (
            NativeStackMember(1, "closed", False, True),
            NativeStackMember(2, "open", False, False),
            NativeStackMember(3, "open", True, False),
        )),)
        self.fetch_display.side_effect = lambda _repo, _owner, _name, number, **_: (
            pull_request_source(
                pull_request=pull_request_metadata(
                    number=number, author=actor("Copilot"),
                    state="MERGED" if number == 1 else "OPEN",
                    is_draft=number == 3,
                ),
                reviews=(
                    review_source(actor=actor(f"human-{number}"), state="APPROVED"),
                    review_source(actor=actor("reviewer"), state="APPROVED"),
                ),
            )
        )
        api.side_effect = [
            [{"committer": {"login": "human-2"}}],
        ]

        _, facts = publish_dashboard.collect_display_metadata(
            "owner/repo",
            [
                {"number": 2, "title": "Ready"},
                {"number": 3, "isDraft": True, "effectiveAuthor": "human-3"},
            ],
            (), frozenset(),
        )

        self.assertEqual({
            number: (f"human-{number}", ["reviewer"]) for number in (2, 3)
        }, {
            number: (fact.author, [reviewer.login for reviewer in fact.reviewers])
            for number, fact in facts.items()
        })
        self.assertEqual([
            call("/repos/owner/repo/pulls/2/commits?per_page=1"),
        ], api.call_args_list)

    def test_parses_labels_to_display_json(self) -> None:
        self.assertEqual(
            ["size/*", "breaking change"],
            publish_dashboard.parse_labels_to_display_json(
                '["size/*", "breaking change"]'
            ),
        )

    def test_rejects_invalid_labels_to_display_json(self) -> None:
        invalid_values = (
            ("{", "must be valid JSON"),
            ("{}", "must be a JSON array of non-blank strings"),
            ('["size/*", 1]', "must be a JSON array of non-blank strings"),
            ('[""]', "must be a JSON array of non-blank strings"),
            ('["   "]', "must be a JSON array of non-blank strings"),
        )
        for raw, message in invalid_values:
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(RuntimeError, message):
                    publish_dashboard.parse_labels_to_display_json(raw)

    def test_omits_untracked_non_drafts_during_initial_backfill(self) -> None:
        prs = [
            {"number": 1, "isDraft": False},
            {"number": 2, "isDraft": False, "author": {"login": "opentelemetrybot"}},
            {"number": 3, "isDraft": True},
            {"number": 4, "isDraft": False},
        ]

        self.assertEqual(
            publish_dashboard.publishable_prs(
                prs,
                (stored_dashboard_result(1),),
                frozenset({4}),
            ),
            [prs[0], prs[2], prs[3]],
        )

    def test_keeps_pr_visible_while_its_ready_for_review_route_is_pending(self) -> None:
        pr = {"number": 7, "title": "Feature", "author": {"login": "contributor"}}
        draft_state = dashboard_state(
            initial_backfill_complete=True,
            draft_pr_numbers=frozenset({7}),
        )
        routed_state = draft_state.with_result(7, stored_dashboard_result(7, "approver"))

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                publish_dashboard, "fetch_latest_draft_transitions", return_value={},
            ) as fetch_transitions,
        ):
            for is_draft, state, heading in (
                (True, draft_state, "Draft pull requests"),
                (False, draft_state, "Draft pull requests"),
                (False, routed_state, "Waiting on reviewers"),
                (False, dashboard_state(initial_backfill_complete=True), "Unknown"),
            ):
                with (
                    self.subTest(is_draft=is_draft, heading=heading),
                    patch.object(publish_dashboard, "load_dashboard_state_cache", return_value=state),
                    patch.object(
                        publish_dashboard, "list_open_prs", return_value=[{**pr, "isDraft": is_draft}],
                    ),
                ):
                    path = publish_dashboard.render_dashboard_markdown(
                        "open-telemetry/example", markdown_path=Path(tmp) / "dashboard.md",
                    )
                    markdown = path.read_text(encoding="utf-8")
                    self.assertIn(f"## {heading} (1)\n\n", markdown)
                    self.assertEqual(1, markdown.count("| #7 Feature |"))
                    if heading == "Unknown":
                        self.assertIn("| #7 Feature | contributor | ? | ? | ? | ? |", markdown)

        fetch_transitions.assert_called_once_with("open-telemetry/example", [7])
        self.fetch_display.assert_called_once()

    @patch.object(publish_dashboard, "fetch_latest_draft_transitions")
    def test_adds_latest_draft_transition_with_creation_fallback(
        self,
        fetch_transitions: object,
    ) -> None:
        fetch_transitions.return_value = {2: "2026-07-17T00:00:00Z"}
        prs = [
            {"number": 1, "isDraft": False, "createdAt": "2026-07-01T00:00:00Z"},
            {"number": 2, "isDraft": True, "createdAt": "2026-07-02T00:00:00Z"},
            {"number": 3, "isDraft": True, "createdAt": "2026-07-03T00:00:00Z"},
        ]

        publish_dashboard.add_draft_since("open-telemetry/example", prs)

        self.assertNotIn("draftSince", prs[0])
        self.assertEqual("2026-07-17T00:00:00Z", prs[1]["draftSince"])
        self.assertEqual("2026-07-03T00:00:00Z", prs[2]["draftSince"])
        fetch_transitions.assert_called_once_with(
            "open-telemetry/example",
            [2, 3],
        )

    @patch.object(publish_dashboard, "gh_api")
    def test_draft_authors_prefer_human_assignees_without_fetching_commits(
        self,
        gh_api,
    ) -> None:
        for login in ("Copilot", "app/copilot-swe-agent", "copilot-swe-agent[bot]"):
            with self.subTest(login=login):
                prs = [{
                    "number": 7,
                    "isDraft": True,
                    "author": {"login": login},
                    "assignees": [
                        {"login": "Copilot"},
                        {"login": "app/copilot-swe-agent"},
                        {"login": "opentelemetrybot"},
                        {"login": "renovate[bot]"},
                        {"login": "human-author"},
                        {"login": "another-human"},
                    ],
                }]

                publish_dashboard.add_draft_authors("open-telemetry/example", prs)

                self.assertEqual("human-author", prs[0]["effectiveAuthor"])
                self.assertEqual({"login": login}, prs[0]["author"])
        gh_api.assert_not_called()

    @patch.object(publish_dashboard, "gh_api")
    def test_draft_author_falls_back_to_first_commit_committer(
        self,
        gh_api,
    ) -> None:
        gh_api.return_value = [{
            "author": {"login": "Copilot"},
            "committer": {"login": "human-committer", "type": "User"},
        }]
        prs = [{
            "number": 7,
            "isDraft": True,
            "author": {"login": "Copilot"},
            "assignees": [{"login": "Copilot"}],
        }]

        publish_dashboard.add_draft_authors("open-telemetry/example", prs)

        self.assertEqual("human-committer", prs[0]["effectiveAuthor"])
        gh_api.assert_called_once_with(
            "/repos/open-telemetry/example/pulls/7/commits?per_page=1"
        )

    @patch.object(publish_dashboard, "gh_api")
    def test_draft_author_keeps_copilot_without_a_human_committer(
        self,
        gh_api,
    ) -> None:
        commits = (
            [],
            [{"committer": None}],
            [{"committer": {"login": "Copilot"}}],
            [{"committer": {"login": "opentelemetrybot"}}],
            [{"committer": {"login": "renovate[bot]"}}],
            [{"committer": {"login": "automation", "type": "Bot"}}],
            [{"committer": {"login": "copilot-pull-request-reviewer"}}],
            [
                {"committer": {"login": "Copilot"}},
                {"committer": {"login": "later-human"}},
            ],
        )
        for value in commits:
            with self.subTest(commits=value):
                gh_api.return_value = value
                prs = [{
                    "number": 7,
                    "isDraft": True,
                    "author": {"login": "Copilot"},
                }]

                publish_dashboard.add_draft_authors("open-telemetry/example", prs)

                self.assertEqual("Copilot", prs[0]["effectiveAuthor"])

    @patch.object(publish_dashboard, "gh_api")
    def test_draft_authors_leave_other_authors_and_non_drafts_unchanged(
        self,
        gh_api,
    ) -> None:
        prs = [
            {
                "number": 7,
                "isDraft": True,
                "author": {"login": "human-author"},
                "assignees": [{"login": "another-human"}],
            },
            {
                "number": 8,
                "isDraft": True,
                "author": {"login": "renovate[bot]"},
            },
            {"number": 9, "isDraft": False, "author": {"login": "Copilot"}},
        ]

        publish_dashboard.add_draft_authors("open-telemetry/example", prs)

        self.assertEqual("human-author", prs[0]["effectiveAuthor"])
        self.assertEqual("renovate[bot]", prs[1]["effectiveAuthor"])
        self.assertNotIn("effectiveAuthor", prs[2])
        gh_api.assert_not_called()

    @patch.object(
        publish_dashboard,
        "gh_api",
        side_effect=RuntimeError("commit fetch failed"),
    )
    def test_draft_author_commit_fetch_failure_is_not_hidden(self, gh_api) -> None:
        prs = [{
            "number": 7,
            "isDraft": True,
            "author": {"login": "Copilot"},
        }]

        with self.assertRaisesRegex(RuntimeError, "commit fetch failed"):
            publish_dashboard.add_draft_authors("open-telemetry/example", prs)

        self.assertNotIn("effectiveAuthor", prs[0])

    @patch.object(publish_dashboard, "publish_dashboard")
    @patch.object(publish_dashboard, "render_dashboard_markdown", return_value=Path("dashboard.md"))
    @patch.object(publish_dashboard, "set_state_dir")
    def test_publishes_from_read_only_accepted_state(
        self,
        set_state_dir: object,
        render_dashboard_markdown: object,
        publish: object,
    ) -> None:
        checkout_dir = Path("checkout")
        with patch.object(
            publish_dashboard.state_branch,
            "accepted_state_dir",
            return_value=nullcontext(checkout_dir),
        ) as accepted_state_dir:
            publish_dashboard.publish_accepted_dashboard(
                "open-telemetry/example",
                "state-branch",
                ["size/*"],
                ["example-approvers"],
            )

        accepted_state_dir.assert_called_once_with("state-branch", required=True)
        set_state_dir.assert_called_once_with(checkout_dir / "example")
        render_dashboard_markdown.assert_called_once_with(
            "open-telemetry/example",
            ["size/*"],
            ["example-approvers"],
        )
        publish.assert_called_once_with("open-telemetry/example", Path("dashboard.md"))

    @patch.object(publish_dashboard, "publish_dashboard")
    @patch.object(
        publish_dashboard,
        "render_dashboard_markdown",
        side_effect=[Path("old.md"), Path("new.md")],
    )
    @patch.object(publish_dashboard, "set_state_dir")
    def test_worker_advancement_does_not_retry_a_pinned_snapshot(
        self,
        _set_state_dir: object,
        _render_dashboard_markdown: object,
        publish: object,
    ) -> None:
        with patch.object(
            publish_dashboard.state_branch,
            "accepted_state_dir",
            side_effect=[nullcontext(Path("old")), nullcontext(Path("new"))],
        ):
            publish_dashboard.publish_accepted_dashboard(
                "open-telemetry/example",
                "state-branch",
            )

        self.assertEqual(
            [call.args[1] for call in publish.call_args_list],
            [Path("old.md")],
        )

    def test_parses_approver_teams_json(self) -> None:
        self.assertEqual(
            ["example-approvers"],
            publish_dashboard.parse_approver_teams_json('["example-approvers"]'),
        )
        for raw in ("{", '"example-approvers"', '[""]'):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(RuntimeError, "APPROVER_TEAMS_JSON"):
                    publish_dashboard.parse_approver_teams_json(raw)

    @patch.object(publish_dashboard, "publish_accepted_dashboard")
    def test_main_passes_approver_teams_from_the_environment(
        self,
        publish_accepted: object,
    ) -> None:
        with (
            patch.object(
                sys,
                "argv",
                ["publish_dashboard.py", "--repo", "example", "--state-branch", "state"],
            ),
            patch.dict(
                os.environ,
                {"APPROVER_TEAMS_JSON": '["example-approvers"]'},
            ),
        ):
            self.assertEqual(0, publish_dashboard.main())

        publish_accepted.assert_called_once_with(
            "open-telemetry/example",
            "state",
            [],
            ["example-approvers"],
        )

    @patch.object(publish_dashboard, "publish_accepted_dashboard")
    def test_main_defaults_to_no_approver_teams(self, publish_accepted: object) -> None:
        environment = {
            key: value
            for key, value in os.environ.items()
            if key != "APPROVER_TEAMS_JSON"
        }
        with (
            patch.object(
                sys,
                "argv",
                ["publish_dashboard.py", "--repo", "example", "--state-branch", "state"],
            ),
            patch.dict(os.environ, environment, clear=True),
        ):
            self.assertEqual(0, publish_dashboard.main())

        self.assertEqual([], publish_accepted.call_args.args[3])

    @patch.object(publish_dashboard, "publish_accepted_dashboard")
    def test_main_accepts_legacy_large_repo_flag_without_changing_publication(
        self,
        publish_accepted: object,
    ) -> None:
        for flags in ([], ["--large-repo"]):
            with self.subTest(flags=flags):
                publish_accepted.reset_mock()
                with (
                    patch.object(
                        sys,
                        "argv",
                        [
                            "publish_dashboard.py",
                            "--repo", "example",
                            "--state-branch", "state",
                            "--labels-to-display-json", '["size/*"]',
                            *flags,
                        ],
                    ),
                    patch.dict(
                        os.environ,
                        {"APPROVER_TEAMS_JSON": '["example-approvers"]'},
                    ),
                ):
                    self.assertEqual(0, publish_dashboard.main())

                publish_accepted.assert_called_once_with(
                    "open-telemetry/example",
                    "state",
                    ["size/*"],
                    ["example-approvers"],
                )

    def test_passes_labels_and_approvers_to_renderer(self) -> None:
        prs = [
            {
                "number": 1,
                "isDraft": False,
                "labels": [{"name": "size/L", "color": "5319e7"}],
            },
        ]
        results = (stored_dashboard_result(1),)
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "dashboard.md"
            with (
                patch.object(
                    publish_dashboard,
                    "load_dashboard_state_cache",
                    return_value=dashboard_state(),
                ),
                patch.object(publish_dashboard, "list_open_prs", return_value=prs),
                patch.object(
                    publish_dashboard,
                    "results_from_dashboard_state",
                    return_value=results,
                ),
                patch.object(
                    publish_dashboard,
                    "render_pr_tables",
                    return_value="dashboard\n",
                ) as render_pr_tables,
                patch.object(
                    publish_dashboard,
                    "dashboard_markdown_path",
                    return_value=output_path,
                ),
                patch.object(
                    publish_dashboard,
                    "load_team_members",
                    return_value={"approver"},
                ) as load_team_members,
            ):
                self.assertEqual(
                    output_path,
                    publish_dashboard.render_dashboard_markdown(
                        "open-telemetry/example",
                        ["size/*"],
                        ["example-approvers"],
                    ),
                )

        load_team_members.assert_called_once_with(
            "open-telemetry",
            ["example-approvers"],
        )
        render_pr_tables.assert_called_once_with(
            prs,
            results,
            skip_drafts=False,
            labels_to_display=["size/*"],
            approver_logins=frozenset({"approver"}),
            repo="open-telemetry/example",
            stacks=(),
            display_facts={},
            retained_drafts=frozenset(),
        )

    def test_skips_team_lookup_without_approver_teams(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "dashboard.md"
            with (
                patch.object(
                    publish_dashboard,
                    "load_dashboard_state_cache",
                    return_value=dashboard_state(),
                ),
                patch.object(publish_dashboard, "list_open_prs", return_value=[]),
                patch.object(
                    publish_dashboard,
                    "dashboard_markdown_path",
                    return_value=output_path,
                ),
                patch.object(publish_dashboard, "load_team_members") as load_team_members,
            ):
                publish_dashboard.render_dashboard_markdown(
                    "open-telemetry/example",
                )

        load_team_members.assert_not_called()

    def test_renders_effective_draft_authors_from_the_open_pull_listing(self) -> None:
        pulls = [
            {
                "number": 7,
                "title": "Assigned draft",
                "draft": True,
                "user": {"login": "Copilot"},
                "assignees": [{"login": "Copilot"}, {"login": "human-assignee"}],
            },
            {
                "number": 8,
                "title": "Unassigned draft",
                "draft": True,
                "user": {"login": "Copilot"},
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "dashboard.md"
            with (
                patch.object(
                    publish_dashboard,
                    "load_dashboard_state_cache",
                    return_value=dashboard_state(),
                ),
                patch("github_cli._list_open_pulls", return_value=pulls),
                patch.object(
                    publish_dashboard,
                    "gh_api",
                    return_value=[{"committer": {"login": "human-committer"}}],
                ) as gh_api,
                patch.object(
                    publish_dashboard,
                    "fetch_latest_draft_transitions",
                    return_value={},
                ),
                patch.object(
                    publish_dashboard,
                    "dashboard_markdown_path",
                    return_value=output_path,
                ),
            ):
                path = publish_dashboard.render_dashboard_markdown(
                    "open-telemetry/example",
                )
                markdown = path.read_text(encoding="utf-8")

        self.assertIn("| #7 Assigned draft | human-assignee |", markdown)
        self.assertIn("| #8 Unassigned draft | human-committer |", markdown)
        self.assertNotIn("| Copilot |", markdown)
        gh_api.assert_called_once_with(
            "/repos/open-telemetry/example/pulls/8/commits?per_page=1"
        )

    def test_oversized_non_draft_dashboard_skips_draft_metadata_fetches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "dashboard.md"
            with (
                patch.object(
                    publish_dashboard,
                    "load_dashboard_state_cache",
                    return_value=dashboard_state(),
                ),
                patch.object(
                    publish_dashboard,
                    "list_open_prs",
                    return_value=[
                        {
                            "number": 1,
                            "title": "x" * publish_dashboard.ISSUE_BODY_MAX_CHARS,
                            "isDraft": False,
                        },
                        {
                            "number": 7,
                            "isDraft": True,
                            "author": {"login": "Copilot"},
                        },
                    ],
                ),
                patch.object(
                    publish_dashboard,
                    "results_from_dashboard_state",
                    return_value=(stored_dashboard_result(1),),
                ),
                patch.object(publish_dashboard, "add_draft_authors") as add_authors,
                patch.object(publish_dashboard, "add_draft_since") as add_since,
                patch.object(
                    publish_dashboard,
                    "dashboard_markdown_path",
                    return_value=output_path,
                ),
            ):
                path = publish_dashboard.render_dashboard_markdown(
                    "open-telemetry/example",
                )
                markdown = path.read_text(encoding="utf-8")

        self.assertIn("## Draft pull requests (1)\n\n_More 1 PR not shown_", markdown)
        self.assertIn("All drafts are omitted to fit GitHub's issue-body limit.", markdown)
        self.assertNotIn("| #7 ", markdown)
        self.assertLessEqual(len(markdown), publish_dashboard.ISSUE_BODY_MAX_CHARS)
        add_authors.assert_not_called()
        add_since.assert_not_called()

    def test_publisher_retains_the_final_size_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(
                    publish_dashboard,
                    "load_dashboard_state_cache",
                    return_value=dashboard_state(),
                ),
                patch.object(publish_dashboard, "list_open_prs", return_value=[]),
                patch.object(
                    publish_dashboard,
                    "render_pr_tables",
                    return_value="x" * (publish_dashboard.ISSUE_BODY_MAX_CHARS + 1),
                ),
                patch.object(
                    publish_dashboard,
                    "dashboard_markdown_path",
                    return_value=Path(tmp) / "dashboard.md",
                ),
                self.assertRaisesRegex(RuntimeError, "exceeds GitHub's"),
            ):
                publish_dashboard.render_dashboard_markdown("open-telemetry/example")


if __name__ == "__main__":
    unittest.main()
