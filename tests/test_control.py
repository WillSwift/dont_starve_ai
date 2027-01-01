from dataclasses import dataclass, replace
from multiprocessing import get_context
import os
from types import SimpleNamespace
from uuid import UUID

import pytest

from dontstarve_ai import win_input, worker
from dontstarve_ai.capture import Frame
from dontstarve_ai.control import Approval, Guard, Request, normalize_desktop, preview_to_client
from dontstarve_ai.windows import Binding, Geometry, Identity, Rect, WindowUnavailable


@dataclass
class Clock:
    time: float = 1.0

    def __call__(self):
        return self.time


class FakeBackend:
    def __init__(self):
        self.identity_value = Identity(4, 5, 6, r"C:\Steam\dontstarve_steam.exe", 7)
        self.geometry = Geometry(Rect(-40, 30, 160, 130), 125)
        self.reason = None
        self.events = []
        self.misroute = False
        self.physical = False
        self.owned = True
        self.success = True
        self.lose_on_move = False
        self.has_keyboard_focus = True

    def identity(self, hwnd):
        return self.identity_value

    def visible_geometry(self, hwnd):
        if self.reason:
            raise WindowUnavailable(self.reason)
        return self.geometry

    def hits(self, hwnd, x, y):
        return not self.misroute

    def keyboard_target(self, identity):
        return self.has_keyboard_focus

    def move(self, x, y):
        self.events.append(("move", x, y))
        self.point = x, y
        if self.lose_on_move:
            self.reason = "not_foreground"
        return self.success

    def cursor_at(self, x, y):
        return self.point == (x, y)

    def down(self, key):
        return self.physical

    def owns(self, kind, key):
        return self.owned

    def press(self, kind, key):
        self.events.append(("down", kind, key))
        return self.success

    def release(self, kind, key):
        self.events.append(("up", kind, key))
        return self.success


@pytest.fixture
def control():
    backend = FakeBackend()
    binding = Binding(backend, backend.identity_value)
    clock = Clock()
    records = []
    guard = Guard(binding, backend, lambda *args, **kw: records.append((args, kw)), clock,
                  holds_validated=True)
    frame = Frame("frame", binding.inspect(), 1.0, 1.0, b"")
    guard.beat(clock(), frame)
    return clock, backend, guard, frame, records


def arm(guard, action="tap", **fields):
    assert guard.arm(Approval(action, 2.0, **fields), confirmed=True, hotkey_ready=True)


def test_default_observes_without_sending(control):
    _, backend, guard, frame, records = control
    assert not guard.execute(Request("one", "tap", frame, 1.5, key=65))
    assert backend.events == []
    assert records[-1][0] == ("input_result", "rejected")


@pytest.mark.parametrize("confirmed, hotkey", [(False, True), (True, False)])
def test_confirm_and_ready_required(control, confirmed, hotkey):
    _, backend, guard, _, _ = control
    assert not guard.arm(Approval("tap", 2.0, key=65), confirmed=confirmed, hotkey_ready=hotkey)
    assert guard.state == "observe" and backend.events == []


def test_tap_and_no_replay(control):
    _, backend, guard, frame, _ = control
    arm(guard, key=65)
    request = Request("one", "tap", frame, 1.5, key=65)
    assert guard.execute(request)
    assert not guard.execute(request)
    assert backend.events == [("down", "key", 65), ("up", "key", 65)]


@pytest.mark.parametrize("reason", ["not_foreground", "window_occluded"])
def test_visibility_change_locks_without_backend_calls(control, reason):
    _, backend, guard, frame, _ = control
    arm(guard, key=65)
    backend.reason = reason
    assert not guard.execute(Request("one", "tap", frame, 1.5, key=65))
    assert backend.events == [] and guard.state == "locked"


def test_stale_frame_locks_even_with_heartbeat(control):
    clock, backend, guard, frame, _ = control
    arm(guard, key=65)
    clock.time += 0.51
    guard.beat(clock(), frame)
    assert not guard.execute(Request("one", "tap", frame, 1.7, key=65))
    assert backend.events == [] and guard.state == "locked"


def test_click_moves_then_revalidates(control):
    _, backend, guard, frame, _ = control
    arm(guard, "click", point=(0, 0))
    backend.lose_on_move = True
    assert not guard.execute(Request("one", "click", frame, 1.3, x=0, y=0))
    assert backend.events == [("move", -40, 30)]


