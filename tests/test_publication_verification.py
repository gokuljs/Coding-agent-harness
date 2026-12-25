"""Exercise real prompt publication before checking a combined worktree."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.integration import integrate
from coding_agent.merge_checks import verify_candidate
from coding_agent.sessions import open_session
from coding_agent.tools import WorkspaceTools
from coding_agent.worker import create_session
from tests.test_session_worktrees import git


class PublicationVerification(unittest.IsolatedAsyncioTestCase):
    async def test_docs_then_code_still_need_a_real_combined_check(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(home), XDG_STATE_HOME=str(home / "state"),
                                     XDG_CONFIG_HOME=str(home / "config")))
        root = home / "project"
        root.mkdir()
        (root / ".cipher").mkdir()
        (root / "pyproject.toml").touch()
        (root / "code.py").write_text("x = 1\n")
        command = ["python", "-IS", "-c", "from pathlib import Path; assert Path('README.md').read_text() == 'docs'"]
        (root / ".cipher/feedback.toml").write_text(
            '[feedback]\ndiscovery="manual"\n[build]\ntrigger="always"\ncommand=' + json.dumps(command))

        def prepare():
            git(root, "init", "-q", "-b", "main")
            git(root, "add", ".")
            git(root, "commit", "-qm", "Initial")
            owner = self.enterContext(open_session({}, workspace=root))
            child = self.enterContext(open_session({}, workspace=root, parallel=True))
            owner.set_busy(False)
            return child

        child = await asyncio.to_thread(prepare)
        model = SimpleNamespace(request=AsyncMock(side_effect=[
            ModelResponse([ToolCallPart("write", {"path": "README.md", "content": "docs"})]),
            ModelResponse([TextPart("Added documentation.")]),
            ModelResponse([ToolCallPart("write", {"path": "code.py", "content": "x = 2\n"})]),
            ModelResponse([TextPart("Updated code.")]),
        ]))

        def emit(event):
            if event["type"] == "approval_required":
                asyncio.create_task(session.handle({"type": "approval", "approved": True,
                                                    "approval_id": event["approval_id"]}))

        session = create_session(model, WorkspaceTools(child.data.workspace), emit)
        self.addAsyncCleanup(session.close)
        session.enable_supervision({})
        session.on_publication = lambda turn, state, changes, verified: child.record_publication(changes, verified)

        async def verify(workspace, paths):
            return await verify_candidate(session, {}, child, workspace, paths)

        async with asyncio.timeout(30):
            first = await session.run_prompt("Add a README.")
            self.assertEqual(first.message, "Added documentation.")
            self.assertTrue(child.data.publications["README.md"].verified)
            child.save(session)
            result = await integrate(child, verify)
            self.assertEqual(result.status, "blocked")
            self.assertIn("Combined verification", result.message)
            self.assertFalse((root / "README.md").exists())
            second = await session.run_prompt("Update code.")
            self.assertEqual(second.verification, "pass", second.message)
            child.save(session)
            result = await integrate(child, verify)
            self.assertEqual(result.status, "integrated", result.message)
        self.assertEqual((root / "README.md").read_text(), "docs")
        self.assertEqual((root / "code.py").read_text(), "x = 2\n")
