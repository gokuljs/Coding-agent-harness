from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from coding_agent.memory import ProjectMemory


def fact(text: str, *, key: str = "Test suite", topic: str = "commands") -> dict[str, str]:
    return {"topic": topic, "key": key, "text": text}


class ExtractionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.memory = ProjectMemory(self.root, 128, len)

    async def test_consolidates_repeated_corrections_in_only_this_session(self) -> None:
        initial = [fact("Run pytest"), fact("Run pytest", key="Tests")]
        await self.memory.extract("We use pytest", AsyncMock(return_value=json.dumps(initial)))
        corrections = [fact("Run uv run pytest", key="test suite"), fact("Run uv run pytest")]
        generate = AsyncMock(return_value=json.dumps({"memories": corrections}))
        await self.memory.extract("Correction, use uv run pytest", generate)
        self.assertEqual(self.memory.pending_count, 1)
        self.assertNotIn("pytest", self.memory.inspect())
        self.assertEqual(ProjectMemory(self.root, 128, len).pending_count, 0)
        self.assertEqual(list(self.root.iterdir()), [])
        self.memory.discard()
        self.assertEqual(self.memory.pending_count, 0)

    async def test_filters_sensitive_inputs_outputs_transcripts_and_temporary_progress(self) -> None:
        private = "do-not-remember-87233"
        transcript = (
            f"User: check password={private}\nExample https://me:pass42@host/path\n"
            "-----BEGIN PRIVATE KEY-----\nmore-private-data\n-----END PRIVATE KEY-----\n"
            "User: use make test"
        )
        unsafe = [
            private, "TOKEN=test-value", "api key is abc123", "https://user:pwd@host",
            "sk-abcdefghijklmnopqrstuvwxyz", "Token [redacted]", "Tool output: exit 0",
            "User: run make test", "Assistant: fixed", "stdout: foo", "line 1\nline 2",
            "TODO fix build", "currently fixing tests", "3 tests passed", "Step 2 in progress",
            "Use \x1b[31mred text", "Use \u202ehidden text",
            "JWT eyJhbGciOiJIUzI1NiJ9.eyJ0ZXN0IjoiZHVtbXkifQ.fakeSignature",
            "Exit code 0", "2 passed in 1.2s", "Tool result from write: private",
        ]
        memories = [fact(value, key=f"Example {index}") for index, value in enumerate(unsafe)]
        memories += [fact("test", key="password=abc"), fact("Use make test")]
        generate = AsyncMock(return_value=json.dumps({"memories": memories}))
        await self.memory.extract(transcript, generate)
        prompt = generate.await_args.args[0]
        self.assertIn("use make test", prompt)
        for value in (private, "pass42", "more-private-data"):
            self.assertNotIn(value, prompt)
        self.assertEqual(self.memory.pending_count, 1)

    async def test_empty_is_valid_but_errors_leave_prior_queue_unchanged(self) -> None:
        await self.memory.extract("test", AsyncMock(return_value=json.dumps([fact("Use make test")])))
        await self.memory.extract("empty", AsyncMock(return_value='{"memories":[]}'))
        for response in (
            "sensitive response", "{}", "null", '{"memories":"none"}', '[{"topic":"commands"}]',
            json.dumps([fact("new text", key="More"), fact("unsafe", topic="../elsewhere")]),
        ):
            with self.subTest(response=response), self.assertRaises(ValueError) as error:
                await self.memory.extract("private", AsyncMock(return_value=response))
            self.assertNotIn(response, str(error.exception))
            self.assertEqual(self.memory.pending_count, 1)
        with self.assertRaises(ValueError) as error:
            await self.memory.extract("private", AsyncMock(side_effect=RuntimeError("sensitive details")))
        self.assertNotIn("sensitive", str(error.exception))
        self.assertEqual(self.memory.pending_count, 1)
        self.assertFalse((self.root / ".cipher").exists())
