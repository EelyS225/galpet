"""Play fully prepared narration with pet captions, without live generation."""
from __future__ import annotations

import io
import json
import logging
import threading
import time
import wave
from pathlib import Path

from galpet.interaction.speech import Utterance

log = logging.getLogger(__name__)


def load_intro(data_dir: Path, character: str) -> list[tuple[Utterance, bytes]]:
    root = (data_dir / 'recordings' / character).resolve()
    manifest = json.loads((root / 'intro.json').read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or manifest.get('character') != character:
        raise ValueError('介绍音频与当前角色不一致')
    lines = manifest.get('lines')
    if not isinstance(lines, list) or not 1 <= len(lines) <= 12:
        raise ValueError('介绍台词清单无效')
    prepared = []
    for index, line in enumerate(lines):
        if not isinstance(line, dict) or not isinstance(line.get('audio'), str):
            raise ValueError('介绍音频清单无效')
        say = line.get('say')
        if not isinstance(say, str) or not say.strip() or len(say) > 120:
            raise ValueError('介绍台词无效')
        path = (root / line['audio']).resolve()
        if not path.is_relative_to(root):
            raise ValueError('介绍音频路径无效')
        audio = path.read_bytes()
        try:
            with wave.open(io.BytesIO(audio)) as clip:
                duration = clip.getnframes() / clip.getframerate()
                if not .2 <= duration <= 40:
                    raise ValueError('介绍音频时长无效')
        except (wave.Error, EOFError) as exc:
            raise ValueError('介绍音频损坏') from exc
        prepared.append((Utterance(say=say, emotion=line.get('emotion', 'neutral'), index=index), audio))
    return prepared


class PreparedPlayback:
    def __init__(self, prepared, sink, player, *, countdown: float = 3, gap: float = .45):
        self.prepared, self.sink, self.player = prepared, sink, player
        self.countdown, self.gap = countdown, gap
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.error: Exception | None = None
        self.thread = threading.Thread(target=self._run, name='prepared-intro', daemon=True)

    def start(self):
        self.thread.start()
        return self

    def cancel(self):
        self.cancelled.set()
        for utterance, _ in self.prepared:
            utterance.ui_cancelled = True
        self.player.stop()

    def _run(self):
        try:
            if self.cancelled.wait(self.countdown):
                return
            for index, (utterance, audio) in enumerate(self.prepared):
                if self.cancelled.is_set() or self.sink.display(utterance) is False:
                    return
                deadline = time.monotonic() + 2
                while not utterance.ui_displayed:
                    if self.cancelled.wait(.01):
                        return
                    if time.monotonic() > deadline:
                        raise RuntimeError('介绍气泡未能显示，已停止播放')
                log.info('预录介绍播放第 %d/%d 句', index + 1, len(self.prepared))
                if not self.player.play(audio, self.cancelled):
                    if not self.cancelled.is_set():
                        raise RuntimeError('介绍音频播放失败')
                    return
                if index + 1 < len(self.prepared) and self.cancelled.wait(self.gap):
                    return
        except Exception as exc:
            self.error = exc
            log.warning('预录介绍播放失败：%s', exc)
        finally:
            self.done.set()
            log.info('预录介绍播放结束')


def request_intro(data_dir: Path) -> Path:
    request = data_dir / 'recordings' / 'fairy-intro.request'
    request.parent.mkdir(parents=True, exist_ok=True)
    request.touch()
    return request


def consume_intro_request(data_dir: Path) -> bool:
    request = data_dir / 'recordings' / 'fairy-intro.request'
    try:
        age = time.time() - request.stat().st_mtime
        request.unlink()
        return 0 <= age <= 120
    except FileNotFoundError:
        return False


if __name__ == '__main__':
    from galpet.config import load_config
    config = load_config()
    load_intro(config.data_dir, 'fairy')
    request_intro(config.data_dir)
    print('已通知桌宠：3 秒后播放准备好的 Fairy 介绍。')
