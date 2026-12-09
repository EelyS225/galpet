"""GPT-SoVITS 合成引擎。

一个后台 worker 串行调用本地 api_v2.py（GPU 推理不适合并发抢显存），
但生产端每产出一句就 prepare，worker 在当前句播放时已经把下一句合成好。
合成本身走本地 HTTP；服务未启动时按配置自动拉起，失败只降级为文字。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
import psutil
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from galpet.config import AppConfig, VoiceSettings
from galpet.core.trace import TRACE
from galpet.core.logging_policy import MIB, prune_voice_cache
from galpet.interaction.speech import Utterance
from galpet.voice.player import wav_duration
from galpet.voice.refs import VoiceProfile, VoiceRef
from galpet.voice.scheduling import GPU_PRIORITIES, boost_gpu_priority, set_gpu_priority
from galpet.voice.stream import AudioStream

log = logging.getLogger(__name__)


class TTSRequestError(RuntimeError):
    """服务可达但请求被拒绝；这类错误不应触发服务重启。"""


_STOP = object()
_WARMUP = object()

# 每次网络读取的上限；太小增加请求次数，太大让首块等待更久（32kHz 16bit 单声道
# 下 8KB 约 0.125 秒音频）。服务端按 chunked 发送，读满一块才返回。
_STREAM_READ_SIZE = 8 * 1024
_TTS_SERVER_WRAPPER = Path(__file__).with_name("tts_server.py")


def _open_tts(request, *, timeout):
    """Loopback TTS stays local even when Windows has a system HTTP proxy."""
    host = urllib.parse.urlparse(request.full_url).hostname
    if host in {"127.0.0.1", "localhost", "::1"}:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)

_PUNCT = "。！？!?；;"
_BRACKETS = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]")
_MARKDOWN = re.compile(r"[*_#`>~]+")
_URL = re.compile(r"https?://\S+")
_HAS_TEXT = re.compile(r"[\w一-鿿]")


@dataclass
class _Job:
    uid: str
    text: str
    request: dict[str, Any]
    cache_key: str
    generation: int
    warmup: bool = False
    queued_at: float = field(default_factory=time.monotonic)


class _StreamCancelled(Exception):
    """流式推理被取消；和真实合成失败分开，避免日志刷成错误。"""


@dataclass
class SynthResult:
    uid: str
    event: threading.Event = field(default_factory=threading.Event)
    wav: bytes | None = None
    error: str = ""
    cache_hit: bool = False
    elapsed: float = 0.0
    duration: float = 0.0
    ref_audio: str = ""
    stream: AudioStream | None = None
    first_chunk_elapsed: float = 0.0


class TTSEngine:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.settings: VoiceSettings = config.voice
        self.refs_dir = _resolve(
            self.settings.refs_dir, config.project_dir,
            fallback=config.project_dir / "assets" / "voice_refs",
        )
        self.cache_dir = _resolve(
            self.settings.cache_dir, config.data_dir,
            fallback=config.data_dir / "voice_cache",
        )
        self.profile = VoiceProfile.load(self.refs_dir, self.settings.refs_file)
        self.enabled = bool(self.settings.enabled and self.profile is not None)
        self.streaming_mode = self.settings.streaming_mode
        self.streaming = 1 <= self.streaming_mode <= 3
        self._jobs: queue.Queue = queue.Queue()
        self._pending: dict[str, SynthResult] = {}
        self._lock = threading.Lock()
        self._generation = 0
        self._stopping = threading.Event()
        self._bootstrap_done = threading.Event()
        self._server_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._bootstrap: threading.Thread | None = None
        self._server = _VoiceServer(config, self.settings)
        self._recover_lock = threading.Lock()
        self._last_recover = 0.0
        if self.enabled:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            prune_voice_cache(config)
            log.info("语音参考：%s", self.profile.summary())

    # ------------------------------------------------------------- lifecycle
    def start(self) -> "TTSEngine":
        if not self.enabled or self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._worker, name="tts-worker", daemon=True)
        self._thread.start()
        self._bootstrap = threading.Thread(
            target=self._bootstrap_server, name="tts-bootstrap", daemon=True,
        )
        self._bootstrap.start()
        return self

    def stop(self, *, keep_server: bool = False) -> None:
        if self._stopping.is_set():
            return
        self._stopping.set()
        self.cancel()
        self._bootstrap_done.set()
        self._jobs.put(_STOP)
        if self._thread is not None:
            self._thread.join(2.0)
        self._server.stop(keep_running=keep_server and self.server_ready)

    def wait_ready(self, timeout: float | None = None) -> bool:
        self._bootstrap_done.wait(timeout)
        return self._server_ready.is_set()

    @property
    def server_ready(self) -> bool:
        return self._server_ready.is_set()

    # ---------------------------------------------------------------- public
    def prepare(self, utterance: Utterance) -> None:
        """非阻塞：把一句放进合成队列；同一 uid 只提交一次。"""
        if not self.enabled or self._stopping.is_set() or not utterance.voice:
            return
        text = clean_text(utterance.say, self.settings.max_chars)
        if not text:
            return
        ref = self.profile.choose(utterance.emotion, text)
        if ref is None:
            return
        request = self._request(text, ref)
        key = self._cache_key(request, ref)
        with self._lock:
            if utterance.uid in self._pending:
                return
            stream = AudioStream(utterance.uid) if self.streaming else None
            result = SynthResult(
                uid=utterance.uid, ref_audio=ref.audio.name, stream=stream,
            )
            if stream is not None:
                stream.on_close = lambda: self._release(utterance.uid)
            self._pending[utterance.uid] = result
            job = _Job(
                uid=utterance.uid, text=text, request=request, cache_key=key,
                generation=self._generation,
            )
        self._jobs.put(job)

    def take(
        self, utterance: Utterance, timeout: float | None = None,
        cancel: threading.Event | None = None,
    ) -> bytes | None:
        """等待这一句的音频；取消或服务不可用时返回 None。

        timeout <= 0 表示不按短超时丢句：抢 GPU 时单句可能超过 10 秒，超时丢句
        会让回复的语音听起来缺一段；只保留一个远高于正常耗时的安全上限。
        """
        with self._lock:
            result = self._pending.get(utterance.uid)
        if result is None:
            return None
        if timeout is not None and timeout <= 0:
            # 不丢句，但仍给一个远高于正常冷启动/请求耗时的安全上限，
            # 避免 worker 意外卡死时播放线程永远等下去。
            timeout = (
                self.settings.startup_timeout_seconds
                + self.settings.request_timeout_seconds * 2
                + 30.0
            )
        deadline = None if timeout is None else time.monotonic() + timeout
        while not result.event.wait(0.05):
            if cancel is not None and cancel.is_set():
                self._discard(utterance.uid, result)
                return None
            if (self._bootstrap_done.is_set() and not self._server_ready.is_set()
                    and result.error):
                break
            if deadline is not None and time.monotonic() >= deadline:
                self._discard(utterance.uid, result)
                log.debug("语音等待超时，先显示文字：%s", utterance.say[:18])
                TRACE.emit("voice_wait_timeout", text=utterance.say[:40],
                           timeout=timeout)
                return None
        with self._lock:
            self._pending.pop(utterance.uid, None)
        if result.error:
            log.debug("语音合成失败 %s：%s", utterance.say[:18], result.error)
            return None
        return result.wav

    def take_stream(
        self, utterance: Utterance, timeout: float | None = None,
        cancel: threading.Event | None = None,
    ) -> AudioStream | None:
        """等到首块音频就返回流；句末未合成完也先让播放器开口。

        返回 None 表示首块前就失败/取消/超时，调用方照旧退回文字。
        """
        with self._lock:
            result = self._pending.get(utterance.uid)
        stream = result.stream if result is not None else None
        if stream is None:
            return None
        if timeout is not None and timeout <= 0:
            timeout = (
                self.settings.startup_timeout_seconds
                + self.settings.request_timeout_seconds * 2
                + 30.0
            )
        if not stream.wait_first(timeout, cancel):
            if not stream.error and stream.first_chunk_seconds is None:
                TRACE.emit("voice_wait_timeout", text=utterance.say[:40],
                           timeout=timeout)
            stream.close("cancelled" if cancel is not None and cancel.is_set() else "no audio")
            self._discard(utterance.uid, result)
            return None
        return stream

    def cancel(self) -> None:
        """打断当前回复：丢弃排队任务，让正在等待的 take 立即返回。"""
        with self._lock:
            self._generation += 1
            dropped = list(self._pending.values())
            self._pending.clear()
        for result in dropped:
            result.error = "cancelled"
            if result.stream is not None:
                result.stream.close("cancelled")
            result.event.set()
        # 排队中的真实任务已随 _pending 一起标记；预热任务也可以直接丢弃。
        while True:
            try:
                self._jobs.get_nowait()
            except queue.Empty:
                break
        TRACE.emit("voice_cancel", pending=len(dropped))

    def _bootstrap_server(self) -> None:
        try:
            ready = self._server.ensure(self.settings.startup_timeout_seconds)
            if ready:
                self._server_ready.set()
                log.info("TTS 服务就绪：%s", self.settings.endpoint)
            else:
                log.warning("TTS 服务不可用；将只显示文字：%s", self.settings.endpoint)
            TRACE.emit("voice_bootstrap", ready=ready, endpoint=self.settings.endpoint,
                       auto_start=self.settings.auto_start)
            if ready and self.settings.warmup and self._server.started_here:
                # 预热排在真实任务前：第一条语音不再吃 CUDA/BERT 冷启动。
                # 旧的 warmup_delay_seconds 保留为兼容配置，但不再等待。
                self._jobs.put(_WARMUP)
            self._bootstrap_done.set()
        except Exception as exc:  # noqa: BLE001 - 语音失败不能影响文字流程
            log.warning("TTS 启动失败：%s", exc)
            TRACE.emit("voice_bootstrap", ready=False, error=str(exc))
        finally:
            self._bootstrap_done.set()

    # ----------------------------------------------------------------- worker
    def _worker(self) -> None:
        while not self._stopping.is_set():
            item = self._jobs.get()
            if item is _STOP:
                break
            if item is _WARMUP:
                self._warm_up()
                continue
            job: _Job = item
            with self._lock:
                result = self._pending.get(job.uid)
            if result is None:
                continue
            if job.generation != self._generation:
                result.error = "cancelled"
                result.event.set()
                continue
            try:
                self._run_job(job, result)
            except _StreamCancelled:
                result.error = "cancelled"
            except Exception as exc:  # noqa: BLE001 - 单句失败不拖垮 worker
                result.error = str(exc)
                log.warning("语音合成异常：%s", exc)
                TRACE.emit("voice_error", text=job.text[:30], error=str(exc))
            finally:
                if result.stream is not None:
                    # 成功时结束尾块；失败时把原因带给播放端，避免永远等下一块。
                    result.stream.finish(result.error)
                result.event.set()

    def _run_job(self, job: _Job, result: SynthResult) -> None:
        if not self._bootstrap_done.wait(self.settings.startup_timeout_seconds):
            result.error = "bootstrap timeout"
            return
        if not self._server_ready.is_set():
            if not self._recover_server():
                result.error = "tts server unavailable"
                return
        started = time.monotonic()
        queue_seconds = started - job.queued_at
        wav, hit = self._read_cache(job.cache_key)
        if wav is None:
            with self._server.synthesis_priority():
                if result.stream is not None:
                    wav = self._run_stream_job(job, result)
                else:
                    wav = self._post_with_recover(job.request)
            self._write_cache(job.cache_key, wav)
        elif result.stream is not None:
            self._feed_cached(result.stream, wav)
        result.cache_hit = hit
        result.wav = wav
        result.elapsed = time.monotonic() - started
        result.duration = wav_duration(wav)
        TRACE.emit(
            "voice_synth", text=job.text[:40], ref=result.ref_audio,
            backend="gpt-sovits",
            cache_hit=hit, seconds=round(result.elapsed, 3),
            audio_seconds=round(result.duration, 2), bytes=len(wav),
            queue_seconds=round(queue_seconds, 3),
            streaming=result.stream is not None,
            first_chunk_seconds=(
                round(result.first_chunk_elapsed, 3)
                if result.first_chunk_elapsed else None
            ),
            realtime_factor=round(result.elapsed / result.duration, 3) if result.duration else None,
        )

    def _run_stream_job(self, job: _Job, result: SynthResult) -> bytes:
        """流式请求：边收边推块，完整收完才写缓存。"""
        try:
            return self._stream_once(job, result)
        except TTSRequestError:
            raise
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            # 已经播过一部分就不能整句重试，否则会从开头重复。
            if result.stream is not None and result.stream.pushed_bytes:
                raise TTSRequestError(
                    f"流式合成中断（已播放部分，不重试整句）：{exc}",
                ) from exc
            if self._server.is_up() or not self._recover_server():
                raise
            log.info("TTS 服务连接恢复后重试流式合成：%s", exc)
            return self._stream_once(job, result)

    def _stream_once(self, job: _Job, result: SynthResult) -> bytes:
        stream = result.stream
        if stream is None:
            raise TTSRequestError("stream missing")
        url = self._tts_url()
        body = json.dumps(job.request, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"},
        )
        parser = _WavStreamParser()
        raw = bytearray()
        started = time.monotonic()
        try:
            response = _open_tts(
                req, timeout=self.settings.request_timeout_seconds,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise TTSRequestError(f"HTTP {exc.code}: {detail}") from exc
        with response:
            while True:
                if (self._stopping.is_set() or stream.closed
                        or job.generation != self._generation):
                    raise _StreamCancelled()
                block = response.read(_STREAM_READ_SIZE)
                if not block:
                    break
                for pcm in parser.feed(block):
                    stream.configure(
                        parser.sample_rate, parser.channels, parser.sample_width,
                    )
                    stream.push(pcm)
                    raw.extend(pcm)
                    if not result.first_chunk_elapsed:
                        result.first_chunk_elapsed = time.monotonic() - started
        if not raw:
            raise TTSRequestError("TTS 返回空音频")
        return parser.to_wav(bytes(raw))

    def _feed_cached(self, stream: AudioStream, wav: bytes) -> None:
        """缓存命中时也按块喂给播放器，播放路径保持一致。"""
        with wave.open(io.BytesIO(wav), "rb") as fh:
            stream.configure(
                fh.getframerate(), fh.getnchannels(), fh.getsampwidth(),
            )
            while True:
                data = fh.readframes(4096)
                if not data:
                    break
                stream.push(data)

    def _warm_up(self) -> None:
        if not self._server_ready.is_set():
            return
        with self._lock:
            if self._pending:
                return  # 首次真实合成已经排队，由它预热模型。
        if self.profile is None:
            return
        text = "嗯。"
        ref = self.profile.choose("neutral", text)
        if ref is None:
            return
        request = self._request(text, ref, streaming=False)
        key = self._cache_key(request, ref)
        started = time.monotonic()
        try:
            wav = self._post(request)
            self._write_cache(key, wav)
            TRACE.emit("voice_warmup", seconds=round(time.monotonic() - started, 3))
            log.info("TTS 预热完成：%.2fs", time.monotonic() - started)
        except Exception as exc:  # noqa: BLE001
            log.debug("TTS 预热失败：%s", exc)

    # ------------------------------------------------------------------- http
    def _request(
        self, text: str, ref: VoiceRef, *, streaming: bool | None = None,
    ) -> dict[str, Any]:
        s = self.settings
        use_stream = self.streaming if streaming is None else bool(streaming)
        params: dict[str, Any] = {
            "text": text,
            "text_lang": s.text_lang,
            "ref_audio_path": str(ref.audio),
            "prompt_text": ref.text,
            "prompt_lang": ref.lang or s.prompt_lang,
            "text_split_method": s.text_split_method,
            "top_k": s.top_k,
            "top_p": s.top_p,
            "temperature": s.temperature,
            "speed_factor": s.speed_factor,
            "repetition_penalty": s.repetition_penalty,
            "fragment_interval": s.fragment_interval,
            "seed": s.seed,
            "batch_size": 1,
            "parallel_infer": False,
            "media_type": "wav",
            # 0=整段；1/2/3 都走逐块返回。流式路径由 take_stream 消费。
            "streaming_mode": self.streaming_mode if use_stream else 0,
        }
        for key, value in ref.params.items():
            params[key] = value
        return params

    def _tts_url(self) -> str:
        return self.settings.endpoint.rstrip("/") + "/tts"

    def _post(self, request: dict[str, Any]) -> bytes:
        url = self._tts_url()
        body = json.dumps(request, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"},
        )
        try:
            with _open_tts(
                req, timeout=self.settings.request_timeout_seconds,
            ) as response:
                data = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise TTSRequestError(f"HTTP {exc.code}: {detail}") from exc
        if not data:
            raise TTSRequestError("TTS 返回空音频")
        return data

    def _post_with_recover(self, request: dict[str, Any]) -> bytes:
        try:
            return self._post(request)
        except TTSRequestError:
            # 请求本身有问题（参数/参考音频），重启服务没用。
            raise
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            if self._server.is_up() or not self._recover_server():
                raise
            log.info("TTS 服务连接恢复后重试：%s", exc)
            return self._post(request)

    def _recover_server(self) -> bool:
        if not self.settings.auto_start or self._stopping.is_set():
            return False
        with self._recover_lock:
            now = time.monotonic()
            if now - self._last_recover < 10.0:
                return self._server.is_up()
            self._last_recover = now
            self._server_ready.clear()
            ready = self._server.ensure(min(120.0, self.settings.startup_timeout_seconds))
            if ready:
                self._server_ready.set()
                log.info("TTS 服务已恢复")
            return ready

    # ------------------------------------------------------------------ cache
    def _cache_key(self, request: dict[str, Any], ref: VoiceRef) -> str:
        try:
            stat = ref.audio.stat()
            ref_sig = [str(ref.audio), stat.st_size, stat.st_mtime_ns]
        except OSError:
            ref_sig = [str(ref.audio)]
        model_sig = [self.settings.endpoint, self.settings.server_config]
        if self.settings.server_config:
            config_path = _resolve(self.settings.server_config, Path(self.settings.server_dir))
            try:
                model_sig.append(str(config_path.stat().st_mtime_ns))
            except OSError:
                pass
        payload = json.dumps(
            {"request": request, "ref": ref_sig, "model": model_sig, "v": 4},
            ensure_ascii=False, sort_keys=True,
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def _read_cache(self, key: str) -> tuple[bytes | None, bool]:
        path = self.cache_dir / f"{key}.wav"
        if self.settings.cache_max_mb == 0:
            return None, False
        try:
            expiry = self.settings.cache_keep_seconds
            if expiry and time.time() - path.stat().st_mtime > expiry:
                return None, False
            data = path.read_bytes()
            if data:
                self._touch(path)
                return data, True
        except OSError:
            pass
        return None, False

    def _write_cache(self, key: str, wav: bytes) -> None:
        limit = self.settings.cache_max_mb * MIB
        if not limit or len(wav) > limit:
            return
        path = self.cache_dir / f"{key}.wav"
        temp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temp.write_bytes(wav)
            os.replace(temp, path)
            prune_voice_cache(self.config)
        except OSError as exc:
            log.debug("语音缓存写入失败：%s", exc)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _touch(self, path: Path) -> None:
        try:
            os.utime(path, None)
        except OSError:
            pass

    def _discard(self, uid: str, result: SynthResult) -> None:
        with self._lock:
            self._pending.pop(uid, None)
        # 播放端不再需要这一句了：让合成线程在下一个读取边界退出。
        if result.stream is not None:
            result.stream.close("cancelled")

    def _release(self, uid: str) -> None:
        with self._lock:
            self._pending.pop(uid, None)

class _WavStreamParser:
    """拆 GPT-SoVITS 流式响应：开头一个 WAV 头，之后是连续 raw PCM。

    流式响应里的 data 块长度字段是 0，不能按 RIFF 常规长度读；收到 data 标记后
    剩余字节全部按 PCM 处理。网络读取可能落在任意字节边界，所以不足一帧的尾巴
    留到下一次 feed。
    """

    def __init__(self) -> None:
        self.sample_rate = 0
        self.channels = 1
        self.sample_width = 2
        self._header = bytearray()
        self._pending = bytearray()
        self._ready = False

    def feed(self, data: bytes) -> list[bytes]:
        if not data:
            return []
        if not self._ready:
            self._header.extend(data)
            payload = self._parse_header()
            if payload is None:
                return []
            self._pending.extend(payload)
        else:
            self._pending.extend(data)
        frame = self.channels * self.sample_width
        usable = len(self._pending) - (len(self._pending) % frame)
        if usable <= 0:
            return []
        chunk = bytes(self._pending[:usable])
        del self._pending[:usable]
        return [chunk]

    def to_wav(self, pcm: bytes) -> bytes:
        output = io.BytesIO()
        with wave.open(output, "wb") as target:
            target.setnchannels(self.channels)
            target.setsampwidth(self.sample_width)
            target.setframerate(self.sample_rate)
            target.writeframes(pcm)
        return output.getvalue()

    def _parse_header(self) -> bytes | None:
        buf = self._header
        if len(buf) < 12:
            return None
        if buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
            text = bytes(buf[:200]).decode("utf-8", "replace")
            raise TTSRequestError(f"TTS 流不是 WAV：{text[:120]}")
        pos = 12
        while True:
            if len(buf) < pos + 8:
                return None
            chunk_id = bytes(buf[pos:pos + 4])
            size = int.from_bytes(buf[pos + 4:pos + 8], "little")
            if chunk_id == b"fmt ":
                if len(buf) < pos + 8 + size:
                    return None
                fmt = bytes(buf[pos + 8:pos + 8 + size])
                if len(fmt) < 16:
                    raise TTSRequestError("TTS 流缺少有效 fmt 块")
                self.channels = int.from_bytes(fmt[2:4], "little")
                self.sample_rate = int.from_bytes(fmt[4:8], "little")
                bits = int.from_bytes(fmt[14:16], "little")
                self.sample_width = max(1, bits // 8)
                if not self.channels or not self.sample_rate or not bits:
                    raise TTSRequestError("TTS 流参数不完整")
                pos += 8 + size + (size & 1)
            elif chunk_id == b"data":
                self._ready = True
                payload = bytes(buf[pos + 8:])
                self._header.clear()
                return payload
            else:
                if len(buf) < pos + 8 + size:
                    return None
                pos += 8 + size + (size & 1)


class _VoiceServer:
    """管理自管语音进程树，并识别可复用的本机服务。"""

    def __init__(self, config: AppConfig, settings: VoiceSettings) -> None:
        parsed = urllib.parse.urlparse(settings.endpoint)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 9880
        self.settings = settings
        self.log_path = config.data_dir / "voice_server.log"
        self._proc: subprocess.Popen | None = None
        self._child_processes: list[psutil.Process] = []
        self._log_file = None
        self._closing = threading.Event()
        self._process_lock = threading.Lock()
        self._local_listener: psutil.Process | None = None
        self._synthesis_priority_logged = False

    @contextmanager
    def synthesis_priority(self):
        """实际发送合成请求期间提高已识别的本地服务的 GPU 优先级。"""
        priority = self.settings.gpu_synthesis_priority
        if os.name != "nt" or priority not in GPU_PRIORITIES:
            yield
            return

        with ExitStack() as priorities:
            with self._process_lock:
                for process in self._synthesis_processes():
                    try:
                        if not process.is_running():
                            continue
                        actual = priorities.enter_context(boost_gpu_priority(process.pid, priority))
                    except (OSError, AttributeError, psutil.Error) as exc:
                        log.debug("调整 TTS GPU 优先级失败（pid=%d）：%s", process.pid, exc)
                        continue
                    if not self._synthesis_priority_logged:
                        log.info("TTS 合成时 GPU 优先级 %s（读回 %d），结束后恢复原档", priority, actual)
                        self._synthesis_priority_logged = True
            yield

    def _synthesis_processes(self) -> list[psutil.Process]:
        if self._closing.is_set():
            return []
        try:
            if self._proc is not None and self._proc.poll() is None:
                parent = psutil.Process(self._proc.pid)
                if not self._child_processes:
                    self._child_processes = parent.children(recursive=True)
                return [parent, *self._child_processes]
            if self.host not in {"127.0.0.1", "localhost", "::1"} or not self.settings.server_dir:
                return []
            if self._local_listener is not None and self._local_listener.is_running():
                return [self._local_listener]
            expected = _resolve(self.settings.server_script, Path(self.settings.server_dir))
            for conn in psutil.net_connections(kind="tcp"):
                if (conn.status != psutil.CONN_LISTEN or not conn.pid or conn.laddr.port != self.port
                        or conn.laddr.ip not in {"127.0.0.1", "::1", "0.0.0.0", "::"}):
                    continue
                process = psutil.Process(conn.pid)
                args = process.cmdline()
                cwd = Path(process.cwd())
                if len(args) > 2 and _resolve(args[1], cwd) == _TTS_SERVER_WRAPPER.resolve():
                    args = args[1:]
                if len(args) > 1 and _resolve(args[1], cwd) == expected:
                    self._local_listener = process
                    return [process]
        except (OSError, psutil.Error) as exc:
            log.debug("无法确认本机 TTS 进程：%s", exc)
        return []

    def is_up(self) -> bool:
        try:
            with socket.create_connection((self.host, self.port), timeout=0.6):
                return True
        except OSError:
            return False

    @property
    def started_here(self) -> bool:
        return self._proc is not None

    def apply_gpu_priority(self) -> int:
        """应用持续档位。显式配置也适用于已确认的本机监听进程。"""
        if os.name != "nt":
            return 0
        with self._process_lock:
            priority = self.settings.gpu_priority or ("above_normal" if self._proc else "")
            if not priority:
                return 0
            applied = 0
            for process in self._synthesis_processes():
                try:
                    if not process.is_running():
                        continue
                    actual = set_gpu_priority(process.pid, priority)
                    log.info("TTS GPU 调度优先级：pid=%d %s（读回 %d）", process.pid, priority, actual)
                    applied += 1
                except (OSError, ValueError, AttributeError, psutil.Error) as exc:
                    log.warning("TTS GPU 优先级未调整（pid=%d）：%s", process.pid, exc)
            return applied

    def ensure(self, timeout: float) -> bool:
        if self._closing.is_set():
            return False
        if self._proc is not None and self._proc.poll() is not None:
            # 上一次拉起的进程已经退出；先回收，避免重复启动/泄漏日志句柄。
            self._close_log()
            self._proc = None
        if self.is_up():
            self.apply_gpu_priority()
            return True
        if not self.settings.auto_start:
            return False
        if self._proc is not None:
            # 已经有本进程拉起的服务在加载模型，等它，不要再开第二个占显存。
            if not self._wait_up(timeout):
                return False
            self.apply_gpu_priority()
            return True
        if not self.settings.server_dir:
            log.warning("voice.auto_start=true 但缺少 server_dir")
            return False
        server_dir = Path(self.settings.server_dir).expanduser().resolve()
        python = _resolve(self.settings.server_python, server_dir)
        script = _resolve(self.settings.server_script, server_dir)
        required = [server_dir, python, script]
        args = [str(python), str(script)]
        if self.settings.reference_cache_size and script.name == "api_v2.py":
            required.append(_TTS_SERVER_WRAPPER)
            args[1:1] = [str(_TTS_SERVER_WRAPPER)]
            args.append(str(self.settings.reference_cache_size))
        if not self.settings.server_config:
            log.warning("voice.auto_start=true 但缺少 server_config")
            return False
        config = _resolve(self.settings.server_config, server_dir)
        required.append(config)
        args.extend(["-a", self.host, "-p", str(self.port), "-c", str(config)])
        missing = [str(p) for p in required if not p.exists()]
        if missing:
            log.warning("GPT-SoVITS 启动文件不存在：%s", ", ".join(missing))
            return False

        with self._process_lock:
            if self._closing.is_set():
                return False
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                # 追加句柄允许维护器原地保留末尾；长时间运行也定期限制大小。
                self._log_file = self.log_path.open("a", encoding="utf-8", errors="replace")
                self._log_file.write(
                    f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} start {script.name} "
                    "===\n",
                )
                self._log_file.flush()
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                env = dict(os.environ)
                # 合成时的 tqdm 进度条会对每个请求写日志；关掉以免日志无限增长。
                env["TQDM_DISABLE"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"
                self._proc = subprocess.Popen(
                    args,
                    cwd=str(server_dir), stdout=self._log_file,
                    stderr=subprocess.STDOUT, creationflags=creationflags, env=env,
                )
            except OSError as exc:
                log.warning("无法启动 TTS 服务：%s", exc)
                self._close_log()
                return False

        if self._wait_up(timeout):
            process = self._proc
            if self._closing.is_set() or process is None:
                return False
            try:
                self._child_processes = psutil.Process(process.pid).children(recursive=True)
            except psutil.Error:
                self._child_processes = []
            self.apply_gpu_priority()
            log.info("TTS 服务已启动：%s", self.settings.endpoint)
            return True
        log.warning("TTS 服务启动超时（%.0fs）或提前退出，见 %s", timeout, self.log_path)
        return False

    def _wait_up(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(1.0, timeout)
        while not self._closing.is_set() and time.monotonic() < deadline:
            process = self._proc
            if process is not None and process.poll() is not None:
                log.warning("TTS 服务提前退出，见 %s", self.log_path)
                self._close_log()
                self._proc = None
                return False
            if self.is_up():
                return True
            self._closing.wait(0.5)
        return False

    def stop(self, *, keep_running: bool = False) -> None:
        self._closing.set()
        with self._process_lock:
            if keep_running and self._proc is not None and self._proc.poll() is None and self.is_up():
                self._proc = None
                self._child_processes = []
                self._close_log()
                log.info("TTS 服务继续驻留：%s", self.settings.endpoint)
                return
            self._stop_process()

    def _stop_process(self) -> None:
        # venv 转发进程退出不保证真正的服务退出；回收自管子进程以释放显存。
        if self._proc is not None:
            try:
                live_children = psutil.Process(self._proc.pid).children(recursive=True)
                known = {p.pid for p in self._child_processes}
                self._child_processes.extend(p for p in live_children if p.pid not in known)
            except psutil.Error:
                pass
        for child in self._child_processes:
            try:
                child.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(self._child_processes, timeout=5)
        for child in alive:
            try:
                child.kill()
            except psutil.Error:
                pass
        self._child_processes = []
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    self._proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            self._proc = None
        self._close_log()

    def _close_log(self) -> None:
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None


def clean_text(text: str, max_chars: int = 120) -> str:
    """去掉动作/旁白/Markdown/URL，只读能自然念出来的部分。"""
    value = str(text or "")
    value = _BRACKETS.sub("", value)
    value = _URL.sub("", value)
    value = _MARKDOWN.sub("", value)
    value = " ".join(value.split()).strip().strip("“”\"' ")
    if len(value) > max_chars:
        cut = value[:max_chars]
        pos = max(cut.rfind(mark) for mark in _PUNCT)
        value = cut[:pos + 1] if pos >= max_chars // 2 else cut
    if not _HAS_TEXT.search(value):
        return ""
    return value


def _resolve(value: str, base: Path, *, fallback: Path | None = None) -> Path:
    text = str(value or "").strip()
    path = Path(text).expanduser() if text else (fallback or base)
    if not path.is_absolute():
        path = base / path
    return path.resolve()


__all__ = ["SynthResult", "TTSEngine", "clean_text"]
