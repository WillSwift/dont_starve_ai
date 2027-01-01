"""通过 Windows Core Audio 读取绑定播放端点的实时状态。仅在音频线程使用。"""

import ctypes as c
from contextlib import contextmanager
from uuid import UUID


def _guid(value):
    return (c.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


class PropertyKey(c.Structure):
    _fields_ = [("fmtid", c.c_ubyte * 16), ("pid", c.c_uint32)]


class PropertyValue(c.Structure):
    _fields_ = [("kind", c.c_ushort), ("reserved", c.c_ushort * 3),
                ("text", c.c_wchar_p), ("padding", c.c_void_p)]


def _call(pointer, slot, *types):
    table = c.cast(pointer, c.POINTER(c.POINTER(c.c_void_p))).contents
    return c.WINFUNCTYPE(c.HRESULT, c.c_void_p, *types)(table[slot])


def _release(pointer):
    table = c.cast(pointer, c.POINTER(c.POINTER(c.c_void_p))).contents
    c.WINFUNCTYPE(c.c_ulong, c.c_void_p)(table[2])(pointer)


@contextmanager
def _object(parent, slot, *args):
    obj = c.c_void_p()
    method = _call(parent, slot, *(kind for kind, _ in args), c.POINTER(c.c_void_p))
    method(parent, *(value for _, value in args), c.byref(obj))
    try:
        yield obj
    finally:
        _release(obj)


def _friendly_name(device, ole):
    key = PropertyKey(_guid("a45c254e-df1c-4efd-8020-67d146a850e0"), 14)
    value = PropertyValue()
    with _object(device, 4, (c.c_uint, 0)) as properties:
        read = _call(properties, 5, c.POINTER(PropertyKey), c.POINTER(PropertyValue))
        read(properties, c.byref(key), c.byref(value))
        try:
            return value.text if value.kind == 31 else None
        finally:
            ole.PropVariantClear(c.byref(value))


class PlaybackState:
    """按唯一友好名称关联一次，后续只查询该 IMMDevice 对象。"""

    def __init__(self, loopback_name):
        self.device = None
        self.ole = c.OleDLL("ole32")
        try:
            self.ole.CoInitializeEx(None, 0)
        except OSError as error:
            if error.winerror != -2147417850:  # RPC_E_CHANGED_MODE，PortAudio 已初始化 STA。
                raise
            self.ole.CoInitializeEx(None, 2)
        enumerator = c.c_void_p()
        try:
            self.ole.CoCreateInstance(
                _guid("bcde0395-e52f-467c-8e3d-c4579291692e"), None, 1,
                _guid("a95664d2-9614-4f35-a746-de8db63617e6"), c.byref(enumerator),
            )
            with _object(enumerator, 3, (c.c_int, 0), (c.c_uint, 1)) as devices:
                count = c.c_uint()
                _call(devices, 3, c.POINTER(c.c_uint))(devices, c.byref(count))
                for i in range(count.value):
                    with _object(devices, 4, (c.c_uint, i)) as device:
                        name = _friendly_name(device, self.ole)
                        if name and name == loopback_name.removesuffix(" [Loopback]"):
                            if self.device is not None:
                                raise RuntimeError("audio_device_name_ambiguous")
                            table = c.cast(device, c.POINTER(c.POINTER(c.c_void_p))).contents
                            c.WINFUNCTYPE(c.c_ulong, c.c_void_p)(table[1])(device)
                            self.device = device
            if not self.device:
                raise RuntimeError("audio_device_not_found")
        except Exception:
            self.close()
            raise
        finally:
            if enumerator:
                _release(enumerator)

    def check(self):
        state = c.c_uint()
        _call(self.device, 6, c.POINTER(c.c_uint))(self.device, c.byref(state))
        if state.value != 1:
            raise RuntimeError(f"audio_endpoint_unavailable_state_{state.value}")

    def close(self):
        if self.device:
            _release(self.device)
            self.device = None
        if self.ole:
            finish = c.WinDLL("ole32").CoUninitialize
            finish.restype = None
            finish()
            self.ole = None
