"""把文字 sink 包成“先显示文字、再播放语音”的 SpeechSink。

生产端（SpeechStream）每产出一句就调用 prepare() 预合成；播放端调用 speak()
时通常音频已经就绪。合成失败、超时或服务不可用时退回原来的文字节奏，
不会让回复队列卡住。
"""

from __future__ import annotations

import logging
import threading
import time

from galpet.core.trace import TRACE
from galpet.interaction.speech import SpeechSink, Utterance
from galpet.voice.engine import TTSEngine
from galpet.voice.player import AudioPlayer

log = logging.getLogger(__name__)


class VoiceSink:
    def __init__(self, base: SpeechSink, engine: TTSEngine, player: AudioPlayer) -> None:
        self.base = base
        self.engine = engine
        self.player = player
        self._interrupt = threading.Event()
        self._lock = threading.Lock()
        self._prepared = 0
        self._played = 0
        self._audio_waits: list[float] = []
        self._last_audio_end: float | None = None

    # ------------------------------------------------------------- producer
    def prepare(self, utterance: Utterance) -> None:
        if self._interrupt.is_set():
            return
        # 启动阶段不排合成任务；这一轮走文字，避免旧句子在服务就绪后才占 GPU。
        if not getattr(self.engine, "server_ready", True):
            return
        self._prepared += 1
        self.engine.prepare(utterance)

    # ------------------------------------------------------------- consumer
    def speak(self, utterance: Utterance) -> bool:
        if self._interrupt.is_set():
            return False
        displayed = self._display(utterance)
        if not displayed:
            return False
        if not utterance.voice or self.engine is None:
            return self._hold(utterance, displayed)
        # 服务还在加载模型时先让文字走完这一轮，不要每句都等启动；
        # 服务就绪后的下一轮回复自然会有语音。
        if not getattr(self.engine, "server_ready", True):
            TRACE.emit("voice_fallback", text=utterance.say[:40], reason="server not ready")
            return self._hold(utterance, displayed)

        take_stream = getattr(self.engine, "take_stream", None)
        if take_stream is None or not getattr(self.engine, "streaming", True):
            return self._speak_whole(utterance, displayed)
        started = time.monotonic()
        stream = take_stream(
            utterance, timeout=self.engine.settings.wait_timeout_seconds,
            cancel=self._interrupt,
        )
        waited = time.monotonic() - started
        self._audio_waits.append(waited)
        if utterance.index == 0:
            log.info("首句语音等待 %.2fs（首块合成/GPU）", waited)
        if self._interrupt.is_set():
            if stream is not None:
                stream.close()
            return self._delivered(utterance, displayed)
        if stream is None:
            # 首块前就失败/超时：只显示文字。
            TRACE.emit("voice_fallback", text=utterance.say[:40], reason="no audio")
            return self._hold(utterance, displayed)

        utterance.audio_started_at = time.monotonic()
        gap = (utterance.audio_started_at - self._last_audio_end
               if self._last_audio_end is not None else None)
        generation_gap = (max(0.0, utterance.created_at - self._last_audio_end)
                          if self._last_audio_end is not None else None)
        try:
            played = self.player.play_stream(stream, self._interrupt)
        finally:
            consumed = stream.consumed_bytes
            stream_error = stream.error
            stream.close()
        if played:
            self._last_audio_end = time.monotonic()
        with self._lock:
            if played:
                self._played += 1
        TRACE.emit(
            "voice_play", text=utterance.say[:40], emotion=utterance.emotion,
            played=played, streaming=True, wait_seconds=round(waited, 3),
            consumed_bytes=consumed, stream_error=stream_error or None,
            gap_seconds=round(gap, 3) if gap is not None else None,
            text_gap_seconds=round(generation_gap, 3) if generation_gap is not None else None,
            first_audio=(
                round(utterance.audio_started_at - utterance.created_at, 3)
                if utterance.audio_started_at else None
            ),
        )
        if not played and not self._interrupt.is_set():
            if consumed:
                # 已经出过声，只补完这一句的文字节奏，不从开头重试整句。
                TRACE.emit("voice_stream_partial", text=utterance.say[:40],
                           error=stream_error or "playback interrupted")
                return self._delivered(utterance, displayed)
            # 一句都没播出来：文字已经显示，补一点阅读时间。
            return self._hold(utterance, displayed)
        return self._delivered(utterance, displayed)

    def _speak_whole(self, utterance: Utterance, displayed: bool) -> bool:
        """没有流式接口的引擎（或测试替身）走原来的整段等待路径。"""
        started = time.monotonic()
        wav = self.engine.take(
            utterance, timeout=self.engine.settings.wait_timeout_seconds,
            cancel=self._interrupt,
        )
        waited = time.monotonic() - started
        self._audio_waits.append(waited)
        if utterance.index == 0:
            log.info("首句语音等待 %.2fs（合成队列/GPU）", waited)
        if self._interrupt.is_set():
            return self._delivered(utterance, displayed)
        if not wav:
            # 合成失败/服务未就绪时只显示文字；记录原因，便于在调试台区分
            # “语音本来就慢”和“这一句根本没合成”。
            TRACE.emit("voice_fallback", text=utterance.say[:40], reason="no audio")
            return self._hold(utterance, displayed)

        utterance.audio_started_at = time.monotonic()
        gap = (utterance.audio_started_at - self._last_audio_end
               if self._last_audio_end is not None else None)
        generation_gap = (max(0.0, utterance.created_at - self._last_audio_end)
                          if self._last_audio_end is not None else None)
        played = self.player.play(wav, self._interrupt)
        if played:
            self._last_audio_end = time.monotonic()
        with self._lock:
            if played:
                self._played += 1
        TRACE.emit(
            "voice_play", text=utterance.say[:40], emotion=utterance.emotion,
            played=played, streaming=False, wait_seconds=round(waited, 3),
            gap_seconds=round(gap, 3) if gap is not None else None,
            text_gap_seconds=round(generation_gap, 3) if generation_gap is not None else None,
            first_audio=(
                round(utterance.audio_started_at - utterance.created_at, 3)
                if utterance.audio_started_at else None
            ),
        )
        if not played and not self._interrupt.is_set():
            # 音频设备失败时文字已经显示，补一点阅读时间。
            return self._hold(utterance, displayed)
        return self._delivered(utterance, displayed)

    # ------------------------------------------------------------ reply scope
    def begin_reply(self) -> None:
        """一次回复开始：播放器在本回复内复用同一个输出流。"""
        begin = getattr(self.player, "begin_stream_session", None)
        if begin is not None:
            try:
                begin()
            except Exception as exc:  # noqa: BLE001 - 会话钩子失败不能影响朗读
                log.debug("播放器会话开启失败：%s", exc)

    def end_reply(self) -> None:
        """一次回复结束：关闭复用的输出流，释放音频设备。"""
        end = getattr(self.player, "end_stream_session", None)
        if end is not None:
            try:
                end()
            except Exception as exc:  # noqa: BLE001
                log.debug("播放器会话关闭失败：%s", exc)

    def interrupt(self) -> None:
        if self._interrupt.is_set():
            return
        self._interrupt.set()
        self.engine.cancel()
        self.player.stop()
        self.base.interrupt()

    def stats(self) -> dict:
        waits = list(self._audio_waits)
        return {
            "prepared": self._prepared,
            "played": self._played,
            "avg_wait": round(sum(waits) / len(waits), 3) if waits else 0.0,
        }

    # ---------------------------------------------------------------- helpers
    def _display(self, utterance: Utterance) -> bool:
        display = getattr(self.base, "display", None)
        if display is not None:
            result = display(utterance)
            return result is not False
        # 自定义 sink 没有 display：退回阻塞 speak，不叠加语音。
        self.base.speak(utterance)
        return True

    def _hold(self, utterance: Utterance, displayed: bool) -> bool:
        hold = getattr(self.base, "hold", None)
        if hold is not None:
            return bool(hold(utterance))
        return bool(displayed)

    def _delivered(self, utterance: Utterance, displayed: bool) -> bool:
        return bool(getattr(utterance, "ui_displayed", displayed))


__all__ = ["VoiceSink"]