def test_user_mouse_button_prevents_drag_before_move(control):
    _, backend, guard, frame, _ = control
    arm(guard, "click", point=(120, 90))
    backend.physical = True
    assert not guard.execute(Request("one", "click", frame, 1.3, x=120, y=90))
    assert backend.events == [] and guard.state == "locked"


@pytest.mark.parametrize("mouse", [False, True])
def test_fault_cleanup_locks_between_press_and_release(control, mouse):
    from dontstarve_ai.faults import _cleanup_trial

    clock, backend, guard, frame, _ = control
    backend.identity_value = replace(backend.identity_value, executable="python.exe")
    guard.binding = Binding(backend, backend.identity_value)
    frame = replace(frame, snapshot=guard.binding.inspect())
    guard.beat(clock(), frame)
    action = "click" if mouse else "tap"
    key = None if mouse else 65
    point = (120, 90) if mouse else None
    arm(guard, action, key=key, point=point)
    request = Request("test", action, frame, 1.3, key=key,
                      x=120 if mouse else None, y=90 if mouse else None)
    flags = [0xC001, 2, 4] if mouse else [0, 2]
    backend.calls = [dict(flags=f, count=1) for f in flags]
    _cleanup_trial(guard, request, SimpleNamespace(poll=lambda: False), lambda *a, **kw: None)
    assert guard.state == "locked" and guard.lock_reason == "cleanup_probe"
    if not mouse:
        from dontstarve_ai.worker import _release_receipt

        assert _release_receipt(guard, 65) == ("test", 65)
        assert _release_receipt(guard, 68) is None
        guard.backend.down = lambda key: True
        assert _release_receipt(guard, 65) is None
        guard.backend.down = lambda key: False
        guard.report_error = True
        assert _release_receipt(guard, 65) is None
    assert guard.held is None and not guard.execute(request)
    assert [event[0] for event in backend.events] == (["move"] if mouse else []) + ["down", "up"]


def test_cleanup_probe_rejects_game_target_before_sending(control):
    from dontstarve_ai.faults import _cleanup_trial

    _, backend, guard, frame, _ = control
    arm(guard, key=65)
    request = Request("probe", "tap", frame, 1.3, key=65)
    hotkey = SimpleNamespace(poll=lambda: False)
    assert not _cleanup_trial(guard, request, hotkey, lambda *args, **kwargs: None)
    assert guard.lock_reason == "cleanup_probe_outside_rehearsal"
    assert backend.events == []


@pytest.mark.parametrize("case", ["tap", "click", "unverified", "replay", "early", "stop",
                                  "heartbeat", "changed", "focus", "held"])
def test_bounded_rehearsal_worker(control, monkeypatch, tmp_path, case):
    clock, backend, _, _, _ = control
    identity = Identity(4, 5, 6, "python.exe", 7)
    backend.identity_value = identity
    backend.calls = []
    backend.user = None
    snapshot = Binding(backend, identity).inspect()
    replies = []
    hotkey = SimpleNamespace(ready=True, received=None, close=lambda: None)
    hotkey.poll = lambda: hotkey.received is not None
    monkeypatch.setattr(worker, "StopHotkey", lambda user: hotkey)
    monkeypatch.setattr(worker, "WinWindows", lambda: backend)
    monkeypatch.setattr(worker, "monotonic", clock)
    monkeypatch.setattr(worker, "Guard", lambda *args: Guard(*args, clock=clock))
    monkeypatch.setattr(win_input, "WinInput", lambda windows: backend)
    monkeypatch.setattr(win_input, "preflight", lambda *args: dict(sender_integrity=1, target_integrity=1))
    click = case == "click"
    approval = Approval("click", 31, point=(120, 90)) if click else Approval("tap", 31, key=65)

    def messages():
        previous = None
        # 故意多准备一个请求，安全进程必须在第 14 个完成后结束。
        for index in range(15):
            if index:
                if case == "stop":
                    hotkey.received = clock()
                if case == "focus":
                    backend.has_keyboard_focus = False
                if case == "changed":
                    backend.geometry = Geometry(Rect(0, 0, 200, 100), 96)
                if case == "held":
                    backend.physical = True
                if case == "heartbeat":
                    clock.time += 0.51
                for _ in range(1 if case == "early" else 6):
                    clock.time += 0.2
                    yield clock(), Frame("beat", snapshot, clock(), clock(), b""), None, None
            frame = Frame(str(index), snapshot, clock(), clock(), b"")
            request_id = UUID(int=1 if case == "replay" else index + 1).hex
            request = Request(request_id, approval.action, frame, clock() + 0.25,
                              key=approval.key, x=120 if click else None, y=90 if click else None,
                              created=clock())
            yield clock(), frame, request, None if case == "unverified" else previous
            previous = request.id

    stream = messages()
    pipe = SimpleNamespace(send=replies.append, poll=lambda timeout: True,
                           recv=lambda: next(stream), close=lambda: None)
    worker._run(pipe, identity, approval, tmp_path, "sim", rehearsal_pid=5, samples=14)
    count = 14 if case in ("tap", "click") else 1
    assert len([item for item in replies if item[0] == "sent"]) == count
    assert [event[0] for event in backend.events] == (["move", "down", "up"] if click else ["down", "up"]) * count
    if count == 1:
        assert replies[-1][0] in ("stopped", "failed")


