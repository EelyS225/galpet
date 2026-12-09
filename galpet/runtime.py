"""CLI 与 UI 共用的启动/落库工具。"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from logging.handlers import RotatingFileHandler
import sys
import time

from galpet.config import AppConfig
from galpet.core.trace import TRACE
from galpet.core.logging_policy import start_log_maintenance
from galpet.interaction.speech import SpeechStream
from galpet.llm.client import LLMClient, LLMError
from galpet.memory.store import Store

log = logging.getLogger("galpet")


def setup_logging(config: AppConfig, verbose: bool = False) -> None:
    # Windows 控制台默认编码可能不是 UTF-8，中文日志会乱码。
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    level = logging.DEBUG if verbose else logging.INFO
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(level)
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    root.addHandler(console)
    file_handler = RotatingFileHandler(config.log_path, maxBytes=2 * 1024 * 1024,
                                       backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    start_log_maintenance(config)


def prepare_store(config: AppConfig) -> Store:
    store = Store(config.db_path)
    game = config.game
    try:
        _import_legacy_game(store, config.legacy_db_path, game.id)
        store.ensure_game(game.id, game.title, "ocr")
        return store
    except BaseException:
        store.close()
        raise


def _import_legacy_game(store: Store, path, game_id: str) -> None:
    """首次打开独立库时，迁移旧库中有明确游戏归属的记录。"""
    if not path.is_file() or path.resolve() == store.db_path.resolve():
        return
    if store.conn.execute("SELECT 1 FROM games WHERE id=?", (game_id,)).fetchone():
        return

    tables = (
        "games", "sessions", "branches", "events", "cursors", "summaries", "facts",
        "characters", "relationships", "predictions", "reactions", "associations",
        "memory_cursors", "character_versions", "memory_batches", "fact_supersessions",
        "companion_turns", "retention_cursors", "pruned_event_ranges", "memory_usage",
        "memory_turn_counters", "memory_counted_turns", "memory_citations",
        "memory_retention_targets", "events_fts", "memory_fts",
    )
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        source_tables = {row[0] for row in source.execute(
            "SELECT name FROM sqlite_master WHERE type='table'",
        )}
        if not {"games", "events"} <= source_tables or not source.execute(
            "SELECT 1 FROM games WHERE id=? AND (engine='ocr' OR EXISTS ("
            "SELECT 1 FROM events WHERE game_id=games.id AND lower(source) LIKE '%ocr%'))",
            (game_id,),
        ).fetchone():
            return
        with store.transaction():
            if store.conn.execute("SELECT 1 FROM games WHERE id=?", (game_id,)).fetchone():
                return
            store.conn.execute("PRAGMA defer_foreign_keys=ON")
            for table in tables:
                if table not in source_tables:
                    continue
                local_columns = store._columns(table)
                columns = [r[1] for r in source.execute(f'PRAGMA table_info("{table}")')
                           if r[1] in local_columns]
                if not columns:
                    continue
                if table.endswith("_fts"):
                    columns.insert(0, "rowid")
                column_list = ", ".join(f'"{name}"' for name in columns)
                placeholders = ", ".join("?" for _ in columns)
                key = "id" if table == "games" else "game_id"
                rows = source.execute(
                    f'SELECT {column_list} FROM "{table}" WHERE {key}=?', (game_id,),
                )
                store.conn.executemany(
                    f'INSERT INTO "{table}" ({column_list}) VALUES ({placeholders})', rows,
                )
            if "sqlite_sequence" in source_tables:
                for table, sequence in source.execute("SELECT name,seq FROM sqlite_sequence"):
                    if table in tables:
                        store.conn.execute(
                            "UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name=?", (sequence, table),
                        )
    log.info("已迁移游戏 %s 的本地记忆", game_id)


def warm_up_llm(llm: LLMClient) -> None:
    """合成请求预热模型/中转；不提交游戏台词。"""
    started = time.monotonic()
    try:
        llm.chat('只输出 JSON：{"ok":true}', "启动预热",
                 json_mode=True, max_tokens=16, temperature=0)
        log.info("API 预热完成：%.2fs", time.monotonic() - started)
    except LLMError as exc:
        log.warning("API 预热失败：%s", exc)


def persist_stream(
    store: Store, game_id: str, branch_id: str, trigger_kind: str, stream: SpeechStream,
) -> None:
    """把真正说出口的句子和预测写回记忆；被取消、没播出的句子不落库。"""
    seq = stream.anchor_seq
    spoken: list[str] = []
    seen_predictions: set[str] = set()
    seen_notes: set[str] = set()
    for utterance in stream.drain():
        spoken.append(utterance.say)
        log.info("PET [%s/%s/%s]: %s", trigger_kind, utterance.move or "-",
                 utterance.emotion, utterance.say)
        store.add_reaction(
            game_id, branch_id, trigger_kind, utterance.say, utterance.emotion, seq,
        )
        if getattr(stream, "turn_id", ""):
            store.add_companion_turn(
                stream.turn_id, "pet", utterance.say, game_id=game_id,
                branch_id=branch_id, at_seq=seq, ordinal=utterance.index,
            )
        prediction = utterance.prediction
        if isinstance(prediction, dict) and prediction.get("text"):
            text = str(prediction["text"])[:160]
            if text not in seen_predictions:
                seen_predictions.add(text)
                try:
                    confidence = min(1.0, max(0.0, float(prediction.get("confidence", 0.5))))
                except (TypeError, ValueError):
                    confidence = 0.5
                basis = prediction.get("basis_line_ids")
                basis = [x for x in basis if isinstance(x, int)] if isinstance(basis, list) else []
                store.add_prediction(game_id, branch_id, text, confidence, basis, seq)
        if utterance.note and utterance.note not in seen_notes:
            seen_notes.add(utterance.note)
            store.add_fact(game_id, branch_id, "桌宠", utterance.note, seq, seq,
                           kind="note", importance=0.3)
    if spoken:
        TRACE.emit("persist", game_id=game_id, branch_id=branch_id,
                   trigger_kind=trigger_kind, spoken=spoken, at_seq=seq)
