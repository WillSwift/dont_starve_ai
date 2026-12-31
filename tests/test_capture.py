import struct

import pytest

from dontstarve_ai.__main__ import main, select_window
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
