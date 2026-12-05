from __future__ import annotations

import json
import unittest

from coding_agent.trace_payloads import payload_chunks


class TracePayloadTests(unittest.TestCase):
    def test_payload_parts_reconstruct_long_unicode_content(self) -> None:
        data = {"text": "Before\n" + "🙂日本語 இதை" * 100 + "\nAfter"}
        parts = payload_chunks({"data": data}, max_bytes=25)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part.encode("utf-8")) <= 25 for part in parts))
        self.assertEqual(json.loads("".join(parts)), data)

    def test_credentials_are_masked_before_the_payload_is_split(self) -> None:
        data = {
            "auth": {"api_key": "key-to-remove"},
            "args": '{"password": "password-to-remove", "task": "run the session"}',
            "text": "Mention passwords freely. API_KEY=sk-abcdefghijklmnop123456",
        }
        joined = "".join(payload_chunks({"data": data}, max_bytes=8))
        result = json.loads(joined)
        self.assertNotIn("key-to-remove", joined)
        self.assertNotIn("password-to-remove", joined)
        self.assertNotIn("abcdefghijklmnop123456", joined)
        self.assertEqual(result["auth"]["api_key"], "[redacted]")
        self.assertEqual(json.loads(result["args"])["task"], "run the session")
        self.assertEqual(result["text"], "Mention passwords freely. API_KEY=[redacted]")
