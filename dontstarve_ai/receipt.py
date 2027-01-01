"""仅在自有演练窗口读取与本次请求关联的 Win32 消息。"""

import ctypes as c
import os
import threading
from ctypes import wintypes as w
from dataclasses import dataclass
from uuid import UUID

from .windows import win_function

VK_PROCESSKEY = 0xE5
PROBE = 0x8001
PROBE_VALUE = 0x4453


def input_tag(request_id: str) -> int:
    return (UUID(hex=request_id).int & 0x3fff_ffff) | 0x4000_0000


@dataclass(frozen=True)
class Receipt:
    phase: str
    message: int
    scan_code: int | None = None
    x: int | None = None
    y: int | None = None
    ime_original_is_a: bool | None = None


def decode_ime_down(hwnd, message, value, details, *, click, tagged, original_key=None):
    """只识别本次请求的输入法消息，不读取文本，不计入 A 键验收。"""
    if click or not tagged or message != 0x100 or value != VK_PROCESSKEY:
        return None
    # 只有在队列取出后、TranslateMessage 之前才能查询原键。
    key = original_key(hwnd) if original_key else None
    return Receipt("ime_down", message, (details >> 16) & 0xff,
                   ime_original_is_a=None if key in (None, 0, VK_PROCESSKEY) else key == 0x41)


def decode_receipt(message: int, value: int, details: int, *, click: bool) -> Receipt | None:
    if click and message in (0x201, 0x202, 0x203):
        return Receipt(
            "up" if message == 0x202 else "down", message,
            x=c.c_int16(details & 0xffff).value,
            y=c.c_int16((details >> 16) & 0xffff).value,
        )
    if not click and value == 0x41 and message in (0x100, 0x101, 0x104, 0x105):
        return Receipt(
            "up" if message in (0x101, 0x105) else "down",
            message, scan_code=(details >> 16) & 0xff,
        )
    return None


def rehearsal_passed(click: bool, events: list[Receipt]) -> bool:
    if [event.phase for event in events] != ["down", "up"]:
        return False
    if not click:
        return [event.message for event in events] == [0x100, 0x101]
    if [event.message for event in events] != [0x201, 0x202]:
        return False
    return all(abs(event.x - 120) <= 1 and abs(event.y - 90) <= 1 for event in events)


class RehearsalIme:
    """仅临时解除自有演练窗口的输入法关联，不修改系统输入法或布局。"""

    def __init__(self, windows):
        imm = c.WinDLL("imm32", use_last_error=True)
        self.associate = win_function(imm, "ImmAssociateContext", w.HANDLE, w.HWND, w.HANDLE)
        self.get = win_function(imm, "ImmGetContext", w.HANDLE, w.HWND)
        self.release = win_function(imm, "ImmReleaseContext", w.BOOL, w.HWND, w.HANDLE)
        self.window_pid = windows.window_pid
        self.saved = {}

    def _own_window(self, hwnd):
        pid = w.DWORD()
        thread = self.window_pid(hwnd, c.byref(pid))
        return thread == threading.get_native_id() and pid.value == os.getpid()

    def _context(self, hwnd):
        context = self.get(hwnd)
        if context and not self.release(hwnd, context):
            raise OSError("rehearsal_ime_release_failed")
        return context

    def detach(self, handles):
        for hwnd in dict.fromkeys(handles):
            if not self._own_window(hwnd):
                raise RuntimeError("rehearsal_ime_window_mismatch")
            self.saved[hwnd] = self.associate(hwnd, None)
        if not self.isolated():
            raise RuntimeError("rehearsal_ime_not_isolated")

    def isolated(self):
        return bool(self.saved) and all(
            self._own_window(hwnd) and not self._context(hwnd) for hwnd in self.saved
        )

    def restore(self):
        restored = True
        for hwnd, context in reversed(self.saved.items()):
            if not self._own_window(hwnd):
                restored = False
                continue
            self.associate(hwnd, context)
            if self._context(hwnd) != context:
                restored = False
        self.saved.clear()
        return restored


