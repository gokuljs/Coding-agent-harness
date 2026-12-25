import asyncio

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.usage import RequestUsage

from coding_agent.telemetry import SessionTrace
from coding_agent.tools import WorkspaceTools
from coding_agent.worker import create_session
from tests.test_session_integration import integrate, publish
from tests.test_session_worktrees import Repository, git


class Resolution(Repository):
    def setUp(self):
        super().setUp()
        first = self.enterContext(self.start(self.sub))
        first.set_busy(False)
        self.child = self.enterContext(self.start(self.sub))
        publish(self.child, "code.txt", "child side\n")
        (self.sub / "code.txt").write_text("parent side\n")
        git(self.parent, "add", "app")
        git(self.parent, "commit", "-qm", "Cause a conflict")
        self.calls = []
        self.events = []
        self.response = ModelResponse([TextPart("combined\n")], usage=RequestUsage(input_tokens=6, output_tokens=3))
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        self.exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.trace = self.enterContext(SessionTrace("resolver", tracer=provider.get_tracer("test"), share_messages=True))

    async def request(self, messages, tools):
        self.calls.append((messages, tools))
        return self.response

    def session(self, settings=None):
        session = create_session(self, WorkspaceTools(self.child.data.workspace), self.events.append, trace=self.trace)
        session.enable_supervision(settings or {})
        self.addCleanup(lambda: asyncio.run(session.close()))
        return session

    def run_resolution(self, session, before=None):
        from coding_agent.resolution import resolve_conflicts

        async def resolve(root, paths):
            if before:
                before(root, paths)
            return await resolve_conflicts(session, root, paths)

        async def approve(preview):
            self.assertIn("+combined", preview)
            return True

        return integrate(self.child, resolve=resolve, approve=approve)

    def test_metered_resolution_only_sees_the_disposable_conflict_without_tools(self):
        session = self.session()
        session._history = list(self.child.data.messages)
        outcome = self.run_resolution(session)
        self.assertEqual(outcome.status, "integrated", outcome.message)
        (messages, tools), = self.calls
        self.assertEqual(tools, [])
        self.assertIn("child side", str(messages))
        self.assertIn("parent side", str(messages))
        self.assertNotIn("start", str(messages))
        self.assertEqual(session._history, self.child.data.messages)
        self.assertEqual(session._supervisor.spending.totals()["tokens"], 9)
        self.assertEqual((self.sub / "code.txt").read_text(), "combined\n")
        self.assertEqual((self.child.data.workspace / "code.txt").read_text(), "child side\n")
        spans = self.exporter.get_finished_spans()
        self.assertTrue(any(s.name == "Model messages" and "combined" in s.to_json() for s in spans))

    def test_budget_rejection_and_malformed_outputs_keep_both_originals(self):
        self.assertEqual(self.run_resolution(self.session({"CIPHER_MODEL_BUDGET_USD": "0"})).status, "blocked")
        self.assertEqual(self.calls, [])
        for response in (ModelResponse([ToolCallPart("bash", {"command": "bad"})]),
                         ModelResponse([TextPart("partial")], finish_reason="length"),
                         ModelResponse([TextPart("api_key=secret-canary")])):
            self.response = response
            self.assertEqual(self.run_resolution(self.session()).status, "blocked")
            self.assertEqual((self.sub / "code.txt").read_text(), "parent side\n")
            self.assertEqual((self.child.data.workspace / "code.txt").read_text(), "child side\n")
        self.assertNotIn("secret-canary", "".join(s.to_json() for s in self.exporter.get_finished_spans()))
        self.assertNotIn("secret-canary", repr(self.events))

    def test_no_model_call_for_real_checkout_or_a_path_outside_the_conflicts(self):
        from coding_agent.resolution import resolve_conflicts
        session = self.session()
        for workspace in (self.sub, self.child.data.workspace):
            self.assertFalse(asyncio.run(resolve_conflicts(session, workspace, ["code.txt"])))
        for target in ("../private", ".env", "extra.txt"):
            with self.subTest(path=target):
                result = self.run_resolution(session, lambda _, paths: paths.append(target))
                self.assertEqual(result.status, "blocked")
        self.assertEqual(self.calls, [])

    def test_edit_during_model_request_cannot_be_overwritten(self):
        current = []

        async def delayed_response(messages, tools):
            current[0].write_text("different")
            return self.response

        self.request = delayed_response
        result = self.run_resolution(self.session(), lambda root, paths: current.append(root / paths[0]))
        self.assertEqual(result.status, "blocked")
        self.assertEqual((self.sub / "code.txt").read_text(), "parent side\n")

    def test_credential_in_a_conflict_prevents_the_request(self):
        self.assertEqual(self.run_resolution(self.session({"OPENAI_API_KEY": "child side"})).status, "blocked")
        self.assertEqual(self.calls, [])
