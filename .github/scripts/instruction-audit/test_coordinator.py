import os
import unittest
from copy import deepcopy
from unittest.mock import patch

import audit
import batch
import coordinator


REPO = "open-telemetry/opentelemetry-java-instrumentation"
ROOT = ".github/copilot-instructions.md"
NOW = 10_000
WORKFLOW_SHA = "1" * 40
CLEAN = {"status": "accepted", "result": {"status": "clean"}}
FAILED = {"status": "failed", "result": None}
FIX = {"status": "accepted", "result": {
    "status": "finding", "fix": [{"content": "fix"}],
    "followup": dict(changes=[], explanation=None, decisions={"suggestions": "agreement"},
                     drop_fix=False, tree="d" * 40),
}}


class CoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.saved = {"version": 1, "pass": "a" * 40, "anchor": None, "rules": {}}
        self.write_count = 0
        self.head = "b" * 40
        self.completed_runs = set()
        self.previous_revision_runs = set()
        self.open_prs = 4
        self.document = "".join(f"- Rule {n}.\n" for n in range(1, 13))
        self.published = []
        self.mock(audit, "read_state", side_effect=lambda _: (self.head, "c" * 40, deepcopy(self.saved)))
        self.mock(audit, "write_state", side_effect=self.write_state)
        self.mock(audit, "pr_slots", side_effect=lambda _: audit.JAVA_PILOT_OPEN_AUDIT_PR_LIMIT - self.open_prs)
        self.mock(audit, "snapshot", return_value=("main", "d" * 40, "e" * 40, {ROOT: ("100644", "f" * 40)}))
        self.mock(audit, "read_blob", side_effect=lambda *_: self.document)
        self.mock(audit, "api", side_effect=lambda _, url: self.run_details(url.split("/")[-1]))
        self.mock(batch, "publish_once", side_effect=self.publish)
        self.summary = self.mock(audit, "summary")

    def mock(self, module, name, **kwargs):
        mock = patch.object(module, name, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def run_details(self, run):
        return {
            "status": "completed" if run in self.completed_runs else "in_progress",
            "referenced_workflows": [{
                "path": "open-telemetry/shared-workflows/.github/workflows/instruction-audit.yml@refs/heads/pilot",
                "sha": "2" * 40 if run in self.previous_revision_runs else WORKFLOW_SHA,
            }],
        }

    def write_state(self, repo, head, _blob, saved):
        self.assertEqual((repo, head), (REPO, self.head))
        if saved is not None:
            audit.validate_workers(saved)
        self.saved = deepcopy(saved)
        self.write_count += 1
        self.head = f"{self.write_count:040x}"
        return self.head

    def publish(self, _result, branch):
        if self.open_prs >= audit.JAVA_PILOT_OPEN_AUDIT_PR_LIMIT:
            raise audit.CapacityReached()
        self.open_prs += 1
        self.published.append(branch)

    def start(self, run, ticket=None, *, publish=True, now=NOW):
        continuation = f"worker:{ticket}" if ticket else ""
        plan, prompts, launch = coordinator.start(
            REPO, "snapshot", publish=publish, continuation=continuation, run=str(run), now=now,
            workflow_sha=WORKFLOW_SHA,
        )
        self.assertEqual(len(plan["work"]), len(prompts))
        return plan, launch

    def settle(self, run, plan, outcome, *, now=NOW):
        return coordinator.settle(REPO, ticket=plan["ticket"], run=str(run), plan=plan, outcome=outcome, now=now,
                                  workflow_sha=WORKFLOW_SHA)

    def refill(self, *, publish=True, now=NOW):
        plan, prompts, launch = coordinator.start(
            REPO, "snapshot", publish=publish, continuation="refill", run="100", now=now,
            workflow_sha=WORKFLOW_SHA,
        )
        self.assertFalse(plan["work"])
        self.assertFalse(prompts)
        return launch

    def test_fast_worker_publishes_and_refills_while_nine_other_rules_are_still_running(self):
        seed, launch = self.start(1)
        self.assertEqual(len(launch), 9)
        workers = [self.start(n, ticket)[0] for n, ticket in enumerate(launch, 2)]
        original_keys = {p["work"][0]["key"] for p in (seed, *workers)}
        self.assertEqual(len(original_keys), 10)
        self.assertFalse(self.start(11)[0]["work"])
        self.assertFalse(self.start(12, launch[0])[0]["work"])

        replacement = self.settle(10, workers[-1], FIX)
        self.assertEqual(self.published, [f"{audit.FIX_PREFIX}{'a' * 40}-{workers[-1]['work'][0]['key']}"])
        self.assertEqual(len(replacement), 1)
        self.assertEqual({w["run"] for w in self.saved["workers"].values()},
                         {*(str(n) for n in range(1, 10)), None})
        plan, launch = self.start(13, replacement[0])
        self.assertFalse(launch)
        self.assertNotIn(plan["work"][0]["key"], original_keys)

    def test_pool_expands_only_after_older_claims_and_unclaimed_launches_clear(self):
        self.open_prs = 18
        _, launch = self.start(1)
        self.assertEqual(len(launch), 1)
        self.previous_revision_runs.add("1")
        self.open_prs = 4
        _, fill = self.start(2, launch[0])
        self.assertEqual(len(fill), 6)
        self.assertEqual(len(self.saved["workers"]), 8)

        self.completed_runs.add("1")
        _, replacement = self.start(3, fill[0])
        self.assertEqual(len(replacement), 1)
        self.assertEqual(len(self.saved["workers"]), 8)
        for run, ticket in enumerate(fill[1:], 4):
            self.assertFalse(self.start(run, ticket)[1])
        _, expansion = self.start(9, replacement[0])
        self.assertEqual(len(expansion), 2)
        self.assertEqual(len(self.saved["workers"]), 10)

    def test_refill_adds_only_missing_workers_without_waiting_for_the_active_one(self):
        self.open_prs = 19
        first, _ = self.start(1)
        self.open_prs = 7
        launch = self.refill()
        self.assertEqual(len(launch), 9)
        self.assertEqual(set(self.saved["workers"]), {first["ticket"], *launch})
        self.assertEqual(self.saved["workers"][first["ticket"]]["run"], "1")
        self.assertEqual(self.saved["pass"], "a" * 40)
        writes = self.write_count
        self.assertFalse(self.refill())
        self.assertEqual(self.write_count, writes)

    def test_refill_revives_an_empty_pool_once_pr_slots_reopen(self):
        self.open_prs = 19
        first, _ = self.start(1)
        self.assertFalse(self.settle(1, first, FIX))
        self.assertFalse(self.saved["workers"])
        self.assertFalse(self.refill())
        self.open_prs = 17
        self.assertEqual(len(self.refill()), 3)
        self.assertEqual(self.saved["rules"], {first["work"][0]["key"]: "done"})
        self.assertEqual(len(self.published), 1)

    def test_refill_leaves_missing_legacy_paused_and_report_only_passes_alone(self):
        legacy = self.saved
        current = legacy | dict(version=2, paused=False, publish=True, workers={})
        for saved in (None, legacy, current | {"paused": True}, current | {"publish": False}):
            with self.subTest(saved=saved):
                self.saved = saved
                self.assertFalse(self.refill())
                self.assertEqual(self.saved, saved)
        self.saved = current
        self.assertFalse(self.refill(publish=False))
        self.assertEqual(self.write_count, 0)
        audit.pr_slots.assert_not_called()
        audit.snapshot.assert_not_called()

    def test_refill_recovers_completed_workers_and_expired_reservations(self):
        first, old = self.start(1)
        self.completed_runs.add("1")
        launch = self.refill(now=NOW + coordinator.RESERVATION_SECONDS)
        self.assertEqual(len(launch), 10)
        self.assertEqual(set(self.saved["workers"]), set(launch))
        self.assertNotIn(first["ticket"], launch)
        self.assertTrue(set(old).isdisjoint(launch))

    def test_refill_finishes_an_exhausted_pass_without_dispatching_workers(self):
        self.document = "- One rule.\n"
        self.open_prs = 19
        first, _ = self.start(1)
        self.assertFalse(self.settle(1, first, FIX))
        self.open_prs = 19
        self.assertFalse(self.refill())
        self.assertIsNone(self.saved)
        self.assertIn("Pass complete.", self.summary.call_args.args[0])

    def test_only_one_worker_runs_at_nineteen_and_the_twentieth_pr_stops_replacement(self):
        self.open_prs = 19
        first, launch = self.start(1)
        self.assertFalse(launch)
        replacement = self.settle(1, first, CLEAN)
        self.assertEqual(len(replacement), 1)
        second, launch = self.start(2, replacement[0])
        self.assertFalse(launch)
        self.assertFalse(self.settle(2, second, FIX))
        self.assertEqual(self.open_prs, 20)
        self.assertFalse(self.saved["workers"])
        self.assertFalse(self.start(3)[0]["work"])
        self.assertEqual(list(self.saved["rules"].values()), ["done", "done"])

    def test_external_pr_can_use_the_last_slot_without_losing_the_pending_rule(self):
        self.open_prs = 19
        first, _ = self.start(1)
        key = first["work"][0]["key"]
        self.open_prs = 20
        self.assertFalse(self.settle(1, first, FIX))
        self.assertNotIn(key, self.saved["rules"])
        self.assertFalse(self.published)
        self.open_prs = 19
        self.assertEqual(self.start(2)[0]["work"][0]["key"], key)

    def test_unavailable_worker_releases_its_claim_without_pausing_other_workers(self):
        first, launch = self.start(1)
        second, _ = self.start(2, launch[0])
        replacement, = self.settle(1, first, {"status": "unavailable", "result": None})
        third, _ = self.start(3, replacement)
        self.assertNotEqual(third["work"], first["work"])
        self.settle(2, second, FIX)
        self.assertFalse(self.saved["paused"])
        self.assertEqual(self.saved["rules"], {first["work"][0]["key"]: "retry", second["work"][0]["key"]: "done"})
        self.assertEqual(len(self.published), 1)

    def test_missing_result_can_retry_in_a_fresh_run_and_use_up_the_same_budget(self):
        self.document = "- One rule.\n"
        first, _ = self.start(1)
        key = first["work"][0]["key"]
        ticket, = coordinator.settle(REPO, ticket=first["ticket"], run="1", now=NOW, workflow_sha=WORKFLOW_SHA)
        self.assertEqual(self.saved["rules"], {key: "retry"})
        second, _ = self.start(2, ticket)
        self.assertEqual(second["work"], first["work"])
        ticket, = self.settle(2, second, FAILED)
        self.assertEqual(self.saved["rules"], {key: "unresolved"})
        self.assertFalse(self.saved["paused"])
        self.assertFalse(self.start(3, ticket)[0]["work"])
        self.assertIsNone(self.saved)

    def test_one_failed_attempt_retries_then_pass_completes_without_restarting(self):
        self.document = "- One rule.\n"
        first, launch = self.start(1)
        self.assertFalse(launch)
        ticket, = self.settle(1, first, FAILED)
        second, launch = self.start(2, ticket)
        self.assertFalse(launch)
        self.assertEqual(second["work"], first["work"])
        ticket, = self.settle(2, second, FAILED)
        self.assertEqual(list(self.saved["rules"].values()), ["unresolved"])
        self.assertFalse(self.start(3, ticket)[0]["work"])
        self.assertIsNone(self.saved)
        self.assertIn("Unresolved rules set aside: 1", self.summary.call_args.args[0])
        self.assertFalse(self.start(4, ticket)[0]["work"])
        self.assertIsNone(self.saved)

    def test_discarded_fix_finishes_the_rule_without_publishing(self):
        first, _ = self.start(1)
        self.settle(1, first, {"status": "discarded", "result": None})
        self.assertEqual(self.saved["rules"], {first["work"][0]["key"]: "done"})
        self.assertFalse(self.published)

    def test_canceled_worker_is_recoverable_without_reusing_old_reservations(self):
        first, launch = self.start(1)
        self.completed_runs.add("1")
        resumed, new_launch = self.start(2)
        self.assertEqual(resumed["work"], first["work"])
        self.assertEqual(len(new_launch), 9)
        self.assertFalse(self.start(3, launch[0])[0]["work"])
        with self.assertRaisesRegex(ValueError, "no longer owns"):
            self.settle(1, first, FIX)
        self.assertFalse(self.published)

    def test_only_current_legacy_continuation_can_migrate_the_state(self):
        options = dict(publish=True, run="1", now=NOW, workflow_sha=WORKFLOW_SHA)
        with self.assertRaisesRegex(ValueError, "state changed"):
            coordinator.start(REPO, "snapshot", continuation=f"batch:{'a' * 40}", **options)
        plan, _, launch = coordinator.start(REPO, "snapshot", continuation=f"batch:{self.head}", **options)
        self.assertEqual(len(plan["work"]), 1)
        self.assertEqual(len(launch), 9)
        self.assertEqual(self.saved["version"], 2)

    def test_report_only_stops_at_finding_without_creating_a_pr(self):
        first, launch = self.start(1, publish=False)
        self.assertFalse(launch)
        ticket, = self.settle(1, first, CLEAN)
        finding, launch = self.start(2, ticket, publish=False)
        self.assertFalse(launch)
        self.assertFalse(self.settle(2, finding, FIX))
        self.assertTrue(self.saved["paused"])
        self.assertEqual(self.saved["rules"], {first["work"][0]["key"]: "done"})
        self.assertFalse(self.published)
        audit.pr_slots.assert_not_called()

    @patch.dict(os.environ, {"GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/instruction-audit.yml@refs/heads/pilot",
                             "GITHUB_REF_NAME": "pilot"})
    def test_dispatch_does_not_retry_an_ambiguous_request(self):
        self.open_prs = 17
        first, launch = self.start(1)
        audit.api.side_effect = [audit.GitHubAPIError("Dispatch not confirmed"),
                                 {"workflow_run_id": 42, "run_url": "", "html_url": ""}, None]
        with self.assertRaisesRegex(ValueError, "could not be confirmed"):
            coordinator.dispatch(REPO, launch, True)
        self.assertEqual([call.kwargs["body"] for call in audit.api.call_args_list], [
            {"ref": "pilot", "inputs": {"publish": "true", "continuation": f"worker:{ticket}"},
             "return_run_details": True}
            for ticket in launch
        ])
        self.summary.assert_any_call(f"Dispatched continuation: https://github.com/{REPO}/actions/runs/42")
        self.assertEqual(set(self.saved["workers"]), {first["ticket"], *launch})
