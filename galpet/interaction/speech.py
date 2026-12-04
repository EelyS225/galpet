"""回复队列：一个线程生成，一个线程播放。

关键行为：播放器调用 speak() 阻塞时，生成器可以继续跑下一次模型调用，
所以语音还没播完，下一句已经在路上。取消时立即打断播放并丢弃未说出口的句子。
"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Iterable, Protocol, TextIO

from galpet.core.trace import TRACE

log = logging.getLogger(__name__)

_DONE = object()


@dataclass
class Utterance:
    say: str
    emotion: str = "neutral"
    motion: str = ""
    voice: bool = True
    move: str = ""
    index: int = 0
    # 语音预合成按 uid 关联同一句；文本/UI sink 不使用它。
    uid: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: float = field(default_factory=time.monotonic)
    spoken_at: float | None = None
    audio_started_at: float | None = None
    prediction: dict | None = None
    citations: list[dict] = field(default_factory=list)
    # 模型自己估计的总句数（含第一句）；0 表示没给。
    planned_total: int = 0
    note: str = ""
    final: bool = False
    ui_cancelled: bool = False
    ui_displayed: bool = False


class SpeechSink(Protocol):
    def speak(self, utterance: Utterance) -> bool | None:
        """阻塞到播放完；显式 False 表示没有交付，None 兼容现有输出器。"""

    def interrupt(self) -> None:
        """打断当前播放；实现必须让正在阻塞的 speak() 尽快返回。"""


class ConsoleSink:
    """控制台输出。display() 只显示，speak() 显示并占用一句的播放时间。"""

    def __init__(self, label: str, stream: TextIO | None = None) -> None:
        self.label = label
        self.stream = stream or sys.stdout

    def display(self, utterance: Utterance) -> None:
        utterance.ui_displayed = True
        print(f"（{self.label}）里奈：{utterance.say}  [{utterance.emotion}]",
              file=self.stream, flush=True)

    def speak(self, utterance: Utterance) -> None:
        self.display(utterance)

    def hold(self, utterance: Utterance) -> bool:
        return True

    def interrupt(self) -> None:
        return None


class SpeechStream:
    """一次回复的生成/播放生命周期。

    生产者是 InteractionDirector 提供的可迭代对象；消费者在独立线程里顺序播放。
    """

    def __init__(self, sink: SpeechSink, *, name: str = "speech") -> None:
        self.sink = sink
        self.name = name
        self.anchor_seq = 0
        self.anchor_event_id = 0
        self.tool_name = ""
        self.turn_id = ""
        self.game_id = ""
        self.moves: list[str] = []
        self.citations: list[dict] = []
        self.branch_id = ""
        self.trigger_kind = ""
        self.started_at = time.monotonic()
        self._queue: queue.Queue = queue.Queue()
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._delivered: list[Utterance] = []
        self._producer_done = threading.Event()
        self._consumer_done = threading.Event()
        self._producer: threading.Thread | None = None
        self._consumer = threading.Thread(target=self._consume, name=f"{name}-speech",
                                          daemon=True)
        self.error: BaseException | None = None
        self._first_latency: float | None = None

    # ------------------------------------------------------------- lifecycle
    def start(self, producer: Iterable[Utterance]) -> "SpeechStream":
        self._producer = threading.Thread(
            target=self._run_producer, args=(producer,), name=f"{self.name}-llm", daemon=True,
        )
        self._consumer.start()
        self._producer.start()
        return self

    def _run_producer(self, producer: Iterable[Utterance]) -> None:
        prepare = getattr(self.sink, "prepare", None)
        try:
            for utterance in producer:
                if self._cancel.is_set():
                    break
                # 先登记预合成，再入队：否则播放线程可能在 prepare 之前就取走这一句。
                # 生成线程每产出一句就交给 TTS；播放线程还在念上一句时，
                # 这一句的音频已经在后台生成。prepare 必须是非阻塞的。
                if prepare is not None:
                    try:
                        prepare(utterance)
                    except Exception as exc:  # noqa: BLE001 - 语音准备失败不影响文字
                        log.debug("语音预合成提交失败：%s", exc)
                self._queue.put(utterance)
        except BaseException as exc:  # noqa: BLE001 - 后台线程必须把错误带回主流程
            self.error = exc
            log.warning("回复生成失败：%s", exc)
        finally:
            self._producer_done.set()
            self._queue.put(_DONE)

    def _consume(self) -> None:
        # 一次回复一个播放会话：VoiceSink 借此让整段回复复用同一个输出流。
        begin_reply = getattr(self.sink, "begin_reply", None)
        end_reply = getattr(self.sink, "end_reply", None)
        if begin_reply is not None:
            try:
                begin_reply()
            except Exception as exc:  # noqa: BLE001 - 钩子失败不能拖垮播放
                log.debug("回复开始钩子失败：%s", exc)
        try:
            while True:
                item = self._queue.get()
                if item is _DONE:
                    break
                if self._cancel.is_set():
                    continue
                utterance: Utterance = item
                utterance.spoken_at = time.monotonic()
                if self._first_latency is None:
                    self._first_latency = utterance.spoken_at - self.started_at
                    log.info("第一句开口耗时 %.2fs", self._first_latency)
                try:
                    delivered = self.sink.speak(utterance)
                except Exception as exc:  # noqa: BLE001 - 播放失败不能卡死队列
                    self.error = self.error or exc
                    log.warning("语音播放失败，继续下一句：%s", exc)
                    continue
                if delivered is False:
                    continue
                with self._lock:
                    self._delivered.append(utterance)
        finally:
            if end_reply is not None:
                try:
                    end_reply()
                except Exception as exc:  # noqa: BLE001 - 收尾失败也要标记播放结束
                    log.debug("回复结束钩子失败：%s", exc)
            self._consumer_done.set()
            TRACE.emit("stream_played", turn_id=self.turn_id, game_id=self.game_id,
                       delivered=[u.say for u in self.delivered],
                       first_latency=self._first_latency,
                       error=str(self.error or ""))

    def cancel(self) -> None:
        """新问题打断旧回复：停止生成、打断播放、丢弃还没说出口的句子。"""
        if self._cancel.is_set():
            return
        self._cancel.set()
        TRACE.emit("stream_cancel", turn_id=self.turn_id, game_id=self.game_id,
                   delivered=[u.say for u in self.delivered])
        try:
            self.sink.interrupt()
        except Exception as exc:  # noqa: BLE001
            log.debug("打断播放失败：%s", exc)
        self._drain_queue()
        self._queue.put(_DONE)

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        for event in (self._producer_done, self._consumer_done):
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not event.wait(remaining):
                return False
        return True

    @property
    def playback_done(self) -> bool:
        return self._consumer_done.is_set()

    def wait_playback(self, timeout: float = 0.5) -> bool:
        return self._consumer_done.wait(timeout)

    # ---------------------------------------------------------------- output
    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    @property
    def done(self) -> bool:
        return self._producer_done.is_set() and self._consumer_done.is_set()

    @property
    def delivered(self) -> list[Utterance]:
        with self._lock:
            return list(self._delivered)

    @property
    def first_latency(self) -> float | None:
        return self._first_latency

    def drain(self) -> list[Utterance]:
        """取走已经说出口的句子，供主循环写回记忆且不重复处理。"""
        with self._lock:
            items, self._delivered = self._delivered, []
        return items

    def _drain_queue(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return
