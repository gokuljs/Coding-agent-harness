import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage

from coding_agent.spending import Spending


class UsageHistory(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_prices_and_specialists_survive_two_restores(self):
        spending = Spending({})
        for name, price in [("one", Decimal(".12")), ("two", None)]:
            model = AsyncMock()
            model.request.return_value = ModelResponse([], model_name=name, provider_name="custom",
                usage=RequestUsage(input_tokens=5, output_tokens=3, cost=price))
            with patch("coding_agent.spending._price", return_value=(.12, "usage") if price else None):
                await spending.wrap(model, "writer").request([], [])
        spending.completed("writer")
        spending.completed("writer")
        for _ in range(2):
            state = spending.checkpoint()
            spending = Spending({})
            spending.restore(state)
        totals = spending.totals()
        self.assertEqual((totals["input_tokens"], totals["output_tokens"], totals["tokens"]), (10, 6, 16))
        self.assertEqual(totals["completed_agents"], 1)
        self.assertEqual(totals["models"], [
            {"provider": "custom", "model": "one", "cost": 0.12, "source": "usage"},
            {"provider": "custom", "model": "two", "cost": None, "source": "unknown"}])
        self.assertIsNone(totals["model_cost"])

    def test_legacy_totals_do_not_imply_zero_input(self):
        spending = Spending({})
        spending.restore({"tokens": 100, "model": "0.10", "infrastructure": "0"})
        self.assertIsNone(spending.totals()["input_tokens"])
        self.assertEqual(spending.totals()["tokens"], 100)
        self.assertTrue(spending.totals()["partial"])
