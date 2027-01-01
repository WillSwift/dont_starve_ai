"""受控输入的状态机与可替换的系统输入出口。"""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from .capture import Frame
from .windows import Binding, Rect, WindowUnavailable


MAX_AGE = 0.5
# 给安全进程的 10 毫秒轮询、窗口检查和系统调度预留余量。
HEARTBEAT_TIMEOUT = MAX_AGE - 0.03


def preview_to_client(x: int, y: int, image: Rect, width: int, height: int) -> tuple[int, int]:
    if not image.contains(x, y) or width <= 0 or height <= 0:
        raise ValueError("preview_outside_image")
    return (x - image.left) * width // image.width, (y - image.top) * height // image.height


def normalize_desktop(x: int, y: int, desktop: Rect) -> tuple[int, int]:
    if not desktop.contains(x, y) or desktop.width > 65536 or desktop.height > 65536:
        raise ValueError("point_outside_desktop")
    return (
        ((x - desktop.left) * 65536 + desktop.width - 1) // desktop.width,
        ((y - desktop.top) * 65536 + desktop.height - 1) // desktop.height,
    )


@dataclass(frozen=True)
class Request:
    id: str
    action: str
    frame: Frame
    expires: float
    key: int | None = None
    x: int | None = None
    y: int | None = None
    hold_ms: int = 0
    created: float = 0.0


@dataclass(frozen=True)
class Approval:
    action: str
    expires: float
    key: int | None = None
    point: tuple[int, int] | None = None
    hold_ms: int = 0


@dataclass(frozen=True)
class Held:
    kind: str
    key: int
    point: tuple[int, int] | None
    deadline: float
    pressed_at: float


