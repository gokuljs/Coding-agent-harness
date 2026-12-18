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
            request = prepare_request(history, tools, sections=("project", "", "skills"))
            self.assertEqual([p.content for p in request.messages[0].parts], ["system", "project", "skills"])
            self.assertIs(request.messages[1], history[1])
            self.assertEqual(request.tools, tools)
        self.assertEqual(len(history[0].parts), 1)
        self.assertEqual(prepare_request(history, tools).messages, history)
