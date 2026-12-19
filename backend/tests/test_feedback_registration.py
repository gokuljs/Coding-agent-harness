import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent import worker
from coding_agent.recording import Recording, load_recording
from coding_agent.replay import replay
from coding_agent.tools import WorkspaceTools


class WorkerRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_checks_run_in_the_worker_and_replay_without_real_processes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        recording = Recording(root / "recordings", self.fail)
        self.addCleanup(recording.close)
        (root / ".cipher").mkdir()
        (root / ".cipher/feedback.toml").write_text(
            '[lsp]\nenabled = false\n[lint]\nenabled = false\n[build]\nenabled = false\n'
            f'[tests]\ncommand = ["{sys.executable}", "check.py"]\n'
        )
        (root / "pyproject.toml").touch()
        (root / "check.py").write_text("print('1 passed in 0.1s')")
        calls = []

        async def predict(messages, tools):
            calls.append(([tool.name for tool in tools], str(messages[-1])))
            if len(calls) == 1:
                return ModelResponse([ToolCallPart("write", {"path": "a.py", "content": "value = 1"})])
            return ModelResponse([TextPart("Updated")])

        reader, writer = os.pipe()
        stdin = self.enterContext(os.fdopen(reader, "rb"))
        self.addCleanup(os.close, writer)
        events = asyncio.Queue()
        decisions = []

        def send(**request):
            os.write(writer, (json.dumps(request) + "\n").encode())

        with patch.object(worker, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=stdin))), \
                patch.object(worker, "_emit", events.put_nowait):
            task = asyncio.create_task(worker._serve(SimpleNamespace(request=predict), WorkspaceTools(root), recording))
            try:
                send(type="prompt", text="Create a.py")
                async with asyncio.timeout(8):
                    while True:
                        event = await events.get()
                        if event["type"] == "approval_required":
                            decisions.append(event["name"])
                            send(type="approval", approval_id=event["approval_id"], approved=True)
                        if calls and event.get("phase") == "idle":
                            break
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertIn("code_intelligence", calls[0][0])
        self.assertEqual(decisions, ["write", "verification", "verification"])
        self.assertIn("1 passed", calls[1][1])
        self.assertIn("added a.py", calls[1][1])
        with patch("asyncio.create_subprocess_exec", side_effect=AssertionError):
            await replay(load_recording(recording.path)[1])
