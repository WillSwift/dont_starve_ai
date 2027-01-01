"""受控输入子进程。观察入口不会启动此进程。"""

from __future__ import annotations

import ctypes as c
import os
import sys
from ctypes import wintypes as w
from dataclasses import replace
from multiprocessing import get_context
from time import monotonic
from zlib import crc32

from .control import Approval, Guard, Request
from .diagnostics import Journal
from .windows import Binding, Identity, WinWindows, win_function


def input_tag(request_id: str) -> int:
    """为受控演练标记请求，跨进程、32/64 位均使用同一正整数。"""
    return 0x50000000 | (crc32(request_id.encode("utf-8")) & 0x0fffffff)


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
        self.payload = None

    def poll(self) -> bool:
        message = w.MSG()
        if self.received is None and self.peek(c.byref(message), None, 0x312, 0x312, 1):
            self.received = monotonic()
            self.payload = (message.wParam, message.lParam & 0xffff, (message.lParam >> 16) & 0xffff)
        return self.received is not None

    def close(self):
        if self.ready:
            self.unregister(None, self.ID)


MAX_SAMPLES = 15


def poll_observation(pipe, guard, timeout):
    """Windows 请求端异常退出时，轮询也可能早于 recv 报告管道断开。"""
    try:
        return pipe.poll(timeout)
    except (EOFError, BrokenPipeError):
        guard.stop("parent_exited")
    except OSError as error:
        if getattr(error, "winerror", None) not in (109, 232, 233):
            guard.stop("ipc_error")
            raise
        guard.stop("parent_exited")
    return False


def receive_observation(pipe, guard):
    """请求端异常退出时，先撤销许可，再离开安全循环。"""
    try:
        return pipe.recv()
    except (EOFError, BrokenPipeError):
        guard.stop("parent_exited")
    except OSError as error:
        if getattr(error, "winerror", None) not in (109, 232, 233):
            guard.stop("ipc_error")
            raise
        guard.stop("parent_exited")
    return None


def finish_held_action(pipe, guard, hotkey, snapshot):
    """在独立安全进程监控已登记按键，直到释放或锁定。"""
    while guard.held and guard.state == "armed":
        guard.tick(hotkey=hotkey)
        if not guard.held or guard.state != "armed":
            break
        if not poll_observation(pipe, guard, 0.005):
            continue
        observation = receive_observation(pipe, guard)
        if observation is None:
            break
        observed, frame, request, _ = observation
        if request is not None or frame is None or frame.snapshot != snapshot:
            guard.stop("hold_session_changed")
            break
        guard.beat(observed, frame)
    return guard.state == "armed" and guard.held is None and not guard.report_error


def _release_receipt(guard, key):
    """仅在权限撤销、系统接受释放且复查按键已抬起后给出回执。"""
    if (guard is None or guard.state != "locked" or guard.held or guard.report_error
            or guard.cleanup_reported or not guard.last_release):
        return None
    if guard.last_release != (guard.request_id, "key", key) or guard.backend.down(key):
        return None
    return guard.request_id, key


