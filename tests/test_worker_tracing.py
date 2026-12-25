import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from coding_agent import worker
from coding_agent.microvm import MicroVMTools


class WorkerTracing(unittest.IsolatedAsyncioTestCase):
    def test_initial_trace_screens_configured_credentials(self):
        with worker._open_session_trace("test", {"OPENAI_API_KEY": "nonstandard-value"}) as trace:
            self.assertIn("nonstandard-value", trace._credentials)

    def test_opt_out_detaches_live_children_and_sandbox_callbacks(self):
        trace = Mock()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tools = MicroVMTools(root, "eu-west-1", "image", "version")
        activity = Mock()
        session = worker.create_session(object(), tools, Mock(), trace=trace, activity=activity)
        self.addAsyncCleanup(tools.close)
        self.addAsyncCleanup(session.close)
        child = SimpleNamespace(_telemetry=Mock())
        session._supervisor = SimpleNamespace(sessions={None: session, "child": child})
        tools.activity("Upload", "allowed")
        trace.observe.assert_called_once_with("sandbox_activity", {"label": "Upload", "text": "allowed"})
        worker._stop_tracing(session)
        trace.stop.assert_called_once()
        session._sandbox_activity("Next", "private")
        self.assertIsNone(child._telemetry)
        self.assertEqual(trace.observe.call_count, 1)
        activity.assert_called_with("Next", "private")

    def test_failed_export_warns_without_disclosing_exception(self):
        with patch.object(worker, "configure_logfire") as configure:
            configure.return_value.force_flush.side_effect = RuntimeError("private")
            events = []
            with worker.session_trace("test", {}, events.append, None):
                pass
            self.assertEqual(events, [{"type": "warning", "message": "Logfire could not finish exporting the session."}])
