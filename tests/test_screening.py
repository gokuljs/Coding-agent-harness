"""Screen the whole conversation before releasing any of its text."""

import json
import unittest

from coding_agent.redaction import contains_credentials, mask, mask_text
from coding_agent.screening import screen_transcript


class CredentialMasking(unittest.TestCase):
    def test_local_output_and_structured_history_hide_tokens(self):
        data = {"clientToken": "hidden", "input_tokens": 8, "text": "API_KEY=secret"}
        self.assertTrue(contains_credentials(data))
        self.assertEqual(mask(data), {"clientToken": "[redacted]", "input_tokens": 8, "text": "API_KEY=[redacted]"})
        self.assertEqual(json.loads(mask_text(json.dumps(data))), mask(data))
        self.assertFalse(contains_credentials({"input_tokens": 8}))

    def test_token_flags_cover_prefixed_names(self):
        flags = ["--access-token", "never-share", "--refresh_token", "another-secret"]
        self.assertEqual(screen_transcript(flags), ["--access-token", "[redacted]", "--refresh_token", "[redacted]"])


class TranscriptScreen(unittest.TestCase):
    def test_keeps_messages_and_source_code_unchanged(self):
        data = [
            {"role": "system", "content": "Never print credentials or API keys."},
            {"role": "user", "content": "Fix the password reset form."},
            {"name": "read", "arguments": '{ "path": "auth.py" }'},
            {"result": "def check_password(value):\n    return len(value) >= 8\n"},
            {"input_tokens": 43, "cost": 0.01, "cached": False, "error": None},
        ]
        self.assertEqual(screen_transcript(data), data)

    def test_late_labels_protect_earlier_messages_across_agents(self):
        data = [
            {"prompt": "Check echoed-canary and split-canary."},
            {"children": [{"arguments": {"path": "app.py", "api_key": "echoed-canary"}}]},
            {"draft": "password:\n  split-canary\nTry again."},
        ]
        result = screen_transcript(data)
        self.assertNotIn("-canary", json.dumps(result))
        self.assertIn("Try again.", result[-1]["draft"])
        self.assertEqual(result[1]["children"][0]["arguments"]["path"], "app.py")
        self.assertEqual(data[1]["children"][0]["arguments"]["api_key"], "echoed-canary")

    def test_scrubs_json_arguments_and_embedded_credentials(self):
        data = {
            "arguments": json.dumps({"headers": {"Authorization": "Bearer auth-canary"}, "count": 2}),
            "result": "https://user:url-canary@example.org/\nTOKEN='quoted-canary with spaces'\n",
            "answer": "auth-canary url-canary quoted-canary with spaces",
        }
        result = screen_transcript(data)
        self.assertNotIn("-canary", json.dumps(result))
        self.assertEqual(json.loads(result["arguments"])["count"], 2)
        self.assertIn("example.org", result["result"])

    def test_cookie_headers_cli_arguments_and_short_echoes(self):
        data = {
            "arguments": {"argv": ["command", "--token", "flag-canary", "--version"]},
            "result": "Cookie: a=first-canary; b=second-canary\nOK\nAPI key: xyz",
            "content": "Got xyz, flag-canary and second-canary",
        }
        result = screen_transcript(data)
        self.assertNotIn("-canary", json.dumps(result))
        self.assertNotIn("xyz", json.dumps(result))
        self.assertIn("OK", result["result"])
        self.assertEqual(result["arguments"]["argv"][-1], "--version")

    def test_echoes_do_not_rename_transcript_fields(self):
        data = {"calls": [{"content": "calls content"}], "answer": "password: calls\npassword: content"}
        result = screen_transcript(data)
        self.assertEqual(result["calls"][0]["content"], "[redacted] [redacted]")
        self.assertNotIn("calls", result["answer"])
        self.assertNotIn("content", result["answer"])
        self.assertNotIn("key-canary", json.dumps(screen_transcript({"password=key-canary": "value"})))

    def test_camel_case_unclosed_quotes_and_sentence_punctuation(self):
        data = {
            "prompt": "xyz-canary other-canary example-only abc-canary",
            "arguments": {"clientSecret": "other-canary"},
            "result": 'clientSecret=xyz-canary\nPASSWORD="example-only',
            "answer": "Here is the password: abc-canary.",
        }
        result = json.dumps(screen_transcript(data))
        self.assertNotIn("-canary", result)
        self.assertNotIn("example-only", result)

    def test_keys_and_tokens_in_output_are_screened_before_chunking(self):
        data = {"result": "界" * 21840 + " sk-proj-first-canary-0000\n"
                          "-----BEGIN RSA PRIVATE KEY-----\nkey-canary\n-----END RSA PRIVATE KEY-----\n"
                          "safe tail\n-----BEGIN PRIVATE KEY-----\nincomplete-canary"}
        result = screen_transcript(data)
        self.assertNotIn("-canary", result["result"])
        self.assertIn("safe tail", result["result"])

    def test_unexpected_values_fail_closed(self):
        with self.assertRaises(TypeError):
            screen_transcript([{"binary": b"raw"}])
        with self.assertRaises(ValueError):
            screen_transcript([{"token": f"value-{i}"} for i in range(300)])

    def test_screening_follows_a_label_split_across_messages_and_redacts_repeated_keys(self):
        data = [{"content": "previously hidden-canary"}, {"content": "API key:"},
                {"content": "hidden-canary\nretry"}, {"result": "wk-demo.ws-modal-example-canary"}]
        result = screen_transcript(data)
        self.assertNotIn("-canary", json.dumps(result))
        self.assertIn("retry", result[2]["content"])

    def test_configured_secrets_are_screened_even_in_separate_pieces(self):
        data = [{"role": "user", "content": "Here is custom-canary-"},
                {"role": "assistant", "content": "secret-canary and unlabelled-canary"}]
        result = screen_transcript(data, credentials={"custom-canary-secret-canary", "unlabelled-canary"})
        self.assertNotIn("-canary", json.dumps(result))
        self.assertEqual(result[1]["content"], "[redacted] and [redacted]")
