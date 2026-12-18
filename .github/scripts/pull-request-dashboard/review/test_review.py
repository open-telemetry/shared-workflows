import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import common
import gate
import post
import prepare
import review as runner
import sandbox
import usage
from common import write_json


class ReviewTest(unittest.TestCase):
    def test_target_url_resolves_without_repository_enrollment(self):
        self.assertEqual(
            gate.review_target("https://github.com/OPEN-TELEMETRY/Any-Repository/pull/123/"),
            ("any-repository", 123),
        )

    def test_target_url_rejects_untrusted_hosts_paths_and_repositories(self):
        for url in (
            "http://github.com/open-telemetry/shared-workflows/pull/123",
            "https://github.com.example.test/open-telemetry/shared-workflows/pull/123",
            "https://github.com@evil.test/open-telemetry/shared-workflows/pull/123",
            "https://github.com/trask/shared-workflows/pull/123",
            "https://github.com/open-telemetry/shared-workflows/pull/0",
            "https://github.com/open-telemetry/shared-workflows/pull/123?repo=other",
            "https://github.com/open-telemetry/shared-workflows/pull/123#discussion",
            "https://github.com/open-telemetry/shared-workflows/issues/123",
            "https://github.com/open-telemetry/./pull/123",
            "https://github.com/open-telemetry/../pull/123",
            "https://github.com/open-telemetry/shared-workflows/pull/123\nrepo=other",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                gate.review_target(url)

    def test_only_native_dispatch_bypasses_repository_enrollment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"
            config = root / "repositories.json"
            write_json(config, [{"name": "enrolled", "pre_handoff_review_branches": ["main"]}])
            with (
                mock.patch.object(gate, "CONFIG", config),
                mock.patch.dict(os.environ, {
                    "GITHUB_OUTPUT": str(output), "PR_HEAD": "a" * 40, "PR_BASE": "b" * 40,
                }),
            ):
                for event, repo, request, branches, error in (
                    ("workflow_dispatch", "other", "", None, None),
                    ("repository_dispatch", "other", "comment-123", None, "not enabled"),
                    ("repository_dispatch", "enrolled", "123", None, "authorized dashboard command"),
                    ("repository_dispatch", "enrolled", "comment-123", None, None),
                    ("repository_dispatch", "enrolled", "auto", ["main"], None),
                ):
                    with self.subTest(event=event, repo=repo, request=request), mock.patch.dict(os.environ, {
                        "GITHUB_EVENT_NAME": event, "PR_REVIEW_REQUEST": request,
                        "PR_URL": f"https://github.com/open-telemetry/{repo}/pull/123",
                    }):
                        output.unlink(missing_ok=True)
                        if error:
                            with self.assertRaisesRegex(ValueError, error):
                                gate.main()
                            self.assertFalse(output.exists())
                        else:
                            gate.main()
                            values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
                            self.assertEqual(values["repo_name"], repo)
                            self.assertEqual(json.loads(values["base_branches"]), branches)
                            self.assertEqual(values["request"], request or "manual")
                            self.assertEqual(values["expected_head"], "a" * 40 if request else "")
                            self.assertEqual(values["expected_base"], "b" * 40 if request else "")

    def test_manual_run_pins_both_draft_commits_but_rejects_closed_or_private_prs(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            with mock.patch.dict(os.environ, {
                "GITHUB_OUTPUT": str(output), "PR_REPO": "open-telemetry/example",
                "PR_NUMBER": "123", "PR_HEAD": "", "PR_BASE": "", "PR_REVIEW_BRANCHES": "null",
            }):
                for state, private, error in (
                    ("closed", False, "not open"),
                    ("open", True, "public repositories"),
                    ("open", False, None),
                ):
                    with self.subTest(state=state, private=private), mock.patch.object(gate, "pr_metadata", return_value={
                        "state": state, "draft": True,
                        "base": {"ref": "release", "sha": "c" * 40, "repo": {"private": private}},
                        "head": {"sha": "b" * 40},
                    }):
                        if error:
                            with self.assertRaisesRegex(RuntimeError, error):
                                gate.pin_snapshot()
                            self.assertFalse(output.exists())
                        else:
                            gate.pin_snapshot()
                            self.assertEqual(output.read_text(encoding="utf-8"), f"head_sha={'b' * 40}\nbase_sha={'c' * 40}\n")

    def test_dashboard_dispatch_keeps_pinned_commits_after_a_push(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            with (
                mock.patch.dict(os.environ, {
                    "GITHUB_OUTPUT": str(output), "PR_REPO": "open-telemetry/example", "PR_NUMBER": "123",
                    "PR_HEAD": "a" * 40, "PR_BASE": "b" * 40, "PR_REVIEW_BRANCHES": '["main"]',
                }),
                mock.patch.object(gate, "pr_metadata", return_value={
                    "state": "open", "draft": False,
                    "base": {"ref": "main", "sha": "d" * 40, "repo": {"private": False}},
                    "head": {"sha": "c" * 40},
                }),
            ):
                gate.pin_snapshot()
                self.assertEqual(output.read_text(encoding="utf-8"), f"head_sha={'a' * 40}\nbase_sha={'b' * 40}\n")
                with mock.patch.dict(os.environ, {"PR_BASE": ""}), self.assertRaisesRegex(RuntimeError, "head changed"):
                    gate.pin_snapshot()
                with mock.patch.dict(os.environ, {"PR_BASE": "", "PR_HEAD": "c" * 40}):
                    output.unlink()
                    gate.pin_snapshot()
                    self.assertEqual(output.read_text(encoding="utf-8"), f"head_sha={'c' * 40}\nbase_sha={'d' * 40}\n")

    def test_prepare_publishes_an_opus_only_discovery_after_both_approve(self):
        metadata = {
            "number": 123, "html_url": "https://github.com/org/repo/pull/123",
            "base": {"sha": "b" * 40, "ref": "release/1.x"}, "head": {"sha": "a" * 40},
        }
        comment = {"kind": "review", "path": "example.txt", "line": 2, "finding": "Opus found this.", "why": "Evidence."}
        scope = {"example.txt": {"hunks": [(1, 2)], "changed_lines": [2]}}
        invalid = {**comment, "line": 1, "suggestion": "Replace the wrong line."}
        turns = []

        def respond(model, effort, prompt, checkout, bundle, *, target, phase, view_only=False):
            exchange = bundle / "exchange.json"
            repair = bundle / "repair.json"
            if not view_only:
                self.assertFalse(repair.exists())
            if phase.endswith("-review"):
                self.assertFalse(exchange.exists())
                self.assertIn("independently for correctness and worthwhile simplifications", prompt)
                self.assertIn("including Needs a closer look", prompt)
                (bundle / "pr.diff").write_text(
                    "diff --git a/example.txt b/example.txt\n+++ b/example.txt\n@@ -1 +1,2 @@\n context\n+changed\n",
                    encoding="utf-8", newline="",
                )
                return json.dumps({"comments": [invalid] if phase == "opus-review" else []})
            if phase == "opus-review-retry":
                self.assertTrue(view_only)
                self.assertFalse(exchange.exists())
                self.assertIn(str(repair), prompt)
                self.assertIn(str(bundle / "pr.diff"), prompt)
                self.assertNotIn("+changed", prompt)
                self.assertEqual(json.loads(repair.read_text(encoding="utf-8")), {
                    "response": {"comments": [invalid]},
                    "invalid_locations": [{"path": "example.txt", "line": 1}],
                })
                return json.dumps({"comments": [comment]})
            turns.append(json.loads(exchange.read_text(encoding="utf-8")))
            return json.dumps({"decisions": [
                {"id": 1, "action": "approve", "reason": "Verified."}
            ]})

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review-result.json"
            with (
                mock.patch.object(runner, "build_bundle", return_value=(metadata, scope)) as build,
                mock.patch.object(runner, "checkout_commit") as checkout,
                mock.patch.object(runner, "closer_look_context", return_value=", including Needs a closer look https://example.test") as hint,
                mock.patch.object(runner, "model_pass", side_effect=respond) as model,
            ):
                runner.prepare_result("org/repo", 123, path, head_sha="a" * 40, base_sha="b" * 40)
            first, second, retry, astra_exchange, opus_exchange = [call.args for call in model.call_args_list]
            self.assertEqual(first[:2], ("gpt-6.3-astra", "high"))
            self.assertEqual(retry[:2], second[:2])
            self.assertEqual([call.kwargs["phase"] for call in model.call_args_list], [
                "astra-review", "opus-review", "opus-review-retry", "astra-exchange", "opus-exchange",
            ])
            build.assert_called_once_with("org/repo", 123, first[4], head_sha="a" * 40, base_sha="b" * 40, base_branches=None)
            hint.assert_called_once_with("org/repo", 123, first[4], "a" * 40)
            target = first[3].parent / "target"
            self.assertEqual(checkout.call_args_list, [
                mock.call("org/repo", "b" * 40, target), mock.call("org/repo", "a" * 40, first[3]),
            ])
            for call in model.call_args_list:
                self.assertEqual(call.kwargs["target"], target)
                if not call.kwargs["phase"].endswith("-retry"):
                    self.assertIn("Follow relevant local links", call.args[2])
            self.assertEqual(first[:2], astra_exchange[:2])
            self.assertEqual(second[:2], opus_exchange[:2])
            self.assertNotEqual(first[0], second[0])
            self.assertEqual(first[2], second[2])
            self.assertEqual(second[3:], first[3:])
            result = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(result["repository"], "org/repo")
            self.assertEqual(result["review"]["commit_id"], "a" * 40)
            self.assertEqual(result["base_sha"], "b" * 40)
            self.assertEqual(result["review"]["comments"], [
                {"path": "example.txt", "line": 2, "side": "RIGHT", "body": "**Finding:** Opus found this.\n\n**Why:** Evidence."},
            ])
        self.assertEqual(turns[0]["pending"], [
            {"id": 1, "origin": "opus", "comment": comment, "decisions": {}},
        ])
        self.assertEqual(turns[1]["pending"][0]["decisions"], {"astra": {"action": "approve", "reason": "Verified."}})

    def test_review_output_does_not_guess_at_ambiguous_or_nonterminal_json(self):
        for answer in (
            '{"comments":[]}\n{"comments":[]}',
            '{"comments":[]}\nMore prose.',
            '[\n{"comments":[]}\n]',
            '```json\n{"comments":[]}',
            '{"comments":[]}\n```',
        ):
            with self.subTest(answer=answer), self.assertRaisesRegex(ValueError, "unambiguous JSON object"):
                runner.parse_review_output(answer)

    def test_structured_pass_retries_only_the_same_model_with_view(self):
        checkout = Path("source")
        target = Path("target")
        answer = 'Draft:\n{"comments":[]}\nFinal verdict:\n{"comments":[]}'
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "model_pass", side_effect=[answer, '```json\n{\n  "comments": []\n}\n```']) as model,
        ):
            bundle = Path(directory)
            result = runner.structured_pass(
                "astra", "review", "Review the diff.", "Return comments.", lambda value: value["comments"],
                checkout, bundle, target=target, diff_scope={},
            )
        self.assertEqual(result, [])
        first, retry = [call.args for call in model.call_args_list]
        self.assertEqual(first[2], "Review the diff.\nReturn comments.")
        self.assertEqual(retry[:2], first[:2])
        self.assertNotIn(first[2], retry[2])
        self.assertIn("Do not review the PR again", retry[2])
        self.assertNotIn(json.dumps(answer), retry[2])
        self.assertIn(str(bundle / "repair.json"), retry[2])
        self.assertEqual(retry[3:], first[3:])
        self.assertEqual([call.kwargs["target"] for call in model.call_args_list], [target, target])
        self.assertIs(model.call_args.kwargs["view_only"], True)
        self.assertEqual([call.kwargs["phase"] for call in model.call_args_list], [
            "astra-review", "astra-review-retry",
        ])

    def test_large_repair_inputs_stay_out_of_cli_arguments_and_are_cleaned_up_on_failure(self):
        comment = {"kind": "review", "path": "f", "line": 1, "finding": "Original.", "why": "a" * 150_000}
        diff = "diff --git a/f b/f\n+++ b/f\n@@ -1 +1,2 @@\n context\n+" + "x" * 150_000 + "\n"

        def respond(model, effort, prompt, checkout, bundle, *, target, phase, view_only=False):
            if not view_only:
                return json.dumps({"comments": [comment]})
            self.assertLess(len(prompt.encode()), 4096)
            self.assertIn(str(bundle / "pr.diff"), prompt)
            self.assertIn(str(bundle / "repair.json"), prompt)
            data = json.loads((bundle / "repair.json").read_text(encoding="utf-8"))
            self.assertEqual(data["response"]["comments"], [comment])
            raise RuntimeError("CLI failed")

        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "pr.diff").write_text(diff, encoding="utf-8", newline="")
            with mock.patch.object(runner, "model_pass", side_effect=respond), self.assertRaisesRegex(RuntimeError, "CLI failed"):
                runner.structured_pass(
                    "astra", "review", "Review.", "Return comments.", lambda output: output["comments"],
                    Path("source"), bundle, target=Path("target"), diff_scope=prepare.parse_diff(diff),
                )
            self.assertFalse((bundle / "repair.json").exists())

    def test_anchor_and_format_errors_share_one_repair_and_cannot_replace_findings(self):
        comment = {"kind": "review", "path": "f", "line": 1, "finding": "Original.", "why": "Evidence."}
        diff = "diff --git a/f b/f\n+++ b/f\n@@ -1 +1,2 @@\n context\n+changed\n"
        invalid = json.dumps({"comments": [comment]})
        changed = json.dumps({"comments": [{**comment, "line": 2, "finding": "Different."}]})
        for first, retry, error in (
            ("not JSON", invalid, "Invalid diff anchor"),
            (invalid, "not JSON", "unambiguous JSON"),
            (invalid, invalid, "Invalid diff anchor"),
            (invalid, changed, "changed more"),
            (invalid, '{"comments":[]}', "changed more"),
        ):
            with (
                self.subTest(first=first, retry=retry),
                tempfile.TemporaryDirectory() as directory,
                mock.patch.object(runner, "model_pass", side_effect=[first, retry]) as model,
            ):
                bundle = Path(directory)
                (bundle / "pr.diff").write_text(diff, encoding="utf-8", newline="")
                with self.assertRaisesRegex(RuntimeError, f"invalid response after two attempts: .*{error}"):
                    runner.structured_pass(
                        "astra", "review", "Review.", "Return comments.",
                        lambda output: prepare.validate_comments(output.get("comments")),
                        Path("source"), bundle, target=Path("target"), diff_scope=prepare.parse_diff(diff),
                    )
                self.assertEqual(model.call_count, 2)

    def test_repaired_revision_resets_prior_approval_and_needs_a_new_peer_vote(self):
        diff = "diff --git a/f b/f\n+++ b/f\n@@ -1 +1,2 @@\n context\n+changed\n@@ -8 +9 @@\n-old\n+new\n"
        first = {"kind": "review", "path": "f", "line": 2, "finding": "Original.", "why": "Evidence."}
        revised = {**first, "line": 9, "finding": "Narrowed."}
        approve = {"id": 1, "action": "approve", "reason": "Verified."}
        revise = {"id": 1, "action": "revise", "reason": "Narrowed the claim.", "comment": revised}
        replies = [approve, {**revise, "comment": {**revised, "start_line": 2}}, revise, approve]
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "model_pass", side_effect=[json.dumps({"decisions": [r]}) for r in replies]) as model,
        ):
            bundle = Path(directory)
            (bundle / "pr.diff").write_text(diff, encoding="utf-8", newline="")
            result = runner.negotiate(
                {1: runner.Candidate("astra", first)}, Path("source"), bundle, "Review context.",
                target=Path("target"), diff_scope=prepare.parse_diff(diff),
            )
            pending = json.loads((bundle / "exchange.json").read_text(encoding="utf-8"))["pending"]
        self.assertEqual([call.kwargs["phase"] for call in model.call_args_list], [
            "astra-exchange", "opus-exchange", "opus-exchange-retry", "astra-rebuttal",
        ])
        self.assertEqual(pending[0]["comment"], revised)
        self.assertEqual(set(pending[0]["decisions"]), {"opus"})
        self.assertEqual(result, [revised])

    def test_rebuttal_posts_only_revisions_both_models_approve(self):
        first = {"kind": "review", "path": "example.txt", "line": 2, "finding": "Broad claim.", "why": "Evidence."}
        second = {**first, "finding": "Separate claim."}
        narrowed = {**first, "finding": "Narrower claim.", "why": "New evidence."}
        replacement = {**second, "finding": "Changed claim."}

        def decision(index, action, reason, **extra):
            return {"id": index, "action": action, "reason": reason, **extra}

        replies = iter([
            [decision(1, "approve", "Verified."), decision(2, "approve", "Verified.")],
            [decision(1, "reject", "Fails only when the queue is empty."),
             decision(2, "revise", "Corrected the claim.", comment=replacement)],
            [decision(1, "revise", "Limited it to an empty queue.", comment=narrowed),
             decision(2, "reject", "I do not endorse the replacement.")],
            [decision(1, "approve", "The new evidence holds."), decision(2, "approve", "I still endorse it.")],
        ])
        turns = []

        def respond(model, effort, prompt, checkout, bundle, **kwargs):
            turns.append(json.loads((bundle / "exchange.json").read_text(encoding="utf-8"))["pending"])
            return json.dumps({"decisions": next(replies)})

        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "model_pass", side_effect=respond) as model,
        ):
            result = runner.negotiate(
                {1: runner.Candidate("astra", first), 2: runner.Candidate("opus", second)},
                Path("source"), Path(directory), "Review context.", target=Path("target"),
                diff_scope={"example.txt": {"hunks": [(1, 2)], "changed_lines": [2]}},
            )
        self.assertEqual([call.kwargs["phase"] for call in model.call_args_list], [
            "astra-exchange", "opus-exchange", "astra-rebuttal", "opus-rebuttal",
        ])
        self.assertEqual(turns[2][0]["decisions"]["opus"]["reason"], "Fails only when the queue is empty.")
        self.assertEqual(turns[2][1]["decisions"], {"opus": {"action": "approve", "reason": "Corrected the claim."}})
        self.assertEqual(turns[3][0]["comment"], narrowed)
        self.assertEqual(set(turns[3][0]["decisions"]), {"astra"})
        self.assertEqual(result, [narrowed])

    def test_negotiation_fails_closed_if_a_vote_cannot_be_validated(self):
        comment = {"kind": "review", "path": "example.txt", "line": 1, "finding": "A finding", "why": "Evidence"}
        answer = '{"decisions":[{"id":2,"action":"approve","reason":"Agreed."}]}'
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "model_pass", return_value=answer) as model,
            self.assertRaisesRegex(RuntimeError, "astra-exchange: invalid response after two attempts: .*unknown"),
        ):
            runner.negotiate(
                {1: runner.Candidate("opus", comment)}, Path("source"), Path(directory),
                "Review context.", target=Path("target"), diff_scope={},
            )
        self.assertEqual(model.call_count, 2)

    def test_model_pass_uses_the_final_answer_not_progress_or_tool_output(self):
        response = subprocess.CompletedProcess([], 0, stdout=(
            'AWF startup log\n'
            '{"type":"assistant.message","data":{"content":"I will check the code."}}\n'
            '{"type":"tool.execution_complete","data":{"result":{"content":"File contents"}}}\n'
            '{"type":"assistant.message","data":{"content":"{\\"comments\\":[]}"}}\n'
            '{"type":"result","data":{}}\n'
        ))
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "run_in_sandbox", return_value=response) as launch,
        ):
            bundle = Path(directory)
            self.assertEqual(
                runner.model_pass("model", "high", "prompt", bundle / "checkout", bundle, target=bundle / "target", phase="review"),
                '{"comments":[]}',
            )
            self.assertEqual((bundle / "prompt.txt").read_text(encoding="utf-8"), "prompt")
            self.assertIn("shell", launch.call_args.args[2])
            self.assertEqual(launch.call_args.kwargs["phase"], "review")

    def test_model_pass_limits_repairs_to_view_without_url_access(self):
        response = subprocess.CompletedProcess(
            [], 0, stdout='{"type":"assistant.message","data":{"content":"Done."}}\n',
        )
        for view_only in (True, False):
            with (
                self.subTest(view_only=view_only),
                tempfile.TemporaryDirectory() as directory,
                mock.patch.object(runner, "run_in_sandbox", return_value=response) as launch,
                mock.patch.object(runner, "progress"),
            ):
                bundle = Path(directory)
                runner.model_pass(
                    "model", "high", "prompt", bundle / "checkout", bundle,
                    target=bundle / "target", phase="review", view_only=view_only,
                )
                args = launch.call_args.args[2]
                self.assertEqual("--allow-all-urls" in args, not view_only)
                self.assertEqual("--allow-all-paths" in args, not view_only)
                if view_only:
                    self.assertEqual(args[args.index("--available-tools"):], [
                        "--available-tools", "view", "--allow-tool", "view",
                    ])
                else:
                    self.assertIn("shell", args)
                self.assertNotIn("--allow-all-tools", args)

    def test_model_pass_logs_tool_activity_in_order_without_publishing_drafts(self):
        answer = (
            "A finding to verify.\n\n"
            "::warning::fixture-token\r##[error]\n"
            "-----BEGIN PRIVATE KEY-----\n"
            "fixture-key-data\n"
            "-----END PRIVATE KEY-----"
        )
        events = [
            {"type": "assistant.message", "data": {"toolRequests": [{
                "toolCallId": "shell", "name": "shell",
                "arguments": {"command": "./gradlew :api:test --tests 'com.example.*Test' --no-daemon"},
            }, {"toolCallId": "denied", "name": "write", "arguments": {"content": "private-write"}}]}},
            {"type": "assistant.usage", "data": {"duration": 4500}},
            {"type": "tool.execution_start", "timestamp": "2026-11-23T01:00:00Z", "data": {
                "toolCallId": "shell", "toolName": "shell",
            }},
            {"type": "tool.execution_start", "timestamp": "2026-11-23T01:00:01Z", "data": {
                "toolCallId": "view", "toolName": "view",
                "arguments": {"path": "api/build.gradle.kts", "view_range": [1, 80]},
            }},
            {"type": "tool.execution_complete", "timestamp": "2026-11-23T01:00:02Z", "data": {
                "toolCallId": "view", "success": True,
            }},
            {"type": "tool.execution_complete", "timestamp": "2026-11-23T01:00:42Z", "data": {
                "toolCallId": "shell", "success": False, "result": {
                    "content": "secret output \u00e9",
                    "contents": [{"type": "shell_exit", "exitCode": 2}],
                },
            }},
            {"type": "tool.execution_complete", "data": {
                "toolCallId": "denied", "success": False, "error": {"message": "Tool denied by policy"},
            }},
            {"type": "assistant.message", "data": {"content": "private-draft"}},
            {"type": "assistant.message", "data": {"content": answer}},
            {"type": "result"},
            {"type": "private-unknown-event"},
        ]
        response = subprocess.CompletedProcess([], 0, stdout="\n".join(map(json.dumps, events)))
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "run_in_sandbox", return_value=response),
            mock.patch.object(runner.time, "monotonic", side_effect=[100, 150]),
            mock.patch.dict(os.environ, {"GH_TOKEN": "fixture-token"}),
            mock.patch.object(runner, "progress") as log,
        ):
            bundle = Path(directory)
            self.assertEqual(
                runner.model_pass("model", "max", "prompt", bundle, bundle, target=bundle / "target", phase="review"),
                answer,
            )
        lines = [call.args[0] for call in log.call_args_list]
        self.assertIn(
            "review: 2026-11-23T01:00:00.000+00:00 tool #1 shell started "
            "./gradlew :api:test --tests 'com.example.*Test' --no-daemon",
            lines,
        )
        self.assertIn("review: model call finished in 4.5s", lines)
        self.assertIn("review: 2026-11-23T01:00:42.000+00:00 tool #1 shell failed in 42.0s (exit 2), result 16 B", lines)
        self.assertIn("review: 2026-11-23T01:00:01.000+00:00 tool #2 view started api/build.gradle.kts lines 1-80", lines)
        self.assertLess(
            next(i for i, line in enumerate(lines) if "tool #1 shell started" in line),
            next(i for i, line in enumerate(lines) if "tool #2 view finished" in line),
        )
        self.assertIn("review: tool #3 unknown failed, permission denied", lines)
        self.assertEqual(lines[-1], "review: completed after 50.0s. Last recorded event: result.")
        for content in ("private-", "secret output", "Tool denied by policy", "A finding to verify", "fixture-token"):
            self.assertFalse(any(content in line for line in lines))

    def test_unsafe_invocations_are_omitted(self):
        for command in (
            "TOKEN=fixture-secret ./gradlew test",
            "./gradlew test -PrepoToken=fixture-secret",
            "./gradlew test --tests fixture-secret; echo fixture-secret",
            "cd /tmp && ./gradlew :fixture-secret:test",
            "cd . && ./gradlew test && echo fixture-secret",
            "./gradlew test\nfixture-secret",
            "bash -c 'fixture-secret'",
        ):
            with self.subTest(command=command):
                self.assertEqual(runner.shell_preview(command, Path("/tmp/run")), "")
        self.assertEqual(runner.shell_preview("go test ./...", Path("/tmp/run")), "go test ./...")
        self.assertEqual(
            runner.shell_preview(
                "cd /tmp/run/pass-abc/checkout/java && ./gradlew :api:compileJava --no-daemon", Path("/tmp/run"),
            ),
            "cd java && ./gradlew :api:compileJava --no-daemon",
        )
        self.assertEqual(
            runner.tool_preview("grep", {
                "path": "/tmp/run/pass-abc/checkout/api", "glob": "**/*.java", "pattern": "fixture-secret",
            }, Path("/tmp/run")),
            "api '**/*.java'",
        )
        self.assertEqual(runner.tool_preview("view", {"path": "/tmp/fixture-secret"}, Path("/tmp/run")), "")

    def test_preview_limits_do_not_drop_tool_events(self):
        events = [
            event
            for call in range(3)
            for event in (
                {"type": "tool.execution_start", "data": {
                    "toolCallId": str(call), "toolName": "shell",
                    "arguments": {"command": "pytest -q"},
                }},
                {"type": "tool.execution_complete", "data": {
                    "toolCallId": str(call), "success": True, "result": {"content": "abcdefgh"},
                }},
            )
        ]
        with (
            mock.patch.object(runner, "PASS_PREVIEW_BYTES", 7),
            mock.patch.object(runner, "progress") as log,
        ):
            runner.report_activity("review", 3, "completed", events, Path("run"))
        lines = [call.args[0] for call in log.call_args_list]
        self.assertEqual(lines[:4], [
            "review: tool #1 shell started pytest  [truncated]",
            "review: tool #1 shell finished, result 8 B",
            "review: tool #2 shell started [omitted: pass limit]",
            "review: tool #2 shell finished, result 8 B",
        ])
        self.assertIn("review: tool #3 shell finished, result 8 B", lines)

    def test_model_pass_reports_the_cli_error_from_json(self):
        response = subprocess.CompletedProcess(
            [], 1, stdout='{"type":"session.error","data":{"message":"Model not available."}}\n', stderr=""
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "run_in_sandbox", return_value=response),
            self.assertRaisesRegex(RuntimeError, r"Model not available\."),
        ):
            bundle = Path(directory)
            runner.model_pass("model", "max", "prompt", bundle / "checkout", bundle, target=bundle / "target", phase="review")

    def test_model_pass_redacts_the_token_in_stderr_diagnostics(self):
        response = subprocess.CompletedProcess([], 1, stdout="", stderr="AWF failed with fixture-token\n")
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "fixture-token"}),
            mock.patch.object(runner, "run_in_sandbox", return_value=response),
            self.assertRaisesRegex(RuntimeError, r"AWF failed with \[redacted\]"),
        ):
            bundle = Path(directory)
            runner.model_pass("model", "max", "prompt", bundle / "checkout", bundle, target=bundle / "target", phase="review")

    def test_model_pass_rejects_partial_output_on_timeout(self):
        response = subprocess.CompletedProcess(
            [], 124, stdout=(
                '{"type":"assistant.message","data":{"content":"{\\"comments\\":[]}"}}\n'
                '{"type":"tool.execution_start","data":{"toolCallId":"x","toolName":"private-name"}}\n'
                '{"type":"tool.execution_start","data":{"toolCallId":"y","toolName":"shell"}}\n'
                '{"type":"tool.execution_start","data":{"toolCallId":"z","toolName":"view"}}\n'
                '{"type":"tool.execution_complete","data":{"toolCallId":"z"}}\n'
            ),
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "run_in_sandbox", return_value=response),
            mock.patch.object(runner.time, "monotonic", side_effect=[0, 3600]),
            mock.patch.object(runner, "progress") as log,
            self.assertRaisesRegex(RuntimeError, "exceeded its .* sandbox time limit"),
        ):
            bundle = Path(directory)
            runner.model_pass("model", "max", "prompt", bundle / "checkout", bundle, target=bundle / "target", phase="review")
        self.assertEqual(log.call_args_list[-3:], [
            mock.call("review: sandbox timeout after 3600.0s. Last recorded event: tool.execution_complete."),
            mock.call("review: tool #1 unknown has no recorded finish."),
            mock.call("review: tool #2 shell has no recorded finish."),
        ])
        self.assertNotIn(mock.call("review: final answer"), log.call_args_list)

    def test_runner_timeout_reports_partial_activity(self):
        timeout = subprocess.TimeoutExpired([], 3720, output=(
            b'{"type":"tool.execution_start","data":{"toolCallId":"x","toolName":"shell",'
            b'"arguments":{"command":"./gradlew :api:test --offline"}}}\n{"unfinished"'
        ))
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(runner, "run_in_sandbox", side_effect=timeout),
            mock.patch.object(runner.time, "monotonic", side_effect=[0, 3720]),
            mock.patch.object(runner, "progress") as log,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            bundle = Path(directory)
            runner.model_pass("model", "max", "prompt", bundle, bundle, target=bundle / "target", phase="review")
        log.assert_any_call("review: tool #1 shell started ./gradlew :api:test --offline")
        log.assert_any_call("review: tool #1 shell has no recorded finish.")

    def test_checkout_rejects_a_different_fetched_commit(self):
        response = subprocess.CompletedProcess([], 0, stdout="e" * 40 + "\n")
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(sandbox, "run", return_value=response) as git:
            with self.assertRaisesRegex(RuntimeError, "Expected commit"):
                sandbox.checkout_commit("org/repo", "d" * 40, Path(directory) / "checkout")
            self.assertEqual(git.call_count, 3)
            self.assertEqual(git.call_args.args[0][-2:], ["rev-parse", "FETCH_HEAD"])

    def test_checkout_fetches_by_sha_not_by_a_live_ref(self):
        response = subprocess.CompletedProcess([], 0, stdout="e" * 40 + "\n")
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(sandbox, "run", return_value=response) as git:
            target = Path(directory) / "target"
            sandbox.checkout_commit("org/repo", "e" * 40, target)
            self.assertEqual(
                git.call_args_list[1].args[0][-2:], ["https://github.com/org/repo.git", "e" * 40],
            )
            self.assertEqual(git.call_args.args[0][-4:], ["checkout", "--quiet", "--detach", "e" * 40])

    def test_sandbox_cannot_change_seed_checkout_or_receive_repository_tokens(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed = root / "seed"
            seed.mkdir()
            (seed / ".git").mkdir()
            (seed / ".git" / "HEAD").write_text("d" * 40 + "\n", encoding="utf-8")
            (seed / "code").write_text("PR contents", encoding="utf-8")
            target = root / "target"
            (target / ".git").mkdir(parents=True)
            (target / ".git" / "HEAD").write_text("e" * 40 + "\n", encoding="utf-8")
            inputs = root / "input"
            inputs.mkdir()
            cli = root / "npm" / ".bin" / "copilot"
            awf = root / "awf-bin" / "awf"

            def launch(args, *, cwd, env, **kwargs):
                self.assertEqual(args[:2], ["/usr/bin/sudo", "--non-interactive"])
                self.assertEqual(args[3], str(awf))
                preserved = set(args[2].removeprefix("--preserve-env=").split(","))
                self.assertEqual(preserved, env.keys())
                self.assertIn("COPILOT_GITHUB_TOKEN", preserved)
                self.assertIn(f"{inputs}:{inputs}:ro", args)
                self.assertIn(f"{target}:{target}:ro", args)
                self.assertIn(str(target), args[args.index("--") + 1:])
                logs = Path(args[args.index("--proxy-logs-dir") + 1])
                self.assertEqual(logs.parent, root / "pr-review-usage")
                self.assertTrue(logs.is_dir())
                self.assertNotIn("--proxy-logs-dir", args[args.index("--") + 1:])
                self.assertEqual(env["GITHUB_WORKSPACE"], str(cwd))
                self.assertEqual(Path(env["HOME"]).parent, cwd.parent)
                self.assertNotIn("PATH", env)
                self.assertNotIn("GH_TOKEN", env)
                self.assertNotIn("ACTIONS_RUNTIME_TOKEN", env)
                self.assertNotIn("GITHUB_TOKEN", env)
                config = json.loads(Path(args[args.index("--config") + 1]).read_text(encoding="utf-8"))
                self.assertTrue(config["network"]["isolation"])
                self.assertTrue({
                    "github.com", "release-assets.githubusercontent.com", "opentelemetry.io",
                    "services.gradle.org", "repo.maven.apache.org", "api.foojay.io", "cdn.azul.com",
                    "bcr.bazel.build", "pub.dev", "api.nuget.org", "repo.hex.pm", "proxy.golang.org",
                    "maven.pkg.jetbrains.space", "registry.npmjs.org", "repo.packagist.org",
                    "pypi.org", "files.pythonhosted.org", "rubygems.org", "static.crates.io", "swift.org",
                }.issubset(config["network"]["allowDomains"]))
                self.assertNotIn("*", config["network"]["allowDomains"])
                self.assertFalse(any("://" in domain for domain in config["network"]["allowDomains"]))
                self.assertEqual((cwd / "code").read_text(encoding="utf-8"), "PR contents")
                (cwd / "code").write_text("scratch edit", encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {
                    "GH_TOKEN": "fixture",
                    "GITHUB_TOKEN": "fixture",
                    "COPILOT_GITHUB_TOKEN": "fixture",
                    "ACTIONS_RUNTIME_TOKEN": "fixture",
                    "AWF_IMAGE_TAG": "fixture",
                    "RUNNER_TEMP": directory,
                }),
                mock.patch.object(sandbox.shutil, "which", side_effect={"copilot": str(cli), "awf": str(awf)}.get),
                mock.patch.object(sandbox, "run", side_effect=launch) as run,
            ):
                sandbox.run_in_sandbox(seed, inputs, ["--help"], target=target, phase="review")
                sandbox.run_in_sandbox(seed, inputs, ["--help"], target=target, phase="simplification")
                self.assertNotEqual(run.call_args_list[0].kwargs["cwd"], run.call_args_list[1].kwargs["cwd"])
            self.assertEqual((seed / "code").read_text(encoding="utf-8"), "PR contents")

    def test_usage_summary_counts_distinct_requests_and_includes_the_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary.md"
            with (
                mock.patch.dict(os.environ, {"RUNNER_TEMP": directory, "GITHUB_STEP_SUMMARY": str(summary)}),
                mock.patch("builtins.print") as log,
                mock.patch.object(usage, "progress") as requests,
            ):
                entry = {
                    "event": "token_usage", "request_id": "first-request", "input_tokens": 1250,
                    "output_tokens": 100, "cache_read_tokens": 40, "cache_write_tokens": 20,
                    "ai_credits_this_response": 0.25, "ai_credits_total": 0.25, "path": "not for publication",
                    "duration_ms": 4500,
                }
                for phase, records in (
                    ("astra-review", [entry, entry, {**entry, "request_id": "second-request", "ai_credits_total": 0.5}]),
                    ("opus-rebuttal-retry", [entry]),
                ):
                    logs = usage.proxy_logs_dir(phase) / "api-proxy-logs"
                    logs.mkdir(parents=True)
                    (logs / "token-usage.jsonl").write_text(
                        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8",
                    )
                    usage.record_elapsed(phase, 5)
                usage.main()
            result = summary.read_text(encoding="utf-8")
            log.assert_called_once_with(result, end="")
            self.assertIn("| gpt-6.3-astra | Review | 2,500 | 200 | 80 | 40 | 0.500000 | 5.0s |", result)
            self.assertIn("| claude-opus-5.5 | Rebuttal retry | 1,250 | 100 | 40 | 20 | 0.250000 | 5.0s |", result)
            self.assertIn("| All | Total | 3,750 | 300 | 120 | 60 | 0.750000 | 10.0s |", result)
            self.assertNotIn("not for publication", result)
            self.assertEqual(requests.call_count, 3)
            requests.assert_any_call(
                "astra-review request #2 in 4.5s: 1,250 input, 100 output, 40 cache read, "
                "20 cache write, 0.250000 estimated AI credits"
            )
            self.assertNotIn("not for publication", str(requests.call_args_list))

    def test_usage_summary_does_not_report_missing_logs_or_estimates_as_zero(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(usage, "progress") as diagnostic,
        ):
            with mock.patch.dict(os.environ, {"RUNNER_TEMP": directory}):
                usage.proxy_logs_dir("astra-review").mkdir(parents=True)
                logs = usage.proxy_logs_dir("opus-exchange") / "api-proxy-logs"
                logs.mkdir(parents=True)
                (logs / "token-usage.jsonl").write_text(
                    '{"event":"token_usage","request_id":"r","input_tokens":8,"output_tokens":2,'
                    '"cache_read_tokens":0}\n{"incomplete"\n', encoding="utf-8",
                )
                result = usage.summarize()
        self.assertIn(
            "| Review (partial) | Unavailable | Unavailable | Unavailable | Unavailable | Unavailable | Unavailable |",
            result,
        )
        self.assertIn("| Exchange (partial) | 8 | 2 | 0 | Unavailable | Unavailable | Unavailable |", result)
        self.assertIn("| All | Partial total | 8 | 2 | 0 | Unavailable | Unavailable | Unavailable |", result)
        diagnostic.assert_any_call("opus-exchange request #1: 8 input, 2 output, 0 cache read, cache write unavailable")
        self.assertEqual(diagnostic.call_count, 3)

    def test_usage_summary_marks_stage_partial_when_only_one_request_reports_cache_writes(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, {"RUNNER_TEMP": directory}),
            mock.patch.object(usage, "progress"),
        ):
            phase = "astra-review"
            entry = {
                "event": "token_usage", "input_tokens": 8, "output_tokens": 2,
                "cache_read_tokens": 0, "ai_credits_this_response": 0.25,
            }
            records = [
                {**entry, "request_id": "first", "cache_write_tokens": 0},
                {**entry, "request_id": "second"},
            ]
            logs = usage.proxy_logs_dir(phase) / "api-proxy-logs"
            logs.mkdir(parents=True)
            (logs / "token-usage.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8",
            )
            usage.record_elapsed(phase, 5)
            result = usage.summarize()
        self.assertIn("| gpt-6.3-astra | Review (partial) | 16 | 4 | 0 | 0 | 0.500000 | 5.0s |", result)
        self.assertIn("| All | Partial total | 16 | 4 | 0 | 0 | 0.500000 | 5.0s |", result)

    def test_only_the_latest_submitted_copilot_review_on_the_pinned_head_can_supply_a_hint(self):
        reviews = [[{
            "id": 1, "user": {"login": "copilot-pull-request-reviewer[bot]"}, "submitted_at": "2026-01-01",
            "body": "Needs a closer look", "html_url": "old", "commit_id": "a" * 40,
        }], [{
            "id": 2, "user": {"login": " Copilot "}, "submitted_at": "2026-01-02",
            "body": "Approval recommended", "html_url": "latest", "commit_id": "a" * 40,
        }, {
            "id": 3, "user": {"login": "contributor"}, "submitted_at": "2026-01-03",
            "body": "Needs a closer look", "html_url": "human", "commit_id": "a" * 40,
        }, {
            "id": 4, "user": {"login": "copilot[bot]"}, "submitted_at": None,
            "body": "Needs a closer look", "html_url": "pending", "commit_id": "a" * 40,
        }, {
            "id": 5, "user": {"login": "copilot[bot]"}, "submitted_at": "2026-01-04",
            "body": "Needs a closer look", "html_url": "after-push", "commit_id": "b" * 40,
        }]]
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            with mock.patch.object(runner, "gh_json", side_effect=[reviews, [[]]]) as api:
                self.assertEqual(runner.closer_look_context("org/repo", 123, bundle, "a" * 40), "")
                self.assertIn("/reviews/2/comments?", api.call_args.args[0][-1])
            with mock.patch.object(runner, "gh_json", side_effect=[reviews, [[{
                "body": "Needs a closer look", "html_url": "inline",
            }]]]):
                self.assertEqual(
                    runner.closer_look_context("org/repo", 123, bundle, "a" * 40),
                    ", including Needs a closer look inline",
                )

    def test_all_copilot_reviewer_logins_are_recognized(self):
        for login in ("Copilot", "copilot[bot]", "copilot-pull-request-reviewer", "copilot-pull-request-reviewer[bot]"):
            with self.subTest(login=login):
                review = {"user": {"login": login}, "submitted_at": "2026-01-01", "commit_id": "a" * 40}
                self.assertEqual(runner.latest_copilot_review([[review]], "a" * 40), review)

    def test_suggestion_limit_counts_green_lines_against_the_committed_blob(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

            def git(*args: str) -> str:
                return common.run(["git", *args], cwd=checkout, env=env).stdout.strip()

            git("init", "--quiet", "--template=")
            source = checkout / "example.txt"
            source.write_bytes(b"unchanged\rcontinuation\nbefore\n")
            git("add", "example.txt")
            git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "--quiet", "-m", "Fixture")
            head = git("rev-parse", "HEAD")
            source.write_text("scratch edit\nbefore\n", encoding="utf-8")

            scope = {"example.txt": {"hunks": [(1, 2)], "changed_lines": [2]}}
            metadata = {"number": 123, "base": {"sha": "base"}, "head": {"sha": head}}
            for added in (14, 15):
                with self.subTest(added=added):
                    replacement = "unchanged\rcontinuation\n" + "new\n" * added
                    result = prepare.prepare_review({
                        "body": "Review summary",
                        "comments": [{
                            "kind": "simplification", "path": "example.txt",
                            "start_line": 1, "line": 2, "finding": "Simpler code. Update the import.",
                            "why": "One branch is enough.", "suggestion": replacement,
                        }],
                    }, checkout, scope, metadata)
                    review = result["review"]
                    self.assertNotIn("event", review)
                    self.assertEqual(review["commit_id"], head)
                    body = "**Simplification:** Simpler code. Update the import.\n\n**Why:** One branch is enough."
                    if added == 14:
                        body += "\n\n```suggestion\n" + replacement + "```"
                    self.assertEqual(review["comments"][0]["body"], body)

    def test_plain_comment_does_not_read_source(self):
        with mock.patch.object(prepare, "run") as git:
            result = prepare.prepare_review(
                {"body": "Review summary", "comments": [{
                    "kind": "review", "path": "example.txt", "line": 2, "finding": "A finding", "why": "Evidence",
                }]},
                Path("source"),
                {"example.txt": {"hunks": [(1, 2)], "changed_lines": [2]}},
                {"number": 123, "base": {"sha": "base"}, "head": {"sha": "head"}},
            )
        git.assert_not_called()
        self.assertEqual(result["review"]["comments"], [
            {"path": "example.txt", "line": 2, "side": "RIGHT", "body": "**Finding:** A finding\n\n**Why:** Evidence"},
        ])

    def test_findings_publish_directly_against_the_reviewed_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review-result.json"
            review = {
                "commit_id": "a" * 40,
                "body": "One finding.",
                "comments": [{
                    "path": "example.txt", "line": 4, "side": "RIGHT", "start_line": 2, "start_side": "RIGHT",
                    "body": "A finding",
                }],
            }
            write_json(path, {"repository": "org/repo", "pr": 123, "base_sha": "base", "review": review})

            def submit(args):
                self.assertEqual(args[:5], ["api", "repos/org/repo/pulls/123/reviews", "--method", "POST", "--input"])
                self.assertEqual(json.loads(Path(args[5]).read_text(encoding="utf-8")), {
                    **review, "body": post.EXPERIMENT_NOTICE, "event": "COMMENT",
                })
                return {"html_url": "https://example.test/review"}

            with (
                mock.patch.object(post, "gh_json", side_effect=submit) as api,
                mock.patch.object(post, "progress") as log,
            ):
                post.publish_result("org/repo", 123, path)
            api.assert_called_once()
            log.assert_called_once_with("Published review https://example.test/review")

    def test_empty_review_names_the_reviewed_commit_in_the_top_level_comment(self):
        commit_id = "a" * 40
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review-result.json"
            write_json(path, {
                "repository": "org/repo", "pr": 123, "base_sha": "base",
                "review": {"commit_id": commit_id, "comments": []},
            })
            with mock.patch.object(post, "gh_json", return_value={"html_url": "https://example.test"}) as api:
                post.publish_result("org/repo", 123, path)
            api.assert_called_once_with(
                ["api", "-X", "POST", "repos/org/repo/issues/123/comments", "-f",
                 f"body={post.EXPERIMENT_NOTICE}\n\nNo findings to report for commit `{commit_id}`."]
            )

    def test_publisher_rejects_result_for_another_repository_or_pr(self):
        for repo, pr in (("other/repo", 123), ("org/repo", 456)):
            with self.subTest(repo=repo, pr=pr), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "result.json"
                write_json(path, {"repository": repo, "pr": pr})
                with (
                    mock.patch.object(post, "gh_json") as api,
                    self.assertRaisesRegex(RuntimeError, "different PR"),
                ):
                    post.publish_result("org/repo", 123, path)
                api.assert_not_called()

    def test_publisher_rejects_a_result_from_a_different_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            write_json(path, {
                "repository": "org/repo", "pr": 123, "base_sha": "b" * 40,
                "review": {"commit_id": "a" * 40, "comments": []},
            })
            with mock.patch.object(post, "gh_json") as api:
                for head, base, error in (
                    ("c" * 40, "b" * 40, "requested PR head"),
                    ("a" * 40, "c" * 40, "requested base SHA"),
                ):
                    with self.subTest(head=head, base=base), self.assertRaisesRegex(ValueError, error):
                        post.publish_result("org/repo", 123, path, expected_head=head, expected_base=base)
                api.assert_not_called()

    def test_publisher_does_not_post_without_a_full_commit_sha(self):
        for review in ({"comments": []}, {"commit_id": None, "comments": []}, {"commit_id": "abc123", "comments": []}):
            with self.subTest(review=review), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "result.json"
                write_json(path, {"repository": "org/repo", "pr": 123, "review": review})
                with (
                    mock.patch.object(post, "gh_json") as api,
                    self.assertRaisesRegex(ValueError, "full commit SHA"),
                ):
                    post.publish_result("org/repo", 123, path)
                api.assert_not_called()

    def test_post_command_fails_without_retry_when_github_rejects_the_review(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            write_json(path, {
                "repository": "org/repo", "pr": 123, "base_sha": "b" * 40,
                "review": {"commit_id": "a" * 40, "comments": [{"path": "example.txt", "line": 2, "body": "A finding"}]},
            })
            with (
                mock.patch("sys.argv", ["review.py", "org/repo", "123", "post", str(path)]),
                mock.patch.dict(os.environ, {"PR_REVIEW_REQUEST": "auto", "PR_HEAD": "a" * 40, "PR_BASE": "b" * 40}),
                mock.patch.object(post, "gh_json", side_effect=subprocess.CalledProcessError(1, ["gh", "api"])) as api,
                self.assertRaisesRegex(SystemExit, "Review failed"),
            ):
                runner.main()
            api.assert_called_once()

    def test_windows_subprocess_uses_no_window(self):
        with (
            mock.patch.object(common.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
            mock.patch.object(common.subprocess, "run") as run,
        ):
            common.run(["copilot", "--version"])
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)


if __name__ == "__main__":
    unittest.main()
