import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent import worker
from coding_agent.native_sandbox import IsolationError
from coding_agent.tools import WorkspaceTools


class WorkerSupervisor(unittest.IsolatedAsyncioTestCase):
    async def request(self, messages, tools):
        self.tools = [tool.name for tool in tools]
        return ModelResponse([TextPart("ready")])

    async def serve(self, settings, saved=None, before=b"", expected=0):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        read, write = os.pipe()
        reader = self.enterContext(os.fdopen(read, "rb"))
        writer = self.enterContext(os.fdopen(write, "wb", buffering=0))
        writer.write(before + b'{"type":"prompt","text":"inspect"}\n')
        events = []

        def emit(event):
            events.append(event)
            if event.get("phase") == "idle" and len([e for e in events if e.get("phase") == "idle"]) == 2:
                writer.close()

        with (patch.object(worker.sys, "stdin", SimpleNamespace(buffer=reader)),
              patch.object(worker, "_emit", emit)):
            async with asyncio.timeout(5):
                self.assertEqual(await worker._serve(self, WorkspaceTools(root), settings=settings, saved=saved), expected)
        return events

    async def test_fresh_chat_rejects_a_changed_endpoint_before_the_first_prompt(self):
        events = await self.serve(
            {"CODING_AGENT_PROVIDER": "self-hosted", "CODING_AGENT_MODEL": "test",
             "CODING_AGENT_BASE_URL": "https://different.example/v1"},
            before=b'{"type":"bind_model","provider":"self-hosted","model":"test","endpoint":"https://old.example/v1"}\n',
            expected=1,
        )
        self.assertFalse(hasattr(self, "tools"))
        self.assertIn("Review the destination", events[-1]["message"])
        self.assertFalse(any(e.get("role") == "user" for e in events))

    async def test_switch_decisions_stay_out_of_chat_and_keep_the_original_project(self):
        data = SimpleNamespace(workspace=Path("/tmp/child"), original_workspace=Path("/tmp/project"),
                               model="example", restore=lambda _: None, transcript=lambda: [])
        saved = SimpleNamespace(id="a" * 32, data=data, save=lambda _: None,
                                ensure_started=lambda _: None, set_busy=lambda _: None)
        with patch("coding_agent.switching.switch_model") as switch:
            events = await self.serve({}, saved, (
                b'{"type":"switch_model","choice":"fresh"}\n'
                b'{"type":"switch_model","choice":"continue"}\n'))
        switch.assert_called_once()
        self.assertEqual(switch.call_args.args[-1]["choice"], "continue")
        opened, = [event for event in events if event["type"] == "session_opened"]
        self.assertEqual(opened["original_workspace"], "/tmp/project")
        self.assertEqual([e["text"] for e in events if e.get("role") == "user"], ["inspect"])

    async def test_identity_arrives_before_restored_messages(self):
        message = {"type": "message", "role": "user", "text": "history"}
        data = SimpleNamespace(workspace=Path("/tmp/repo"), model="example", title="Fix login",
                               restore=lambda _: None, transcript=lambda: [message])
        saved = SimpleNamespace(id="a" * 32, data=data, save=lambda _: None,
                                ensure_started=lambda _: None, set_busy=lambda _: None)
        events = await self.serve({}, saved)
        opened = {"type": "session_opened", "id": saved.id, "workspace": str(data.workspace),
                  "model": data.model, "title": "Fix login"}
        self.assertLess(events.index(opened), events.index(message))
        self.assertIn({"type": "publication", "turn": 1, "state": "unchanged",
                       "verified": False, "files": 0}, events)

    async def test_normal_worker_offers_delegation_and_reports_usage(self):
        events = await self.serve({})
        self.assertIn("delegate", self.tools)
        self.assertTrue(any(e["type"] == "usage" for e in events))
        self.assertEqual([e for e in events if e["type"] == "sandbox_status"],
                         [{"type": "sandbox_status", "status": "pending"}])

    async def test_native_probe_failure_is_reported_without_the_error_or_path(self):
        responses = [
            ModelResponse([ToolCallPart("bash", {"command": "true"})]),
            ModelResponse([TextPart("done")]),
        ]
        with (patch.object(self, "request", side_effect=responses),
              patch("coding_agent.native_sandbox.NativeSandbox.verify", side_effect=IsolationError("/private/test"))):
            events = await self.serve({})
        self.assertEqual([e for e in events if e["type"] == "sandbox_status"], [
            {"type": "sandbox_status", "status": "pending"},
            {"type": "sandbox_status", "status": "checking"},
            {"type": "sandbox_status", "status": "blocked"},
            {"type": "sandbox_status", "status": "pending"},
        ])

    async def test_zero_model_budget_never_calls_provider(self):
        events = await self.serve({"CIPHER_MODEL_BUDGET_USD": "0"})
        self.assertFalse(hasattr(self, "tools"))
        self.assertIn("budget is exhausted", str(events))

    async def test_one_prompt_waits_for_the_supervisor_without_reading_stdin(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        events = []
        session = worker.create_session(self, WorkspaceTools(root), events.append)
        self.addAsyncCleanup(session.close)
        session.enable_supervision({})
        result = await session.run_prompt("inspect")
        self.assertEqual((result.outcome, result.message, result.error_type), ("completed", "ready", None))
        self.assertIn("delegate", self.tools)
        self.assertTrue(any(e["type"] == "usage" for e in events))
        self.assertEqual(events[-1]["phase"], "idle")

    async def test_one_prompt_returns_structured_failure(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session = worker.create_session(self, WorkspaceTools(root), lambda event: None)
        self.addAsyncCleanup(session.close)
        session.enable_supervision({"CIPHER_MODEL_BUDGET_USD": "0"})
        result = await session.run_prompt("inspect")
        self.assertEqual((result.outcome, result.error_type), ("failed", "BudgetExceeded"))
        self.assertIn("budget is exhausted", result.message)
        self.assertFalse(hasattr(self, "tools"))
