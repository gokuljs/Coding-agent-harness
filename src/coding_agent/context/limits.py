"""Model capacity is distinct from the space available for input."""

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelLimits:
    model: str = "Unknown model"
    capacity: int | None = None
    reserved: int = 0
    input_cap: int | None = None

    @property
    def input_limit(self) -> int | None:
        if self.capacity is None:
            return self.input_cap
        available = self.capacity - self.reserved
        return min(available, self.input_cap) if self.input_cap else available

    @property
    def skill_budget(self) -> int:
        return self.capacity // 100 if self.capacity else 128

    @property
    def memory_budget(self) -> int:
        return min(2000, self.skill_budget)

    @classmethod
    def resolve(
        cls, model: str, settings: Mapping[str, str], *, deployment: int | None = None,
        catalog: int | None = None,
    ) -> "ModelLimits":
        def positive(key: str) -> int | None:
            value = settings.get(key, "").strip()
            if not value:
                return None
            if not value.isascii() or not value.isdecimal() or len(value) > 10 or int(value) <= 0:
                raise ValueError(f"Set {key} to a positive token count.")
            return int(value)

        capacity = positive("CIPHER_CONTEXT_WINDOW") or deployment or catalog
        reserve = positive("CIPHER_REPLY_TOKENS")
        if reserve is None:
            reserve = min(4096, max(1, capacity // 4)) if capacity else 0
        if capacity and reserve >= capacity:
            raise ValueError("Leave room for input by reducing CIPHER_REPLY_TOKENS.")
        return cls(model, capacity, reserve, positive("CIPHER_INPUT_LIMIT"))
