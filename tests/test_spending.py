"""Session spending must include every specialist, even without tracing."""

import asyncio
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.usage import RequestUsage

from coding_agent.context.limits import ModelLimits
from coding_agent.microvm import MicroVMTools
from coding_agent.spending import BudgetExceeded, Spending


def reply(amount=None):
    usage = RequestUsage(input_tokens=12, cache_read_tokens=3, output_tokens=5,
                         cost=Decimal(amount) if amount is not None else None)
    return ModelResponse(parts=[TextPart("ok")], usage=usage)


class Model:
    limits = ModelLimits("gpt-4o", capacity=1024, reserved=128)

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = 0

    async def request(self, messages, tools):
        self.calls += 1
        await asyncio.sleep(0)
        result = next(self.responses)
        if isinstance(result, BaseException):
            raise result
        return result


class SessionSpending(unittest.IsolatedAsyncioTestCase):
    async def test_resume_counts_prior_spending_only_against_session_budget(self):
        first = Spending({})
        await first.wrap(Model(reply("0.20"))).request([], [])
        resumed = Spending({"CIPHER_MODEL_BUDGET_USD": "0.30", "CIPHER_MODEL_MAX_CALL_USD": "0.10"})
        resumed.restore(first.checkpoint())
        await resumed.wrap(Model(reply("0.10"))).request([], [])
        self.assertEqual(resumed.prompt_totals()["tokens"], 17)
        self.assertEqual(resumed.totals()["tokens"], 34)
        self.assertEqual(resumed.prompt_totals()["model_cost"], 0.1)
        with self.assertRaises(BudgetExceeded):
            resumed.check()

    async def test_resume_deducts_prior_guest_charges_before_launch(self):
        resumed = Spending({"CIPHER_INFRA_BUDGET_USD": "1", "CIPHER_MICROVM_HOURLY_USD": "3.6",
                            "CIPHER_MICROVM_LAUNCH_USD": "0.10"})
        resumed.restore({"tokens": 0, "model": "0", "infrastructure": "0.80"})
        self.assertEqual(resumed.guest_lifetime(3600), 100)
        self.assertEqual(resumed.totals()["infrastructure_cost"], 0.8)
        self.assertEqual(resumed.prompt_totals()["infrastructure_cost"], 0)
        resumed.restore({"tokens": 0, "model": "0", "infrastructure": None})
        with self.assertRaises(BudgetExceeded):
            resumed.guest_lifetime(3600)

    async def test_rerouting_one_model_counts_calls_once_and_keeps_tasks_separate(self):
        spending = Spending({}, None)
        model = Model(reply("0.1"), reply("0.2"), reply("0.3"))
        root = spending.wrap(model)
        self.assertIs(root.limits, model.limits)
        child = spending.wrap(root, "tests")
        await root.request([], [])
        await child.request([], [])
        self.assertEqual(spending.usage("tests"), {"tokens": 17, "cost": 0.2})
        self.assertEqual(spending.totals()["model_cost"], 0.3)
        spending.begin_prompt()
        await child.request([], [])
        self.assertEqual(spending.usage("tests"), {"tokens": 17, "cost": 0.3})
        self.assertEqual(spending.prompt_totals()["tokens"], 17)
        self.assertEqual(spending.totals()["tokens"], 51)
        self.assertEqual(spending.totals()["model_cost"], 0.6)
        self.assertEqual(spending.totals()["infrastructure_cost"], 0)

    async def test_unpriced_call_does_not_erase_known_token_counts_or_disable_uncapped_requests(self):
        spending = Spending({}, None)
        model = spending.wrap(Model(reply(), reply("0.5")), "check")
        await model.request([], [])
        self.assertIsNone(spending.usage("check")["cost"])
        spending.begin_prompt()
        await model.request([], [])
        self.assertEqual(spending.prompt_totals()["model_cost"], 0.5)
        self.assertIsNone(spending.totals()["model_cost"])
        self.assertEqual(spending.totals()["tokens"], 34)

    async def test_retry_only_confirmed_transient_rejections_up_to_twice(self):
        spending = Spending({}, None)
        for exc, calls in [(ModelHTTPError(429, "model"), 3), (ModelHTTPError(503, "model"), 3),
                           (ModelHTTPError(403, "model"), 1), (ModelHTTPError(503, "model", in_stream=True), 1),
                           (TimeoutError(), 1), (PermissionError(), 1)]:
            model = Model(exc, exc, exc)
            with self.subTest(error=exc), self.assertRaises(type(exc)):
                await spending.wrap(model).request([], [])
            self.assertEqual(model.calls, calls)
        model = Model(ConnectionRefusedError(), reply("0.1"))
        await spending.wrap(model, "retry").request([], [])
        self.assertEqual(spending.usage("retry"), {"tokens": 17, "cost": 0.1})

    async def test_known_pricing_enforces_session_limit_without_an_extra_per_call_setting(self):
        spending = Spending({"CIPHER_MODEL_BUDGET_USD": "0.3", "CODING_AGENT_PROVIDER": "openai"}, None)
        model = Model(reply("0.1"), reply("0.2"))
        await spending.wrap(model).request([], [])
        spending.begin_prompt()
        await spending.wrap(model, "second").request([], [])
        with self.assertRaises(BudgetExceeded):
            spending.check()
        with self.assertRaises(BudgetExceeded):
            await spending.wrap(model).request([], [])
        self.assertEqual(model.calls, 2)

    async def test_parallel_calls_cannot_both_reserve_the_last_allowance(self):
        spending = Spending({"CIPHER_MODEL_BUDGET_USD": "0.4", "CIPHER_MODEL_MAX_CALL_USD": "0.3"}, None)
        model = Model(reply("0.25"), reply("0.25"))
        results = await asyncio.gather(*(spending.wrap(model, name).request([], []) for name in ("a", "b")),
                                       return_exceptions=True)
        self.assertEqual(sum(isinstance(r, BudgetExceeded) for r in results), 1)
        self.assertEqual(model.calls, 1)
        self.assertEqual(spending.totals()["model_cost"], 0.25)

    async def test_zero_invalid_or_unpriceable_limits(self):
        for number in ("-5", "nan", "inf", "broken"):
            with self.subTest(number=number), self.assertRaises(ValueError):
                Spending({"CIPHER_MODEL_BUDGET_USD": number}, None)
        for number in ("0", "10"):
            provider = Model()
            with self.assertRaises(BudgetExceeded):
                await Spending({"CIPHER_MODEL_BUDGET_USD": number}, None).wrap(provider).request([], [])
            self.assertEqual(provider.calls, 0)


