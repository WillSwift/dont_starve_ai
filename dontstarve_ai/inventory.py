"""以同一帧的明确格位和数量重建可见库存。"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from .planning_knowledge import Amount, Catalog


STACK_PATTERN = re.compile(r"([a-z][a-z0-9_]{0,39})-([1-9][0-9]?)")


@dataclass(frozen=True)
class Inventory:
    slots: dict[str, str]
    stacks: tuple[Amount, ...]

    @classmethod
    def read(cls, fields: dict[str, str | None], slots: tuple[str, ...], catalog: Catalog) -> Inventory | None:
        values = {}
        stacks = []
        for slot in slots:
            value = fields.get(slot)
            if value != "empty":
                parsed = STACK_PATTERN.fullmatch(value) if isinstance(value, str) else None
                if parsed is None:
                    return None
                item, raw_count = parsed.groups()
                count = int(raw_count)
                if item in catalog.stack_limits and count > catalog.stack_limits[item]:
                    return None
                stacks.append(Amount(item, count))
            values[slot] = value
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
