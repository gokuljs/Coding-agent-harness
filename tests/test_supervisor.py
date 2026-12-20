"""Use real tool execution, private copies and scheduler with deterministic model turns."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart

from coding_agent.agent import AgentSession
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.tools import WorkspaceTools


def tool(name, /, **args):
    return ModelResponse([ToolCallPart(name, args)])


def answer(text):
    return ModelResponse([TextPart(text)])


def assign(name, role="implementer", **kwargs):
    return dict(id=name, role=role, assignment=name, **kwargs)


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.events = []
        self.steps = {}
        self.requests = {}
        self.session = AgentSession(self, WorkspaceTools(self.root), self.events.append,
                                    feedback=FeedbackEngine(self.root))
        self.session.configure_verification()
        self.session.enable_supervision({})
        self.addAsyncCleanup(self.session.close)

    async def request(self, messages, tools):
        prompt = next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
        key = prompt.partition("\n")[0]
        self.requests.setdefault(key, []).append((messages, {t.name for t in tools}))
        step = self.steps[key].pop(0)
        return await step() if callable(step) else step

    async def run_prompt(self, prompt="main"):
        await self.session.handle(dict(type="prompt", text=prompt))
        async with asyncio.timeout(15):
            index = 0
            while self.session._task:
                await asyncio.sleep(.005)
                for event in self.events[index:]:
                    if event["type"] == "approval_required":
                        await self.session.handle({"type": "approval", "approval_id": event["approval_id"],
                                                   "approved": True, **({"all": True} if event.get("allow_all") else {})})
                index = len(self.events)
        return [e["text"] for e in self.events if e.get("role") == "assistant"]

    def results(self, key="main"):
        return self.requests[key][-1][0][-1].parts[0].content

    async def test_parallel_writers_visible_to_dependents_and_one_final_answer(self):
        both = asyncio.Event()
        started = set()
        def write(path):
            async def step():
                started.add(path)
                if len(started) == 2:
                    both.set()
                await asyncio.wait_for(both.wait(), 3)
                return tool("write", path=path, content="private")
            return step

        self.steps = {
            "main": [tool("delegate", tasks=[assign("a"), assign("b"),
                       assign("check", "explorer", depends_on=["a", "b"])]), answer("combined")],
            "a": [write("one.md"), answer("first")], "b": [write("two.md"), answer("second")],
            "check": [tool("read", path="one.md"), answer("checked")],
        }
        answers = await self.run_prompt()
        self.assertEqual(answers, ["combined"], self.events)
        self.assertIn("private", self.results("check"))
        self.assertEqual((self.root / "one.md").read_text(), "private")
        self.assertEqual((self.root / "two.md").read_text(), "private")
        self.assertEqual(self.session.feedback.state.changed_files, {"one.md", "two.md"})
        self.assertEqual([r["status"] for r in json.loads(self.results())], ["completed"] * 3)
        self.assertEqual(sum(e["type"] == "approval_required" for e in self.events), 1)

    async def test_solo_disables_hidden_delegation_as_well_as_the_tool_schema(self):
        self.steps = {"Work alone.": [tool("delegate", tasks=[assign("bypass")]), answer("done")]}
        await self.run_prompt("Work alone.")
        self.assertNotIn("delegate", self.requests["Work alone."][0][1])
        self.assertFalse([e for e in self.events if e["type"] == "agent"])
        self.assertIn("alone", self.results("Work alone."))

    async def test_reader_cannot_smuggle_mutating_tools_or_see_parent_history(self):
        self.steps = {
            "main secret": [tool("delegate", tasks=[assign("look", "explorer")]), answer("done")],
            "look": [tool("write", path="oops", content="bad"), answer("done")],
        }
        await self.run_prompt("main secret")
        messages, tools = self.requests["look"][0]
        self.assertNotIn("write", tools)
        self.assertNotIn("main secret", repr(messages))
        self.assertFalse((self.root / "oops").exists())
        self.assertIn("permitted", self.results("look"))
        self.assertFalse([e for e in self.events if e["type"] == "approval_required"])

    async def test_cancel_stops_all_children_while_preserving_original_files(self):
        started = asyncio.Event()
        async def wait():
            started.set()
            await asyncio.Event().wait()
        self.steps = {"main": [tool("delegate", tasks=[assign("long", "explorer")])], "long": [wait]}
        task = asyncio.create_task(self.run_prompt())
        await asyncio.wait_for(started.wait(), 3)
        await self.session.handle({"type": "cancel_prompt"})
        self.assertEqual(await task, ["Prompt cancelled."])
        self.assertIn("cancelled", [e["status"] for e in self.events if e["type"] == "agent"])

    async def test_nested_children_report_only_to_their_parent(self):
        self.steps = {
            "main": [tool("delegate", tasks=[assign("plan", "planner")]), answer("done")],
            "plan": [tool("delegate", tasks=[assign("find", "explorer")]), answer("plan ready")],
            "find": [answer("private details")],
        }
        self.assertEqual(await self.run_prompt(), ["done"])
        self.assertIn("private details", self.results("plan"))
        self.assertNotIn("private details", self.results())
        self.assertIn("plan ready", self.results())

    async def test_three_failed_repairs_survive_three_different_implementers(self):
        from coding_agent.feedback.state import Check, CheckResult, Finding
        class AlwaysFails:
            def checks(self, event, files):
                return [Check("tests", "v1", frozenset({"a.md"}))] if event == "completion_requested" else []

            async def run(self, check):
                return CheckResult("failed", (Finding("a.md", "broken", "bad"),))

        self.session.feedback.providers.append(AlwaysFails())
        self.steps["main"] = [tool("write", path="a.md", content="zero"), answer("ready")]
        for key in ("one", "two", "three", "four"):
            self.steps["main"].extend([tool("delegate", tasks=[assign(key)]), answer("done")])
            self.steps[key] = [tool("write", path="a.md", content=key), answer("done")]
        answers = await self.run_prompt()
        self.assertIn("3 repair attempts", answers[0], answers)
        self.assertNotIn("four", self.requests)
        self.assertFalse((self.root / "a.md").exists())
        self.assertIn("/apply", answers[0])

    async def test_unverified_specialist_change_remains_available_for_review(self):
        self.steps = {
            "main": [tool("delegate", tasks=[assign("code")]), answer("success")],
            "code": [tool("write", path="app.py", content="value = 1"), answer("done")],
        }
        answers = await self.run_prompt()
        self.assertIn("Unverified", answers[0])
        self.assertIn("/apply", answers[0])
        self.assertFalse((self.root / "app.py").exists())
        self.assertIn("value = 1", self.session._pending_patch.preview)

    async def test_combined_regression_must_be_repaired_and_checked_again(self):
        from coding_agent.feedback.state import Check, CheckResult, Finding
        engine = self.session.feedback
        attempts = []
        class CombinedCheck:
            def checks(self, event, files):
                if event in {"before_mutation", "completion_requested"}:
                    return [Check("combined", "test", frozenset({"server.md", "client.md"}))]
                return []

            async def run(self, check):
                client, server = engine.root / "client.md", engine.root / "server.md"
                if client.exists() and server.exists() and server.read_text() not in client.read_text():
                    attempts.append("failed")
                    return CheckResult("failed", (Finding("client.md", "Missing HTTP 401"),))
                attempts.append("passed")
                return CheckResult("passed")

        engine.providers.append(CombinedCheck())
        self.steps = {
            "main": [tool("delegate", tasks=[assign("client"), assign("server")]), answer("premature"),
                     tool("write", path="client.md", content="200 401"), answer("fixed")],
            "client": [tool("write", path="client.md", content="200"), answer("client")],
            "server": [tool("write", path="server.md", content="401"), answer("server")],
        }
        answers = await self.run_prompt()
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0].startswith("fixed"))
        self.assertEqual(attempts, ["passed", "failed", "passed"])
        self.assertEqual(engine.repair_attempts, 1)
        self.assertEqual((self.root / "client.md").read_text(), "200 401")

    def conflict(self):
        self.steps = {
            "main": [tool("delegate", tasks=[assign("a"), assign("b")])],
            "a": [tool("write", path="shared.md", content="one"), answer("a")],
            "b": [tool("write", path="shared.md", content="two"), answer("b")],
        }

    async def test_unresolved_conflict_prevents_partial_publication(self):
        self.conflict()
        self.steps["main"].append(answer("done"))
        answers = await self.run_prompt()
        self.assertIn("conflict", answers[0].lower())
        self.assertFalse((self.root / "shared.md").exists())

    async def test_integration_proposal_only_merges_after_supervisor_review(self):
        self.conflict()
        self.steps["main"].extend([tool("delegate", tasks=[assign("resolve", "integration-agent")]),
                                   tool("review_integration", accept=True), answer("done")])
        self.steps["resolve"] = [tool("write", path="shared.md", content="one and two"), answer("resolved")]
        answers = await self.run_prompt()
        self.assertEqual(answers, ["done"])
        self.assertEqual((self.root / "shared.md").read_text(), "one and two")
        self.assertIn("one and two", self.requests["main"][-2][0][-1].parts[0].content)

    async def test_targeted_steering_restarts_only_affected_assignment(self):
        started = asyncio.Event()
        async def wait():
            started.set()
            await asyncio.Event().wait()

        self.steps = {
            "main": [tool("delegate", tasks=[assign("first", "explorer"), assign("other", "explorer")]),
                     answer("done")],
            "first": [wait, answer("updated")], "other": [answer("unchanged")],
        }
        job = asyncio.create_task(self.run_prompt())
        await asyncio.wait_for(started.wait(), 4)
        await self.session.handle({"type": "steer", "task_id": "first", "text": "new direction"})
        self.assertEqual(await job, ["done"])
        self.assertIn("new direction", repr(self.requests["first"][-1]))
        self.assertEqual(len(self.requests["other"]), 1)
        self.assertIn("updated", self.results())

    async def test_specialist_retry_count_and_tool_progress_survive_completion(self):
        async def transient():
            raise ConnectionRefusedError("private server address")

        self.steps = {"main": [tool("delegate", tasks=[assign("look", "explorer")]), answer("done")],
                      "look": [transient, tool("read", path="note.md"), answer("found it")]}
        (self.root / "note.md").write_text("private note")
        self.assertEqual(await self.run_prompt(), ["done"])
        events = [e for e in self.events if e["type"] == "agent"]
        self.assertEqual(events[-1]["retries"], 1)
        self.assertIn("retry", [e["reason"] for e in events])
        self.assertTrue(any("read" in e["detail"] for e in events if e["status"] == "running"))
        self.assertNotIn("private server address", str(events))

    async def test_child_inherits_explicit_skills_but_cannot_activate_them_for_parent(self):
        from coding_agent.context.limits import ModelLimits
        from coding_agent.context.project import ProjectContext

        for name in ("selected", "other"):
            folder = self.root / ".agents/skills" / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Project knowledge\n---\nFollow rule {name}.")
        self.session._project = ProjectContext(self.root, ModelLimits())
        self.steps = {
            "Use $selected": [tool("delegate", tasks=[assign("look", "explorer")]), answer("done")],
            "look": [tool("activate_skill", name="other"), answer("done")],
        }
        await self.run_prompt("Use $selected")
        self.assertIn("Follow rule selected.", repr(self.requests["look"][0][0]))
        self.assertIn("Follow rule other.", repr(self.requests["look"][1][0]))
        self.assertNotIn("Follow rule other.", self.session._project.skills.active_instructions())
