"""Drive the worker's actual input and approval loop with deterministic checks."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent import worker
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult, Finding
from coding_agent.tools import WorkspaceTools


class FixtureChecks:
    def __init__(self, path):
        self.path = path
        self.checked = []

    def checks(self, event, files):
        if event in ("file_changed", "completion_requested"):
            yield Check("lsp", "fixture diagnostics", files)
        if event in ("edit_batch_completed", "completion_requested"):
            yield Check("tests", "fixture suite", files)

    async def run(self, check):
        text = self.path.read_text()
        self.checked.append((check.name, text))
        if check.name == "lsp" and text == "typo":
            return CheckResult("failed", (Finding("answer.py", "Undefined symbol"),))
        if check.name == "tests" and text != "42":
            return CheckResult("failed", (Finding("answer.py", "Expected 42"),))
        return CheckResult("passed")


class ScriptedRepair:
    def __init__(self):
        self.responses = iter(("typo", "41", None, "42", "43", None, "42", None))
        self.requests = []

    async def request(self, messages, tools):
        self.requests.append(str(messages[-1]))
        next_value = next(self.responses)
        if next_value is None:
            return ModelResponse([TextPart(f"Finished on call {len(self.requests)}")])
        return ModelResponse([ToolCallPart("write", {"path": "answer.py", "content": next_value})])


class WorkerRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_a_verified_answer_reaches_the_terminal(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checks = FixtureChecks(root / "answer.py")
        model = ScriptedRepair()
        engine = FeedbackEngine(root, providers=[checks])
        reader, writer = os.pipe()
        stdin = self.enterContext(os.fdopen(reader, "rb"))
        self.addCleanup(os.close, writer)
        events = asyncio.Queue()

        def send(**request):
            os.write(writer, (json.dumps(request) + "\n").encode())

        with (
            patch.object(worker, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=stdin))),
            patch.object(worker, "_emit", events.put_nowait),
            patch.object(worker, "FeedbackEngine", return_value=engine),
        ):
            task = asyncio.create_task(worker._serve(model, WorkspaceTools(root)))
            progress = []
            messages = []
            try:
                send(type="prompt", text="Fix the answer")
                async with asyncio.timeout(5):
                    while True:
                        event = await events.get()
                        if event["type"] == "approval_required":
                            self.assertEqual(event["name"], "write")
                            send(type="approval", approval_id=event["approval_id"], approved=True)
                        if event["type"] == "verification":
                            progress.append(event)
                        if event.get("role") == "assistant":
                            messages.append(event["text"])
                        if messages and event.get("phase") == "idle":
                            break
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(any(e["status"] == "running" for e in progress))
        first_review = next(i for i, event in enumerate(progress)
                            if event["name"] == "review" and event["status"] == "running")
        # The first edit fails required checks, then the optional review passes.
        self.assertEqual(progress[first_review + 1]["status"], "failed")
        self.assertIn(progress[first_review + 1]["name"], {"lsp", "tests"})
        self.assertEqual(progress[-1]["status"], "passed")
        self.assertGreaterEqual(progress[-1]["duration_ms"], 0)
        self.assertNotIn("Expected 42", str(progress))
        self.assertGreater(progress[-1]["repairs"], 0)
        self.assertEqual(len(messages), 1)
        self.assertIn("Finished on call 8", messages[0])
        self.assertIn("Undefined symbol", model.requests[1])
        self.assertIn("Expected 42", model.requests[2])
        self.assertEqual([text for name, text in checks.checked if name == "tests"],
                         ["typo", "41", "42", "43", "42"])

    def test_unavailable_checker_does_not_hide_a_repairable_failure(self):
        from coding_agent.feedback.verification import assess

        engine = FeedbackEngine(Path.cwd())
        lsp = Check("lsp", "missing", frozenset({"answer.py"}))
        tests = Check("tests", "suite", lsp.files)
        engine.state.finish(engine.state.begin(lsp), CheckResult("unavailable"))
        engine.state.finish(engine.state.begin(tests), CheckResult("failed"))
        self.assertEqual(assess(engine, {lsp, tests}).action, "blocked")
        engine.state.finish(engine.state.begin(tests), CheckResult("passed"))
        self.assertEqual(assess(engine, {lsp, tests}).action, "unverified")