class GuestSpending(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.aws = Mock()
        self.aws.run_microvm.return_value = {"microvmId": "one", "endpoint": "one.on.aws"}
        self.aws.create_microvm_auth_token.return_value = {"authToken": {"X-aws-proxy-auth": "test"}}

        def request(endpoint, aws_token, control_token, path, body):
            operation = "/" + path.rsplit("/", 1)[-1]
            return {"/health": {"ready": True}, "/initialize": {"isolation_verified": True},
                    "/workspace": {"files": []}, "/discard": {"discarded": True},
                    "/fork": {"workspace_id": (body or {}).get("workspace_id"), "isolation_verified": True}}[operation]

        self.guest = MicroVMTools(root, "region", "arn:aws:lambda:region:image", "1", aws=self.aws, request=request)
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=self.enterContext(tempfile.TemporaryDirectory())))
        self.guest.request_upload = AsyncMock(return_value="approved")
        self.addAsyncCleanup(self.guest.close)

    async def test_one_guest_counts_wait_time_and_child_activity_once(self):
        with patch("coding_agent.spending.monotonic", return_value=0) as clock:
            spending = Spending({"CIPHER_MICROVM_HOURLY_USD": "3.60", "CIPHER_MICROVM_LAUNCH_USD": "0.1",
                                 "CIPHER_INFRA_BUDGET_USD": "1.1"}, self.guest)
            self.assertEqual(spending.totals()["infrastructure_cost"], 0)
            clock.return_value = 200
            child = await self.guest.fork_workspace()
            self.assertEqual(self.aws.run_microvm.call_args.kwargs["maximumDurationInSeconds"], 1000)
            clock.return_value = 400
            await child.discard_workspace()
            spending.begin_prompt()
            clock.return_value = 700
            self.assertAlmostEqual(spending.prompt_totals()["infrastructure_cost"], 0.3)
            await self.guest.close()
            clock.return_value = 1100
            self.assertAlmostEqual(spending.totals()["infrastructure_cost"], 0.6)
            self.assertEqual(spending.totals()["elapsed_ms"], 1100000)

    async def test_infrastructure_limit_blocks_unpriced_guest_before_aws_launch(self):
        spending = Spending({"CIPHER_INFRA_BUDGET_USD": "0.5"}, self.guest)
        await spending.wrap(Model(reply("0.1"))).request([], [])
        with self.assertRaises(BudgetExceeded):
            await self.guest.ensure_started()
        self.aws.run_microvm.assert_not_called()

    async def test_idle_conversation_cannot_bill_past_the_guest_lifetime(self):
        with patch("coding_agent.spending.monotonic", return_value=100) as clock:
            spending = Spending({"CIPHER_MICROVM_HOURLY_USD": "3.60",
                                 "CIPHER_INFRA_BUDGET_USD": "0.7005"}, self.guest)
            await self.guest.ensure_started()
            self.assertEqual(self.aws.run_microvm.call_args.kwargs["maximumDurationInSeconds"], 700)
            clock.return_value = 800
            with self.assertRaises(BudgetExceeded):
                spending.check()
            clock.return_value = 1000
            self.assertEqual(spending.totals()["infrastructure_cost"], 0.7)
            await self.guest.close()
            self.assertEqual(spending.totals()["infrastructure_cost"], 0.7)

    async def test_unknown_guest_price_is_never_reported_as_free(self):
        spending = Spending({}, self.guest)
        await self.guest.ensure_started()
        self.assertIsNone(spending.totals()["infrastructure_cost"])
