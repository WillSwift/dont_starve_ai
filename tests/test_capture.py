import json
import struct
from functools import partial

import pytest

from dontstarve_ai import __main__ as cli, diagnostics
from dontstarve_ai.__main__ import main, select_window
from dontstarve_ai.diagnostics import Benchmark
from dontstarve_ai.capture import Capture
from dontstarve_ai.windows import Binding, Candidate, Geometry, Identity, Rect, WindowUnavailable


class Desktop:
    def __init__(self):
        self.game = Identity(0x42, 12, 100, r"C:\Steam\dontstarve_steam.exe", 4)
        self.geometry = Geometry(Rect(-20, 14, -17, 16), 120)
        self.error = None

    def candidates(self):
        return [Candidate(self.game, "饥荒")]

    def identity(self, hwnd):
        return self.game

    def visible_geometry(self, hwnd):
        if self.error:
            raise WindowUnavailable(self.error)
        return self.geometry


@pytest.fixture
def desktop():
    return Desktop()


def test_default_lists_without_live_capture(desktop, capsys):
    assert main([], windows_factory=lambda: desktop) == 0
    assert "饥荒" in capsys.readouterr().out


def test_unknown_window_rejected_despite_title(desktop):
    with pytest.raises(WindowUnavailable):
        select_window(desktop, 1)


def test_geometry_revision_and_rebind(desktop):
    binding = Binding(desktop, desktop.game)
    first = binding.inspect()
    desktop.geometry = Geometry(Rect(30, 40, 50, 70), 144)
    later = binding.inspect()
    assert later.revision == first.revision + 1
    assert later.geometry.dpi == 144
    desktop.game = Identity(desktop.game.hwnd, 12, 101, desktop.game.executable, 4)
    with pytest.raises(WindowUnavailable) as changed:
        binding.inspect()
    assert changed.value.rebind
    desktop.game = first.identity
    with pytest.raises(WindowUnavailable):
        binding.inspect()


@pytest.mark.parametrize("reason", ["not_foreground", "window_occluded", "window_hidden_or_minimized"])
def test_visibility_failure_clears_frame(desktop, reason):
    capture = Capture(Binding(desktop, desktop.game), lambda rect: bytes(18))
    assert capture.sample()
    desktop.error = reason
    assert capture.sample() is None
    assert capture.latest is None and capture.status == reason


def test_geometry_change_during_grab_discards_frame(desktop):
    def changing(rect):
        desktop.geometry = Geometry(Rect(-19, 14, -16, 16), 120)
        return bytes(18)

    capture = Capture(Binding(desktop, desktop.game), changing)
    assert capture.sample() is None
    assert capture.status == "capture_geometry_changed"


def test_capture_backend_failure_is_visible(desktop):
    def broken(rect):
        raise OSError("capture backend failure")

    capture = Capture(Binding(desktop, desktop.game), broken)
    assert capture.sample() is None
    assert capture.status == "capture_failed"


def test_png_has_correct_size_no_overwrite_and_invalid_rejected(desktop, tmp_path):
    capture = Capture(Binding(desktop, desktop.game), lambda rect: bytes(18), lambda: 0.0)
    capture.sample()
    first = capture.save(tmp_path)
    second = capture.save(tmp_path)
    assert first != second and first.exists() and second.exists()
    assert struct.unpack(">II", first.read_bytes()[16:24]) == (3, 2)
    with pytest.raises(OSError):
        capture.save(first)
    desktop.error = "not_foreground"
    with pytest.raises(WindowUnavailable):
        capture.save(tmp_path)
    assert not list(tmp_path.glob("*.tmp"))


def test_png_expires(desktop, tmp_path):
    times = iter([1.0, 1.1, 1.6])
    capture = Capture(Binding(desktop, desktop.game), lambda rect: bytes(18), lambda: next(times))
    capture.sample()
    with pytest.raises(WindowUnavailable, match="no_current_frame"):
        capture.save(tmp_path)


@pytest.mark.parametrize("failure", ["stale", "not_foreground", "window_occluded"])
def test_png_rechecks_freshness_and_window_after_encoding(desktop, tmp_path, monkeypatch, failure):
    from mss import tools

    now = [0.0]
    capture = Capture(Binding(desktop, desktop.game), lambda rect: bytes(18), lambda: now[0])
    assert capture.sample()
    to_png = tools.to_png

    def delayed_encoding(*args, **kwargs):
        result = to_png(*args, **kwargs)
        if failure == "stale":
            now[0] = 0.501
        else:
            desktop.error = failure
        return result

    monkeypatch.setattr(tools, "to_png", delayed_encoding)
    with pytest.raises(WindowUnavailable):
        capture.save(tmp_path)
    assert capture.latest is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("batch,expected", [(False, 0), (True, 2)])
def test_observe_batches_only_with_explicit_limit_and_valid_window(tmp_path, monkeypatch, desktop, batch, expected):
    now = [0.0]

    def clock():
        return now[0]

    def sleep(seconds):
        now[0] += seconds
        if 0.9 < now[0] < 1.75:
            desktop.error = "window_occluded"
        elif 1.75 <= now[0] < 2.25:
            desktop.error = "not_foreground"
        else:
            desktop.error = None

    class Grab:
        def grab(self, rect):
            assert rect == desktop.geometry.desktop_rect
            return bytes(18)

        def close(self):
            pass

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "monotonic", clock)
    monkeypatch.setattr(diagnostics, "monotonic", clock)
    monkeypatch.setattr(cli, "sleep", sleep)
    monkeypatch.setattr(cli, "MSSCapture", Grab)
    monkeypatch.setattr(cli, "Capture", partial(Capture, clock=clock))
    monkeypatch.setattr(cli, "Benchmark", partial(Benchmark, clock=clock))
    monkeypatch.setattr(cli, "WorkingSet", lambda: lambda: 100)
    argv = ["observe", "--hwnd", "0x42", "--delay", "0", "--seconds", "5", "--game-version", "test-build"]
    if batch:
        argv += ["--sample-count", "2", "--sample-session", "holdout-1", "--sample-interval", "1"]
    assert main(argv, windows_factory=lambda: desktop) == 0

    directory, = (tmp_path / "runs").iterdir()
    assert len(list(directory.rglob("*.png"))) == expected
    rows = [json.loads(line) for line in (directory / "observe.jsonl").read_text(encoding="utf-8").splitlines()]
    samples = [row for row in rows if (row["event"], row["result"]) == ("dataset", "saved")]
    assert len(samples) == expected
    if batch:
        first, second = samples
        assert first["frame_started"] < 0.9 and second["frame_started"] >= 2.25
        assert second["frame_started"] >= first["monotonic"] + 1
        assert len({row["frame_id"] for row in samples}) == 2
        assert all(row["session"] == "holdout-1" and row["frame_size"] == [3, 2] for row in samples)
        assert all(len(row["pixel_sha256"]) == 64 for row in samples)
        report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
        assert report["dataset"]["saved"] == 2


@pytest.mark.parametrize("options", [
    ["--sample-session", "holdout-1"],
    ["--sample-count", "301", "--sample-session", "holdout-1"],
    ["--sample-count", "1"],
    ["--sample-count", "1", "--sample-session", "holdout-1", "--sample-interval", "0"],
    ["--sample-count", "1", "--sample-session", "holdout-1", "--save"],
])
def test_observe_rejects_unbounded_or_ambiguous_batch_flags(options):
    with pytest.raises(SystemExit) as error:
        cli.parse_args(["observe", "--hwnd", "0x42", *options])
    assert error.value.code == 2
