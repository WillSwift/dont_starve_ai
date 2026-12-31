import sys
from types import ModuleType

import pytest


@pytest.fixture(autouse=True)
def prohibit_live_backends(monkeypatch):
    import ctypes
    import mss
    import tkinter

    def prohibited(*args, **kwargs):
        pytest.fail("离线测试尝试创建真实后端")

    monkeypatch.setattr(ctypes, "WinDLL", prohibited, raising=False)
    try:
        import pyaudiowpatch
    except ModuleNotFoundError:
        # 非 Windows 环境没有 WASAPI wheel，同样拒绝任何真实端点初始化。
        pyaudiowpatch = ModuleType("pyaudiowpatch")
        monkeypatch.setitem(sys.modules, "pyaudiowpatch", pyaudiowpatch)
    monkeypatch.setattr(mss, "MSS", prohibited)
    monkeypatch.setattr(pyaudiowpatch, "PyAudio", prohibited, raising=False)
    monkeypatch.setattr(tkinter, "Tk", prohibited)