class WindowReceipts:
    def __init__(self, user, target_handles, *, click, accept):
        comctl = c.WinDLL("comctl32", use_last_error=True)
        pointer = c.c_size_t
        result = c.c_ssize_t
        callback_type = c.WINFUNCTYPE(result, w.HWND, w.UINT, w.WPARAM, w.LPARAM, pointer, pointer)
        self.add = win_function(comctl, "SetWindowSubclass", w.BOOL, w.HWND, callback_type, pointer, pointer)
        self.remove = win_function(comctl, "RemoveWindowSubclass", w.BOOL, w.HWND, callback_type, pointer)
        default = win_function(comctl, "DefSubclassProc", result, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        extra = win_function(user, "GetMessageExtraInfo", c.c_ssize_t)
        self.handles = []
        self.probed = set()
        self.tag: int | None = None
        self.error: Exception | None = None

        @callback_type
        def receive(hwnd, message, value, details, subclass_id, data):
            try:
                if message == PROBE and value == PROBE_VALUE:
                    self.probed.add(hwnd)
                elif self.tag is not None:
                    event = decode_receipt(message, value, details, click=click)
                    tagged = extra() == self.tag
                    if event is None:
                        event = decode_ime_down(hwnd, message, value, details, click=click, tagged=tagged)
                    if event is not None:
                        accept("window", hwnd, event, tagged)
            except Exception as error:
                self.error = error
            return default(hwnd, message, value, details)

        self.callback = receive
        for handle in dict.fromkeys(target_handles):
            if not handle or not self.add(handle, self.callback, 1, 0):
                self.close()
                raise OSError("rehearsal_message_observer_unavailable")
            self.handles.append(handle)

    def close(self):
        for handle in self.handles:
            self.remove(handle, self.callback, 1)
        self.handles.clear()


class QueueReceipts:
    """只观察本进程当前 GUI 线程取出的消息，不修改消息。"""

    def __init__(self, user, target_handles, *, click, accept):
        kernel = c.WinDLL("kernel32", use_last_error=True)
        thread = win_function(kernel, "GetCurrentThreadId", w.DWORD)()
        result = c.c_ssize_t
        callback_type = c.WINFUNCTYPE(result, c.c_int, w.WPARAM, w.LPARAM)
        install = win_function(user, "SetWindowsHookExW", w.HANDLE, c.c_int, callback_type, w.HMODULE, w.DWORD)
        self.unhook = win_function(user, "UnhookWindowsHookEx", w.BOOL, w.HANDLE)
        call_next = win_function(user, "CallNextHookEx", result, w.HANDLE, c.c_int, w.WPARAM, w.LPARAM)
        extra = win_function(user, "GetMessageExtraInfo", c.c_ssize_t)
        self.post = win_function(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.tag: int | None = None
        self.error: Exception | None = None
        self.probed = set()
        handles = frozenset(target_handles)
        original_key = win_function(c.WinDLL("imm32", use_last_error=True),
                                    "ImmGetVirtualKey", w.UINT, w.HWND)

        @callback_type
        def receive(code, removed, params):
            try:
                if code == 0 and removed == 1:
                    message = c.cast(params, c.POINTER(w.MSG)).contents
                    if message.hWnd in handles:
                        if message.message == PROBE and message.wParam == PROBE_VALUE:
                            self.probed.add(message.hWnd)
                        elif self.tag is not None:
                            event = decode_receipt(message.message, message.wParam, message.lParam, click=click)
                            tagged = extra() == self.tag
                            if event is None:
                                event = decode_ime_down(
                                    message.hWnd, message.message, message.wParam, message.lParam,
                                    click=click, tagged=tagged, original_key=original_key,
                                )
                            if event is not None:
                                accept("queue", message.hWnd, event, tagged)
            except Exception as error:
                self.error = error
            return call_next(None, code, removed, params)

        self.callback = receive
        self.handle = install(3, self.callback, None, thread)
        if not self.handle:
            raise OSError("rehearsal_queue_observer_unavailable")

    def post_probe(self, hwnd):
        if not self.post(hwnd, PROBE, PROBE_VALUE, 0):
            raise OSError("rehearsal_queue_probe_failed")

    def close(self):
        if self.handle:
            self.unhook(self.handle)
            self.handle = None