def _run(pipe, identity: Identity, approval: Approval, directory, run_id, *,
         rehearsal_pid=None, samples=1, game_hold=False, release_pipe=None) -> None:
    from .win_input import WinInput, preflight

    hotkey = None
    guard = None
    try:
        journal = Journal(directory, run_id=run_id, mode="input-test")
        if rehearsal_pid is None and identity.is_game and approval.action == "click":
            journal("input_lock", "blocked", reason="game_click_response_unverified")
            pipe.send(("failed", "game_click_response_unverified"))
            return
        if game_hold and (rehearsal_pid is not None or not identity.is_game or samples != 1
                          or approval.action != "hold" or approval.key not in (87, 65, 83, 68)
                          or type(approval.hold_ms) is not int or not 1 <= approval.hold_ms <= 500):
            journal("input_lock", "blocked", reason="invalid_hold_scope")
            pipe.send(("failed", "invalid_hold_scope"))
            return
        if type(samples) is not int or not 1 <= samples <= MAX_SAMPLES or (samples > 1 and (
            rehearsal_pid is None or identity.is_game or approval.hold_ms or not approval.expires <= monotonic() + 30
            or (approval.action, approval.key, approval.point) not in (
                ("tap", 65, None), ("click", None, (120, 90)),
            )
        )):
            journal("input_lock", "blocked", reason="invalid_sample_scope")
            pipe.send(("failed", "invalid_sample_scope"))
            return
        if identity.is_game:
            journal("input_lock", "blocked", reason="survival_pause_unverified")
            pipe.send(("failed", "survival_pause_unverified"))
            return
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
        backend = WinInput(windows)
        guard = Guard(binding, backend, journal, holds_validated=True) if game_hold else Guard(binding, backend, journal)
        guard.stop_requested = hotkey.poll
        tags = set()
        previous = None
        next_allowed = 0.0
        first_snapshot = None
        pipe.send(("ready", None))
        while monotonic() < approval.expires:
            if hotkey.poll():
                guard.stop("emergency_stop", received=hotkey.received)
                pipe.send(("stopped", "emergency_stop"))
                break
            guard.tick(hotkey=hotkey)
            if guard.state == "locked":
                pipe.send(("stopped", "input_locked"))
                break
            if not poll_observation(pipe, guard, 0.01):
                if guard.state == "locked":
                    break
                continue
            observation = receive_observation(pipe, guard)
            if observation is None:
                break
            observed, frame, request, verified = observation
            if frame is not None and binding.revision == 0:
                # 进程内的几何代次从观察进程的首次有效帧开始。
                binding.geometry = frame.snapshot.geometry
                binding.revision = frame.snapshot.revision
            if previous is not None:
                guard.tick(hotkey=hotkey)
                if (guard.state != "armed" or guard.held or frame is None
                        or frame.snapshot != first_snapshot or not windows.keyboard_target(identity)):
                    guard.stop("sample_session_changed")
                    pipe.send(("failed", "sample_session_changed"))
                    break
                if request is not None:
                    if (verified != previous or monotonic() < next_allowed
                            or input_tag(request.id) in tags):
                        guard.stop("sample_sequence_mismatch")
                        pipe.send(("failed", "sample_sequence_mismatch"))
                        break
                    # 每个动作使用新的单次许可。旧许可锁定或未释放时不能进入这里。
                    guard = Guard(binding, backend, journal)
                    guard.stop_requested = hotkey.poll
                    backend.calls.clear()
            guard.beat(observed, frame)
            if request is not None:
                check = preflight(windows, identity, request.key)
                sender, target = check["sender_integrity"], check["target_integrity"]
                comparable = sender is not None and target is not None and sender >= target
                journal("input_preflight", "checked", request_id=request.id, **check)
                if not comparable:
                    guard.stop("integrity_unavailable_or_target_higher")
                    pipe.send(("failed", "integrity_unavailable_or_target_higher"))
                    break
                if any(backend.down(key) for key in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
                    guard.stop("modifier_already_down")
                    pipe.send(("failed", "modifier_already_down"))
                    break
                if rehearsal_pid is not None:
                    backend.tag = input_tag(request.id)
                    tags.add(backend.tag)
                armed = guard.arm(approval, confirmed=True, hotkey_ready=hotkey.ready)
                sent = armed and guard.execute(request)
                if sent and guard.held:
                    pipe.send(("holding", request.id))
                    sent = finish_held_action(pipe, guard, hotkey, request.frame.snapshot)
                if not armed:
                    guard.stop("preflight_failed")
                    guard.log("input_result", "rejected", request_id=request.id, reason="preflight_failed")
                if hotkey.received is not None:
                    guard.stop("emergency_stop", received=hotkey.received)
                    sent = False
                for call in backend.calls:
                    journal("send_input", "os_inserted" if call["count"] == 1 else "rejected",
                            request_id=request.id, **call)
                pipe.send(("sent" if sent else "failed", request.id))
                if not sent or samples == 1 or len(tags) >= samples:
                    break
                previous = request.id
                first_snapshot = request.frame.snapshot
                next_allowed = monotonic() + 1.0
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
        if release_pipe is not None:
            try:
                receipt = _release_receipt(guard, approval.key)
                if receipt is not None:
                    release_pipe.send(receipt)
            except OSError:
                # 监护端已退出或系统状态不可读，不能据此恢复输入。
                pass
            finally:
                release_pipe.close()


class InputTest:
    def __init__(self, identity, approval, journal, *, rehearsal=False, samples=1, game_hold=False):
        context = get_context("spawn")
        self.connection, child = context.Pipe()
        self.release_reader, writer = context.Pipe(duplex=False) if game_hold else (None, None)
        self.worker = context.Process(
            target=_run, args=(child, identity, approval, journal.directory, journal.run_id),
            kwargs={"rehearsal_pid": os.getpid() if rehearsal else None, "samples": samples,
                    "game_hold": game_hold, "release_pipe": writer},
        )
        self.worker.start()
        child.close()
        if writer is not None:
            writer.close()

    def update(self, frame, request: Request | None, *, verified=None):
        metadata = replace(frame, rgb=b"") if frame else None
        if request:
            request = replace(request, frame=replace(request.frame, rgb=b""))
        self.connection.send((monotonic(), metadata, request, verified))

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

    def close(self, *, pending=None):
        self.connection.close()
        # 关闭管道后由子进程处理已持有的按键，避免强制结束其清理路径。
        self.worker.join(2)
        if self.release_reader is None:
            return False
        try:
            if pending is None or self.worker.exitcode != 0 or not self.release_reader.poll():
                return False
            return self.release_reader.recv() == (pending.id, pending.key)
        except (EOFError, OSError):
            return False
        finally:
            self.release_reader.close()
