"""以同一帧的明确格位和数量重建可见库存。"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from .action_replay import Sample
from .planning_knowledge import Amount, Catalog, ID_PATTERN


STACK_PATTERN = re.compile(r"([a-z][a-z0-9_]{0,39})-([1-9][0-9]?)")
COUNT_PATTERN = re.compile(r"[1-9][0-9]?")
CONFLICTING_REASONS = {"conflicting", "invalid_evidence"}


@dataclass(frozen=True)
class Inventory:
    slots: dict[str, str]
    stacks: tuple[Amount, ...]

    @classmethod
    def read(cls, sample: Sample, slots: tuple[str, ...], catalog: Catalog) -> Inventory | None:
        values = {}
        stacks = []
        for slot in slots:
            value = sample.fields.get(slot)
            count_field = f"inventory_count.{slot.rsplit('.', 1)[1]}"
            digit = sample.fields.get(count_field)
            if (
                sample.reasons.get(count_field) in CONFLICTING_REASONS
                or (digit is not None and not COUNT_PATTERN.fullmatch(digit))
            ):
                return None
            if value == "empty" and digit is None:
                values[slot] = value
                continue
            if value is None or value == "empty":
                return None
            combined = STACK_PATTERN.fullmatch(value)
            if combined:
                item, count = combined.groups()
                if digit is not None and digit != count:
                    return None
            elif ID_PATTERN.fullmatch(value) and digit is not None:
                item, count = value, digit
            else:
                return None
            quantity = int(count)
            if item in catalog.stack_limits and quantity > catalog.stack_limits[item]:
                return None
            stacks.append(Amount(item, quantity))
            values[slot] = f"{item}-{count}"
        return cls(values, tuple(stacks))

    @property
    def counts(self) -> Counter[str]:
        totals = Counter()
        for stack in self.stacks:
            totals[stack.item_id] += stack.quantity
        return totals

    def room_for(self, item: str, stack_limit: int, *, emptied_slots: int = 0) -> int:
        empty = len(self.slots) - len(self.stacks) + emptied_slots
        slack = sum(stack_limit - stack.quantity for stack in self.stacks if stack.item_id == item)
        return empty * stack_limit + slack
