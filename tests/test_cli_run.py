import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent import cli


class RunCommand(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.settings = {"CODING_AGENT_PROVIDER": "openai", "CODING_AGENT_MODEL": "default"}
        self.enterContext(patch.object(cli, "load_settings", side_effect=self.settings.copy))
        self.request = AsyncMock(return_value=ModelResponse([TextPart("Task complete")]))
        self.provider = self.enterContext(patch("coding_agent.run.configured_model",
                                                return_value=SimpleNamespace(request=self.request)))

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", None):
            code = cli.main(["run", "--workspace", str(self.workspace), *args])
        self.assertEqual(errors.getvalue(), "")
        return code, output.getvalue()

    def test_override_uses_existing_engine_without_stdin(self):
        code, text = self.invoke("inspect", "--provider", "openrouter", "--model", "team/model")
        self.assertEqual(code, 0, text)
        self.assertIn("Task complete", text)
        settings, = self.provider.call_args.args
        self.assertEqual(settings["CODING_AGENT_MODEL"], "team/model")
        self.assertEqual(settings["CODING_AGENT_PROVIDER"], "openrouter")
        self.assertEqual(self.settings["CODING_AGENT_MODEL"], "default")
        self.assertIn("delegate", {tool.name for tool in self.request.call_args.args[1]})

    def test_error_body_is_private(self):
        self.request.side_effect = RuntimeError("secret")
        code, text = self.invoke("inspect")
        self.assertEqual(code, 1)
        self.assertNotIn("secret", text)

    def test_invalid_workspace(self):
        code, _ = self.invoke("inspect", "-w", str(self.workspace / "missing"))
        self.assertEqual(code, 2)
        self.provider.assert_not_called()

    def test_budget_limit(self):
        self.settings["CIPHER_MODEL_BUDGET_USD"] = "0"
        self.assertEqual(self.invoke("inspect")[0], 4)
        self.request.assert_not_awaited()

    def test_blocker(self):
        self.request.return_value = ModelResponse([ToolCallPart("report_blocker", {"reason": "Missing spec"})])
        code, text = self.invoke("inspect")
        self.assertEqual(code, 5)
        self.assertIn("Missing spec", text)

    def test_single_result_with_unverified_changes(self):
        self.request.side_effect = [
            ModelResponse([ToolCallPart("write", {"path": "module.py", "content": "value = 1"})]),
            ModelResponse([TextPart("Done")]),
        ]
        code, output = self.invoke("make changes", "--output", "json")
        result = json.loads(output)
        self.assertEqual((code, result["verification"], result["status"]), (3, "unverified", "unverified"))
        self.assertEqual(result["files_modified"], 1)
        self.assertTrue((self.workspace / "module.py").is_file())
        self.assertNotEqual(result["session_id"], result["run_id"])
        self.assertIn("cost_usd", result)
        self.assertIn("duration_ms", result)

    def test_stream_contains_progress_but_no_raw_tool_data(self):
        (self.workspace / "note.md").write_text("private contents")
        self.request.side_effect = [
            ModelResponse([ToolCallPart("read", {"path": "note.md"})]),
            ModelResponse([TextPart("Done")]),
        ]
        code, output = self.invoke("private prompt", "--output", "stream-json")
        self.assertEqual(code, 0, output)
        rows = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([row["type"] for row in rows], ["started", "tool", "tool", "completed"])
        self.assertEqual(len({row["run_id"] for row in rows}), 1)
        self.assertEqual(rows[-1]["result"], "Done")
        self.assertNotIn("private", output)
        self.assertNotIn("note.md", output)

    def test_failed_stream_still_ends_with_a_result(self):
        self.settings["CIPHER_MODEL_BUDGET_USD"] = "0"
        code, output = self.invoke("inspect", "--output", "stream-json")
        row = json.loads(output.splitlines()[-1])
        self.assertEqual((code, row["type"], row["status"]), (4, "failed", "budget_exhausted"))
