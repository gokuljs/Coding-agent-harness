from __future__ import annotations

import json
import unittest

from pydantic_ai.messages import (
    ModelRequest, ModelResponse, SystemPromptPart, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage

from coding_agent.recording import serialize_model_request, serialize_model_response
from coding_agent.trace_payloads import (
    native_arguments, native_messages, native_request_attributes, native_response_attributes, payload_chunks,
)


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

    def test_native_messages_project_roles_tool_calls_and_provider_usage(self) -> None:
        response = ModelResponse(
            [TextPart("Inspect the file."), ToolCallPart("read", {"path": "example.txt"}, tool_call_id="call-1")],
            model_name="fixture-model",
            provider_name="fixture-provider",
            usage=RequestUsage(input_tokens=12, output_tokens=4, cache_read_tokens=3),
            finish_reason="tool_call",
            provider_details={"headers": {"x-private": "never-export-raw-headers"}},
        )
        messages = [
            ModelRequest(parts=[SystemPromptPart("Follow the rules."), UserPromptPart("Inspect example.txt.")]),
            response,
            ModelRequest(parts=[ToolReturnPart("read", "password=do-not-export", tool_call_id="call-1")]),
        ]
        tool = ToolDefinition(name="read", description="Read a file", parameters_json_schema={"type": "object"})
        request = native_request_attributes(serialize_model_request(messages, [tool]))
        output = native_response_attributes({"response": serialize_model_response(response)})

        history = json.loads(request["gen_ai.input.messages"])
        self.assertEqual([message["role"] for message in history], ["system", "user", "assistant", "tool"])
        self.assertEqual(history[-1]["parts"], [{
            "type": "tool_call_response", "id": "call-1", "name": "read", "result": "password=[redacted]",
        }])
        self.assertEqual(json.loads(request["gen_ai.system_instructions"]), history[0]["parts"])
        self.assertEqual(json.loads(request["gen_ai.tool.definitions"]), [{
            "type": "function", "name": "read", "description": "Read a file", "parameters": {"type": "object"},
        }])
        self.assertEqual(json.loads(output["gen_ai.output.messages"]), [history[-2]])
        self.assertEqual(output["gen_ai.response.model"], "fixture-model")
        self.assertEqual(output["gen_ai.provider.name"], "fixture-provider")
        self.assertEqual(output["gen_ai.response.finish_reasons"], ("tool_call",))
        self.assertEqual(output["gen_ai.usage.input_tokens"], 12)
        self.assertEqual(output["gen_ai.usage.output_tokens"], 4)
        self.assertEqual(output["gen_ai.usage.cache_read.input_tokens"], 3)
        self.assertNotIn("never-export-raw-headers", str(output))

    def test_native_request_keeps_this_turn_and_preserves_full_model_history_in_payload(self) -> None:
        request = serialize_model_request([
            ModelRequest(parts=[SystemPromptPart("Follow the rules.")]),
            ModelRequest(parts=[UserPromptPart("Read example.txt.")]),
            ModelResponse([ToolCallPart("read", {"path": "example.txt"}, tool_call_id="read-1")]),
            ModelRequest(parts=[ToolReturnPart("read", "Original contents", tool_call_id="read-1")]),
            ModelRequest(parts=[UserPromptPart("Edit example.txt.")]),
            ModelResponse([ToolCallPart("edit", {"path": "example.txt"}, tool_call_id="edit-1")]),
            ModelRequest(parts=[ToolReturnPart("edit", "Denied", tool_call_id="edit-1")]),
        ], [])
        attributes = native_request_attributes(request, history_start=4)
        messages = json.loads(attributes["gen_ai.input.messages"])

        self.assertEqual([message["role"] for message in messages], ["user", "assistant", "tool"])
        self.assertEqual(messages[-1]["parts"][0]["result"], "Denied")
        self.assertEqual(attributes["cipher.model.earlier_message_count"], 4)
        self.assertIn("Follow the rules.", attributes["gen_ai.system_instructions"])
        self.assertNotIn("Original contents", attributes["gen_ai.input.messages"])
        self.assertEqual(json.loads("".join(payload_chunks({"data": request}))), request)

    def test_large_native_payload_keeps_valid_json_and_full_masked_parts(self) -> None:
        text = "Early requirement.\n" + "🙂" * 20_000 + "\nFinal edit. API_KEY=key-to-remove"
        request = serialize_model_request([
            ModelRequest(parts=[UserPromptPart(text)]),
            ModelResponse([ToolCallPart("edit", {"path": "example.txt"}, tool_call_id="call-1")]),
            ModelRequest(parts=[ToolReturnPart("edit", "Denied", tool_call_id="call-1")]),
        ], [])
        preview = native_request_attributes(request)["gen_ai.input.messages"]
        messages = json.loads(preview)
        self.assertEqual([message["role"] for message in messages], ["user", "assistant", "tool"])
        text_preview = messages[0]["parts"][0]["content"]
        self.assertTrue(text_preview.startswith("Early requirement.\n"))
        self.assertIn("Cipher payload parts", text_preview)
        self.assertTrue(text_preview.endswith("Final edit. API_KEY=[redacted]"))
        self.assertEqual(messages[-2]["parts"][0]["name"], "edit")
        self.assertEqual(messages[-1]["parts"][0]["result"], "Denied")
        self.assertLessEqual(len(preview.encode("utf-8")), 64 * 1024)
        self.assertEqual(json.loads(native_arguments('{"password": "secret-value"}')), {"password": "[redacted]"})
        args = json.loads(native_arguments({"content": text}))
        self.assertIn("Cipher payload parts", args["preview"])
        raw_parts = payload_chunks({"data": request})
        self.assertGreater(len(raw_parts), 1)
        text_from_parts = json.loads("".join(raw_parts))["messages"][0]["parts"][0]["content"]
        self.assertEqual(text_from_parts, text.replace("key-to-remove", "[redacted]"))

    def test_oversized_history_preserves_recent_complete_messages(self) -> None:
        messages = [
            {"role": "user", "parts": [{"type": "text", "content": f"Message {index}: " + "x" * 4000}]}
            for index in range(30)
        ]
        preview = native_messages(messages)

        self.assertLessEqual(len(preview.encode("utf-8")), 64 * 1024)
        history = json.loads(preview)
        self.assertIn("Earlier messages omitted", history[0]["parts"][0]["content"])
        self.assertEqual(history[1:], messages[-(len(history) - 1):])
