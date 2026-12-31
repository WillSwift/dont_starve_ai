"""受控输入子进程。观察入口不会启动此进程。"""

from __future__ import annotations

import ctypes as c
import os
import sys
from ctypes import wintypes as w
from dataclasses import replace
from multiprocessing import get_context
from time import monotonic

from .control import Approval, Guard, Request
from .diagnostics import Journal
from .windows import Binding, Identity, WinWindows, win_function


class StopHotkey:
    ID = 1

    def __init__(self, user):
        self.register = win_function(user, "RegisterHotKey", w.BOOL, w.HWND, c.c_int, w.UINT, w.UINT)
        self.unregister = win_function(user, "UnregisterHotKey", w.BOOL, w.HWND, c.c_int)
        self.peek = win_function(
            user, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT,
        )
        self.ready = bool(self.register(None, self.ID, 0x4003, 0x79))
        self.received: float | None = None

    def poll(self) -> bool:
        message = w.MSG()
        if self.received is None and self.peek(c.byref(message), None, 0x312, 0x312, 1):
            self.received = monotonic()
        return self.received is not None

    def close(self):
        if self.ready:
            self.unregister(None, self.ID)


def _run(pipe, identity: Identity, approval: Approval, directory, run_id, *, rehearsal_pid=None) -> None:
    from .win_input import WinInput

    hotkey = None
    guard = None
    try:
        journal = Journal(directory, run_id=run_id, mode="input-test")
        windows = WinWindows()
        binding = Binding(windows, identity)
        hotkey = StopHotkey(windows.user)
        expected_target = identity.pid == rehearsal_pid if rehearsal_pid is not None else identity.is_game
        if windows.identity(identity.hwnd) != identity or not expected_target:
            journal("input_lock", "blocked", reason="window_identity_changed")
            pipe.send(("failed", "window_identity_changed"))
            return
        if not hotkey.ready:
            journal("input_lock", "blocked", reason="hotkey_unavailable")
            pipe.send(("failed", "hotkey_unavailable"))
            return
        guard = Guard(binding, WinInput(windows), journal)
        guard.stop_requested = hotkey.poll
        pipe.send(("ready", None))
        while monotonic() < approval.expires:
            if hotkey.poll():
                guard.stop("emergency_stop", received=hotkey.received)
                pipe.send(("stopped", "emergency_stop"))
                break
            guard.tick()
            if guard.state == "locked":
                pipe.send(("stopped", "input_locked"))
                break
            if not pipe.poll(0.01):
                continue
            try:
                observed, frame, request = pipe.recv()
            except EOFError:
                guard.stop("parent_exited")
                break
            if frame is not None and binding.revision == 0:
                # 进程内的几何代次从观察进程的首次有效帧开始。
                binding.geometry = frame.snapshot.geometry
                binding.revision = frame.snapshot.revision
            guard.beat(observed, frame)
            if request is not None:
                armed = guard.arm(approval, confirmed=True, hotkey_ready=hotkey.ready)
                sent = armed and guard.execute(request)
                if not armed:
                    guard.stop("preflight_failed")
                    guard.log("input_result", "rejected", request_id=request.id, reason="preflight_failed")
                if hotkey.received is not None:
                    guard.stop("emergency_stop", received=hotkey.received)
                pipe.send(("sent" if sent else "failed", request.id))
                break
    except (OSError, RuntimeError) as error:
        print(f"输入测试进程故障 {error}", file=sys.stderr)
    finally:
        if guard is not None:
            if guard.held and guard.cleanup_reported:
                print(f"未确认释放 {guard.held.kind} {guard.held.key}，请人工确认。", file=sys.stderr)
            if guard.state != "locked" or (guard.held and not guard.cleanup_reported):
                guard.stop("input_session_ended")
            if guard.report_error:
                print("输入日志写入失败，输入已锁定。", file=sys.stderr)
        if hotkey is not None:
            hotkey.close()
        pipe.close()


class InputTest:
    def __init__(self, identity, approval, journal, *, rehearsal=False):
        context = get_context("spawn")
        self.connection, child = context.Pipe()
        self.worker = context.Process(
            target=_run, args=(child, identity, approval, journal.directory, journal.run_id),
            kwargs={"rehearsal_pid": os.getpid() if rehearsal else None},
        )
        self.worker.start()
        child.close()

    def update(self, frame, request: Request | None):
        metadata = replace(frame, rgb=b"") if frame else None
        if request:
            request = replace(request, frame=replace(request.frame, rgb=b""))
        self.connection.send((monotonic(), metadata, request))

    def responses(self):
        results = []
        while True:
            try:
                if not self.connection.poll():
                    break
                results.append(self.connection.recv())
            except EOFError:
                break
            except OSError as error:
                if getattr(error, "winerror", None) not in (109, 232, 233):
                    raise
                break
        return results

    def close(self):
        self.connection.close()
        # 关闭管道后由子进程处理已持有的按键，避免强制结束其清理路径。
        self.worker.join(2)
