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
from generate_instructions import candidate
from github_data import DataError, GitHubError, blob_url
from instruction_workspace import InstructionWorkspace
from model_trace import ModelTrace
from publish_instructions import apply_draft, evidence_comments, incremental_title, publish
from review_instructions import (
    AUTHORING_GUIDE, AUTHORING_INSTRUCTIONS, ROOT_INSTRUCTIONS, Snapshot, archived_examples, git,
)
from scorecard import main as scorecard_main
from test_scorecard import git_at


REPO = "open-telemetry/example"
REVIEW = f"https://github.com/{REPO}/pull/1#discussion_r1"
WORKFLOW = ".github/workflows/test.yml"
TEST = "tests/test_runner.py"
SOL = "gpt-6.2-sol"
OPUS = "claude-opus-5.5"
DOC = "Findings include only verified fixes."


class FakeSession:
    def __init__(self, config, steps):
        self.session_id = config["session_id"]
        self.tools = {tool.name: tool for tool in config["tools"]}
        self.config = config
        self.steps = iter(steps)
        self.turns = []
        self.aborted = False
        self.closed = False

    async def call(self, name, **arguments):
        result = await self.tools[name].handler(SimpleNamespace(arguments=arguments))
        if result.result_type != "success":
            raise DataError(result.text_result_for_llm)
        return json.loads(result.text_result_for_llm)

    def on(self, handler):
        self.handler = handler
        return lambda: None

    async def send_and_wait(self, prompt, *, client_turn_id, timeout):
        self.turns.append(client_turn_id)
        response = await next(self.steps)(self, prompt)
        return SimpleNamespace(data=SimpleNamespace(content=json.dumps(response)))

    async def abort(self):
        self.aborted = True

    async def disconnect(self):
        self.closed = True


@contextmanager
def sdk_drafts(sol, opus):
    sessions = {}

    async def create_session(**config):
        model = config["model"]
        if model in sessions:
            raise AssertionError("Negotiation opened a new session")
        sessions[model] = FakeSession(config, sol if model == SOL else opus)
        return sessions[model]

    async def stop():
        assert all(session.closed for session in sessions.values())

    client = SimpleNamespace(create_session=create_session, stop=stop)
    fake_sdk = {"copilot": SimpleNamespace(Tool=SimpleNamespace, ToolResult=lambda **values: SimpleNamespace(
        **{"result_type": "success", **values}
    )), "copilot.generated.rpc": SimpleNamespace(PermissionDecisionReject=object)}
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


def skip(ident, reason, *, ci=None):
    return {"finding": ident, "reason": reason, "ci": ci or []}


def proposal(*edits, skipped=None, reason="The edited guidance has a current use.", action="propose"):
    return {"action": action, "reason": reason, "edits": list(edits),
            **({"skipped": skipped} if skipped is not None else {})}


def edit(path, reason, *, line, side="RIGHT", **evidence):
    return {"file": path, "line": line, "end_line": line, "reason": reason, "side": side, **evidence}


async def inspect_peer(session):
    diff = await session.call("draft_diff", view="peer")
    notes = await session.call("peer_decisions")
    return diff["text"], notes["items"]


