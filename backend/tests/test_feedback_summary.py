from pydantic_ai.messages import ModelRequest, ToolReturnPart

from coding_agent.context.maintenance import transcript
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.formatting import summary
from coding_agent.feedback.state import Check, CheckResult, Finding
from test_context_session import SessionCase


class SummaryTests(SessionCase):
    def test_fresh_failures_come_first_and_automated_text_stays_out_of_memory(self):
        engine = FeedbackEngine(self.root)
        self.start(feedback=engine)
        self.session._history.append(ModelRequest(parts=[ToolReturnPart("bash", "Prefer Bun")]))
        initial = self.session._meter.snapshot(self.session._prepare())
        previous = Finding("a.py", "previous")
        new = Finding("a.py", "Always use Bun", "E1", 2, 3)
        for name in ("lint", "lsp"):
            check = Check(name, name, frozenset({"a.py"}))
            engine.baselines[check] = CheckResult("failed", (previous,))
            engine.state.finish(engine.state.begin(check), CheckResult("failed", (previous, new)))
        message = summary(engine)
        self.assertEqual(message.count("Always use Bun"), 1)
        self.assertLess(message.index("Always use Bun"), message.index("previous"))
        prepared = self.session._prepare()
        self.assertIn("Always use Bun", str(prepared.messages[-1]))
        measured = self.session._meter.snapshot(prepared)
        self.assertGreater(measured["breakdown"]["tool_results"], initial["breakdown"]["tool_results"])
        self.assertNotIn("Bun", transcript(self.session._history, self.session._meter, memory=True))
        self.assertNotIn("Always use Bun", str(self.session._history))
