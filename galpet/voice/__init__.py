"""本地语音：GPT-SoVITS 合成、预取队列与音频播放。"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from galpet.config import AppConfig
from galpet.interaction.speech import SpeechSink
from galpet.voice.engine import TTSEngine, clean_text
from galpet.voice.player import AudioPlayer, audio_backend, has_audio_output
from galpet.voice.refs import VoiceProfile, VoiceRef
from galpet.voice.sink import VoiceSink

log = logging.getLogger(__name__)


@dataclass
class VoiceService:
    engine: TTSEngine
    player: AudioPlayer

    def wrap(self, base: SpeechSink) -> VoiceSink:
        return VoiceSink(base, self.engine, self.player)

    def close(self, *, keep_server: bool = False) -> None:
        try:
            self.player.stop()
        finally:
            self.engine.stop(keep_server=keep_server)


def build_voice(config: AppConfig) -> VoiceService | None:
    """按配置构造语音服务；未启用、缺参考音频或缺播放后端时返回 None。"""
    settings = config.voice
    if not settings.enabled:
        log.info("语音已关闭")
        return None
    if not has_audio_output():
        log.warning("没有可用的音频输出后端；继续使用文字")
        return None
    engine = TTSEngine(config)
    if not engine.enabled:
        log.warning("语音参考不可用；继续使用文字")
        return None
    player = AudioPlayer(
        settings.volume, settings.output_device, getattr(settings, "prebuffer_ms", 350),
    )
    engine.start()
    log.info("语音已启用：%s，播放后端 %s", settings.endpoint, audio_backend())
    return VoiceService(engine=engine, player=player)


__all__ = [
    "AudioPlayer",
    "TTSEngine",
    "VoiceProfile",
    "VoiceRef",
    "VoiceService",
    "VoiceSink",
    "build_voice",
    "clean_text",
]
