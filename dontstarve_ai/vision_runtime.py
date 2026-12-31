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


class LiveVision:
    def __init__(self, path: Path, journal: Journal, clock=monotonic):
        self.profile = VisionProfile(path)
        self.tracker = StateTracker(self.profile.fields)
        self.journal = journal
        self.clock = clock
        self.last_snapshot = None
        self.next_frame = float("-inf")
        self.latencies: list[float] = []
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

        if self.last_snapshot is not None and frame.snapshot != self.last_snapshot:
            self._invalidate(frame.started, "capture_geometry_changed")
            self.next_frame = now + 0.25
        self.last_snapshot = frame.snapshot

        if now < self.next_frame:
            before = self.tracker.frame
            state = self.tracker.snapshot(now)
            if before is not None and state.status == "stale":
                self.journal("vision", state.status, **_state_details(state))
            return

        self.next_frame = now + 0.25
        size = frame.snapshot.geometry.desktop_rect
        rgb = np.frombuffer(frame.rgb, dtype=np.uint8).reshape(size.height, size.width, 3)
        try:
            result = self.profile.inspect(rgb, frame_id=frame.id, observed_at=frame.started, source="capture")
        except cv2.error as error:
            self._invalidate(self.clock(), "vision_failed", force=True, error=str(error))
            return

        finished = self.clock()
        duration = finished - now
        self.latencies.append(duration)
        self.tracker.ingest(result, now=finished)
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

    def preview_status(self) -> str:
        state = self.tracker.snapshot(self.clock())
        matched = sum(item.value is not None for item in state.fields.values())
        return f"视觉已识别 {matched}/{len(state.fields)}"

    def summary(self) -> dict:
        return {
            "profile_sha256": self.profile.fingerprint,
            "processed_frames": len(self.latencies),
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
