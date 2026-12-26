import asyncio
import json
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart

from coding_agent import session_store, worker
from coding_agent.sessions import SessionError, open_session
from coding_agent.tools import WorkspaceTools
from coding_agent.workspace_identity import identity


class StartupPrompt(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "XDG_STATE_HOME": str(home / "state")}))
        self.folder = home / "project"
        self.folder.mkdir()
        self.calls = 0
        self.prompt = {"type": "prompt", "text": "Inspect this folder", "request_id": "a" * 32,
                       "workspace_identity": list(map(str, identity(self.folder)))}

    async def request(self, messages, tools):
        self.calls += 1
        return ModelResponse([TextPart("Done")])

    async def serve(self, saved, *requests, wait_for_turn=False):
        events = []
        read, write = os.pipe()
        with os.fdopen(read, "rb") as reader, os.fdopen(write, "wb", buffering=0) as writer:
            def emit(event):
                events.append(event)
                if writer.closed:
                    return
                if event.get("phase") == "idle":
                    if sum(e.get("phase") == "idle" for e in events) == 1:
                        for request in requests:
                            writer.write((json.dumps(request) + "\n").encode())
                    else:
                        writer.close()
                elif not wait_for_turn and event["type"] in ("prompt_accepted", "prompt_rejected", "error"):
                    writer.close()

            with (patch.object(worker.sys, "stdin", SimpleNamespace(buffer=reader)),
                  patch.object(worker, "_emit", emit)):
                async with asyncio.timeout(5):
                    result = await worker._run_session(self, WorkspaceTools(self.folder), None, None, {}, saved)
        self.assertEqual(result, 0)
        return [e for e in events if e["type"].startswith("prompt_") or e["type"] == "error"]

    async def test_acknowledges_retries_once_per_session_even_after_restart(self):
        accepted = {"type": "prompt_accepted", "request_id": self.prompt["request_id"]}
        with open_session({}, workspace=self.folder) as saved:
            events = await self.serve(saved, self.prompt, self.prompt, wait_for_turn=True)
            self.assertEqual(events, [accepted, accepted])
        with open_session({}, resume=saved.id) as reopened:
            self.assertEqual(await self.serve(reopened, self.prompt), [accepted])
            changed, = await self.serve(reopened, {**self.prompt, "text": "Different prompt"})
            self.assertEqual(changed["type"], "prompt_rejected")
        self.assertEqual(self.calls, 1)

    async def test_rejected_prompt_does_not_consume_its_id(self):
        with open_session({}, workspace=self.folder) as saved:
            malformed, = await self.serve(saved, {**self.prompt, "request_id": "bad"})
            self.assertEqual(malformed["type"], "error")
            for change in ({"workspace_identity": ["0", "1"]}, {"text": " "}):
                event, = await self.serve(saved, {**self.prompt, **change})
                self.assertEqual(event["type"], "prompt_rejected")
                self.assertTrue(event["message"])
            self.assertEqual(self.calls, 0)
            event, = await self.serve(saved, self.prompt, wait_for_turn=True)
            self.assertEqual(event["type"], "prompt_accepted")
            self.assertEqual(self.calls, 1)

    async def test_busy_checkout_rejects_before_claiming_the_prompt(self):
        with open_session({}, workspace=self.folder) as saved:
            with patch.object(saved, "set_busy", side_effect=[None, SessionError("Busy")]):
                event, = await self.serve(saved, self.prompt)
            self.assertEqual(event, {"type": "prompt_rejected", "request_id": self.prompt["request_id"],
                                     "message": "Busy"})
            self.assertEqual(self.calls, 0)
            event, = await self.serve(saved, self.prompt, wait_for_turn=True)
            self.assertEqual(event["type"], "prompt_accepted")
            self.assertEqual(self.calls, 1)

    async def test_replaced_folder_rejected_even_when_request_matches_saved_identity(self):
        with open_session({}, workspace=self.folder) as saved:
            self.folder.rename(self.folder.with_name("old"))
            self.folder.mkdir()
            event, = await self.serve(saved, self.prompt)
            self.assertEqual(event["type"], "prompt_rejected")
            self.assertEqual(self.calls, 0)

    async def test_receipt_failure_does_not_start_the_model_or_leak_details(self):
        with open_session({}, workspace=self.folder) as saved:
            with patch.object(session_store, "claim_prompt", side_effect=sqlite3.OperationalError("private")):
                event, = await self.serve(saved, self.prompt)
            self.assertEqual(event["type"], "prompt_rejected")
            self.assertNotIn("private", event["message"])
            self.assertEqual(self.calls, 0)
