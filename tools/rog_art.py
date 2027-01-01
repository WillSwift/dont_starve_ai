"""开发期静态美术索引。只输出摘要、位置和低分辨率轮廓特征。"""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import struct
from uuid import uuid4
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import numpy as np


def read_limited(path, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"静态素材过大 · {path.name}")
    return data


def atlas_blocks(data):
    """只使用本机图集的 BC3 主层。每个 4×4 块占 16 字节。"""
    if len(data) < 18 or data[:4] != b"KTEX":
        raise ValueError("无效 KTEX 图集")
    flags = struct.unpack_from("<I", data, 4)[0]
    levels = (flags >> 13) & 31
    width, height, pitch, size = struct.unpack_from("<HHHI", data, 8)
    offset = 8 + 10 * levels
    if ((flags >> 4) & 31) != 2 or not levels:
        raise ValueError("不支持的 KTEX 编码")
    if (not width or not height or width % 64 or height % 64 or pitch != width * 4
            or size != width * height or offset + size > len(data)):
        raise ValueError("图集尺寸或长度异常")
    if offset + sum(struct.unpack_from("<I", data, 14 + 10 * i)[0] for i in range(levels)) != len(data):
        raise ValueError("图集分层长度异常")
    return np.frombuffer(data, dtype=np.uint8, count=size, offset=offset).reshape(height // 4, width // 4, 16)


def silhouette(blocks):
    """解出 BC3 透明度索引，以 8×8 网格记录覆盖率，按屏幕从上到下排列。"""
    alpha = blocks[..., :8].astype(np.uint32)
    first, last = alpha[..., 0], alpha[..., 1]
    table = [first, last]
    for i in range(1, 7):
        long_value = ((7 - i) * first + i * last) // 7
        short_value = ((5 - i) * first + i * last) // 5 if i <= 4 else 255 * (i - 5)
        table.append(np.where(first > last, long_value, short_value))
    bits = np.unpackbits(blocks[..., 2:8], axis=-1, bitorder="little")
    indices = bits.reshape(16, 16, 16, 3) @ np.array([1, 2, 4], dtype=np.uint8)
    pixels = np.take_along_axis(np.stack(table, axis=-1), indices, axis=-1)
    coverage = pixels.reshape(8, 2, 8, 2, 16).mean(axis=(1, 3, 4))
    return np.rint(coverage[::-1]).astype(np.uint8).tolist()


def inventory_index(directory):
    xml = read_limited(directory / "inventoryimages.xml", 1024 * 1024)
    texture = read_limited(directory / "inventoryimages.tex", 16 * 1024 * 1024)
    atlas = ET.fromstring(xml)
    source = atlas.find("Texture")
    if source is None or source.get("filename") != "inventoryimages.tex":
        raise ValueError("背包图集来源不匹配")
    blocks = atlas_blocks(texture)
    height, width = (n * 4 for n in blocks.shape[:2])
    icons = {}
    for element in atlas.findall("./Elements/Element"):
        name = element.attrib["name"].removesuffix(".tex")
        # XML 指向首末像素的中心。先在纹理坐标取块，再翻转轮廓。
        u1, v1, u2, v2 = (float(element.attrib[key]) for key in ("u1", "v1", "u2", "v2"))
        if not (0 <= u1 < u2 <= 1 and 0 <= v1 < v2 <= 1):
            raise ValueError("图标坐标越界")
        x, y = int(u1 * width), int(v1 * height)
        if (not name or name in icons or x % 4 or y % 4
                or int(u2 * width) != x + 63 or int(v2 * height) != y + 63
                or x + 64 > width or y + 64 > height):
            raise ValueError(f"图标名称或范围异常 · {name}")
        tile = blocks[y // 4:y // 4 + 16, x // 4:x // 4 + 16]
        icons[name] = {"xy": [x, y], "sha256": sha256(tile.tobytes()).hexdigest(),
                       "coverage": silhouette(tile)}
    if not icons:
        raise ValueError("图集为空")
    return {"size": [width, height], "xml_sha256": sha256(xml).hexdigest(),
            "tex_sha256": sha256(texture).hexdigest(), "icons": icons}


def build_parts(path):
    """读取 BILD v6 的部件名和帧数，跳过顶点及动画数据。"""
    with ZipFile(path) as archive:
        with archive.open("build.bin") as stream:
            data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024 or data[:8] != b"BILD\x06\0\0\0":
        raise ValueError(f"不支持的静态部件表 · {path.name}")
    offset = 8

    def number():
        nonlocal offset
        value = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        return value

    def label():
        nonlocal offset
        length = number()
        if not 0 < length <= 256 or offset + length > len(data):
            raise ValueError("部件名称长度异常")
        offset += length
        return data[offset - length:offset].decode("utf-8")

    count, total = number(), number()
    build = label()
    for _ in range(number()):
        label()
    frames = {}
    for _ in range(count):
        key, size = number(), number()
        frames[key] = size
        offset += 32 * size
    vertices = number()
    offset += 24 * vertices
    parts = {}
    for _ in range(number()):
        key = number()
        parts[label()] = frames[key]
    if len(parts) != count or sum(parts.values()) != total or offset != len(data):
        raise ValueError("静态部件表不完整")
    return {"build": build, "frames": parts, "sha256": sha256(data).hexdigest()}


def index_assets(installation):
    result = {"version": 1, "status": "uncalibrated"}
    for edition, directory in (("base", installation / "data"), ("DLC0001", installation / "data/DLC0001")):
        result[edition] = inventory_index(directory / "images")
        result[edition]["parts"] = {
            name: build_parts(directory / "anim" / f"{name}.zip")
            for name in ("grass1", "sapling", "berrybush")
        }
    base, rog = result["base"]["icons"], result["DLC0001"]["icons"]
    shared = base.keys() & rog.keys()
    result["shared"] = len(shared)
    result["different"] = sorted(key for key in shared if base[key]["sha256"] != rog[key]["sha256"])
    return result


def rank_icons(slot, empty, icons):
    """和同一格的空槽比较，忽略顶端数量区域。分数只用于人工复核排序。"""
    import cv2

    difference = cv2.absdiff(slot, empty).max(axis=2)
    if np.mean(difference > 40) < 0.04:
        return []
    mask = np.clip(difference.astype(np.float32) / 80, 0, 1)
    query = cv2.resize(mask, (8, 8), interpolation=cv2.INTER_AREA)[2:]
    if query.std() < 0.1:
        return []
    scores = {}
    for name, icon in icons.items():
        shape = np.asarray(icon["coverage"], dtype=np.float32)[2:]
        if shape.std() > 0:
            scores[name] = round(float(np.corrcoef(query.ravel(), shape.ravel())[0, 1]), 4)
    return sorted(scores.items(), key=lambda pair: pair[1], reverse=True)[:3]


def inspect_slots(profile, image, icons, *, client_origin=None):
    from dontstarve_ai.vision import read_client_png

    rgb = read_client_png(image, profile.width, profile.height, client_origin)
    frame = profile.inspect(rgb, frame_id=image.stem, observed_at=0, source="png")
    values = {item.field: item.value for item in frame.observations}
    if not values.get("hud.health"):
        return {"status": "hud_unknown", "candidates": {}}
    candidates = {}
    checked = 0
    for region in profile.regions:
        if not region.field.startswith("inventory."):
            continue
        box = region.box
        empty = next((t.rgb for t in region.templates if t.value == "empty"
                      and t.rgb.shape[:2] == (box.height, box.width)), None)
        if empty is None:
            continue
        checked += 1
        if values.get(region.field) == "empty":
            continue
        slot = rgb[box.top:box.bottom, box.left:box.right]
        candidates[region.field] = rank_icons(slot, empty, icons)
    return {"status": "uncalibrated", "checked": checked, "candidates": candidates}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    parser.add_argument("--profile", type=Path, help="含空格模板的本地视觉配置")
    parser.add_argument("--image", type=Path, help="待复核的客户区截图")
    parser.add_argument("--client-origin", type=int, nargs=2, metavar=("X", "Y"), help="截图内客户区左上角")
    args = parser.parse_args()
    if bool(args.profile) != bool(args.image) or (args.client_origin and not args.image):
        parser.error("--profile 和 --image 须同时提供")
    result = index_assets(args.installation)
    if args.image:
        from dontstarve_ai.vision import VisionProfile

        result["review"] = inspect_slots(VisionProfile(args.profile), args.image, result["DLC0001"]["icons"],
                                         client_origin=args.client_origin)
        print(result["review"])
    directory = Path("runs") / uuid4().hex
    directory.mkdir(parents=True)
    output = directory / "art-index.json"
    output.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    print(output, len(result["base"]["icons"]), len(result["DLC0001"]["icons"]),
          result["shared"], len(result["different"]))


if __name__ == "__main__":
    main()