@pytest.mark.parametrize("point, misroute", [((200, 0), False), ((10, 10), True)])
def test_invalid_click_never_moves(control, point, misroute):
    _, backend, guard, frame, _ = control
    arm(guard, "click", point=point)
    backend.misroute = misroute
    assert not guard.execute(Request("one", "click", frame, 1.3, x=point[0], y=point[1]))
    assert backend.events == []


def test_geometry_change_stops_before_input(control):
    _, backend, guard, frame, _ = control
    arm(guard, key=65)
    backend.geometry = Geometry(Rect(-39, 30, 161, 130), 125)
    assert not guard.execute(Request("one", "tap", frame, 1.3, key=65))
    assert backend.events == []


def test_game_click_releases_once_after_seventy_ms(control):
    clock, backend, guard, frame, _ = control
    guard.game_click_ms = 70
    arm(guard, "click", point=(120, 90))
    assert guard.execute(Request("click", "click", frame, 1.3, x=120, y=90))
    clock.time = 1.06
    guard.tick()
    assert guard.held
    clock.time = 1.08
    guard.tick()
    guard.tick()
    assert not guard.held and [event[0] for event in backend.events] == ["move", "down", "up"]


def test_hold_expires_and_clears_owned_key(control):
    clock, backend, guard, frame, _ = control
    arm(guard, "hold", key=65, hold_ms=200)
    assert guard.execute(Request("one", "hold", frame, 1.4, key=65, hold_ms=200))
    assert guard.held
    clock.time = 1.25
    guard.tick()
    assert backend.events == [("down", "key", 65), ("up", "key", 65)]
    assert guard.held is None


@pytest.mark.parametrize("case", ["deadline", "stop", "exit", "duplicate", "missing", "focus", "timeout"])
def test_held_worker_uses_single_release_or_locks(control, case):
    clock, backend, guard, frame, records = control
    arm(guard, "hold", key=65, hold_ms=300)
    request = Request("one", "hold", frame, 1.4, key=65, hold_ms=300)
    assert guard.execute(request)
    hotkey = SimpleNamespace(received=1.0 if case == "stop" else None)
    guard.stop_requested = lambda: case == "stop"

    def poll(timeout):
        clock.time += timeout
        if case == "focus":
            backend.has_keyboard_focus = False
        if case == "timeout":
            clock.time = 1.48
        return case in {"exit", "duplicate", "missing"}

    def read():
        if case == "exit":
            raise EOFError
        return clock(), None if case == "missing" else frame, request if case == "duplicate" else None, None

    complete = worker.finish_held_action(SimpleNamespace(poll=poll, recv=read), guard, hotkey, frame.snapshot)
    assert complete == (case == "deadline")
    assert guard.state == ("armed" if complete else "locked")
    assert backend.events[0] == ("down", "key", 65)
    if case == "focus":
        assert len(backend.events) == 1 and guard.held and guard.cleanup_reported
    else:
        assert backend.events[1:] == [("up", "key", 65)] and guard.held is None
    if case == "exit":
        assert guard.lock_reason == "parent_exited"
    if case == "stop":
        assert any(item[0] == ("emergency_stop", "blocked") for item in records)


def test_real_hold_gate(control):
    _, backend, guard, frame, _ = control
    guard.holds_validated = False
    arm(guard, "hold", key=65, hold_ms=200)
    assert not guard.execute(Request("one", "hold", frame, 1.4, key=65, hold_ms=200))
    assert backend.events == []


def _isolated_request_client(pipe):
    pipe.send("ready")
    if pipe.poll(5) and pipe.recv() == "holding":
        os._exit(73)
    pipe.close()


