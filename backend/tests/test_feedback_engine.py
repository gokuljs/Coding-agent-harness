import asyncio
import unittest
from pathlib import Path

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult


class FakeProvider:
    check = Check("lint", "ruff", frozenset({"src/app.py"}))

    def __init__(self):
        self.events = []
        self.runs = 0
        self.started = asyncio.Event()
        self.paused = False

    def checks(self, event, files):
        self.events.append(event)
        yield self.check

    async def run(self, check):
        self.runs += 1
        self.started.set()
        if self.paused:
            await asyncio.Event().wait()
        return CheckResult("passed")


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_many_writes_in_one_model_response_count_as_one_correction(self):
        class Broken(FakeProvider):
            async def run(self, check):
                return CheckResult("failed")

        engine = FeedbackEngine(Path.cwd(), providers=[Broken()])
        for expected in range(4):
            for _ in range(4):
                await engine.after_tool("write", {"path": "src/app.py"}, None, "ok")
            await engine.finish_batch()
            self.assertEqual(engine.repair_attempts, expected)
            self.assertEqual(engine.exhausted, expected == 3)

    async def test_batches_and_completion_share_results(self):
        provider = FakeProvider()
        engine = FeedbackEngine(Path.cwd(), providers=[provider])
        await engine.dispatch("file_changed", {"src/app.py"})
        await engine.dispatch("edit_batch_completed")
        await engine.dispatch("completion_requested")
        self.assertEqual(provider.events, ["file_changed", "edit_batch_completed", "completion_requested"])
        self.assertEqual(provider.runs, 1)
        self.assertEqual(engine.state.results[provider.check].status, "passed")
        await engine.dispatch("file_changed", {"src/other.py"})
        self.assertEqual(provider.runs, 1)

    async def test_concurrent_requests_coalesce_and_new_edits_cancel_stale_work(self):
        provider = FakeProvider()
        provider.paused = True
        engine = FeedbackEngine(Path.cwd(), providers=[provider])
        edit = asyncio.create_task(engine.dispatch("file_changed", {"src/app.py"}))
        await provider.started.wait()
        batch = asyncio.create_task(engine.dispatch("edit_batch_completed"))
        await asyncio.sleep(0)
        self.assertEqual(provider.runs, 1)
        provider.paused = False
        await engine.dispatch("file_changed", {"src/app.py"})
        await asyncio.wait_for(asyncio.gather(batch, edit), timeout=1)
        self.assertEqual(provider.runs, 2)
        self.assertEqual(len(engine.state.history), 1)
