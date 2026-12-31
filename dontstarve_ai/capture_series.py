"""从已经验证的画面按间隔保存有限张截图。"""

from dataclasses import asdict
import re
from time import monotonic

from .capture import Capture, rgb_digest
from .diagnostics import Journal
from .windows import WindowUnavailable


SESSION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")


def valid_session(session: object) -> bool:
    return isinstance(session, str) and SESSION_PATTERN.fullmatch(session) is not None


class CaptureSeries:
    def __init__(self, journal: Journal, session: str, limit: int, interval: int, *, clock=monotonic):
        self.journal = journal
        self.session = session
        self.limit = limit
        self.interval = interval
        self.clock = clock
        self.saved = self.failed = 0
        self.next_at = float("-inf")
        self.journal("dataset", "configured", **self.summary())

    def sample(self, capture: Capture, *, deadline: float) -> None:
        frame = capture.latest
        if frame is None or self.saved >= self.limit or not self.next_at <= self.clock() < deadline:
            return
        try:
            path = capture.save(self.journal.directory / "samples")
        except (OSError, WindowUnavailable) as error:
            self.failed += 1
            self.journal("dataset", "save_failed", session=self.session, frame_id=frame.id, reason=str(error))
        else:
            self.saved += 1
            geometry = frame.snapshot.geometry
            rect = geometry.desktop_rect
            self.journal(
                "dataset", "saved", session=self.session, sequence=self.saved, frame_id=frame.id,
                frame_started=frame.started, frame_published=frame.published,
                geometry=asdict(geometry), geometry_revision=frame.snapshot.revision,
                frame_size=[rect.width, rect.height], png=path.relative_to(self.journal.directory).as_posix(),
                pixel_sha256=rgb_digest(frame.rgb, rect.width, rect.height),
            )
        finally:
            self.next_at = self.clock() + self.interval

    def summary(self) -> dict:
        return {
            "session": self.session, "limit": self.limit, "interval_seconds": self.interval,
            "saved": self.saved, "failed": self.failed,
        }
