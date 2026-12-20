"""One MicroVM must serve parallel writers and later prompts without publishing early."""

import asyncio
import json
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart

from coding_agent.agent import AgentSession
from coding_agent.feedback.engine import FeedbackEngine

if __package__:
    from .test_microvm_agents import GuestCase
else:
    from test_microvm_agents import GuestCase


class GuestSupervision(GuestCase):
    async def test_parallel_writers_dependent_reader_and_later_prompt_use_one_guest(self):
        tasks = [
            dict(id="a", assignment="a", role="implementer"),
            dict(id="b", assignment="b", role="implementer"),
            dict(id="review", assignment="review", role="explorer", depends_on=["a", "b"]),
        ]
        commands = {
            "main": ToolCallPart("delegate", {"tasks": tasks}),
            "a": ToolCallPart("write", {"path": "a.md", "content": "first"}),
            "b": ToolCallPart("write", {"path": "b.md", "content": "second"}),
            "review": ToolCallPart("read", {"path": "a.md"}),
            "later": ToolCallPart("read", {"path": "b.md"}),
        }
        results = {}
        both = asyncio.Barrier(2)

        async def request(messages, tools):
            key = next(p.content for m in reversed(messages) for p in m.parts if isinstance(p, UserPromptPart))
            key = key.splitlines()[0]
            if key in commands:
                if key in ("a", "b"):
                    await asyncio.wait_for(both.wait(), timeout=3)
                return ModelResponse([commands.pop(key)])
            results[key] = messages[-1].parts[0].content
            return ModelResponse([TextPart(f"finished {key}")])

        events = asyncio.Queue()
        session = AgentSession(SimpleNamespace(request=request), self.main, events.put_nowait,
                               feedback=FeedbackEngine(self.host, "microvm"),
                               sandbox_activity=lambda *_: None, review_patch=self.main.review_patch)
        self.addAsyncCleanup(session.close)
        session.configure_verification(self.main)
        session.enable_supervision({})
        reviews = []
        answers = []

        async def send(message, *, apply=False):
            await session.handle(message)
            async with asyncio.timeout(10):
                while True:
                    event = await events.get()
                    self.assertNotEqual(event["type"], "error", event)
                    if event.get("role") == "assistant":
                        answers.append(event["text"])
                    if event["type"] == "approval_required":
                        is_apply = event["name"] == "apply_patch"
                        if is_apply:
                            reviews.append(event["details"])
                            self.assertFalse(event.get("allow_all"))
                        await session.handle({"type": "approval", "approval_id": event["approval_id"],
                                              "approved": apply or not is_apply})
                    if event.get("phase") == "idle":
                        return

        await send({"type": "prompt", "text": "main"})
        self.assertIn("first", results["review"])
        self.assertEqual([row["status"] for row in json.loads(results["main"])], ["completed"] * 3)
        self.assertEqual(answers, ["finished main"])
        self.assertEqual(self.runner.children, {})
        await send({"type": "apply_patch"})
        self.assertFalse((self.host / "a.md").exists())
        self.assertFalse((self.host / "b.md").exists())
        await send({"type": "prompt", "text": "later"})
        self.assertIn("second", results["later"])
        await send({"type": "apply_patch"}, apply=True)
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[0], reviews[1])
        self.assertEqual((self.host / "a.md").read_text(), "first")
        self.assertEqual((self.host / "b.md").read_text(), "second")
        self.aws.run_microvm.assert_called_once()
        self.aws.terminate_microvm.assert_not_called()
