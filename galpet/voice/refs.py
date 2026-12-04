"""情绪参考音频：把 emotion 映射到 GPT-SoVITS 的 reference audio。

模型目录里每个语气都有一段示例音频和对应文本。这里按 emotion 读取，
允许一个情绪配置多段参考音频，用文本 hash 稳定挑选，避免同一句话每次音色不同。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# 参考音频上允许覆盖的合成参数；其余字段不接受，避免手滑写坏请求。
_PARAM_KEYS = (
    "speed_factor", "temperature", "top_k", "top_p",
    "repetition_penalty", "fragment_interval",
)


@dataclass(frozen=True)
class VoiceRef:
    audio: Path
    text: str
    lang: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class VoiceProfile:
    emotions: dict[str, list[VoiceRef]]
    fallback: str = "neutral"
    defaults: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, refs_dir: Path, refs_file: str = "refs.json") -> "VoiceProfile | None":
        path = refs_dir / refs_file
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("语音参考配置读取失败 %s：%s", path, exc)
            return None
        if not isinstance(raw, dict):
            log.warning("语音参考配置不是对象：%s", path)
            return None

        emotions: dict[str, list[VoiceRef]] = {}
        entries = raw.get("emotions")
        if not isinstance(entries, dict):
            log.warning("语音参考配置缺少 emotions：%s", path)
            return None
        for emotion, value in entries.items():
            refs: list[VoiceRef] = []
            items = value if isinstance(value, list) else [value]
            for item in items:
                ref = _parse_ref(item, refs_dir)
                if ref is not None:
                    refs.append(ref)
            if refs:
                emotions[str(emotion)] = refs
            else:
                log.warning("语音参考 %s 没有可用音频", emotion)
        if not emotions:
            log.warning("语音参考目录没有可用音频：%s", refs_dir)
            return None

        fallback = str(raw.get("fallback") or "neutral")
        if fallback not in emotions:
            fallback = next(iter(emotions))
        defaults = raw.get("defaults") if isinstance(raw.get("defaults"), dict) else {}
        return cls(
            emotions=emotions,
            fallback=fallback,
            defaults={str(k): str(v) for k, v in defaults.items()},
        )

    def choose(self, emotion: str, text: str) -> VoiceRef | None:
        refs = self.emotions.get(emotion) or self.emotions.get(self.fallback)
        if not refs:
            return None
        if len(refs) == 1:
            return refs[0]
        # 同一句话永远选同一段参考；不同句子可以换音色，避免每句都一个调。
        digest = hashlib.sha1(text.encode("utf-8")).digest()
        return refs[digest[0] % len(refs)]

    def has(self, emotion: str) -> bool:
        return emotion in self.emotions

    def summary(self) -> dict[str, list[str]]:
        return {
            emotion: [ref.audio.name for ref in refs]
            for emotion, refs in self.emotions.items()
        }


def _parse_ref(item: Any, refs_dir: Path) -> VoiceRef | None:
    if not isinstance(item, dict):
        return None
    audio = str(item.get("audio") or "").strip()
    text = str(item.get("text") or "").strip()
    if not audio or not text:
        return None
    path = Path(audio)
    if not path.is_absolute():
        path = refs_dir / path
    if not path.is_file():
        log.warning("语音参考音频不存在：%s", path)
        return None
    lang = str(item.get("lang") or "ja").strip().lower() or "ja"
    params = {
        key: item[key]
        for key in _PARAM_KEYS
        if key in item and isinstance(item[key], (int, float)) and not isinstance(item[key], bool)
    }
    return VoiceRef(audio=path.resolve(), text=text, lang=lang, params=params)
