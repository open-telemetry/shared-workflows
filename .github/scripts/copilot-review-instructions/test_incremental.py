import asyncio
import json
import os
import unittest
from contextlib import closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from archive import Archive
from draft_checkout import DraftCheckout
from generate_instructions import candidate
from github_data import DataError, GitHubError, blob_url
from model_trace import ModelTrace
from publish_instructions import apply_draft, evidence_comments, pr_body, publish
from review_instructions import (
    ASTRA_PATCH_NAME, AUTHORING_GUIDE, AUTHORING_INSTRUCTIONS, ROOT_INSTRUCTIONS, Snapshot, archived_examples, git,
)
from scorecard import main as scorecard_main
from test_scorecard import git_at


REPO = "open-telemetry/example"
REVIEW = f"https://github.com/{REPO}/pull/1#discussion_r1"
WORKFLOW = ".github/workflows/test.yml"
TEST = "tests/test_runner.py"
ASTRA = "gpt-6.3-astra"
OPUS = "claude-opus-5.5"
DOC = "Findings include only verified fixes."
AUDIT = "A reader could count closed reviews without verified fixes and overstate the report; require verified fixes."
APPROVE_ALL = object()


class FakeSession:
    def __init__(self, config, steps):
        self.session_id = config["session_id"]
        self.config = config
        self.checkout = Path(config["working_directory"])
        self.evidence = self.checkout.parent / "evidence"
        self.steps = iter(steps)
        self.turns = []
        self.timeouts = []
        self.aborted = False
        self.closed = False

    def read_evidence(self, name):
        return json.loads((self.evidence / name).read_text(encoding="utf-8"))

    def write(self, path, text):
        (self.checkout / path).write_text(text, encoding="utf-8", newline="")

    def on(self, handler):
        self.handler = handler
        return lambda: None

    async def send_and_wait(self, prompt, *, client_turn_id, timeout):
        self.turns.append(client_turn_id)
        self.timeouts.append(timeout)
        response = await next(self.steps)(self, prompt)
        return SimpleNamespace(data=SimpleNamespace(content=response if isinstance(response, str)
                                                   else json.dumps(response)))

    async def abort(self):
        self.aborted = True

    async def disconnect(self):
        self.closed = True


@contextmanager
def sdk_drafts(astra, opus):
    sessions = {}

    async def create_session(**config):
        model = config["model"]
        if model in sessions:
            raise AssertionError("Negotiation opened a new session")
        sessions[model] = FakeSession(config, astra if model == ASTRA else opus)
        return sessions[model]

    async def stop():
        assert all(session.closed for session in sessions.values())

    client = SimpleNamespace(create_session=create_session, stop=stop)
    fake_sdk = {"copilot": SimpleNamespace(PermissionHandler=SimpleNamespace(approve_all=APPROVE_ALL))}
    with (patch("generate_instructions.create_sdk_client", return_value=(client, Mock(), (TimeoutError,))),
          patch.dict("sys.modules", fake_sdk),
          patch.object(ModelTrace, "turn_context", return_value=nullcontext())):
        yield sessions


def pinned_repo(root, files):
    path = root / "repo"
    path.mkdir()
    git_at(path, "init", "--quiet", "-b", "main")
    git_at(path, "config", "core.autocrlf", "false")
    git_at(path, "config", "user.name", "Fixture")
    git_at(path, "config", "user.email", "fixture@example.test")
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="")
    git_at(path, "add", ".")
    git_at(path, "commit", "--quiet", "-m", "Fixture")
    return Snapshot(path / ".git")


def finding(number):
    path = "runner.py"
    urls = [f"https://github.com/{REPO}/pull/{number}#discussion_r{number}",
            *(blob_url(REPO, digit * 40, path) for digit in "ab")]
    return {"path": path, "pr": number, "thread_id": f"T{number}", "urls": urls,
            "review": "Document which review findings are counted.", "change": "-addressed\n+verified"}


def skip(ident, reason, *, ci=None, simpler_change=False):
    return {"finding": ident, "reason": reason, "ci": ci or [], "simpler_change": simpler_change}


def proposal(*edits, skipped=None, reason="The edited guidance has a current use.", action="propose"):
    return {"action": action, "reason": reason, "edits": list(edits),
            **({"skipped": skipped} if skipped is not None else {})}


def edit(path, reason, *, line, side="RIGHT", **evidence):
    if "kind" in evidence:
        evidence.setdefault("problem", "Closed reviews were counted without verified fixes.")
        evidence.setdefault("change", "Count only findings with verified fixes.")
    return {"file": path, "line": line, "end_line": line, "reason": reason, "side": side, **evidence}


async def accept(_session, _prompt):
    return {"action": "accept", "reason": "The peer verified the scope and evidence."}


class AgenticInstructionTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(TemporaryDirectory())
        self.root = Path(work)
        self.output = self.root / "artifacts"
        self.enterContext(patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(self.root / "summary")}))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def draft(self, snapshot, examples=None):
        args = ["draft-instructions", "--repo", REPO, "--output-dir", str(self.output)]
        if examples is not None:
            archive = self.root / "archive.sqlite3"
            with closing(Archive(archive)):
                pass
            args += ["--incremental", "--archive", str(archive), "--window", "2026-10-04", "2026-10-05"]
        with (patch("scorecard.Snapshot.fetch", return_value=snapshot),
              patch("scorecard.archived_examples", return_value=(examples, len(examples or []))) as collect):
            status = scorecard_main(args)
        if examples is None:
            collect.assert_not_called()
        else:
            self.assertEqual(collect.call_args.args[2], [date(2026, 10, 4), date(2026, 10, 5)])
            self.assertTrue(collect.call_args.kwargs["require_complete"])
        return status

    def artifact(self):
        patch_bytes = (self.output / "copilot-instructions.patch").read_bytes()
        evidence = json.loads((self.output / "copilot-instructions.evidence.json").read_text(encoding="utf-8"))
        return patch_bytes, evidence

    def apply(self, snapshot, patch_bytes, *, incremental, revision=None, astra_patch=None):
        def local_git(*args, **kwargs):
            remote = f"https://github.com/{REPO}.git"
            return git(*(snapshot.path.parent.as_uri() if arg == remote else arg for arg in args), **kwargs)

        with patch("publish_instructions.git", side_effect=local_git):
            return apply_draft(REPO, patch_bytes, revision or snapshot.revision,
                               self.root / "publish", incremental=incremental, astra_patch=astra_patch)

    def checkout(self, snapshot, *, incremental):
        base = self.root / "original"
        snapshot.checkout(base, self.root / "original.index")
        return DraftCheckout(snapshot, base, self.root / "author", REPO, {}, incremental=incremental)

    def test_independent_drafts_exchange_patch_and_skipped_findings_then_publish_docs_only(self):
        baseline = "# Report\n\nFindings include closed reviews.\n"
        astra_doc = "Findings include confirmed resolutions."
        snapshot = pinned_repo(self.root, {"README.md": baseline,
                                           WORKFLOW: "on: pull_request\n", TEST: "assert runner('bad') == 'bad'\n"})
        astra_started, opus_started = asyncio.Event(), asyncio.Event()

        async def astra(session, prompt):
            self.assertIn(snapshot.revision, prompt)
            self.assertFalse((session.checkout / ".git").exists())
            session.write("README.md", "# Report\n\n" + astra_doc + "\n")
            astra_started.set()
            await asyncio.wait_for(opus_started.wait(), 2)
            self.assertEqual([row["id"] for row in session.read_evidence("findings.json")], ["F1", "F2"])
            self.assertEqual((session.checkout / "README.md").read_text(encoding="utf-8"), "# Report\n\n" + astra_doc + "\n")
            return proposal(edit("README.md", "Describe the resolved findings.", line=3, kind="docs",
                                 findings=["F1"], audit_example=AUDIT, context=[]),
                            skipped=[skip("F2", "Already enforced.")])

        async def opus(session, prompt):
            self.assertIn(snapshot.revision, prompt)
            opus_started.set()
            await asyncio.wait_for(astra_started.wait(), 2)
            self.assertEqual([row["id"] for row in session.read_evidence("findings.json")], ["F1", "F2"])
            self.assertEqual((session.checkout / "README.md").read_text(encoding="utf-8"), baseline)
            self.assertIn("assert runner", (session.checkout / TEST).read_text(encoding="utf-8"))
            session.write("README.md", "# Report\n\n" + DOC + "\n")
            return opus_proposal(WORKFLOW, TEST)

        def opus_proposal(workflow, check):
            reference = {"path": TEST, "line": 1, "snippet": "assert runner"}
            proposed = edit("README.md", "Clarify what the report counts.", line=3, kind="docs",
                            findings=["F1"], audit_example=AUDIT, context=[reference], confidence="high")
            skipped = skip("F2", "PR checks reject the incorrect result.", ci=[{
                "requirement": "Preserve the rejected input.",
                "workflow": workflow, "check": check, "confidence": "high",
            }])
            return dict(proposal(proposed, skipped=[dict(skipped, confidence="high")]), confidence="high")

        async def opus_repair(session, prompt):
            self.assertIn("malformed pinned evidence reference", prompt)
            self.assertEqual((session.checkout / "README.md").read_text(encoding="utf-8"), "# Report\n\n" + DOC + "\n")
            return opus_proposal({"path": WORKFLOW, "line": 1}, {"path": TEST, "line": 1})

        async def astra_peer(session, _prompt):
            self.assertEqual((session.checkout / "README.md").read_text(encoding="utf-8"), "# Report\n\n" + DOC + "\n")
            self.assertIn("+" + DOC, (session.evidence / "peer.patch").read_text(encoding="utf-8"))
            peer = session.read_evidence("peer.json")
            self.assertNotIn("confidence", peer)
            self.assertNotIn("confidence", peer["edits"][0])
            self.assertEqual(peer["edits"][0]["context"], [{"path": TEST, "line": 1}])
            self.assertEqual(peer["skipped"], [skip("F2", "PR checks reject the incorrect result.", ci=[{
                "requirement": "Preserve the rejected input.",
                "workflow": {"path": WORKFLOW, "line": 1}, "check": {"path": TEST, "line": 1},
            }])])
            self.assertIn("+" + astra_doc, (session.evidence / "previous.patch").read_text(encoding="utf-8"))
            return {"action": "accept", "reason": "The current Findings paragraph is the right home.",
                    "confidence": "high"}

        with (patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "synthetic-test-canary"}),
              sdk_drafts([astra, astra_peer], [opus, opus_repair]) as sessions):
            self.assertEqual(self.draft(snapshot, [finding(1), finding(2)]), 0)
            self.assertEqual([len(sessions[model].turns) for model in (ASTRA, OPUS)], [2, 2])
            for session in sessions.values():
                self.assertEqual(session.config["reasoning_effort"], "high")
                self.assertEqual(session.timeouts, [float("inf"), float("inf")])
                self.assertNotIn("tools", session.config)
                self.assertNotIn("bash", session.config["available_tools"])
                self.assertFalse(session.config["enable_config_discovery"])
                self.assertIs(session.config["on_permission_request"], APPROVE_ALL)
                self.assertTrue(session.closed)
            session = sessions[ASTRA]
            check_result = session.config["hooks"]["on_post_tool_use"]
            self.assertEqual(asyncio.run(check_result({"toolResult": {"textResultForLlm": "synthetic-test-canary"}},
                                                      {}))["modifiedResult"]["resultType"], "failure")
        patch_bytes, data = self.artifact()
        self.assertEqual(data["resolution"], "agreement")
        self.assertFalse((self.output / ASTRA_PATCH_NAME).exists())
        self.assertEqual(data["skipped"][0]["ci"][0]["check"], f"{blob_url(REPO, snapshot.revision, TEST)}#L1")
        self.assertIn(f"| draft repair | {OPUS} |", (self.root / "summary").read_text(encoding="utf-8"))
        directory, commit = self.apply(snapshot, patch_bytes, incremental=True)
        self.assertEqual(git("rev-parse", f"{commit}^", git_dir=directory).strip(), snapshot.revision)
        self.assertEqual(git("show", f"{commit}:README.md", git_dir=directory), "# Report\n\n" + DOC + "\n")
        gh = Mock()
        evidence_comments(gh, REPO, 1, commit, snapshot.revision, directory, data["edits"])
        self.assertEqual(gh.write.call_args.args[2]["body"],
                         f"Evidence for this change:\n\nClarify what the report counts.\n\n- {REVIEW}")

    def test_citation_repair_is_bounded_and_still_checks_pinned_lines(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n",
                                           WORKFLOW: "on: pull_request\n", TEST: "assert runner()\n"})

        def with_check(check):
            async def step(_session, _prompt):
                return proposal(skipped=[skip("F1", "Already enforced.", ci=[{
                    "requirement": "The runner succeeds.", "workflow": {"path": WORKFLOW, "line": 1},
                    "check": check,
                }])])
            return step

        async def valid(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")])

        for check, error in [
            (TEST, "Invalid pinned evidence reference fields"),
            ({"path": TEST, "line": 2}, "valid line from the pinned checkout"),
        ]:
            with (self.subTest(check=check), redirect_stderr(StringIO()) as logs,
                  sdk_drafts([valid], [with_check(TEST), with_check(check)]) as sessions):
                self.assertEqual(self.draft(snapshot, [finding(1)]), 1)
                self.assertEqual(len(sessions[OPUS].turns), 2)
                self.assertIn(error, logs.getvalue())
                self.assertFalse((self.output / "copilot-instructions.patch").exists())

    def test_update_body_carries_retained_evidence_and_change_instead_of_doc_notes(self):
        snapshot = pinned_repo(self.root, {"README.md": "Findings include closed reviews.\n"})

        async def draft(session, _prompt):
            session.write("README.md", DOC + "\n")
            return proposal(edit("README.md", "Clarify what counts.", line=1, kind="docs",
                                 findings=["F1"], audit_example=AUDIT, context=[]), skipped=[
                skip("F2", "The registry cache workaround may be removable instead of documented.",
                     simpler_change=True),
                skip("F3", "The existing docs already explain this."),
            ])

        with sdk_drafts([draft, accept], [draft]):
            self.assertEqual(self.draft(snapshot, [finding(1), finding(2), finding(3)]), 0)
        _, data = self.artifact()
        self.assertEqual(data["edits"][0]["audit_example"], AUDIT)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "42"}):
            body = pr_body(data, incremental=True)
        self.assertIn(f"- README.md: Closed reviews were counted without verified fixes. "
                      f"Count only findings with verified fixes. [review]({REVIEW}).", body)
        self.assertIn("### May be simpler to change than to document\n\n"
                      "- The registry cache workaround may be removable instead of documented. "
                      f"[review](https://github.com/{REPO}/pull/2#discussion_r2).", body)
        self.assertNotIn("/pull/3", body)
        self.assertEqual(sum(line.startswith("- README.md:") for line in body.splitlines()), 1)

    def test_update_evidence_repair_is_bounded_for_docs_and_comments(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})
        for kind, path in [("docs", "README.md"), ("comment", "runner.py")]:
            for repaired_audit, status in [(AUDIT, 0), (None, 1)]:
                async def invalid(session, _prompt):
                    session.write(path, "# " + DOC + "\n")
                    return proposal(edit(path, "Explain verified fixes.", line=1, kind=kind,
                                         findings=["F1"], audit_example=None, context=[]), skipped=[])

                async def repair(session, prompt):
                    self.assertIn("Invalid realistic audit example", prompt)
                    self.assertIn(path, (session.evidence / "actual.patch").read_text(encoding="utf-8"))
                    return proposal(edit(path, "Explain verified fixes.", line=1, kind=kind,
                                         findings=["F1"], audit_example=repaired_audit, context=[]), skipped=[])

                async def unchanged(_session, _prompt):
                    return proposal(skipped=[skip("F1", "Already documented.")])

                async def retain(session, _prompt):
                    session.write(path, "# " + DOC + "\n")
                    return proposal(edit(path, "Explain verified fixes.", line=1, kind=kind,
                                         findings=["F1"], audit_example=AUDIT, context=[]), skipped=[])

                with self.subTest(kind=kind, repaired=repaired_audit is not None), \
                        sdk_drafts([invalid, repair, retain], [unchanged, accept]) as sessions:
                    self.assertEqual(self.draft(snapshot, [finding(1)]), status)
                    self.assertEqual(len(sessions[ASTRA].turns), 3 if status == 0 else 2)
                    self.assertEqual((self.output / "copilot-instructions.patch").exists(), status == 0)

    def test_update_requires_problem_change_and_audit_for_every_edit_kind(self):
        snapshot = pinned_repo(self.root, {ROOT_INSTRUCTIONS: "Check verified fixes.\n", "README.md": "Report.\n",
                                           "runner.py": "# Report.\n"})
        workspace = self.checkout(snapshot, incremental=True)
        workspace.findings = {"F1": finding(1)}
        for kind, path in [("instruction", ROOT_INSTRUCTIONS), ("docs", "README.md"), ("comment", "runner.py")]:
            row = edit(path, "Check verified fixes.", line=1, kind=kind, findings=["F1"],
                       audit_example=AUDIT, context=[{"path": ROOT_INSTRUCTIONS, "line": 1}])
            changes = {path: "# " + DOC + "\n"}
            self.assertEqual(candidate(workspace, proposal(row, skipped=[]), changes).edits[0]["audit_example"], AUDIT)
            for field in ("problem", "change", "audit_example"):
                for value in (None, "", " "):
                    with self.subTest(kind=kind, field=field, value=value), self.assertRaises(DataError):
                        candidate(workspace, proposal(dict(row, **{field: value}), skipped=[]), changes)
                missing = dict(row)
                del missing[field]
                with self.subTest(kind=kind, missing=field), self.assertRaisesRegex(DataError, "Invalid edit fields"):
                    candidate(workspace, proposal(missing, skipped=[]), changes)
        with self.assertRaisesRegex(DataError, "boolean simpler_change"):
            candidate(workspace, proposal(skipped=[skip("F1", "Remove a workaround.", simpler_change="true")]), {})

    def test_edit_evidence_repair_uses_the_captured_patch(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n", "notes.md": "Existing notes.\n"})
        actual = edit("README.md", "Clarify the report.", line=1, kind="docs", findings=["F1"],
                      audit_example=AUDIT, context=[])
        unapplied = edit("notes.md", "Clarify the notes.", line=1, kind="docs", findings=["F2"],
                         audit_example=AUDIT, context=[])

        async def unchanged(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented."), skip("F2", "Already documented.")])

        def invalid(*edits, skipped):
            async def first(session, _prompt):
                session.write("README.md", DOC + "\n")
                return proposal(*edits, skipped=skipped)
            return first

        for first, diagnostic in [
            (invalid(actual, unapplied, skipped=[]), "Edit evidence must refer to a changed draft file"),
            (invalid(skipped=[skip("F1", "No edit reported."), skip("F2", "No edit reported.")]),
             "Every changed file needs edit evidence"),
            (invalid(actual, skipped=[]), "The proposal did not account for these review findings: F2."),
        ]:
            async def repair(session, prompt):
                self.assertIn(diagnostic, prompt)
                patch = (session.evidence / "actual.patch").read_bytes()
                self.assertIn(b"+++ b/README.md", patch)
                self.assertNotIn(b"notes.md", patch)
                return proposal(actual, skipped=[skip("F2", "The edit did not land.")])

            with self.subTest(diagnostic=diagnostic), sdk_drafts([unchanged, accept], [first, repair]) as sessions:
                self.assertEqual(self.draft(snapshot, [finding(1), finding(2)]), 0)
                self.assertEqual(len(sessions[OPUS].turns), 2)
            patch, data = self.artifact()
            self.assertIn(f"+{DOC}\n".encode(), patch)
            self.assertEqual([row["file"] for row in data["edits"]], ["README.md"])
            self.assertEqual([row["finding"] for row in data["skipped"]], ["F2"])

    def test_update_allows_one_finding_to_support_multiple_edits(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n", "runner.py": "# Existing comment.\n"})
        workspace = self.checkout(snapshot, incremental=True)
        workspace.findings = {"F1": finding(1), "F2": finding(2)}
        readme = edit("README.md", "Clarify the report.", line=1, kind="docs", findings=["F1"],
                      audit_example=AUDIT, context=[])
        comment = edit("runner.py", "Clarify the count.", line=1, kind="comment", findings=["F1"],
                       audit_example=AUDIT, context=[])
        changes = {"README.md": DOC + "\n", "runner.py": "# " + DOC + "\n"}
        skipped = skip("F2", "Already documented.")
        selected = candidate(workspace, proposal(readme, comment, skipped=[skipped]), changes)
        self.assertEqual([(row["file"], row["sources"]) for row in selected.edits], [
            (path, [{"finding": "F1", "urls": finding(1)["urls"]}]) for path in changes
        ])
        self.assertEqual([row["finding"] for row in selected.skipped], ["F2"])

        for reply, diagnostic in [
            (proposal(dict(readme, findings=["F1", "F1"]), comment, skipped=[skipped]), "at most once per edit"),
            (proposal(readme, comment, skipped=[skip("F1", "No edit needed."), skipped]), "both addressed and skipped"),
            (proposal(readme, comment, skipped=[skipped, dict(skipped)]), "skipped more than once"),
            (proposal(dict(readme, findings=["F3"]), comment, skipped=[skipped]), "only supplied finding IDs"),
        ]:
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(DataError, diagnostic):
                candidate(workspace, reply, changes)

    def test_edit_evidence_repair_cannot_change_the_checkout_or_retry_again(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n", "notes.md": "Existing notes.\n"})
        claimed = edit("notes.md", "Clarify the notes.", line=1, kind="docs", findings=["F1"],
                       audit_example=AUDIT, context=[])

        async def invalid(_session, _prompt):
            return proposal(claimed, skipped=[])

        async def mutate(session, _prompt):
            session.write("notes.md", DOC + "\n")
            return proposal(claimed, skipped=[])

        async def omit(_session, _prompt):
            return proposal(skipped=[])

        async def valid(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")])

        async def malformed(_session, _prompt):
            return '{"action": "propose",'

        async def change_action(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")], action="discard")

        for repair, diagnostic in [
            (invalid, "Edit evidence must refer to a changed draft file"),
            (mutate, "Evidence repair must keep the original action and draft changes"),
            (omit, "The proposal did not account for these review findings: F1"),
            (malformed, "Expecting property name enclosed in double quotes"),
            (change_action, "Evidence repair must keep the original action and draft changes"),
        ]:
            with (self.subTest(repair=repair.__name__), redirect_stderr(StringIO()) as logs,
                  sdk_drafts([invalid, repair], [valid]) as sessions):
                self.assertEqual(self.draft(snapshot, [finding(1)]), 1)
                self.assertEqual(len(sessions[ASTRA].turns), 2)
                self.assertIn(f"Instruction draft stopped: {diagnostic}", logs.getvalue())
                self.assertFalse(self.output.exists())

    def test_malformed_json_repair_uses_the_captured_patch_without_inferring_action(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})

        async def unchanged(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")])

        async def malformed(session, _prompt):
            session.write("README.md", DOC + "\n")
            return '{"action": "discard", "reason": "unparsed-response-canary",'

        async def repair(session, prompt):
            self.assertIn("Expecting property name enclosed in double quotes at line 1, column", prompt)
            self.assertIn("Keep the checkout unchanged", prompt)
            self.assertNotIn("unparsed-response-canary", prompt)
            self.assertIn(f"+{DOC}\n".encode(), (session.evidence / "actual.patch").read_bytes())
            return proposal(edit("README.md", "Clarify the report.", line=1, kind="docs", findings=["F1"],
                                 audit_example=AUDIT, context=[]), skipped=[])

        with (redirect_stderr(StringIO()) as logs,
              sdk_drafts([unchanged, accept], [malformed, repair]) as sessions):
            self.assertEqual(self.draft(snapshot, [finding(1)]), 0)
            self.assertEqual(len(sessions[OPUS].turns), 2)
            self.assertNotIn("unparsed-response-canary", logs.getvalue())
        patch_bytes, evidence = self.artifact()
        self.assertIn(f"+{DOC}\n".encode(), patch_bytes)
        self.assertEqual(evidence["edits"][0]["file"], "README.md")
        self.assertIn(f"| draft repair | {OPUS} |", (self.root / "summary").read_text(encoding="utf-8"))

    def test_malformed_json_repair_is_bounded_and_revalidates_the_decision(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})

        async def malformed(session, _prompt):
            session.write("README.md", DOC + "\n")
            return '{"reason": "unparsed-response-canary",'

        async def invalid_evidence(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")])

        async def invalid_citation(_session, _prompt):
            return proposal(edit("README.md", "Clarify the report.", line=1, kind="docs", findings=["F1"],
                                 audit_example=AUDIT, context=["README.md"]), skipped=[])

        async def mutate(session, _prompt):
            session.write("README.md", "Different patch.\n")
            return proposal(edit("README.md", "Clarify the report.", line=1, kind="docs", findings=["F1"],
                                 audit_example=None, context=[]), skipped=[])

        async def invalid_action(_session, _prompt):
            return {"action": "accept", "reason": "No peer to accept."}

        async def unsafe(_session, _prompt):
            return '{"action":"propose","reason":"\\u0073ynthetic-test-canary","edits":[],"skipped":[]}'

        async def valid(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")])

        for repair, diagnostic in [
            (malformed, "Expecting property name enclosed in double quotes"),
            (invalid_evidence, "Every changed file needs edit evidence"),
            (invalid_citation, "Invalid pinned evidence reference fields"),
            (mutate, "Evidence repair must keep the original action and draft changes"),
            (invalid_action, "did not provide the requested draft decision"),
            (unsafe, "The draft decision failed the public-data check"),
        ]:
            with (self.subTest(repair=repair.__name__), redirect_stderr(StringIO()) as logs,
                  patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "synthetic-test-canary"}),
                  sdk_drafts([malformed, repair], [valid]) as sessions):
                self.assertEqual(self.draft(snapshot, [finding(1)]), 1)
                self.assertEqual(len(sessions[ASTRA].turns), 2)
                self.assertIn(diagnostic, logs.getvalue())
                self.assertNotIn("unparsed-response-canary", logs.getvalue())
                self.assertNotIn("synthetic-test-canary", logs.getvalue())
                self.assertFalse(self.output.exists())

    def test_unsafe_malformed_json_is_not_repaired(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})

        async def unsafe(_session, _prompt):
            return '{"reason": "synthetic-test-canary",'

        async def valid(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")])

        with (redirect_stderr(StringIO()) as logs,
              patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "synthetic-test-canary"}),
              sdk_drafts([unsafe], [valid]) as sessions):
            self.assertEqual(self.draft(snapshot, [finding(1)]), 1)
            self.assertEqual(len(sessions[ASTRA].turns), 1)
            self.assertIn("The draft reply failed the public-data check", logs.getvalue())
            self.assertNotIn("synthetic-test-canary", logs.getvalue())
            self.assertFalse(self.output.exists())

    def test_large_draft_decision_preserves_long_explanations(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})
        reason = ("The existing check already covers this case. " * 5_000).strip()

        async def draft(_session, _prompt):
            return proposal(skipped=[skip("F1", reason)])

        with sdk_drafts([draft, accept], [draft]):
            self.assertEqual(self.draft(snapshot, [finding(1)]), 0)
        patch_bytes, evidence = self.artifact()
        self.assertEqual(patch_bytes, b"")
        self.assertEqual(evidence["skipped"][0]["reason"], reason)

    def test_opus_explicitly_discards_after_bounded_negotiation(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})

        def propose(text):
            async def step(session, _prompt):
                session.write("README.md", text + "\n")
                return proposal(edit("README.md", text, line=1, kind="docs", findings=["F1"],
                                     audit_example=AUDIT, context=[]), skipped=[])
            return step

        async def discard(session, prompt):
            self.assertIn('action "discard"', prompt)
            self.assertEqual((session.checkout / "README.md").read_text(encoding="utf-8"), "Astra text.\n")
            return proposal(skipped=[skip("F1", "The README already explains this.")],
                            reason="Neither candidate adds useful guidance.", action="discard")

        with sdk_drafts([propose("Astra text.")] * 3, [propose("Opus text.")] * 2 + [discard]) as sessions:
            self.assertEqual(self.draft(snapshot, [finding(1)]), 0)
            self.assertEqual([len(sessions[model].turns) for model in (ASTRA, OPUS)], [3, 3])
        patch_bytes, data = self.artifact()
        self.assertEqual(patch_bytes, b"")
        self.assertFalse((self.output / ASTRA_PATCH_NAME).exists())
        self.assertTrue(data["generation_complete"])
        self.assertEqual((data["resolution"], data["reason"]), ("opus", "Neither candidate adds useful guidance."))
        self.assertEqual(data["turns"][-1]["action"], "select")
        with patch("publish_instructions.GitHub") as gh:
            gh.return_value.public.return_value = {"archived": False, "disabled": False, "default_branch": "main"}
            publish("example", self.output, dry_run=False, incremental=True)
            gh.return_value.write.assert_not_called()

    def test_disagreement_records_sols_last_proposal_but_only_opus_selection_in_final_diff(self):
        files = {"README.md": "Existing prose.\n", "notes.md": "Existing notes.\n"}
        snapshot = pinned_repo(self.root, files)

        def propose(path, text, *, action="propose"):
            async def step(session, _prompt):
                for name, content in files.items():
                    session.write(name, text if name == path else content)
                return proposal(edit(path, "Clarify the existing docs.", line=1, kind="docs", findings=["F1"],
                                     audit_example=AUDIT, context=[]), action=action, skipped=[])
            return step

        with sdk_drafts(
            [propose("notes.md", f"Astra proposal {index}.\n") for index in range(1, 4)],
            [propose("README.md", "Opus draft.\n")] * 2
            + [propose("README.md", "Opus selection.\n", action="select")],
        ):
            self.assertEqual(self.draft(snapshot, [finding(1)]), 0)

        patch_bytes, data = self.artifact()
        self.assertEqual(data["resolution"], "opus")
        astra_patch = (self.output / ASTRA_PATCH_NAME).read_bytes()
        self.assertEqual(data["astra_patch_sha256"], data["turns"][-2]["patch"])
        directory, commit = self.apply(snapshot, patch_bytes, incremental=True, astra_patch=astra_patch)
        parent = git("rev-parse", f"{commit}^", git_dir=directory).strip()
        self.assertEqual(git("rev-parse", f"{parent}^", git_dir=directory).strip(), snapshot.revision)
        self.assertEqual(git("show", f"{parent}:notes.md", git_dir=directory), "Astra proposal 3.\n")
        self.assertEqual(git("show", f"{commit}:notes.md", git_dir=directory), "Existing notes.\n")
        self.assertEqual(git("show", f"{commit}:README.md", git_dir=directory), "Opus selection.\n")
        self.assertEqual(git("diff", "--name-only", snapshot.revision, commit, git_dir=directory), "README.md\n")

    def test_accepting_a_modified_patch_is_incomplete_even_after_a_previous_success(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})
        with patch("generate_instructions.create_sdk_client") as client:
            self.assertEqual(self.draft(snapshot, []), 0)
            client.assert_not_called()
        self.assertEqual(self.artifact()[0], b"")

        async def first(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")])

        async def contradict(session, _prompt):
            session.write("README.md", "Changed prose.\n")
            return {"action": "accept", "reason": "Looks good."}

        with sdk_drafts([first, contradict], [first]):
            self.assertEqual(self.draft(snapshot, [finding(1)]), 1)
        self.assertFalse((self.output / "copilot-instructions.patch").exists())
        self.assertFalse((self.output / "copilot-instructions.evidence.json").exists())
        self.assertIn("The draft did not finish", (self.root / "summary").read_text(encoding="utf-8"))

    def test_failed_required_model_does_not_become_a_completed_noop(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})

        async def first(_session, _prompt):
            return proposal(skipped=[skip("F1", "Already documented.")])

        async def timeout(_session, _prompt):
            raise TimeoutError

        with sdk_drafts([first], [timeout]) as sessions:
            self.assertEqual(self.draft(snapshot, [finding(1)]), 1)
            self.assertTrue(sessions[OPUS].aborted)
        self.assertFalse(self.output.exists())

    def test_turn_events_reject_failed_or_substituted_replies(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})

        def usage(**fields):
            return "assistant.usage", {"model": OPUS, "content_filter_triggered": False, "finish_reason": "stop",
                                       **fields}

        cases = {
            "error": (("session.error", {}), 1),
            "aborted": (("session.idle", {"aborted": True}), 1),
            "filtered": (usage(content_filter_triggered=True), 1),
            "truncated": (usage(finish_reason="length"), 1),
            "refused": (usage(finish_reason="refusal"), 1),
            "substituted": (usage(model="claude-sonnet-5"), 1),
            "requested model": (usage(), 0),
        }
        for name, ((kind, data), status) in cases.items():
            async def emit(session, _prompt, kind=kind, data=data):
                session.handler(SimpleNamespace(agent_id=None, type=SimpleNamespace(value=kind),
                                                data=SimpleNamespace(**data)))
                return proposal(skipped=[skip("F1", "Already documented.")])

            async def first(_session, _prompt):
                return proposal(skipped=[skip("F1", "Already documented.")])

            with self.subTest(name), sdk_drafts([first, accept], [emit]):
                self.assertEqual(self.draft(snapshot, [finding(1)]), status)
                self.assertEqual(self.output.exists(), status == 0)

    def test_generate_prunes_only_cited_coverage_and_preserves_other_files(self):
        existing = "Require the stable ID and log version changes.\n"
        scoped = ".github/instructions/tool.instructions.md"
        snapshot = pinned_repo(self.root, {ROOT_INSTRUCTIONS: existing, scoped: "Keep the maintainer rule.\n",
                                           "AGENTS.md": "Agent guidance.\n", WORKFLOW: "on: pull_request\n",
                                           TEST: "assert response['id'] == 'stable'\n"})

        async def rewrite(session, _prompt):
            self.assertFalse((session.evidence / "findings.json").exists())
            files = [entry.relative_to(session.checkout).as_posix()
                     for entry in (session.checkout / ".github").rglob("*.md")]
            self.assertCountEqual(files, [ROOT_INSTRUCTIONS, scoped, AUTHORING_INSTRUCTIONS])
            self.assertEqual((session.checkout / ROOT_INSTRUCTIONS).read_text(encoding="utf-8"), existing)
            session.write(ROOT_INSTRUCTIONS, "- Log version changes.\n")
            return proposal(edit(ROOT_INSTRUCTIONS, "PR checks require a stable ID; logging remains unchecked.",
                                 line=1, side="LEFT", ci=[{
                                     "requirement": "The response ID is stable.",
                                     "workflow": {"path": WORKFLOW, "line": 1}, "check": {"path": TEST, "line": 1},
                                 }]))

        with (patch("scorecard.Archive", side_effect=AssertionError("Generate opened an archive")),
              sdk_drafts([rewrite, accept], [rewrite])):
            self.assertEqual(self.draft(snapshot), 0)
        patch_bytes, data = self.artifact()
        self.assertNotIn("window", data)
        self.assertNotIn("collection_complete", data)
        directory, commit = self.apply(snapshot, patch_bytes, incremental=False)
        for path, expected in [(ROOT_INSTRUCTIONS, "- Log version changes.\n"), (AUTHORING_INSTRUCTIONS, AUTHORING_GUIDE),
                               (scoped, "Keep the maintainer rule.\n"), ("AGENTS.md", "Agent guidance.\n")]:
            self.assertEqual(git("show", f"{commit}:{path}", git_dir=directory), expected)
        gh = Mock()
        evidence_comments(gh, REPO, 1, commit, snapshot.revision, directory, data["edits"])
        published = gh.write.call_args.args[2]
        self.assertEqual((published["side"], published["line"]), ("LEFT", 1))
        self.assertIn(f"{blob_url(REPO, snapshot.revision, TEST)}#L1", published["body"])

    def test_invalid_citations_and_non_instruction_generate_paths_are_rejected(self):
        snapshot = pinned_repo(self.root, {ROOT_INSTRUCTIONS: "Keep a stable response ID.\n",
                                           "AGENTS.md": "Do not change this.\n", WORKFLOW: "on: pull_request\n",
                                           TEST: "assert response['id'] == 'stable'\n"})
        workspace = self.checkout(snapshot, incremental=False)
        for path, message in [("AGENTS.md", "cannot change that path"),
                              (AUTHORING_INSTRUCTIONS, "guide cannot be changed")]:
            target = workspace.path / path
            original = target.read_bytes()
            target.write_bytes(b"Do not accept.")
            with self.subTest(path=path), self.assertRaisesRegex(DataError, message):
                workspace.capture()
            target.write_bytes(original)
        (workspace.path / ROOT_INSTRUCTIONS).write_bytes(b"")
        changes = workspace.capture()
        self.assertIsNone(changes[ROOT_INSTRUCTIONS])
        claim = {"requirement": "The response ID is stable.",
                 "workflow": {"path": WORKFLOW, "line": 1}, "check": {"path": TEST, "line": 2}}
        with self.assertRaisesRegex(DataError, "valid line from the pinned checkout"):
            candidate(workspace, proposal(edit(ROOT_INSTRUCTIONS, "Already enforced.", line=1, side="LEFT",
                                               ci=[claim])), changes)
        with self.assertRaisesRegex(DataError, "Invalid pinned evidence reference fields"):
            candidate(workspace, proposal(edit(ROOT_INSTRUCTIONS, "Already enforced.", line=1, side="LEFT",
                                               ci=[dict(claim, check={"path": TEST})])), changes)

    def test_bad_or_missing_inline_anchors_preserve_edit_evidence(self):
        snapshot = pinned_repo(self.root, {ROOT_INSTRUCTIONS: "Keep a stable response ID.\n",
                                           WORKFLOW: "on: pull_request\n", TEST: "assert response['id'] == 'stable'\n"})
        workspace = self.checkout(snapshot, incremental=False)
        (workspace.path / ROOT_INSTRUCTIONS).write_bytes(b"")
        changes = workspace.capture()
        row = {"file": ROOT_INSTRUCTIONS, "reason": "The PR check already requires a stable ID.", "ci": [{
            "requirement": "The response ID is stable.",
            "workflow": {"path": WORKFLOW, "line": 1}, "check": {"path": TEST, "line": 1},
        }]}

        for anchor in ({}, {"line": 1, "end_line": 2, "side": "LEFT"}, {"line": 1, "end_line": 1, "side": "BOTH"}):
            with self.subTest(anchor=anchor):
                with self.assertLogs(level="WARNING") if anchor else nullcontext():
                    draft = candidate(workspace, proposal(dict(row, **anchor)), changes)
                edit_evidence = draft.edits[0]
                self.assertEqual((edit_evidence["line"], edit_evidence["end_line"], edit_evidence["side"]),
                                 (None, None, "RIGHT"))
                self.assertEqual(edit_evidence["ci"][0]["check"], f"{blob_url(REPO, snapshot.revision, TEST)}#L1")
                self.assertIn(b"-Keep a stable response ID.", draft.patch)

    def test_checkout_preserves_blob_bytes_and_git_line_numbers_for_large_text(self):
        first_line = 'name = "first\u2028second"\n'
        text = first_line + "# " + "a" * 110_000 + "\nassert name"
        snapshot = pinned_repo(self.root, {TEST: text, ".gitattributes": "*.py text eol=crlf\n"})
        workspace = self.checkout(snapshot, incremental=True)
        self.assertEqual((workspace.path / TEST).read_bytes(), text.encode("utf-8"))
        self.assertEqual(workspace.reference(TEST, 3),
                         f"{blob_url(REPO, snapshot.revision, TEST)}#L3")
        self.assertEqual(workspace.capture(), {})

    def test_checkout_omits_symlinks_and_rejects_binary_changes(self):
        snapshot = pinned_repo(self.root, {"file.bin": "binary\0data"})
        link = snapshot.git("hash-object", "-w", "--stdin", binary=True, input=b"../outside.txt").decode().strip()
        git_at(snapshot.path.parent, "update-index", "--add", "--cacheinfo", f"120000,{link},symbolic-link")
        git_at(snapshot.path.parent, "commit", "--quiet", "-m", "Add a symbolic link")
        workspace = self.checkout(Snapshot(snapshot.path), incremental=True)
        self.assertNotIn("symbolic-link", {entry.name for entry in workspace.path.iterdir()})
        (workspace.path / "file.bin").unlink()
        with self.assertRaisesRegex(DataError, "Expected public UTF-8 draft text"):
            workspace.capture()

    def test_update_publisher_applies_comment_patch_to_pinned_revision(self):
        snapshot = pinned_repo(self.root, {"runner.go": "package runner\n\nvar value = 1\n"})
        content = "package runner\n\n// Callers consume the configured value.\nvar value = 1\n"
        patch_bytes = snapshot.patch({"runner.go": content}, self.root / "index")
        repo = snapshot.path.parent
        (repo / "runner.go").write_text("package runner\n\nvar value = 3\n", encoding="utf-8", newline="")
        git_at(repo, "commit", "--quiet", "-am", "Change the value on main")

        directory, commit = self.apply(snapshot, patch_bytes, incremental=True)
        self.assertEqual(git("rev-parse", f"{commit}^", git_dir=directory).strip(), snapshot.revision)
        self.assertEqual(git("show", f"{commit}:runner.go", git_dir=directory), content)
        with self.assertRaisesRegex(DataError, "non-instruction"):
            self.apply(snapshot, patch_bytes, incremental=False)
        with self.assertRaisesRegex(DataError, "Git fetch failed"):
            self.apply(snapshot, patch_bytes, incremental=True, revision="b" * 40)

    def test_missing_review_roots_are_incomplete_even_without_captured_threads(self):
        day = date(2026, 10, 4)
        archive = Mock()
        archive.pending_days.return_value = []
        archive.pull_authors.return_value = {1: ("person", "User")}
        archive.pulls.return_value = [{"number": 1, "threads": [], "missing_roots": 1}]
        kwargs = {"human": lambda _: True, "bot_pr": lambda _, kind: kind == "Bot", "require_complete": True}
        with self.assertRaisesRegex(DataError, "has missing review roots"):
            archived_examples(archive, REPO, (day, day), **kwargs)
        archive.pull_authors.return_value = {1: ("bot", "Bot")}
        self.assertEqual(archived_examples(archive, REPO, (day, day), **kwargs), ([], 0))

    def test_inline_comments_group_origins_and_fall_back_for_missing_anchors_and_failed_posts(self):
        gh = Mock()
        gh.write.side_effect = GitHubError("comment permission denied")
        rows = [{"id": f"E{index}", "file": ROOT_INSTRUCTIONS, "line": line, "end_line": line, "side": "RIGHT",
                 "sources": [{"urls": [review, "historical-fix"]}]} for index, (line, review) in enumerate(
                     [(3, REVIEW), (3, finding(2)["urls"][0]), (4, REVIEW)], 1)]
        with (patch("publish_instructions.git", return_value="@@ -3 +3 @@\n-old\n+new\n"),
              patch("builtins.print") as prints):
            evidence_comments(gh, REPO, 1, "a" * 40, "b" * 40, Path("repo.git"), rows)
        gh.write.assert_called_once()
        body = gh.write.call_args.args[2]["body"]
        self.assertIn(REVIEW, body)
        self.assertIn(finding(2)["urls"][0], body)
        self.assertNotIn("historical-fix", body)
        self.assertEqual(sum("evidence artifact" in call.args[0] for call in prints.call_args_list), 2)

    def test_inline_evidence_can_cover_the_full_rule_on_either_diff_side(self):
        original = "# Rules\n\n- Report rejects.\n  Include the field name.\n" + "".join(
            f"  Continuation {line}.\n" for line in range(8))
        snapshot = pinned_repo(self.root, {ROOT_INSTRUCTIONS: original})
        updated = original.replace("Report rejects.", "Report invalid input.").replace("name.", "path.")
        patch_bytes = snapshot.patch({ROOT_INSTRUCTIONS: updated}, self.root / "index")
        directory, commit = self.apply(snapshot, patch_bytes, incremental=True)
        ranges = (("RIGHT", 3, 5), ("LEFT", 3, 4), ("LEFT", 2, 4), ("LEFT", 4, 5), ("RIGHT", 3, 10))
        rows = [dict(edit(ROOT_INSTRUCTIONS, "Clarify the existing rule.", line=start, end_line=end, side=side,
                          sources=[{"urls": [REVIEW]}]), id=f"E{index}")
                for index, (side, start, end) in enumerate(ranges, 1)]
        gh = Mock()
        evidence_comments(gh, REPO, 1, commit, snapshot.revision, directory, rows)
        comments = [call.args[2] for call in gh.write.call_args_list]
        self.assertEqual([(row.get("start_line"), row.get("start_side"), row["line"], row["side"])
                          for row in comments], [
            (3, "RIGHT", 5, "RIGHT"),
            (3, "LEFT", 4, "LEFT"),
            (None, None, 3, "LEFT"),
            (None, None, 4, "LEFT"),
            (None, None, 3, "RIGHT"),
        ])
