"""显式启动的受控输入演练。仅允许以本进程创建的窗口为目标。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from time import monotonic
from uuid import uuid4

from .capture import Capture, MSSCapture
from .control import Approval, Request
from .diagnostics import Journal, write_input_report
from .windows import Binding, WinWindows
from .worker import InputTest


def main(argv=None):
    parser = argparse.ArgumentParser(description="经过单独授权后在专用窗口演练一次输入")
    parser.add_argument("--click", action="store_true", help="测试点击。默认测试 A 键短按。")
    args = parser.parse_args(argv)
    description = "客户区 (120, 90) 单击" if args.click else "A 键短按"
    print(f"仅在本进程的演练窗口进行一次 {description}。请先取得单独的实际键鼠测试授权。")
    if input("确认已获得本次授权并同意启用时输入 ENABLE：").strip() != "ENABLE":
        return 1
    return run_rehearsal(args.click)


def run_rehearsal(click: bool) -> int:
    import tkinter as tk

    run_id = uuid4().hex
    journal = Journal(Path("runs") / run_id, run_id=run_id, mode="input-test")
    root = tk.Tk()
    root.title("饥荒智能体输入演练")
    root.geometry("480x240+100+100")
    origin = tk.Canvas(root, background="#203a49", highlightthickness=0, borderwidth=0)
    origin.pack(fill="both", expand=True)
    origin.create_text(240, 40, fill="white", text="请保持该窗口在前台。急停 Ctrl+Alt+F10")
    origin.create_oval(116, 86, 125, 95, fill="#f4ab47", outline="")
    backend = worker = None
    request = None
    sent = False
    received_down = received_up = False
    result = 1
    click_error = None
    finished = False
    deadline = monotonic() + 12

    def received(event, phase: str):
        nonlocal received_down, received_up, click_error
        if request is None:
            return
        now = monotonic()
        if click:
            click_error = max(abs(event.x - 120), abs(event.y - 90))
        elif event.keysym.lower() != "a":
            return
        if phase == "down":
            received_down = True
        else:
            received_up = True
        journal("target_input", "received", phase=phase, request_id=request.id,
                receive_latency_ms=(now - request.created) * 1000, click_pixel_error=click_error)

    def close():
        nonlocal finished
        finished = True
        root.quit()

    root.bind("<ButtonPress-1>" if click else "<KeyPress>", lambda event: received(event, "down"))
    root.bind("<ButtonRelease-1>" if click else "<KeyRelease>", lambda event: received(event, "up"))
    root.protocol("WM_DELETE_WINDOW", close)
    root.update()
    origin.focus_set()
    try:
        windows = WinWindows()
        hwnd = windows.root(root.winfo_id(), 2)
        identity = windows.identity(hwnd)
        if identity is None or identity.pid != os.getpid():
            raise RuntimeError("演练窗口身份无法确认")
        action, key, point = ("click", None, (120, 90)) if click else ("tap", ord("A"), None)
        approval = Approval(action, deadline, key=key, point=point)
        backend = MSSCapture()
        capture = Capture(Binding(windows, identity), backend.grab)
        worker = InputTest(identity, approval, journal, rehearsal=True)
        ready = False
        finish_by = None

        def tick():
            nonlocal request, ready, sent, finish_by, result
            try:
                for state, detail in worker.responses():
                    if state == "ready":
                        ready = True
                    elif state == "sent":
                        sent = True
                        finish_by = monotonic() + 0.25
                    else:
                        journal("rehearsal", "failed", reason=state, detail=detail)
                        close()
                        return
                now = monotonic()
                if sent and received_down and received_up:
                    result = 0 if click_error is None or click_error <= 1 else 1
                    close()
                    return
                if now >= deadline or (finish_by is not None and now >= finish_by):
                    close()
                    return
                if ready and request is None:
                    frame = capture.sample()
                    if frame and (click or root.focus_get() == origin):
                        started = monotonic()
                        request = Request(uuid4().hex, action, frame, started + 0.25, key=key,
                                          x=point[0] if point else None, y=point[1] if point else None,
                                          created=started)
                        worker.update(frame, request)
                if not finished:
                    root.after(50, tick)
            except (OSError, EOFError, RuntimeError) as error:
                journal("rehearsal", "failed", reason=str(error))
                close()

        root.after(1500, tick)
        root.mainloop()
        journal("rehearsal", "passed" if result == 0 else "failed",
                received_down=received_down, received_up=received_up, click_pixel_error=click_error)
    finally:
        if worker is not None:
            worker.close()
            if worker.worker.exitcode is not None:
                write_input_report(journal)
        if backend is not None:
            backend.close()
        root.destroy()
    print(f"演练记录 · {journal.directory.resolve()}")
    return result


if __name__ == "__main__":
    sys.exit(main())
