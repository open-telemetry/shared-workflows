from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import author_nudge
from dashboard import select_backfill_prs, update_backfill_progress
from dashboard_test_support import dashboard_state, stored_dashboard_result
import state
import state_branch
from test_state_branch import run_git


@contextmanager
def working_directory(directory: Path) -> Iterator[None]:
    previous = Path.cwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(previous)


class DataSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.remote = self.root / "remote.git"
        self.worker = self.root / "worker"
        self.worker.mkdir()
        run_git(self.root, "init", "--bare", str(self.remote))
        run_git(self.worker, "init", "-b", "data")
        run_git(self.worker, "config", "user.email", "test@example.com")
        run_git(self.worker, "config", "user.name", "Test")
        run_git(self.worker, "remote", "add", "origin", str(self.remote))
        (self.worker / "jobs.json").write_text('{"jobs":[1]}\n', encoding="utf-8")
        (self.worker / "ledger.json").write_text('{"sent":[1]}\n', encoding="utf-8")
        run_git(self.worker, "add", ".")
        run_git(self.worker, "commit", "-m", "Initial data")
        run_git(self.worker, "push", "-u", "origin", "data")
        self.legacy = run_git(self.worker, "rev-parse", "HEAD").stdout.strip()
        run_git(self.worker, "switch", "--detach")
        self.environment = patch.dict(
            os.environ, {"GITHUB_TOKEN": ""},
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop("DATA_BRANCH_SNAPSHOTS", None)

    def remote_git(self, *args: str) -> str:
        return run_git(self.root, f"--git-dir={self.remote}", *args).stdout

    def snapshot(self, directory: Path, expected_sha: str) -> str:
        run_git(directory, "add", "--all")
        self.assertTrue(state_branch.commit_staged_state(directory, "Update data", expected_sha))
        return run_git(directory, "rev-parse", "HEAD").stdout.strip()

    def test_compacts_unchanged_legacy_tree_and_preserves_all_files(self) -> None:
        before = run_git(self.worker, "rev-parse", "HEAD^{tree}").stdout
        snapshot = self.snapshot(self.worker, self.legacy)
        self.assertEqual(before, run_git(self.worker, "rev-parse", "HEAD^{tree}").stdout)
        self.assertEqual("1\n", run_git(self.worker, "rev-list", "--count", "HEAD").stdout)
        self.assertEqual(1, state_branch.snapshot_generation(snapshot, self.worker))
        self.assertTrue(state_branch.push_state(self.worker, "data", self.legacy))
        clone = self.root / "fresh-clone"
        run_git(self.root, "clone", "--no-local", "--branch", "data", str(self.remote), str(clone))
        self.assertEqual("1\n", run_git(clone, "rev-list", "--count", "HEAD").stdout)
        legacy_object = subprocess.run(
            ["git", "cat-file", "-e", self.legacy], cwd=clone,
            check=False, capture_output=True, text=True,
            creationflags=state_branch.SUBPROCESS_FLAGS,
        )
        self.assertNotEqual(0, legacy_object.returncode)
        self.assertEqual('{"jobs":[1]}\n', (clone / "jobs.json").read_text(encoding="utf-8"))
        self.assertEqual('{"sent":[1]}\n', (clone / "ledger.json").read_text(encoding="utf-8"))
        self.assertFalse(state_branch.commit_staged_state(self.worker, "No changes", snapshot))
        self.assertEqual(snapshot, run_git(self.worker, "rev-parse", "HEAD").stdout.strip())

    def test_repeated_updates_keep_one_commit_and_increment_generation(self) -> None:
        expected = self.legacy
        for generation in range(1, 4):
            (self.worker / "jobs.json").write_text(f'{{"jobs":[1,{generation}]}}\n', encoding="utf-8")
            snapshot = self.snapshot(self.worker, expected)
            self.assertTrue(state_branch.push_state(self.worker, "data", expected))
            self.assertEqual("1\n", self.remote_git("rev-list", "--count", "data"))
            self.assertEqual(generation, state_branch.snapshot_generation(snapshot, self.worker))
            self.assertEqual('{"sent":[1]}\n', (self.worker / "ledger.json").read_text(encoding="utf-8"))
            expected = snapshot

    def test_explicit_lease_rejects_stale_writer_even_after_background_fetch(self) -> None:
        other = self.root / "other"
        run_git(self.root, "clone", "--branch", "data", str(self.remote), str(other))
        run_git(other, "config", "user.email", "test@example.com")
        run_git(other, "config", "user.name", "Test")
        (self.worker / "jobs.json").write_text('{"jobs":[1,2]}\n', encoding="utf-8")
        accepted = self.snapshot(self.worker, self.legacy)
        self.assertTrue(state_branch.push_state(self.worker, "data", self.legacy))
        (other / "ledger.json").write_text('{"sent":[1,2]}\n', encoding="utf-8")
        self.snapshot(other, self.legacy)
        run_git(other, "fetch", "origin")
        self.assertFalse(state_branch.push_state(other, "data", self.legacy))
        self.assertEqual(accepted, self.remote_git("rev-parse", "data").strip())

    def test_dashboard_retry_reapplies_update_to_winning_snapshot(self) -> None:
        worktree = self.root / "dashboard"
        real_push = state_branch.push_state
        attempts = 0

        def competing_push(directory: Path, branch: str, expected: str) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                (self.worker / "ledger.json").write_text('{"sent":[1,2]}\n', encoding="utf-8")
                self.snapshot(self.worker, self.legacy)
                self.assertTrue(real_push(self.worker, branch, self.legacy))
            return real_push(directory, branch, expected)

        def update() -> int:
            (worktree / "jobs.json").write_text('{"jobs":[1,2]}\n', encoding="utf-8")
            return 0

        with (
            working_directory(self.worker),
            patch.object(state_branch, "push_state", side_effect=competing_push),
            patch.object(state_branch.time, "sleep"),
        ):
            status = state_branch.push_state_changes(
                worktree, "Update state", update, state_branch="data",
            )
        self.assertEqual(0, status)
        self.assertEqual(2, attempts)
        self.assertEqual('{"sent":[1,2]}\n', (worktree / "ledger.json").read_text(encoding="utf-8"))
        self.assertEqual('{"jobs":[1,2]}\n', (worktree / "jobs.json").read_text(encoding="utf-8"))
        self.assertEqual("1\n", self.remote_git("rev-list", "--count", "data"))
        self.assertEqual(2, state_branch.snapshot_generation("HEAD", worktree))

    def test_old_calculation_retry_preserves_quota_pending_checkpoint(self) -> None:
        worktree = self.root / "dashboard"
        real_push = state_branch.push_state
        attempts = 0
        updates = 0
        pending = {
            "version": 4,
            "cursor": {"last_pr_number": 3},
            "failed_pr_numbers": [2],
            "quota_pending_pr_numbers": [4],
        }

        def competing_push(directory: Path, branch: str, expected: str) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                with patch.object(state, "_state_dir", self.worker):
                    state.save_backfill_state(pending)
                self.snapshot(self.worker, self.legacy)
                self.assertTrue(real_push(self.worker, branch, self.legacy))
            return real_push(directory, branch, expected)

        def old_calculation_update() -> int:
            nonlocal updates
            updates += 1
            path = worktree / state.BACKFILL_STATE_FILE
            old_state = state.load_state_file(path, 3) or {"version": 3, "cursor": {}}
            old_state["cursor"] = {"last_pr_number": 1}
            state.save_state_file(path, old_state, 3)
            return 0

        with (
            working_directory(self.worker),
            patch.object(state_branch, "push_state", side_effect=competing_push),
            patch.object(state_branch.time, "sleep"),
        ):
            self.assertEqual(0, state_branch.push_state_changes(
                worktree, "Old calculation", old_calculation_update, state_branch="data",
            ))
        self.assertEqual(2, updates)
        self.assertEqual(2, attempts)
        self.assertEqual(3, json.loads((worktree / state.BACKFILL_STATE_FILE).read_text())["version"])
        with patch.object(state, "_state_dir", worktree):
            recovered = state.load_backfill_state()
            self.assertEqual(pending, recovered)
            selected = select_backfill_prs(
                [{"number": number} for number in (1, 2, 3, 4)],
                dashboard_state(), recovered, 4,
            )
            self.assertEqual([4], [pr["number"] for pr in selected.selected_prs])

        def resume_update() -> int:
            update_backfill_progress(4, failed=False, eligible_numbers={1, 2, 3, 4})
            return 0

        with working_directory(self.worker), patch.object(state, "_state_dir", worktree):
            self.assertEqual(0, state_branch.push_state_changes(
                worktree, "Resume calculation", resume_update, state_branch="data",
            ))
            self.assertFalse((worktree / state.BACKFILL_PENDING_STATE_FILE).exists())
            self.assertEqual(
                {"version": 4, "cursor": {"last_pr_number": 4}, "failed_pr_numbers": [2]},
                state.load_backfill_state(),
            )
        self.assertEqual('{"jobs":[1]}\n', (worktree / "jobs.json").read_text())
        self.assertEqual('{"sent":[1]}\n', (worktree / "ledger.json").read_text())

    def test_dashboard_retry_is_a_noop_when_winning_snapshot_has_same_update(self) -> None:
        worktree = self.root / "dashboard"
        real_push = state_branch.push_state
        accepted = ""

        def competing_push(directory: Path, branch: str, expected: str) -> bool:
            nonlocal accepted
            (self.worker / "jobs.json").write_text('{"jobs":[1,2]}\n', encoding="utf-8")
            accepted = self.snapshot(self.worker, self.legacy)
            self.assertTrue(real_push(self.worker, branch, self.legacy))
            return real_push(directory, branch, expected)

        def update() -> int:
            (worktree / "jobs.json").write_text('{"jobs":[1,2]}\n', encoding="utf-8")
            return 0

        with (
            working_directory(self.worker),
            patch.object(state_branch, "push_state", side_effect=competing_push) as push,
            patch.object(state_branch.time, "sleep"),
        ):
            self.assertEqual(
                0, state_branch.push_state_changes(
                    worktree, "Update state", update, state_branch="data",
                ),
            )
        push.assert_called_once_with(worktree, "data", self.legacy)
        self.assertEqual(accepted, self.remote_git("rev-parse", "data").strip())
        self.assertEqual(accepted, run_git(worktree, "rev-parse", "HEAD").stdout.strip())
        self.assertEqual(1, state_branch.snapshot_generation("HEAD", worktree))

    def test_retirement_survives_reminder_failure_rejected_push_and_reload(self) -> None:
        worktree = self.root / "dashboard"
        accepted = self.root / "accepted"
        accepted.mkdir()
        accepted_state = {
            "version": state.AUTHOR_NUDGE_STATE_VERSION,
            "prs": {"1": {
                "waiting_since": "2026-07-10T00:00:00+00:00",
                "nudged_at": "",
                "episode_id": "new-episode",
                "pending_at": "2026-07-17T00:00:00+00:00",
                "head_sha": "current-head",
                "routing_input_fingerprint": "current-fingerprint",
                "completions": [
                    {
                        "episode_id": "old-episode",
                        "completed_at": "2026-07-17T00:00:00+00:00",
                    },
                    {
                        "episode_id": "legacy-nudge:2026-07-10T00:00:00+00:00",
                        "completed_at": "2026-07-17T00:00:00+00:00",
                    },
                ],
            }},
        }
        (accepted / "author-nudge-state.json").write_text(
            json.dumps(accepted_state), encoding="utf-8",
        )
        retry_snapshot = self.root / "retry" / "author-nudge-state.json"
        real_push = state_branch.push_state
        attempts = 0

        def competing_push(directory: Path, branch: str, expected: str) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                (self.worker / "author-nudge-state.json").write_text(json.dumps({
                    "version": state.AUTHOR_NUDGE_STATE_VERSION,
                    "prs": {"1": {"delivered_completion_ids": ["other-episode"]}},
                }), encoding="utf-8")
                self.snapshot(self.worker, self.legacy)
                self.assertTrue(real_push(self.worker, branch, self.legacy))
            return real_push(directory, branch, expected)

        def update() -> int:
            self.assertEqual(
                (["PR #1: legacy lookup failed"] if attempts == 0 else [])
                + ["PR #1: new reminder unavailable"],
                author_nudge.deliver_prepared_author_nudges(
                    "open-telemetry/example",
                    datetime(2026, 7, 17, tzinfo=timezone.utc),
                    retry_snapshot_path=retry_snapshot,
                ),
            )
            return 0

        with (
            working_directory(self.worker),
            patch.object(state, "_state_dir", worktree),
            patch.object(state, "_accepted_state_dir", accepted),
            patch.object(state, "_using_delivery_state", True),
            patch.object(
                author_nudge, "load_dashboard_state_cache",
                return_value=dashboard_state(stored_dashboard_result(route="author")),
            ),
            patch.object(
                author_nudge, "recover_legacy_nudge_episode_id",
                side_effect=[RuntimeError("legacy lookup failed"), "old-episode"],
            ) as recover,
            patch.object(
                author_nudge, "ensure_nudge_completed",
                side_effect=author_nudge.GhReadOnlyConversationError("archived"),
            ) as complete,
            patch.object(
                author_nudge, "fetch_routing_snapshot",
                side_effect=RuntimeError("new reminder unavailable"),
            ),
            patch.object(state_branch, "push_state", side_effect=competing_push),
            patch.object(state_branch.time, "sleep"),
        ):
            status = state_branch.push_state_changes(
                worktree, "Retire author reminder cleanup", update,
                state_branch="data",
                retry_snapshots=[(worktree / "author-nudge-state.json", retry_snapshot)],
            )
            self.assertEqual(
                ["PR #1: new reminder unavailable"],
                author_nudge.deliver_prepared_author_nudges(
                    "open-telemetry/example", datetime(2026, 7, 17, tzinfo=timezone.utc),
                ),
            )

        self.assertEqual(0, status)
        self.assertEqual(2, attempts)
        complete.assert_called_once()
        self.assertEqual(2, recover.call_count)
        receipts = json.loads(
            (worktree / "author-nudge-state.json").read_text(encoding="utf-8")
        )["prs"]["1"]
        self.assertCountEqual(
            ["other-episode", "legacy-nudge:2026-07-10T00:00:00+00:00", "old-episode"],
            receipts["delivered_completion_ids"],
        )
        self.assertNotIn("completions", receipts)
        self.assertEqual("2026-07-17T00:00:00+00:00", receipts["pending_at"])
        self.assertEqual(
            receipts,
            json.loads(self.remote_git("show", "data:author-nudge-state.json"))["prs"]["1"],
        )

    def test_fetch_ignores_stale_snapshots_and_legacy_heads(self) -> None:
        first = self.snapshot(self.worker, self.legacy)
        self.assertTrue(state_branch.push_state(self.worker, "data", self.legacy))
        (self.worker / "jobs.json").write_text('{"jobs":[1,2]}\n', encoding="utf-8")
        second = self.snapshot(self.worker, first)
        self.assertTrue(state_branch.push_state(self.worker, "data", first))
        with working_directory(self.worker):
            state_branch.update_snapshot_ref("data", first)
            state_branch.update_snapshot_ref("data", self.legacy)
            self.assertEqual(second, state_branch.ref_oid(state_branch.remote_ref("data")))
            self.assertTrue(state_branch.fetch_state_branch("data", required=True))
        self.assertEqual("", run_git(self.worker, "for-each-ref", "--format=%(refname)", "refs/pull-request-dashboard-fetch").stdout)

    def test_fetch_preserves_newer_local_snapshot_when_remote_is_stale(self) -> None:
        first = self.snapshot(self.worker, self.legacy)
        self.assertTrue(state_branch.push_state(self.worker, "data", self.legacy))
        (self.worker / "jobs.json").write_text('{"jobs":[1,2]}\n', encoding="utf-8")
        second = self.snapshot(self.worker, first)
        run_git(self.worker, "update-ref", state_branch.remote_ref("data"), second)

        with working_directory(self.worker):
            self.assertTrue(state_branch.fetch_state_branch("data", required=True))

        self.assertEqual(second, run_git(self.worker, "rev-parse", state_branch.remote_ref("data")).stdout.strip())

    def test_fetch_replaces_legacy_ref_with_snapshot_and_accepts_newer_generation(self) -> None:
        first = self.snapshot(self.worker, self.legacy)
        (self.worker / "jobs.json").write_text('{"jobs":[1,2]}\n', encoding="utf-8")
        second = self.snapshot(self.worker, first)
        with working_directory(self.worker):
            state_branch.update_snapshot_ref("data", first)
            self.assertEqual(first, state_branch.ref_oid(state_branch.remote_ref("data")))
            state_branch.update_snapshot_ref("data", second)
            self.assertEqual(second, state_branch.ref_oid(state_branch.remote_ref("data")))

    def test_legacy_fetch_ordering_still_rejects_stale_and_diverged_heads(self) -> None:
        (self.worker / "jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        run_git(self.worker, "add", ".")
        run_git(self.worker, "commit", "-m", "Legacy update")
        newer = run_git(self.worker, "rev-parse", "HEAD").stdout.strip()
        with working_directory(self.worker):
            state_branch.update_snapshot_ref("data", newer)
            state_branch.update_snapshot_ref("data", self.legacy)
            self.assertEqual(newer, state_branch.ref_oid(state_branch.remote_ref("data")))

        run_git(self.worker, "update-ref", "HEAD", self.legacy)
        (self.worker / "jobs.json").write_text('{"jobs":[3]}\n', encoding="utf-8")
        run_git(self.worker, "add", ".")
        run_git(self.worker, "commit", "-m", "Diverged legacy update")
        with working_directory(self.worker), self.assertRaisesRegex(RuntimeError, "diverged"):
            state_branch.update_snapshot_ref("data", "HEAD")
        self.assertEqual(newer, run_git(self.worker, "rev-parse", "origin/data").stdout.strip())

    def test_same_generation_with_different_contents_is_an_error(self) -> None:
        first = self.snapshot(self.worker, self.legacy)
        self.assertTrue(state_branch.push_state(self.worker, "data", self.legacy))
        run_git(self.worker, "update-ref", "HEAD", self.legacy)
        (self.worker / "jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        run_git(self.worker, "add", "--all")
        conflicting = self.snapshot(self.worker, self.legacy)
        with working_directory(self.worker), self.assertRaisesRegex(RuntimeError, "conflicting"):
            state_branch.update_snapshot_ref("data", conflicting)
        self.assertEqual(first, run_git(self.worker, "rev-parse", "origin/data").stdout.strip())

    def test_concurrent_fetch_does_not_regress_local_ref(self) -> None:
        first = self.snapshot(self.worker, self.legacy)
        (self.worker / "jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        second = self.snapshot(self.worker, first)
        real_run = state_branch.run

        def concurrent_update(
            cmd: list[str], *, check: bool = True, cwd: Path | None = None,
        ) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["git", "update-ref", state_branch.remote_ref("data")]:
                run_git(self.worker, "update-ref", state_branch.remote_ref("data"), second)
            return real_run(cmd, check=check, cwd=cwd)

        with working_directory(self.worker), patch.object(state_branch, "run", side_effect=concurrent_update):
            state_branch.update_snapshot_ref("data", first)
        self.assertEqual(second, run_git(self.worker, "rev-parse", "origin/data").stdout.strip())

    def test_history_bearing_write_after_snapshot_is_rejected(self) -> None:
        first = self.snapshot(self.worker, self.legacy)
        self.assertTrue(state_branch.push_state(self.worker, "data", self.legacy))
        (self.worker / "jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        run_git(self.worker, "add", ".")
        run_git(self.worker, "commit", "-m", "History-bearing update")
        with working_directory(self.worker), self.assertRaisesRegex(RuntimeError, "history restored"):
            state_branch.update_snapshot_ref("data", "HEAD")

    def test_fresh_checkout_rejects_history_bearing_head_after_snapshot(self) -> None:
        self.snapshot(self.worker, self.legacy)
        (self.worker / "jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        run_git(self.worker, "add", ".")
        run_git(self.worker, "commit", "-m", "History-bearing update")
        run_git(self.worker, "update-ref", "-d", state_branch.remote_ref("data"))
        with working_directory(self.worker), self.assertRaisesRegex(RuntimeError, "history restored"):
            state_branch.update_snapshot_ref("data", "HEAD")

    def test_commit_rejects_history_appended_to_snapshot(self) -> None:
        self.snapshot(self.worker, self.legacy)
        (self.worker / "jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        run_git(self.worker, "add", ".")
        run_git(self.worker, "commit", "-m", "History-bearing update")
        appended = run_git(self.worker, "rev-parse", "HEAD").stdout.strip()
        run_git(self.worker, "add", ".")
        with self.assertRaisesRegex(RuntimeError, "history restored"):
            state_branch.commit_staged_state(self.worker, "Update", appended)

    def test_environment_variable_has_no_effect_on_writes_or_fetches(self) -> None:
        expected = self.legacy
        for generation, value in enumerate((None, "", "false", "true", "yes"), start=1):
            with self.subTest(value=value), patch.dict(os.environ):
                if value is None:
                    os.environ.pop("DATA_BRANCH_SNAPSHOTS", None)
                else:
                    os.environ["DATA_BRANCH_SNAPSHOTS"] = value
                (self.worker / "jobs.json").write_text(f'{{"jobs":[{generation}]}}\n', encoding="utf-8")
                accepted = self.snapshot(self.worker, expected)
                self.assertEqual(generation, state_branch.snapshot_generation(accepted, self.worker))
                self.assertEqual("1\n", run_git(self.worker, "rev-list", "--count", "HEAD").stdout)
                self.assertTrue(state_branch.push_state(self.worker, "data", expected))
                run_git(self.worker, "update-ref", state_branch.remote_ref("data"), expected)
                with working_directory(self.worker):
                    self.assertTrue(state_branch.fetch_state_branch("data", required=True))
                self.assertEqual(accepted, run_git(self.worker, "rev-parse", "origin/data").stdout.strip())
                self.assertFalse(state_branch.commit_staged_state(self.worker, "No changes", accepted))
                expected = accepted

    def test_interrupted_update_does_not_modify_remote(self) -> None:
        self.snapshot(self.worker, self.legacy)
        self.assertEqual(self.legacy, self.remote_git("rev-parse", "data").strip())

    def test_invalid_snapshot_metadata_is_rejected_even_in_shallow_checkout(self) -> None:
        first = self.snapshot(self.worker, self.legacy)
        self.assertTrue(state_branch.push_state(self.worker, "data", self.legacy))
        (self.worker / "jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        run_git(self.worker, "add", ".")
        run_git(self.worker, "commit", "-m", "Invalid snapshot\n\nData-snapshot-generation: 2")
        invalid = run_git(self.worker, "rev-parse", "HEAD").stdout.strip()
        run_git(self.worker, "push", "origin", "HEAD:refs/heads/data")
        shallow = self.root / "shallow"
        run_git(self.root, "clone", "--depth=1", "--branch", "data", self.remote.as_uri(), str(shallow))
        with self.assertRaisesRegex(RuntimeError, "invalid data snapshot"):
            state_branch.snapshot_generation(invalid, shallow)

    def test_git_helpers_supply_no_window_flag(self) -> None:
        with patch.object(subprocess, "run", wraps=subprocess.run) as launch:
            self.snapshot(self.worker, self.legacy)
            self.assertTrue(state_branch.push_state(self.worker, "data", self.legacy))
            with working_directory(self.worker):
                self.assertTrue(state_branch.fetch_state_branch("data", required=True))
        self.assertTrue(launch.call_args_list)
        for invocation in launch.call_args_list:
            self.assertEqual(
                getattr(subprocess, "CREATE_NO_WINDOW", 0),
                invocation.kwargs["creationflags"],
            )

    def test_collector_command_preserves_measurements_and_checkpoints(self) -> None:
        (self.worker / "state.json").write_text('{"cursor":"2026-10-01T17:00:00Z"}\n', encoding="utf-8")
        command = [
            sys.executable, str(Path(state_branch.__file__).resolve()), "commit-data",
            "--state-dir", str(self.worker), "--state-branch", "data",
            "--expected-sha", self.legacy, "--message", "Collect queue data",
        ]
        result = subprocess.run(
            command, cwd=self.worker, check=True, capture_output=True, text=True,
            creationflags=state_branch.SUBPROCESS_FLAGS,
        )
        self.assertEqual(0, result.returncode)
        self.assertEqual("1\n", self.remote_git("rev-list", "--count", "data"))
        self.assertEqual('{"jobs":[1]}\n', self.remote_git("show", "data:jobs.json"))
        self.assertEqual('{"cursor":"2026-10-01T17:00:00Z"}\n', self.remote_git("show", "data:state.json"))
        accepted = run_git(self.worker, "rev-parse", "HEAD").stdout.strip()
        resumed = self.root / "resumed"
        run_git(self.root, "clone", "--branch", "data", str(self.remote), str(resumed))
        run_git(resumed, "config", "user.email", "test@example.com")
        run_git(resumed, "config", "user.name", "Test")
        self.assertEqual('{"cursor":"2026-10-01T17:00:00Z"}\n', (resumed / "state.json").read_text(encoding="utf-8"))
        (resumed / "state.json").write_text('{"cursor":"2026-10-01T18:00:00Z"}\n', encoding="utf-8")
        (resumed / "new-jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        subprocess.run(
            [
                sys.executable, str(Path(state_branch.__file__).resolve()), "commit-data",
                "--state-dir", str(resumed), "--state-branch", "data",
                "--expected-sha", accepted, "--message", "Resume collection",
            ],
            cwd=resumed, check=True, capture_output=True, text=True,
            creationflags=state_branch.SUBPROCESS_FLAGS,
        )
        self.assertEqual("1\n", self.remote_git("rev-list", "--count", "data"))
        self.assertEqual('{"jobs":[1]}\n', self.remote_git("show", "data:jobs.json"))
        self.assertEqual('{"jobs":[2]}\n', self.remote_git("show", "data:new-jobs.json"))
        self.assertEqual('{"cursor":"2026-10-01T18:00:00Z"}\n', self.remote_git("show", "data:state.json"))

    def test_first_snapshot_creates_missing_branch_with_empty_lease(self) -> None:
        new_branch = "new-data"
        run_git(self.worker, "switch", "--orphan", new_branch)
        (self.worker / "jobs.json").write_text('{"jobs":[1]}\n', encoding="utf-8")
        first = self.snapshot(self.worker, "")
        self.assertTrue(state_branch.push_state(self.worker, new_branch, ""))
        (self.worker / "jobs.json").write_text('{"jobs":[2]}\n', encoding="utf-8")
        self.snapshot(self.worker, first)
        self.assertFalse(state_branch.push_state(self.worker, new_branch, ""))
        self.assertEqual("1\n", self.remote_git("rev-list", "--count", new_branch))

    def test_dashboard_initializes_state_and_delivery_branches_as_complete_snapshots(self) -> None:
        accepted_branch = "otelbot/pull-request-dashboard-state/open-telemetry/example"
        for branch in (accepted_branch, state_branch.delivery_state_branch(accepted_branch)):
            with self.subTest(branch=branch):
                worktree = self.root / "new-state"

                def update() -> int:
                    (worktree / "state.json").write_text('{"revision":1}\n', encoding="utf-8")
                    (worktree / "receipts.json").write_text('{"sent":[1]}\n', encoding="utf-8")
                    return 0

                with working_directory(self.worker), patch.object(state_branch, "push_state", wraps=state_branch.push_state) as push:
                    self.assertEqual(
                        0, state_branch.push_state_changes(
                            worktree, "Initialize state", update, state_branch=branch,
                        ),
                    )
                    push.assert_called_once_with(worktree, branch, "")
                    state_branch.remove_existing_state_dir(worktree)
                self.assertEqual("1\n", self.remote_git("rev-list", "--count", branch))
                remote_head = self.remote_git("rev-parse", branch).strip()
                self.assertEqual(1, state_branch.snapshot_generation(remote_head, self.worker))
                self.assertEqual(
                    ["receipts.json", "state.json"],
                    self.remote_git("ls-tree", "--name-only", branch).splitlines(),
                )

    def test_empty_new_branch_still_gets_a_first_snapshot(self) -> None:
        worktree = self.root / "empty-state"
        with working_directory(self.worker):
            self.assertEqual(
                0, state_branch.push_state_changes(
                    worktree, "Initialize empty state", lambda: 0, state_branch="empty-data",
                ),
            )
        self.assertEqual("1\n", self.remote_git("rev-list", "--count", "empty-data"))
        self.assertEqual("", self.remote_git("ls-tree", "--name-only", "empty-data"))
        remote_head = self.remote_git("rev-parse", "empty-data").strip()
        self.assertEqual(1, state_branch.snapshot_generation(remote_head, self.worker))


if __name__ == "__main__":
    unittest.main()
