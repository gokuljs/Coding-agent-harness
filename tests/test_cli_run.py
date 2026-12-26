import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.usage import RequestUsage

from coding_agent import cli, worker
from coding_agent.feedback.verification import Verdict
from coding_agent.sessions import open_session, read_snapshot


class RunCommand(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)}))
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

    def test_run_help_explains_automatic_writes_and_unverified_success(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as result:
            cli.main(["run", "--help"])
        self.assertEqual(result.exception.code, 0)
        for term in ("existing files", "verification=unverified", "applied_files", "pending_changes"):
            self.assertIn(term, " ".join(output.getvalue().split()))

    def test_override_uses_existing_engine_without_stdin(self):
        code, text = self.invoke("inspect", "--provider", "openrouter", "--model", "team/model")
        self.assertEqual(code, 0, text)
        self.assertIn("Task complete", text)
        settings, = self.provider.call_args.args
        self.assertEqual(settings["CODING_AGENT_MODEL"], "team/model")
        self.assertEqual(settings["CODING_AGENT_PROVIDER"], "openrouter")
        self.assertEqual(self.settings["CODING_AGENT_MODEL"], "default")
        self.assertIn("delegate", {tool.name for tool in self.request.call_args.args[1]})

    def test_provider_change_requires_a_matching_model(self):
        _, output = self.invoke("start", "--output", "json")
        key = json.loads(output)["session_id"]
        for options in ([], ["--resume", key]):
            code, output = self.invoke("inspect", "--provider", "anthropic", *options)
            self.assertEqual(code, 2, output)
            self.assertIn("--model", output)
        self.request.assert_awaited_once()
        self.assertEqual(self.invoke("same provider", "--provider", "OpenAI")[0], 0)

    def test_list_models_uses_the_session_provider_without_changing_it(self):
        _, output = self.invoke("start", "--provider", "openrouter", "--model", "org/id", "--output", "json")
        key = json.loads(output)["session_id"]
        with patch("coding_agent.providers.available_models", return_value=[]) as catalog:
            self.assertEqual(cli.main(["models", "--resume", key]), 0)
            self.assertEqual(catalog.call_args.args[0]["CODING_AGENT_PROVIDER"], "openrouter")
            self.assertEqual(cli.main(["models", "--resume", key, "--provider", "openai"]), 0)
            self.assertEqual(catalog.call_args.args[0]["CODING_AGENT_PROVIDER"], "openai")
        self.assertEqual(read_snapshot(key).provider, "openrouter")

    def test_error_body_is_private(self):
        self.request.side_effect = RuntimeError("secret")
        code, text = self.invoke("inspect")
        self.assertEqual(code, 1)
        self.assertNotIn("secret", text)

    def test_save_error_preserves_applied_changes_and_usage(self):
        self.request.side_effect = [
            ModelResponse([ToolCallPart("write", {"path": "note.md", "content": "saved"})]),
            ModelResponse([TextPart("Created note")], usage=RequestUsage(input_tokens=15, output_tokens=3)),
        ]
        with patch("coding_agent.sessions.SessionFile.save", side_effect=OSError("secret")):
            code, text = self.invoke("write note", "--output", "json")
        result = json.loads(text)
        self.assertEqual((code, result["files_modified"], result["tokens"]), (1, 1, 18))
        self.assertFalse(result["session_saved"])
        self.assertIn("Created note", result["result"])
        self.assertIn("Could not save", result["result"])
        self.assertNotIn("secret", text)

    def test_first_proposal_can_be_reopened_if_final_save_fails(self):
        from coding_agent import recovery
        self.request.side_effect = [
            ModelResponse([ToolCallPart("write", {"path": "note.md", "content": "saved"})]),
            ModelResponse([TextPart("Created note")]),
        ]
        with (patch("coding_agent.sessions.SessionFile.save", side_effect=OSError("stop")),
              patch.object(recovery, "mark_applying", side_effect=OSError("interrupted"))):
            code, text = self.invoke("write note", "--output", "json")
        key = json.loads(text)["session_id"]
        self.assertEqual(code, 1)
        self.assertFalse((self.workspace / "note.md").exists())
        with open_session(self.settings.copy(), resume=key, isolated=True) as saved:
            self.assertEqual(list(saved.data.transcript()), [{"type": "message", "role": "user", "text": "write note"}])
            self.assertIn("+saved", recovery.load(key, self.workspace).preview)

    def test_cleanup_failure_still_saves_the_conversation(self):
        with patch("coding_agent.agent.AgentSession.close", side_effect=RuntimeError("secret")):
            code, text = self.invoke("inspect", "--output", "json")
        result = json.loads(text)
        self.assertEqual((code, result["session_saved"]), (1, True))
        self.assertIn("cleanup", result["result"])
        self.assertNotIn("secret", text)
        self.assertIn("Task complete", str(read_snapshot(result["session_id"]).messages))

    def test_invalid_workspace(self):
        code, _ = self.invoke("inspect", "-w", str(self.workspace / "missing"))
        self.assertEqual(code, 2)
        self.provider.assert_not_called()

    def test_untrusted_guest_is_rejected_before_upload(self):
        self.settings.update(CIPHER_MICROVM_IMAGE_ARN="arn:aws:lambda:region:1:microvm-image:unknown",
                             CIPHER_MICROVM_IMAGE_VERSION="1")
        env = {"XDG_STATE_HOME": str(self.state), "XDG_CONFIG_HOME": str(self.state / "config")}
        with patch.dict(os.environ, env, clear=True), patch("coding_agent.microvm.MicroVMTools._initialize") as upload:
            code, text = self.invoke("inspect", "--execution", "microvm")
        self.assertEqual(code, 2, text)
        self.assertIn("Pin the MicroVM image", text)
        self.request.assert_not_awaited()
        upload.assert_not_awaited()

    def test_budget_limit(self):
        self.settings["CIPHER_MODEL_BUDGET_USD"] = "0"
        self.assertEqual(self.invoke("inspect")[0], 4)
        self.request.assert_not_awaited()

    def test_blocker(self):
        self.request.return_value = ModelResponse([ToolCallPart("report_blocker", {"reason": "Missing spec"})])
        code, text = self.invoke("inspect")
        self.assertEqual(code, 5)
        self.assertIn("Missing spec", text)

    def test_no_applicable_check_applies_new_and_existing_files_with_a_warning(self):
        for mode in ("text", "json", "stream-json"):
            with self.subTest(output=mode):
                new = self.workspace / f"new_{mode}.py"
                existing = self.workspace / f"existing_{mode}.py"
                existing.write_text("value = 0")
                self.request.side_effect = [
                    ModelResponse([
                        ToolCallPart("write", {"path": new.name, "content": "value = 1"}),
                        ToolCallPart("write", {"path": existing.name, "content": "value = 2"}),
                    ]),
                    ModelResponse([TextPart("Done")]),
                ]
                code, output = self.invoke("make changes", "--output", mode)
                self.assertEqual(code, 0, output)
                self.assertEqual(new.read_text(), "value = 1")
                self.assertEqual(existing.read_text(), "value = 2")
                if mode == "text":
                    self.assertIn("completed · 2 files changed · verification unverified", output)
                    self.assertIn("Done", output)
                    self.assertIn(f"Applied {existing.name!r}", output)
                    self.assertIn(f"Applied {new.name!r}", output)
                    self.assertRegex(output, r"Warning.*Unverified.*No applicable verification")
                    continue
                result = json.loads(output if mode == "json" else output.splitlines()[-1])
                if mode == "stream-json":
                    self.assertEqual(result["type"], "completed")
                self.assertEqual((result["status"], result["verification"]), ("completed", "unverified"))
                self.assertIn("Done", result["result"])
                self.assertRegex(result["result"], r"Warning.*Unverified.*No applicable verification")
                self.assertEqual(result["files_modified"], 2)
                self.assertEqual(result["applied_files"], [existing.name, new.name])
                self.assertFalse(result["pending_changes"])
                self.assertNotEqual(result["session_id"], result["run_id"])
                self.assertIn("cost_usd", result)
                self.assertIn("duration_ms", result)

    def test_required_check_failure_keeps_unapplied_changes_for_review(self):
        existing = self.workspace / "existing.py"
        existing.write_text("value = 0")
        for action, detail, mode in (("blocked", "tests failed", "json"),
                                     ("unverified", "tests unavailable", "stream-json")):
            with self.subTest(action=action):
                self.request.side_effect = [
                    ModelResponse([ToolCallPart("write", {"path": existing.name, "content": "value = 1"})]),
                    ModelResponse([TextPart("Done")]),
                ]
                with patch("coding_agent.agent.AgentSession._verify_completion", return_value=Verdict(action, detail)):
                    code, output = self.invoke("make changes", "--output", mode)
                result = json.loads(output if mode == "json" else output.splitlines()[-1])
                self.assertNotEqual(code, 0, output)
                if mode == "stream-json":
                    self.assertEqual(result["type"], "failed")
                self.assertTrue(result["pending_changes"])
                self.assertEqual(result["files_modified"], 0)
                self.assertIn(detail, result["result"])
                self.assertEqual(existing.read_text(), "value = 0")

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

    def test_resume_restores_provider_history_and_model_for_one_session(self):
        self.settings["OPENAI_API_KEY"] = "private-key-value"
        code, text = self.invoke("remember this", "--model", "special", "--output", "json")
        first = json.loads(text)
        self.assertEqual(code, 0, text)
        key = first["session_id"]
        database = self.state / "cipher" / "store" / "history.sqlite3"
        self.assertEqual(database.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"private-key-value", database.read_bytes())
        self.assertFalse((self.state / "cipher" / "sessions" / f"{key}.json").exists())
        self.settings["CODING_AGENT_PROVIDER"] = "anthropic"
        code, text = self.invoke("--resume", key, "continue", "--output", "json")
        self.assertEqual(code, 0, text)
        resumed = json.loads(text)
        self.assertEqual((resumed["session_id"], resumed["provider"], resumed["model"]), (key, "openai", "special"))
        self.assertNotEqual(first["run_id"], resumed["run_id"])
        self.assertIn("remember this", str(self.request.call_args.args[0]))
        self.assertEqual(self.invoke("--resume", key, "switch", "--model", "other")[0], 0)
        self.assertIn("openai/other", self.invoke("--resume", key, "again")[1])
        self.assertIn("anthropic/default", self.invoke("new")[1])

    def test_resume_rejects_wrong_workspace_and_bad_id(self):
        _, text = self.invoke("hello", "--output", "json")
        key = json.loads(text)["session_id"]
        self.assertEqual(self.invoke("go", "--resume", key, "-w", str(self.state))[0], 2)
        self.assertEqual(self.invoke("go", "--resume", "../escape")[0], 2)
        self.request.assert_awaited_once()

    def test_resume_without_workspace_keeps_tools_and_screens_credentials(self):
        (self.workspace / "note.md").write_text("remembered tool value")
        self.request.side_effect = [
            ModelResponse([ToolCallPart("read", {"path": "note.md"})]),
            ModelResponse([TextPart("Done")]),
            ModelResponse([TextPart("Continuing")]),
        ]
        _, output = self.invoke("read note. api_key=private-value", "--output", "json")
        key = json.loads(output)["session_id"]
        snapshot = read_snapshot(key)
        self.assertNotIn("private-value", str(snapshot.messages))
        self.assertIn("remembered tool value", str(snapshot.messages))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["run", "--resume", key, "go"]), 0)
        self.assertIn("remembered tool value", str(self.request.call_args.args[0]))

    def test_session_cannot_run_concurrently_or_move_to_a_replaced_workspace(self):
        _, output = self.invoke("start", "--output", "json")
        key = json.loads(output)["session_id"]
        with open_session(self.settings.copy(), resume=key):
            self.assertEqual(self.invoke("second", "--resume", key)[0], 2)
        self.workspace.rename(self.state / "first")
        self.workspace.mkdir()
        self.assertEqual(self.invoke("third", "--resume", key)[0], 2)
        self.request.assert_awaited_once()

    def test_session_directory_stays_outside_project(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.workspace)}):
            self.assertEqual(self.invoke("go")[0], 2)
        self.assertFalse((self.workspace / "cipher").exists())

    def test_interactive_launcher_does_not_import_the_agent(self):
        # Use a fresh interpreter: the rest of this test suite imports both modules.
        script = """
import os, sys
sys.modules["argparse"] = None
sys.modules["coding_agent.providers"] = None
sys.modules["coding_agent.sessions"] = None
from coding_agent import cli
os.execv = lambda path, argv: sys.exit(0)
cli.main([])
"""
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_interactive_launcher_uses_saved_workspace(self):
        _, output = self.invoke("start", "--output", "json")
        key = json.loads(output)["session_id"]
        with patch("os.execv", side_effect=SystemExit(0)) as launch, self.assertRaises(SystemExit):
            cli.main(["--resume", key])
        self.assertEqual(launch.call_args.args[1][1:], ["--resume", key, "--workspace", str(self.workspace)])

    def test_start_script_routes_resume_through_workspace_lookup_once(self):
        uv = self.state / "uv"
        uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        uv.chmod(0o700)
        env = dict(os.environ, PATH=f"{self.state}:{os.environ['PATH']}", CIPHER_BUN="false")

        def launch(*args):
            return subprocess.run([cli.CHECKOUT / "start.sh", "--resume", "id", *args], cwd=self.state,
                                  env=env, capture_output=True, text=True, timeout=10)

        self.assertEqual(launch().stdout.splitlines()[-3:], ["cipher", "--resume", "id"])
        self.assertIn("Set CIPHER_BUN", launch("--workspace", str(self.workspace)).stderr)

    def test_start_script_routes_reset_to_the_cli_without_opening_the_terminal(self):
        uv = self.state / "uv"
        uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        uv.chmod(0o700)
        env = dict(os.environ, PATH=f"{self.state}:{os.environ['PATH']}", CIPHER_BUN="false")
        result = subprocess.run([cli.CHECKOUT / "start.sh", "reset", "--legacy-only"], cwd=self.state,
                                env=env, capture_output=True, text=True, timeout=10, check=True)
        self.assertEqual(result.stdout.splitlines()[-3:], ["cipher", "reset", "--legacy-only"])

    def test_preview_starts_the_terminal_without_running_the_backend(self):
        bun = self.state / "bun"
        bun.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        bun.chmod(0o700)
        uv = self.state / "uv"
        uv.write_text("#!/bin/sh\nexit 99\n")
        uv.chmod(0o700)
        env = dict(os.environ, PATH=f"{self.state}:{os.environ['PATH']}", CIPHER_BUN=str(bun))
        preview = subprocess.run([cli.CHECKOUT / "start.sh", "--preview"], cwd=self.state,
                                 env=env, capture_output=True, text=True, timeout=10, check=True)
        self.assertEqual(preview.stdout.splitlines()[-3:],
                         ["--no-env-file", str(cli.CHECKOUT / "tui/src/main.tsx"), "--preview"])

    def test_switch_to_interactive_restores_approval_then_back_to_cli(self):
        _, output = self.invoke("first request", "--model", "chosen", "--output", "json")
        key = json.loads(output)["session_id"]
        self.request.side_effect = [
            ModelResponse([ToolCallPart("write", {"path": "note.md", "content": "draft"})]),
            ModelResponse([TextPart("Interactive reply")]),
            ModelResponse([TextPart("Back in the CLI")]),
        ]
        read, write = os.pipe()
        reader = self.enterContext(os.fdopen(read, "rb"))
        writer = self.enterContext(os.fdopen(write, "wb", buffering=0))
        writer.write(b'{"type":"prompt","text":"interactive edit"}\n')
        events = []

        def emit(event):
            events.append(event)
            if event["type"] == "approval_required":
                writer.write(json.dumps({"type": "approval", "approval_id": event["approval_id"],
                                         "approved": False}).encode() + b"\n")
            if event.get("phase") == "idle" and sum(e.get("phase") == "idle" for e in events) == 2:
                writer.close()

        with (patch.object(worker, "load_settings", side_effect=self.settings.copy),
              patch.object(worker, "configured_model", self.provider),
              patch.object(worker, "_emit", emit), patch.object(worker, "_log"),
              patch("sys.stdin", SimpleNamespace(buffer=reader))):
            self.assertEqual(worker.main(["--resume", key]), 0)
        self.assertTrue(any(e.get("text") == "first request" for e in events))
        self.assertTrue(any(e["type"] == "approval_required" for e in events))
        self.assertFalse((self.workspace / "note.md").exists())
        code, text = self.invoke("--resume", key, "continue")
        self.assertEqual(code, 0, text)
        self.assertIn("openai/chosen", text)
        self.assertIn("Interactive reply", str(self.request.call_args.args[0]))
