"""把可选视觉识别接入只读采集和 PNG 调试。"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from uuid import uuid4

import cv2
import numpy as np

from .capture import Frame
from .diagnostics import Journal, p95_ms
from .visual_state import StateTracker
from .vision import VisionProfile, pixel_digest, read_png, write_overlay


SAMPLE_INTERVAL = 0.25


class LiveVision:
    def __init__(self, path: Path, journal: Journal, clock=monotonic):
        self.profile = VisionProfile(path)
        self.tracker = StateTracker(self.profile.fields)
        self.journal = journal
        self.clock = clock
        self.last_snapshot = None
        self.next_frame = float("-inf")
        self.latencies: list[float] = []
        self.overruns = 0
        self.journal(
            "vision", "configured", profile_sha256=self.profile.fingerprint,
            fields=self.profile.fields, frame_size=[self.profile.width, self.profile.height],
        )

    def sample(self, frame: Frame | None, capture_status: str) -> None:
        now = self.clock()
        if frame is None:
            self._invalidate(now, "capture_unavailable", capture_status=capture_status)
            self.last_snapshot = None
            self.next_frame = float("-inf")
            return

        if not self.tracker.accepts_time(frame.started, now):
            self._current_state(now)
            return
        if now - frame.started > self.tracker.max_age:
            self._invalidate(now, "stale", force=True, capture_frame_id=frame.id)
            return
        if self.last_snapshot is not None and frame.snapshot != self.last_snapshot:
            self._invalidate(now, "capture_geometry_changed")
            self.next_frame = now + SAMPLE_INTERVAL
        self.last_snapshot = frame.snapshot

        if now < self.next_frame:
            self._current_state(now)
            return

        self.next_frame = now + SAMPLE_INTERVAL
        size = frame.snapshot.geometry.desktop_rect
        rgb = np.frombuffer(frame.rgb, dtype=np.uint8).reshape(size.height, size.width, 3)
        try:
            result = self.profile.inspect(rgb, frame_id=frame.id, observed_at=frame.started, source="capture")
        except cv2.error as error:
            finished = self.clock()
            self.next_frame = finished + SAMPLE_INTERVAL
            self._invalidate(finished, "vision_failed", force=True, error=str(error))
            return

        finished = self.clock()
        duration = finished - now
        self.latencies.append(duration)
        if duration >= SAMPLE_INTERVAL:
            self.overruns += 1
            self.next_frame = finished + SAMPLE_INTERVAL
        if not self.tracker.ingest(result, now=finished):
            self._invalidate(finished, "stale", force=True, capture_frame_id=frame.id, processing_ms=1000 * duration)
            return
        state = self.tracker.snapshot(finished)
        self.journal(
            "vision", state.status, processing_ms=1000 * duration, capture_frame_id=frame.id,
            **_state_details(state),
        )

    def _invalidate(self, now: float, reason: str, *, force=False, **details) -> None:
        previous = self.tracker.snapshot(now)
        self.tracker.invalidate(now, reason)
        state = self.tracker.snapshot(now)
        if force or previous.status != state.status:
            self.journal("vision", state.status, **_state_details(state), **details)

    def _current_state(self, now: float):
        previous = self.tracker.frame
        state = self.tracker.snapshot(now)
        if previous is not None and state.status == "stale":
            self.journal("vision", state.status, **_state_details(state))
        return state

    def preview_status(self) -> str:
        state = self._current_state(self.clock())
        matched = sum(item.value is not None for item in state.fields.values())
        return f"视觉已识别 {matched}/{len(state.fields)}"

    def summary(self) -> dict:
        return {
            "profile_sha256": self.profile.fingerprint,
            "processed_frames": len(self.latencies),
            "overruns": self.overruns,
            "processing_p95_ms": p95_ms(self.latencies),
        }


def _state_details(state):
    data = asdict(state)
    del data["status"]
    return data


def inspect_png(profile_path: Path, image_path: Path, *, overlay: bool) -> int:
    profile = VisionProfile(profile_path)
    rgb = read_png(image_path)
    frame = profile.inspect(rgb, frame_id=pixel_digest(rgb), observed_at=0, source="png")
    tracker = StateTracker(profile.fields)
    tracker.ingest(frame, now=0)
    result = {
        "profile_sha256": profile.fingerprint,
        "frame_size": [rgb.shape[1], rgb.shape[0]],
        "state": asdict(tracker.snapshot(0)),
        "regions": list(profile.fields),
    }
    if overlay:
        directory = Path("runs") / uuid4().hex
        directory.mkdir(parents=True)
        image = directory / "vision-overlay.png"
        write_overlay(image, rgb, profile, frame)
        result["overlay"] = str(image.resolve())
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return 0
