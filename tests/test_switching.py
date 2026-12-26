"""Continuing a model switch never sends context during the local preflight."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.usage import RequestUsage

from coding_agent import session_store
from coding_agent.context.limits import ModelLimits
from coding_agent.microvm import MicroVMTools
from coding_agent.sessions import open_session, read_snapshot
from coding_agent.switching import switch_model
from coding_agent.tools import WorkspaceTools
from coding_agent.worker import create_session


class ModelSwitch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = home / "project"
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(home)}, clear=True))
        self.settings = {"CODING_AGENT_PROVIDER": "openai", "CODING_AGENT_MODEL": "first",
                         "CIPHER_MODEL_BUDGET_USD": "10", "CIPHER_MODEL_MAX_CALL_USD": "1",
                         "CIPHER_RESEARCH_HOSTS": "allowed.example"}
        self.saved = self.enterContext(open_session(self.settings, workspace=self.root))
        self.events = []
        self.current = SimpleNamespace(limits=ModelLimits("first", 80_000),
                                       request=AsyncMock(return_value=ModelResponse([TextPart("old answer")])))
        self.replacement = SimpleNamespace(limits=ModelLimits("second", 120_000), _model=Mock(), request=AsyncMock(
            return_value=ModelResponse([TextPart("new answer")], usage=RequestUsage(input_tokens=22, output_tokens=4))))
        self.candidate = {"CODING_AGENT_PROVIDER": "anthropic", "CODING_AGENT_MODEL": "second",
                          "ANTHROPIC_API_KEY": "new-secret", "CIPHER_RESEARCH_HOSTS": "not-approved.example"}
        self.request = {"type": "switch_model", "provider": "anthropic", "model": "second"}
        self.loader = self.enterContext(patch("coding_agent.switching.load_settings", return_value=self.candidate))
        self.configure = self.enterContext(patch("coding_agent.switching.configured_model",
                                                 return_value=self.replacement))
        self.session = self.create(WorkspaceTools(self.root))

    def create(self, tools):
        session = create_session(self.current, tools, self.events.append)
        self.addAsyncCleanup(session.close)
        session.enable_supervision(self.settings)
        session._history.extend([ModelRequest.user_text_prompt("private history"),
                                 ModelResponse([ToolCallPart("read", {"path": "app"}, "tool")]),
                                 ModelRequest([ToolReturnPart("read", "old tool result", "tool")]),
                                 ModelResponse([TextPart("previous answer")])])
        self.saved.save(session)
        return session

    def switch(self):
        switch_model(self.session, self.saved, self.settings, self.request)

    async def test_continue_keeps_work_budget_roles_and_history_with_a_new_meter(self):
        session = self.session
        supervisor = session._supervisor
        budget = supervisor.spending
        budget.completed("child")
        history = list(session._history)
        tools = session._tools
        session._approve_all = True
        session._telemetry = trace = Mock()
        self.switch()
        self.replacement.request.assert_not_awaited()
        self.assertIs(session._tools, tools)
        self.assertTrue(session._approve_all)
        self.assertEqual(session._history, history)
        self.assertIs(supervisor.spending, budget)
        self.assertEqual(budget.totals()["completed_agents"], 1)
        self.assertEqual(supervisor.settings["CIPHER_RESEARCH_HOSTS"], "allowed.example")
        self.assertIs(supervisor.model, self.replacement)
        self.assertEqual(session._project.memory.token_budget, 1200)
        self.assertEqual(self.events[-1]["model"], "second")
        self.assertEqual(read_snapshot(self.saved.id).provider, "anthropic")
        trace.protect_settings.assert_called_once()
        trace.observe.assert_called_with("model_switch", {"provider": "anthropic", "model": "second", "choice": "continue"})
        self.assertNotIn("new-secret", str(session_store.read(self.saved.id)) + str(self.events))
        session._telemetry = None
        await session.run_prompt("continue")
        messages, _ = self.replacement.request.await_args.args
        self.assertIn("old tool result", str(messages))
        self.assertEqual(budget.totals()["input_tokens"], 22)
        self.assertEqual(budget.totals()["models"][0]["provider"], "anthropic")
        self.current.request.assert_not_awaited()

    async def test_busy_stale_and_fresh_requests_never_create_a_client(self):
        self.session._task = asyncio.current_task()
        with self.assertRaisesRegex(ValueError, "idle"):
            self.switch()
        self.session._task = None
        self.request["choice"] = "fresh"
        with self.assertRaises(ValueError):
            self.switch()
        self.request.update(choice="continue", model="not-verified")
        with self.assertRaises(ValueError):
            self.switch()
        self.configure.assert_not_called()
        self.assertEqual(self.saved.data.model, "first")

    async def test_changed_endpoint_and_region_are_not_the_reviewed_destination(self):
        for provider, setting, field in (("modal", "MODAL_REGION", "region"),
                                         ("self-hosted", "CODING_AGENT_BASE_URL", "endpoint")):
            self.candidate.update({"CODING_AGENT_PROVIDER": provider, setting: "new"})
            self.request.update({"provider": provider, field: "old"})
            with self.assertRaises(ValueError):
                self.switch()
            self.configure.assert_not_called()

    async def test_continue_pins_the_reviewed_endpoint_for_resume(self):
        endpoint = "https://models.example/v1"
        self.candidate.update(CODING_AGENT_PROVIDER="self-hosted", CODING_AGENT_BASE_URL=endpoint,
                              CODING_AGENT_API_KEY="replacement-key")
        self.request.update(provider="self-hosted", endpoint=endpoint)
        self.switch()
        snapshot = read_snapshot(self.saved.id)
        self.assertEqual(snapshot.endpoint, endpoint)
        self.assertEqual(snapshot.model, "second")
        self.assertEqual(self.settings["CODING_AGENT_API_KEY"], "replacement-key")
        self.assertNotIn("replacement-key", str(session_store.read(self.saved.id)))
        self.replacement.request.assert_not_awaited()

    async def test_unsupported_or_unfinished_exchanges_leave_the_old_model_usable(self):
        self.session._history.append(ModelResponse([ToolCallPart("read", {"path": "file"}, "unfinished")]))
        with self.assertRaisesRegex(ValueError, "history"):
            self.switch()
        self.session._history.pop()
        self.session._history.append(ModelRequest.user_text_prompt("resume"))
        with patch("coding_agent.switching.check_resumable", side_effect=RuntimeError("secret")):
            with self.assertRaisesRegex(ValueError, "history"):
                self.switch()
        self.replacement.request.assert_not_awaited()
        self.assertEqual(self.session._meter.limits.model, "first")
        await self.session.run_prompt("hello")
        self.current.request.assert_awaited_once()

    async def test_smaller_window_does_not_drop_context_or_update_saved_settings(self):
        self.replacement.limits = ModelLimits("second", 5)
        previous = self.session._project
        with self.assertRaisesRegex(ValueError, "/compact"):
            self.switch()
        self.assertIs(self.session._project, previous)
        self.assertEqual(self.saved.data.model, "first")
        self.assertEqual(self.settings["CODING_AGENT_MODEL"], "first")
        self.replacement.request.assert_not_awaited()

    async def test_failed_save_or_bad_client_does_not_change_session_or_expose_credentials(self):
        for failure in (patch.object(self.saved, "checkpoint", side_effect=OSError("new-secret")),
                        patch("coding_agent.switching.configured_model", side_effect=ValueError("new-secret"))):
            with failure, self.assertRaises(ValueError) as error:
                self.switch()
            self.assertNotIn("new-secret", str(error.exception))
            self.assertEqual(self.saved.data.model, "first")
            self.assertIs(self.session._supervisor.model, self.current)
            self.assertEqual(self.settings["CODING_AGENT_PROVIDER"], "openai")
            self.assertEqual(read_snapshot(self.saved.id).model, "first")

    async def test_live_aws_review_remains_attached_to_the_same_guest(self):
        guest = MicroVMTools(self.root, "region", "image", "1")
        pending = SimpleNamespace(preview="review this patch", apply=AsyncMock(), file_count=1,
                                  snapshot=[], patch=SimpleNamespace(changes=[]))
        guest.review_patch = AsyncMock(return_value=pending)
        self.session = self.create(guest)
        self.switch()
        self.assertIs(self.session._tools, guest)
        self.assertIs(guest.spending, self.session._supervisor.spending)
        await self.session.handle({"type": "apply_patch"})
        await asyncio.sleep(0)
        review = next(event for event in self.events if event["type"] == "approval_required")
        self.assertEqual(review["name"], "apply_patch")
        await self.session.handle({"type": "approval", "approval_id": review["approval_id"], "approved": True})
        await asyncio.wait_for(self.session._task, 2)
        pending.apply.assert_awaited_once()
