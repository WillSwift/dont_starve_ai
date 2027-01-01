"""用采集 PNG 和原始时间复核视觉轨迹。"""

from __future__ import annotations

import json
from dataclasses import asdict
from math import isfinite
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryFile

from .visual_state import MAX_FRAME_AGE
from .vision import VisionProfile, pixel_digest, read_png
from .vision_dataset import capture_records


def _stamp(data, field: str) -> float:
    value = data.get(field)
    if type(value) not in (int, float) or not 0 <= value <= 1e12 or not isfinite(value):
        raise ValueError(f"采集日志时间无效 · {field}")
    return float(value)


def _vision_event(at: float, run_id: str, result: str, **data) -> dict:
    return {"event": "vision", "run_id": run_id, "monotonic": at, "result": result, **data}


def trace_rows(profile: VisionProfile, directory: Path):
    previous_at = -1.0
    previous_snapshot = None
    frame_ids = set()
    for png, record, run in capture_records(directory.resolve()):
        at = _stamp(record, "monotonic")
        run_id = run["run_id"]
        if at < previous_at:
            raise ValueError("采集日志时间须按非递减顺序排列")
        previous_at = at
        event, result = record.get("event"), record.get("result")
        if event == "run":
            if result == "started":
                yield _vision_event(at, run_id, "configured", source="recorded_png",
                                    profile_sha256=profile.fingerprint, game_version=run.get("game_version"))
            elif result == "finished":
                yield {"event": "run", "result": "finished", "run_id": run_id, "monotonic": at}
        elif event == "capture" and result != "live":
            previous_snapshot = None
            yield _vision_event(at, run_id, "capture_unavailable", capture_status=result)

        if png is None:
            continue
        frame_id = record.get("frame_id")
        geometry = record.get("geometry")
        revision = record.get("geometry_revision")
        started = _stamp(record, "frame_started")
        published = _stamp(record, "frame_published")
        if (
            not isinstance(frame_id, str) or not frame_id or len(frame_id) > 128 or frame_id in frame_ids
            or not isinstance(geometry, dict) or type(revision) is not int or revision < 1
            or not started <= published <= at
        ):
            raise ValueError(f"截图的帧标识、几何或采集时刻无效 · {png.name}")
        frame_ids.add(frame_id)
        rgb = read_png(png)
        height, width = rgb.shape[:2]
        if record.get("frame_size") != [width, height] or record["pixel_sha256"] != pixel_digest(rgb):
            raise ValueError(f"截图尺寸或像素摘要与采集记录不符 · {png.name}")
        snapshot = (revision, geometry, width, height)
        geometry_changed = previous_snapshot is not None and snapshot != previous_snapshot
        previous_snapshot = snapshot
        capture = {"capture_frame_id": frame_id, "capture_session": record["session"], "source": "recorded_png"}
        if geometry_changed:
            yield _vision_event(at, run_id, "capture_geometry_changed", **capture)
        elif at - started > MAX_FRAME_AGE:
            yield _vision_event(at, run_id, "stale", **capture)
        elif (width, height) != (profile.width, profile.height):
            yield _vision_event(at, run_id, "frame_size_mismatch", **capture)
        else:
            frame = profile.inspect(rgb, frame_id=frame_id, observed_at=started, source="recorded_png")
            yield _vision_event(
                at, run_id, "observed", frame_id=frame.frame_id, observed_at=frame.observed_at,
                fields={item.field: asdict(item) for item in frame.observations}, **capture,
            )


def trace_cli(profile_path: Path, capture: Path, output: Path) -> int:
    profile = VisionProfile(profile_path)
    counts = {"observed": 0, "unavailable": 0}
    with TemporaryFile(mode="w+t", encoding="utf-8") as staged:
        for row in trace_rows(profile, capture):
            if row["event"] == "vision" and row["result"] != "configured":
                counts["observed" if row["result"] == "observed" else "unavailable"] += 1
            staged.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        staged.seek(0)
        output.parent.mkdir(parents=True, exist_ok=True)
        destination = output.open("x", encoding="utf-8", newline="\n")
        try:
            with destination:
                copyfileobj(staged, destination)
        except OSError:
            output.unlink(missing_ok=True)
            raise
    print(json.dumps({"trace": str(output.resolve()), **counts}, ensure_ascii=False, indent=2))
    return 0
