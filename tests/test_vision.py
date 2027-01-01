import csv
import json
import subprocess
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from dontstarve_ai import __main__ as cli, diagnostics, vision_runtime
from dontstarve_ai.capture import Capture, Frame
from dontstarve_ai.capture_series import CaptureSeries
from dontstarve_ai.diagnostics import Benchmark, Journal
from dontstarve_ai.vision import VisionProfile, read_png
from dontstarve_ai.vision_eval import evaluate
from dontstarve_ai.vision_dataset import finalize, prepare
from dontstarve_ai.visual_state import Observation, StateTracker, VisualFrame
from dontstarve_ai.windows import Candidate, Geometry, Identity, Rect, Snapshot, WindowUnavailable


def write_png(path, rgb):
    ok, content = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
    assert ok
    path.write_bytes(content.tobytes())


def write_json(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


def pattern(seed):
    return np.random.default_rng(seed).integers(90, 255, (5, 6, 3), dtype=np.uint8)


def screen(number, phase="day", grass=True):
    image = np.zeros((48, 80, 3), dtype=np.uint8)
    image[-1, -1, :2] = [number // 256, number % 256]
    if phase in ("day", "dusk"):
        image[5:10, 7:13] = pattern(1 if phase == "day" else 2)
    if grass:
        image[24:29, 40:46] = pattern(3)
    return image


@pytest.fixture
def profile_path(tmp_path):
    rows = []
    for field, roi, options in (
        ("hud.phase", [0, 0, 24, 18], [("day", 1), ("dusk", 2)]),
        ("resource.grass", [25, 18, 65, 42], [("present", 3)]),
    ):
        templates = []
        for value, seed in options:
            name = f"template-{seed}.png"
            write_png(tmp_path / name, pattern(seed))
            templates.append({"value": value, "session": "calibration-1", "png": name})
        rows.append({"field": field, "roi": roi, "min_confidence": 0.98,
                     "min_margin": 0.03, "templates": templates})
    path = tmp_path / "profile.json"
    write_json(path, {"version": 1, "frame_size": [80, 48], "regions": rows})
    return path


def test_full_screenshot_as_template_source(profile_path, tmp_path):
    from dontstarve_ai.vision import pixel_digest

    rgb = screen(0)
    write_png(tmp_path / "source.png", rgb)
    config = json.loads(profile_path.read_text(encoding="utf-8"))
    template = config["regions"][1]["templates"][0]
    template.update(png="source.png", source_roi=[40, 24, 46, 29])
    write_json(profile_path, config)
    profile = VisionProfile(profile_path)
    assert pixel_digest(rgb) in profile.template_digests
    assert np.array_equal(profile.regions[1].templates[0].rgb, pattern(3))
    template["source_roi"] = [-1, 24, 5, 29]
    write_json(profile_path, config)
    with pytest.raises(ValueError, match="来源区域"):
        VisionProfile(profile_path)


def test_window_png_uses_client_coordinates_for_templates_and_inspection(profile_path, tmp_path, capsys):
    from dontstarve_ai.vision import pixel_digest

    rgb = screen(0)
    write_png(tmp_path / "window.png", np.pad(rgb, ((31, 8), (2, 8), (0, 0))))
    config = json.loads(profile_path.read_text(encoding="utf-8"))
    resource = config["regions"][1]
    resource["search"] = "gray_candidate"
    resource["templates"][0].update(png="window.png", source_origin=[2, 31], source_roi=[40, 24, 46, 29])
    write_json(profile_path, config)
    assert pixel_digest(rgb) in VisionProfile(profile_path).template_digests
    argv = ["vision-inspect", "--profile", str(profile_path), "--image", str(tmp_path / "window.png"),
            "--client-origin", "2", "31"]
    assert cli.main(argv) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["frame_size"] == [80, 48]
    grass = result["state"]["fields"]["resource.grass"]
    assert grass["value"] == "present"
    assert grass["box"] == {"left": 40, "top": 24, "right": 46, "bottom": 29}
    assert cli.main(argv[:-2] + ["-1", "31"]) == 1
    assert cli.main(argv[:-2] + ["2", "40"]) == 1
    resource["templates"][0]["source_origin"] = [2, 40]
    write_json(profile_path, config)
    with pytest.raises(ValueError, match="越界"):
        VisionProfile(profile_path)


def test_gray_candidate_checks_color_and_separates_stubble(profile_path, tmp_path):
    rgb = screen(0)
    config = json.loads(profile_path.read_text(encoding="utf-8"))
    resource = config["regions"][1]
    resource["search"] = "gray_candidate"
    red = np.full((5, 6, 3), [255, 0, 0], dtype=np.uint8)
    green = np.full_like(red, [0, 130, 0])
    red[::2, ::2] = green[::2, ::2] = 0
    write_png(tmp_path / "template-3.png", red)
    write_png(tmp_path / "stubble.png", green)
    rgb[24:29, 40:46] = green
    config["regions"].append({**resource, "field": "depleted.grass",
                              "templates": [{"value": "present", "session": "one", "png": "stubble.png"}]})
    write_json(profile_path, config)
    frame = VisionProfile(profile_path).inspect(rgb, frame_id="after", observed_at=0, source="png")
    _, grass, stubble = frame.observations
    assert grass.value is None and grass.reason == "low_confidence"
    assert stubble.value == "present"


def test_profile_matches_and_locates_only_configured_regions(profile_path):
    profile = VisionProfile(profile_path)
    rgb = screen(0)
    frame = profile.inspect(rgb, frame_id="f", observed_at=10, source="png")
    hud, grass = frame.observations
    assert (frame.frame_id, frame.observed_at, frame.source) == ("f", 10, "png")
    assert (hud.value, hud.box) == ("day", Rect(7, 5, 13, 10))
    assert (grass.value, grass.box) == ("present", Rect(40, 24, 46, 29))
    for item in frame.observations:
        assert item.confidence >= 0.99
        assert item.reason == "matched"

    rgb[24:29, 40:46] = 0
    rgb[10:15, 30:36] = pattern(3)
    absent = profile.inspect(rgb, frame_id="f2", observed_at=11, source="png")
    assert absent.observations[1].value is None
    assert absent.observations[1].reason == "low_confidence"


def test_calibrated_status_bars_and_inventory_use_independent_template_labels(tmp_path):
    rgb = np.zeros((48, 80, 3), dtype=np.uint8)
    fields = {
        "hud.day": ("1", "2"),
        "hud.health": ("100", "75"),
        "hud.hunger": ("medium", "low"),
        "hud.sanity": ("medium", "full"),
        "inventory.01": ("empty", "twigs"),
        "inventory.02": ("berries", "empty"),
    }
    rows = []
    for index, (field, (baseline, current)) in enumerate(fields.items()):
        left = index * 10
        base_rgb, current_rgb = pattern(index * 2), pattern(index * 2 + 1)
        write_png(tmp_path / f"base-{index}.png", base_rgb)
        write_png(tmp_path / f"current-{index}.png", current_rgb)
        rgb[:5, left:left + 6] = current_rgb
        rows.append({
            "field": field, "roi": [left, 0, left + 6, 5],
            "min_confidence": 0.98, "min_margin": 0.03, "templates": [
                {"value": baseline, "session": "calibration-2", "png": f"base-{index}.png"},
                {"value": current, "session": "calibration-2", "png": f"current-{index}.png"},
            ],
        })
    profile_path = tmp_path / "status-profile.json"
    write_json(profile_path, {"version": 1, "frame_size": [80, 48], "regions": rows})
    profile = VisionProfile(profile_path)
    frame = profile.inspect(rgb, frame_id="status", observed_at=0, source="png")
    tracker = StateTracker(profile.fields)
    assert tracker.ingest(frame, now=0)
    state = tracker.snapshot(0)
    assert {key: obs.value for key, obs in state.fields.items()} == {
        field: values[1] for field, values in fields.items()
    }


def test_profile_conflict_and_size_mismatch(profile_path):
    profile = VisionProfile(profile_path)
    rgb = screen(0)
    rgb[11:16, 15:21] = pattern(2)
    conflict = profile.inspect(rgb, frame_id="f", observed_at=10, source="capture").observations[0]
    assert (conflict.value, conflict.reason) == (None, "conflicting")
    assert conflict.alternative_confidence >= 0.99

    wrong_size = profile.inspect(rgb[:10], frame_id="f2", observed_at=11, source="capture")
    assert {item.reason for item in wrong_size.observations} == {"frame_size_mismatch"}
    assert all(item.value is None for item in wrong_size.observations)


@pytest.mark.parametrize("field,value,name", [
    ("hud.phase", "noon", "昼夜阶段"),
    ("resource.grass", "absent", "present"),
])
def test_profile_rejects_invalid_domain_labels(profile_path, field, value, name):
    config = json.loads(profile_path.read_text())
    next(region for region in config["regions"] if region["field"] == field)["templates"][0]["value"] = value
    write_json(profile_path, config)
    with pytest.raises(ValueError, match=name):
        VisionProfile(profile_path)


def test_states_clear_missing_conflicting_stale_and_window_loss():
    names = ("hud.phase", "resource.grass")
    tracker = StateTracker(names, max_age=0.5)
    day = Observation(names[0], "day", "matched", 1)
    dusk = Observation(names[0], "dusk", "matched", 1)
    grass = Observation(names[1], "present", "matched", 1)
    assert tracker.ingest(VisualFrame("f1", 10, "capture", (day, grass)), now=10.1)
    assert tracker.snapshot(10.5).fields[names[1]].value == "present"
    assert tracker.ingest(VisualFrame("f2", 10.4, "capture", (day, dusk)), now=10.5)
    state = tracker.snapshot(10.5)
    assert state.fields[names[0]].reason == "conflicting"
    assert state.fields[names[1]].reason == "missing"
    assert not tracker.ingest(VisualFrame("old", 10.2, "capture", (day, grass)), now=10.5)
    assert tracker.snapshot(10.901).status == "stale"
    assert not tracker.ingest(VisualFrame("late", 10.9, "capture", (day,)), now=11)

    assert tracker.ingest(VisualFrame("f3", 11, "capture", (day,)), now=11.1)
    tracker.invalidate(11.2, "capture_unavailable")
    assert not tracker.ingest(VisualFrame("old", 11.15, "capture", (day,)), now=11.3)
    assert not tracker.ingest(VisualFrame("future", 12, "capture", (day,)), now=11.3)
    assert tracker.snapshot(11.3).fields[names[0]].value is None
    assert tracker.ingest(VisualFrame("f4", 11.3, "capture", (dusk,)), now=11.4)
    assert tracker.snapshot(11.4).fields[names[0]].value == "dusk"


def manifest_for(directory, positives=50, negatives=50):
    samples = []
    for index in range(positives + negatives):
        positive = index < positives
        name = f"marked-{index}.png"
        write_png(directory / name, screen(index, "day" if positive else "dusk", positive))
        samples.append({
            "png": name, "session": "holdout-1",
            "labels": {"hud.phase": "day" if positive else "dusk", "resource.grass": "present" if positive else None},
        })
    return {
        "version": 1, "sample_kind": "synthetic", "samples": samples,
        "classes": [{"field": "hud.phase", "value": "day"}, {"field": "resource.grass", "value": "present"}],
    }


def test_evaluate_through_cli_with_full_synthetic_holdout(tmp_path, profile_path):
    manifest = tmp_path / "manifest.json"
    write_json(manifest, manifest_for(tmp_path))
    project = Path(cli.__file__).resolve().parents[1]
    command = [sys.executable, "-B", "-m", "dontstarve_ai", "vision-evaluate",
               "--profile", str(profile_path), "--manifest", str(manifest)]
    run = subprocess.run(command, cwd=project, check=True, capture_output=True, encoding="utf-8")
    report = json.loads(run.stdout)
    assert report["passed"] and not report["gameplay_acceptance_eligible"]
    assert report["sample_count"] == 100
    assert report["training_sessions"] == ["calibration-1"]
    assert report["evaluation_sessions"] == ["holdout-1"]
    for item in report["classes"]:
        assert (item["tp"], item["fp"], item["tn"], item["fn"]) == (50, 0, 50, 0)
        assert (item["precision"], item["recall"]) == (1, 1)


@pytest.mark.parametrize("failure,expected", [
    ("shared_session", "共享采集会话"),
    ("duplicate_png", "像素重复"),
    ("incorrect_label", "标签未在视觉配置"),
    ("frame_size", "尺寸与视觉配置不同"),
])
def test_evaluation_rejects_invalid_holdout(tmp_path, profile_path, failure, expected):
    content = manifest_for(tmp_path, 1, 1)
    samples = content["samples"]
    if failure == "shared_session":
        samples[0]["session"] = "calibration-1"
    elif failure == "duplicate_png":
        write_png(tmp_path / samples[1]["png"], screen(0))
    elif failure == "incorrect_label":
        samples[0]["labels"]["hud.phase"] = "noon"
    else:
        write_png(tmp_path / samples[1]["png"], screen(1)[:12])
    manifest = tmp_path / "manifest.json"
    write_json(manifest, content)
    with pytest.raises(ValueError, match=expected):
        evaluate(profile_path, manifest)


def test_metric_failure_counts_unknown_and_wrong_labels(tmp_path, profile_path, capsys):
    content = manifest_for(tmp_path, 50, 50)
    for index in range(6):
        write_png(tmp_path / f"marked-{index}.png", screen(index, None, False))
        write_png(tmp_path / f"marked-{50 + index}.png", screen(50 + index))
    manifest = tmp_path / "manifest.json"
    write_json(manifest, content)
    assert cli.main(["vision-evaluate", "--profile", str(profile_path), "--manifest", str(manifest)]) == 2
    for item in json.loads(capsys.readouterr().out)["classes"]:
        assert item["sample_count_passed"] and not item["passed"]
        assert (item["tp"], item["fp"], item["tn"], item["fn"]) == (44, 6, 44, 6)
        assert (item["precision"], item["recall"]) == (0.88, 0.88)


def test_small_holdout_and_unlabelled_fields_do_not_meet_count(tmp_path, profile_path):
    content = manifest_for(tmp_path, 1, 1)
    del content["samples"][1]["labels"]["resource.grass"]
    manifest = tmp_path / "manifest.json"
    write_json(manifest, content)
    result = evaluate(profile_path, manifest)
    assert not result["passed"]
    assert [row["negative"] for row in result["classes"]] == [1, 0]
    assert all(not row["sample_count_passed"] for row in result["classes"])


def test_png_inspect_cli_exports_overlay_and_never_opens_windows(tmp_path, profile_path, capsys, monkeypatch):
    image = tmp_path / "frame.png"
    rgb = screen(0)
    write_png(image, rgb)
    monkeypatch.chdir(tmp_path)

    def forbidden():
        pytest.fail("PNG 命令尝试初始化 Windows 窗口 API")

    result = cli.main(
        ["vision-inspect", "--profile", str(profile_path), "--image", str(image), "--overlay"],
        windows_factory=forbidden,
    )
    assert result == 0
    report = json.loads(capsys.readouterr().out)
    assert report["state"]["fields"]["hud.phase"]["value"] == "day"
    assert report["regions"] == ["hud.phase", "resource.grass"]
    assert not np.array_equal(read_png(Path(report["overlay"])), rgb)


def test_observe_cli_clears_on_focus_loss_and_replay_stops(tmp_path, profile_path, monkeypatch, capsys):
    now = [0.0]
    hwnd = 16
    identity = Identity(hwnd, 20, 1, "dontstarve_steam.exe", 30)
    snapshot_rect = Rect(-10, 10, 70, 58)
    rgb = screen(0).tobytes()

    def clock():
        return now[0]

    def sleep(seconds):
        now[0] += seconds

    class FakeWindows:
        def candidates(self):
            return [Candidate(identity, "测试窗口")]

        def identity(self, handle):
            assert handle == hwnd
            return identity

        def visible_geometry(self, handle):
            if 0.4 <= clock() < 0.7:
                raise WindowUnavailable("foreground_lost")
            return Geometry(snapshot_rect, 96)

    class FakeGrab:
        def grab(self, rect):
            assert rect == snapshot_rect
            return rgb

        def close(self):
            pass

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "monotonic", clock)
    monkeypatch.setattr(diagnostics, "monotonic", clock)
    monkeypatch.setattr(cli, "sleep", sleep)
    monkeypatch.setattr(cli, "MSSCapture", FakeGrab)
    monkeypatch.setattr(cli, "Capture", partial(Capture, clock=clock))
    monkeypatch.setattr(cli, "Benchmark", partial(Benchmark, clock=clock))
    monkeypatch.setattr(cli, "WorkingSet", lambda: lambda: 100)
    monkeypatch.setattr(vision_runtime, "LiveVision", partial(vision_runtime.LiveVision, clock=clock))
    assert cli.main(
        ["observe", "--hwnd", "0x10", "--delay", "0", "--seconds", "1", "--vision-profile", str(profile_path)],
        windows_factory=FakeWindows,
    ) == 0
    directory, = (tmp_path / "runs").iterdir()
    records = [json.loads(line) for line in (directory / "observe.jsonl").read_text().splitlines()]
    rows = [row for row in records if row["event"] == "vision" and "fields" in row]
    results = [row["result"] for row in rows]
    assert "observed" in results and "capture_unavailable" in results
    first_loss = results.index("capture_unavailable")
    assert rows[first_loss - 1]["fields"]["hud.phase"]["value"] == "day"
    assert rows[first_loss]["fields"]["hud.phase"]["value"] is None
    assert rows[first_loss + 1]["fields"]["hud.phase"]["value"] == "day"
    assert all("input" not in row["event"] for row in records)
    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    assert report["vision"]["processed_frames"] >= 2

    intent = tmp_path / "intent.json"
    write_json(intent, {
        "version": 1, "intent": "wait_for_dusk",
        "preconditions": {"hud.phase": "day"}, "expected": {"hud.phase": "dusk"},
        "timeout_seconds": 1, "max_retries": 1,
    })
    capsys.readouterr()
    assert cli.main(["action-replay", "--intent", str(intent), "--trace", str(directory / "observe.jsonl")]) == 2
    replay = json.loads(capsys.readouterr().out)
    assert replay["reason"] == "visual_state_lost"
    first_observation = next(row for row in rows if row["result"] == "observed")
    assert replay["events"][0]["frame_id"] == first_observation["frame_id"]


@pytest.mark.parametrize("reason,confidence", [
    ("low_confidence", 0.2), ("matched", float("nan")), ("matched", 1.01), ("matched", None),
])
def test_malformed_or_rejected_evidence_cannot_restore_known_value(reason, confidence):
    tracker = StateTracker(("hud.phase",))
    item = Observation("hud.phase", "day", reason, confidence)
    assert tracker.ingest(VisualFrame("frame", 2, "capture", (item,)), now=2)
    assert tracker.snapshot(2).fields["hud.phase"].value is None


def capture_frame(frame_id, started, revision=1):
    identity = Identity(16, 20, 1, "dontstarve_steam.exe", 30)
    snapshot = Snapshot(identity, Geometry(Rect(-10, 10, 70, 58), 96), revision)
    return Frame(frame_id, snapshot, started, started, screen(0).tobytes())


def test_survival_preview_from_png_and_live_frames(profile_path, tmp_path, capsys):
    scenarios = Path(__file__).resolve().parents[1] / "scenarios" / "v0.5"
    args = [str(scenarios / "catalog.json"), str(scenarios / "policy.json"), "2"]
    document = json.loads(profile_path.read_text(encoding="utf-8"))
    rgb = screen(0)
    image = tmp_path / "opening.png"
    command = ["vision-inspect", "--profile", str(profile_path), "--image", str(image),
               "--survival-preview", *args]

    def inspect():
        write_png(image, rgb)
        assert cli.main(command, windows_factory=lambda: pytest.fail("只读 PNG 打开了窗口")) == 0
        return json.loads(capsys.readouterr().out)["survival_preview"]

    assert "hud.day" in inspect()["missing"]
    fields = {"hud.day": "1", "hud.hunger": "100", "hud.health": "150", "hud.hand": "empty",
              "world.light": "lit", "inventory.01": "empty", "inventory.02": "empty",
              "craft.craft_torch": "available"}
    for index, (field, value) in enumerate(fields.items()):
        x = index * 8
        name = f"hud-{index}.png"
        rgb[42:47, x:x+6] = pattern(10 + index)
        write_png(tmp_path / name, pattern(10 + index))
        document["regions"].append({
            "field": field, "roi": [x, 42, x + 6, 47], "min_confidence": 0.98, "min_margin": 0.03,
            "templates": [{"value": value, "session": "calibration", "png": name}],
        })
    write_json(profile_path, document)
    gather = inspect()["action"]
    assert gather == {"kind": "gather", "subject": "grass",
                      "target": {"left": 40, "top": 24, "right": 46, "bottom": 29}}
    now = [2.0]
    records = []
    live = vision_runtime.LiveVision(profile_path, lambda *a, **data: records.append(data),
                                     clock=lambda: now[0], survival_preview=args)
    frame = capture_frame("a", 2.0)
    live.sample(Frame("a", frame.snapshot, 2, 2, rgb.tobytes()), "live")
    assert records[-1]["survival_preview"]["action"] == gather
    now[0] += 0.6
    assert "gather" not in live.preview_status()
    assert records[-1]["survival_preview"]["action"] is None
    now[0] = 2.7
    live.sample(Frame("b", frame.snapshot, 2.7, 2.7, rgb.tobytes()), "live")
    assert "gather" in live.preview_status()
    live.sample(None, "not_foreground")
    assert records[-1]["survival_preview"]["reason"] == "capture_unavailable"
    assert records[-1]["survival_preview"]["action"] is None

    def label(field, value):
        row = next(row for row in document["regions"] if row["field"] == field)
        row["templates"][0]["value"] = value
        write_json(profile_path, document)

    label("inventory.01", "cut_grass-2")
    assert inspect()["missing_targets"] == ["resource.sapling"]
    label("inventory.02", "twigs-2")
    assert inspect()["action"]["subject"] == "craft_torch"
    label("inventory.01", "torch-1")
    label("hud.phase", "dusk")
    assert inspect()["action"]["kind"] == "equip_light"


def test_live_vision_skips_late_frames_before_geometry_or_journal_changes(profile_path):
    now = [2.0]
    records = []
    live = vision_runtime.LiveVision(
        profile_path, lambda event, status, **data: records.append((status, data)), clock=lambda: now[0],
    )
    live.sample(capture_frame("current", 2), "live")
    now[0] = 2.3
    live.sample(capture_frame("older", 1.9, revision=2), "live")
    live.sample(capture_frame("duplicate", 2), "live")
    live.sample(capture_frame("future", 3), "live")
    assert [status for status, _ in records] == ["configured", "observed"]
    assert live.tracker.snapshot(2.3).frame_id == "current"
    assert live.last_snapshot.revision == 1
    live.sample(None, "foreground_lost")
    now[0] = 2.4
    live.sample(capture_frame("delayed", 2.25), "live")
    assert records[-1][0] == "capture_unavailable"
    live.sample(capture_frame("recovered", 2.4, revision=2), "live")
    assert records[-1][1]["frame_id"] == "recovered"
    now[0] = 2.95
    assert live.preview_status() == "视觉已识别 0/2"
    assert records[-1][0] == "stale"
    live.preview_status()
    assert sum(status == "stale" for status, _ in records) == 1


@pytest.mark.parametrize("duration,expected", [(0.31, "observed"), (0.501, "stale")])
def test_slow_match_backs_off_and_drops_expired_result(profile_path, monkeypatch, duration, expected):
    now = [4.0]
    records = []
    live = vision_runtime.LiveVision(
        profile_path, lambda event, status, **data: records.append((status, data)), clock=lambda: now[0],
    )
    original = live.profile.inspect
    calls = []

    def slow_match(*args, **kwargs):
        calls.append(kwargs["frame_id"])
        now[0] += duration
        return original(*args, **kwargs)

    monkeypatch.setattr(live.profile, "inspect", slow_match)
    live.sample(capture_frame("expired_on_arrival", 3.4), "live")
    assert calls == [] and records[-1][0] == "stale"
    now[0] = 4.1
    live.sample(capture_frame("slow", 4.1), "live")
    status, data = records[-1]
    assert status == expected
    assert data["capture_frame_id"] == "slow"
    if status == "stale":
        assert data["frame_id"] is None
        assert all(item["value"] is None for item in data["fields"].values())
    assert live.summary()["overruns"] == 1
    now[0] += 0.1
    live.sample(capture_frame("skipped", now[0]), "live")
    assert calls == ["slow"]
    now[0] += 0.2
    monkeypatch.setattr(live.profile, "inspect", original)
    live.sample(capture_frame("newest", now[0]), "live")
    assert records[-1][1]["frame_id"] == "newest"
    assert live.summary()["processed_frames"] == 2


def record_series(directory, session, images):
    now = [1.0]
    journal = Journal(directory, run_id=directory.name)
    journal("run", "started", game_version="synthetic")
    series = CaptureSeries(journal, session, len(images), 1, clock=lambda: now[0])
    for index, rgb in enumerate(images):
        started = now[0]
        frame = capture_frame(f"frame-{index}", started)
        target = Frame(frame.id, frame.snapshot, started, started, rgb.tobytes())
        capture = Capture(SimpleNamespace(inspect=lambda: target.snapshot), None,
                          clock=lambda: now[0])
        capture.latest = target
        series.sample(capture, deadline=1000)
        now[0] += 1
    assert series.saved == len(images)


def annotations(dataset, labels):
    path = dataset / "labels.tsv"
    with path.open(encoding="utf-8-sig", newline="") as source:
        header, *rows = list(csv.reader(source, delimiter="\t"))
    assert all(row[2:] == ["", ""] for row in rows)
    with path.open("w", encoding="utf-8-sig", newline="") as sink:
        writer = csv.writer(sink, delimiter="\t")
        writer.writerow(header)
        writer.writerows([*row[:2], *truth] for row, truth in zip(rows, labels, strict=True))


TARGETS = ["hud.phase=day", "resource.grass=present"]


def test_prepare_label_and_evaluate_synthetic_recorded_frames(tmp_path, profile_path, capsys):
    positive = [screen(index) for index in range(50)]
    negative = [screen(index + 50, "dusk", False) for index in range(50)]
    first, second = tmp_path / "first", tmp_path / "second"
    record_series(first, "holdout-1", positive)
    record_series(second, "holdout-2", [positive[1], *negative, screen(101)])
    dataset = tmp_path / "holdout"

    def prohibited():
        pytest.fail("离线评估准备尝试打开 Windows 窗口")

    profile = ["--profile", str(profile_path)]
    assert cli.main(
        ["vision-prepare", *profile, "--capture", str(first), "--capture", str(second),
         "--class", TARGETS[0], "--class", TARGETS[1], "--sample-kind", "synthetic",
         "--output", str(dataset)], windows_factory=prohibited,
    ) == 0
    info = json.loads(capsys.readouterr().out)
    assert (info["samples"], info["duplicate_frames"]) == (101, 1)
    assert info["sessions"] == ["holdout-1", "holdout-2"]
    draft = dataset / "draft.json"
    prepared = json.loads(draft.read_text(encoding="utf-8"))
    assert all(sample["labels"] == {} for sample in prepared["samples"])
    assert prepared["samples"][0]["capture"]["run_id"] == "first"
    assert cli.main(["vision-evaluate", *profile, "--manifest", str(draft)]) == 1
    assert "尚未标注" in capsys.readouterr().err

    annotations(dataset, [("day", "present")] * 50 + [("dusk", "-")] * 50 + [("", "")])
    assert cli.main(["vision-label", *profile, "--dataset", str(dataset)], windows_factory=prohibited) == 0
    labels = json.loads(capsys.readouterr().out)
    assert labels["labeled_frames"] == 100
    assert all(row["sample_count_passed"] for row in labels["classes"])
    final = Path(labels["manifest"])
    assert cli.main(["vision-evaluate", *profile, "--manifest", str(final)], windows_factory=prohibited) == 0
    result = json.loads(capsys.readouterr().out)
    assert {row["precision"] for row in result["classes"]} == {1.0}
    assert {row["recall"] for row in result["classes"]} == {1.0}
    assert result["sample_kind"] == "synthetic" and not result["gameplay_acceptance_eligible"]
    original = final.read_bytes()
    assert cli.main(["vision-label", *profile, "--dataset", str(dataset)], windows_factory=prohibited) == 1
    assert final.read_bytes() == original


@pytest.mark.parametrize("issue", ["training", "tampered_png", "mixed_session"])
def test_prepare_refuses_inconsistent_capture_record(tmp_path, profile_path, issue):
    run = tmp_path / "run-a"
    record_series(run, "calibration-1" if issue == "training" else "holdout-1", [screen(0)])
    dataset = tmp_path / "holdout"
    if issue == "tampered_png":
        image, = (run / "samples").glob("*.png")
        write_png(image, screen(99))
    if issue == "mixed_session":
        log = run / "observe.jsonl"
        log.write_text(log.read_text(encoding="utf-8").replace('"sequence": 1', '"sequence": 2'), encoding="utf-8")

    message = {"training": "共享采集会话", "tampered_png": "像素摘要", "mixed_session": "截图序号"}
    with pytest.raises(ValueError, match=message[issue]):
        prepare(profile_path, [run], dataset, TARGETS, "synthetic")
    assert not dataset.exists()


def test_label_sheet_distinguishes_blank_and_negative(tmp_path, profile_path):
    run, dataset = tmp_path / "run-a", tmp_path / "holdout"
    record_series(run, "holdout-1", [screen(0), screen(1)])
    prepare(profile_path, [run], dataset, TARGETS, "synthetic")
    annotations(dataset, [("day", ""), ("", "-")])
    result = finalize(profile_path, dataset, "labels-v1.json")
    manifest = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    assert [row["labels"] for row in manifest["samples"]] == [{"hud.phase": "day"}, {"resource.grass": None}]
    assert [(row["positive"], row["negative"]) for row in result["classes"]] == [(1, 0), (0, 1)]


@pytest.mark.parametrize("issue,expected", [
    ("invalid_label", "标签未在配置"), ("profile_changed", "配置不一致"),
    ("session_changed", "会话有误"), ("replaced_image", "像素摘要"),
])
def test_label_checks_sheet_profile_and_captured_pixels(tmp_path, profile_path, issue, expected):
    run, dataset = tmp_path / "run-a", tmp_path / "holdout"
    record_series(run, "holdout-1", [screen(0)])
    prepare(profile_path, [run], dataset, TARGETS, "synthetic")
    annotations(dataset, [("noon" if issue == "invalid_label" else "day", "present")])
    if issue == "profile_changed":
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        profile["regions"][0]["min_confidence"] = 0.8
        write_json(profile_path, profile)
    elif issue == "session_changed":
        table = dataset / "labels.tsv"
        table.write_text(table.read_text(encoding="utf-8-sig").replace("holdout-1", "holdout-2"), encoding="utf-8-sig")
    elif issue == "replaced_image":
        image, = (dataset / "images").glob("*.png")
        write_png(image, screen(2))
    with pytest.raises(ValueError, match=expected):
        finalize(profile_path, dataset, "holdout.json")
    assert not (dataset / "holdout.json").exists()


def _timed_capture(run, images):
    record_series(run, "review-1", images)
    path = run / "observe.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for index, row in enumerate(rows):
        row["monotonic"] = row.get("frame_published", index * 0.01) + 0.02
    return path, rows


def _write_capture_log(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.mark.parametrize("lose_capture", [False, True])
def test_recorded_png_trace_runs_through_existing_action_replay(tmp_path, capsys, profile_path, lose_capture):
    run = tmp_path / "run-a"
    path, rows = _timed_capture(run, [screen(0), screen(1, "dusk")])
    if lose_capture:
        rows.insert(3, {**rows[0], "event": "capture", "result": "window_occluded", "monotonic": 1.5})
    _write_capture_log(path, rows)
    output = tmp_path / "proof.jsonl"

    def forbidden():
        pytest.fail("重新识别已保存图像时尝试访问 Windows API")

    assert cli.main(["vision-trace", "--profile", str(profile_path), "--capture", str(run),
                     "--output", str(output)], windows_factory=forbidden) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["observed"] == 2 and summary["unavailable"] == int(lose_capture)
    trace = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    observed = [row for row in trace if row["result"] == "observed"]
    assert [row["observed_at"] for row in observed] == [1, 2]
    assert [row["frame_id"] for row in observed] == ["frame-0", "frame-1"]
    assert all(row["capture_session"] == "review-1" and row["source"] == "recorded_png" for row in observed)

    intent = tmp_path / "intent.json"
    write_json(intent, {
        "version": 1, "intent": "review_phase_change",
        "preconditions": {"hud.phase": "day"}, "expected": {"hud.phase": "dusk"},
        "timeout_seconds": 2, "max_retries": 0,
    })
    result = cli.main(["action-replay", "--intent", str(intent), "--trace", str(output)],
                      windows_factory=forbidden)
    expected = ("stopped", 2) if lose_capture else ("confirmed", 0)
    assert (json.loads(capsys.readouterr().out)["status"], result) == expected


@pytest.mark.parametrize("defect,reason", [
    ("changed_geometry", "capture_geometry_changed"),
    ("expired", "stale"),
    ("profile_mismatch", "frame_size_mismatch"),
])
def test_recorded_trace_reports_unavailable_frames(tmp_path, capsys, profile_path, defect, reason):
    run = tmp_path / "run-a"
    path, rows = _timed_capture(run, [screen(0), screen(1)])
    if defect == "changed_geometry":
        rows[-1]["geometry_revision"] += 1
    elif defect == "expired":
        rows[-1]["monotonic"] = rows[-1]["frame_started"] + 0.6
    else:
        settings = json.loads(profile_path.read_text(encoding="utf-8"))
        settings["frame_size"][0] += 1
        write_json(profile_path, settings)
    _write_capture_log(path, rows)
    output = tmp_path / "proof.jsonl"
    assert cli.main(["vision-trace", "--profile", str(profile_path), "--capture", str(run),
                     "--output", str(output)]) == 0
    results = [json.loads(line)["result"] for line in output.read_text(encoding="utf-8").splitlines()]
    assert results[-1] == reason
    assert json.loads(capsys.readouterr().out)["unavailable"] >= 1


@pytest.mark.parametrize("existing", [False, True])
def test_trace_output_is_preserved_on_error(tmp_path, capsys, profile_path, existing):
    run = tmp_path / "run-a"
    path, rows = _timed_capture(run, [screen(0)])
    _write_capture_log(path, rows)
    output = tmp_path / "proof.jsonl"
    if existing:
        output.write_text("preserve evidence\n", encoding="utf-8")
    else:
        image, = (run / "samples").glob("*.png")
        write_png(image, screen(24))
    assert cli.main(["vision-trace", "--profile", str(profile_path), "--capture", str(run),
                     "--output", str(output)]) == 1
    if existing:
        assert output.read_text(encoding="utf-8") == "preserve evidence\n"
    else:
        assert "像素摘要" in capsys.readouterr().err
        assert not output.exists()


def test_extend_preserves_utf16_manual_labels_and_deduplicates(tmp_path, profile_path, capsys):
    first, second = tmp_path / "run-a", tmp_path / "run-b"
    record_series(first, "holdout-1", [screen(0), screen(1, "dusk", False)])
    record_series(second, "holdout-2", [screen(1, "dusk", False), screen(2)])
    old, new = tmp_path / "holdout", tmp_path / "holdout-v2"
    prepare(profile_path, [first], old, TARGETS, "synthetic")
    annotations(old, [("day", "present"), ("dusk", "-")])
    table = old / "labels.tsv"
    table.write_text(table.read_text(encoding="utf-8-sig"), encoding="utf-16")
    source_table = table.read_bytes()
    old_report = finalize(profile_path, old, "holdout.json")
    assert old_report["labeled_frames"] == 2

    assert cli.main([
        "vision-prepare", "--profile", str(profile_path), "--capture", str(second),
        "--class", TARGETS[0], "--class", TARGETS[1], "--sample-kind", "synthetic",
        "--extend", str(old), "--output", str(new),
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["samples"], result["carried_labeled_frames"], result["duplicate_frames"]) == (3, 2, 1)
    with (new / "labels.tsv").open(encoding="utf-8-sig", newline="") as source:
        _, *rows = list(csv.reader(source, delimiter="\t"))
    assert [row[2:] for row in rows] == [["day", "present"], ["dusk", "-"], ["", ""]]
    assert [row[1] for row in rows] == ["holdout-1", "holdout-1", "holdout-2"]
    assert table.read_bytes() == source_table
    assert len(list((old / "images").iterdir())) == 2

    label = finalize(profile_path, new, "holdout.json")
    assert label["labeled_frames"] == 2
    assert [(row["positive"], row["negative"]) for row in label["classes"]] == [(1, 1), (1, 1)]


@pytest.mark.parametrize("issue,expected", [
    ("class", "原有评估类别"), ("kind", "样本类型"), ("png", "像素摘要"),
])
def test_extend_rechecks_frozen_protocol_and_original_images(tmp_path, profile_path, issue, expected):
    first, second = tmp_path / "first", tmp_path / "second"
    record_series(first, "holdout-1", [screen(0)])
    record_series(second, "holdout-2", [screen(1)])
    old, new = tmp_path / "old", tmp_path / "new"
    prepare(profile_path, [first], old, TARGETS, "synthetic")
    if issue == "png":
        image, = (old / "images").glob("*.png")
        write_png(image, screen(60))
    classes = ["hud.phase=dusk", TARGETS[1]] if issue == "class" else TARGETS
    kind = "gameplay" if issue == "kind" else "synthetic"
    with pytest.raises(ValueError, match=expected):
        prepare(profile_path, [second], new, classes, kind, extend=old)
    assert (old / "draft.json").exists() and not new.exists()


def test_prepare_refuses_ambiguous_capture_log_field(tmp_path, profile_path):
    run = tmp_path / "run-a"
    record_series(run, "holdout-1", [screen(0)])
    log = run / "observe.jsonl"
    original = log.read_text(encoding="utf-8")
    log.write_text(original.replace('"sequence": 1', '"sequence": 2, "sequence": 1'), encoding="utf-8")
    output = tmp_path / "holdout"
    with pytest.raises(ValueError, match="JSON 对象键重复"):
        prepare(profile_path, [run], output, TARGETS, "synthetic")
    assert not output.exists()
