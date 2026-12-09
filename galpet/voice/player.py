"""本地音频播放：优先 sounddevice（可立即打断），退回 winsound。

sounddevice 的 OutputStream 在写块之间检查取消标志，打断延迟约为一个音频块；
winsound 的 SND_MEMORY 阻塞调用在现代 Windows 上无法可靠地被另一线程 PURGE，
所以只作为没有 sounddevice 时的降级方案。
"""

from __future__ import annotations

import io
import logging
import math
import threading
import wave

log = logging.getLogger(__name__)

try:  # 可选依赖；requirements.txt 已列出
    import numpy as _np
    import sounddevice as _sd
    import soundfile as _sf
except Exception:  # noqa: BLE001 - 缺少音频库时仍要能跑文字版
    _np = None
    _sd = None
    _sf = None

try:
    import winsound as _winsound
except Exception:  # noqa: BLE001 - 非 Windows
    _winsound = None


class AudioPlayer:
    def __init__(self, volume: float = 1.0, device: str = "",
                 prebuffer_ms: float = 350.0) -> None:
        self.set_volume(volume)
        self.device = _parse_device(device)
        self.prebuffer_ms = max(0.0, float(prebuffer_ms))
        self._stop = threading.Event()
        self._play_lock = threading.Lock()
        # 一次回复内复用同一个输出流：只在回复开头预缓冲一次，句子之间
        # 不再反复开关音频设备。没有会话标记的调用保持每句收尾的旧行为。
        self._session = 0
        self._output = None
        self._output_rate = 0
        self._output_channels = 0
        self._using_sounddevice = (
            _sd is not None and _sf is not None and _np is not None
        )
        if not self._using_sounddevice:
            log.warning("sounddevice/soundfile 不可用；语音播放退回 winsound（无法即时打断）")

    def set_volume(self, volume: float) -> None:
        value = float(volume)
        if not math.isfinite(value):
            raise ValueError("volume must be finite")
        self.volume = min(2.0, max(0.0, value))

    def play(self, wav: bytes, cancel: threading.Event) -> bool:
        """阻塞到播放结束；cancel 置位时尽快停止并返回 False。"""
        if not wav:
            return False
        if cancel.is_set():
            return False
        with self._play_lock:
            self._stop.clear()
            # 整段播放另开自己的输出流；先关掉会话复用的流，避免两个设备并存。
            self._close_output()
            if self._using_sounddevice:
                try:
                    return self._play_sounddevice(wav, cancel)
                except Exception as exc:  # noqa: BLE001 - 设备占用/格式异常时降级
                    log.warning("sounddevice 播放失败，尝试 winsound：%s", exc)
            return self._play_winsound(wav, cancel)

    def play_stream(self, stream, cancel: threading.Event) -> bool:
        """持续播放同一个流：回复第一句先攒 prebuffer_ms，之后边收边写。

        同一回复内复用输出流，后续句子不再重新预缓冲/开关设备。
        返回 True 表示流正常播完；取消/设备失败返回 False。中途失败不会重试，
        调用方根据 stream.consumed_bytes 判断是否已经出过声。
        """
        if cancel.is_set():
            return False
        with self._play_lock:
            self._stop.clear()
            before = stream.consumed_bytes
            if not self._using_sounddevice:
                return self._play_stream_winsound(stream, cancel)
            try:
                played = self._play_stream_sounddevice(stream, cancel)
            except Exception as exc:  # noqa: BLE001 - 设备占用/格式异常时降级
                log.warning("sounddevice 流式播放失败，尝试 winsound：%s", exc)
                self._close_output()
                if stream.consumed_bytes != before:
                    # 已经送出的块不能重放，否则会从中间重叠。
                    return False
                return self._play_stream_winsound(stream, cancel)
            # 回复会话内保留输出流供下一句复用；单句调用或打断时立即收尾。
            if self._session <= 0 or cancel.is_set() or self._stop.is_set():
                self._close_output()
            return played

    def begin_stream_session(self) -> None:
        """一次回复开始：后续 play_stream 复用同一个输出流。

        播放器可能同时服务多个游戏的回复（播放本身仍由 _play_lock 串行），
        所以用计数而不是布尔标记；最后一个回复结束时才关设备。
        """
        with self._play_lock:
            self._session += 1

    def end_stream_session(self) -> None:
        """一次回复结束：最后一个会话收尾时关闭输出流。"""
        with self._play_lock:
            self._session = max(0, self._session - 1)
            if self._session == 0:
                self._close_output()

    def stop(self) -> None:
        """打断当前播放；可以从任意线程调用。"""
        self._stop.set()
        if _sd is not None:
            try:
                _sd.stop()
            except Exception:  # noqa: BLE001
                pass

    def _play_sounddevice(self, wav: bytes, cancel: threading.Event) -> bool:
        data, sample_rate = _sf.read(
            io.BytesIO(wav), dtype="float32", always_2d=True,
        )
        channels = max(1, int(data.shape[1]))
        stream = _sd.OutputStream(
            samplerate=int(sample_rate), channels=channels, dtype="float32",
            device=self.device, blocksize=0,
        )
        block = 1024
        with stream:
            for start in range(0, len(data), block):
                if cancel.is_set() or self._stop.is_set():
                    return False
                # 每块读取当前音量，让 UI 调整立即影响正在播放的句子。
                stream.write((data[start:start + block] * self.volume).clip(-1.0, 1.0))
        return not cancel.is_set() and not self._stop.is_set()

    def _play_stream_sounddevice(self, stream, cancel: threading.Event) -> bool:
        buffer = bytearray()
        frames_per_block = 1024
        started = False
        while True:
            if cancel.is_set() or self._stop.is_set():
                return False
            if not started:
                if stream.sample_rate <= 0:
                    if stream.ended:
                        return False
                    chunk = stream.read(timeout=0.03, cancel=cancel)
                    if chunk:
                        buffer.extend(chunk)
                    continue
                if self._output_matches(stream):
                    # 同一回复的下一句：复用已打开的输出流，不再等预缓冲。
                    started = True
                    continue
                needed = int(
                    stream.sample_rate * stream.frame_bytes * self.prebuffer_ms / 1000.0,
                )
                if len(buffer) < needed:
                    chunk = stream.read(timeout=0.03, cancel=cancel)
                    if chunk:
                        buffer.extend(chunk)
                        continue
                    # ended 只表示合成结束，队列里可能还有没取出的块；
                    # read() 返回 None 时才算真正排空。
                    if not stream.ended:
                        continue
                    if not buffer:
                        return False
                self._open_output(stream)
                started = True
                continue
            output = self._output
            if output is None:
                return False
            if len(buffer) >= stream.frame_bytes:
                frames = min(frames_per_block, len(buffer) // stream.frame_bytes)
                size = frames * stream.frame_bytes
                block = bytes(buffer[:size])
                del buffer[:size]
                # 每块读取当前音量，让 UI 调整立即影响正在播放的句子。
                output.write(
                    _pcm_to_float(block, stream.sample_width, stream.channels)
                    * self.volume
                )
                continue
            chunk = stream.read(timeout=0.03, cancel=cancel)
            if chunk:
                buffer.extend(chunk)
                continue
            if stream.ended:
                return not cancel.is_set() and not self._stop.is_set()

    def _output_matches(self, stream) -> bool:
        return (
            self._output is not None
            and self._output_rate == int(stream.sample_rate)
            and self._output_channels == int(stream.channels)
        )

    def _open_output(self, stream) -> None:
        sd = _sd
        if sd is None:
            raise RuntimeError("sounddevice unavailable")
        self._close_output()
        self._output = sd.OutputStream(
            samplerate=int(stream.sample_rate),
            channels=int(stream.channels),
            dtype="float32",
            device=self.device,
            blocksize=0,
        )
        self._output_rate = int(stream.sample_rate)
        self._output_channels = int(stream.channels)
        self._output.start()

    def _close_output(self) -> None:
        output, self._output = self._output, None
        self._output_rate = 0
        self._output_channels = 0
        if output is not None:
            try:
                output.stop()
                output.close()
            except Exception:  # noqa: BLE001
                pass

    def _play_stream_winsound(self, stream, cancel: threading.Event) -> bool:
        """winsound 不能边收边播：先收完整句再交给系统播放。"""
        pcm = bytearray()
        while True:
            if cancel.is_set() or self._stop.is_set():
                return False
            if stream.sample_rate <= 0 and stream.ended:
                return False
            chunk = stream.read(timeout=0.05, cancel=cancel)
            if chunk:
                pcm.extend(chunk)
                continue
            if stream.ended:
                break
        if not pcm:
            return False
        wav = _pcm_to_wav(
            bytes(pcm), stream.sample_rate, stream.channels, stream.sample_width,
        )
        return self._play_winsound(wav, cancel)

    def _play_winsound(self, wav: bytes, cancel: threading.Event) -> bool:
        if _winsound is None:
            log.warning("没有可用的音频输出后端")
            return False
        if cancel.is_set() or self._stop.is_set():
            return False
        try:
            # 没有 SND_ASYNC 时是同步调用；SND_SYNC 在部分 Python 构建里不导出，
            # 直接用默认同步语义。
            _winsound.PlaySound(_scale_pcm_wav(wav, self.volume), _winsound.SND_MEMORY)
        except Exception as exc:  # noqa: BLE001
            log.warning("winsound 播放失败：%s", exc)
            return False
        return not cancel.is_set() and not self._stop.is_set()


def _pcm_to_float(pcm: bytes, sample_width: int, channels: int):
    """原始 PCM（小端）转 sounddevice 需要的 float32。"""
    if sample_width == 1:
        data = (_np.frombuffer(pcm, dtype=_np.uint8).astype(_np.float32) - 128.0) / 128.0
    elif sample_width == 2:
        data = _np.frombuffer(pcm, dtype="<i2").astype(_np.float32) / 32768.0
    elif sample_width == 3:
        raw = _np.frombuffer(pcm, dtype=_np.uint8).reshape(-1, 3).astype(_np.int32)
        value = raw[:, 0] | (raw[:, 1] << 8) | (raw[:, 2] << 16)
        value = _np.where(value & 0x800000, value - 0x1000000, value)
        data = value.astype(_np.float32) / 8388608.0
    elif sample_width == 4:
        data = _np.frombuffer(pcm, dtype="<i4").astype(_np.float32) / 2147483648.0
    else:
        raise ValueError("unsupported PCM sample width")
    if channels > 1:
        data = data.reshape(-1, channels)
    return data


def _pcm_to_wav(pcm: bytes, sample_rate: int, channels: int,
                sample_width: int) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(sample_width)
        target.setframerate(sample_rate)
        target.writeframes(pcm)
    return output.getvalue()


def _scale_pcm_wav(wav: bytes, volume: float) -> bytes:
    """winsound 无独立音量接口；缩放播放副本，保持缓存原音频不变。"""
    if volume == 1.0:
        return wav
    with wave.open(io.BytesIO(wav), "rb") as source:
        params = source.getparams()
        width = source.getsampwidth()
        if width not in (1, 2, 3, 4):
            raise ValueError("unsupported PCM sample width")
        frames = bytearray(source.readframes(source.getnframes()))
    offset = 128 if width == 1 else 0
    bound = 1 << (width * 8 - 1)
    for index in range(0, len(frames), width):
        value = int.from_bytes(frames[index:index + width], "little", signed=width != 1) - offset
        scaled = min(bound - 1, max(-bound, round(value * volume))) + offset
        frames[index:index + width] = scaled.to_bytes(width, "little", signed=width != 1)
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setparams(params)
        target.writeframes(frames)
    return output.getvalue()


def _parse_device(value: str) -> int | str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.lstrip("-").isdigit():
        return int(text)
    return text


def wav_duration(wav: bytes) -> float:
    """粗略读取 WAV 时长，供日志/测试用；失败返回 0。"""
    try:
        import wave

        with wave.open(io.BytesIO(wav), "rb") as fh:
            rate = fh.getframerate()
            return fh.getnframes() / float(rate) if rate else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def audio_backend() -> str:
    return "sounddevice" if _sd is not None and _sf is not None else "winsound"


def has_audio_output() -> bool:
    return _sd is not None or _winsound is not None


__all__ = ["AudioPlayer", "audio_backend", "has_audio_output", "wav_duration"]
