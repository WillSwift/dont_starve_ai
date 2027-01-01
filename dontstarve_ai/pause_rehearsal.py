"""独立受控窗口暂停演练。内部事件只改变自有窗口内容。"""

from dataclasses import asdict
from multiprocessing import get_context
from types import SimpleNamespace
from pathlib import Path
import os
from time import monotonic, sleep
from uuid import uuid4

from .capture import Capture, MSSCapture
from .control import HEARTBEAT_TIMEOUT
from .diagnostics import Journal
from .pause_watch import DecisionFixture, protect
from .windows import Binding, WinWindows, WindowUnavailable


def rehearse(mode, log, root, label, api, backend, target, *, replay=None):
    controller = DecisionFixture(mode, replay=replay)
    label.configure(bg="#204060", text="受控模拟场景")
    root.update()
    try:
        if not target or target.pid != os.getpid() or target.is_game or api.identity(target.hwnd) != target:
            raise RuntimeError("unexpected_target")
        return measure(mode, log, root, label, api, backend, target, controller)
    finally:
        controller.close()


def _faulting_watcher(mode, progress):
    """在第二次观测中注入故障，模拟保护循环阻塞或退出。"""
    class Fixture:
        release_confirmed = True  # 纯观测替身没有输入设备。
        snapshot = SimpleNamespace(identity=SimpleNamespace(is_game=False))
        locked = False

        def sample(self):
            if progress.value:
                if mode == "watcher_exit":
                    os._exit(74)
                sleep(5)
                raise RuntimeError("fixture_expired")
            progress.value = monotonic()
            return SimpleNamespace(snapshot=self.snapshot, id=1, started=progress.value)

        def classify(self, frame):
            return "running"

        def stopped(self):
            return False

        def lock(self, reason):
            self.locked = True

        def start(self):
            pass

        def exited(self):
            return False

        def timestamp(self):
            return monotonic()

    fixture = Fixture()
    protect(fixture, fixture)


def watcher_failure(process, stamp, now):
    if process.exitcode is not None:
        return "watcher_exited"
    if stamp and now - stamp >= HEARTBEAT_TIMEOUT:
        return "watcher_stalled"
    return None


def rehearse_watcher(mode, log, root, label):
    ctx = get_context("spawn")
    progress = ctx.RawValue("d", 0)
    child = ctx.Process(target=_faulting_watcher, args=(mode, progress))
    label.configure(bg="#204060", text="模拟监护进程故障 · 真实输入禁用")
    root.update()
    child.start()
    try:
        limit = monotonic() + 5
        while True:
            root.update()
            now = monotonic()
            reason = watcher_failure(child, progress.value, now)
            if reason or now >= limit:
                break
            sleep(0.01)
        label.configure(bg="#9b2226", text="监护异常 · 请人工检查暂停状态")
        root.update()
        elapsed = now - progress.value if progress.value else None
        log("alarm", "displayed", case=mode, reason=reason or "startup_timeout",
            watcher_pid=child.pid, alarm_pid=os.getpid(), elapsed=elapsed, exitcode=child.exitcode)
        passed = elapsed is not None and (
            (mode == "watcher_exit" and reason == "watcher_exited" and child.exitcode == 74)
            or (mode == "watcher_stall" and reason == "watcher_stalled" and child.is_alive()))
        log("result", "passed" if passed else "failed", case=mode)
        print(mode, reason, elapsed, passed, flush=True)
        sleep(0.6)
        return passed
    finally:
        if child.is_alive():
            child.terminate()
        child.join(2)
        if child.is_alive():
            raise RuntimeError("watcher_cleanup_failed")


def motion_samples(path):
    """从旧日志读取已释放的一次移动，缺少后续帧时不推断已停稳。"""
    import json

    released = None
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if row["event"] == "input_release" and row["result"] == "os_inserted":
                released = row
            if row["event"] != "motion" or row["result"] != "measured":
                continue
            if (row["released"] is not True or released is None or row["direction"] not in ("A", "D")
                    or released["request_id"] != row["request_id"] or released["run_id"] != row["run_id"]):
                raise ValueError("invalid_motion_evidence")
            # 旧记录只有测量时刻，按首段最短等待时间安排回放。
            yield row["direction"], [(0, row["before"]), (0.65, row["stopped"]),
                                     (row["monotonic"] - released["released_at"], row["after"])]
            released = None


