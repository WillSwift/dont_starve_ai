"""命令行入口。默认只执行 Windows 窗口枚举。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from .capture import Capture, MSSCapture
from .capture_series import CaptureSeries, valid_session
from .diagnostics import Benchmark, Journal, WorkingSet, write_input_report
from .windows import Binding, WindowUnavailable, WinWindows


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="饥荒巨人国观察与受控输入工具")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("windows", help="列出可确认身份的单机版窗口")
    commands.add_parser("audio-devices", help="列出 WASAPI Loopback 端点")
    observe = commands.add_parser("observe", help="仅观察已明确选择的窗口")
    observe.add_argument("--hwnd", type=lambda value: int(value, 0), required=True)
    observe.add_argument("--audio-device", type=int)
    observe.add_argument("--preview", action="store_true")
    observe.add_argument("--vision-profile", type=Path, help="启用指定配置的只读视觉识别")
    screenshot = observe.add_mutually_exclusive_group()
    screenshot.add_argument("--save", action="store_true", help="从采集开始后保存第一个有效帧")
    screenshot.add_argument("--sample-count", type=int, help="批量保留有效截图的上限，1 至 300 张")
    observe.add_argument("--sample-interval", type=int, help="两次批量写入尝试之间的最短间隔，1 至 300 秒，默认 5 秒")
    observe.add_argument("--sample-session", help="批量采集会话标识")
    observe.add_argument("--delay", type=int, default=5, help="启动采集前的手动切换窗口时间")
    observe.add_argument("--seconds", type=int, default=60)
    observe.add_argument("--game-version", default="unknown")
    inspect = commands.add_parser("vision-inspect", help="诊断本地 PNG 并输出字段与坐标")
    inspect.add_argument("--profile", type=Path, required=True)
    inspect.add_argument("--image", type=Path, required=True)
    inspect.add_argument("--client-origin", type=int, nargs=2, metavar=("X", "Y"), help="截图内客户区左上角")
    inspect.add_argument("--overlay", action="store_true", help="在运行目录保存调试标注 PNG")
    for command in (observe, inspect):
        command.add_argument("--survival-preview", nargs=3, metavar=("CATALOG", "POLICY", "SLOTS"),
                             help="只读预览合成生存策略，指定目录文件、策略文件和完整可见格数")
    evaluate = commands.add_parser("vision-evaluate", help="使用独立标注集评估 HUD 和资源识别")
    evaluate.add_argument("--profile", type=Path, required=True)
    evaluate.add_argument("--manifest", type=Path, required=True)
    prepare = commands.add_parser("vision-prepare", help="去重并准备留出集的空白人工标注表")
    prepare.add_argument("--profile", type=Path, required=True)
    prepare.add_argument("--capture", type=Path, action="append", required=True, help="批量采集的运行目录，可重复")
    prepare.add_argument("--class", dest="categories", action="append", required=True, help="待验类别 FIELD=VALUE，可重复")
    prepare.add_argument("--sample-kind", choices=("gameplay", "synthetic"), required=True)
    prepare.add_argument("--output", type=Path, required=True, help="新数据目录")
    prepare.add_argument("--extend", type=Path, help="从已有留出目录继承人工标注")
    label = commands.add_parser("vision-label", help="读取人工填写的 labels.tsv 并生成评估清单")
    label.add_argument("--profile", type=Path, required=True)
    label.add_argument("--dataset", type=Path, required=True, help="准备步骤创建的数据目录")
    label.add_argument("--name", default="holdout.json", help="数据目录内的输出 JSON 文件名")
    replay = commands.add_parser("action-replay", help="根据视觉 JSONL 离线回放动作意图")
    replay.add_argument("--intent", type=Path, required=True)
    replay.add_argument("--trace", type=Path, required=True)
    replay.add_argument("--start-frame", help="从指定视觉帧开始寻找动作前提")
    task = commands.add_parser("task-replay", help="离线回放首件工具的资源采集与制作")
    task.add_argument("--catalog", type=Path, required=True, help="合成资源与配方目录")
    task.add_argument("--trace", type=Path, required=True, help="视觉轨迹 JSONL")
    task.add_argument("--recipe", required=True)
    task.add_argument("--slots", type=int, choices=range(1, 21), required=True, help="完整可见库存格数量")
    survival = commands.add_parser("survival-replay", help="离线回放探索、补给和三夜照明")
    survival.add_argument("--catalog", type=Path, required=True, help="合成资源与配方目录")
    survival.add_argument("--policy", type=Path, required=True, help="合成生存策略和相邻区域")
    survival.add_argument("--trace", type=Path, required=True, help="视觉轨迹 JSONL")
    survival.add_argument("--slots", type=int, choices=range(1, 21), required=True, help="完整可见库存格数量")
    base = commands.add_parser("base-replay", help="离线回放建造、到访、归返和遇险撤离")
    base.add_argument("--catalog", type=Path, required=True)
    base.add_argument("--policy", type=Path, required=True)
    base.add_argument("--trace", type=Path, required=True)
    base.add_argument("--slots", type=int, choices=range(1, 21), required=True)
    expedition = commands.add_parser("expedition-replay", help="串联基地、危险撤离与十夜合成生存")
    expedition.add_argument("--catalog", type=Path, required=True)
    expedition.add_argument("--base-policy", type=Path, required=True)
    expedition.add_argument("--survival-policy", type=Path, required=True)
    expedition.add_argument("--trace", type=Path, required=True)
    expedition.add_argument("--slots", type=int, choices=range(1, 21), required=True)
    knowledge = commands.add_parser("knowledge-check", help="只读核对游戏知识的来源、版本和依赖")
    knowledge.add_argument("--directory", type=Path, default=Path("knowledge"))
    trace = commands.add_parser("vision-trace", help="从有索引的本地 PNG 重新生成视觉回放轨迹")
    trace.add_argument("--profile", type=Path, required=True)
    trace.add_argument("--capture", type=Path, required=True, help="批量采集的单个运行目录")
    trace.add_argument("--output", type=Path, required=True, help="新建 JSONL 轨迹文件")
    season = commands.add_parser("season-audit", help="离线核对两个或更多合成世界的连续四季证据")
    season.add_argument("--manifest", type=Path, required=True)
    proof = commands.add_parser("action-proof", help="导出一个已确认离线动作的证据供独立回放")
    proof.add_argument("--report", type=Path, required=True)
    proof.add_argument("--action-id", type=int, required=True)
    proof.add_argument("--section", help="组合任务可选 base、survival 或 retreat.1 等")
    proof.add_argument("--output", type=Path, required=True, help="新的本地证明目录")
    test = commands.add_parser("input-test", help="仅供取得单独授权后的单次键鼠测试")
    test.add_argument("--hwnd", type=lambda value: int(value, 0), required=True)
    action = test.add_mutually_exclusive_group(required=True)
    action.add_argument("--click", type=int, nargs=2, metavar=("X", "Y"))
    action.add_argument("--tap", choices=("W", "A", "S", "D"))
    action.add_argument("--hold", choices=("W", "A", "S", "D"), help="单次有界方向键，须指定 --hold-ms")
    test.add_argument("--hold-ms", type=int)
    args = parser.parse_args(argv)
    if args.command == "input-test" and (
        (args.hold and (args.hold_ms is None or not 1 <= args.hold_ms <= 500))
        or (not args.hold and args.hold_ms is not None)
    ):
        test.error("持续方向键须明确指定 1 至 500 毫秒，其他动作禁止设置时长。")
    if args.command == "observe" and (
        not 0 <= args.delay <= 60 or not 1 <= args.seconds <= 3600
    ):
        parser.error("观察时长范围为 1 至 3600 秒，启动等待范围为 0 至 60 秒。")
    if args.command == "observe":
        if args.survival_preview and not args.vision_profile:
            observe.error("生存建议需要 --vision-profile。")
        if args.sample_count is None:
            if args.sample_session is not None or args.sample_interval is not None:
                observe.error("采集会话及间隔参数需要 --sample-count。")
        else:
            if not 1 <= args.sample_count <= 300:
                observe.error("批量截图上限范围为 1 至 300 张。")
            if not valid_session(args.sample_session):
                observe.error("批量采集需要 --sample-session，使用 1 至 80 个 ASCII 字母、数字、短横线或下划线，以字母或数字开头。")
            if args.sample_interval is None:
                args.sample_interval = 5
            if not 1 <= args.sample_interval <= 300:
                observe.error("批量截图间隔范围为 1 至 300 秒。")
    return args


def select_window(windows, hwnd):
    candidate = next((candidate for candidate in windows.candidates() if candidate.identity.hwnd == hwnd), None)
    if candidate is None:
        raise WindowUnavailable("找不到可由进程身份确认的单机版窗口")
    return candidate


class Preview:
    def __init__(self):
        import tkinter as tk

        self.tk = tk
        self.root = tk.Tk()
        self.root.title("饥荒画面观察")
        self.status = tk.StringVar(master=self.root, value="等待游戏前台")
        self.image = tk.Label(self.root)
        self.image.pack()
        tk.Label(self.root, textvariable=self.status).pack()
        self.running = True
        self.save_at: float | None = None
        tk.Button(self.root, text="三秒后保存截图", command=self.schedule_save).pack()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.bitmap = None
        self.root.update()

    def schedule_save(self):
        self.save_at = monotonic() + 3

    def update(self, frame, status, audio_status):
        if not self.running:
            return
        if frame is None:
            self.image.configure(image="")
            self.bitmap = None
            self.status.set(f"暂停或失败 · {status} · {audio_status}")
        else:
            rect = frame.snapshot.geometry.desktop_rect
            ppm = f"P6\n{rect.width} {rect.height}\n255\n".encode("ascii") + frame.rgb
            bitmap = self.tk.PhotoImage(master=self.root, data=ppm, format="PPM")
            divisor = max(1, (rect.width + 479) // 480, (rect.height + 269) // 270)
            self.bitmap = bitmap.subsample(divisor, divisor) if divisor > 1 else bitmap
            self.image.configure(image=self.bitmap)
            self.status.set(f"实时画面 · {rect.width}×{rect.height} · {audio_status}")
        if self.save_at is not None:
            self.status.set(f"{self.status.get()} · 已安排截图，请切回游戏")
        self.root.update()

    def close(self):
        self.running = False

    def destroy(self):
        self.root.destroy()


def _new_journal(*, mode="observe"):
    run_id = uuid4().hex
    return Journal(Path("runs") / run_id, run_id=run_id, mode=mode)


def observe(args, windows, candidate) -> int:
    from .audio import AudioMonitor

    journal = _new_journal()
    print(f"观察模式 · 输出 {journal.directory.resolve()}")
    journal("run", "started", hwnd=candidate.identity.hwnd, pid=candidate.identity.pid,
            video_backend="mss", game_version=args.game_version)
    preview = sound = backend = visual = None
    if args.vision_profile is not None:
        from .vision_runtime import LiveVision

        visual = LiveVision(args.vision_profile, journal, survival_preview=args.survival_preview)
    series = None
    if args.sample_count is not None:
        series = CaptureSeries(journal, args.sample_session, args.sample_count, args.sample_interval, clock=monotonic)
    endpoint = None
    status = "音频未选择"
    audio_failed = False
    save_first = args.save
    dropped = discontinuities = audio_blocks = silent_blocks = 0
    last_snapshot = None
    completed = False
    try:
        if args.preview:
            preview = Preview()
        print(f"请切回并完整显示游戏窗口。{args.delay} 秒后开始采集。")
        sleep(args.delay)
        if args.audio_device is not None:
            try:
                sound = AudioMonitor()
                endpoint = sound.open(args.audio_device)
                status = "音频等待数据 · 系统混音"
                journal("audio", "opened", endpoint=asdict(endpoint), source="endpoint_mix",
                        clock_method="callback_monotonic_minus_block_duration")
            except (OSError, ValueError, RuntimeError) as error:
                if sound:
                    sound.close()
                    sound = None
                audio_failed = True
                status = "音频端点不可用"
                journal("audio", "failed", reason=str(error))
        backend = MSSCapture()
        capture = Capture(Binding(windows, candidate.identity), backend.grab)
        memory = WorkingSet()
        benchmark = Benchmark()
        next_frame = next_preview = next_memory = next_audio = benchmark.start
        previous_status = None
        while monotonic() - benchmark.start < args.seconds and (preview is None or preview.running):
            now = monotonic()
            if now >= next_frame:
                frame = capture.sample()
                benchmark.frame(frame)
                next_frame = max(next_frame + 0.125, now)
                if frame is not None:
                    last_snapshot = frame.snapshot
                if capture.status != previous_status:
                    journal("capture", capture.status, frame_id=frame.id if frame else None)
                    previous_status = capture.status
                save_due = preview and preview.save_at is not None and now >= preview.save_at
                if save_due or (save_first and frame):
                    if preview:
                        preview.save_at = None
                    save_first = False
                    try:
                        saved = capture.save(journal.directory)
                    except (OSError, WindowUnavailable) as error:
                        print(f"截图未保存 · {error}", file=sys.stderr)
                        journal("screenshot", "failed", reason=str(error))
                    else:
                        journal("screenshot", "saved", frame_id=frame.id, path=str(saved))
                if series:
                    series.sample(capture, deadline=benchmark.start + args.seconds)
                if visual:
                    visual.sample(capture.latest, capture.status)
            if sound and now >= next_audio:
                next_audio = now + 0.1
                try:
                    blocks = sound.read()
                    audio_blocks += len(blocks)
                    silent_blocks += sum(block.silent for block in blocks)
                    dropped, discontinuities = sound.buffer.counters()
                    if blocks:
                        status = "音频静音 · 系统混音" if all(block.silent for block in blocks) else "音频采集中 · 系统混音"
                    else:
                        status = "音频无新数据 · 系统混音"
                except (OSError, ValueError, RuntimeError) as error:
                    audio_failed = True
                    dropped, discontinuities = sound.buffer.counters()
                    discontinuities += 1
                    journal("audio", "interrupted", reason=str(error), dropped=dropped,
                            discontinuities=discontinuities, game_attributed=False,
                            endpoint=asdict(endpoint), requires_reselection=True)
                    journal("audio", "closed" if sound.close() else "closing", reason=sound.failure)
                    sound = None
                    status = "音频中断 · 需重选端点"
            if preview and now >= next_preview:
                preview_status = f"{status} · {visual.preview_status()}" if visual else status
                preview.update(capture.latest, capture.status, preview_status)
                next_preview = now + 0.2
            if now >= next_memory:
                benchmark.working(memory())
                next_memory = now + 1
            sleep(0.01)
        completed = monotonic() - benchmark.start >= args.seconds
        if save_first:
            journal("screenshot", "failed", reason="no_current_frame")
        report = benchmark.report(
            acceptance_eligible=bool(
                completed and args.seconds >= 600 and args.preview and endpoint and not audio_failed
                and visual is None and series is None
                and last_snapshot and last_snapshot.geometry.desktop_rect.width == 1280
                and last_snapshot.geometry.desktop_rect.height == 720
                and args.game_version != "unknown" and audio_blocks
            ),
            game_version=args.game_version,
            logical_cpus=os.cpu_count(),
            window_mode="foreground_window",
            display=asdict(last_snapshot.geometry) if last_snapshot else None,
            capture_backend="mss", preview=bool(preview),
            endpoint=asdict(endpoint) if endpoint else None, audio_failed=audio_failed,
            audio_blocks=audio_blocks, silent_blocks=silent_blocks, dropped_audio=dropped,
            audio_discontinuities=discontinuities, completed=completed,
            evidence=str(journal.path),
        )
        if visual:
            report["vision"] = visual.summary()
        if series:
            report["dataset"] = series.summary()
            print(f"批量截图 · 已保存 {series.saved}/{series.limit} 张")
        (journal.directory / "report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        journal("run", "finished", completed=completed)
        return 0 if benchmark.valid else 1
    finally:
        if sound:
            sound.close()
        if backend:
            backend.close()
        if preview:
            preview.destroy()


def input_test(args, windows, candidate) -> int:
    from .control import Approval, Request
    from .worker import InputTest

    point = tuple(args.click) if args.click else None
    if point is not None and candidate.identity.is_game:
        print("游戏点击已锁定，等待核实菜单响应。", file=sys.stderr)
        return 1
    if candidate.identity.is_game:
        print("实机输入已锁定，等待验证独立暂停保护。", file=sys.stderr)
        return 1
    direction = args.hold or args.tap
    key = ord(direction) if direction else None
    action = "click" if point else "hold" if args.hold else "tap"
    hold_ms = args.hold_ms or 0
    print(f"将测试 HWND {candidate.identity.hwnd:#x} · {candidate.title}")
    print(f"仅执行一次 {action} {point or direction}，保持 {hold_ms} 毫秒，启动后最多等待 12 秒。")
    print("请先取得本次实际输入授权。全局急停 Ctrl+Alt+F10。")
    if input("已有授权且同意启用时输入 ENABLE：").strip() != "ENABLE":
        return 1
    journal = _new_journal(mode="input-test")
    approval = Approval(action, monotonic() + 12, key=key, point=point, hold_ms=hold_ms)
    backend = MSSCapture()
    try:
        worker = InputTest(candidate.identity, approval, journal, game_hold=bool(args.hold))
        try:
            target = Capture(Binding(windows, candidate.identity), backend.grab)
            print("请手动切回游戏，并在接下来的测试中保持焦点和鼠标位置稳定。")
            ready = dispatched = holding = False
            request = None
            before = None
            completed_at = None
            after = monotonic() + 3
            while monotonic() < approval.expires:
                for result, reason in worker.responses():
                    if result == "ready":
                        ready = True
                    elif result == "holding" and request and reason == request.id:
                        holding = True
                    elif result == "sent" and request and reason == request.id:
                        holding = False
                        completed_at = monotonic()
                    else:
                        journal("input_evidence", "failed", request_id=request.id if request else None,
                                reason=str(reason), worker_result=result)
                        print(f"输入测试 {result} · {reason} · {journal.directory}")
                        return 1
                if worker.worker.exitcode is not None and completed_at is None:
                    journal("input_evidence", "failed", request_id=request.id if request else None,
                            reason="worker_exit_without_ack", exitcode=worker.worker.exitcode)
                    return 1
                frame = target.sample()
                if dispatched and (frame is None or frame.snapshot != request.frame.snapshot):
                    journal("input_evidence", "failed", reason=target.status)
                    return 1
                if holding and completed_at is None and worker.worker.exitcode is None:
                    worker.update(frame, None)
                if completed_at is not None and frame.started >= completed_at + 0.5:
                    after_path = target.save(journal.directory)
                    released = not windows.is_pressed(key if key else 1)
                    journal("input_evidence", "awaiting_review" if released else "failed",
                            request_id=request.id, before=str(before), after=str(after_path),
                            released=released, frame_id=frame.id, frame_started=frame.started)
                    print(f"释放复查 {released} · 请核对前后截图 · {journal.directory}")
                    return 0 if released else 1
                if ready and not dispatched and frame and monotonic() >= after:
                    last_snapshot = frame.snapshot
                    before = target.save(journal.directory)
                    frame = target.sample()
                    if not frame or frame.snapshot != last_snapshot:
                        journal("input_evidence", "failed", reason="target_changed_after_save")
                        return 1
                    now = monotonic()
                    request = Request(uuid4().hex, action, frame, now + 0.25, key=key,
                                      x=point[0] if point else None, y=point[1] if point else None,
                                      created=now, hold_ms=hold_ms)
                    worker.update(frame, request)
                    dispatched = True
                sleep(0.05 if dispatched else 0.1)
            print("测试时限结束。")
            journal("input_evidence", "failed", reason="timeout", request_id=request.id if request else None)
            return 1
        finally:
            worker.close()
            if worker.worker.exitcode is not None:
                write_input_report(journal)
    finally:
        backend.close()


def main(argv=None, *, windows_factory=WinWindows) -> int:
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    args = parse_args(argv)
    try:
        if args.command == "action-proof":
            from .action_proof import proof_cli

            return proof_cli(args.report, args.output, action_id=args.action_id, section=args.section)
        if args.command == "season-audit":
            from .season_audit import audit_cli

            return audit_cli(args.manifest)
        if args.command == "vision-trace":
            from .vision_trace import trace_cli

            return trace_cli(args.profile, args.capture, args.output)
        if args.command == "knowledge-check":
            from .knowledge_audit import audit_cli

            return audit_cli(args.directory)
        if args.command == "expedition-replay":
            from .expedition_replay import expedition_cli

            return expedition_cli(args.catalog, args.base_policy, args.survival_policy, args.trace, slot_count=args.slots)
        if args.command == "base-replay":
            from .base_replay import base_cli

            return base_cli(args.catalog, args.policy, args.trace, slot_count=args.slots)
        if args.command == "survival-replay":
            from .survival_replay import survival_cli

            return survival_cli(args.catalog, args.policy, args.trace, slot_count=args.slots)
        if args.command == "task-replay":
            from .task_replay import task_cli

            return task_cli(args.catalog, args.trace, recipe_id=args.recipe, slot_count=args.slots)
        if args.command == "action-replay":
            from .action_replay import replay_cli

            return replay_cli(args.intent, args.trace, start_frame=args.start_frame)
        if args.command == "vision-inspect":
            from .vision_runtime import inspect_png

            return inspect_png(args.profile, args.image, overlay=args.overlay,
                               survival_preview=args.survival_preview, client_origin=args.client_origin)
        if args.command in {"vision-prepare", "vision-label"}:
            from .vision_dataset import finalize, prepare

            if args.command == "vision-prepare":
                result = prepare(
                    args.profile, args.capture, args.output, args.categories, args.sample_kind, extend=args.extend,
                )
            else:
                result = finalize(args.profile, args.dataset, args.name)
            print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
            return 0
        if args.command == "vision-evaluate":
            from .vision_eval import evaluate_cli

            return evaluate_cli(args.profile, args.manifest)
        if args.command == "audio-devices":
            from .audio import Loopback

            sound = Loopback()
            try:
                print(json.dumps([asdict(item) for item in sound.endpoints()], ensure_ascii=False))
            finally:
                sound.close()
            return 0
        windows = windows_factory()
        if args.command in (None, "windows"):
            print(json.dumps([asdict(item) for item in windows.candidates()], ensure_ascii=False))
            return 0
        target = select_window(windows, args.hwnd)
        if args.command == "observe":
            return observe(args, windows, target)
        return input_test(args, windows, target)
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, EOFError, ImportError) as error:
        print(f"运行失败 · {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
