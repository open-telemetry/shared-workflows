import base64
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit
import coordinator
import hosted


REPO = "open-telemetry/opentelemetry-java-instrumentation"
FORK = "opentelemetrybot/opentelemetry-java-instrumentation"
RULE = {"path": ".github/copilot-instructions.md", "text": "- Keep examples current."}


def finding():
    return {
        "repo": REPO, "sha": "a" * 40, "tree": "b" * 40, "base": "main",
        "rule": RULE, "first_line": 3, "last_line": 3,
        "title": "Update the timeout example", "explanation": "Use the documented default.",
        "fix": [{"path": "README.md", "mode": "100644", "type": "blob", "content": "New example.\n"}],
    }


class EnrollmentTest(unittest.TestCase):
    @patch.object(audit, "api", return_value={"workflow_run_id": 42})
    @patch.object(audit, "summary")
    def test_pilot_continuations_stay_on_the_staging_branch(self, _summary, api):
        coordinator.dispatch("open-telemetry/semantic-conventions-conformance", ["a" * 32])
        self.assertEqual(api.call_args.kwargs["body"], {
            "ref": "trask-instruction-audit-pilot",
            "return_run_details": True,
            "inputs": {"repository": "semantic-conventions-conformance", "continuation": "a" * 32},
        })

    def test_defaults_are_independent_of_review_generation_enrollment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repositories.json"
            path.write_text('{"repositories":{"example":{}}}', encoding="utf-8")
            self.assertEqual(hosted.settings("example", path),
                             {"publish_audit_fixes": False, "max_open_audit_prs": 5, "max_audit_workers": 5})
            with self.assertRaisesRegex(ValueError, "not enrolled"):
                hosted.settings("not-enrolled", path)
            for entry in ({"publish_audit_fixes": "false"}, {"max_open_audit_prs": True},
                          {"max_open_audit_prs": 0}, {"max_audit_workers": True}, {"max_audit_workers": 0},
                          {"max_audit_workers": 11}, {"model": "other"}):
                path.write_text(json.dumps({"repositories": {"example": entry}}), encoding="utf-8")
                with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, "Invalid"):
                    hosted.settings("example", path)

    def test_worker_and_pr_limits_can_be_overridden_independently_per_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repositories.json"
            path.write_text('{"repositories":{"workers":{"max_audit_workers":10},"prs":{"max_open_audit_prs":8}}}',
                            encoding="utf-8")
            self.assertEqual(hosted.settings("workers", path),
                             {"publish_audit_fixes": False, "max_open_audit_prs": 5, "max_audit_workers": 10})
            self.assertEqual(hosted.settings("prs", path),
                             {"publish_audit_fixes": False, "max_open_audit_prs": 8, "max_audit_workers": 5})

    @patch.object(audit, "output")
    @patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"})
    def test_hourly_targets_include_enrolled_repositories_in_both_modes(self, output):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repositories.json"
            path.write_text('{"repositories":{"manual":{},"scheduled":{"publish_audit_fixes":true}}}', encoding="utf-8")
            with patch.object(hosted, "enrollment", return_value=hosted.enrollment(path)):
                coordinator.main("refill-targets")
        output.assert_called_once_with("repositories", '["manual", "scheduled"]')

    @patch.object(audit, "output")
    @patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": hosted.CENTRAL,
                             "TARGET_REPOSITORY": "manual"})
    def test_run_now_scans_only_the_selected_target(self, output):
        with patch.object(hosted, "enrollment", return_value={"manual": {}, "other": {}}):
            coordinator.main("refill-targets")
        output.assert_called_once_with("repositories", '["manual"]')

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": hosted.CENTRAL, "TARGET_REPOSITORY": "../example"})
    def test_dispatch_cannot_escape_the_enrollment(self):
        with self.assertRaises(ValueError):
            hosted.target()


