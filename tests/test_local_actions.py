import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart

from coding_agent.agent import AgentSession
from coding_agent.local_actions import LocalActions
from coding_agent.tools import ToolArgumentError, WorkspaceTools


class Model:
    def __init__(self, *calls):
        self.steps = iter(calls)

    async def request(self, messages, tools):
        call = next(self.steps, None)
        return ModelResponse([ToolCallPart(*call) if call else TextPart("done")])


def create(path):
    return ("write", {"path": path, "content": "ok"})


class LocalTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.queue = asyncio.Queue()
        self.trail = []

    async def run_task(self, *calls):
        self.session = AgentSession(Model(*calls), WorkspaceTools(self.root), self.queue.put_nowait)
        self.addAsyncCleanup(self.session.close)
        await self.session.handle({"type": "prompt", "text": "build"})

    async def prompt(self):
        async with asyncio.timeout(15):
            while True:
                event = await self.queue.get()
                self.trail.append(event)
                if event["type"] == "approval_required" or event.get("phase") == "idle":
                    return event

    async def respond(self, request, yes=True, **kw):
        await self.session.handle({"type": "approval", "approval_id": request["approval_id"],
                                   "approved": yes, **kw})

    async def test_invalid_bash_arguments_explain_the_offending_fields_without_echoing_input(self):
        actions = LocalActions(WorkspaceTools(self.root), self.fail)
        self.addAsyncCleanup(actions.end_task)
        for arguments, hints in (
            ({}, ("command", "required")),
            ({"command": "private" * 1200}, ("command", "8192")),
            ({"command": "private", "timeout_seconds": 600}, ("timeout_seconds", "1", "120")),
            ({"command": "private", "cwd": None}, ("cwd", "relative")),
            ({"command": "private", "network": "true"}, ("network", "boolean")),
            ({"command": "private", "cwd": "", "network": 1}, ("cwd", "network", "boolean")),
            ({"command": "private", "private-key": "private"}, ("unsupported", "command", "timeout_seconds")),
        ):
            with self.subTest(hints=hints):
                with self.assertRaises(ToolArgumentError) as caught:
                    await actions.prepare("bash", arguments)
                message = str(caught.exception).lower()
                for hint in hints:
                    self.assertIn(hint, message)
                self.assertNotIn("private", message)
                if "network" not in arguments and "private-key" not in arguments:
                    self.assertNotIn("network", message)

    async def test_corrected_arguments_stay_in_tool_history_without_a_chat_error(self):
        await self.run_task(("bash", {"command": "echo invalid > unsafe", "network": "false"}),
                            ("bash", {"command": "echo ok > checked", "network": False}))
        review = await self.prompt()
        self.assertEqual(review.get("name"), "bash")
        await self.respond(review)
        self.assertEqual((await self.prompt()).get("phase"), "idle")
        self.assertFalse((self.root / "unsafe").exists())
        self.assertEqual((self.root / "checked").read_text(), "ok\n")
        results = [p for m in self.session._history for p in m.parts if isinstance(p, ToolReturnPart)]
        self.assertEqual([r.outcome for r in results], ["failed", "success"])
        self.assertIn("boolean", results[0].content)
        self.assertFalse([e for e in self.trail if e["type"] == "error"])

    async def test_only_last_uncorrected_argument_error_is_shown_at_completion(self):
        (self.root / "file.txt").write_text("ok")
        await self.run_task(("bash", {"command": "private", "network": 0}),
                            ("bash", {"command": "private", "timeout_seconds": 300}),
                            ("read", {"path": "file.txt"}))
        self.assertEqual((await self.prompt()).get("phase"), "idle")
        errors = [e for e in self.trail if e["type"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("timeout_seconds", errors[0]["message"])
        self.assertNotIn("private", errors[0]["message"])
        answer = next(i for i, e in enumerate(self.trail) if e.get("role") == "assistant")
        self.assertLess(self.trail.index(errors[0]), answer)

    async def test_task_runs_safe_tools_and_reviews_destructive_script_before_publication(self):
        (self.root / "old").write_text("preserve")
        await self.run_task(create("auth.py"), create("routes.py"),
                            ("bash", {"command": "echo result > checked"}),
                            ("bash", {"command": "sh -c 'rm old'"}), create("last"))
        first = await self.prompt()
        self.assertTrue(first.get("allow_all"), self.trail)
        self.assertFalse((self.root / "auth.py").exists())
        await self.respond(first, all=True)
        protected = await self.prompt()
        self.assertIn("old", protected.get("details", ""), self.trail)
        self.assertFalse(protected.get("allow_all"))
        self.assertEqual((self.root / "checked").read_text(), "result\n")
        self.assertEqual((self.root / "old").read_text(), "preserve")
        await self.respond(protected, False)
        self.assertEqual((await self.prompt()).get("phase"), "idle", self.trail)
        self.assertEqual((self.root / "last").read_text(), "ok")
        self.assertEqual((self.root / "old").read_text(), "preserve")

    async def test_failed_script_cannot_publish_or_leak_changes_to_next_action(self):
        await self.run_task(("bash", {"command": "echo no > failed; exit 1"}),
                            ("bash", {"command": "test ! -e failed && echo yes > done"}))
        first = await self.prompt()
        self.assertTrue(first.get("allow_all"), self.trail)
        await self.respond(first, all=True)
        self.assertEqual((await self.prompt()).get("phase"), "idle", self.trail)
        self.assertFalse((self.root / "failed").exists())
        self.assertEqual((self.root / "done").read_text(), "yes\n")

    async def test_protected_edit_does_not_offer_a_grant(self):
        (self.root / "draft").write_text("mine")
        await self.run_task(create("draft"), create("new"))
        first = await self.prompt()
        self.assertFalse(first.get("allow_all"))
        await self.respond(first, False)
        self.assertTrue((await self.prompt()).get("allow_all"))
        self.assertEqual((self.root / "draft").read_text(), "mine")

    async def test_protect_git_and_outside_files_while_a_task_is_approved(self):
        with TemporaryDirectory() as tmp:
            outside = Path(tmp).resolve() / "public.txt"
            outside.write_text("separate")
            await self.run_task(create("start"), ("bash", {"command": "git reset --hard"}),
                                ("read", {"path": str(outside)}), create("last"))
            await self.respond(await self.prompt(), all=True)
            for action in ("bash", "read"):
                request = await self.prompt()
                self.assertEqual(request.get("name"), action, self.trail)
                self.assertFalse(request.get("allow_all"))
                await self.respond(request, False)
            self.assertEqual((await self.prompt()).get("phase"), "idle")
            self.assertEqual((self.root / "last").read_text(), "ok")

    async def test_only_user_can_keep_a_sandboxed_service(self):
        import sys

        server = ("service", {"action": "start", "name": "web",
                              "argv": [sys._base_executable, "-IS", "-c", "import time; time.sleep(20)"]})
        await self.run_task(create("start"), server, ("bash", {"command": "true", "network": True}))
        await self.respond(await self.prompt(), all=True)
        review = await self.prompt()
        self.assertEqual(review.get("name"), "bash", self.trail)
        self.assertFalse(self.session._services._kept)
        await self.session.handle({"type": "keep_service", "name": "web"})
        await self.respond(review, False)
        self.assertEqual((await self.prompt()).get("phase"), "idle")
        self.assertTrue(self.session._approve_all)
        self.assertTrue(self.session._services.keep("web"))
        await self.session.close()
        self.assertFalse(self.session._services.keep("web"))
