"""用统一的严格规则读取离线 JSON 证据。"""

import json
from math import isfinite
from pathlib import Path


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"JSON 对象键重复 · {key}")
        obj[key] = value
    return obj


def _parse_float(text: str) -> float:
    value = float(text)
    if not isfinite(value):
        raise ValueError("JSON 浮点数必须为有限值")
    return value


def _invalid_constant(text: str):
    raise ValueError(f"JSON 不能包含非标准数值 · {text}")


def decode_json(text: str):
    return json.loads(text, object_pairs_hook=_unique_object, parse_float=_parse_float, parse_constant=_invalid_constant)


def read_json(path: Path):
    return decode_json(path.read_text(encoding="utf-8-sig"))
