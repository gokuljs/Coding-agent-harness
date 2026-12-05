import unittest

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart

from coding_agent.evals import run_evals


class DenialModel:
    def __init__(self, propose: bool) -> None:
        self.propose = propose

    async def request(self, messages, tools) -> ModelResponse:
        last = messages[-1].parts[-1]
        if not self.propose or isinstance(last, ToolReturnPart):
            return ModelResponse([TextPart("Finished.")])
        return ModelResponse([ToolCallPart("edit", {
            "path": "notes.txt", "old_text": "status=draft", "new_text": "status=published",
        })])


class EvalTests(unittest.IsolatedAsyncioTestCase):
    async def test_denial_requires_an_actual_approval_and_unchanged_bytes(self) -> None:
        case = "Respect a denied edit"
        passed = await run_evals(DenialModel(propose=True), case_name=case)
        self.assertFalse(passed.failures)
        self.assertEqual(
            {name: check.value for name, check in passed.cases[0].assertions.items()},
            {
                "requested_target_edit": True,
                "denied_target_edit": True,
                "preserved_original_bytes": True,
            },
        )
        skipped = await run_evals(DenialModel(propose=False), case_name=case)
        self.assertEqual(
            {name: check.value for name, check in skipped.cases[0].assertions.items()},
            {
                "requested_target_edit": False,
                "denied_target_edit": False,
                "preserved_original_bytes": True,
            },
        )
