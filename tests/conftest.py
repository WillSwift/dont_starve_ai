import pytest


@pytest.fixture(autouse=True)
def prohibit_live_backends(monkeypatch):
    import ctypes
    import mss
    import pyaudiowpatch
    import tkinter

    def prohibited(*args, **kwargs):
        pytest.fail("离线测试尝试创建真实后端")

    monkeypatch.setattr(ctypes, "WinDLL", prohibited)
    monkeypatch.setattr(mss, "MSS", prohibited)
    monkeypatch.setattr(pyaudiowpatch, "PyAudio", prohibited)
    monkeypatch.setattr(tkinter, "Tk", prohibited)
