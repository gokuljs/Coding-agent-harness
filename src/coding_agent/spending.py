"""Meter a single session, including concurrent specialists and the shared guest."""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import TYPE_CHECKING

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage

from .context.limits import ModelLimits
from .redaction import mask_text

if TYPE_CHECKING:
    from .microvm import MicroVMTools


def _price(response: ModelResponse) -> tuple[float, str] | None:
    """Prefer an available USD cost. Only estimate when we have measurable usage."""
    try:
        if response.usage.cost is not None:
            amount, source = float(response.usage.cost), "usage"
        elif response.usage.total_tokens and response.provider_name and not response.usage.unmeasured_requests:
            amount, source = float(response.cost().total_price), "estimate"
        else:
            return None
    except Exception:
        # Continue counting tokens when model pricing is unavailable.
        return None
    return (amount, source) if math.isfinite(amount) and amount >= 0 else None


def model_label(value: str | None) -> str | None:
    """Keep credentials and unexpected text out of saved usage labels."""
    if value and re.fullmatch(r"[a-zA-Z0-9_./:@+-]{1,160}", value) and mask_text(value) == value:
        return value
    return None


class BudgetExceeded(RuntimeError):
    """No further work can be reserved within this session's limits."""


def _setting(settings, name):
    value = settings.get(name, "").strip()
    if not value:
        return None
    try:
        amount = Decimal(value)
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite() or amount < 0 or amount.adjusted() > 100:
        raise ValueError(f"Set {name} to a nonnegative USD amount.")
    return amount


@dataclass
class _Usage:
    tokens: int = 0
    cost: Decimal | None = Decimal(0)

    def add(self, tokens: int, amount: Decimal | None):
        self.tokens += tokens
        if self.cost is not None:
            self.cost = self.cost + amount if amount is not None else None


def _dollars(value):
    return float(value) if value is not None else None


