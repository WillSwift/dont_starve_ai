"""所选播放端点的 WASAPI Loopback。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from threading import Event, Lock, Thread
from time import monotonic


@dataclass(frozen=True)
class Endpoint:
    index: int
    name: str
    rate: int
    channels: int
    sample_format: str = "pcm_s16le"


@dataclass(frozen=True)
class AudioBlock:
    sequence: int
    start: float
    endpoint: Endpoint
    data: bytes
    silent: bool
    discontinuous: bool
    source: str = "endpoint_mix"
    game_attributed: bool = False


class AudioBuffer:
    def __init__(self, endpoint: Endpoint, *, seconds: float = 2.0, clock=monotonic):
        self.endpoint = endpoint
        self.clock = clock
        self.limit = int(seconds * endpoint.rate) * endpoint.channels * 2
        self.buffer: deque[AudioBlock] = deque()
        self.size = 0
        self.sequence = 0
        self.dropped = 0
        self.discontinuities = 0
        self.last_end: float | None = None
        self.lock = Lock()

    def accept(self, data: bytes, frames: int, discontinuous: bool = False) -> None:
        with self.lock:
            self.sequence += 1
            if not data or len(data) != frames * self.endpoint.channels * 2 or len(data) > self.limit:
                self.dropped += 1
                self.discontinuities += 1
                self.last_end = None
                return
            while self.size + len(data) > self.limit:
                self.size -= len(self.buffer.popleft().data)
                self.dropped += 1
                self.discontinuities += 1
                if self.buffer:
                    self.buffer[0] = replace(self.buffer[0], discontinuous=True)
                else:
                    discontinuous = True
            duration = frames / self.endpoint.rate
            estimated = self.clock() - duration
            if self.last_end is not None:
                discontinuous |= estimated - self.last_end > max(0.1, duration * 2)
                estimated = max(estimated, self.last_end)
            else:
                discontinuous |= self.sequence > 1
            if discontinuous:
                self.discontinuities += 1
            self.last_end = estimated + duration
            self.buffer.append(AudioBlock(
                self.sequence, estimated, self.endpoint, data,
                data.count(0) == len(data), discontinuous,
            ))
            self.size += len(data)

    def drain(self) -> list[AudioBlock]:
        with self.lock:
            items = list(self.buffer)
            self.buffer.clear()
            self.size = 0
            return items

    def counters(self) -> tuple[int, int]:
        with self.lock:
            return self.dropped, self.discontinuities


class Loopback:
    def __init__(self, module=None):
        if module is None:
            import pyaudiowpatch as module

        self.module = module
        self.api = module.PyAudio()
        self.stream = None
        self.buffer: AudioBuffer | None = None

    def endpoints(self) -> list[Endpoint]:
        return [
            Endpoint(int(item["index"]), item["name"], int(item["defaultSampleRate"]),
                     int(item["maxInputChannels"]))
            for item in self.api.get_loopback_device_info_generator()
            if item.get("isLoopbackDevice") and int(item["maxInputChannels"]) > 0
        ]

    def open(self, index: int) -> Endpoint:
        if self.stream is not None:
            raise RuntimeError("audio_already_open")
        endpoint = next((device for device in self.endpoints() if device.index == index), None)
        if endpoint is None:
            raise ValueError("loopback_endpoint_unavailable")
        buffer = AudioBuffer(endpoint)
        self.buffer = buffer

        def callback(data, frames, _timing, status):
            buffer.accept(data or b"", frames, bool(status))
            return None, self.module.paContinue

        self.stream = self.api.open(
            format=self.module.paInt16, channels=endpoint.channels, rate=endpoint.rate,
            input=True, input_device_index=endpoint.index, frames_per_buffer=1024,
            stream_callback=callback,
        )
        return endpoint

    def check(self):
        if self.stream is None or self.buffer is None:
            raise RuntimeError("audio_not_open")
        if not self.stream.is_active():
            raise RuntimeError("audio_device_inactive")
        endpoint = self.buffer.endpoint
        device = self.api.get_device_info_by_index(endpoint.index)
        if device.get("name") != endpoint.name or not device.get("isLoopbackDevice"):
            raise RuntimeError("audio_endpoint_changed")
        if (int(device["defaultSampleRate"]), int(device["maxInputChannels"])) != (
            endpoint.rate, endpoint.channels
        ):
            raise RuntimeError("audio_format_changed")

    def read(self) -> list[AudioBlock]:
        if self.stream is None or self.buffer is None:
            raise RuntimeError("audio_not_open")
        try:
            self.check()
        except Exception:
            self.close()
            raise
        return self.buffer.drain()

    def close(self) -> None:
        try:
            if self.stream is not None:
                stream, self.stream = self.stream, None
                stream.close()
        finally:
            if self.api is not None:
                api, self.api = self.api, None
                api.terminate()


class AudioMonitor:
    """在独立线程检查与关闭播放设备，画面循环仅读取有界缓冲。"""

    def __init__(self, factory=None, *, clock=monotonic, state_factory=None):
        if factory is None:
            from .playback_state import PlaybackState

            factory = Loopback
            state_factory = PlaybackState
        self.factory = factory
        self.state_factory = state_factory
        self.clock = clock
        self.cancel = Event()
        self.ready = Event()
        self.closed = Event()
        self.buffer = None
        self.failure = None
        self.last_check = None
        self.thread = None

    def open(self, index):
        if self.thread is not None:
            raise RuntimeError("audio_session_already_used")
        self.thread = Thread(target=self._run, args=(index,), daemon=True)
        self.thread.start()
        if not self.ready.wait(3):
            self.cancel.set()
            raise RuntimeError("audio_open_timeout")
        if self.failure:
            raise RuntimeError(self.failure)
        return self.buffer.endpoint

    def _run(self, index):
        device = None
        state = None
        try:
            device = self.factory()
            endpoint = device.open(index)
            if self.state_factory:
                state = self.state_factory(endpoint.name)
                state.check()
            self.buffer = device.buffer
            self.last_check = self.clock()
            self.ready.set()
            while not self.cancel.wait(0.05):
                if state:
                    state.check()
                device.check()
                self.last_check = self.clock()
        except Exception as error:
            self.failure = f"{type(error).__name__}: {error}"
        finally:
            self.ready.set()
            try:
                if device:
                    device.close()
            except Exception as error:
                self.failure = f"{self.failure or 'audio_close_failed'} · {error}"
            finally:
                try:
                    if state:
                        state.close()
                finally:
                    self.closed.set()

    def read(self):
        if self.last_check is None or self.cancel.is_set():
            raise RuntimeError("audio_not_open")
        if self.clock() - self.last_check >= 0.5:
            self.failure = self.failure or "audio_health_timeout"
        if self.failure:
            self.cancel.set()
            self.buffer.drain()
            raise RuntimeError(self.failure)
        return self.buffer.drain()

    def close(self):
        self.cancel.set()
        if self.thread:
            self.thread.join(0.05)
        return self.closed.is_set()
