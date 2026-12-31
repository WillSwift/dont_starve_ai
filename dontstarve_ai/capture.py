"""只保留最新有效画面，按需保存 PNG。"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from struct import pack
from time import monotonic
from uuid import uuid4

from .windows import Binding, Rect, Snapshot, WindowUnavailable


SAVE_MAX_AGE = 0.5


def rgb_digest(rgb, width: int, height: int) -> str:
    digest = sha256(pack(">II", width, height))
    digest.update(rgb)
    return digest.hexdigest()


@dataclass(frozen=True)
class Frame:
    id: str
    snapshot: Snapshot
    started: float
    published: float
    rgb: bytes


class Capture:
    def __init__(self, binding: Binding, grab, clock=monotonic):
        self.binding = binding
        self.grab = grab
        self.clock = clock
        self.latest: Frame | None = None
        self.status = "waiting"

    def sample(self) -> Frame | None:
        self.latest = None
        try:
            before = self.binding.inspect()
            rect = before.geometry.desktop_rect
            started = self.clock()
            rgb = self.grab(rect)
            after = self.binding.inspect()
            if after != before:
                raise WindowUnavailable("capture_geometry_changed")
            if len(rgb) != rect.width * rect.height * 3:
                raise WindowUnavailable("capture_size_mismatch")
        except WindowUnavailable as error:
            self.status = str(error)
            return None
        except Exception:
            self.status = "capture_failed"
            return None
        self.latest = Frame(uuid4().hex, before, started, self.clock(), rgb)
        self.status = "live"
        return self.latest

    def save(self, directory: Path) -> Path:
        frame = self.latest
        if frame is None or not 0 <= self.clock() - frame.started <= SAVE_MAX_AGE:
            self.latest = None
            raise WindowUnavailable("no_current_frame")
        self._check_save_window(frame)
        from mss.tools import to_png

        rect = frame.snapshot.geometry.desktop_rect
        png = to_png(frame.rgb, (rect.width, rect.height))
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{frame.id}-{uuid4().hex}.png"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as file:
                temporary = Path(file.name)
                file.write(png)
            self._check_save_window(frame)
            if not 0 <= self.clock() - frame.started <= SAVE_MAX_AGE:
                self.latest = None
                raise WindowUnavailable("no_current_frame")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return path

    def _check_save_window(self, frame: Frame) -> None:
        try:
            if self.binding.inspect() != frame.snapshot:
                raise WindowUnavailable("snapshot_window_changed")
        except WindowUnavailable:
            self.latest = None
            raise


class MSSCapture:
    def __init__(self):
        from mss import MSS

        self.backend = MSS()

    def grab(self, rect: Rect) -> bytes:
        result = self.backend.grab(
            {"left": rect.left, "top": rect.top, "width": rect.width, "height": rect.height}
        )
        return result.rgb

    def close(self) -> None:
        self.backend.close()
