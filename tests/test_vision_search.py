"""共享频谱路径与逐像素 RGB 平方误差的交叉验证。"""

import json
from math import sqrt

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from dontstarve_ai import vision
from dontstarve_ai.windows import Rect


def profile_for(tmp_path, templates, *, threshold=0.98, margin=0.02):
    sources = []
    for index, (label, image) in enumerate(templates):
        path = tmp_path / f"template-{index}.png"
        ok, content = cv2.imencode(".png", cv2.cvtColor(image, cv2.COLOR_RGB2BGR))
        assert ok
        path.write_bytes(content.tobytes())
        sources.append({"png": path.name, "value": label, "session": "training"})
    # 宽 405 的频谱为奇数长度，搜索区域与客户区原点不同。
    profile = {
        "version": 1, "frame_size": [420, 200],
        "regions": [{
            "field": "hud.phase", "roi": [7, 8, 409, 187], "min_confidence": threshold,
            "min_margin": margin, "templates": sources,
        }],
    }
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile), encoding="utf-8")
    return vision.VisionProfile(path)


def observe(profile, image):
    return profile.inspect(image, frame_id="sample", observed_at=1, source="synthetic").observations[0]


def exact_minimum(crop, template):
    """独立参考值，逐个累加模板像素与各合法窗口对应像素的平方差。"""
    height, width = template.shape[:2]
    rows, cols = crop.shape[0] - height + 1, crop.shape[1] - width + 1
    distances = np.zeros((rows, cols), dtype=np.int64)
    for y, x, channel in np.ndindex(template.shape):
        pixels = crop[y:y + rows, x:x + cols, channel].astype(np.int32)
        distances += (pixels - int(template[y, x, channel])) ** 2
    y, x = np.unravel_index(distances.argmin(), distances.shape)
    return distances[y, x], Rect(x + 7, y + 8, x + 7 + width, y + 8 + height)


@pytest.mark.parametrize("low,high", [(0, 15), (0, 256), (245, 256)])
def test_shared_search_matches_integer_oracle_including_low_light(tmp_path, low, high):
    rng = np.random.default_rng(2027)
    rgb = rng.integers(low, high, (200, 420, 3), dtype=np.uint8)
    images = [rng.integers(low, high, (4, 7, 3), dtype=np.uint8) for _ in range(3)]
    profile = profile_for(tmp_path, list(zip(("day", "day", "night"), images)))
    assert "hud.phase" in profile._searches
    crop = rgb[8:187, 7:409]
    minima = [exact_minimum(crop, image) for image in images]
    day = min(minima[:2], key=lambda pair: pair[0])
    night = minima[2]
    best, second = sorted([day, night], key=lambda pair: pair[0])
    result = observe(profile, rgb)
    assert result.box == best[1]
    assert result.confidence == pytest.approx(1 - sqrt(best[0] / images[0].size) / 255, abs=1e-12)
    assert result.alternative_confidence == pytest.approx(1 - sqrt(second[0] / images[0].size) / 255, abs=1e-12)
    assert result.value is None
    assert result.reason == ("low_confidence" if result.confidence < 0.98 else "conflicting")


@pytest.mark.parametrize("x,y", [(7, 8), (398, 8), (7, 178), (398, 178)])
def test_all_roi_edges_and_single_pixel_near_match(tmp_path, x, y):
    rng = np.random.default_rng(2049)
    target = rng.integers(40, 180, (9, 11, 3), dtype=np.uint8)
    similar = target.copy()
    similar[0, 0, 1] += 1
    profile = profile_for(tmp_path, [("night", similar), ("day", target)], threshold=1, margin=0.0001)
    rgb = np.zeros((200, 420, 3), dtype=np.uint8)
    rgb[y:y + 9, x:x + 11] = target
    result = observe(profile, rgb)
    assert (result.value, result.reason, result.confidence) == ("day", "matched", 1)
    assert result.box == Rect(x, y, x + 11, y + 9)
    assert result.alternative_confidence == pytest.approx(1 - 1 / (255 * sqrt(target.size)))


def test_rejects_wraparound_scaled_and_mismatched_frames(tmp_path):
    rng = np.random.default_rng(564)
    target = rng.integers(80, 256, (9, 11, 3), dtype=np.uint8)
    profile = profile_for(tmp_path, [("day", target), ("night", 255 - target)])
    rgb = np.zeros((200, 420, 3), dtype=np.uint8)
    rgb[8:17, 404:415] = target
    rgb[8:17, 7:13] = target[:, 5:]
    rgb[48:66, 40:62] = cv2.resize(target, (22, 18), interpolation=cv2.INTER_NEAREST)
    result = observe(profile, rgb)
    assert (result.value, result.reason) == (None, "low_confidence")
    assert profile.regions[0].box.encloses(result.box)
    assert observe(profile, rgb[:-1]).reason == "frame_size_mismatch"


def test_equal_scores_use_first_position_and_conflicts_remain_unknown(tmp_path):
    target = np.full((7, 8, 3), 230, dtype=np.uint8)
    other = np.full_like(target, 170)
    profile = profile_for(tmp_path, [("day", target), ("day", target), ("night", other)])
    rgb = np.zeros((200, 420, 3), dtype=np.uint8)
    rgb[52:59, 29:37] = target
    rgb[52:59, 110:118] = target
    rgb[90:97, 9:17] = target
    assert observe(profile, rgb).box == Rect(29, 52, 37, 59)
    rgb[120:127, 50:58] = other
    item = observe(profile, rgb)
    assert (item.value, item.reason, item.alternative_confidence) == (None, "conflicting", 1)


def test_cache_budget_falls_back_to_full_search(tmp_path, monkeypatch):
    monkeypatch.setattr(vision, "SPECTRUM_CACHE_BYTES", 1)
    target = np.full((6, 8, 3), 79, dtype=np.uint8)
    profile = profile_for(tmp_path, [("day", target), ("night", 255 - target)])
    assert not profile._searches
    rgb = np.zeros((200, 420, 3), dtype=np.uint8)
    rgb[181:187, 401:409] = target
    item = observe(profile, rgb)
    assert (item.value, item.box) == ("day", Rect(401, 181, 409, 187))
