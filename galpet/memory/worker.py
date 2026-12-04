"""后台记忆整理。

整理会调用模型，不能放在 OCR 轮询/回复路径上。worker 使用独立 SQLite
连接，按游戏/分支去重排队；回复结束后也遵守批量阈值，原文纠错随剧情一起整理。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import replace
from pathlib import Path

from galpet.config import AppConfig
from galpet.core.trace import TRACE
from galpet.llm.client import LLMClient
from galpet.memory.compactor import MemoryCompactor
from galpet.memory.companion import CompanionCompactor
from galpet.memory.store import Store
from galpet.memory.retention import MemoryRetention

log = logging.getLogger(__name__)

_STOP = object()


class MemoryWorker:
    def __init__(
        self, config: AppConfig, llm: LLMClient, *,
        db_path: str | Path | None = None, max_batches: int = 20,
    ) -> None:
        self.config = config
        self.llm = (replace(llm, timeout=max(llm.timeout, config.memory.request_timeout_seconds),
                            output_retry_max_tokens=config.memory.summary_retry_max_tokens)
                    if isinstance(llm, LLMClient) else llm)
        self.db_path = Path(db_path) if db_path is not None else config.db_path
        self.max_batches = max(1, max_batches)
        self._queue: queue.Queue = queue.Queue()
        # _pending：下一次该分支是否强制；_queued：是否已有一张任务票。
        self._pending: dict[tuple[str, str], bool] = {}
        self._queued: set[tuple[str, str]] = set()
        self._cond = threading.Condition()
        self._outstanding = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="memory-worker", daemon=True)
        self._thread.start()

    def request(self, game_id: str, branch_id: str, *, force: bool = False) -> None:
        """排队一次整理；同一分支已在队列中时只升级 force，不重复排队。"""
        if self._stop.is_set():
            return
        key = (game_id, branch_id)
        with self._cond:
            self._pending[key] = self._pending.get(key, False) or force
            if key in self._queued:
                TRACE.emit("worker_request", game_id=game_id, branch_id=branch_id,
                           force=force, queued=False)
                return
            self._queued.add(key)
            self._outstanding += 1
        TRACE.emit("worker_request", game_id=game_id, branch_id=branch_id,
                   force=force, queued=True)
        self._queue.put(key)

    def wait_idle(self, timeout: float | None = None) -> bool:
        """等待已排队任务完成。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._outstanding:
                if not self._thread.is_alive():
                    return False
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                # 固定短等待，线程异常退出时也能及时醒来。
                self._cond.wait(0.2 if remaining is None else min(0.2, remaining))
        return True

    def stop(self, timeout: float = 3.0) -> bool:
        """停止 worker；最多等 timeout 秒（可能正卡在模型请求里）。"""
        self._stop.set()
        self._queue.put(_STOP)
        self._thread.join(timeout)
        return not self._thread.is_alive()

    # ------------------------------------------------------------------ worker
    def _run(self) -> None:
        try:
            store = Store(self.db_path)
        except Exception:  # noqa: BLE001 - 打开失败时让 wait_idle 及时返回
            log.exception("后台记忆整理无法打开数据库")
            with self._cond:
                self._outstanding = 0
                self._cond.notify_all()
            return
        try:
            compactor = MemoryCompactor(store, self.llm, self.config.memory)
            companion = CompanionCompactor(store, self.llm, self.config.memory)
            retention = MemoryRetention(store, self.llm, self.config.memory)
            last_sweep = time.monotonic()
            while not self._stop.is_set():
                if time.monotonic() - last_sweep >= 60:
                    last_sweep = time.monotonic()
                    for game_id, branch_id in store.memory_scopes():
                        self.request(game_id, branch_id)
                try:
                    key = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if key is _STOP:
                    self._queue.task_done()
                    break
                game_id, branch_id = key
                with self._cond:
                    # 取走当前 forced 状态；处理期间的新请求会拿到新的任务票。
                    force = self._pending.pop(key, False)
                    self._queued.discard(key)
                TRACE.emit("worker_task_start", game_id=game_id,
                           branch_id=branch_id, force=force)
                try:
                    self._compact(store, compactor, game_id, branch_id, force)
                    companion.compact()
                    retention.maintain(game_id, branch_id)
                except Exception as exc:  # noqa: BLE001 - 后台任务不能杀死 worker
                    log.warning("后台记忆整理失败：%s", exc)
                    TRACE.emit("worker_error", game_id=game_id,
                               branch_id=branch_id, reason=str(exc))
                finally:
                    TRACE.emit("worker_task_end", game_id=game_id,
                               branch_id=branch_id)
                    with self._cond:
                        self._outstanding -= 1
                        self._cond.notify_all()
                    self._queue.task_done()
        finally:
            store.close()

    def _compact(
        self, store: Store, compactor: MemoryCompactor,
        game_id: str, branch_id: str, force: bool,
    ) -> None:
        for batch in range(self.max_batches):
            if self._stop.is_set():
                return
            update = compactor.compact(
                game_id, branch_id, force=force,
                min_events=self.config.memory.after_reply_min_events if force else 0,
                respect_retry=True,
            )
            if update is None:
                return
            force = False
            log.info(
                "后台整理 [%s]：%d 句，%d 人物，%d 事实，%d 关联（第 %d 批）",
                game_id, update.lines, update.characters, update.facts,
                update.relationships, batch + 1,
            )
            TRACE.emit("worker_batch", game_id=game_id, branch_id=branch_id,
                       batch=batch + 1, update=update)