@patch.object(audit, "summary")
@patch.object(audit, "output")
class StateTest(unittest.TestCase):
    @patch.object(hosted, "read_state")
    @patch.object(audit, "api")
    def test_state_writes_are_per_target_non_force_updates_in_central_repo(self, api, read, _output, _summary):
        read.return_value = ("a" * 40, {})
        api.side_effect = [{"sha": "b" * 40}, {"sha": "c" * 40}, {}]
        state = {}
        self.assertEqual(hosted.write_state(REPO, "a" * 40, state, token="central"), "c" * 40)
        read.assert_called_once_with(REPO, token="central")
        self.assertTrue(all(call.args[0] == hosted.CENTRAL for call in api.call_args_list))
        self.assertTrue(all(call.kwargs["token"] == "central" for call in api.call_args_list))
        self.assertEqual(api.call_args_list[1].kwargs["body"]["parents"], ["a" * 40])
        self.assertEqual(api.call_args.args[1],
                         "/git/refs/heads/otelbot/instruction-audit-state-opentelemetry-java-instrumentation")
        self.assertEqual(api.call_args.kwargs["body"], {"sha": "c" * 40, "force": False})
        api.reset_mock()
        with self.assertRaisesRegex(ValueError, "changed"):
            hosted.write_state(REPO, "e" * 40, state)
        api.assert_not_called()

    @patch.object(audit, "api")
    def test_reads_legacy_cursor_from_central_state_with_wrapped_base64(self, api, _output, _summary):
        state = {"anchor": RULE, "sha": "a" * 40, "offset": 2}
        content = base64.encodebytes(json.dumps(state).encode()).decode()
        api.side_effect = [
            {"object": {"sha": "b" * 40}},
            {"type": "file", "encoding": "base64", "size": len(content), "content": content},
        ]
        self.assertEqual(hosted.read_state(REPO), ("b" * 40, state))
        self.assertTrue(all(call.args[0] == hosted.CENTRAL for call in api.call_args_list))

    def test_unknown_rolling_state_fails_closed(self, _output, _summary):
        state = dict(version=2, rules=[], workers={}, outcomes={}, recovery={}, publish=True)
        with self.assertRaisesRegex(ValueError, "Invalid rolling audit state"):
            hosted.validate_state(state)


