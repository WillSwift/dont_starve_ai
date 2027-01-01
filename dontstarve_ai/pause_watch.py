"""受控演练的独立暂停检查。仅允许请求自有演练窗口改变显示状态。"""

from dataclasses import dataclass
from multiprocessing import get_context
import os
from time import monotonic, sleep

from .control import HEARTBEAT_TIMEOUT, MAX_AGE
from .windows import WindowUnavailable


@dataclass(frozen=True)
class Result:
    reason: str
    outcome: str
    attempts: int
    confirmations: int


def protect(session, controller, *, clock=monotonic, wait=sleep):
    """启动前核实首帧，保护进程掌握时间预算，控制端只可更新心跳或提前停止。"""
    attempts = confirmations = 0
    reason = "preflight"
    last = None

    def outcome(status):
        return Result(reason, status, attempts, confirmations)

    def observe():
        nonlocal last
        if session.stopped():
            raise WindowUnavailable("emergency_stop")
        current = session.sample()
        if (current is None or current.snapshot != session.snapshot or
                not 0 <= clock() - current.started < MAX_AGE or
                (last and (current.id == last.id or current.started <= last.started))):
            raise WindowUnavailable("untrusted_frame")
        last = current
        return session.classify(current)

    try:
        if session.snapshot.identity.is_game:
            raise WindowUnavailable("rehearsal_only")
        state = observe()
        if state == "paused":
            wait(0.125)
            return outcome("already_paused" if observe() == "paused" else "ambiguous")
        if state != "running":
            return outcome("ambiguous")
        started = beat = clock()
        deadline = started + 12
        controller.start()
        while True:
            now = clock()
            if session.stopped():
                raise WindowUnavailable("emergency_stop")
            if now >= deadline:
                reason = "deadline"
                break
            if now - beat >= HEARTBEAT_TIMEOUT:
                reason = "heartbeat_timeout"
                break
            wait(0.01)
            if clock() >= deadline or clock() - beat >= HEARTBEAT_TIMEOUT:
                reason = "deadline" if clock() >= deadline else "heartbeat_timeout"
                break
            if controller.exited():
                reason = "requester_exited"
                break
            stamp = controller.timestamp()
            if stamp != beat and stamp != 0:
                now = clock()
                if (type(stamp) is not float or not beat < stamp <= now
                        or now - beat >= HEARTBEAT_TIMEOUT or now >= deadline):
                    reason = "invalid_heartbeat"
                    break
                beat = stamp
            if clock() - last.started >= 0.125:
                state = observe()
                if state != "running":
                    reason = "scene_changed"
                    break
        session.lock(reason)
        state = observe()
        if state == "paused":
            wait(0.125)
            return outcome("already_paused" if observe() == "paused" else "ambiguous")
        if state != "running" or reason in ("scene_changed", "invalid_heartbeat"):
            return outcome("ambiguous")
        attempts = 1
        if not session.request_pause(last):
            return outcome("request_failed")
        requested = clock()
        while clock() - requested < 1:
            wait(0.125)
            state = observe()
            if last.started <= requested or clock() - requested > 1:
                return outcome("unconfirmed")
            confirmations = confirmations + 1 if state == "paused" else 0
            if confirmations == 2:
                return outcome("confirmed")
            if state not in ("running", "paused"):
                return outcome("ambiguous")
        return outcome("unconfirmed")
    except Exception as error:
        reason = str(error) or type(error).__name__
        return outcome("blocked")
    finally:
        if not session.locked:
            session.lock(reason)


def _decision_fixture(mode, signal, heartbeat):
    heartbeat.value = -1
    timeout = monotonic() + 8
    while signal.value == 0 and monotonic() < timeout:
        sleep(0.01)
    if signal.value != 1:
        return
    if mode == "exit":
        os._exit(73)
    while signal.value == 1 and monotonic() < timeout + 15:
        if mode == "deadline":
            heartbeat.value = monotonic()
        sleep(0.05)


class DecisionFixture:
    """专用演练请求端。监护循环直接检查进程存活及共享心跳。"""

    def __init__(self, mode):
        ctx = get_context("spawn")
        self.signal = ctx.RawValue("i", 0)
        self.beat = ctx.RawValue("d", 0)
        self.process = ctx.Process(target=_decision_fixture, args=(mode, self.signal, self.beat))
        self.process.start()

    def start(self):
        self.signal.value = 1

    def exited(self):
        return self.process.exitcode is not None

    def timestamp(self):
        return max(0.0, self.beat.value)

    def close(self):
        self.signal.value = 2
        self.process.join(2)


def reviewed_pause(rgb, reference):
    """仅核对 1280×720 暂停页已审阅的标题与菜单，匹配失败时状态未知。"""
    import cv2

    if rgb.shape != (720, 1280, 3) or reference.shape != rgb.shape:
        return "unknown"
    for area in ((slice(280, 342), slice(577, 693)), (slice(387, 458), slice(313, 960))):
        if reference[area].std() < 15 or cv2.absdiff(rgb[area], reference[area]).mean() > 5:
            return "unknown"
    return "paused"
