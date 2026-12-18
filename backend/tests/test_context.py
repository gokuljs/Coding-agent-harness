import unittest

from pydantic_ai.messages import ModelRequest, SystemPromptPart
from pydantic_ai.tools import ToolDefinition

from coding_agent.context import prepare_request


class RequestTests(unittest.TestCase):
    def test_only_the_prepared_request_has_extra_sections(self):
        history = [
            ModelRequest(parts=[SystemPromptPart("system")]),
            ModelRequest.user_text_prompt("user"),
        ]
        tools = [ToolDefinition(name="read"), ToolDefinition(name="edit")]
        for _ in range(2):
            request = prepare_request(history, tools, sections=(("instructions", "project"), ("memory", ""), ("skills", "skills")))
            self.assertEqual([p.content for p in request.messages[0].parts], ["system", "project", "skills"])
            self.assertIs(request.messages[1], history[1])
            self.assertEqual(request.tools, tools)
        self.assertEqual(len(history[0].parts), 1)
        self.assertEqual(prepare_request(history, tools).messages, history)


class MeterTests(unittest.TestCase):
    def test_provider_usage_includes_cache_and_new_results_are_estimates(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
        from pydantic_ai.usage import RequestUsage

        from coding_agent.context.limits import ModelLimits
        from coding_agent.context.usage import TokenMeter

        meter = TokenMeter(ModelLimits("demo", 16000, 4000))
        history = [ModelRequest(parts=[SystemPromptPart("base")]), ModelRequest.user_text_prompt("hello")]
        tools = [ToolDefinition(name="read")]
        sections = (("memory", "memory"), ("skills", "catalog"))
        request = prepare_request(history, tools, sections=sections)
        initial = meter.snapshot(request)
        self.assertTrue(initial["estimated"])
        self.assertEqual(initial["input_limit"], 12000)
        self.assertEqual(initial["used"], sum(initial["breakdown"].values()))
        response = ModelResponse([ToolCallPart("read", {}, "id")], usage=RequestUsage(
            input_tokens=7000, cache_read_tokens=2000, output_tokens=100,
        ))
        meter.observe(request, response)
        history.append(response)
        actual = meter.snapshot(prepare_request(history, tools, sections=sections))
        self.assertFalse(actual["estimated"])
        self.assertEqual(actual["used"], 7100)
        history.append(ModelRequest([ToolReturnPart("read", "a" * 300, "id")]))
        updated = meter.snapshot(prepare_request(history, tools, sections=sections))
        self.assertTrue(updated["estimated"])
        self.assertEqual(updated["used"], 7100 + updated["breakdown"]["tool_results"])
        self.assertGreater(updated["used"], 7200)
        self.assertTrue(all(updated["breakdown"].values()))
        self.assertEqual(updated["used"], sum(updated["breakdown"].values()))
        self.assertLess(meter.snapshot(prepare_request(history, tools))["used"], 7100)
