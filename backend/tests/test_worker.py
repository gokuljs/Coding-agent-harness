from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from coding_agent import worker
from coding_agent.recording import load_recording
from fixtures.worker_model import ScriptedModel


WORKER_FIXTURE = Path(__file__).with_name("fixtures") / "worker_model.py"


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.note = self.workspace / "note.txt"
        self.note.write_text("Original\n")
        self.recordings = self.workspace / "test-recordings"
        self.events: list[dict[str, Any]] = []

    async def start(self) -> None:
        self.worker = await asyncio.create_subprocess_exec(
            sys.executable, str(WORKER_FIXTURE), "--workspace", str(self.workspace),
            cwd=self.workspace,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={
                "PATH": os.defpath,
                "CIPHER_EXECUTION": "local",
                "CIPHER_RECORDINGS_DIR": str(self.recordings),
            },
        )
        self.addAsyncCleanup(self.stop)
        await self.event("status", phase="idle")

    async def stop(self) -> None:
        self.worker.stdin.close()
        try:
            await asyncio.wait_for(self.worker.wait(), 5)
        except TimeoutError:
            self.worker.kill()
            await self.worker.wait()
            raise

    async def send(self, *requests: dict[str, Any]) -> None:
        frame = "".join(json.dumps(request) + "\n" for request in requests)
        self.worker.stdin.write(frame.encode("utf-8"))
        await self.worker.stdin.drain()

    async def event(self, event_type: str, **fields: Any) -> dict[str, Any]:
        try:
            async with asyncio.timeout(5):
                while True:
                    line = await self.worker.stdout.readline()
                    if not line:
                        stderr = (await self.worker.stderr.read()).decode("utf-8", "replace")
                        self.fail(f"Worker exited before {event_type} {fields}: {stderr}")
                    event = json.loads(line)
                    self.events.append(event)
                    if event["type"] == event_type and all(event.get(key) == value for key, value in fields.items()):
                        return event
        except TimeoutError:
            self.fail(f"Timed out waiting for {event_type} {fields}. Events: {self.events}")

    async def approved_edit_request(self) -> dict[str, Any]:
        await self.send({"type": "prompt", "text": "edit note.txt Original => Replacement"})
        approval = await self.event("approval_required", name="edit")
        self.assertIn("-Original\n+Replacement", approval["details"])
        self.assertEqual(self.note.read_text(), "Original\n")
        return approval

    async def test_normal_prompts_wait_for_model_tool_and_answer_in_order(self) -> None:
        await self.start()
        await self.send({"type": "prompt", "text": "Edit after the model gate"})
        await self.event("status", phase="model")
        await self.send({"type": "prompt", "text": "First follow-up"})
        await self.event("queued", kind="prompt", count=1, text="First follow-up")

        (self.workspace / "release-model").touch()
        approval = await self.event("approval_required", name="edit")
        self.assertFalse(any(event.get("role") == "assistant" for event in self.events))
        await self.send({"type": "prompt", "text": "Second follow-up"})
        await self.event("queued", kind="prompt", count=2, text="Second follow-up")
        self.assertEqual(self.note.read_text(), "Original\n")
        await self.send({"type": "approval", "approval_id": approval["approval_id"], "approved": True})

        await self.event("tool", name="edit", phase="started")
        result = await self.event("tool", name="edit", phase="finished")
        self.assertEqual(result["text"], "")
        answer = await self.event("message", role="assistant")
        result, report = answer["text"].split("\n\nAutomated verification", 1)
        self.assertEqual(result, "Test success: Updated note.txt (12 bytes).")
        self.assertIn("review passed", report)
        self.assertIn("modified note.txt", report)
        self.assertNotIn("test-recordings/", report)
        await self.event("message", role="user", text="First follow-up")
        await self.event("message", role="assistant", text="Test: First follow-up")
        await self.event("message", role="user", text="Second follow-up")
        await self.event("message", role="assistant", text="Test: Second follow-up")
        await self.event("status", phase="idle")
        self.assertEqual(self.note.read_text(), "Replacement\n")
        self.assertEqual(
            [event["text"] for event in self.events if event.get("role") == "user"],
            ["Edit after the model gate", "First follow-up", "Second follow-up"],
        )

    async def test_steering_a_model_in_flight_skips_its_proposed_edit(self) -> None:
        await self.start()
        await self.send({"type": "prompt", "text": "Edit after the model gate"})
        await self.event("status", phase="model")
        await self.send({"type": "steer", "text": "Explain instead"})
        await self.event("queued", kind="steer", count=1, text="Explain instead")
        (self.workspace / "release-model").touch()

        await self.event("steering_applied", text="Explain instead")
        await self.event("message", role="assistant", text="Test: Explain instead")
        await self.event("status", phase="idle")
        self.assertEqual(self.note.read_text(), "Original\n")
        self.assertFalse(any(event["type"] in ("approval_required", "tool") for event in self.events))

    async def test_denial_leaves_the_file_untouched(self) -> None:
        await self.start()
        approval = await self.approved_edit_request()
        await self.send({"type": "approval", "approval_id": approval["approval_id"], "approved": False})
        await self.event("approval_resolved", approval_id=approval["approval_id"])
        await self.event("message", role="assistant", text="Test denied: The user denied this action.")
        await self.event("status", phase="idle")
        self.assertEqual(self.note.read_text(), "Original\n")
        self.assertFalse(any(event.get("phase") == "started" for event in self.events))
        await self.stop()
        [path] = self.recordings.glob("*.json")
        _, events = load_recording(path)
        tool_events = [event for event in events if event["kind"].startswith(("tool_", "approval_"))]
        self.assertEqual([event["kind"] for event in tool_events], [
            "tool_action", "tool_prepare", "tool_prepared", "approval_decision", "tool_outcome",
        ])
        self.assertEqual(tool_events[1]["data"]["arguments"]["path"], "note.txt")
        self.assertEqual(tool_events[3]["data"]["decision"], "denied")
        self.assertEqual(tool_events[-1]["data"]["outcome"], "denied")

    async def test_records_model_calls_in_one_private_cassette(self) -> None:
        await self.start()
        for prompt in ("First turn", "Second turn"):
            await self.send({"type": "prompt", "text": prompt})
            await self.event("message", role="assistant", text=f"Test: {prompt}")
            await self.event("status", phase="idle")
        await self.stop()
        [path] = self.recordings.glob("*.json")
        session_id, events = load_recording(path)
        self.assertEqual(path.stem, session_id)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        model_events = [event for event in events if event["kind"].startswith("model_")]
        self.assertEqual(
            [event["kind"] for event in model_events], ["model_request", "model_response"] * 2
        )
        self.assertEqual(model_events[-2]["data"]["messages"][-1]["parts"][0]["content"], "Second turn")
        self.assertEqual(model_events[-1]["data"]["response"]["parts"][0]["content"], "Test: Second turn")
        self.assertEqual(
            [event["data"]["message"]["text"] for event in events if event["kind"] == "input"],
            ["First turn", "Second turn"],
        )
        self.assertEqual(events[-1]["kind"], "session_close")

    async def test_records_steering_during_a_model_call(self) -> None:
        await self.start()
        await self.send({"type": "prompt", "text": "wait"})
        await self.event("stage_started", kind="model")
        await self.send({"type": "steer", "text": "Change direction"})
        await self.event("steering_applied", text="Change direction")
        await self.event("status", phase="idle")
        await self.stop()
        [path] = self.recordings.glob("*.json")
        _, events = load_recording(path)
        request = next(event for event in events if event["kind"] == "model_request")
        steering = next(event for event in events if event["kind"] == "input"
                        and event["data"]["message"]["type"] == "steer")
        reply = next(event for event in events if event["kind"] == "model_response")
        self.assertLess(request["sequence"], steering["sequence"])
        self.assertLess(steering["sequence"], reply["sequence"])

    async def test_unwritable_recording_warns_and_the_session_continues(self) -> None:
        self.recordings.touch()
        await self.start()
        self.assertTrue(any(event["type"] == "warning" for event in self.events))
        await self.send({"type": "prompt", "text": "Continue"})
        await self.event("message", role="assistant", text="Test: Continue")

    async def test_steer_first_invalidates_the_pending_approval(self) -> None:
        await self.start()
        approval = await self.approved_edit_request()
        await self.send(
            {"type": "steer", "text": "Explain instead"},
            {"type": "approval", "approval_id": approval["approval_id"], "approved": True},
        )
        await self.event("steering_applied", text="Explain instead")
        await self.event("message", role="assistant", text="Test: Explain instead")
        await self.event("status", phase="idle")
        self.assertEqual(self.note.read_text(), "Original\n")
        self.assertFalse(any(event.get("phase") == "started" for event in self.events))
        self.assertTrue(any(event.get("message") == "This approval is no longer pending." for event in self.events))

    async def test_approval_first_runs_the_edit_before_steering(self) -> None:
        await self.start()
        approval = await self.approved_edit_request()
        await self.send(
            {"type": "approval", "approval_id": approval["approval_id"], "approved": True},
            {"type": "steer", "text": "Explain the edit"},
        )
        await self.event("message", role="assistant", text="Test: Explain the edit")
        await self.event("status", phase="idle")
        self.assertEqual(self.note.read_text(), "Replacement\n")
        self.assertEqual(
            [event["type"] for event in self.events
             if event.get("phase") == "finished" or event["type"] == "steering_applied"],
            ["tool", "steering_applied"],
        )

    async def test_eof_abandons_the_pending_approval(self) -> None:
        await self.start()
        await self.approved_edit_request()
        await self.stop()
        self.assertEqual(self.worker.returncode, 0)
        stderr = (await self.worker.stderr.read()).decode()
        self.assertIn("Worker stopped.", stderr)
        self.assertEqual(self.note.read_text(), "Original\n")

    async def test_backend_logs_stream_on_stderr_without_prompt_or_preview_content(self) -> None:
        await self.start()
        private_content = "workspace-content-for-transcript-only"
        await self.send({"type": "prompt", "text": f"write note.txt {private_content}"})
        approval = await self.event("approval_required", name="write")
        self.assertIn(private_content, approval["details"])

        log_lines = []
        async with asyncio.timeout(5):
            while True:
                line = await self.worker.stderr.readline()
                self.assertTrue(line, "Worker exited before logging the approval.")
                log_lines.append(line.decode())
                if b"Waiting for approval for write." in line:
                    break
        self.assertIsNone(self.worker.returncode)
        await self.send({"type": "approval", "approval_id": approval["approval_id"], "approved": False})
        await self.event("status", phase="idle")
        await self.stop()

        logs = "".join(log_lines) + (await self.worker.stderr.read()).decode()
        self.assertRegex(logs, r"\d{2}:\d{2}:\d{2} INFO Worker starting\.")
        self.assertIn("Model call started.", logs)
        self.assertIn("Approval request resolved.", logs)
        self.assertIn("Worker stopped.", logs)
        self.assertNotIn(private_content, logs)
        self.assertNotIn("note.txt", logs)

    async def test_tool_failures_remain_visible_without_tool_output(self) -> None:
        await self.start()
        await self.send({"type": "prompt", "text": "read missing.txt"})
        await self.event("error", message="Tool error: File missing.txt does not exist.")
        result = await self.event("tool", name="read", phase="finished")
        self.assertEqual(result["text"], "")
        await self.event("message", role="assistant", text="Test failed: Tool error: File missing.txt does not exist.")
        await self.event("status", phase="idle")

    async def test_bad_frames_do_not_break_the_next_utf8_message(self) -> None:
        await self.start()
        self.worker.stdin.write(b"bad-json\n[]\n" + '{"type":"prompt","text":"café'.encode()[:-1])
        await self.worker.stdin.drain()
        await self.event("error", message="Expected one UTF-8 JSON object per line.")
        await self.event("error", message="Expected one UTF-8 JSON object per line.")
        self.worker.stdin.write(b'\xa9"}\n')
        await self.worker.stdin.drain()
        await self.event("message", role="assistant", text="Test: café")


class WorkerExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.recordings = self.workspace / "recordings"

    def launch(self, *options: str, configured: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.defpath, "CIPHER_RECORDINGS_DIR": str(self.recordings)}
        if configured is not None:
            env["CIPHER_EXECUTION"] = configured
        return subprocess.run(
            [sys.executable, str(WORKER_FIXTURE), *options],
            cwd=self.workspace, env=env, input="", capture_output=True, text=True, timeout=10,
        )

    def test_cli_rejects_removed_demo_flag(self) -> None:
        result = self.launch("--demo")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--demo", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_default_execution_is_local(self) -> None:
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        mode, context, warning, ready = map(json.loads, result.stdout.splitlines())
        self.assertEqual(mode, {"type": "execution_mode", "mode": "local"})
        self.assertEqual(context["type"], "context")
        self.assertIsNone(context["input_limit"])
        self.assertIn("unknown", warning["message"])
        self.assertEqual(ready, {"type": "status", "phase": "idle"})

    def test_local_flag_overrides_configured_microvm(self) -> None:
        result = self.launch("--execution", "local", configured="microvm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.splitlines()[0]), {"type": "execution_mode", "mode": "local"})

    def test_microvm_without_image_stops_before_tools_or_recording(self) -> None:
        for args, configured in [(("--execution", "microvm"), "local"), ((), "microvm")]:
            with self.subTest(args=args, configured=configured):
                result = self.launch(*args, configured=configured)
                self.assertEqual(result.returncode, 1)
                mode, error = [json.loads(line) for line in result.stdout.splitlines()]
                self.assertEqual(mode, {"type": "execution_mode", "mode": "microvm"})
                self.assertEqual(error["type"], "error")
                self.assertIn("CIPHER_MICROVM_IMAGE_ARN", error["message"])
                self.assertFalse(self.recordings.exists())

    def test_microvm_can_be_selected_in_dotenv(self) -> None:
        (self.workspace / ".env").write_text("CIPHER_EXECUTION=microvm\n")
        result = self.launch()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout.splitlines()[0]), {"type": "execution_mode", "mode": "microvm"})

    def test_invalid_execution_values_do_not_launch_worker(self) -> None:
        result = self.launch(configured="invalid")
        self.assertEqual(result.returncode, 1)
        error, = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(error["type"], "error")
        self.assertIn("CIPHER_EXECUTION", error["message"])

        result = self.launch("--execution", "invalid")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--execution", result.stderr)
        self.assertEqual(result.stdout, "")


class WorkerTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.recordings = self.workspace / "recordings"
        self.logfire = Mock()
        self.enterContext(patch.object(worker, "load_settings", return_value={
            "CIPHER_RECORDINGS_DIR": str(self.recordings),
        }))
        self.enterContext(patch.object(worker, "configured_model", return_value=ScriptedModel(self.workspace)))
        self.enterContext(patch.object(worker, "configure_logfire", return_value=self.logfire))
        self.trace = self.enterContext(patch.object(worker, "SessionTrace")).return_value
        self.emit = self.enterContext(patch.object(worker, "_emit"))
        self.log = self.enterContext(patch.object(worker, "_log"))

    def launch(self) -> int:
        with tempfile.TemporaryFile() as stdin, patch.object(worker.sys, "stdin", SimpleNamespace(buffer=stdin)):
            return worker.main(["--workspace", str(self.workspace)])

    def assert_tape_closed(self) -> None:
        recording, = self.recordings.glob("*.json")
        _, events = load_recording(recording)
        self.assertEqual([event["kind"] for event in events], ["session_close"])

    def test_trace_startup_failure_keeps_the_terminal_session_and_tape(self) -> None:
        self.trace.__enter__.side_effect = RuntimeError("private exporter detail")
        self.assertEqual(self.launch(), 0)

        self.emit.assert_any_call({
            "type": "warning", "message": "Logfire tracing failed. You can keep using Cipher.",
        })
        self.emit.assert_any_call({"type": "status", "phase": "idle"})
        self.assert_tape_closed()

    def test_trace_finalization_and_flush_failures_keep_the_tape(self) -> None:
        self.trace.__exit__.side_effect = RuntimeError("private trace detail")
        self.logfire.force_flush.side_effect = RuntimeError("private exporter detail")
        self.assertEqual(self.launch(), 0)

        self.logfire.force_flush.assert_called_once_with(timeout_millis=1500)
        self.log.assert_any_call("Logfire could not finish tracing the session.", level="WARN")
        self.log.assert_any_call("Logfire could not finish exporting the session.", level="WARN")
        self.assert_tape_closed()

    def test_session_failure_survives_trace_finalization_failure(self) -> None:
        failure = RuntimeError("agent session failed")

        async def fail_session(model, tools, recording, trace):
            recording.close()
            raise failure

        self.trace.__exit__.side_effect = RuntimeError("private trace detail")
        with patch.object(worker, "_serve", side_effect=fail_session):
            with self.assertRaises(RuntimeError) as captured:
                self.launch()

        self.assertIs(captured.exception, failure)
        self.assertEqual(self.trace.__exit__.call_args.args[:2], (RuntimeError, failure))
