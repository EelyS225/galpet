"""一句语音的流式音频块：合成线程写入，播放线程边到边读。

合成线程只负责按块 push 原始 PCM；播放线程用 read() 逐块取走。
取消时 close() 会让合成线程丢弃剩余块，避免已经打断的句子继续占显存和队列。
"""

from __future__ import annotations

import queue
import threading
import time

_END = object()


class AudioStream:
    def __init__(self, uid: str = "") -> None:
        self.uid = uid
        self.sample_rate = 0
        self.channels = 1
        self.sample_width = 2
        self.error = ""
        self.on_close = None
        self._chunks: queue.Queue = queue.Queue()
        self._closed = threading.Event()
        self._ended = threading.Event()
        self._first = threading.Event()
        self._lock = threading.Lock()
        self._started_at = time.monotonic()
        self._first_at: float | None = None
        self.pushed_bytes = 0
        self.consumed_bytes = 0

    def configure(self, sample_rate: int, channels: int, sample_width: int) -> None:
        if sample_rate <= 0 or channels <= 0 or sample_width <= 0:
            raise ValueError("invalid audio parameters")
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.sample_width = int(sample_width)

    @property
    def frame_bytes(self) -> int:
        return self.channels * self.sample_width

    @property
    def first_chunk_seconds(self) -> float | None:
        return None if self._first_at is None else self._first_at - self._started_at

    @property
    def ended(self) -> bool:
        return self._ended.is_set()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def push(self, pcm: bytes) -> None:
        if not pcm or self._closed.is_set() or self._ended.is_set():
            return
        with self._lock:
            if self._first_at is None:
                self._first_at = time.monotonic()
            self.pushed_bytes += len(pcm)
            self._chunks.put(pcm)
        self._first.set()

    def finish(self, error: str = "") -> None:
        if error and not self.error:
            self.error = error
        if self._ended.is_set() or self._closed.is_set():
            return
        self._ended.set()
        self._first.set()
        self._chunks.put(_END)

    def wait_first(self, timeout: float | None = None,
                   cancel: threading.Event | None = None) -> bool:
        """等到首块；首块前就失败/取消/超时返回 False。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._first.wait(0.05):
            if self._closed.is_set():
                return False
            if cancel is not None and cancel.is_set():
                return False
            if deadline is not None and time.monotonic() >= deadline:
                return False
        return (
            self._first_at is not None
            and not self._closed.is_set()
            and not (cancel is not None and cancel.is_set())
        )

    def read(self, timeout: float | None = None,
             cancel: threading.Event | None = None) -> bytes | None:
        """返回下一块 PCM；结束、取消或短暂无数据返回 None。"""
        wait = 0.05 if timeout is None else max(0.0, min(0.05, timeout))
        try:
            item = self._chunks.get(timeout=wait)
        except queue.Empty:
            return None
        if item is _END or self._closed.is_set():
            return None
        if cancel is not None and cancel.is_set():
            return None
        with self._lock:
            self.consumed_bytes += len(item)
        return item

    def close(self, error: str = "") -> None:
        """播放端释放；之后合成线程 push 的块会被丢弃。"""
        if self._closed.is_set():
            return
        if error and not self.error:
            self.error = error
        self._closed.set()
        self._chunks.put(_END)
        callback = self.on_close
        if callback is not None:
            try:
                callback()
            except Exception:  # noqa: BLE001 - 释放失败不能影响打断/播放收尾
                pass


__all__ = ["AudioStream"]