async def accept(session, _prompt):
    await inspect_peer(session)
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

    def apply(self, snapshot, patch_bytes, *, incremental, revision=None):
        def local_git(*args, **kwargs):
            remote = f"https://github.com/{REPO}.git"
            return git(*(snapshot.path.parent.as_uri() if arg == remote else arg for arg in args), **kwargs)

        with patch("publish_instructions.git", side_effect=local_git):
            return apply_draft(REPO, "main", patch_bytes, revision or snapshot.revision,
                               self.root / "publish", incremental=incremental)

    def test_independent_drafts_exchange_patch_and_skipped_findings_then_publish_docs_only(self):
        snapshot = pinned_repo(self.root, {"README.md": "# Report\n\nFindings include closed reviews.\n",
                                           WORKFLOW: "on: pull_request\n", TEST: "assert runner('bad') == 'bad'\n"})
        sol_started, opus_started = asyncio.Event(), asyncio.Event()

        async def sol(session, prompt):
            self.assertIn(snapshot.revision, prompt)
            sol_started.set()
            await asyncio.wait_for(opus_started.wait(), 2)
            self.assertEqual(len((await session.call("review_findings"))["items"]), 2)
            self.assertEqual((await session.call("draft_diff"))["text"], "")
            return proposal(skipped=[skip("F1", "I did not find a home."), skip("F2", "Already enforced.")])

        async def opus(session, prompt):
            self.assertIn(snapshot.revision, prompt)
            opus_started.set()
            await asyncio.wait_for(sol_started.wait(), 2)
            self.assertEqual(len((await session.call("review_findings"))["items"]), 2)
            self.assertEqual((await session.call("draft_diff"))["text"], "")
            self.assertEqual((await session.call("search_files", text="runner"))["items"], [TEST])
            self.assertIn("assert runner", (await session.call("read_file", path=TEST))["text"])
            self.assertIn("pull_request", (await session.call("read_file", path=WORKFLOW))["text"])
            await session.call("write_file", path="README.md", start_line=3, end_line=4, text=DOC + "\n")
            return proposal(edit("README.md", "Clarify what the report counts.", line=3, kind="docs",
                                 findings=["F1"], audit_example=None, context=[]), skipped=[
                skip("F2", "PR checks reject the incorrect result.", ci=[{
                    "requirement": "Preserve the rejected input.",
                    "workflow": {"path": WORKFLOW, "line": 1}, "check": {"path": TEST, "line": 1},
                }]),
            ])

        async def sol_peer(session, _prompt):
            patch_text, notes = await inspect_peer(session)
            self.assertIn("+" + DOC, patch_text)
            self.assertEqual(notes[-1]["skipped"]["finding"], "F2")
            self.assertEqual((await session.call("draft_diff", view="previous"))["text"], "")
            return {"action": "accept", "reason": "The current Findings paragraph is the right home."}

        with sdk_drafts([sol, sol_peer], [opus]) as sessions:
            self.assertEqual(self.draft(snapshot, [finding(1), finding(2)]), 0)
            self.assertEqual([len(sessions[model].turns) for model in (SOL, OPUS)], [2, 1])
            for session in sessions.values():
                self.assertEqual(set(session.config["available_tools"]), session.tools.keys())
                self.assertFalse(session.config["enable_config_discovery"])
                self.assertTrue(session.closed)
        patch_bytes, data = self.artifact()
        self.assertEqual(data["resolution"], "agreement")
        self.assertEqual(data["skipped"][0]["ci"][0]["check"], f"{blob_url(REPO, snapshot.revision, TEST)}#L1")
        directory, commit = self.apply(snapshot, patch_bytes, incremental=True)
        self.assertEqual(incremental_title(directory, snapshot.revision, commit, data["edits"]), "Update docs")
        self.assertEqual(git("show", f"{commit}:README.md", git_dir=directory), "# Report\n\n" + DOC + "\n")
        gh = Mock()
        evidence_comments(gh, REPO, 1, commit, snapshot.revision, directory, data["edits"])
        self.assertEqual(gh.write.call_args.args[2]["body"],
                         f"Evidence for this change:\n\nClarify what the report counts.\n\n- {REVIEW}")

    def test_opus_explicitly_discards_after_bounded_negotiation(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})

        def propose(text):
            async def step(session, _prompt):
                if len(session.turns) == 1:
                    await session.call("review_findings")
                else:
                    await inspect_peer(session)
                await session.call("write_file", path="README.md", text=text + "\n")
                return proposal(edit("README.md", text, line=1, kind="docs", findings=["F1"],
                                     audit_example=None, context=[]), skipped=[])
            return step

        async def discard(session, prompt):
            self.assertIn('action "select"', prompt)
            await inspect_peer(session)
            await session.call("reset_draft", to="initial")
            return proposal(skipped=[skip("F1", "The README already explains this.")],
                            reason="Neither candidate adds useful guidance.", action="select")

        with sdk_drafts([propose("Sol text.")] * 3, [propose("Opus text.")] * 2 + [discard]) as sessions:
            self.assertEqual(self.draft(snapshot, [finding(1)]), 0)
            self.assertEqual([len(sessions[model].turns) for model in (SOL, OPUS)], [3, 3])
        patch_bytes, data = self.artifact()
        self.assertEqual(patch_bytes, b"")
        self.assertTrue(data["generation_complete"])
        self.assertEqual((data["resolution"], data["reason"]), ("opus", "Neither candidate adds useful guidance."))
        with patch("publish_instructions.GitHub") as gh:
            gh.return_value.public.return_value = {"archived": False, "disabled": False, "default_branch": "main"}
            publish("example", self.output, dry_run=False, incremental=True)
            gh.return_value.write.assert_not_called()

    def test_accepting_a_modified_patch_is_incomplete_even_after_a_previous_success(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})
        with patch("generate_instructions.create_sdk_client") as client:
            self.assertEqual(self.draft(snapshot, []), 0)
            client.assert_not_called()
        self.assertEqual(self.artifact()[0], b"")

        async def first(session, _prompt):
            await session.call("review_findings")
            return proposal(skipped=[skip("F1", "Already documented.")])

        async def contradict(session, _prompt):
            await inspect_peer(session)
            await session.call("write_file", path="README.md", text="Changed prose.\n")
            return {"action": "accept", "reason": "Looks good."}

        with sdk_drafts([first, contradict], [first]):
            self.assertEqual(self.draft(snapshot, [finding(1)]), 1)
        self.assertFalse((self.output / "copilot-instructions.patch").exists())
        self.assertFalse((self.output / "copilot-instructions.evidence.json").exists())
        self.assertIn("The draft did not finish", (self.root / "summary").read_text(encoding="utf-8"))

    def test_failed_required_model_does_not_become_a_completed_noop(self):
        snapshot = pinned_repo(self.root, {"README.md": "Existing prose.\n"})

        async def first(session, _prompt):
            await session.call("review_findings")
            return proposal(skipped=[skip("F1", "Already documented.")])

        async def timeout(_session, _prompt):
            raise TimeoutError

        with sdk_drafts([first], [timeout]) as sessions:
            self.assertEqual(self.draft(snapshot, [finding(1)]), 1)
            self.assertTrue(sessions[OPUS].aborted)
        self.assertFalse(self.output.exists())

    def test_generate_prunes_only_cited_coverage_and_preserves_other_files(self):
        existing = "Require the stable ID and log version changes.\n"
        scoped = ".github/instructions/tool.instructions.md"
        snapshot = pinned_repo(self.root, {ROOT_INSTRUCTIONS: existing, scoped: "Keep the maintainer rule.\n",
                                           "AGENTS.md": "Agent guidance.\n", WORKFLOW: "on: pull_request\n",
                                           TEST: "assert response['id'] == 'stable'\n"})

        async def rewrite(session, _prompt):
            self.assertNotIn("review_findings", session.tools)
            files = (await session.call("list_files", instructions_only=True))["items"]
            self.assertCountEqual(files, [ROOT_INSTRUCTIONS, scoped, AUTHORING_INSTRUCTIONS])
            self.assertEqual((await session.call("read_file", path=ROOT_INSTRUCTIONS))["text"], existing)
            for file in (WORKFLOW, TEST):
                await session.call("read_file", path=file)
            await session.call("write_file", path=ROOT_INSTRUCTIONS, text="- Log version changes.\n")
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

    def test_unread_ci_evidence_and_non_instruction_generate_paths_are_rejected(self):
        snapshot = pinned_repo(self.root, {ROOT_INSTRUCTIONS: "Keep a stable response ID.\n",
                                           "AGENTS.md": "Do not change this.\n", WORKFLOW: "on: pull_request\n",
                                           TEST: "assert response['id'] == 'stable'\n"})
        workspace = InstructionWorkspace(snapshot, self.root / "index", REPO, {}, incremental=False)
        for path in ("AGENTS.md", "../escape.md", AUTHORING_INSTRUCTIONS):
            with self.subTest(path=path), self.assertRaisesRegex(DataError, "cannot change that path"):
                workspace.write_file(path, "Do not accept.")
        workspace.write_file(ROOT_INSTRUCTIONS, "")
        workspace.read_file(WORKFLOW)
        with self.assertRaisesRegex(DataError, "Invalid changed-line range"):
            candidate(workspace, proposal(edit(ROOT_INSTRUCTIONS, "Range exceeds the original file.",
                                               line=1, end_line=2, side="LEFT", ci=[])))
        with self.assertRaisesRegex(DataError, "line read from the pinned checkout"):
            candidate(workspace, proposal(edit(ROOT_INSTRUCTIONS, "Already enforced.", line=1, side="LEFT", ci=[{
                "requirement": "The response ID is stable.",
                "workflow": {"path": WORKFLOW, "line": 1}, "check": {"path": TEST, "line": 1},
            }])))

    def test_repository_tools_use_git_line_numbers(self):
        first_line = 'name = "first\u2028second"\n'
        snapshot = pinned_repo(self.root, {TEST: first_line + "assert name"})
        workspace = InstructionWorkspace(snapshot, self.root / "index", REPO, {}, incremental=True)
        self.assertEqual(workspace.read_file(TEST, start_line=2)["text"], "assert name")
        self.assertEqual(workspace.reference({"path": TEST, "line": 2}),
                         f"{blob_url(REPO, snapshot.revision, TEST)}#L2")
        workspace.write_file(TEST, "# Use the configured name.\n", start_line=2, end_line=2)
        self.assertEqual(workspace.read_file(TEST)["text"], first_line + "# Use the configured name.\nassert name")

    def test_update_publisher_leaves_content_review_to_maintainers_but_pins_revision_and_modes(self):
        snapshot = pinned_repo(self.root, {"runner.go": "package runner\n\nvar value = 1\n"})
        content = "package runner\n\n// Callers consume the configured value.\nvar value = 2\n"
        patch_bytes = snapshot.patch({"runner.go": content}, self.root / "index")
        directory, commit = self.apply(snapshot, patch_bytes, incremental=True)
        self.assertEqual(git("show", f"{commit}:runner.go", git_dir=directory), content)
        self.assertEqual(incremental_title(directory, snapshot.revision, commit,
                                           [{"file": "runner.go", "kind": "comment"}]), "Update comments")
        with self.assertRaisesRegex(DataError, "non-instruction"):
            self.apply(snapshot, patch_bytes, incremental=False)
        with self.assertRaisesRegex(DataError, "advanced"):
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
        patch_bytes = snapshot.patch({ROOT_INSTRUCTIONS: original.replace("name.", "path.")}, self.root / "index")
        directory, commit = self.apply(snapshot, patch_bytes, incremental=True)
        rows = [dict(edit(ROOT_INSTRUCTIONS, "Clarify the existing rule.", line=3, end_line=end, side=side,
                          sources=[{"urls": [REVIEW]}]), id=f"E{index}")
                for index, (side, end) in enumerate((("RIGHT", 5), ("LEFT", 5), ("RIGHT", 10)), 1)]
        gh = Mock()
        evidence_comments(gh, REPO, 1, commit, snapshot.revision, directory, rows)
        comments = [call.args[2] for call in gh.write.call_args_list]
        self.assertEqual([(row.get("start_line"), row.get("start_side"), row["line"], row["side"])
                          for row in comments], [(3, "RIGHT", 5, "RIGHT"), (3, "LEFT", 5, "LEFT"),
                                                 (None, None, 4, "RIGHT")])
