"""独立受控窗口暂停演练。内部事件只改变自有窗口内容。"""

from dataclasses import asdict
from pathlib import Path
import os
from time import monotonic, sleep
from uuid import uuid4

from .capture import Capture, MSSCapture
from .diagnostics import Journal
from .pause_watch import DecisionFixture, protect
from .windows import Binding, WinWindows, WindowUnavailable


def rehearse(mode, log, root, label, api, backend, target):
    controller = DecisionFixture(mode)
    label.configure(bg="#204060", text="受控模拟场景")
    root.update()
    try:
        if not target or target.pid != os.getpid() or target.is_game or api.identity(target.hwnd) != target:
            raise RuntimeError("unexpected_target")
        return measure(mode, log, root, label, api, backend, target, controller)
    finally:
        controller.close()


def main():
    import tkinter as tk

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
            snapshot = capture.latest.snapshot
            locked = False
            attempts = 0

            def lock(self, reason):
                self.locked = True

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
        passed = (result.reason == expected and session.locked and result.attempts == session.attempts == 1
                  and controller.process.exitcode == (73 if mode == "exit" else 0)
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
