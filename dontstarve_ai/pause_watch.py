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
        if not session.locked:
            return outcome("lock_failed")
        if session.release_confirmed is not True:
            return outcome("release_unconfirmed")
        state = observe()
        if state == "paused":
            wait(0.125)
            return outcome("already_paused" if observe() == "paused" else "ambiguous")
        if state != "running" or reason in ("scene_changed", "invalid_heartbeat"):
            return outcome("ambiguous")
        if session.stopped() or not 0 <= clock() - last.started < MAX_AGE:
            raise WindowUnavailable("pause_authorization_expired")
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


def _motion_replay(source, signal, heartbeat):
    import cv2
    from .movement_check import replay_motion

    direction, samples, journal = source
    frames = []
    for elapsed, path in samples:
        image = cv2.imread(str(path))
        if image is None or image.shape != (720, 1280, 3):
            raise ValueError("invalid_replay_frame")
        frames.append((elapsed, cv2.cvtColor(image, cv2.COLOR_BGR2RGB)))
    heartbeat.value = -1
    limit = monotonic() + 8
    while signal.value == 0 and monotonic() < limit:
        sleep(0.01)
    if signal.value != 1:
        return

    def progress():
        if signal.value != 1:
            raise WindowUnavailable("permission_revoked")
        heartbeat.value = monotonic()

    try:
        reason = replay_motion(direction, frames, progress, journal)
    except WindowUnavailable as error:
        reason = str(error)
    journal("replay", reason, direction=direction)
    if reason != "motion_verified":
        raise SystemExit(75)


class DecisionFixture:
    """专用演练请求端。监护循环直接检查进程存活及共享心跳。"""

    def __init__(self, mode, *, replay=None):
        ctx = get_context("spawn")
        self.signal = ctx.RawValue("i", 0)
        self.beat = ctx.RawValue("d", 0)
        target = _decision_fixture if replay is None else _motion_replay
        self.process = ctx.Process(target=target, args=(mode if replay is None else replay, self.signal, self.beat))
        self.process.start()

    def start(self):
        self.signal.value = 1

    def exited(self):
        return self.process.exitcode is not None

    def timestamp(self):
        return max(0.0, self.beat.value)

    def revoke(self):
        """等待离线请求端退出，超时保持拒绝，清理交给 close。"""
        self.signal.value = 2
        self.process.join(0.15)
        return self.process.exitcode is not None

    def close(self):
        self.signal.value = 2
        self.process.join(2)
        # 演练子进程只计算离线画面，不拥有任何系统按键。
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(2)
            if self.process.is_alive():
                raise RuntimeError("rehearsal_cleanup_failed")


def reviewed_pause(rgb, reference):
    """仅核对 1280×720 暂停页已审阅的标题与菜单，匹配失败时状态未知。"""
    import cv2

    if rgb.shape != (720, 1280, 3) or reference.shape != rgb.shape:
        return "unknown"
    for area in ((slice(280, 342), slice(577, 693)), (slice(387, 458), slice(313, 960))):
        if reference[area].std() < 15 or cv2.absdiff(rgb[area], reference[area]).mean() > 5:
            return "unknown"
    return "paused"