class RollingTest(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.head = None
        self.completed = set()
        self.config = {"publish_audit_fixes": True, "max_open_audit_prs": 20, "max_audit_workers": 5}
        self.source = "".join(f"- Rule {i}.\n" for i in range(12))
        self.enterContext(patch.object(audit, "summary"))
        self.enterContext(patch.object(hosted, "read_state", side_effect=lambda _: (self.head, copy.deepcopy(self.state))))
        self.enterContext(patch.object(hosted, "write_state", side_effect=self.write))
        self.enterContext(patch.object(audit, "api", side_effect=self.api))
        self.slots = self.enterContext(patch.object(hosted, "pr_slots", return_value=20))
        self.snapshot = self.enterContext(patch.object(audit, "snapshot", return_value=(
            "main", "a" * 40, "b" * 40, {RULE["path"]: ("100644", "blob")},
        )))
        self.enterContext(patch.object(audit, "read_blob", side_effect=lambda *_: self.source))

    def write(self, repo, head, state, *, token=None):
        self.assertEqual((repo, head), (REPO, self.head))
        self.assertNotEqual(token, "bot")
        hosted.validate_state(state)
        self.state = copy.deepcopy(state)
        self.head = "c" * 40
        return self.head

    def api(self, repo, path=""):
        if path:
            self.assertEqual(repo, hosted.CENTRAL)
            self.assertTrue(path.startswith("/actions/runs/"))
            return {"status": "completed" if path.split("/")[-1] in self.completed else "in_progress"}
        self.assertEqual(repo, REPO)
        return {"full_name": REPO, "visibility": "public", "archived": False, "disabled": False}

    def start(self, run, ticket="", now=100):
        tickets = []
        if not ticket:
            tickets = self.refill(now=now)
            if not tickets:
                return None, None, []
            ticket = tickets.pop(0)
        plan, prompt, replacements = coordinator.start(
            REPO, "snapshot", self.config, ticket=ticket, run=run, now=now
        )
        return plan, prompt, tickets + replacements

    def settle(self, plan, run, outcome):
        return coordinator.settle(REPO, self.config, plan, run=run, now=101, outcome=outcome)

    def refill(self, now=102):
        return coordinator.refill(REPO, "refill-snapshot", self.config, now=now)

    def test_legacy_cursor_starts_fresh_and_keeps_duplicate_occurrences_distinct(self):
        self.state = dict(anchor=RULE, sha="e" * 40, offset=1)
        self.source = "- Duplicate.\n- Duplicate.\n"
        first, _, (ticket,) = self.start("1")
        self.snapshot.assert_called_with(REPO, "snapshot", None)
        self.assertEqual(first["selection"]["first_line"], 1)
        later, _, _ = self.start("2", ticket)
        self.assertEqual(later["selection"]["first_line"], 2)
        self.assertNotEqual(first["rule"], later["rule"])
        self.assertEqual(self.settle(later, "2", "clean"), [])
        self.assertEqual(self.state["outcomes"], {later["rule"]: "done"})
        self.assertEqual(self.settle(first, "1", "published"), [])
        self.assertEqual(self.state["outcomes"], {first["rule"]: "done", later["rule"]: "done"})

    def test_raising_the_pr_limit_does_not_raise_the_five_worker_default(self):
        _, _, tickets = self.start("1")
        self.assertEqual(len(tickets), 4)
        self.slots.assert_called_with(REPO, 20, token="")

    def test_worker_override_is_bounded_by_free_pr_slots(self):
        self.config["max_audit_workers"] = 7
        _, _, tickets = self.start("1")
        self.assertEqual(len(tickets), 6)
        self.slots.return_value = 2
        for i, ticket in enumerate(tickets[:-1], start=2):
            self.assertEqual(self.start(str(i), ticket), (None, None, []))
        second, _, tickets = self.start("7", tickets[-1])
        self.assertEqual(second["selection"]["first_line"], 2)
        self.assertEqual(tickets, [])
        self.assertEqual(len(self.state["workers"]), 2)

    def test_lowering_the_worker_limit_allows_active_workers_to_settle(self):
        self.config["max_audit_workers"] = 3
        first, _, (second_ticket, third_ticket) = self.start("1")
        second, _, _ = self.start("2", second_ticket)
        self.start("3", third_ticket)
        self.config["max_audit_workers"] = 2
        self.assertEqual(self.settle(first, "1", "clean"), [])
        (replacement,) = self.settle(second, "2", "clean")
        fourth, _, _ = self.start("4", replacement)
        self.assertEqual(fourth["selection"]["first_line"], 4)

    def test_one_later_retry_then_set_aside_while_other_rules_continue(self):
        self.slots.return_value = 2
        self.source = "- First.\n- Second.\n- Third.\n- Fourth.\n"
        first, _, (second_ticket,) = self.start("1")
        second, _, _ = self.start("2", second_ticket)
        (third_ticket,) = self.settle(first, "1", "unavailable")
        third, _, _ = self.start("3", third_ticket)
        self.assertEqual(third["selection"]["first_line"], 3)
        (fourth_ticket,) = self.settle(third, "3", "clean")
        fourth, _, _ = self.start("4", fourth_ticket)
        (retry_ticket,) = self.settle(fourth, "4", "clean")
        first_again, _, _ = self.start("5", retry_ticket)
        self.assertEqual(first_again["rule"], first["rule"])
        self.assertEqual(self.settle(first_again, "5", "unresolved"), [])
        self.assertEqual(self.state["outcomes"][first["rule"]], "unresolved")
        self.assertEqual(self.settle(second, "2", "clean"), [])
        self.assertEqual(self.refill(), [])
        self.assertEqual(self.state["outcomes"][first["rule"]], "unresolved")

    def test_hourly_recovers_original_publication_after_rule_edit_even_at_cap(self):
        self.source = RULE["text"] + "\n- Peer rule.\n"
        first, _, (ticket,) = self.start("1")
        peer, _, _ = self.start("2", ticket)
        self.assertEqual(self.settle(first, "1", "blocked"), [])
        self.assertEqual(self.settle(peer, "2", "deferred"), [])
        self.assertEqual(self.state["outcomes"], {first["rule"]: "blocked"})

        base, _, tree, entries = self.snapshot.return_value
        self.snapshot.return_value = (base, "e" * 40, tree, entries)
        self.source = "- Edited rule.\n- Peer rule.\n"
        original = dict(base=base, branch=hosted.fix_branch(first["selection"]))
        with patch.object(hosted, "reconcile_publication") as reconcile:
            reconcile.side_effect = audit.GitHubAPIError("GitHub API returned HTTP 503")
            self.assertEqual(self.refill(), [])
            reconcile.assert_called_once_with(REPO, original)
            self.assertEqual(self.state["recovery"], {first["rule"]: original})

            self.slots.return_value = 0
            reconcile.side_effect = None
            reconcile.return_value = f"https://github.com/{REPO}/pull/1"
            self.assertEqual(self.refill(), [])
            self.assertEqual(self.state["recovery"], {})
            self.assertNotIn(first["rule"], self.state["outcomes"])
            self.slots.return_value = 1
            (ticket,) = self.refill()
            edited, _, _ = self.start("3", ticket)
            self.assertEqual(edited["selection"]["rule"]["text"], "- Edited rule.")
            self.assertEqual(edited["selection"]["sha"], "e" * 40)
            self.assertEqual(reconcile.call_count, 2)

    def test_queued_publisher_defers_before_failed_publication_settles(self):
        self.source = RULE["text"] + "\n- Peer rule.\n"
        first, _, (ticket,) = self.start("1")
        peer, _, _ = self.start("2", ticket)
        original = dict(base="main", branch=hosted.fix_branch(first["selection"]))

        def lose_publish_response(repo, result, *, before_publish):
            self.assertEqual(os.environ["GH_TOKEN"], "bot")
            before_publish()
            self.assertEqual(self.state["recovery"], {first["rule"]: original})
            raise OSError("Lost PR creation response")

        with (
            patch.dict(os.environ, {"GH_TOKEN": "central", "PUBLISH_TOKEN": "bot"}),
            patch.object(audit, "load_result", side_effect=[
                plan["selection"] | {"followup": {}} for plan in (first, peer)
            ]),
            patch.object(audit, "output") as output,
            patch.object(hosted, "publish", side_effect=lose_publish_response) as publish,
            patch.object(hosted, "reconcile_publication") as reconcile,
        ):
            with self.assertRaisesRegex(OSError, "Lost PR creation response"):
                coordinator.publish(REPO, first, "1")
            self.assertNotIn(first["rule"], self.state["outcomes"])
            self.assertEqual(self.refill(), [])
            reconcile.assert_not_called()
            coordinator.publish(REPO, peer, "2")
        output.assert_called_once_with("deferred", "true")
        publish.assert_called_once()
        self.assertEqual(self.settle(peer, "2", "deferred"), [])
        self.assertNotIn(peer["rule"], self.state["outcomes"])
        self.assertEqual(self.settle(first, "1", "blocked"), [])
        self.assertEqual(self.state["outcomes"][first["rule"]], "blocked")
        self.assertEqual(self.state["recovery"], {first["rule"]: original})

    def test_confirmed_publication_and_late_cap_clear_pending_hold(self):
        self.source = RULE["text"] + "\n- Peer rule.\n"
        first, _, (ticket,) = self.start("1")
        peer, _, _ = self.start("2", ticket)
        for plan, run, at_capacity in ((first, "1", False), (peer, "2", True)):
            with self.subTest(at_capacity=at_capacity):
                def finish_publish(repo, result, *, before_publish):
                    before_publish()
                    self.assertIn(plan["rule"], self.state["recovery"])
                    if at_capacity:
                        raise hosted.CapacityReached("Late cap")
                    audit.output("handled", "true")

                with (
                    patch.dict(os.environ, {"GH_TOKEN": "central", "PUBLISH_TOKEN": "bot"}),
                    patch.object(audit, "load_result", return_value=plan["selection"] | {"followup": {}}),
                    patch.object(audit, "output") as output,
                    patch.object(hosted, "publish", side_effect=finish_publish),
                ):
                    coordinator.publish(REPO, plan, run)
                output.assert_called_once_with("at_capacity" if at_capacity else "handled", "true")
                self.assertEqual(self.state["recovery"], {})
                self.settle(plan, run, "capacity" if at_capacity else "published")

    def test_reaping_an_unsettled_worker_checks_original_publication_before_retrying(self):
        self.source = RULE["text"] + "\n"
        first, _, _ = self.start("1")
        self.completed.add("1")
        with patch.object(hosted, "reconcile_publication", return_value=None) as reconcile:
            (ticket,) = self.refill()
        reconcile.assert_called_once_with(REPO, dict(base="main", branch=hosted.fix_branch(first["selection"])))
        retry, _, _ = self.start("2", ticket)
        self.assertEqual(retry["rule"], first["rule"])
        self.assertEqual(self.state["outcomes"], {})
        with self.assertRaisesRegex(ValueError, "no longer owns"):
            self.settle(first, "1", "published")

    def test_hourly_refill_resumes_known_cap_stop_without_replacing_reservations_or_spending_retry(self):
        self.source = RULE["text"] + "\n"
        self.slots.return_value = 1
        first, _, _ = self.start("1")
        (retry_ticket,) = self.settle(first, "1", "unavailable")
        retry, _, _ = self.start("2", retry_ticket)
        self.slots.return_value = 0
        self.assertEqual(self.settle(retry, "2", "capacity"), [])
        self.assertEqual(self.refill(), [])
        self.slots.return_value = 2
        (refill_ticket,) = self.refill()
        self.assertEqual(self.refill(), [])
        resumed, _, _ = self.start("3", refill_ticket, now=103)
        self.assertEqual(resumed["rule"], first["rule"])
        self.assertEqual(self.state["outcomes"], {resumed["rule"]: "retry"})

    def test_hourly_refill_replaces_expired_launch_but_not_an_active_claim(self):
        self.slots.return_value = 2
        active, _, (expired,) = self.start("1")
        (replacement,) = self.refill(now=100 + coordinator.RESERVATION_SECONDS)
        self.assertNotEqual(replacement, expired)
        self.assertEqual(set(self.state["workers"]), {active["ticket"], replacement})
        self.assertEqual(self.start("2", expired, now=101 + coordinator.RESERVATION_SECONDS), (None, None, []))

    def test_hourly_initializes_audit_only_and_defers_mode_change_until_worker_finishes(self):
        self.config["publish_audit_fixes"] = False
        (ticket,) = self.refill()
        first, _, _ = self.start("1", ticket)
        self.assertFalse(first["publish"])
        self.assertEqual(self.refill(), [])
        self.config["publish_audit_fixes"] = True
        self.assertEqual(self.refill(), [])
        self.slots.assert_not_called()
        self.assertEqual(self.settle(first, "1", "clean"), [])
        self.assertTrue(self.refill())
        self.assertTrue(self.state["publish"])

    def test_duplicate_and_expired_dispatches_never_claim_a_second_rule(self):
        _, _, tickets = self.start("1")
        claimed, _, _ = self.start("2", tickets[0])
        self.assertEqual(self.start("3", tickets[0]), (None, None, []))
        self.assertEqual(self.start("4", tickets[1], now=100 + coordinator.RESERVATION_SECONDS), (None, None, []))
        self.assertEqual(self.state["workers"][claimed["ticket"]]["rule"], claimed["rule"])

    def test_audit_only_keeps_one_worker_and_stops_at_first_finding(self):
        self.config["publish_audit_fixes"] = False
        first, _, tickets = self.start("1")
        self.assertEqual(tickets, [])
        self.assertEqual(self.start("2"), (None, None, []))
        (next_ticket,) = self.settle(first, "1", "clean")
        second, _, _ = self.start("3", next_ticket)
        self.assertEqual(self.settle(second, "3", "report"), [])
        self.assertEqual(self.state["outcomes"], {first["rule"]: "done", second["rule"]: "done"})
        third, _, _ = self.start("4")
        self.assertEqual(third["selection"]["first_line"], 3)
        self.slots.assert_not_called()

    def test_audit_only_failure_pauses_and_retries_the_unchecked_rule(self):
        self.config["publish_audit_fixes"] = False
        self.source = RULE["text"] + "\n"
        first, _, _ = self.start("1")
        self.assertEqual(self.settle(first, "1", "unavailable"), [])
        self.assertEqual(self.state["outcomes"], {first["rule"]: "retry"})
        (ticket,) = self.refill()
        resumed, _, _ = self.start("2", ticket)
        self.assertEqual(resumed["rule"], first["rule"])

    def test_latest_claim_picks_up_rule_edits_without_rechecking_unchanged_rules(self):
        self.source = "- First.\n- Peer.\n- Edit me.\n"
        first, _, (peer_ticket, edit_ticket) = self.start("1")
        peer, _, _ = self.start("2", peer_ticket)
        self.assertEqual(self.settle(first, "1", "clean"), [])
        base, _, tree, entries = self.snapshot.return_value
        self.snapshot.return_value = (base, "e" * 40, tree, entries)
        self.source = "- Peer.\n- Edited.\n- First.\n"
        edit, _, _ = self.start("3", edit_ticket)
        self.assertEqual(edit["selection"]["sha"], "e" * 40)
        self.assertEqual(edit["selection"]["rule"]["text"], "- Edited.")
        self.assertEqual(self.settle(peer, "2", "clean"), [])
        self.assertEqual(self.settle(edit, "3", "clean"), [])
        self.assertEqual(self.state["outcomes"], {plan["rule"]: "done" for plan in (first, peer, edit)})
        self.assertEqual(self.start("4"), (None, None, []))

    def test_hourly_audit_only_checks_new_and_edited_rules_until_manually_reset(self):
        self.config["publish_audit_fixes"] = False
        self.source = '---\napplyTo: "**/*.java"\n---\n- Keep.\n- Edit me.\n'
        keep, _, _ = self.start("1")
        (ticket,) = self.settle(keep, "1", "clean")
        original, _, _ = self.start("2", ticket)
        self.assertEqual(self.settle(original, "2", "report"), [])

        base, _, tree, entries = self.snapshot.return_value
        self.snapshot.return_value = (base, "e" * 40, tree, entries)
        self.source = self.source.replace("*.java", "*.kt")
        with patch.object(hosted, "write_state", wraps=self.write) as write:
            self.assertEqual(self.refill(), [])
            write.assert_not_called()
        self.source = '---\napplyTo: "**/*.kt"\n---\n- New.\n- Keep.\n- Edited.\n'
        (ticket,) = self.refill()
        added, _, _ = self.start("3", ticket)
        self.assertEqual(added["selection"]["rule"]["text"], "- New.")
        (ticket,) = self.settle(added, "3", "clean")
        edited, _, _ = self.start("4", ticket)
        self.assertEqual(edited["selection"]["rule"]["text"], "- Edited.")
        self.assertEqual(self.settle(edited, "4", "clean"), [])
        self.assertEqual(self.refill(), [])
        self.assertEqual(self.state["outcomes"], {plan["rule"]: "done" for plan in (keep, added, edited)})

        self.state = {}
        (ticket,) = self.refill()
        restarted, _, _ = self.start("5", ticket)
        self.assertEqual(restarted["rule"], added["rule"])


@patch.object(audit, "summary")
@patch.object(audit, "output")
class PublicationTest(unittest.TestCase):
    def publish(self, result, *, before_publish=lambda: None):
        with patch.object(hosted, "request_copilot_review") as review:
            self.review = review
            hosted.publish(REPO, result, before_publish=before_publish)

    @patch.object(audit, "api")
    def test_scan_resolves_closed_owned_pr_or_absence_but_holds_an_orphan(self, api, _output, _summary):
        branch = hosted.fix_branch(finding())
        publication = dict(base="main", branch=branch)
        sha = "c" * 40
        url = f"https://github.com/{REPO}/pull/1"
        pull = {
            "user": {"login": hosted.BOT}, "base": {"ref": "main"}, "state": "closed",
            "head": {"sha": sha, "repo": {"full_name": FORK}},
            "body": f"<!-- shared-workflows:instruction-audit {branch} {sha} -->", "html_url": url,
        }
        api.side_effect = [[pull], None, [], None, [], {"object": {"sha": sha}}]
        self.assertEqual(hosted.reconcile_publication(REPO, publication), url)
        self.assertIsNone(hosted.reconcile_publication(REPO, publication))
        with self.assertRaisesRegex(hosted.PublicationUnconfirmed, "Unconfirmed audit branch"):
            hosted.reconcile_publication(REPO, publication)
        self.assertIn(f"state=all&head={hosted.BOT}%3A", api.call_args_list[0].args[1])
        self.assertTrue(all(call.kwargs["token"] == "" and "method" not in call.kwargs
                            for call in api.call_args_list))

    @patch.object(audit, "api")
    def test_fork_publication_preserves_fix_sol_proposal_and_opus_decision(self, api, _output, _summary):
        result = finding()
        original, sol, final = "c" * 40, "d" * 40, "e" * 40
        fix_commit, sol_commit, final_commit = "1" * 40, "2" * 40, "3" * 40
        result["followup"] = dict(
            original_tree=original, reason="Keep only the rule change.",
            sol=dict(tree=sol, changes=[result["fix"][0] | {"content": "Other example.\n"}]),
            final=dict(tree=final, changes=[result["fix"][0] | {"path": RULE["path"]}]),
        )
        api.side_effect = [{"sha": sha} for sha in (original, fix_commit, sol, sol_commit, final, final_commit)]
        self.assertEqual(hosted.create_fix_commits(FORK, result), (final_commit, final_commit))
        self.assertTrue(all(call.args[0] == FORK for call in api.call_args_list))
        tree_calls = api.call_args_list[::2]
        self.assertTrue(all(call.kwargs["body"]["base_tree"] == result["tree"] for call in tree_calls))
        history = [call.kwargs["body"] for call in api.call_args_list[1::2]]
        self.assertEqual([(commit["parents"], commit["tree"]) for commit in history],
                         [([result["sha"]], original), ([fix_commit], sol), ([sol_commit], final)])
        api.reset_mock()
        api.side_effect = [{"sha": sol}]
        with self.assertRaisesRegex(ValueError, "does not match the validated fixer tree"):
            hosted.create_fix_commits(FORK, result)
        api.assert_called_once()

    @patch.object(audit, "api")
    def test_cap_counts_pilot_and_bot_fork_across_pages_before_any_write(self, api, _output, _summary):
        def pull(repo, ref):
            return {"head": {"repo": {"full_name": repo}, "ref": ref}}

        pilot = pull(REPO, audit.FIX_PREFIX + "pilot")
        bot = pull(FORK, audit.FIX_PREFIX + "bot")
        unrelated = pull("someone/opentelemetry-java-instrumentation", audit.FIX_PREFIX + "other")
        api.side_effect = [[pilot] + [unrelated] * 99, [bot]]
        with self.assertRaisesRegex(ValueError, "limit reached"):
            hosted.check_cap(REPO, 2)
        self.assertEqual(api.call_count, 2)
        self.assertTrue(all("method" not in call.kwargs for call in api.call_args_list))

    @patch.object(hosted, "ensure_fork", return_value=FORK)
    @patch.object(hosted, "settings", return_value={"publish_audit_fixes": True, "max_open_audit_prs": 5})
    @patch.object(audit, "pull_request_body", return_value="Fix the example.")
    @patch.object(hosted, "check_cap")
    @patch.object(hosted, "pulls", return_value=iter([]))
    @patch.object(audit, "api")
    def test_late_cap_failure_leaves_no_branch_and_retry_publishes_to_bot_fork(
        self, api, _pulls, cap, _body, _settings, _fork, output, _summary
    ):
        result = finding()
        events = []

        def respond(repo, path="", **kwargs):
            events.append(path)
            if not path:
                return {"visibility": "public", "archived": False, "disabled": False, "default_branch": "main"}
            if path.startswith("/git/ref/"):
                return None
            if path == "/git/trees":
                self.assertEqual(kwargs["body"]["base_tree"], result["tree"])
                return {"sha": "c" * 40}
            if path == "/git/commits":
                self.assertEqual(kwargs["body"]["parents"], [result["sha"]])
                return {"sha": "d" * 40}
            if path == "/pulls":
                self.assertEqual(repo, REPO)
                self.assertEqual(events[-4:], ["pending", "cap", "/git/refs", "/pulls"])
                self.assertEqual(kwargs["body"]["head"], f"{hosted.BOT}:{hosted.fix_branch(result)}")
                self.assertTrue(kwargs["body"]["draft"])
                self.assertIn("d" * 40, kwargs["body"]["body"])
                return {"draft": True, "html_url": "https://github.com/" + REPO + "/pull/1"}
            self.assertEqual(repo, FORK)
            return {}

        api.side_effect = respond
        cap.side_effect = [None, hosted.CapacityReached("Open audit PR limit reached")]
        with self.assertRaisesRegex(ValueError, "Open audit PR limit reached"):
            self.publish(result)
        self.assertIn("/git/commits", events)
        self.assertNotIn("/git/refs", events)
        self.assertNotIn("/pulls", events)
        output.assert_not_called()
        events.clear()
        cap.side_effect = lambda *_: events.append("cap")

        def fail_pending_write():
            raise OSError("Could not save pending publication")

        with self.assertRaisesRegex(OSError, "Could not save pending publication"):
            self.publish(result, before_publish=fail_pending_write)
        self.assertNotIn("/git/refs", events)
        self.assertNotIn("/pulls", events)
        output.assert_not_called()
        self.publish(result, before_publish=lambda: events.append("pending"))
        for call in api.call_args_list:
            if call.kwargs.get("method") == "POST" and call.args[1].startswith("/git/"):
                self.assertEqual(call.args[0], FORK)
        output.assert_called_once_with("handled", "true")
        self.review.assert_called_once_with(REPO, "https://github.com/" + REPO + "/pull/1", "d" * 40)

    @patch.object(hosted, "ensure_fork", return_value=FORK)
    @patch.object(hosted, "settings", return_value={"publish_audit_fixes": True, "max_open_audit_prs": 5})
    @patch.object(audit, "pull_request_body", return_value="Fix the example.")
    @patch.object(hosted, "check_cap")
    @patch.object(hosted, "pulls")
    @patch.object(audit, "api")
    def test_retry_recovers_published_pr_without_duplication_but_rejects_manual_edits(
        self, api, pulls, cap, _body, _settings, _fork, output, _summary
    ):
        result = finding()
        branch = hosted.fix_branch(result)
        pull = {
            "user": {"login": hosted.BOT}, "base": {"ref": "main"},
            "head": {"sha": "c" * 40, "repo": {"full_name": FORK}},
            "body": f"<!-- shared-workflows:instruction-audit {branch} {'c' * 40} -->",
            "html_url": "https://github.com/" + REPO + "/pull/1",
        }
        pulls.side_effect = lambda *args, **kwargs: iter([pull])
        api.return_value = {"object": {"sha": "c" * 40}}
        self.publish(result)
        output.assert_called_once_with("handled", "true")
        cap.assert_not_called()
        api.return_value = {"object": {"sha": "d" * 40}}
        with self.assertRaisesRegex(ValueError, "unmanaged or changed"):
            self.publish(result)
        pull["head"]["sha"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "unmanaged or changed"):
            self.publish(result)

    @patch.object(hosted, "ensure_fork", return_value=FORK)
    @patch.object(hosted, "settings", return_value={"publish_audit_fixes": True, "max_open_audit_prs": 5})
    @patch.object(audit, "pull_request_body", return_value="Fix the example.")
    @patch.object(hosted, "check_cap")
    @patch.object(hosted, "pulls")
    @patch.object(audit, "api")
    def test_identical_rules_at_distinct_lines_publish_separately_and_retries_reuse_each_pr(
        self, api, pulls, cap, _body, _settings, _fork, output, _summary
    ):
        first = finding()
        second = finding() | {
            "first_line": 8, "last_line": 8,
            "fix": [{"path": "internal/README.md", "mode": "100644", "type": "blob",
                     "content": "Updated internal example.\n"}],
        }
        first_branch = hosted.fix_branch(first)
        first_pull = {
            "user": {"login": hosted.BOT}, "base": {"ref": "main"},
            "head": {"sha": "c" * 40, "repo": {"full_name": FORK}},
            "body": f"<!-- shared-workflows:instruction-audit {first_branch} {'c' * 40} -->",
            "html_url": f"https://github.com/{REPO}/pull/1",
        }
        published = {f"{hosted.BOT}:{first_branch}": first_pull}
        pulls.side_effect = lambda _repo, **params: iter(
            [published[params["head"]]] if params["head"] in published else []
        )
        api.return_value = {"object": {"sha": "c" * 40}}
        self.publish(first)
        cap.assert_not_called()
        api.reset_mock()
        api.side_effect = [
            {"visibility": "public", "archived": False, "disabled": False, "default_branch": "main"},
            None, {"sha": "e" * 40}, {"sha": "d" * 40}, {},
            {"draft": True, "html_url": f"https://github.com/{REPO}/pull/2"},
        ]
        self.publish(second)
        second_head = api.call_args.kwargs["body"]["head"]
        self.assertNotEqual(second_head, f"{hosted.BOT}:{first_branch}")
        self.assertEqual(api.call_args_list[2].kwargs["body"]["tree"], second["fix"])
        published[second_head] = {
            "user": {"login": hosted.BOT}, "base": {"ref": "main"},
            "head": {"sha": "d" * 40, "repo": {"full_name": FORK}},
            "body": api.call_args.kwargs["body"]["body"],
            "html_url": f"https://github.com/{REPO}/pull/2",
        }
        api.reset_mock(side_effect=True)
        cap.reset_mock()
        output.reset_mock()
        for result, sha in ((first, "c" * 40), (second, "d" * 40)):
            api.return_value = {"object": {"sha": sha}}
            self.publish(json.loads(json.dumps(result)))
        self.assertTrue(all("method" not in call.kwargs for call in api.call_args_list))
        cap.assert_not_called()
        self.assertEqual(output.call_args_list, [
            unittest.mock.call("handled", "true"), unittest.mock.call("handled", "true"),
        ])

    @patch.object(hosted, "settings", return_value={"publish_audit_fixes": False, "max_open_audit_prs": 5})
    @patch.object(hosted, "ensure_fork")
    def test_disabled_publication_never_uses_bot_fork(self, fork, _settings, output, _summary):
        with self.assertRaisesRegex(ValueError, "authorized"):
            self.publish(finding())
        fork.assert_not_called()
        output.assert_not_called()

    @patch.dict(os.environ, {"GITHUB_RUN_ID": "42", "AUDIT_ORCHESTRATOR": hosted.CENTRAL})
    def test_pr_links_to_central_run_and_target_rule(self, _output, _summary):
        body = audit.pull_request_body(finding())
        self.assertIn("https://github.com/open-telemetry/shared-workflows/actions/runs/42", body)
        self.assertIn(f"https://github.com/{REPO}/blob/{'a' * 40}/.github/copilot-instructions.md", body)


if __name__ == "__main__":
    unittest.main()
