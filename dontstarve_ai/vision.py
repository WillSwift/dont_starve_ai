"""对可见客户区进行轻量 RGB 模板匹配。"""

from __future__ import annotations

import json
import re
import struct
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from math import isfinite, sqrt
from pathlib import Path

import cv2
import numpy as np

from .json_io import read_json
from .capture import rgb_digest
from .visual_state import Observation, VisualFrame
from .windows import Rect


MAX_PIXELS = 3840 * 2160
MAX_PNG_BYTES = 32 * 1024 * 1024
MAX_SEARCH_PIXELS = 8_000_000
MAX_REGIONS = 64
FIXED_FIELDS = frozenset({"hud.phase", "hud.day", "hud.health", "hud.hunger", "hud.sanity",
                          "hud.hand", "hud.torch_percent", "ui.torch_build", "nav.area"})
STATE_OPTIONS = {
    "ui.torch_build": frozenset({"visible"}),
    "depleted.grass": frozenset({"present"}),
    "depleted.sapling": frozenset({"present"}),
    "world.light": frozenset({"lit", "dark"}),
    "hud.season": frozenset({"autumn", "winter", "spring", "summer"}),
    "risk.level": frozenset({"clear", "near"}),
    "base.site": frozenset({"clear", "blocked"}),
    "base.structure": frozenset({"present", "absent"}),
    **{f"escape.{direction}": frozenset({"safe", "unsafe"}) for direction in ("north", "east", "south", "west")},
    **{f"nav.{direction}": frozenset({"open", "blocked"}) for direction in ("north", "east", "south", "west")},
}
FIELD_PATTERN = re.compile(r"(?:(?:inventory|inventory_count)\.(?:0[1-9]|1[0-9]|20)|(?:resource|craft)\.[a-z][a-z0-9_]{0,39})")
LABEL_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class Template:
    value: str
    rgb: np.ndarray
    session: str


@dataclass(frozen=True)
class Region:
    field: str
    box: Rect
    min_confidence: float
    min_margin: float
    templates: tuple[Template, ...]
    search: str = "rgb"

    @property
    def values(self) -> frozenset[str]:
        return frozenset(template.value for template in self.templates)



def load_json(path: Path) -> dict:
    value = read_json(path)
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise ValueError(f"需要 version 为 1 的 JSON 对象 · {path}")
    return value


def local_png(directory: Path, value: object) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("需要相对于清单目录的 PNG 路径")
    relative = Path(value)
    if relative.is_absolute() or relative.drive:
        raise ValueError(f"PNG 必须使用相对路径 · {value}")
    root = directory.resolve()
    file = (root / relative).resolve()
    if file.suffix.lower() != ".png" or not file.is_relative_to(root):
        raise ValueError(f"PNG 必须位于清单目录内 · {value}")
    return file


