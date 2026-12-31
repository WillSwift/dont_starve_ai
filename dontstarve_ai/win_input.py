"""独立测试进程使用的 Windows 输入底层。"""

import ctypes as c
import os
from ctypes import wintypes as w

from .control import normalize_desktop
from .windows import Rect, win_function


class MouseInput(c.Structure):
    _fields_ = [("dx", w.LONG), ("dy", w.LONG), ("data", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("tag", c.c_size_t)]


class KeyInput(c.Structure):
    _fields_ = [("key", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("tag", c.c_size_t)]


class InputData(c.Union):
    _fields_ = [("mouse", MouseInput), ("key", KeyInput)]


class Input(c.Structure):
    _fields_ = [("kind", w.DWORD), ("data", InputData)]


class LastInput(c.Structure):
    _fields_ = [("size", w.UINT), ("time", w.DWORD)]


def integrity_level(windows, pid: int) -> int | None:
    security = c.WinDLL("advapi32", use_last_error=True)
    token_open = win_function(security, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
    token_info = win_function(security, "GetTokenInformation", w.BOOL, w.HANDLE, c.c_int,
                              w.LPVOID, w.DWORD, c.POINTER(w.DWORD))
    sid_count = win_function(security, "GetSidSubAuthorityCount", c.POINTER(c.c_ubyte), w.LPVOID)
    sid_part = win_function(security, "GetSidSubAuthority", c.POINTER(w.DWORD), w.LPVOID, w.DWORD)
    process = windows.open_process(0x1000, False, pid)
    token = w.HANDLE()
    if not process:
        return None
    try:
        if not token_open(process, 0x0008, c.byref(token)):
            return None
        size = w.DWORD()
        token_info(token, 25, None, 0, c.byref(size))
        if not size.value:
            return None
        data = c.create_string_buffer(size.value)
        if not token_info(token, 25, data, size.value, c.byref(size)):
            return None
        sid = c.cast(data, c.POINTER(w.LPVOID))[0]
        count = sid_count(sid)[0] if sid else 0
        return sid_part(sid, count - 1)[0] if count else None
    finally:
        if token:
            windows.close_handle(token)
        windows.close_handle(process)


def preflight(windows, identity, key: int | None) -> dict:
    report = {
        "sender_pid": os.getpid(), "target_pid": identity.pid, "target_hwnd": identity.hwnd,
        "sender_integrity": integrity_level(windows, os.getpid()),
        "target_integrity": integrity_level(windows, identity.pid),
        "foreground": windows.foreground(), "focus": windows.keyboard_focus(identity),
        "focus_matches_target": windows.keyboard_target(identity),
        "input_bytes": c.sizeof(Input),
    }
    if key is not None:
        get_layout = win_function(windows.user, "GetKeyboardLayout", w.HANDLE, w.DWORD)
        map_key = win_function(windows.user, "MapVirtualKeyExW", w.UINT, w.UINT, w.UINT, w.HANDLE)
        layout = get_layout(identity.thread)
        report.update(input_method="virtual_key", virtual_key=key, configured_scan_code=0,
                      layout_scan_code=map_key(key, 4, layout) if layout else None)
    return report


class WinInput:
    def __init__(self, windows):
        self.windows = windows
        user = windows.user
        u = win_function
        self.send = u(user, "SendInput", w.UINT, w.UINT, c.POINTER(Input), c.c_int)
        self.cursor = u(user, "GetPhysicalCursorPos", w.BOOL, c.POINTER(w.POINT))
        self.metrics = u(user, "GetSystemMetrics", c.c_int, c.c_int)
        self.last_input = u(user, "GetLastInputInfo", w.BOOL, c.POINTER(LastInput))
        self.last_pressed_at: int | None = None
        self.tag = 0
        self.calls = []

    def _last(self) -> int | None:
        state = LastInput(size=c.sizeof(LastInput))
        return state.time if self.last_input(c.byref(state)) else None

    def hits(self, hwnd, x, y) -> bool:
        return self.windows.hits(hwnd, x, y)

    def keyboard_target(self, identity) -> bool:
        return self.windows.keyboard_target(identity)

    def cursor_at(self, x, y) -> bool:
        point = w.POINT()
        return bool(self.cursor(c.byref(point)) and (point.x, point.y) == (x, y))

    def down(self, key) -> bool:
        return self.windows.is_pressed(key)

    def owns(self, kind, key) -> bool:
        # 系统报告活动变化时，从保守假设出发放弃自动释放。
        return self.last_pressed_at is not None and self._last() == self.last_pressed_at and self.down(key)

    def move(self, x, y) -> bool:
        context = self.windows.dpi_context(c.c_void_p(-4))
        if not context:
            return False
        try:
            left, top, width, height = (self.metrics(index) for index in (76, 77, 78, 79))
        finally:
            self.windows.dpi_context(context)
        nx, ny = normalize_desktop(x, y, Rect(left, top, left + width, top + height))
        return self._insert(Input(0, InputData(mouse=MouseInput(nx, ny, 0, 0xC001, 0, 0))))

    def press(self, kind, key) -> bool:
        accepted = self._button(kind, key, releasing=False)
        self.last_pressed_at = self._last() if accepted else None
        return accepted

    def release(self, kind, key) -> bool:
        accepted = self._button(kind, key, releasing=True)
        if accepted:
            self.last_pressed_at = None
        return accepted

    def _button(self, kind, key, *, releasing):
        if kind == "mouse":
            flags = 4 if releasing else 2
            return self._insert(Input(0, InputData(mouse=MouseInput(0, 0, 0, flags, 0, 0))))
        flags = 2 if releasing else 0
        if key in {0x25, 0x26, 0x27, 0x28}:
            flags |= 1
        return self._insert(Input(1, InputData(key=KeyInput(key, 0, flags, 0, 0))))

    def _insert(self, event: Input) -> bool:
        payload = event.data.key if event.kind else event.data.mouse
        payload.tag = self.tag
        c.set_last_error(0)
        count = self.send(1, c.byref(event), c.sizeof(event))
        self.calls.append({
            "kind": "key" if event.kind else "mouse", "flags": payload.flags,
            "count": count, "winerror": c.get_last_error() if count != 1 else None,
            "virtual_key": payload.key if event.kind else None,
            "scan_code": payload.scan if event.kind else None,
        })
        return count == 1
