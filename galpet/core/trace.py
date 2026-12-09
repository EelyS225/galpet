"""本地调试轨迹。

记录模型调用、工具调用、逐句输出和记忆整理过程，供调试前端观察。
只在本地内存和 JSONL 中保存，不发送到任何外部服务。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import Any

from galpet.core.logging_policy import MIB, persistent_trace, trim_tail


@dataclass(frozen=True)
class TraceEvent:
    id: int
    ts: float
    kind: str
    data: dict


class TraceBus:
    def __init__(self, max_events: int = 3000, max_text: int = 50000) -> None:
        self.max_text = max(200, max_text)
        self._events: deque[TraceEvent] = deque(maxlen=max(100, max_events))
        self._lock = threading.Lock()
        self._next_id = 1
        self._path: Path | None = None

    def configure(self, path: str | Path | None) -> None:
        self._path = Path(path) if path else None
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event_kind: str, /, **data: Any) -> int:
        # 事件类型只能按位置传入，因此 data 可以安全使用 kind/event_kind 等任意字段，
        # 不会再因业务字段与 Python 形参重名而让 live 采集线程崩溃。
        payload = self._jsonable(data)
        with self._lock:
            event = TraceEvent(self._next_id, time.time(), event_kind, payload)
            self._next_id += 1
            self._events.append(event)
            saved = persistent_trace(event_kind, payload)
            if self._path is not None and saved is not None:
                try:
                    with self._path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(
                            {"id": event.id, "ts": event.ts, "kind": event.kind,
                             "data": saved},
                            ensure_ascii=False,
                        ) + "\n")
                    trim_tail(self._path, MIB)
                except OSError:
                    # 轨迹写盘失败不能影响主流程。
                    pass
        return event.id

    def since(self, after_id: int = 0, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = [e for e in self._events if e.id > after_id]
        rows = rows[-max(1, min(limit, 2000)):]
        return [
            {"id": e.id, "ts": e.ts, "kind": e.kind, "data": e.data}
            for e in rows
        ]

    def tail(self, limit: int = 300) -> list[dict]:
        with self._lock:
            rows = list(self._events)[-max(1, min(limit, 2000)):]
        return [
            {"id": e.id, "ts": e.ts, "kind": e.kind, "data": e.data}
            for e in rows
        ]

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._next_id = 1

    def _jsonable(self, value: Any) -> Any:
        if isinstance(value, str):
            if len(value) > self.max_text:
                return value[:self.max_text] + "…[truncated]"
            return value
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        if isinstance(value, sqlite3.Row):
            return {key: self._jsonable(value[key]) for key in value.keys()}
        if is_dataclass(value):
            return self._jsonable(asdict(value))
        if isinstance(value, dict):
            return {str(k): self._jsonable(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [self._jsonable(v) for v in value]
        if isinstance(value, Path):
            return str(value)
        return self._jsonable(str(value))


TRACE = TraceBus()