def read_png(path: Path, *, max_width: int = 4096, max_height: int = 4096) -> np.ndarray:
    with path.open("rb") as source:
        header = source.read(24)
        if (
            len(header) != 24 or header[:8] != PNG_SIGNATURE
            or header[8:16] != b"\x00\x00\x00\x0dIHDR"
        ):
            raise ValueError(f"需要有效的 PNG · {path}")
        width, height = struct.unpack(">II", header[16:24])
        if not 0 < width * height <= MAX_PIXELS or width > max_width or height > max_height:
            raise ValueError(f"PNG 尺寸超出范围 · {path}")
        tail = source.read(MAX_PNG_BYTES - len(header) + 1)
    if len(header) + len(tail) > MAX_PNG_BYTES:
        raise ValueError(f"PNG 文件过大 · {path}")
    # 半透明像素没有确定的可见 RGB，配置应使用屏幕截图的实色裁剪。
    image = cv2.imdecode(np.frombuffer(header + tail, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None or image.shape != (height, width, 3) or image.dtype != np.uint8:
        raise ValueError(f"需要 8 位三通道 PNG · {path}")
    return cv2.cvtColor(image, cv2.COLOR_BGR2RGB)


def read_client_png(path, width, height, origin=None):
    """只按显式原点定位客户区，原始客户区 PNG 沿用尺寸失配诊断。"""
    if origin is None:
        return read_png(path)
    x, y = origin
    image = read_png(path)
    if x < 0 or y < 0 or x + width > image.shape[1] or y + height > image.shape[0]:
        raise ValueError("截图中的客户区越界")
    return np.ascontiguousarray(image[y:y + height, x:x + width])


def pixel_digest(rgb: np.ndarray) -> str:
    height, width = rgb.shape[:2]
    return rgb_digest(np.ascontiguousarray(rgb), width, height)


def _numbers(value, count: int, name: str) -> list[int]:
    if not isinstance(value, list) or len(value) != count or any(type(item) is not int for item in value):
        raise ValueError(f"{name} 需要 {count} 个整数")
    return value


def _threshold(value, name: str) -> float:
    if type(value) not in (int, float) or not 0 < value <= 1 or not isfinite(value):
        raise ValueError(f"{name} 需要大于 0 且不超过 1 的分数")
    return float(value)


def _region(row, bounds: Rect, directory: Path, budget: int, source_frame) -> tuple[Region, int]:
    if not isinstance(row, dict):
        raise ValueError("每个视觉区域需要一个 JSON 对象")
    field = row.get("field")
    if not isinstance(field, str) or (
        field not in FIXED_FIELDS and field not in STATE_OPTIONS and not FIELD_PATTERN.fullmatch(field)
    ):
        raise ValueError(f"未知视觉字段 · {field}")
    box = Rect(*_numbers(row.get("roi"), 4, f"{field}.roi"))
    if not bounds.encloses(box):
        raise ValueError(f"区域必须完全位于客户区内 · {field}")
    min_confidence = _threshold(row.get("min_confidence"), f"{field}.min_confidence")
    min_margin = _threshold(row.get("min_margin"), f"{field}.min_margin")
    rows = row.get("templates")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
        raise ValueError(f"区域需要 1 至 16 个模板 · {field}")
    cost = box.width * box.height * len(rows)
    if cost > budget:
        raise ValueError("模板搜索预算过大，请缩小区域或减少模板")
    templates = []
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError(f"模板需要 JSON 对象 · {field}")
        value, session = item.get("value"), item.get("session")
        if not isinstance(value, str) or not LABEL_PATTERN.fullmatch(value):
            raise ValueError(f"模板标签需要小写英文、数字、下划线或短横线 · {field}")
        if field == "hud.phase" and value not in {"day", "dusk", "night"}:
            raise ValueError("昼夜阶段标签须为 day、dusk 或 night")
        if field.startswith("resource.") and value != "present":
            raise ValueError(f"画面资源使用 present 标签 · {field}")
        if field.startswith("craft.") and value not in {"available", "blocked"}:
            raise ValueError(f"制作状态使用 available 或 blocked 标签 · {field}")
        if field == "hud.torch_percent" and not re.fullmatch(r"100|[1-9]?[0-9]", value):
            raise ValueError("火炬耐久须为 0 至 100")
        if field.startswith("inventory_count.") and not re.fullmatch(r"[1-9][0-9]?", value):
            raise ValueError(f"库存数量标签须为 1 至 99 · {field}")
        if field in STATE_OPTIONS and value not in STATE_OPTIONS[field]:
            raise ValueError(f"无效状态标签 · {field}={value}")
        if not isinstance(session, str) or not session.strip() or len(session) > 120:
            raise ValueError(f"模板需要有效的采集会话标识 · {field}")
        path = local_png(directory, item.get("png"))
        origin = None
        if "source_origin" in item:
            if "source_roi" not in item:
                raise ValueError("模板来源原点需要 source_roi")
            origin = tuple(_numbers(item["source_origin"], 2, f"{field}.source_origin"))
        if "source_roi" in item:
            source = Rect(*_numbers(item["source_roi"], 4, f"{field}.source_roi"))
            if not bounds.encloses(source) or source.width > box.width or source.height > box.height:
                raise ValueError(f"模板来源区域越界或超过搜索区域 · {field}")
            rgb = source_frame(path, origin)[source.top:source.bottom, source.left:source.right].copy()
        else:
            rgb = read_png(path, max_width=box.width, max_height=box.height)
        height, width = rgb.shape[:2]
        if not (2 <= width <= box.width and 2 <= height <= box.height):
            raise ValueError(f"模板须至少 2×2 像素并能放入区域 · {field}")
        rgb.flags.writeable = False
        templates.append(Template(value, rgb, session.strip()))
    sizes = {item.rgb.shape for item in templates}
    if len(sizes) != 1:
        raise ValueError(f"同一区域的模板须使用相同尺寸 · {field}")
    search = row.get("search", "rgb")
    if search not in ("rgb", "gray_candidate"):
        raise ValueError(f"未知搜索方式 · {field}")
    if search == "gray_candidate" and not field.startswith(("resource.", "depleted.")):
        raise ValueError("灰度候选搜索仅用于地面资源和残株")
    return Region(field, box, min_confidence, min_margin, tuple(templates), search), cost


# 大区域用双精度实数频谱。限制整个配置的常驻缓存，并限制单次搜索所需的临时数组。
SPECTRUM_CACHE_BYTES = 48 * 1024 * 1024
MAX_TRANSFORM_PIXELS = 512 * 1024


def _spectrum(rgb: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    planes = np.ascontiguousarray(np.moveaxis(rgb, 2, 0))
    return np.fft.rfft2(planes, s=shape, axes=(-2, -1))


class _SharedSearch:
    """同一区域只计算一次画面频谱和每个候选位置的 RGB 平方和。"""

    @classmethod
    def prepare(cls, region: Region, budget: int) -> _SharedSearch | None:
        box = region.box
        count = len(region.templates)
        if count < 2 or box.width * box.height < 65536:
            return None
        height = cv2.getOptimalDFTSize(box.height)
        width = cv2.getOptimalDFTSize(box.width)
        size = count * 3 * height * (width // 2 + 1) * np.dtype(np.complex128).itemsize
        if height * width > MAX_TRANSFORM_PIXELS or size > budget:
            return None
        return cls(region, (height, width))

    def __init__(self, region: Region, shape: tuple[int, int]):
        self.shape = shape
        self.template_size = region.templates[0].rgb.shape[:2]
        self.kernels = []
        self.cache_bytes = 0
        for template in region.templates:
            spectrum = _spectrum(template.rgb, shape)
            np.conjugate(spectrum, out=spectrum)
            self.kernels.append((spectrum, cv2.norm(template.rgb, cv2.NORM_L2SQR)))
            self.cache_bytes += spectrum.nbytes

    def minima(self, crop: np.ndarray):
        height, width = self.template_size
        # 只有模板完整落在搜索区域内的位置有效。截掉循环相关右侧、底部的回绕部分。
        valid = np.s_[:crop.shape[0] - height + 1, :crop.shape[1] - width + 1]
        squares = np.zeros(crop.shape[:2], dtype=np.float64)
        for plane in cv2.split(crop):
            cv2.accumulateSquare(plane, squares)
        energy = cv2.boxFilter(
            squares, -1, (width, height), anchor=(0, 0), normalize=False, borderType=cv2.BORDER_CONSTANT,
        )[valid]
        image = _spectrum(crop, self.shape)
        for kernel, template_energy in self.kernels:
            # RGB 平方误差 = 画面平方和 + 模板平方和 - 2 × 互相关。
            products = np.einsum("cyx,cyx->yx", image, kernel)
            distance = np.fft.irfft2(products, s=self.shape, axes=(-2, -1))[valid]
            distance *= -2
            distance += energy
            distance += template_energy
            # 8 位整数像素的真实平方误差必为整数。消除变换尾差，保留行优先并列顺序。
            np.rint(distance, out=distance)
            minimum, _, location, _ = cv2.minMaxLoc(distance)
            yield minimum, location


class _GraySearch:
    """先检查灰度结构，再用原始 RGB 复核，防止暗色背景冒充细树枝。"""

    def __init__(self, region: Region):
        self.templates = [(item.rgb, cv2.cvtColor(item.rgb, cv2.COLOR_RGB2GRAY)) for item in region.templates]
        if any(np.ptp(gray) == 0 for _, gray in self.templates):
            raise ValueError("灰度候选搜索需要具有明暗变化的模板")
        self.cache_bytes = sum(gray.nbytes for _, gray in self.templates)

    def minima(self, crop: np.ndarray):
        gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
        for original, template in self.templates:
            correlation = cv2.matchTemplate(gray, template, cv2.TM_CCOEFF_NORMED)
            _, peak, _, (x, y) = cv2.minMaxLoc(correlation)
            if peak < 0.75:
                yield None, (x, y)
                continue
            height, width = template.shape
            candidate = crop[y:y + height, x:x + width]
            yield cv2.norm(candidate, original, cv2.NORM_L2SQR), (x, y)


def _direct_minima(crop: np.ndarray, templates: tuple[Template, ...]):
    for template in templates:
        error = cv2.matchTemplate(crop, template.rgb, cv2.TM_SQDIFF)
        minimum, _, location, _ = cv2.minMaxLoc(error)
        yield minimum, location


class VisionProfile:
    def __init__(self, path: Path):
        settings = load_json(path)
        self.width, self.height = _numbers(settings.get("frame_size"), 2, "frame_size")
        if not (
            0 < self.width <= 4096 and 0 < self.height <= 4096
            and self.width * self.height <= MAX_PIXELS
        ):
            raise ValueError("视觉配置的客户区尺寸超出范围")
        rows = settings.get("regions")
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_REGIONS:
            raise ValueError(f"视觉配置需要 1 至 {MAX_REGIONS} 个识别区域")
        bounds = Rect(0, 0, self.width, self.height)
        sources = set()

        @lru_cache(maxsize=1)
        def source_frame(file, origin):
            image = read_client_png(file, self.width, self.height, origin)
            if image.shape[:2] != (self.height, self.width):
                raise ValueError("模板来源截图须与配置的客户区尺寸相同")
            sources.add(pixel_digest(image))
            return image

        regions = []
        budget = MAX_SEARCH_PIXELS
        for row in rows:
            region, cost = _region(row, bounds, path.parent, budget, source_frame)
            regions.append(region)
            budget -= cost
        self.regions = tuple(regions)
        self.fields = tuple(region.field for region in self.regions)
        if len(set(self.fields)) != len(self.fields):
            raise ValueError("视觉配置含有重复字段")
        for field in self.fields:
            if field.startswith("inventory_count.") and field.replace("inventory_count.", "inventory.", 1) not in self.fields:
                raise ValueError(f"库存数量区域需要对应的库存格 · {field}")
        templates = [item for region in self.regions for item in region.templates]
        self._searches = {}
        remaining = SPECTRUM_CACHE_BYTES
        for region in self.regions:
            if region.search == "gray_candidate":
                search = _GraySearch(region)
                if search.cache_bytes > remaining:
                    raise ValueError("灰度模板缓存超出预算")
            else:
                search = _SharedSearch.prepare(region, remaining)
            if search is not None:
                self._searches[region.field] = search
                remaining -= search.cache_bytes
        self.sessions = frozenset(item.session for item in templates)
        image_digests = [pixel_digest(item.rgb) for item in templates]
        self.template_digests = frozenset(image_digests).union(sources)
        fingerprint = json.dumps([settings, image_digests], sort_keys=True, ensure_ascii=False)
        self.fingerprint = sha256(fingerprint.encode()).hexdigest()

    def inspect(self, rgb: np.ndarray, *, frame_id: str, observed_at: float, source: str) -> VisualFrame:
        if rgb.shape != (self.height, self.width, 3) or rgb.dtype != np.uint8:
            fields = tuple(Observation(field, None, "frame_size_mismatch") for field in self.fields)
        else:
            fields = tuple(_match(rgb, region, self._searches.get(region.field)) for region in self.regions)
        return VisualFrame(frame_id, observed_at, source, fields)


def _match(rgb: np.ndarray, region: Region, search: _SharedSearch | None = None) -> Observation:
    box = region.box
    crop = rgb[box.top:box.bottom, box.left:box.right]
    candidates = {}
    minima = search.minima(crop) if search else _direct_minima(crop, region.templates)
    for template, (distance, (x, y)) in zip(region.templates, minima, strict=True):
        if distance is None:
            continue
        confidence = max(0.0, 1 - sqrt(max(distance, 0) / template.rgb.size) / 255)
        best = candidates.get(template.value)
        if best is None or confidence > best[0]:
            height, width = template.rgb.shape[:2]
            left, top = box.left + x, box.top + y
            candidates[template.value] = (confidence, Rect(left, top, left + width, top + height))

    if not candidates:
        return Observation(region.field, None, "low_confidence")
    ranked = sorted(candidates, key=lambda name: candidates[name][0], reverse=True)
    value = ranked[0]
    confidence, location = candidates[value]
    alternative = candidates[ranked[1]][0] if len(ranked) > 1 else None
    reason = "matched"
    if confidence < region.min_confidence:
        reason = "low_confidence"
    elif alternative is not None and confidence - alternative < region.min_margin:
        reason = "conflicting"
    return Observation(
        region.field, value if reason == "matched" else None, reason,
        confidence, location, alternative,
    )


def write_overlay(path: Path, rgb: np.ndarray, profile: VisionProfile, frame: VisualFrame) -> None:
    image = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    if rgb.shape == (profile.height, profile.width, 3):
        for index, (region, item) in enumerate(zip(profile.regions, frame.observations, strict=True), 1):
            color = (0, 200, 0) if item.value is not None else (0, 150, 255)
            area = region.box
            cv2.rectangle(image, (area.left, area.top), (area.right - 1, area.bottom - 1), color, 1)
            if item.box:
                match = item.box
                cv2.rectangle(image, (match.left, match.top), (match.right - 1, match.bottom - 1), color, 2)
            cv2.putText(
                image, str(index), (area.left + 2, min(area.top + 16, profile.height - 1)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA,
            )
    ok, encoded = cv2.imencode(".png", image)
    if not ok:
        raise OSError("无法编码视觉标注 PNG")
    path.write_bytes(encoded.tobytes())
