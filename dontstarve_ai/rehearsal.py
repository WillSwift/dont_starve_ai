"""显式启动的受控输入演练。仅允许以本进程创建的窗口为目标。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from importlib.util import find_spec
from pathlib import Path
from time import monotonic
from uuid import uuid4

from .capture import Capture, MSSCapture
from .control import Approval, Request
from .diagnostics import Journal, write_input_report
from .windows import Binding, WinWindows
from .worker import MAX_SAMPLES, InputTest, input_tag


def observer_ready(windows, identity, side, handles, queue, receipts):
    return bool(
        side and side.pid == identity.pid == os.getpid() and side.thread == identity.thread
        and side.hwnd != identity.hwnd and windows.identity(side.hwnd) == side
        and windows.visible(side.hwnd) and not windows.iconic(side.hwnd)
        and not queue.error and not receipts.error
        and handles <= queue.probed and handles <= receipts.probed
    )


def receipt_name(layer, tagged, phase, on_side):
    if on_side:
        return "bystander_input" if tagged else "bystander_input_diagnostic"
    if layer == "window" and tagged and phase != "ime_down":
        return "target_input"
    return "target_input_diagnostic"


def check_receipts(click, events, side_handles, released):
    from .receipt import rehearsal_passed

    if any(handle in side_handles and tagged for _, _, handle, _, tagged in events):
        return "bystander_received_input"
    target = [event for _, layer, _, event, tagged in events if layer == "window" and tagged]
    if any(event.phase == "ime_down" for event in target):
        return "ime_processed_key"
    if not rehearsal_passed(click, target):
        return "target_receipt_mismatch"
    if not released:
        return "release_not_confirmed"
    return "target_receipt_check"


def main(argv=None):
    parser = argparse.ArgumentParser(description="经过单独授权后在专用窗口演练输入")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--click", action="store_true", help="测试点击。默认测试 A 键短按。")
    mode.add_argument("--diagnose", action="store_true", help="只读检查焦点、映射和消息监听")
    mode.add_argument("--fault", choices=("focus", "resize", "heartbeat", "exit", "hotkey",
                                          "cleanup-key", "cleanup-mouse"))
    parser.add_argument("--samples", type=int, default=1, choices=range(1, MAX_SAMPLES + 1),
                        help="同一动作样本数，默认 1。多次演练须单独授权。")
    args = parser.parse_args(argv)
    if find_spec(f"{__package__}.receipt") is None:
        print("演练不可用 · 缺少 Windows 窗口消息回执模块", file=sys.stderr)
        return 1
    if args.fault:
        if args.samples != 1:
            parser.error("故障场景使用固定次数")
        if args.fault.startswith("cleanup-"):
            token = f"ENABLE {args.fault} 10"
            if input(f"仅限已授权的十次异常清理，确认请输入 {token}：").strip() != token:
                return 1
        return run_rehearsal(args.fault == "cleanup-mouse", fault=args.fault)
    if args.diagnose:
        if args.samples != 1:
            parser.error("只读诊断不接受批量输入")
        return run_rehearsal(False, diagnose=True)
    description = "客户区 (120, 90) 单击" if args.click else "A 键短按"
    print(f"仅在本进程的演练窗口进行 {args.samples} 次 {description}。请先取得单独的实际键鼠测试授权。")
    token = "ENABLE" if args.samples == 1 else f"ENABLE {args.samples}"
    if input(f"确认已获得本次授权并同意启用时输入 {token}：").strip() != token:
        return 1
    return run_rehearsal(args.click, samples=args.samples)


def run_rehearsal(click: bool, *, diagnose=False, samples=1, fault=None) -> int:
    try:
        from .receipt import QueueReceipts, RehearsalIme, WindowReceipts
        if fault:
            from .faults import run_fault
    except ImportError as error:
        print(f"演练不可用 · {error}", file=sys.stderr)
        return 1
    import tkinter as tk
    from .win_input import preflight

    run_id = uuid4().hex
    journal = Journal(Path("runs") / run_id, run_id=run_id, mode="fault" if fault else "input-test")
    root = tk.Tk()
    root.withdraw()
    side = tk.Toplevel(root)
    side.title("饥荒智能体旁路监测")
    side.geometry("260x130+640+100")
    side_canvas = tk.Canvas(side, background="#313238", highlightthickness=0)
    side_canvas.pack(fill="both", expand=True)
    side_canvas.create_text(130, 62, fill="white", text="旁路监测 · 请勿操作此窗口")
    root.title("饥荒智能体输入演练")
    root.geometry("480x240+100+100")
    origin = tk.Canvas(root, background="#203a49", highlightthickness=0, borderwidth=0)
    origin.pack(fill="both", expand=True)
    hint = "只读诊断 · 正在检查焦点" if diagnose else "请保持该窗口在前台。急停 Ctrl+Alt+F10"
    if fault:
        hint = f"故障演练 {fault} · Ctrl+Alt+F10"
    origin.create_text(240, 40, fill="white", text=hint)
    origin.create_oval(116, 86, 125, 95, fill="#f4ab47", outline="")
    backend = worker = receipts = queue = ime = None
    request = None
    sent = False
    received = []
    written = 0
    result = 1
    finished = False
    deadline = monotonic() + (12 if samples == 1 else 30)
    verified = None
    completed = 0
    status_text = origin.create_text(240, 160, fill="white", text="")

    def record(layer, hwnd, receipt, tagged):
        received.append((monotonic(), layer, hwnd, receipt, tagged))

    def tagged_window_events():
        return [event for _, layer, handle, event, tagged in received
                if layer == "window" and tagged and handle in monitored_handles]

    def flush_receipts():
        nonlocal written
        for timestamp, layer, hwnd, event, tagged in received[written:]:
            click_error = (
                max(abs(event.x - 120), abs(event.y - 90)) if click else None
            )
            name = receipt_name(layer, tagged, event.phase, hwnd in side_handles)
            journal(name, "received", layer=layer, tag_matches=tagged, phase=event.phase, request_id=request.id,
                    ime_original_is_a=event.ime_original_is_a,
                    receive_latency_ms=(timestamp - request.created) * 1000, message=event.message,
                    client_x=event.x if tagged else None, client_y=event.y if tagged else None,
                    hwnd=hwnd, scan_code=event.scan_code, click_pixel_error=click_error)
        written = len(received)

    def close():
        nonlocal finished
        finished = True
        root.quit()

    root.protocol("WM_DELETE_WINDOW", close)
    side.protocol("WM_DELETE_WINDOW", close)
    root.update_idletasks()
    root.deiconify()
    root.update()
    origin.focus_set()
    try:
        windows = WinWindows()
        hwnd = windows.root(root.winfo_id(), 2)
        identity = windows.identity(hwnd)
        if identity is None or identity.pid != os.getpid():
            raise RuntimeError("演练窗口身份无法确认")
        action, key, point = ("click", None, (120, 90)) if click else ("tap", ord("A"), None)
        monitored_handles = (root.winfo_id(), origin.winfo_id(), hwnd)
        side_hwnd = windows.root(side.winfo_id(), 2)
        side_identity = windows.identity(side_hwnd)
        side_handles = {side.winfo_id(), side_canvas.winfo_id(), side_hwnd}
        if (not side_identity or side_identity.pid != identity.pid or side_identity.thread != identity.thread
                or side_handles.intersection(monitored_handles)):
            raise RuntimeError("旁路窗口身份无法确认")
        handles = side_handles.union(monitored_handles)
        if not click:
            ime = RehearsalIme(windows)
            ime.detach(monitored_handles)
            journal("rehearsal_ime", "isolated", windows=len(ime.saved),
                    previously_associated=sum(bool(item) for item in ime.saved.values()))
        receipts = WindowReceipts(windows.user, handles, click=click, accept=record)
        queue = QueueReceipts(windows.user, handles, click=click, accept=record)
        for handle in handles:
            queue.post_probe(handle)

        def ready_to_monitor():
            return observer_ready(windows, identity, side_identity, handles, queue, receipts)

        backend = MSSCapture()
        capture = Capture(Binding(windows, identity), backend.grab)
        if fault:
            return run_fault(fault, journal, root, side, origin, status_text, windows,
                             identity, side_identity, side_handles, capture, ime,
                             receipts, queue, received, ready_to_monitor)
        if diagnose:
            def check():
                nonlocal result
                report = preflight(windows, identity, key)
                report["monitored_handles"] = list(dict.fromkeys(monitored_handles))
                report["tk_canvas_focused"] = root.focus_get() == origin
                report["sender_constructed"] = False
                report["bystander_handles"] = sorted(side_handles)
                report["message_observer_ready"] = ready_to_monitor()
                report["queue_probe_received"] = handles <= queue.probed
                report["window_probe_received"] = handles <= receipts.probed
                report["ime_isolated"] = ime.isolated()
                capture.sample()
                report["capture_status"] = capture.status
                result = 0 if (
                    report["foreground"] == hwnd and report["focus"] in monitored_handles
                    and report["focus_matches_target"] and report["tk_canvas_focused"]
                    and report["sender_integrity"] == report["target_integrity"]
                    and report["sender_integrity"] is not None and report["layout_scan_code"]
                    and capture.status == "live" and not receipts.error and not queue.error
                    and report["message_observer_ready"] and report["ime_isolated"]
                ) else 1
                journal("rehearsal_diagnostic", "ready" if result == 0 else "failed", **report)
                print(json.dumps(report, ensure_ascii=False))
                close()
            root.after(1200, check)
            root.mainloop()
            print(f"只读诊断记录 · {journal.directory.resolve()}")
            return result
        approval = Approval(action, deadline, key=key, point=point)
        journal("rehearsal_session", "started", action=action, samples=samples)
        worker = InputTest(identity, approval, journal, rehearsal=True, samples=samples)
        ready = False
        finish_by = None
        last_readiness = None
        close_reason = "window_closed"

        def log_sample(passed):
            journal("rehearsal", "passed" if passed else "failed",
                    reason=close_reason, request_id=request.id if request else None,
                    sample=completed + 1, samples=samples,
                    bystander_tagged_messages=sum(handle in side_handles and tagged
                                                  for _, _, handle, _, tagged in received),
                    os_acknowledged=sent, target_phases=[event.phase for event in tagged_window_events()])

        def tick():
            nonlocal request, ready, sent, finish_by, result, last_readiness, close_reason
            nonlocal completed, verified, written
            try:
                for state, detail in worker.responses():
                    if state == "ready":
                        ready = True
                        journal("rehearsal_worker", "ready", target_hwnd=hwnd)
                    elif state == "sent":
                        if request is None or detail != request.id or sent:
                            raise RuntimeError("unexpected_worker_acknowledgement")
                        sent = True
                        finish_by = monotonic() + (1.1 if completed + 1 < samples else 0.5)
                    else:
                        close_reason = state
                        journal("rehearsal_worker", "failed", reason=state, detail=detail)
                        close()
                        return
                flush_receipts()
                if not ready_to_monitor():
                    raise RuntimeError("rehearsal_message_observer_failed")
                now = monotonic()
                if now >= deadline:
                    close_reason = "receipt_timeout" if request else "waiting_for_preflight"
                    close()
                    return
                if request is not None and completed + 1 < samples:
                    heartbeat = capture.sample()
                    if (not heartbeat or heartbeat.snapshot != request.frame.snapshot
                            or not windows.keyboard_target(identity)):
                        raise RuntimeError("sample_session_changed")
                    worker.update(heartbeat, None)
                if sent and now >= finish_by:
                    post_frame = capture.sample()
                    if (not post_frame or post_frame.snapshot != request.frame.snapshot
                            or not windows.keyboard_target(identity)):
                        raise RuntimeError("postflight_target_unavailable")
                    released = not windows.is_pressed(1 if click else key)
                    close_reason = check_receipts(click, received, side_handles, released)
                    journal("rehearsal_postflight", "checked", request_id=request.id,
                            released=released, bystander_hwnd=side_hwnd)
                    if not released:
                        print("释放后仍检测到按下状态，请人工确认已松开。", file=sys.stderr)
                    if close_reason != "target_receipt_check" or completed + 1 == samples:
                        result = int(close_reason != "target_receipt_check")
                        close()
                        return
                    log_sample(True)
                    completed += 1
                    verified = request.id
                    request = finish_by = receipts.tag = queue.tag = None
                    sent = False
                    received.clear()
                    written = 0
                    close_reason = "window_closed"
                if any(handle in side_handles and tagged for _, _, handle, _, tagged in received):
                    raise RuntimeError("bystander_received_input")
                if request is None:
                    frame = capture.sample()
                    focus = windows.keyboard_focus(identity)
                    tk_focused = root.focus_get() == origin
                    if ime is not None and not ime.isolated():
                        raise RuntimeError("rehearsal_ime_not_isolated")
                    readiness = (ready, capture.status, tk_focused, focus in monitored_handles)
                    if readiness != last_readiness:
                        journal("rehearsal_preflight", "checked", worker_ready=ready,
                                bystander_hwnd=side_hwnd, message_observer_ready=True,
                                capture_status=capture.status, tk_canvas_focused=tk_focused,
                                focus_matches_monitored_handle=focus in monitored_handles,
                                target_hwnd=hwnd, foreground=windows.foreground(), focus=focus)
                        last_readiness = readiness
                    eligible = ready and frame and tk_focused and focus in monitored_handles
                    if completed and not eligible:
                        raise RuntimeError("sample_session_changed")
                    if eligible:
                        origin.itemconfigure(status_text, text=f"第 {completed + 1} / {samples} 次")
                        started = monotonic()
                        request = Request(uuid4().hex, action, frame, started + 0.25, key=key,
                                          x=point[0] if point else None, y=point[1] if point else None,
                                          created=started)
                        receipts.tag = input_tag(request.id)
                        queue.tag = receipts.tag
                        worker.update(frame, request, verified=verified)
                if not finished:
                    root.after(50, tick)
            except (OSError, EOFError, RuntimeError, tk.TclError) as error:
                close_reason = str(error)
                close()

        def timeout():
            nonlocal close_reason
            close_reason = "receipt_timeout" if request else "waiting_for_preflight"
            close()

        root.after(max(1, int((deadline - monotonic()) * 1000)), timeout)
        root.after(1500, tick)
        root.mainloop()
        flush_receipts()
        log_sample(result == 0)
    finally:
        try:
            if worker is not None:
                worker.close()
            if backend is not None:
                backend.close()
            if queue is not None:
                queue.close()
            if receipts is not None:
                receipts.close()
        finally:
            try:
                if ime is not None:
                    restored = ime.restore()
                    journal("rehearsal_ime", "restored" if restored else "restore_failed")
                    if not restored:
                        raise RuntimeError("rehearsal_ime_restore_failed")
            finally:
                root.destroy()
        if worker is not None and worker.worker.exitcode is not None:
            write_input_report(journal)
    print(f"演练记录 · {journal.directory.resolve()}")
    return result


if __name__ == "__main__":
    sys.exit(main())
