"""监看所选游戏的 OCR 入库事件并驱动主动搭话。"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from galpet.core.events import GameEvent
from galpet.adapters.process import is_game_foreground, last_input_idle_seconds
from galpet.config import AppConfig
from galpet.core.trace import TRACE
from galpet.interaction.director import InteractionDirector
from galpet.interaction.speech import SpeechSink, SpeechStream
from galpet.memory.worker import MemoryWorker
from galpet.runtime import persist_stream
from galpet.memory.store import Store
from galpet.triggers.engine import TriggerEngine

log = logging.getLogger(__name__)


class LiveService:
    def __init__(
        self,
        config: AppConfig,
        director: InteractionDirector,
        memory_worker: MemoryWorker | None,
        sink_factory: Callable[[str], SpeechSink],
        *,
        after_event_id: int,
        on_stream_finished: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.director = director
        self.memory_worker = memory_worker
        self.sink_factory = sink_factory
        self.on_stream_finished = on_stream_finished
        self.after_event_id = after_event_id
        self._stop = threading.Event()
        self._paused = threading.Event()
        # UI 线程只置位；实际重置 TriggerEngine 在 live 线程里做，避免并发改状态。
        self._activity_pending = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stream: SpeechStream | None = None
        self._chattiness = config.trigger.chattiness

    def start(self) -> threading.Thread:
        self._thread = threading.Thread(target=self.run, name="live-service", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop.set()
        self.cancel_streams()
        if self._thread is not None:
            self._thread.join(timeout)
            return not self._thread.is_alive()
        return True

    def set_chattiness(self, level: int) -> None:
        """运行时调整主动搭话频率：0 关闭，1 低 / 2 中 / 3 高 / 4 超高。"""
        with self._lock:
            self._chattiness = max(0, min(4, int(level)))

    def set_paused(self, paused: bool) -> None:
        """玩家提问/操作时暂停自动触发，避免和用户回复抢话。"""
        if paused:
            self._paused.set()
            # 玩家刚动过：暂停结束后也要重新计算“安静了多久”，不要把提问前的停留
            # 当成新的停留立刻触发。
            self._activity_pending.set()
        else:
            self._paused.clear()

    def cancel_streams(self) -> None:
        with self._lock:
            if self._stream is not None:
                self._stream.cancel()

    def run(self) -> None:
        game = self.config.game
        engine = TriggerEngine(self.config.trigger)
        last_focus_at = float("-inf")
        next_focus_check = 0.0
        last_id = self.after_event_id
        try:
            with Store(self.config.db_path) as store:
                branch_id = store.ensure_branch(game.id, "main")
                if self.memory_worker:
                    self.memory_worker.request(game.id, branch_id)
                try:
                    while not self._stop.is_set():
                        rows = store.conn.execute(
                            "SELECT id,session_id,source,ts,seq,speaker,text,scene_label,page_no,waiting_input "
                            "FROM events WHERE id>? AND game_id=? AND branch_id=? "
                            "AND kind='line' ORDER BY id LIMIT 256",
                            (last_id, game.id, branch_id),
                        ).fetchall()
                        for row in rows:
                            fields = dict(row)
                            last_id = fields.pop("id")
                            engine.observe(GameEvent(game_id=game.id, kind="line", **fields), last_id)
                        if rows and self.memory_worker:
                            self.memory_worker.request(game.id, branch_id)
                        now = time.monotonic()
                        if self._activity_pending.is_set():
                            self._activity_pending.clear()
                            engine.note_user_activity(now)
                        if now >= next_focus_check:
                            next_focus_check = now + 1.0
                            if is_game_foreground(game.process):
                                last_focus_at = now
                        with self._lock:
                            engine.set_chattiness(self._chattiness)
                            stream = self._stream
                            if stream is None and not self._paused.is_set() and not self._stop.is_set():
                                trigger = engine.tick(
                                    foreground=now - last_focus_at < max(
                                        1.0, self.config.trigger.foreground_grace_seconds,
                                    ),
                                    input_idle_seconds=last_input_idle_seconds(),
                                    now=now,
                                )
                                if trigger is not None:
                                    TRACE.emit("trigger", game_id=game.id, kind=trigger.kind,
                                               score=trigger.score, reason=trigger.reason)
                                    self._stream = self.director.start(
                                        game.id, branch_id, trigger_kind=trigger.kind,
                                        trigger_reason=trigger.reason, sink=self.sink_factory(game.id),
                                    )
                        if stream is not None:
                            persist_stream(store, game.id, branch_id, stream.trigger_kind, stream)
                            if stream.done:
                                with self._lock:
                                    self._stream = None
                                if self.on_stream_finished:
                                    self.on_stream_finished(game.id)
                        self._stop.wait(0.25)
                finally:
                    self.cancel_streams()
                    if self._stream is not None:
                        self._stream.wait_playback()
                        persist_stream(store, game.id, branch_id, self._stream.trigger_kind, self._stream)
        except Exception:
            log.exception("游戏陪玩后台服务退出")
