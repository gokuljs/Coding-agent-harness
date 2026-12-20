"""Reviewed mutations only invalidate verification evidence in the project."""

from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from coding_agent.agent import AgentSession
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.tools import WorkspaceTools


class EvidenceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.engine = FeedbackEngine(self.root)
        self.session = AgentSession(None, WorkspaceTools(self.root), lambda _: None, feedback=self.engine)
        self.addAsyncCleanup(self.session.close)

    async def test_guest_deletion_invalidates_previous_evidence(self):
        args = {"path": "removed.py"}
        self.engine.state.environment = "microvm"
        engine, before = await self.session._before_tool("delete", args)
        self.assertIs(engine, self.engine)
        await engine.after_tool("delete", args, before, "deleted")
        self.assertEqual(self.engine.state.changed_files, {"removed.py"})

    async def test_external_edit_does_not_extend_verification_scope(self):
        args = {"path": str(self.root.parent / "external.py")}
        self.assertEqual(await self.session._before_tool("edit", args), (None, None))

    async def test_absolute_workspace_path_becomes_a_relative_check_target(self):
        args = {"path": str(self.root / "added.py")}
        engine, before = await self.session._before_tool("write", args)
        await engine.after_tool("write", args, before, "written")
        self.assertEqual(self.engine.state.changed_files, {"added.py"})

    async def test_one_approval_covers_the_baseline_a_failed_build_and_repair(self):
        import asyncio
        import json
        import sys
        from unittest.mock import AsyncMock

        from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

        (self.root / "pyproject.toml").write_text("[project]\nname='demo'\n")
        (self.root / ".cipher").mkdir()
        command = [sys._base_executable, "-IS", "-c",
                   "from pathlib import Path; f = Path('auth.py'); assert not f.exists() or f.read_text() == 'valid'"]
        (self.root / ".cipher/feedback.toml").write_text(
            '[feedback]\ndiscovery = "manual"\n[build]\ntrigger = "always"\ncommand = ' + json.dumps(command)
        )
        model = AsyncMock()
        path = self.root / "auth.py"
        model.request.side_effect = [
            ModelResponse([ToolCallPart("write", {"path": str(path), "content": "broken"})]),
            ModelResponse([TextPart("Check.")]),
            ModelResponse([ToolCallPart("write", {"path": str(path), "content": "valid"})]),
            ModelResponse([TextPart("Finished.")]),
        ]
        queue = asyncio.Queue()
        outcomes = []
        self.engine.on_result = lambda run, result: outcomes.append(result.status)
        session = AgentSession(model, WorkspaceTools(self.root), queue.put_nowait, feedback=self.engine)
        session.configure_verification()
        self.addAsyncCleanup(session.close)
        await session.handle({"type": "prompt", "text": "Implement and check auth."})
        prompts = []
        async with asyncio.timeout(15):
            while (event := await queue.get()).get("phase") != "idle":
                if event["type"] == "approval_required":
                    prompts.append(event["name"])
                    self.assertTrue(event.get("allow_all"))
                    await session.handle({"type": "approval", "approved": True, "all": True,
                                          "approval_id": event["approval_id"]})
        self.assertEqual(prompts, ["write"])
        self.assertIn("failed", outcomes)
        self.assertEqual(outcomes[-1], "passed")
        self.assertEqual(path.read_text(), "valid")
        self.assertFalse(session._approve_all)

    async def test_checks_and_servers_can_read_task_packages(self):
        self.session.configure_verification()
        session = self.session
        session._in_turn = True
        session._set_approval_state(True)
        try:
            install = await session._local.prepare("bash", {"command": "mkdir node_modules; echo ok > node_modules/dep"})
            self.assertEqual((await install.execute()).exit_code, 0)
            argv = ("/bin/sh", "-c", "cat node_modules/dep")
            checks = session.verification
            self.assertTrue(await checks.authorize(argv, self.root, ()))
            self.assertEqual((await checks.execute(argv, self.root)).stdout, "ok\n")
            start = await session._services.prepare("service", dict(
                name="demo", action="start", ready_text="ok",
                argv=["/bin/sh", "-c", "cat node_modules/dep && sleep 10"],
            ))
            self.assertIn('"ready"', await start.execute())
            self.assertFalse((self.root / "node_modules").exists())
        finally:
            await session._end_task()

    async def test_task_installed_verification_executable_is_checked_and_run(self):
        session = self.session
        session.configure_verification()
        session._in_turn = True
        session._set_approval_state(True)
        try:
            install = await session._local.prepare("bash", {
                "command": "mkdir -p node_modules/.bin; printf '#!/bin/sh\\necho passed\\n' > node_modules/.bin/check; "
                           "chmod +x node_modules/.bin/check",
            })
            self.assertEqual((await install.execute()).exit_code, 0)
            checks = session.verification
            argv = ("node_modules/.bin/check",)
            self.assertTrue(await checks.authorize(argv, self.root, ()))
            self.assertEqual((await checks.execute(argv, self.root)).stdout, "passed\n")
            self.assertFalse((self.root / argv[0]).exists())
        finally:
            await session._end_task()
