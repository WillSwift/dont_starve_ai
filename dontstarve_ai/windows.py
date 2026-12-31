"""窗口元数据与客户区坐标。"""

from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Protocol


GAME_EXECUTABLES = frozenset({"dontstarve_steam.exe", "dontstarve.exe"})


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def encloses(self, other: Rect) -> bool:
        return (
            other.width > 0 and other.height > 0
            and self.contains(other.left, other.top)
            and self.contains(other.right - 1, other.bottom - 1)
        )

    def overlaps(self, other: Rect) -> bool:
        return (
            max(self.left, other.left) < min(self.right, other.right)
            and max(self.top, other.top) < min(self.bottom, other.bottom)
        )


@dataclass(frozen=True)
class Identity:
    hwnd: int
    pid: int
    started: int
    executable: str
    thread: int

    @property
    def is_game(self) -> bool:
        return PureWindowsPath(self.executable).name.lower() in GAME_EXECUTABLES


@dataclass(frozen=True)
class Candidate:
    identity: Identity
    title: str


@dataclass(frozen=True)
class Geometry:
    desktop_rect: Rect
    dpi: int


@dataclass(frozen=True)
class Snapshot:
    identity: Identity
    geometry: Geometry
    revision: int


class WindowUnavailable(RuntimeError):
    def __init__(self, reason: str, *, rebind: bool = False):
        super().__init__(reason)
        self.rebind = rebind


class WindowReader(Protocol):
    def identity(self, hwnd: int) -> Identity | None: ...
    def visible_geometry(self, hwnd: int) -> Geometry: ...


class Binding:
    def __init__(self, reader: WindowReader, identity: Identity):
        self.reader = reader
        self.identity = identity
        self.revision = 0
        self.geometry: Geometry | None = None
        self.invalidated = False

    def inspect(self) -> Snapshot:
        if self.invalidated or self.reader.identity(self.identity.hwnd) != self.identity:
            self.invalidated = True
            raise WindowUnavailable("window_identity_changed", rebind=True)
        try:
            geometry = self.reader.visible_geometry(self.identity.hwnd)
        except WindowUnavailable:
            self.geometry = None
            raise
        if geometry != self.geometry:
            self.revision += 1
            self.geometry = geometry
        return Snapshot(self.identity, geometry, self.revision)


def win_function(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


class MonitorInfo(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("monitor", w.RECT), ("work", w.RECT), ("flags", w.DWORD),
    ]


class GuiThreadInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("flags", w.DWORD)] + [
        (name, w.HWND) for name in ("active", "focus", "capture", "menu_owner", "move_size", "caret")
    ] + [("caret_rect", w.RECT)]