class Spending:
    def __init__(self, settings: dict[str, str], remote: MicroVMTools | None = None):
        self.on_retry = None
        self._provider = settings.get("CODING_AGENT_PROVIDER", "").lower()
        self._model_limit = _setting(settings, "CIPHER_MODEL_BUDGET_USD")
        self._call_limit = _setting(settings, "CIPHER_MODEL_MAX_CALL_USD")
        self._infra_limit = _setting(settings, "CIPHER_INFRA_BUDGET_USD")
        self._hourly = _setting(settings, "CIPHER_MICROVM_HOURLY_USD")
        self._launch = _setting(settings, "CIPHER_MICROVM_LAUNCH_USD") or Decimal(0)
        self._guest_start = self._guest_stop = None
        self._start = monotonic()
        self._total = _Usage()
        self._input = self._output = self._completed = 0
        self._partial = False
        self._models: dict[tuple[str, str], tuple[Decimal | None, str]] = {}
        self._prior_infra = Decimal(0)
        self._reserved = Decimal(0)
        self._released = asyncio.Event()
        self.begin_prompt()
        if remote:
            remote.spending = self

    def begin_prompt(self):
        self._finished: set[str] = set()
        self._prompt_start = monotonic()
        self._prompt = _Usage()
        self._tasks: dict[str, _Usage] = {}
        self._previous_infra = self._infrastructure(self._prompt_start)

    def wrap(self, model, task_id: str = ""):
        if isinstance(model, _Measured):
            model = model.client
        return _Measured(self, model, task_id)

    def usage(self, task_id: str) -> dict:
        entry = self._tasks.get(task_id, _Usage())
        return {"tokens": entry.tokens, "cost": _dollars(entry.cost)}

    def totals(self) -> dict:
        return {
            **self._totals(self._total, self._start, self._prior_infra),
            "input_tokens": None if self._partial else self._input,
            "output_tokens": None if self._partial else self._output,
            "completed_agents": self._completed,
            "partial": self._partial,
            "models": [{"provider": provider, "model": model, "cost": _dollars(amount), "source": source}
                       for (provider, model), (amount, source) in self._models.items()],
        }

    def completed(self, key: str):
        if key not in self._finished:
            self._finished.add(key)
            self._completed += 1

    def response(self, response: ModelResponse, fallback: str, price):
        self._input += response.usage.input_tokens
        self._output += response.usage.output_tokens
        key = (model_label(response.provider_name or self._provider) or "unknown",
               model_label(response.model_name or fallback) or "unknown")
        prior, source = self._models.get(key, (Decimal(0), "usage"))
        if prior is None or price is None:
            self._models[key] = (None, "unknown")
        else:
            self._models[key] = (prior + Decimal(str(price[0])),
                                 "estimate" if "estimate" in (source, price[1]) else "usage")

    def prompt_totals(self) -> dict:
        return self._totals(self._prompt, self._prompt_start, -self._previous_infra
                            if self._previous_infra is not None else None)

    def _totals(self, usage, start, offset):
        now = monotonic()
        infra = self._infrastructure(now)
        return {
            "elapsed_ms": int((now - start) * 1000),
            "tokens": usage.tokens,
            "model_cost": _dollars(usage.cost),
            "infrastructure_cost": None if infra is None or offset is None else float(infra + offset),
        }

    def checkpoint(self) -> dict:
        """Keep exact billed amounts across runs without carrying active reservations."""
        infra = self._infrastructure(monotonic())
        total = None if infra is None or self._prior_infra is None else infra + self._prior_infra
        return {
            "tokens": self._total.tokens,
            "model": str(self._total.cost) if self._total.cost is not None else None,
            "infrastructure": str(total) if total is not None else None,
            "input": self._input, "output": self._output, "completed": self._completed,
            "partial": self._partial,
            "models": [[provider, model, str(cost) if cost is not None else None, source]
                       for (provider, model), (cost, source) in self._models.items()],
        }

    def restore(self, checkpoint: dict) -> None:
        def amount(key):
            if checkpoint[key] is None:
                return None
            value = _setting(checkpoint, key)
            if value is None:
                raise ValueError("Missing saved session cost.")
            return value

        tokens = checkpoint["tokens"]
        if type(tokens) is not int or tokens < 0:
            raise ValueError("Invalid saved token count.")
        self._total = _Usage(tokens, amount("model"))
        self._prior_infra = amount("infrastructure")
        counts = [checkpoint.get(name, 0) for name in ("input", "output", "completed")]
        if any(type(value) is not int or value < 0 for value in counts):
            raise ValueError("Invalid saved usage breakdown.")
        self._input, self._output, self._completed = counts
        self._partial = checkpoint.get("partial", "input" not in checkpoint) is not False
        self._models.clear()
        for provider, model, value, source in checkpoint.get("models", []):
            if not model_label(provider) or not model_label(model) or source not in ("usage", "estimate", "unknown"):
                raise ValueError("Invalid saved model breakdown.")
            cost = _setting({"cost": value}, "cost") if value is not None else None
            self._models[provider, model] = (cost, source)

    def _infrastructure(self, now):
        if self._guest_start is None:
            return Decimal(0)
        if self._hourly is None:
            return None
        end = min(now, self._guest_stop)
        return self._launch + self._hourly * Decimal(str(max(0, end - self._guest_start))) / 3600

    def guest_lifetime(self, maximum: int) -> int:
        """Constrain the AWS-side timeout even if the client is idle or disconnects."""
        if self._infra_limit is None:
            return maximum
        if not self._hourly:
            raise BudgetExceeded("Set CIPHER_MICROVM_HOURLY_USD to bound guest spending before launch.")
        if self._prior_infra is None:
            raise BudgetExceeded("Cannot confirm previous MicroVM charges.")
        seconds = int((self._infra_limit - self._prior_infra - self._launch) * 3600 / self._hourly)
        if seconds < 1:
            raise BudgetExceeded("The infrastructure budget cannot cover a MicroVM launch.")
        return min(seconds, maximum)

    def guest_started(self, lifetime: int):
        self._guest_start = monotonic()
        self._guest_stop = self._guest_start + lifetime

    def guest_stopped(self):
        self._guest_stop = min(self._guest_stop, monotonic())

    def check(self):
        if self._model_limit is not None:
            if self._total.cost is None:
                raise BudgetExceeded("Cannot confirm remaining model budget because a call's price is unknown.")
            if self._total.cost >= self._model_limit:
                raise BudgetExceeded("The session model budget is exhausted.")
        if self._guest_start is not None and self._infra_limit is not None:
            # AWS enforces a whole-second lifetime even when the cap leaves a fractional second.
            if monotonic() >= self._guest_stop:
                raise BudgetExceeded("The budgeted MicroVM session has ended.")

    def _bound(self, limits: ModelLimits):
        if self._call_limit:
            return self._call_limit
        # Price the full input window and maximum reply, including long-context tiers.
        if limits.input_limit and limits.reserved and self._provider:
            usage = RequestUsage(input_tokens=limits.input_limit, output_tokens=limits.reserved)
            price = _price(ModelResponse([], model_name=limits.model, provider_name=self._provider, usage=usage))
            if price is not None:
                return Decimal(str(price[0]))
        raise BudgetExceeded("Cannot price this model's maximum request. Set CIPHER_MODEL_MAX_CALL_USD.")

    async def _reserve(self, limits):
        self.check()
        if self._model_limit is None:
            return Decimal(0)
        amount = self._bound(limits)
        while self._total.cost + self._reserved + amount > self._model_limit:
            if not self._reserved:
                raise BudgetExceeded("The remaining model budget cannot cover this request.")
            self._released.clear()
            await self._released.wait()
            self.check()
        self._reserved += amount
        return amount

    def _record(self, task_id, tokens, cost):
        for usage in (self._total, self._prompt, self._tasks.setdefault(task_id, _Usage())):
            usage.add(tokens, cost)


class _Measured:
    def __init__(self, spending, client, task_id):
        self.spending = spending
        self.client = client
        self.task_id = task_id
        self.limits = getattr(client, "limits", ModelLimits())

    async def request(self, messages, tools):
        for attempt in range(3):
            reservation = await self.spending._reserve(self.limits)
            delay = .25 * 2**attempt
            try:
                response = await self.client.request(messages, tools)
            except ModelHTTPError as exc:
                if exc.in_stream:
                    self.spending._record(self.task_id, 0, None)
                    raise
                if attempt == 2 or exc.status_code not in (429, 503):
                    raise
                if exc.retry_after is not None:
                    delay = max(delay, exc.retry_after)
            except ConnectionRefusedError:
                if attempt == 2:
                    raise
            except (TimeoutError, asyncio.CancelledError):
                # The provider may have generated a response. Never retry or count it as free.
                self.spending._record(self.task_id, 0, None)
                raise
            else:
                price = _price(response)
                self.spending.response(response, self.limits.model, price)
                amount = None if price is None else Decimal(str(price[0]))
                self.spending._record(self.task_id, response.usage.total_tokens, amount)
                return response
            finally:
                self.spending._reserved -= reservation
                self.spending._released.set()
            if self.spending.on_retry:
                self.spending.on_retry(self.task_id, attempt + 1)
            await asyncio.sleep(delay)