class Guard:
    def __init__(self, binding: Binding, backend, journal, clock=monotonic, *, holds_validated=False):
        self.binding = binding
        self.backend = backend
        self.journal = journal
        self.clock = clock
        self.holds_validated = holds_validated
        self.game_click_ms = 0
        self.state = "observe"
        self.approval: Approval | None = None
        self.frame: Frame | None = None
        self.held: Held | None = None
        self.last_release: tuple[str, str, int] | None = None
        self.heartbeat: float | None = None
        self.request_id: str | None = None
        self.used = False
        self.cleanup_reported = False
        self.report_error = False
        self.stop_requested = lambda: False
        self.lock_reason = None
        self.blocked_at = None

    def log(self, event, result, **fields):
        try:
            self.journal(event, result, **fields)
            return True
        except OSError:
            self.state = "locked"
            self.approval = None
            self.report_error = True
            return False

    def beat(self, observed: float, frame: Frame | None) -> None:
        now = self.clock()
        if 0 <= now - observed < HEARTBEAT_TIMEOUT:
            self.heartbeat = observed
            self.frame = frame

    def arm(self, approval: Approval, *, confirmed: bool, hotkey_ready: bool) -> bool:
        if (
            self.state != "observe" or not confirmed or not hotkey_ready or
            approval.expires <= self.clock() or self.stop_requested() or not self._heartbeat_valid()
        ):
            return False
        try:
            self._current()
        except (WindowUnavailable, OSError):
            return False
        self.approval = approval
        self.state = "armed"
        self.used = False
        return self.log("input_arm", "ready")

    def reset(self, *, confirmed: bool) -> bool:
        if not confirmed or self.held is not None or self.report_error or self.stop_requested():
            return False
        try:
            self._current()
        except (WindowUnavailable, OSError):
            return False
        self.state = "observe"
        self.approval = None
        self.request_id = None
        self.lock_reason = self.blocked_at = None
        return True

    def confirm_cleanup(self, *, confirmed: bool) -> bool:
        if not confirmed or self.state != "locked" or not self.held or self.backend.down(self.held.key):
            return False
        self.held = None
        return self.log("input_release", "operator_confirmed", request_id=self.request_id)

    def _heartbeat_valid(self) -> bool:
        return self.heartbeat is not None and 0 <= self.clock() - self.heartbeat < HEARTBEAT_TIMEOUT

    def _current(self):
        frame = self.frame
        if frame is None or not 0 <= self.clock() - frame.started <= MAX_AGE:
            raise WindowUnavailable("stale_frame")
        snapshot = self.binding.inspect()
        if snapshot != frame.snapshot:
            raise WindowUnavailable("geometry_or_binding_changed")
        return snapshot

    def _before(self, request: Request, point: tuple[int, int] | None = None):
        if self.stop_requested():
            raise WindowUnavailable("emergency_stop")
        if self.state != "armed" or self.approval is None or not self._heartbeat_valid():
            raise WindowUnavailable("input_not_armed_or_heartbeat_lost")
        if self.clock() >= min(self.approval.expires, request.expires):
            raise WindowUnavailable("input_request_expired")
        snapshot = self._current()
        if request.frame.snapshot != snapshot or not 0 <= self.clock() - request.frame.started <= MAX_AGE:
            raise WindowUnavailable("request_frame_invalid")
        if point is not None and not self.backend.hits(snapshot.identity.hwnd, *point):
            raise WindowUnavailable("hit_window_mismatch")
        if request.action in {"tap", "hold"} and not self.backend.keyboard_target(snapshot.identity):
            raise WindowUnavailable("keyboard_focus_mismatch")
        if self.stop_requested():
            raise WindowUnavailable("emergency_stop")
        return snapshot

    def execute(self, request: Request, *, cleanup_probe: bool = False) -> bool:
        self.last_release = None
        self.request_id = request.id
        try:
            snapshot = self._before(request)
            approval = self.approval
            if (
                self.used or self.held is not None or request.action != approval.action
                or request.key != approval.key or request.hold_ms != approval.hold_ms
                or (request.x, request.y) != (approval.point or (None, None))
            ):
                raise WindowUnavailable("action_outside_approval")
            self.used = True
            if cleanup_probe and (request.action not in {"tap", "click"} or snapshot.identity.is_game):
                raise WindowUnavailable("cleanup_probe_outside_rehearsal")
            if not self.log("input_request", "authorized", request_id=request.id, frame_id=request.frame.id):
                return False
            if request.action == "click":
                rect = snapshot.geometry.desktop_rect
                point = rect.left + request.x, rect.top + request.y
                if not rect.contains(*point):
                    raise WindowUnavailable("point_outside_client")
                if any(self.backend.down(button) for button in (1, 2, 4, 5, 6)):
                    raise WindowUnavailable("mouse_button_already_down")
                self._before(request, point)
                if not self.backend.move(*point):
                    raise WindowUnavailable("move_not_inserted")
                if not self.log("input_step", "os_inserted", request_id=request.id, step="mouse_move"):
                    raise WindowUnavailable("journal_failed")
                self._before(request, point)
                if not self.backend.cursor_at(*point):
                    raise WindowUnavailable("cursor_moved")
                duration = self.game_click_ms if snapshot.identity.is_game else 0
                if duration not in (0, 70):
                    raise WindowUnavailable("invalid_click_duration")
                self._press(request, "mouse", 1, point, duration, cleanup_probe=cleanup_probe)
            elif request.action in {"tap", "hold"}:
                if request.key is None or not 1 <= request.key <= 254:
                    raise WindowUnavailable("unsupported_key")
                if request.action == "hold" and (
                    not self.holds_validated or not 0 < request.hold_ms <= 500
                    or self.clock() + request.hold_ms / 1000 >= approval.expires
                ):
                    raise WindowUnavailable("hold_not_validated_or_out_of_range")
                self._press(request, "key", request.key, None, request.hold_ms, cleanup_probe=cleanup_probe)
            else:
                raise WindowUnavailable("unsupported_action")
        except (WindowUnavailable, OSError, ValueError) as error:
            self.stop(str(error))
            self.log("input_result", "rejected", request_id=request.id, reason=str(error))
            return False
        reported = self.log(
            "input_result", "os_inserted", request_id=request.id, frame_id=request.frame.id,
            submit_latency_ms=(self.clock() - request.created) * 1000 if request.created else None,
        )
        if not reported:
            self.stop("journal_failed")
        return reported

    def _press(self, request, kind, key, point, duration_ms, *, cleanup_probe):
        if self.backend.down(key):
            raise WindowUnavailable("already_physically_down")
        self._before(request, point)
        if not self.backend.press(kind, key):
            raise WindowUnavailable("down_not_inserted")
        pressed = self.clock()
        self.held = Held(kind, key, point, pressed + duration_ms / 1000, pressed)
        self.cleanup_reported = False
        if cleanup_probe:
            raise WindowUnavailable("cleanup_probe")
        if not duration_ms:
            self._before(request, point)
            if not self._release():
                raise WindowUnavailable("release_unconfirmed")
        elif not self.log("input_step", "os_inserted", request_id=request.id, step=f"{kind}_down"):
            raise WindowUnavailable("journal_failed")

    def _release(self) -> bool:
        held = self.held
        if held is None:
            return True
        try:
            snap = self._current()
            if held.point is not None and (
                not self.backend.hits(snap.identity.hwnd, *held.point)
                or not self.backend.cursor_at(*held.point)
            ):
                return False
            if held.kind == "key" and not self.backend.keyboard_target(snap.identity):
                return False
            if not self.backend.owns(held.kind, held.key):
                return False
            self._current()
            if not self.backend.release(held.kind, held.key):
                return False
        except (WindowUnavailable, OSError):
            return False
        self.held = None
        self.log("input_release", "os_inserted", request_id=self.request_id,
                 pressed_at=held.pressed_at, released_at=self.clock())
        self.last_release = (self.request_id, held.kind, held.key)
        return True

    def stop(self, reason: str, *, received: float | None = None) -> None:
        self.state = "locked"
        self.approval = None
        blocked = self.clock()
        if self.lock_reason is None:
            self.lock_reason = reason
            self.blocked_at = blocked
        unresolved = not self.cleanup_reported and not self._release()
        if received is not None:
            self.log("emergency_stop", "blocked", reason=reason, received_at=received, blocked_at=blocked,
                     stop_latency_ms=(blocked - received) * 1000)
        else:
            self.log("input_lock", "blocked", reason=reason, request_id=self.request_id, blocked_at=blocked)
        if unresolved:
            self.cleanup_reported = True
            self.log("input_release", "unconfirmed", reason=reason,
                     request_id=self.request_id, held_kind=self.held.kind, held_code=self.held.key)

    def tick(self, *, hotkey=None) -> None:
        if self.state != "armed":
            return
        if self.stop_requested():
            self.stop("emergency_stop", received=hotkey.received if hotkey else None)
            return
        if not self._heartbeat_valid():
            self.stop("heartbeat_timeout")
            return
        if self.clock() >= self.approval.expires:
            self.stop("approval_timeout")
            return
        try:
            self._current()
        except (WindowUnavailable, OSError) as error:
            self.stop(str(error))
            return
        if self.held and self.clock() >= self.held.deadline and not self._release():
            self.stop("release_unconfirmed")