class WinWindows:
    def __init__(self):
        self.user = user = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        dwm = c.WinDLL("dwmapi", use_last_error=True)
        u = win_function
        self.dpi_context = u(user, "SetThreadDpiAwarenessContext", w.HANDLE, w.HANDLE)
        self.enum_callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self.enumerate = u(user, "EnumWindows", w.BOOL, self.enum_callback, w.LPARAM)
        self.is_window = u(user, "IsWindow", w.BOOL, w.HWND)
        self.visible = u(user, "IsWindowVisible", w.BOOL, w.HWND)
        self.iconic = u(user, "IsIconic", w.BOOL, w.HWND)
        self.foreground = u(user, "GetForegroundWindow", w.HWND)
        self.key_state = u(user, "GetAsyncKeyState", w.SHORT, c.c_int)
        self.get_window = u(user, "GetWindow", w.HWND, w.HWND, w.UINT)
        self.text = u(user, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        self.window_pid = u(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
        self.open_process = u(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self.close_handle = u(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        self.process_path = u(kernel, "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD,
                              w.LPWSTR, c.POINTER(w.DWORD))
        self.process_times = u(kernel, "GetProcessTimes", w.BOOL, w.HANDLE, *([c.POINTER(w.FILETIME)] * 4))
        self.client = u(user, "GetClientRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        self.to_screen = u(user, "ClientToScreen", w.BOOL, w.HWND, c.POINTER(w.POINT))
        self.window_rect = u(user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        self.get_dpi = u(user, "GetDpiForWindow", w.UINT, w.HWND)
        self.monitor_for = u(user, "MonitorFromRect", w.HANDLE, c.POINTER(w.RECT), w.DWORD)
        self.monitor_info = u(user, "GetMonitorInfoW", w.BOOL, w.HANDLE, c.POINTER(MonitorInfo))
        self.dwm_attr = u(dwm, "DwmGetWindowAttribute", w.LONG, w.HWND, w.DWORD, w.LPVOID, w.DWORD)
        self.window_at = u(user, "WindowFromPoint", w.HWND, w.POINT)
        self.root = u(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        self.thread_info = u(user, "GetGUIThreadInfo", w.BOOL, w.DWORD, c.POINTER(GuiThreadInfo))

    def identity(self, hwnd: int) -> Identity | None:
        if not self.is_window(hwnd):
            return None
        pid = w.DWORD()
        thread = self.window_pid(hwnd, c.byref(pid))
        handle = self.open_process(0x1000, False, pid.value) if thread else None
        if not handle:
            return None
        try:
            path = c.create_unicode_buffer(32768)
            length = w.DWORD(len(path))
            created, ended, kernel, user = (w.FILETIME() for _ in range(4))
            if not self.process_path(handle, 0, path, c.byref(length)):
                return None
            if not self.process_times(handle, c.byref(created), c.byref(ended), c.byref(kernel), c.byref(user)):
                return None
            started = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return Identity(hwnd, pid.value, started, path.value, thread)
        finally:
            self.close_handle(handle)

    def candidates(self) -> list[Candidate]:
        result = []

        @self.enum_callback
        def visit(hwnd, _):
            if self.visible(hwnd):
                identity = self.identity(hwnd)
                if identity and identity.is_game:
                    title = c.create_unicode_buffer(512)
                    self.text(hwnd, title, len(title))
                    result.append(Candidate(identity, title.value))
            return True

        if not self.enumerate(visit, 0):
            raise WindowUnavailable(f"window_enumeration_failed winerror={c.get_last_error()}")
        return result

    def visible_geometry(self, hwnd: int) -> Geometry:
        context = self.dpi_context(c.c_void_p(-4))
        if not context:
            raise WindowUnavailable("dpi_context_unavailable")
        try:
            return self._visible_geometry(hwnd)
        finally:
            self.dpi_context(context)

    def _visible_geometry(self, hwnd: int) -> Geometry:
        if not self.visible(hwnd) or self.iconic(hwnd):
            raise WindowUnavailable("window_hidden_or_minimized")
        if self.foreground() != hwnd:
            raise WindowUnavailable("not_foreground")
        if self._cloaked(hwnd) is not False:
            raise WindowUnavailable("window_cloaked_or_unknown")
        local = w.RECT()
        a, b = w.POINT(), w.POINT()
        if not self.client(hwnd, c.byref(local)):
            raise WindowUnavailable("client_rect_unavailable")
        b.x, b.y = local.right, local.bottom
        if not self.to_screen(hwnd, c.byref(a)) or not self.to_screen(hwnd, c.byref(b)):
            raise WindowUnavailable("client_mapping_failed")
        rect = Rect(a.x, a.y, b.x, b.y)
        screen_rect = w.RECT(a.x, a.y, b.x, b.y)
        monitor = self.monitor_for(c.byref(screen_rect), 0)
        info = MonitorInfo(size=c.sizeof(MonitorInfo))
        if not monitor or not self.monitor_info(monitor, c.byref(info)):
            raise WindowUnavailable("monitor_unavailable")
        bounds = Rect(info.monitor.left, info.monitor.top, info.monitor.right, info.monitor.bottom)
        if not bounds.encloses(rect):
            raise WindowUnavailable("client_outside_single_monitor")
        above = self.get_window(hwnd, 3)
        seen = set()
        while above:
            if above in seen:
                raise WindowUnavailable("occlusion_unknown")
            seen.add(above)
            if self.visible(above) and not self.iconic(above) and self._cloaked(above) is not True:
                overlay = w.RECT()
                if not self.window_rect(above, c.byref(overlay)):
                    raise WindowUnavailable("occlusion_unknown")
                if rect.overlaps(Rect(overlay.left, overlay.top, overlay.right, overlay.bottom)):
                    raise WindowUnavailable("window_occluded")
            above = self.get_window(above, 3)
        dpi = self.get_dpi(hwnd)
        if self.foreground() != hwnd:
            raise WindowUnavailable("not_foreground")
        if not dpi:
            raise WindowUnavailable("geometry_changed")
        return Geometry(rect, dpi)

    def _cloaked(self, hwnd: int) -> bool | None:
        state = w.DWORD()
        if self.dwm_attr(hwnd, 14, c.byref(state), c.sizeof(state)) != 0:
            return None
        return bool(state.value)

    def hits(self, hwnd: int, x: int, y: int) -> bool:
        context = self.dpi_context(c.c_void_p(-4))
        if not context:
            return False
        try:
            target = self.window_at(w.POINT(x, y))
            return bool(target and (target == hwnd or self.root(target, 2) == hwnd))
        finally:
            self.dpi_context(context)

    def is_pressed(self, key: int) -> bool:
        return bool(self.key_state(key) & 0x8000)

    def keyboard_target(self, identity: Identity) -> bool:
        focus = self.keyboard_focus(identity)
        return bool(focus and (focus == identity.hwnd or self.root(focus, 2) == identity.hwnd))

    def keyboard_focus(self, identity: Identity) -> int | None:
        gui = GuiThreadInfo(size=c.sizeof(GuiThreadInfo))
        return gui.focus if self.thread_info(identity.thread, c.byref(gui)) else None
