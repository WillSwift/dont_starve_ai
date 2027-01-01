"""替身时钟、屏幕及目标，禁止调用真实设备。"""

from types import SimpleNamespace

import pytest

from dontstarve_ai.pause_watch import protect, reviewed_pause


class Fixture:
    release_confirmed = True
    def __init__(self, case):
        self.case = case
        self.time = 1.0
        self.requests = 0
        self.frames = 0
        self.locked = False
        self.snapshot = SimpleNamespace(identity=SimpleNamespace(is_game=case == "game"))

    def sample(self):
        self.frames += 1
        if self.case == "lost" and self.locked:
            return None
        return SimpleNamespace(id=1 if self.case == "repeat" else self.frames,
                               started=self.time - (1 if self.case == "stale" else 0),
                               snapshot=object() if self.case == "changed" else self.snapshot)

    def classify(self, frame):
        if self.case in ("unknown", "death"):
            return self.case
        if self.case == "paused" or self.requests and self.case != "ignored":
            return "paused"
        return "running"

    def request_pause(self, frame):
        assert self.locked and self.requests == 0
        self.requests += 1
        return self.case != "rejected"

    def start(self):
        pass

    def lock(self, reason):
        self.locked = True

    def stopped(self):
        return self.case == "stop" and self.time > 1.05

    def exited(self):
        return self.case == "exit"

    def timestamp(self):
        return {"deadline": self.time, "future": self.time + 1}.get(self.case, 0)

    def wait(self, interval):
        self.time += interval


@pytest.mark.parametrize("case,expected,count", [
    ("stall", "confirmed", 1), ("exit", "confirmed", 1), ("deadline", "confirmed", 1),
    ("ignored", "unconfirmed", 1), ("rejected", "request_failed", 1),
    ("game", "blocked", 0), ("paused", "already_paused", 0), ("death", "ambiguous", 0),
    ("future", "ambiguous", 0), ("unknown", "ambiguous", 0), ("repeat", "blocked", 0),
    ("lost", "blocked", 0), ("changed", "blocked", 0), ("stale", "blocked", 0),
    ("stop", "blocked", 0),
])
def test_protection_ends_locked(case, expected, count):
    fixture = Fixture(case)
    result = protect(fixture, fixture, clock=lambda: fixture.time, wait=fixture.wait)
    assert fixture.locked and fixture.requests == result.attempts == count
    assert result.outcome == expected
    if expected == "confirmed":
        assert result.confirmations == 2
    if case == "deadline":
        assert fixture.time == pytest.approx(13.25, abs=0.02)


@pytest.mark.parametrize("fault,expected", [
    ("lock", "lock_failed"), ("stop", "blocked"), ("slow", "blocked"),
    ("missing_receipt", "release_unconfirmed"),
])
def test_pause_requires_current_authorization(fault, expected):
    class Interrupted(Fixture):
        def lock(self, reason):
            self.locked = fault != "lock"
            self.release_confirmed = fault != "missing_receipt"

        def classify(self, frame):
            if self.locked and fault == "slow":
                self.time += 1
            return "running"

        def stopped(self):
            return fault == "stop" and self.locked and self.frames >= 2

    session = Interrupted("exit")
    result = protect(session, session, clock=lambda: session.time, wait=session.wait)
    assert result.outcome == expected
    assert session.requests == result.attempts == 0


def test_independent_alarm_checks_exit_and_progress():
    from types import SimpleNamespace
    from dontstarve_ai.control import HEARTBEAT_TIMEOUT
    from dontstarve_ai.pause_rehearsal import watcher_failure

    process = SimpleNamespace(exitcode=None)
    assert watcher_failure(process, 0, 10) is None
    assert watcher_failure(process, 1, 1.01) is None
    assert watcher_failure(process, 1, 1 + HEARTBEAT_TIMEOUT) == "watcher_stalled"
    process.exitcode = 74
    assert watcher_failure(process, 1, 10) == "watcher_exited"


def test_menu_needs_title_and_buttons():
    np = pytest.importorskip("numpy")
    ref = np.random.default_rng(5).integers(0, 256, (720, 1280, 3), dtype=np.uint8)
    assert reviewed_pause(ref, ref) == "paused"
    for row in (slice(275, 355), slice(380, 460)):
        picture = ref.copy()
        picture[row] = 0
        assert reviewed_pause(picture, ref) == "unknown"
    assert reviewed_pause(ref[:360], ref) == "unknown"