def test_real_pipe_disconnect_after_simulated_press(control):
    """只结束新建的替身请求进程，独立安全循环保留异常清理证据。"""
    _, backend, guard, frame, records = control
    context = get_context("spawn")
    parent, child = context.Pipe()
    client = context.Process(target=_isolated_request_client, args=(child,))
    client.start()
    child.close()
    try:
        assert parent.poll(5) and parent.recv() == "ready"
        arm(guard, "hold", key=65, hold_ms=200)
        assert guard.execute(Request("exit", "hold", frame, 1.3, key=65, hold_ms=200))
        parent.send("holding")
        assert not worker.finish_held_action(parent, guard, SimpleNamespace(received=None), frame.snapshot)
        assert guard.state == "locked" and guard.lock_reason == "parent_exited"
        assert backend.events == [("down", "key", 65), ("up", "key", 65)] and not guard.held
        assert not guard.execute(Request("late", "tap", frame, 1.3, key=65))
        assert len(backend.events) == 2
    finally:
        parent.close()
        client.join(5)
    assert client.exitcode == 73


def test_physical_key_not_taken(control):
    _, backend, guard, frame, _ = control
    arm(guard, key=65)
    backend.physical = True
    assert not guard.execute(Request("one", "tap", frame, 1.4, key=65))
    assert backend.events == []


def test_foreground_without_keyboard_focus_never_sends(control):
    _, backend, guard, frame, _ = control
    arm(guard, key=65)
    backend.has_keyboard_focus = False
    assert not guard.execute(Request("one", "tap", frame, 1.4, key=65))
    assert backend.events == []


def test_short_write_has_no_invented_owned_key(control):
    _, backend, guard, frame, _ = control
    arm(guard, key=65)
    backend.success = False
    assert not guard.execute(Request("one", "tap", frame, 1.4, key=65))
    assert guard.held is None


def test_stop_with_focus_releases_owned_key(control):
    clock, backend, guard, frame, records = control
    arm(guard, "hold", key=65, hold_ms=400)
    assert guard.execute(Request("one", "hold", frame, 1.4, key=65, hold_ms=400))
    guard.stop("emergency_stop", received=clock())
    assert guard.held is None and guard.state == "locked"
    assert backend.events[-1] == ("up", "key", 65)
    assert any(item[0] == ("emergency_stop", "blocked") for item in records)


def test_stop_without_focus_reports_unconfirmed_and_never_sends_up(control):
    _, backend, guard, frame, records = control
    arm(guard, "hold", key=65, hold_ms=400)
    assert guard.execute(Request("one", "hold", frame, 1.4, key=65, hold_ms=400))
    backend.reason = "not_foreground"
    guard.stop("parent_exited")
    assert guard.state == "locked" and guard.held
    assert backend.events == [("down", "key", 65)]
    assert records[-1][0] == ("input_release", "unconfirmed")
    assert not guard.reset(confirmed=True)


def test_heartbeat_at_limit_locks(control):
    clock, backend, guard, _, _ = control
    arm(guard, key=65)
    clock.time = 1.5
    guard.tick()
    assert guard.state == "locked"
    assert backend.events == []


def test_heartbeat_locks_early_enough_for_worker_polling(control):
    clock, backend, guard, frame, _ = control
    arm(guard, key=65)
    clock.time += 0.48
    guard.tick()
    assert guard.lock_reason == "heartbeat_timeout"
    guard.beat(clock(), frame)
    assert not guard.execute(Request("late", "tap", frame, 1.6, key=65))
    assert not backend.events


def test_journal_error_denies_real_output(control):
    _, backend, guard, frame, _ = control
    arm(guard, key=65)

    def broken(*args, **kwargs):
        raise OSError("disk full")

    guard.journal = broken
    assert not guard.execute(Request("one", "tap", frame, 1.4, key=65))
    assert guard.state == "locked" and backend.events == []


def test_desktop_and_preview_edges():
    image = Rect(10, 20, 110, 70)
    assert preview_to_client(10, 20, image, 200, 100) == (0, 0)
    assert preview_to_client(109, 69, image, 200, 100) == (198, 98)
    with pytest.raises(ValueError):
        preview_to_client(110, 69, image, 200, 100)
    desktop = Rect(-1920, 0, 1920, 1080)
    for x, y in [(-1920, 0), (1919, 1079), (-1, 100), (0, 500)]:
        nx, ny = normalize_desktop(x, y, desktop)
        assert (nx * desktop.width // 65536 + desktop.left, ny * desktop.height // 65536) == (x, y)