def main():
    import argparse
    import tkinter as tk

    parser = argparse.ArgumentParser()
    parser.add_argument("--motion-log", type=Path, help="旧移动验收 JSONL，仅回放截图")
    args = parser.parse_args()
    rid = uuid4().hex
    log = Journal(Path("runs") / rid, run_id=rid, mode="pause")
    print(log.directory, flush=True)
    root = tk.Tk()
    root.title("饥荒 · 只读暂停保护演练")
    root.geometry("420x180+100+100")
    label = tk.Label(root, bg="#204060", fg="white", text="受控模拟场景")
    label.pack(fill="both", expand=True)
    root.update()
    api = WinWindows()
    backend = MSSCapture()
    try:
        target = api.identity(api.root(root.winfo_id(), 2))
        if args.motion_log:
            samples = list(motion_samples(args.motion_log))
            if not samples:
                raise ValueError("missing_motion_evidence")
            for direction, frames in samples:
                if not rehearse("motion_" + direction, log, root, label, api, backend, target,
                                replay=(direction, frames, log)):
                    return 1
            return 0
        for mode in ("watcher_stall", "watcher_exit"):
            if not rehearse_watcher(mode, log, root, label):
                return 1
        for mode in ("stall", "exit", "ignored", "deadline"):
            if not rehearse(mode, log, root, label, api, backend, target):
                return 1
        return 0
    finally:
        backend.close()
        root.destroy()


def measure(mode, log, root, label, api, backend, target, controller):
    try:
        capture = Capture(Binding(api, target), backend.grab)
        limit = monotonic() + 5
        while monotonic() < limit:
            root.update()
            if controller.beat.value == -1 and capture.sample():
                break
            sleep(0.025)
        else:
            raise RuntimeError("preflight_timeout")
        log("start", "ready", case=mode, watcher_pid=os.getpid(), requester_pid=controller.process.pid,
            hwnd=target.hwnd)
        class Session:
            release_confirmed = False
            snapshot = capture.latest.snapshot
            locked = False
            attempts = 0

            def lock(self, reason):
                self.locked = controller.revoke()
                # 自有窗口只有内部显示事件，没有持键。实机需独立回执。
                self.release_confirmed = self.locked and not target.is_game
                log("permission", "revoked" if self.locked else "cleanup_pending",
                    case=mode, reason=reason, exitcode=controller.process.exitcode)

            def stopped(self):
                return False

            def sample(self):
                root.update()
                return capture.sample()

            def classify(self, frame):
                rect = frame.snapshot.geometry.desktop_rect
                offset = (rect.width * 20 + 20) * 3
                color = frame.rgb[offset:offset+3]
                log("frame", "sampled", frame_id=frame.id, rgb=list(color), width=rect.width)
                return {b"\x20\x40\x60": "running", b"\x30\x70\x50": "paused"}.get(color, "unknown")

            def request_pause(self, frame):
                if not self.locked or self.attempts or capture.binding.inspect() != self.snapshot:
                    raise WindowUnavailable("invalid_pause_request")
                self.attempts += 1
                if mode != "ignored":
                    label.configure(bg="#307050", text="已暂停 · 模拟画面")
                return True

        session = Session()
        # 等待 Windows 显示动画结束后再进行首帧核对。
        sleep(0.4)
        start = monotonic()
        result = protect(session, controller)
        elapsed = monotonic() - start
        controller.close()
        expected = {"exit": "requester_exited", "deadline": "deadline"}.get(mode, "heartbeat_timeout")
        expected_codes = (73,) if mode == "exit" else (0,)
        if mode.startswith("motion_"):
            expected = "requester_exited"
            # 成功和停稳证据不足都应终止本轮，保护结果与移动结果分开记录。
            expected_codes = (0, 75)
        passed = (result.reason == expected and session.locked and result.attempts == session.attempts == 1
                  and controller.process.exitcode in expected_codes
                  and (result.outcome, result.confirmations) == (
                      ("unconfirmed", 0) if mode == "ignored" else ("confirmed", 2)))
        if result.outcome not in ("already_paused", "confirmed"):
            label.configure(text="暂停尚未确认 · 输入已锁定 · 请人工检查", bg="#9b2226")
            root.update()
            log("alarm", "displayed", case=mode, text=label.cget("text"))
            sleep(0.6)
        log("result", "passed" if passed else "failed", case=mode, elapsed=elapsed,
            exitcode=controller.process.exitcode, locked=session.locked, **asdict(result))
        print(mode, result, elapsed, flush=True)
        return passed
    except Exception as error:
        log("session", "failed", case=mode, reason=str(error))
        raise


if __name__ == "__main__":
    raise SystemExit(main())
