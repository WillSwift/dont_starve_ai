"""加载离线模拟所需的资源、堆叠和配方数据。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path


ID_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,39}")
MAX_QUANTITY = 99
MAX_ENTRIES = 64


@dataclass(frozen=True)
class Amount:
    item_id: str
    quantity: int


@dataclass(frozen=True)
class Resource:
    id: str
    method: str
    output: Amount


@dataclass(frozen=True)
class Recipe:
    id: str
    ingredients: tuple[Amount, ...]
    output: Amount


@dataclass(frozen=True)
class Catalog:
    stack_limits: dict[str, int]
    resources: dict[str, Resource]
    recipes: dict[str, Recipe]

    @classmethod
    def load(cls, path: Path) -> Catalog:
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys)
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("采集制作目录需要 version 为 1 的 JSON 对象")
        if data.get("mode") != "synthetic":
            raise ValueError("离线调度只接受标为 synthetic 的模拟目录")
        items = data.get("items")
        if not isinstance(items, dict) or not 1 <= len(items) <= MAX_ENTRIES:
            raise ValueError("模拟目录需要有效的物品及堆叠上限")
        for item, limit in items.items():
            _identifier(item, "物品标识")
            _quantity(limit, f"堆叠上限 {item}")
        resources = {}
        for identifier, row in _entries(data.get("resources"), "资源"):
            method = row.get("method")
            if method not in ("harvest", "pick_up"):
                raise ValueError(f"资源的采集方式不受支持 · {identifier}")
            output = _amount(row.get("output"), items)
            if output.quantity > items[output.item_id]:
                raise ValueError(f"资源单次产出超过一组堆叠 · {identifier}")
            resources[identifier] = Resource(identifier, method, output)
        recipes = {}
        for identifier, row in _entries(data.get("recipes"), "配方"):
            entries = row.get("ingredients")
            if not isinstance(entries, list) or not 1 <= len(entries) <= 8:
                raise ValueError(f"配方需要 1 至 8 种材料 · {identifier}")
            ingredients = tuple(_amount(item, items) for item in entries)
            output = _amount(row.get("output"), items)
            names = {amount.item_id for amount in ingredients}
            if len(names) != len(ingredients) or output.item_id in names:
                raise ValueError(f"配方材料重复或与产物相同 · {identifier}")
            if output.quantity > items[output.item_id]:
                raise ValueError(f"配方单次产出超过一组堆叠 · {identifier}")
            recipes[identifier] = Recipe(identifier, ingredients, output)
        return cls(items, resources, recipes)


def _unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"模拟目录字段重复 · {key}")
        data[key] = value
    return data


def _identifier(value, label: str) -> str:
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise ValueError(f"{label}须为小写英文标识")
    return value


def _quantity(value, label: str) -> int:
    if type(value) is not int or not 1 <= value <= MAX_QUANTITY:
        raise ValueError(f"{label}须为 1 至 {MAX_QUANTITY} 的整数")
    return value


def _entries(rows, label: str):
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ENTRIES:
        raise ValueError(f"模拟目录需要有效的{label}列表")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{label}条目须为 JSON 对象")
        identifier = _identifier(row.get("id"), label)
        if identifier in seen:
            raise ValueError(f"{label}标识重复 · {identifier}")
        seen.add(identifier)
        yield identifier, row


def _amount(row, items: dict[str, int]) -> Amount:
    if not isinstance(row, dict):
        raise ValueError("物品数量须为 JSON 对象")
    item = _identifier(row.get("item_id"), "物品引用")
    if item not in items:
        raise ValueError(f"物品未在模拟目录中登记 · {item}")
    return Amount(item, _quantity(row.get("quantity"), "物品数量"))
