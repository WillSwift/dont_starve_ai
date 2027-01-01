"""检查单机知识库的结构、来源、引用与证据记录。"""

from __future__ import annotations

import json
from collections import Counter, deque
from datetime import date
from pathlib import Path

from .planning_knowledge import ID_PATTERN


GROUPS = ("sources", "items", "resources", "mechanics", "recipes", "creatures", "strategies")
EDITIONS = {"DS_ROG", "DST", "OTHER", "UNKNOWN"}
STATUSES = {"待确认", "已验证", "已否定"}
EVIDENCE_TEXT = ("game_version", "conditions", "observations", "artifact")


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _date(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"JSON 键重复 · {key}")
        data[key] = value
    return data


def _records(directory: Path, errors: list[str]) -> dict[str, tuple[str, dict]]:
    entries = {}
    for name in GROUPS:
        path = directory / f"{name}.json"
        try:
            rows = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
        except (OSError, ValueError) as error:
            errors.append(f"{path.name} · {error}")
            continue
        if not isinstance(rows, list):
            errors.append(f"{path.name} · 文件须是条目数组")
            continue
        for index, row in enumerate(rows, 1):
            identifier = row.get("id") if isinstance(row, dict) else None
            if not isinstance(identifier, str) or not ID_PATTERN.fullmatch(identifier):
                errors.append(f"{path.name} 第 {index} 条 · 条目标识无效")
            elif identifier in entries:
                errors.append(f"{path.name} · 条目标识重复 {identifier}")
            else:
                entries[identifier] = name, row
    return entries


def _amount(raw, *, known: bool) -> tuple[str, bool]:
    if not isinstance(raw, dict):
        return "", False
    item, count = raw.get("item_id"), raw.get("quantity")
    valid_count = (type(count) is int and count > 0) or (not known and count is None and "quantity" in raw)
    return (item if isinstance(item, str) else ""), valid_count


def _references(group: str, row: dict, *, known: bool, errors: list[str]) -> list[tuple[str, str | None]]:
    entity = row["id"]
    dependencies = row.get("depends_on", [])
    if not isinstance(dependencies, list) or not all(_text(item) for item in dependencies):
        errors.append(f"{entity} · depends_on 需要条目标识数组")
        dependencies = []
    if len(dependencies) != len(set(dependencies)):
        errors.append(f"{entity} · 依赖重复")
    refs = [(item, None) for item in dependencies]
    if group == "recipes":
        ingredients = row.get("ingredients")
        if not isinstance(ingredients, list) or not ingredients:
            errors.append(f"{entity} · 配方缺少材料")
            ingredients = []
        seen = set()
        for ingredient in ingredients:
            item, valid = _amount(ingredient, known=known)
            if not item or not valid or item in seen:
                errors.append(f"{entity} · 材料标识、数量或重复项有误")
            else:
                refs.append((item, "items"))
            seen.add(item)
        station = row.get("station")
        if station is not None:
            if not _text(station):
                errors.append(f"{entity} · 制作站标识无效")
            else:
                refs.append((station, "items"))
    if group in {"resources", "recipes"}:
        item, valid = _amount(row.get("output"), known=known)
        if not item or not valid:
            errors.append(f"{entity} · 产物标识或数量无效")
        else:
            refs.append((item, "items"))
    if group == "resources":
        field = row.get("observation_field")
        if not isinstance(field, str) or not field.startswith("resource.") or not ID_PATTERN.fullmatch(field[9:]):
            errors.append(f"{entity} · 资源观测字段无效")
        if not _text(row.get("method")):
            errors.append(f"{entity} · 资源采集方式缺失")
    return refs


def _evidence_valid(rows, *, required: bool) -> bool:
    if not isinstance(rows, list) or (required and not rows):
        return False
    for row in rows:
        if not isinstance(row, dict) or not _date(row.get("date")) or not all(_text(row.get(key)) for key in EVIDENCE_TEXT):
            return False
        steps = row.get("steps")
        if not isinstance(steps, list) or not steps or not all(_text(step) for step in steps):
            return False
    return True


def _cycles(graph: dict[str, set[str]]) -> list[str]:
    dependents = {node: [] for node in graph}
    degrees = {node: len(dependencies) for node, dependencies in graph.items()}
    for node, dependencies in graph.items():
        for dependency in dependencies:
            dependents[dependency].append(node)
    ready = deque(node for node, degree in degrees.items() if degree == 0)
    while ready:
        for node in dependents[ready.popleft()]:
            degrees[node] -= 1
            if degrees[node] == 0:
                ready.append(node)
    return sorted(node for node, degree in degrees.items() if degree)


def audit(directory: Path) -> dict:
    errors = []
    entries = _records(directory, errors)
    counts = Counter(group for group, _ in entries.values())
    statuses = Counter()
    graph: dict[str, set[str]] = {node: set() for node in entries}
    verified = []
    for name, (group, row) in entries.items():
        edition, status = row.get("edition"), row.get("status")
        if not isinstance(edition, str) or edition not in EDITIONS:
            errors.append(f"{name} · 适用版本无效")
        if not isinstance(status, str) or status not in STATUSES:
            errors.append(f"{name} · 核验状态无效")
        if group == "sources":
            if not _date(row.get("received_on")) or not all(_text(row.get(key)) for key in ("title", "locator", "scope")):
                errors.append(f"{name} · 来源的标题、位置、范围或日期无效")
            continue

        statuses[status if isinstance(status, str) and status in STATUSES else "无效"] += 1
        source_id = row.get("source_id")
        source = entries.get(source_id) if isinstance(source_id, str) else None
        if source is None or source[0] != "sources":
            errors.append(f"{name} · 关联来源不存在")
        elif edition != "UNKNOWN" and source[1].get("edition") != edition:
            errors.append(f"{name} · 条目版本与来源不一致")
        elif status == "已验证" and source[1].get("status") == "已否定":
            errors.append(f"{name} · 已验证条目引用了已否定的来源")
        if not _text(row.get("location")):
            errors.append(f"{name} · 来源定位缺失")
        if not _evidence_valid(row.get("evidence"), required=status in ("已验证", "已否定")):
            errors.append(f"{name} · 实机证据缺失或格式不完整")

        for dependency, required_group in _references(group, row, known=status == "已验证", errors=errors):
            target = entries.get(dependency)
            if target is None or target[0] == "sources" or (required_group and target[0] != required_group):
                errors.append(f"{name} · 依赖条目不存在或类型不同 {dependency}")
                continue
            graph[name].add(dependency)
            target_edition, target_status = target[1].get("edition"), target[1].get("status")
            if edition != "UNKNOWN" and target_edition != edition:
                errors.append(f"{name} · 依赖版本不一致 {dependency}")
            if status == "已验证" and target_status != "已验证":
                errors.append(f"{name} · 依赖尚未验证 {dependency}")
        if edition == "DS_ROG" and status == "已验证":
            verified.append(name)

    cyclic = _cycles(graph)
    if cyclic:
        errors.append(f"循环依赖或依赖循环的条目 · {', '.join(cyclic)}")
    return {"passed": not errors, "records": {name: counts[name] for name in GROUPS},
            "statuses": dict(statuses), "eligible_ds_rog": sorted(verified) if not errors else [], "errors": errors}


def audit_cli(directory: Path) -> int:
    report = audit(directory)
    print(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
    return 0 if report["passed"] else 2
