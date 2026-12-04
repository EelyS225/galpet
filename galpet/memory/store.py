"""SQLite 事件库与长期记忆。

防剧透的关键在这里而不是提示词：所有读取都带 game/branch，并过滤到 cursor。
回退后数据库里可能已有“未来行”，但这些方法永远读不到它们。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

from galpet.core.events import GameEvent
from galpet.ocr import same_dialogue, text_key, DialogueLayout

log = logging.getLogger(__name__)

_SCHEMA = Path(__file__).with_name("schema.sql")
# Store is opened by the UI, debug server, live reader and memory worker during
# startup.  Schema/FTS initialization writes even when the schema already
# exists, so serialize it inside one process instead of racing SQLite DDL.
_SCHEMA_LOCK = threading.RLock()


def _branch_id(game_id: str, branch_key: str) -> str:
    return hashlib.sha1(f"{game_id}\x1f{branch_key}".encode("utf-8")).hexdigest()[:20]


class Store:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=30000")
        self._transaction_depth = 0
        self._pinned: dict[tuple[str, str], tuple[int, int]] = {}
        try:
            with _SCHEMA_LOCK:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA synchronous=NORMAL")
                self.conn.execute("PRAGMA foreign_keys=ON")
                self.conn.executescript(_SCHEMA.read_text(encoding="utf-8"))
                self._migrate()
                self._initialize_memory_usage()
                self.fts_enabled = self._init_fts()
                self._commit()
        except Exception:
            self.conn.close()
            raise

    @classmethod
    def reader(cls, db_path: str | Path) -> "Store":
        """后台回复线程使用的只读连接。

        不与主循环共享连接/事务；WAL 下可以同时读取已提交的记忆。
        """
        obj = cls.__new__(cls)
        obj.db_path = Path(db_path)
        obj.conn = sqlite3.connect(str(obj.db_path), timeout=30, check_same_thread=False)
        obj.conn.row_factory = sqlite3.Row
        obj.conn.execute("PRAGMA busy_timeout=30000")
        obj._transaction_depth = 0
        obj._pinned = {}
        # 只读连接不写索引；检索走 LIKE，不依赖 FTS。
        obj.fts_enabled = False
        obj.memory_fts_enabled = False
        obj.companion_fts_enabled = False
        obj.conn.execute("PRAGMA query_only=ON")
        return obj

    # ------------------------------------------------------------- migration
    def _columns(self, table: str) -> set[str]:
        return {str(r[1]) for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def _add_column(self, table: str, name: str, ddl: str) -> None:
        if name not in self._columns(table):
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    def _migrate(self) -> None:
        # 删除审计只保留编号/类型/时间，不保留原文或模型理由中的原文引用。
        if "event_json" in self._columns("raw_event_deletions"):
            self.conn.execute("ALTER TABLE raw_event_deletions DROP COLUMN event_json")
            self.conn.execute("UPDATE raw_event_deletions SET reason=category")
        for row in self.conn.execute(
                "SELECT id,meta_json FROM summaries WHERE meta_json LIKE '%delete_events%'").fetchall():
            try:
                meta = json.loads(row["meta_json"])
            except (ValueError, TypeError):
                continue
            if isinstance(meta, dict) and "delete_events" in meta:
                meta.pop("delete_events")
                self.conn.execute("UPDATE summaries SET meta_json=? WHERE id=?",
                                  (json.dumps(meta, ensure_ascii=False), row["id"]))
        # 旧库无损补列；新库在 schema.sql 里已经包含这些列。
        self._add_column("companion_turns", "branch_id", "TEXT NOT NULL DEFAULT ''")
        self._add_column("companion_turns", "at_seq", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("summaries", "meta_json", "TEXT")
        self._add_column("summaries", "detail", "TEXT NOT NULL DEFAULT ''")
        self._add_column("branches", "fork_seq", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("branches", "fork_event_id", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("facts", "kind", "TEXT NOT NULL DEFAULT 'plot'")
        self._add_column("facts", "importance", "REAL NOT NULL DEFAULT 0.5")
        self._add_column("facts", "evidence_json", "TEXT")
        self._add_column("facts", "last_event_id", "INTEGER")
        self._add_column("characters", "traits", "TEXT")
        self._add_column("characters", "relationships_json", "TEXT")
        self._add_column("characters", "last_event_id", "INTEGER")
        for table in ("facts", "associations", "characters"):
            self._add_column(table, "last_seen_at", "REAL NOT NULL DEFAULT 0")
        # 复合遗忘时钟与“只统计模型引用”的命中语义。
        self._add_column("memory_turn_counters", "read_events", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("memory_turn_counters", "read_scenes", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("memory_usage", "last_hit_clock", "INTEGER")
        self.conn.execute(
            "UPDATE memory_usage SET last_hit_clock=last_hit_turn WHERE last_hit_clock IS NULL"
        )
        # 旧库第一次升级时，用已有事件补齐“已读进度”；之后由 add_event 增量维护。
        self.conn.execute(
            "UPDATE memory_turn_counters SET "
            "read_events=(SELECT COUNT(*) FROM events e JOIN cursors c "
            "ON c.game_id=e.game_id AND c.branch_id=e.branch_id "
            "WHERE e.game_id=memory_turn_counters.game_id "
            "AND e.branch_id=memory_turn_counters.branch_id AND e.seq<=c.last_seq), "
            "read_scenes=(SELECT COUNT(*) FROM events e JOIN cursors c "
            "ON c.game_id=e.game_id AND c.branch_id=e.branch_id "
            "WHERE e.game_id=memory_turn_counters.game_id "
            "AND e.branch_id=memory_turn_counters.branch_id AND e.kind='scene' AND e.seq<=c.last_seq) "
            "WHERE read_events=0 AND read_scenes=0"
        )
        # 旧版的 hits 来自“预筛选/工具结果被选中”，语义已改变。升级后一次性
        # 清空旧计数，之后只由模型 citations 重新累计。
        upgraded = self.conn.execute(
            "SELECT value FROM settings WHERE key='memory_usage_semantics'"
        ).fetchone()
        if not upgraded:
            self.conn.execute("DELETE FROM memory_usage")
            self.conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES('memory_usage_semantics','citations-v1')"
            )
        self.conn.execute(
            "INSERT OR IGNORE INTO character_versions(game_id, branch_id, name, aliases_json, "
            "profile, detail, traits, relationships_json, first_seen_seq, last_seen_seq, "
            "last_event_id, created_at) SELECT game_id, branch_id, name, aliases_json, "
            "COALESCE(profile,''), COALESCE(profile,''), traits, relationships_json, "
            "first_seen_seq, last_seen_seq, last_event_id, created_at FROM characters"
        )
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS associations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id TEXT NOT NULL,
                branch_id TEXT NOT NULL,
                source TEXT NOT NULL,
                relation TEXT NOT NULL,
                target TEXT NOT NULL,
                weight REAL NOT NULL DEFAULT 1.0,
                evidence_seq INTEGER NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (game_id, branch_id, source, relation, target)
            );
            CREATE TABLE IF NOT EXISTS memory_cursors (
                game_id TEXT NOT NULL,
                branch_id TEXT NOT NULL,
                last_event_id INTEGER NOT NULL DEFAULT 0,
                last_seq INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (game_id, branch_id)
            );
            """
        )

    # ------------------------------------------------------------------ FTS
    def _init_fts(self) -> bool:
        # 优先 trigram（适合中日文）；不支持时退回普通 FTS5。
        attempts = (
            "CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5("
            "text, speaker, game_id UNINDEXED, branch_id UNINDEXED, seq UNINDEXED, "
            "tokenize='trigram')",
            "CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5("
            "text, speaker, game_id UNINDEXED, branch_id UNINDEXED, seq UNINDEXED)",
        )
        for sql in attempts:
            try:
                self.conn.execute(sql)
                self._commit()
                break
            except sqlite3.Error as exc:
                log.debug("FTS5 init attempt failed: %s", exc)
        else:
            log.warning("SQLite FTS5 is unavailable; search will fall back to LIKE")
            self.memory_fts_enabled = False
            return False

        memory_attempts = (
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5("
            "text, kind UNINDEXED, ref_id UNINDEXED, game_id UNINDEXED, "
            "branch_id UNINDEXED, seq UNINDEXED, tokenize='trigram')",
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5("
            "text, kind UNINDEXED, ref_id UNINDEXED, game_id UNINDEXED, "
            "branch_id UNINDEXED, seq UNINDEXED)",
        )
        self.memory_fts_enabled = False
        for sql in memory_attempts:
            try:
                self.conn.execute(sql)
                self._commit()
                self.memory_fts_enabled = True
                break
            except sqlite3.Error as exc:
                log.debug("memory FTS init attempt failed: %s", exc)
        companion_attempts = (
            "CREATE VIRTUAL TABLE IF NOT EXISTS companion_fts USING fts5("
            "text, kind UNINDEXED, ref_id UNINDEXED, tokenize='trigram')",
            "CREATE VIRTUAL TABLE IF NOT EXISTS companion_fts USING fts5("
            "text, kind UNINDEXED, ref_id UNINDEXED)",
        )
        self.companion_fts_enabled = False
        for sql in companion_attempts:
            try:
                self.conn.execute(sql)
                self._commit()
                self.companion_fts_enabled = True
                break
            except sqlite3.Error as exc:
                log.debug("companion FTS init attempt failed: %s", exc)
        return True

    def _fts_add(self, text: str, kind: str, ref_id: int, game_id: str,
                 branch_id: str, seq: int) -> None:
        if not self.memory_fts_enabled or not text:
            return
        # 索引存在时写入失败必须交给上层事务回滚，不能静默推进整理游标。
        self.conn.execute(
            "DELETE FROM memory_fts WHERE kind=? AND ref_id=? AND game_id=? AND branch_id=?",
            (kind, ref_id, game_id, branch_id),
        )
        self.conn.execute(
            "INSERT INTO memory_fts(text, kind, ref_id, game_id, branch_id, seq) VALUES(?,?,?,?,?,?)",
            (text, kind, ref_id, game_id, branch_id, seq),
        )

    def _companion_fts_add(self, text: str, kind: str, ref_id: int) -> None:
        if not getattr(self, "companion_fts_enabled", False):
            return
        self.conn.execute(
            "DELETE FROM companion_fts WHERE kind=? AND ref_id=?", (kind, str(ref_id)),
        )
        if text:
            self.conn.execute(
                "INSERT INTO companion_fts(text, kind, ref_id) VALUES(?,?,?)",
                (text, kind, str(ref_id)),
            )

    # --------------------------------------------------------------- basics
    def ensure_game(self, game_id: str, title: str, engine: str) -> None:
        self.conn.execute(
            "INSERT INTO games(id, title, engine, created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO NOTHING",
            (game_id, title, engine, time.time()),
        )
        self._commit()

    def ensure_session(self, session_id: str, game_id: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO sessions(id, game_id, started_at) VALUES(?,?,?)",
            (session_id, game_id, time.time()),
        )
        self._commit()

    def ensure_branch(self, game_id: str, branch_key: str, parent_id: str | None = None) -> str:
        branch_key = branch_key or "main"
        bid = _branch_id(game_id, branch_key)
        fork_id, fork_seq = self.cursor(game_id, parent_id) if parent_id else (0, 0)
        if parent_id and not self.conn.execute(
            "SELECT 1 FROM branches WHERE id=? AND game_id=?", (parent_id, game_id)
        ).fetchone():
            raise ValueError("parent branch must belong to the same game")
        inserted = self.conn.execute(
            "INSERT OR IGNORE INTO branches(id, game_id, branch_key, parent_id, created_at, "
            "fork_event_id, fork_seq) VALUES(?,?,?,?,?,?,?)",
            (bid, game_id, branch_key, parent_id, time.time(), fork_id, fork_seq),
        )
        if inserted.rowcount and parent_id:
            self.conn.execute("INSERT INTO cursors VALUES(?,?,?,?,?)",
                              (game_id, bid, fork_id, fork_seq, time.time()))
            memory_id, memory_seq = self.memory_cursor(game_id, parent_id)
            self.conn.execute("INSERT INTO memory_cursors VALUES(?,?,?,?,?)",
                              (game_id, bid, min(memory_id, fork_id), min(memory_seq, fork_seq), time.time()))
        self._commit()
        return bid

    def branch_chain(self, branch_id: str) -> list[str]:
        rows = self.conn.execute(
            """
            WITH RECURSIVE chain(id, parent_id) AS (
                SELECT id, parent_id FROM branches WHERE id = ?
                UNION ALL
                SELECT b.id, b.parent_id FROM branches b JOIN chain c ON b.id = c.parent_id
            )
            SELECT id FROM chain
            """,
            (branch_id,),
        ).fetchall()
        return [str(r["id"]) for r in rows]

    def pin_cursor(self, game_id: str, branch_id: str, last_event_id: int, last_seq: int) -> None:
        """把一次回复的读取边界固定在触发时刻，避免等待模型时读到新台词。"""
        self._pinned[(game_id, branch_id)] = (int(last_event_id), int(last_seq))

    def cursor(self, game_id: str, branch_id: str) -> tuple[int, int]:
        pinned = self._pinned.get((game_id, branch_id))
        if pinned is not None:
            return pinned
        row = self.conn.execute(
            "SELECT last_event_id, last_seq FROM cursors WHERE game_id=? AND branch_id=?",
            (game_id, branch_id),
        ).fetchone()
        if not row:
            return 0, 0
        return int(row["last_event_id"]), int(row["last_seq"])

    def max_seq(self, game_id: str, branch_id: str) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM events WHERE game_id=? AND branch_id=?",
            (game_id, branch_id),
        ).fetchone()
        return int(row["m"]) if row else 0

    def memory_cursor(self, game_id: str, branch_id: str) -> tuple[int, int]:
        row = self.conn.execute(
            "SELECT last_event_id, last_seq FROM memory_cursors WHERE game_id=? AND branch_id=?",
            (game_id, branch_id),
        ).fetchone()
        return (int(row["last_event_id"]), int(row["last_seq"])) if row else (0, 0)

    def set_memory_cursor(
        self, game_id: str, branch_id: str, last_event_id: int, last_seq: int,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO memory_cursors(game_id, branch_id, last_event_id, last_seq, updated_at)
            VALUES(?,?,?,?,?)
            ON CONFLICT(game_id, branch_id) DO UPDATE SET
                last_event_id = MAX(last_event_id, excluded.last_event_id),
                last_seq = MAX(last_seq, excluded.last_seq),
                updated_at = excluded.updated_at
            """,
            (game_id, branch_id, last_event_id, last_seq, time.time()),
        )
        self._commit()

    def events_since_memory(self, game_id: str, branch_id: str, limit: int = 80) -> list[sqlite3.Row]:
        last_id, _ = self.memory_cursor(game_id, branch_id)
        scope, params = self._scope(game_id, branch_id, "seq", "id")
        return self.conn.execute(
            f"SELECT * FROM events WHERE {scope} AND id > ? "
            "AND kind IN ('line','choice','jump','scene','page_stable','end') "
            "ORDER BY id LIMIT ?", (*params, last_id, limit),
        ).fetchall()

    def raw_events_for_review(self, game_id, branch_id, limit=20):
        scope, params = self._scope(game_id, branch_id, "seq", "id")
        rows = self.conn.execute(
            f"SELECT * FROM events WHERE {scope} AND branch_id=? AND kind='line' "
            "AND lower(source) LIKE '%ocr%' "
            "AND id NOT IN (SELECT event_id FROM raw_event_reviews) ORDER BY id LIMIT ?",
            (*params, branch_id, limit),
        ).fetchall()
        return rows

    def mark_raw_events_reviewed(self, event_ids):
        self.conn.executemany("INSERT OR REPLACE INTO raw_event_reviews VALUES(?,?)",
                              [(ref, time.time()) for ref in event_ids])
        self._commit()

    def delete_raw_events(self, game_id, branch_id, requests, *, allowed_event_ids):
        """只执行整理模型已审阅的当前分支 OCR 原文清理；与记忆更新一起提交。"""
        with self.transaction():
            if requests and not self.retention_allowed(game_id, branch_id):
                raise ValueError("共享父路线的原文仍被其他路线引用，保留记录")
            ids = [item.get("id") for item in requests]
            if any(type(ref) is not int for ref in ids) or len(set(ids)) != len(ids):
                raise ValueError("原文删除 ID 必须是互不重复的整数")
            checked = []
            for item in requests:
                ref = item["id"]
                row = self.get_event(game_id, branch_id, ref) if ref in allowed_event_ids else None
                if (row is None or row["branch_id"] != branch_id or row["kind"] != "line"
                        or row["id"] > self.cursor(game_id, branch_id)[0]
                        or "ocr" not in row["source"].lower()):
                    raise ValueError("只能删除本次提供的当前分支已读 OCR 台词")
                if item.get("text") != row["text"]:
                    raise ValueError("删除请求必须逐字匹配原文")
                category, reason = item.get("category"), item.get("reason")
                if category not in {"ocr_error", "duplicate", "ui_noise"}:
                    raise ValueError("无效的原文清理类型")
                if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                    raise ValueError("原文清理必须给出明确理由")
                duplicate_of = item.get("duplicate_of")
                if category == "duplicate":
                    kept = (self.get_event(game_id, branch_id, duplicate_of)
                            if type(duplicate_of) is int and duplicate_of in allowed_event_ids else None)
                    if (kept is None or kept["id"] in ids or kept["branch_id"] != branch_id
                            or kept["kind"] != "line" or "ocr" not in kept["source"].lower()
                            or kept["session_id"] != row["session_id"]
                            or text_key(kept["speaker"] or "") != text_key(row["speaker"] or "")
                            or abs(kept["ts"] - row["ts"]) > 30
                            or not same_dialogue(kept["text"], row["text"])):
                        raise ValueError("重复原文必须指定本次提供且保留的有效台词 ID")
                elif duplicate_of is not None:
                    raise ValueError("只有重复类型可以指定 duplicate_of")
                if category != "duplicate":
                    # 完整句子里提到 UI 名称并不代表噪声；只接受整条由按钮组成，
                    # 或完全没有可读字母/汉字的记录。拿不准不删。
                    body = text_key(row["text"] or "")
                    ui_noise = bool(re.fullmatch(
                        r"(?:[A-Z]?(?:相机|暂离|快捷轮盘|跳过|自动播放|返回|确认|取消)){2,}", body))
                    unreadable = not any(c.isalpha() for c in body)
                    if not (ui_noise or (category == "ocr_error" and unreadable)):
                        raise ValueError("无法由代码确认原文错误，保留记录")
                checked.append((item, row))
            for item, row in checked:
                self.conn.execute(
                    "INSERT INTO raw_event_deletions(event_id,game_id,branch_id,reason,category,duplicate_of,created_at) VALUES(?,?,?,?,?,?,?)",
                    (row["id"], game_id, branch_id, item["category"], item["category"],
                     item.get("duplicate_of"), time.time()),
                )
            self._delete_memory_rows("events", ids)
        return ids

    def _commit(self) -> None:
        if not self._transaction_depth:
            self.conn.commit()

    def purge_ocr_events(self, game_id, branch_id, event_ids):
        """用户明确要求的直接清理；不存原文副本，失效派生记忆从干净原文重建。"""
        counts = {}
        with self.transaction():
            rows = [self.get_event(game_id, branch_id, ref) for ref in set(event_ids)]
            if any(r is None or r["branch_id"] != branch_id or r["kind"] != "line"
                   or "ocr" not in r["source"].lower() for r in rows):
                raise ValueError("只能清理指定分支当前可见的 OCR 台词")
            if not rows:
                return counts
            dirty_batches = [self.conn.execute(
                "SELECT from_event_id FROM memory_batches WHERE game_id=? AND branch_id=? "
                "AND from_event_id<=? AND to_event_id>=? ORDER BY from_event_id LIMIT 1",
                (game_id, branch_id, r["id"], r["id"])).fetchone() for r in rows]
            starts = [b[0] for b in dirty_batches if b]
            if starts:
                start_id = min(starts)
                previous = self.conn.execute(
                    "SELECT id,seq FROM events WHERE game_id=? AND branch_id=? AND id<? ORDER BY id DESC LIMIT 1",
                    (game_id, branch_id, start_id)).fetchone()
                previous_id, previous_seq = tuple(previous) if previous else (0, 0)
                # 后续累计档案和摘要可能引用旧摘要，必须一起失效，不能只删直接引用。
                for table, column in (("summaries", "to_seq"), ("facts", "last_seen_seq"),
                        ("associations", "evidence_seq"), ("relationships", "evidence_seq"),
                        ("character_versions", "last_seen_seq"), ("memory_batches", "to_event_id")):
                    threshold = previous_id if table == "memory_batches" else previous_seq
                    ids = [r[0] for r in self.conn.execute(
                        f"SELECT id FROM {table} WHERE game_id=? AND branch_id=? AND {column}>?",
                        (game_id, branch_id, threshold))]
                    self._delete_memory_rows(table, ids)
                    counts[table] = len(ids)
                changed = self.conn.execute(
                    "SELECT id,name FROM characters WHERE game_id=? AND branch_id=? AND last_seen_seq>?",
                    (game_id, branch_id, previous_seq)).fetchall()
                for character in changed:
                    old = self.conn.execute(
                        "SELECT * FROM character_versions WHERE game_id=? AND branch_id=? AND name=? "
                        "ORDER BY last_seen_seq DESC LIMIT 1", (game_id, branch_id, character["name"])).fetchone()
                    if old is None:
                        self._delete_memory_rows("characters", [character["id"]])
                    else:
                        fields = ("aliases_json", "profile", "traits", "relationships_json",
                                  "first_seen_seq", "last_seen_seq", "last_event_id")
                        self.conn.execute("UPDATE characters SET " + ",".join(f"{f}=?" for f in fields) + " WHERE id=?",
                                          (*[old[f] for f in fields], character["id"]))
                        self._fts_add(old["name"] + "\n" + old["profile"] + "\n" + old["detail"],
                                      "character", character["id"], game_id, branch_id, old["last_seen_seq"])
                counts["characters_restored_or_removed"] = len(changed)
                # 常规 set_memory_cursor 只能前进；清理污染批次才允许显式回退整理水位。
                self.conn.execute("UPDATE memory_cursors SET last_event_id=?,last_seq=?,updated_at=? "
                                  "WHERE game_id=? AND branch_id=?",
                                  (previous_id, previous_seq, time.time(), game_id, branch_id))
                counts["rebuild_after_event_id"] = previous_id
            ids = [r["id"] for r in rows]
            seqs = {r["seq"] for r in rows}
            predictions = [r["id"] for r in self.conn.execute(
                "SELECT id,evidence_json,made_at_seq FROM predictions WHERE game_id=? AND branch_id=?",
                (game_id, branch_id)) if set(json.loads(r["evidence_json"] or "[]")) & set(ids)
                or r["made_at_seq"] in seqs]
            self._delete_memory_rows("predictions", predictions)
            counts["predictions"] = len(predictions)
            counts.update(self.purge_ocr_reactions(game_id, branch_id, seqs))
            self._delete_memory_rows("events", ids)
            self.conn.executemany("DELETE FROM raw_event_reviews WHERE event_id=?", [(ref,) for ref in ids])
            self.conn.executemany("DELETE FROM raw_event_deletions WHERE event_id=?", [(ref,) for ref in ids])
            counts["events"] = len(ids)
        return counts

    def purge_ocr_reactions(self, game_id, branch_id, seqs):
        """移除基于已删噪声自动生成的回复；玩家提问及其回答保留。"""
        with self.transaction():
            reactions = [r for r in self.conn.execute(
                "SELECT id,say,at_seq FROM reactions WHERE game_id=? AND branch_id=? AND trigger<>'user'",
                (game_id, branch_id)) if r["at_seq"] in seqs]
            turn_ids = []
            for reaction in reactions:
                turn_ids.extend(r[0] for r in self.conn.execute(
                    "SELECT id FROM companion_turns WHERE game_id=? AND branch_id=? AND role='pet' "
                    "AND at_seq=? AND text=?", (game_id, branch_id, reaction["at_seq"], reaction["say"])))
            self._delete_memory_rows("reactions", [r["id"] for r in reactions])
            for ref in set(turn_ids):
                self._companion_fts_add("", "turn", ref)
                self.conn.execute("DELETE FROM companion_turns WHERE id=?", (ref,))
        return {"automatic_reactions": len(reactions), "automatic_pet_turns": len(set(turn_ids))}

    @contextmanager
    def transaction(self):
        # 所有记忆写入、索引和游标一起提交，失败则整批回滚。
        if self._transaction_depth == 0:
            # 在任何批次写入前先拿到写权；模型调用发生在此范围之外，
            # 因而不会一边等网络一边阻塞 live 采集。
            self.conn.execute("BEGIN IMMEDIATE")
            self._transaction_depth = 1
            try:
                yield
            except BaseException:
                self.conn.rollback()
                raise
            else:
                self.conn.commit()
            finally:
                self._transaction_depth = 0
            return
        name = f"memory_{self._transaction_depth}"
        self.conn.execute(f"SAVEPOINT {name}")
        self._transaction_depth += 1
        try:
            yield
        except BaseException:
            self.conn.execute(f"ROLLBACK TO {name}")
            raise
        finally:
            self.conn.execute(f"RELEASE {name}")
            self._transaction_depth -= 1
        self._commit()

    def _scope(self, game_id: str, branch_id: str, seq_column: str,
               id_column: str | None = None) -> tuple[str, list]:
        event_cap, seq_cap = self.cursor(game_id, branch_id)
        clauses, params, visited = [], [game_id], set()
        while branch_id and branch_id not in visited:
            visited.add(branch_id)
            row = self.conn.execute(
                "SELECT * FROM branches WHERE game_id=? AND id=?", (game_id, branch_id)
            ).fetchone()
            if not row:
                break
            clause = f"(branch_id=? AND {seq_column}<=?"
            params.extend([branch_id, seq_cap])
            if id_column:
                clause += f" AND {id_column}<=?"
                params.append(event_cap)
            clauses.append(clause + ")")
            # 父分支在分叉后继续游玩，也不能把另一条路线的未来带进来。
            seq_cap = min(seq_cap, row["fork_seq"])
            event_cap = min(event_cap, row["fork_event_id"])
            branch_id = row["parent_id"]
        return "game_id=? AND (" + (" OR ".join(clauses) or "0") + ")", params

    def record_memory_batch(self, game_id, branch_id, first_id, last_id, input_tokens, output_tokens):
        self.conn.execute(
            "INSERT INTO memory_batches(game_id,branch_id,from_event_id,to_event_id,"
            "input_tokens,output_tokens,created_at) VALUES(?,?,?,?,?,?,?)",
            (game_id, branch_id, first_id, last_id, input_tokens, output_tokens, time.time()),
        )
        self._commit()

    # ---------------------------------------------------------------- writes
    def _bump_read_progress(self, game_id: str, branch_id: str,
                            events: int = 1, scenes: int = 0) -> None:
        """已读事件是独立于回复轮数的衰减时钟；只增不减。"""
        self.conn.execute(
            "INSERT INTO memory_turn_counters(game_id,branch_id,turns,read_events,read_scenes) "
            "VALUES(?,?,0,?,?) ON CONFLICT(game_id,branch_id) DO UPDATE SET "
            "read_events=read_events+excluded.read_events, "
            "read_scenes=read_scenes+excluded.read_scenes",
            (game_id, branch_id, max(0, int(events)), max(0, int(scenes))),
        )

    def add_event(self, event: GameEvent, parent_branch: str | None = None) -> int | None:
        """写入事件；重复 seq 或连续相似 OCR 台词返回 None。"""
        if event.kind == "line" and "ocr" in event.source.lower():
            if not DialogueLayout.load("zzz" if event.game_id == "zzz" else "generic").valid_speaker(event.speaker or ""):
                return None
        self.ensure_game(event.game_id, event.game_id, event.source)
        self.ensure_session(event.session_id, event.game_id)
        branch_key = event.branch_key or "main"
        branch_id = self.ensure_branch(event.game_id, branch_key, parent_branch)
        seq = event.seq if event.seq is not None else self.max_seq(event.game_id, branch_id) + 1
        pruned = self.conn.execute(
            "SELECT pruned_seq FROM retention_cursors WHERE game_id=? AND branch_id=?",
            (event.game_id, branch_id),
        ).fetchone()
        if pruned and seq <= pruned[0]:
            return None
        if self.conn.execute("SELECT 1 FROM pruned_event_ranges WHERE game_id=? AND branch_id=? AND ? BETWEEN from_seq AND to_seq",
                             (event.game_id, branch_id, seq)).fetchone():
            return None

        if event.kind == "line" and "ocr" in event.source.lower():
            # 不依赖采集进程的内存状态：重启/两个采集器写入不同 seq 也只记一次。
            # 只查当前分支、当前游标内的上一句，不能拿未来或其他分支的台词去重。
            _, cursor_seq = self.cursor(event.game_id, branch_id)
            previous = self.conn.execute(
                "SELECT text, source FROM events WHERE game_id=? AND branch_id=? "
                "AND kind='line' AND seq<=? ORDER BY seq DESC LIMIT 1",
                (event.game_id, branch_id, min(seq, cursor_seq)),
            ).fetchone()
            if (previous and "ocr" in previous["source"].lower()
                    and same_dialogue(previous["text"], event.text)):
                return None

        try:
            cur = self.conn.execute(
                """
                INSERT INTO events(
                    game_id, session_id, branch_id, seq, ts, source, kind,
                    speaker, text, text_hash, scene_label, page_no,
                    choices_json, sprites_json, bg, bgm, waiting_input, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    event.game_id,
                    event.session_id,
                    branch_id,
                    seq,
                    event.ts,
                    event.source,
                    event.kind,
                    event.speaker,
                    event.text,
                    event.text_hash,
                    event.scene_label,
                    event.page_no,
                    json.dumps(event.choices, ensure_ascii=False) if event.choices else None,
                    json.dumps(event.sprites, ensure_ascii=False) if event.sprites else None,
                    event.bg,
                    event.bgm,
                    None if event.waiting_input is None else int(event.waiting_input),
                    time.time(),
                ),
            )
        except sqlite3.IntegrityError:
            log.debug("duplicate event ignored: %s seq=%s", event.game_id, seq)
            if not self._transaction_depth:
                # 失败的 INSERT 仍会留下
                # SQLite 隐式写事务；必须回滚，否则这个“正常重复”会长期锁库。
                self.conn.rollback()
            return None

        event_id = int(cur.lastrowid)
        self._bump_read_progress(event.game_id, branch_id, 1, 1 if event.kind == "scene" else 0)
        self.conn.execute(
            """
            INSERT INTO cursors(game_id, branch_id, last_event_id, last_seq, updated_at)
            VALUES(?,?,?,?,?)
            ON CONFLICT(game_id, branch_id) DO UPDATE SET
                last_event_id = MAX(last_event_id, excluded.last_event_id),
                last_seq = MAX(last_seq, excluded.last_seq),
                updated_at = excluded.updated_at
            """,
            (event.game_id, branch_id, event_id, seq, time.time()),
        )
        if self.fts_enabled and event.is_line:
            try:
                self.conn.execute(
                    "INSERT INTO events_fts(rowid, text, speaker, game_id, branch_id, seq) "
                    "VALUES(?,?,?,?,?,?)",
                    (event_id, event.text, event.speaker, event.game_id, branch_id, seq),
                )
            except sqlite3.Error as exc:
                log.debug("FTS insert failed: %s", exc)
        self._commit()
        return event_id

    def add_events(self, events: Iterable[GameEvent]) -> list[int]:
        ids: list[int] = []
        for event in events:
            event_id = self.add_event(event)
            if event_id is not None:
                ids.append(event_id)
        return ids

    def add_summary(
        self, game_id: str, branch_id: str, level: str,
        from_seq: int, to_seq: int, text: str, tokens: int = 0,
        meta_json: str | None = None,
        detail: str = "",
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO summaries(game_id, branch_id, level, from_seq, to_seq, text, "
            "meta_json, tokens, created_at, detail) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (game_id, branch_id, level, from_seq, to_seq, text, meta_json, tokens, time.time(), detail or text),
        )
        summary_id = int(cur.lastrowid)
        self._fts_add(text, "summary", summary_id, game_id, branch_id, to_seq)
        self._commit()
        return summary_id

    def add_fact(
        self, game_id: str, branch_id: str, subject: str, content: str,
        first_seen_seq: int, last_seen_seq: int | None = None, confidence: float = 0.7,
        *, kind: str = "plot", importance: float = 0.5,
        evidence: list[int] | None = None, last_event_id: int | None = None,
    ) -> int:
        last_seen = last_seen_seq if last_seen_seq is not None else first_seen_seq
        scope, params = self._fact_scope(game_id, branch_id)
        existing = self.conn.execute(
            f"SELECT id FROM facts WHERE {scope} AND branch_id=? AND subject=? AND content=?",
            (*params, branch_id, subject, content),
        ).fetchone()
        evidence_json = json.dumps(evidence or [], ensure_ascii=False)
        if existing:
            self.conn.execute("UPDATE facts SET last_seen_at=? WHERE id=?",
                              (time.time(), existing["id"]))
            self._commit()
            return int(existing["id"])

        cur = self.conn.execute(
            "INSERT INTO facts(game_id, branch_id, subject, kind, content, confidence, "
            "importance, evidence_json, first_seen_seq, last_seen_seq, last_event_id, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (game_id, branch_id, subject, kind, content, confidence, importance,
             evidence_json, first_seen_seq, last_seen, last_event_id, time.time()),
        )
        fact_id = int(cur.lastrowid)
        self._fts_add(content, "fact", fact_id, game_id, branch_id, last_seen)
        self._commit()
        return fact_id

    def upsert_character(
        self, game_id: str, branch_id: str, name: str,
        profile: str = "", aliases: list[str] | None = None, seq: int = 0,
        *, traits: str = "", relationships: list[dict] | None = None,
        last_event_id: int | None = None,
        detail: str = "",
    ) -> None:
        previous = next((r for r in self.all_characters(game_id, branch_id)
                         if r["name"] == name), None)
        if previous:
            aliases = list(dict.fromkeys(json.loads(previous["aliases_json"] or "[]") + (aliases or [])))
            profile = profile or previous["profile"]
            detail = detail or previous["detail"]
            traits = traits or previous["traits"]
            old_rels = json.loads(previous["relationships_json"] or "[]")
            by_target = {r["target"]: r for r in old_rels + (relationships or [])}
            relationships = list(by_target.values())
        aliases_json = json.dumps(aliases, ensure_ascii=False) if aliases else None
        relationships_json = (
            json.dumps(relationships, ensure_ascii=False) if relationships else None
        )
        self.conn.execute(
            """
            INSERT INTO characters(game_id, branch_id, name, aliases_json, profile, traits,
                                   relationships_json, first_seen_seq, last_seen_seq,
                                   last_event_id, created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(game_id, branch_id, name) DO UPDATE SET
                profile = CASE WHEN excluded.profile <> '' THEN excluded.profile ELSE profile END,
                traits = CASE WHEN excluded.traits <> '' THEN excluded.traits ELSE traits END,
                aliases_json = COALESCE(excluded.aliases_json, aliases_json),
                relationships_json = COALESCE(excluded.relationships_json, relationships_json),
                last_seen_seq = MAX(last_seen_seq, excluded.last_seen_seq),
                last_event_id = COALESCE(excluded.last_event_id, last_event_id)
            """,
            (game_id, branch_id, name, aliases_json, profile, traits, relationships_json,
             seq, seq, last_event_id, time.time()),
        )
        row = self.conn.execute(
            "SELECT id FROM characters WHERE game_id=? AND branch_id=? AND name=?",
            (game_id, branch_id, name),
        ).fetchone()
        if row:
            self.conn.execute("UPDATE characters SET last_seen_at=? WHERE id=?",
                              (time.time(), row["id"]))
            self._fts_add(
                "\n".join(x for x in (name, profile, traits) if x),
                "character", int(row["id"]), game_id, branch_id, seq,
            )
        self.conn.execute(
            "INSERT OR IGNORE INTO character_versions(game_id, branch_id, name, aliases_json, "
            "profile, detail, traits, relationships_json, first_seen_seq, last_seen_seq, "
            "last_event_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (game_id, branch_id, name, aliases_json, profile, detail or profile, traits,
             relationships_json, previous["first_seen_seq"] if previous else seq, seq,
             last_event_id, time.time()),
        )
        self._commit()

    def add_relationship(
        self, game_id: str, branch_id: str, a: str, b: str, label: str, evidence_seq: int,
    ) -> None:
        existing = self.conn.execute(
            "SELECT id FROM relationships WHERE game_id=? AND branch_id=? AND a=? AND b=? AND label=?",
            (game_id, branch_id, a, b, label),
        ).fetchone()
        if existing:
            self.conn.execute(
                "UPDATE relationships SET evidence_seq=MIN(evidence_seq, ?) WHERE id=?",
                (evidence_seq, int(existing["id"])),
            )
        else:
            self.conn.execute(
                "INSERT INTO relationships(game_id, branch_id, a, b, label, evidence_seq, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (game_id, branch_id, a, b, label, evidence_seq, time.time()),
            )
        self._commit()

    def add_association(
        self, game_id: str, branch_id: str, source: str, relation: str,
        target: str, evidence_seq: int, weight: float = 1.0,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO associations(game_id, branch_id, source, relation, target,
                                     weight, evidence_seq, created_at)
            VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(game_id, branch_id, source, relation, target) DO UPDATE SET
                weight = MAX(weight, excluded.weight),
                last_seen_at = excluded.created_at,
                evidence_seq = MIN(evidence_seq, excluded.evidence_seq)
            """,
            (game_id, branch_id, source, relation, target, weight, evidence_seq, time.time()),
        )
        self._commit()

    def add_prediction(
        self, game_id: str, branch_id: str, text: str, confidence: float,
        evidence: list[int] | None, made_at_seq: int,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO predictions(game_id, branch_id, text, confidence, evidence_json, "
            "made_at_seq, outcome, created_at) VALUES(?,?,?,?,?,?, 'open', ?)",
            (game_id, branch_id, text, confidence,
             json.dumps(evidence or [], ensure_ascii=False), made_at_seq, time.time()),
        )
        self._commit()
        return int(cur.lastrowid)

    def resolve_prediction(
        self, prediction_id: int, outcome: str, resolved_at_seq: int, resolution: str = "",
    ) -> None:
        if outcome not in {"hit", "miss", "partial"}:
            raise ValueError("outcome must be hit, miss or partial")
        self.conn.execute(
            "UPDATE predictions SET outcome=?, resolved_at_seq=?, resolution=? WHERE id=?",
            (outcome, resolved_at_seq, resolution, prediction_id),
        )
        self._commit()

    def add_reaction(
        self, game_id: str, branch_id: str, trigger: str, say: str,
        emotion: str | None, at_seq: int,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO reactions(game_id, branch_id, trigger, say, emotion, at_seq, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (game_id, branch_id, trigger, say, emotion, at_seq, time.time()),
        )
        self._commit()
        return int(cur.lastrowid)

    # ---------------------------------------------------------------- reads
    def recent_events(self, game_id, branch_id, limit=50, kinds=None):
        scope, params = self._scope(game_id, branch_id, "seq", "id")
        if kinds:
            scope += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
            params.extend(sorted(kinds))
        rows = self.conn.execute(
            f"SELECT * FROM events WHERE {scope} ORDER BY id DESC LIMIT ?", (*params, limit)
        ).fetchall()
        return list(reversed(rows))

    # ------------------------------------------------------ companion memory
    def add_companion_turn(
        self, turn_id: str, role: str, text: str, *, game_id: str = "",
        branch_id: str = "", at_seq: int = 0, ordinal: int = 0,
    ) -> int | None:
        """Persist one user/pet utterance; repeated stream drains are idempotent."""
        if role not in {"user", "pet"} or not str(text).strip():
            return None
        text = str(text).strip()[:6000]
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO companion_turns(turn_id,role,ordinal,game_id,branch_id,at_seq,text,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)", (turn_id, role, ordinal, game_id, branch_id, at_seq, text, time.time()),
        )
        if cur.rowcount == 0:
            row = self.conn.execute(
                "SELECT id FROM companion_turns WHERE turn_id=? AND role=? AND ordinal=?",
                (turn_id, role, ordinal),
            ).fetchone()
            # INSERT OR IGNORE 即使未插入也可能开启隐式事务；返回前必须释放，
            # 否则后续 BEGIN IMMEDIATE 会报 transaction within a transaction。
            self._commit()
            return int(row["id"]) if row else None
        turn_row_id = int(cur.lastrowid)
        self._companion_fts_add(text, "turn", turn_row_id)
        self._commit()
        return turn_row_id

    def companion_cursor(self) -> tuple[int, float]:
        row = self.conn.execute(
            "SELECT last_turn_id,last_attempt_at FROM companion_memory_cursor WHERE id=1"
        ).fetchone()
        return (int(row["last_turn_id"]), float(row["last_attempt_at"])) if row else (0, 0.0)

    def mark_companion_attempt(self) -> None:
        self.conn.execute(
            "INSERT INTO companion_memory_cursor(id,last_turn_id,last_attempt_at,updated_at) "
            "VALUES(1,0,?,?) ON CONFLICT(id) DO UPDATE SET last_attempt_at=excluded.last_attempt_at",
            (time.time(), time.time()),
        )
        self._commit()

    def companion_turns_since(self, last_turn_id: int, limit: int = 40) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM companion_turns WHERE id>? ORDER BY id LIMIT ?",
            (last_turn_id, max(1, min(int(limit), 200))),
        ).fetchall()

    def advance_companion_cursor(self, last_turn_id: int) -> None:
        now = time.time()
        self.conn.execute(
            "INSERT INTO companion_memory_cursor(id,last_turn_id,last_attempt_at,updated_at) "
            "VALUES(1,?,0,?) ON CONFLICT(id) DO UPDATE SET "
            "last_turn_id=MAX(last_turn_id,excluded.last_turn_id),updated_at=excluded.updated_at",
            (int(last_turn_id), now),
        )
        self._commit()

    def upsert_companion_memory(
        self, category: str, memory_key: str, content: str, *,
        importance: float = 0.5, source_turn_ids: list[int] | None = None,
        action: str = "upsert",
    ) -> int | None:
        category = str(category).strip().lower()[:32]
        memory_key = " ".join(str(memory_key).split())[:80]
        content = " ".join(str(content).split())[:320]
        if category not in {"preference", "identity", "project", "relationship", "other"}:
            return None
        if not memory_key or action not in {"upsert", "delete"}:
            return None
        key = memory_key.casefold()
        ids = [int(x) for x in (source_turn_ids or []) if isinstance(x, int) and x > 0][:24]
        source_json = json.dumps(ids, ensure_ascii=False)
        now = time.time()
        row = self.conn.execute(
            "SELECT * FROM companion_memories WHERE category=? AND memory_key=?",
            (category, key),
        ).fetchone()
        with self.transaction():
            if action == "delete":
                if not row or not row["active"]:
                    return None
                self.conn.execute(
                    "INSERT INTO companion_memory_history(memory_id,action,old_content,new_content,"
                    "source_turn_ids_json,created_at) VALUES(?,?,?,?,?,?)",
                    (row["id"], "delete", row["content"], "", source_json, now),
                )
                self.conn.execute("UPDATE companion_memories SET active=0,updated_at=? WHERE id=?",
                                  (now, row["id"]))
                self._companion_fts_add("", "memory", int(row["id"]))
                return int(row["id"])
            if not content:
                return None
            importance = min(1.0, max(0.0, float(importance)))
            if row:
                memory_id = int(row["id"])
                old_content = str(row["content"] or "")
                changed = old_content != content or not row["active"]
                if changed:
                    self.conn.execute(
                        "INSERT INTO companion_memory_history(memory_id,action,old_content,new_content,"
                        "source_turn_ids_json,created_at) VALUES(?,?,?,?,?,?)",
                        (memory_id, "update", old_content, content, source_json, now),
                    )
                self.conn.execute(
                    "UPDATE companion_memories SET content=?,importance=?,source_turn_ids_json=?,"
                    "active=1,updated_at=? WHERE id=?",
                    (content, importance, source_json, now, memory_id),
                )
            else:
                cur = self.conn.execute(
                    "INSERT INTO companion_memories(category,memory_key,content,importance,"
                    "source_turn_ids_json,active,created_at,updated_at) VALUES(?,?,?,?,?,1,?,?)",
                    (category, key, content, importance, source_json, now, now),
                )
                memory_id = int(cur.lastrowid)
                self.conn.execute(
                    "INSERT INTO companion_memory_history(memory_id,action,old_content,new_content,"
                    "source_turn_ids_json,created_at) VALUES(?,?,?,?,?,?)",
                    (memory_id, "create", "", content, source_json, now),
                )
            self._companion_fts_add(f"{category} {key} {content}", "memory", memory_id)
            return memory_id

    def companion_context(
        self, query: str = "", *, game_id: str = "", branch_id: str = "",
        memory_limit: int = 4, recent_limit: int = 4, exclude_turn_id: str = "",
    ) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
        """Retrieve a tiny cross-game player profile and recent conversational turns."""
        terms = self._terms(query)
        score, weights = self._score_sql("memory_key || ' ' || content", terms)
        # 先按相关性排完整档案，再取少量结果，避免旧记忆被最近500条截断。
        memories = self.conn.execute(
            f"SELECT *, ({score}) AS relevance FROM companion_memories WHERE active=1 "
            "ORDER BY relevance DESC,importance DESC,updated_at DESC LIMIT ?",
            (*weights, max(0, min(memory_limit, 8))),
        ).fetchall()
        turns = self.conn.execute(
            "SELECT * FROM companion_turns WHERE game_id=? AND branch_id=? AND at_seq<=? AND turn_id!=? "
            "ORDER BY id DESC LIMIT ?",
            (game_id, branch_id, self.cursor(game_id, branch_id)[1], exclude_turn_id,
             max(0, min(recent_limit, 8))),
        ).fetchall()
        return memories, list(reversed(turns))

    def companion_memories(self, *, active_only: bool = False, limit: int = 500) -> list[sqlite3.Row]:
        where = "WHERE active=1" if active_only else ""
        return self.conn.execute(
            f"SELECT * FROM companion_memories {where} ORDER BY active DESC,importance DESC,updated_at DESC LIMIT ?",
            (max(1, min(int(limit), 2000)),),
        ).fetchall()

    def companion_memory_history(self, memory_id: int, limit: int = 100) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM companion_memory_history WHERE memory_id=? ORDER BY id DESC LIMIT ?",
            (int(memory_id), max(1, min(int(limit), 500))),
        ).fetchall()

    @staticmethod
    def _terms(query: str) -> list[str]:
        # 中文整句不能直接拿去 LIKE；双字片段可命中人名、物品和地点。
        words = re.findall(r"[a-zA-Z0-9_]+|[\u3040-\u30ff\u3400-\u9fff]+", query.casefold()[:160])
        terms = []
        for word in words:
            terms.append(word)
            if len(word) > 2 and not word.isascii():
                terms.extend(word[i:i+2] for i in range(len(word)-1))
        return list(dict.fromkeys(terms))[:48]

    @staticmethod
    def _matches_sql(columns, terms):
        clauses, params = [], []
        for term in terms:
            for column in columns:
                clauses.append(f"instr(lower(COALESCE({column},'')),?)>0")
                params.append(term)
        return "(" + (" OR ".join(clauses) or "0") + ")", params

    @staticmethod
    def _score_sql(expression, terms):
        return " + ".join(f"CASE WHEN instr(lower(COALESCE({expression},'')),?)>0 THEN {len(t)} ELSE 0 END"
                          for t in terms) or "0", list(terms)

    def search(self, game_id, branch_id, query, limit=10, offset=0):
        scope, params = self._scope(game_id, branch_id, "seq", "id")
        terms = self._terms(query)
        match, values = self._matches_sql(["text", "speaker"], terms)
        score, weights = self._score_sql("COALESCE(speaker,'') || COALESCE(text,'')", terms)
        rows = self.conn.execute(
            f"SELECT *, ({score}) AS relevance FROM events WHERE {scope} AND {match} "
            "ORDER BY relevance DESC, id DESC LIMIT ? OFFSET ?",
            (*weights, *params, *values, max(1, min(int(limit), 50)), max(0, int(offset))),
        ).fetchall()
        return rows

    def get_event(self, game_id, branch_id, event_id):
        scope, params = self._scope(game_id, branch_id, "seq")
        return self.conn.execute(
            f"SELECT * FROM events WHERE {scope} AND id=?",
            (*params, int(event_id)),
        ).fetchone()

    def event_for_seq(self, game_id, branch_id, seq):
        scope, params = self._scope(game_id, branch_id, "seq")
        return self.conn.execute(
            f"SELECT * FROM events WHERE {scope} AND seq=?",
            (*params, int(seq)),
        ).fetchone()

    def events_range(self, game_id, branch_id, from_seq=0, to_seq=None,
                     offset=0, limit=30):
        scope, params = self._scope(game_id, branch_id, "seq")
        if to_seq is None:
            to_seq = self.cursor(game_id, branch_id)[1]
        return self.conn.execute(
            f"SELECT * FROM events WHERE {scope} AND seq>=? AND seq<=? "
            "ORDER BY seq, id LIMIT ? OFFSET ?",
            (*params, max(0, int(from_seq)), int(to_seq),
             max(1, min(int(limit), 50)), max(0, int(offset))),
        ).fetchall()

    def timeline(self, game_id, branch_id, around_seq=None, before=15, after=15):
        if around_seq is None:
            around_seq = self.cursor(game_id, branch_id)[1]
        around_seq = max(0, int(around_seq))
        return self.events_range(
            game_id, branch_id,
            from_seq=max(0, around_seq - max(0, int(before))),
            to_seq=around_seq + max(0, int(after)),
            limit=max(1, int(before) + int(after) + 1),
        )

    def context_summaries(self, game_id, branch_id, limit=6):
        return self.latest_summaries(game_id, branch_id, limit)

    def latest_summaries(self, game_id, branch_id, limit=2, level=None):
        scope, params = self._scope(game_id, branch_id, "to_seq")
        if level:
            scope += " AND level=?"
            params.append(level)
        return self.conn.execute(
            f"SELECT * FROM summaries WHERE {scope} ORDER BY to_seq DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()

    def latest_summary(self, game_id, branch_id, level=None):
        rows = self.latest_summaries(game_id, branch_id, 1, level)
        return rows[0] if rows else None

    def summaries_since(self, game_id, branch_id, level, after_seq, limit=10):
        scope, params = self._scope(game_id, branch_id, "to_seq")
        return self.conn.execute(
            f"SELECT * FROM summaries WHERE {scope} AND level=? AND to_seq>? "
            "ORDER BY to_seq, id LIMIT ?", (*params, level, after_seq, limit),
        ).fetchall()

    def context_facts(self, game_id, branch_id, limit=12):
        scope, params = self._fact_scope(game_id, branch_id)
        return self.conn.execute(
            f"SELECT * FROM facts WHERE {scope} ORDER BY importance DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()

    def all_characters(self, game_id, branch_id, limit=1000):
        scope, params = self._scope(game_id, branch_id, "last_seen_seq")
        # 先过滤可见版本，再按名字取最新版，回退不会看到新设定。
        return self.conn.execute(
            "SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY name "
            "ORDER BY last_seen_seq DESC, id DESC) AS version_rank "
            f"FROM character_versions WHERE {scope}) WHERE version_rank=1 "
            "ORDER BY last_seen_seq DESC, id DESC LIMIT ?", (*params, limit),
        ).fetchall()

    def characters_for_names(self, game_id, branch_id, names, limit=4):
        wanted = {n.casefold() for n in names if n}
        return [r for r in self.all_characters(game_id, branch_id)
                if any(str(n).casefold() in wanted for n in
                       [r["name"], *json.loads(r["aliases_json"] or "[]")])][:limit]

    def facts_for_subjects(self, game_id, branch_id, subjects, limit=6):
        if not subjects:
            return []
        scope, params = self._fact_scope(game_id, branch_id)
        ph = ",".join("?" for _ in subjects)
        return self.conn.execute(
            f"SELECT * FROM facts WHERE {scope} AND subject IN ({ph}) "
            "ORDER BY importance DESC, id DESC LIMIT ?", (*params, *sorted(subjects), limit),
        ).fetchall()

    def _fact_scope(self, game_id, branch_id):
        scope, params = self._scope(game_id, branch_id, "last_seen_seq")
        revisions, values = self._scope(game_id, branch_id, "evidence_seq")
        return scope + f" AND id NOT IN (SELECT fact_id FROM fact_supersessions WHERE {revisions})", params + values

    def supersede_fact(self, game_id, branch_id, old_id, new_id, seq):
        scope, params = self._fact_scope(game_id, branch_id)
        if not self.conn.execute(f"SELECT 1 FROM facts WHERE {scope} AND id=?", (*params, old_id)).fetchone():
            raise ValueError("superseded fact must be visible in the selected game and branch")
        if old_id == new_id:
            return
        if not self.conn.execute(
            "SELECT 1 FROM facts WHERE game_id=? AND branch_id=? AND id=? AND last_seen_seq<=?",
            (game_id, branch_id, new_id, seq),
        ).fetchone():
            raise ValueError("replacement fact must belong to the selected game and branch")
        self.conn.execute(
            "INSERT INTO fact_supersessions VALUES(?,?,?,?,?)", (game_id, branch_id, old_id, new_id, seq)
        )
        self._commit()

    def associations_for(self, game_id, branch_id, names, limit=6):
        if not names:
            return []
        scope, params = self._scope(game_id, branch_id, "evidence_seq")
        ph = ",".join("?" for _ in names)
        return self.conn.execute(
            f"SELECT * FROM associations WHERE {scope} AND (source IN ({ph}) OR target IN ({ph})) "
            "ORDER BY weight DESC, id DESC LIMIT ?", (*params, *sorted(names), *sorted(names), limit),
        ).fetchall()

    def associative_recall(self, game_id, branch_id, query, limit=6, hops=2):
        terms = self._terms(query)
        scope, params = self._scope(game_id, branch_id, "evidence_seq")
        match, values = self._matches_sql(["source", "target"], terms)
        links = list(self.conn.execute(
            f"SELECT * FROM associations WHERE {scope} AND {match} "
            "ORDER BY weight DESC, id DESC LIMIT ?", (*params, *values, limit),
        ).fetchall())
        names = {r["name"] for r in self.all_characters(game_id, branch_id)
                 if any(str(n) in query for n in [r["name"], *json.loads(r["aliases_json"] or "[]")])}
        seen = {r["id"] for r in links}
        for _ in range(max(0, min(hops, 2))):
            names.update(x for r in links for x in (r["source"], r["target"]))
            for row in self.associations_for(game_id, branch_id, names, limit):
                if row["id"] not in seen and len(links) < limit:
                    links.append(row)
                    seen.add(row["id"])
        names.update(x for r in links for x in (r["source"], r["target"]))
        hits = self.search_memory(game_id, branch_id, query, limit)
        for name in sorted(names)[:limit]:
            hits.extend(self.search_memory(game_id, branch_id, name, limit))
        unique = {(r["kind"], r["ref_id"]): r for r in hits}
        return list(unique.values())[:limit], links

    def search_memory(self, game_id, branch_id, query, limit=6, offset=0):
        terms = self._terms(query)
        if not terms:
            return []
        fetch = max(1, min(int(limit), 50)) + max(0, int(offset))
        hits = []
        for table, kind, seq, text_expr in (
            ("facts", "fact", "last_seen_seq", "subject || ' ' || content"),
            ("summaries", "summary", "to_seq", "text || ' ' || detail"),
        ):
            scope, params = self._scope(game_id, branch_id, seq)
            if table == "facts":
                scope, params = self._fact_scope(game_id, branch_id)
            match, values = self._matches_sql([text_expr], terms)
            score, weights = self._score_sql(text_expr, terms)
            hits.extend(dict(r) for r in self.conn.execute(
                f"SELECT '{kind}' AS kind, id AS ref_id, {text_expr} AS text, {seq} AS seq, ({score}) AS relevance "
                f"FROM {table} WHERE {scope} AND {match} ORDER BY relevance DESC, {seq} DESC LIMIT ?",
                (*weights, *params, *values, fetch),
            ))
        for row in self.all_characters(game_id, branch_id):
            text = " ".join(str(row[k] or "") for k in ("name", "aliases_json", "profile", "detail", "traits"))
            if any(t in text.casefold() for t in terms):
                hits.append(dict(kind="character", ref_id=row["id"], text=text, seq=row["last_seen_seq"]))
        # 从主表读取当前版本，避免旧索引或重复写入返回过时人设。
        hits.sort(key=lambda r: (sum(len(t) for t in terms if t in r["text"].casefold()), r["seq"]), reverse=True)
        start = max(0, int(offset))
        return hits[start:start + max(1, min(int(limit), 50))]

    def summaries_page(self, game_id, branch_id, level, limit=12, offset=0):
        scope, params = self._scope(game_id, branch_id, "to_seq")
        return self.conn.execute(
            f"SELECT * FROM summaries WHERE {scope} AND level=? "
            "ORDER BY to_seq DESC, id DESC LIMIT ? OFFSET ?",
            (*params, level, max(1, min(int(limit), 50)), max(0, int(offset))),
        ).fetchall()

    def fact_by_id(self, game_id, branch_id, fact_id):
        scope, params = self._fact_scope(game_id, branch_id)
        return self.conn.execute(
            f"SELECT * FROM facts WHERE {scope} AND id=?", (*params, int(fact_id)),
        ).fetchone()

    def facts_for_subject(self, game_id, branch_id, subject, limit=12, offset=0):
        scope, params = self._fact_scope(game_id, branch_id)
        return self.conn.execute(
            f"SELECT * FROM facts WHERE {scope} AND subject=? "
            "ORDER BY importance DESC, last_seen_seq DESC, id DESC LIMIT ? OFFSET ?",
            (*params, str(subject), max(1, min(int(limit), 50)), max(0, int(offset))),
        ).fetchall()

    def top_associations(self, game_id, branch_id, limit=12):
        scope, params = self._scope(game_id, branch_id, "evidence_seq")
        return self.conn.execute(
            f"SELECT * FROM associations WHERE {scope} "
            "ORDER BY weight DESC, evidence_seq DESC, id DESC LIMIT ?",
            (*params, max(1, min(int(limit), 50))),
        ).fetchall()

    def relation_neighborhood(self, game_id, branch_id, entity, hops=1, limit=12):
        """从实体出发取关联边，并附上 evidence 对应的已读事件 id/文本。"""
        names = {str(entity).strip()} if str(entity or "").strip() else set()
        links, seen = [], set()
        for _ in range(max(1, min(int(hops), 2))):
            for row in self.associations_for(game_id, branch_id, names, limit):
                if row["id"] in seen:
                    continue
                seen.add(row["id"])
                item = dict(row)
                event = self.event_for_seq(game_id, branch_id, row["evidence_seq"])
                item["evidence_event_id"] = event["id"] if event else None
                item["evidence_text"] = (
                    f"{event['speaker'] or '旁白'}：{event['text']}" if event and event["text"] else ""
                )
                links.append(item)
                if len(links) >= max(1, min(int(limit), 50)):
                    break
            names.update(x for row in links for x in (row["source"], row["target"]))
            if len(links) >= max(1, min(int(limit), 50)):
                break
        return links

    def open_predictions(self, game_id, branch_id):
        scope, params = self._scope(game_id, branch_id, "made_at_seq")
        resolved_scope, resolved_params = self._scope(game_id, branch_id, "resolved_at_seq")
        resolved = {r[0] for r in self.conn.execute(
            f"SELECT id FROM predictions WHERE {resolved_scope} AND outcome!='open'", resolved_params)}
        rows = self.conn.execute(
            f"SELECT * FROM predictions WHERE {scope} ORDER BY id DESC", params,
        ).fetchall()
        # 回退和分叉时隐藏未来才出现的验证结果。
        return [dict(r, outcome="open", resolution=None, resolved_at_seq=None) for r in rows if r["id"] not in resolved]

    def recent_reactions(self, game_id, branch_id, limit=10):
        scope, params = self._scope(game_id, branch_id, "at_seq")
        return self.conn.execute(
            f"SELECT * FROM reactions WHERE {scope} ORDER BY id DESC LIMIT ?", (*params, limit),
        ).fetchall()

    def close(self) -> None:
        self._commit()
        self.conn.close()

    def memory_status(self, game_id, branch_id):
        return {
            "game_id": game_id, "branch_id": branch_id,
            "read_cursor": self.cursor(game_id, branch_id),
            "memory_cursor": self.memory_cursor(game_id, branch_id),
            "pending_events_up_to_10000": len(self.events_since_memory(game_id, branch_id, 10000)),
            "visible_characters": len(self.all_characters(game_id, branch_id)),
            "latest_plot": [dict(level=r["level"], brief=r["text"], to_seq=r["to_seq"])
                            for r in self.latest_summaries(game_id, branch_id, 2)],
        }

    def memory_scopes(self):
        return [(r[0], r[1]) for r in self.conn.execute("SELECT game_id,branch_id FROM cursors")]

    def retention_allowed(self, game_id, branch_id):
        # 子路线仍可能读取父路线的旧版本；共享历史暂不物理清理。
        return not self.conn.execute(
            "SELECT 1 FROM branches WHERE game_id=? AND parent_id=? LIMIT 1",
            (game_id, branch_id),
        ).fetchone()

    def memory_clock(self, game_id, branch_id, settings=None):
        """衰减时钟 = 回复轮数 + 已读事件/场景折算。

        玩家快进或自动播放时没有回复轮数，但已读事件仍会推进衰减；
        反过来，连续追问也不会因为轮数多就把没读过的内容提前忘掉。
        """
        row = self.conn.execute(
            "SELECT turns,read_events,read_scenes FROM memory_turn_counters "
            "WHERE game_id=? AND branch_id=?", (game_id, branch_id),
        ).fetchone()
        turns = int(row[0]) if row else 0
        events = int(row[1]) if row else 0
        scenes = int(row[2]) if row else 0
        events_per = max(1, int(getattr(settings, "decay_events_per_clock", 40) or 40))
        scenes_per = max(1, int(getattr(settings, "decay_scenes_per_clock", 4) or 4))
        return turns + events // events_per + scenes // scenes_per

    def _initialize_memory_usage(self, game_id=None, branch_id=None, settings=None):
        # 旧库第一次启用从当前时钟开始，不把过去未追踪的对话视为未命中。
        events_per = max(1, int(getattr(settings, "decay_events_per_clock", 40) or 40))
        scenes_per = max(1, int(getattr(settings, "decay_scenes_per_clock", 4) or 4))
        clock_expr = (
            "COALESCE(t.turns,0)+COALESCE(t.read_events,0)/?+COALESCE(t.read_scenes,0)/?"
        )
        for table in ("events", "summaries", "characters", "facts", "associations", "relationships",
                      "predictions", "reactions"):
            where = " WHERE m.game_id=? AND m.branch_id=?" if game_id is not None else ""
            params = (table, events_per, scenes_per)
            if game_id is not None:
                params += (game_id, branch_id)
            self.conn.execute(
                "INSERT OR IGNORE INTO memory_usage("
                "game_id,branch_id,kind,ref_id,last_hit_turn,hits,last_hit_clock) "
                f"SELECT m.game_id,m.branch_id,?,m.id,COALESCE(t.turns,0),0,{clock_expr} FROM {table} m "
                "LEFT JOIN memory_turn_counters t ON t.game_id=m.game_id AND t.branch_id=m.branch_id" + where,
                params,
            )
        self._commit()

    def begin_memory_tracking(self):
        self._memory_hits = set()

    def note_memory_hits(self, table, rows):
        """调试/预览用：记录“被选中”。生产环境不再把它当作真正使用。"""
        hits = getattr(self, "_memory_hits", None)
        if hits is None:
            return
        for row in rows:
            ref = row["id"]
            if table == "characters":
                current = self.conn.execute("SELECT id FROM characters WHERE game_id=? AND branch_id=? AND name=?",
                                            (row["game_id"], row["branch_id"], row["name"])).fetchone()
                if not current:
                    continue
                ref = current[0]
            hits.add((table, ref))

    def note_search_hits(self, rows):
        for hit in rows:
            table = {"fact": "facts", "summary": "summaries", "character": "character_versions"}.get(hit["kind"])
            if table:
                row = self.conn.execute(f"SELECT * FROM {table} WHERE id=?", (hit["ref_id"],)).fetchone()
                if row:
                    self.note_memory_hits("characters" if table == "character_versions" else table, [row])

    def _resolve_citation(self, game_id, branch_id, citation, max_seq=None):
        """把模型引用解析成 (memory_usage kind, 主表 id)。

        支持 `event:123`、`fact:45`、`summary:7`、`character:名字`,
        以及工具返回的 {"kind": "...", "id": ...}。
        """
        kind = ref = None
        if isinstance(citation, (tuple, list)) and len(citation) == 2:
            kind, ref = citation
        elif isinstance(citation, dict):
            kind, ref = citation.get("kind"), citation.get("id")
        elif isinstance(citation, str) and ":" in citation:
            kind, ref = citation.split(":", 1)
        else:
            return None
        if kind is None or ref is None:
            return None
        kind = str(kind).strip().lower()
        table = {
            "event": "events", "fact": "facts", "summary": "summaries",
            "character": "characters", "char": "characters",
            "association": "associations", "assoc": "associations",
            "relationship": "relationships", "prediction": "predictions",
            "reaction": "reactions",
        }.get(kind, kind)
        seq_columns = {
            "events": "seq", "facts": "last_seen_seq", "summaries": "to_seq",
            "associations": "evidence_seq", "relationships": "evidence_seq",
            "predictions": "made_at_seq", "reactions": "at_seq",
        }
        if table == "characters":
            scope, params = self._scope(game_id, branch_id, "last_seen_seq")
            seq_filter, seq_params = (" AND last_seen_seq<=?", (int(max_seq),)) if max_seq is not None else ("", ())
            text = str(ref).strip()
            if text.isdigit():
                row = self.conn.execute(
                    f"SELECT id FROM characters WHERE {scope} AND id=?{seq_filter}",
                    (*params, int(text), *seq_params),
                ).fetchone()
                if row:
                    return ("characters", int(row[0]))
                # 兼容 character_versions.id。
                version = self.conn.execute(
                    f"SELECT name FROM character_versions WHERE {scope} AND id=?{seq_filter}",
                    (*params, int(text), *seq_params),
                ).fetchone()
                if version:
                    identity = self.conn.execute(
                        "SELECT id FROM characters WHERE game_id=? AND branch_id=? AND name=?",
                        (game_id, branch_id, version[0]),
                    ).fetchone()
                    if identity:
                        return ("characters", int(identity[0]))
                return None
            row = self.conn.execute(
                f"SELECT id FROM characters WHERE {scope} AND name=?{seq_filter}",
                (*params, text, *seq_params),
            ).fetchone()
            if row:
                return ("characters", int(row[0]))
            # 人物在本轮之后又有新版本时，characters 的 last_seen_seq 会超前；
            # 回看仍可见的旧版本应当允许引用。
            if max_seq is not None:
                version = self.conn.execute(
                    f"SELECT id FROM character_versions WHERE {scope} AND name=?{seq_filter} LIMIT 1",
                    (*params, text, *seq_params),
                ).fetchone()
                if version:
                    identity = self.conn.execute(
                        "SELECT id FROM characters WHERE game_id=? AND branch_id=? AND name=?",
                        (game_id, branch_id, text),
                    ).fetchone()
                    if identity:
                        return ("characters", int(identity[0]))
            return None
        seq_column = seq_columns.get(table)
        if seq_column is None:
            return None
        try:
            ref_id = int(ref)
        except (TypeError, ValueError):
            return None
        scope, params = self._scope(game_id, branch_id, seq_column)
        if max_seq is not None:
            scope += f" AND {seq_column}<=?"
            params.append(int(max_seq))
        row = self.conn.execute(
            f"SELECT id FROM {table} WHERE {scope} AND id=?", (*params, ref_id),
        ).fetchone()
        return (table, ref_id) if row else None

    def record_memory_turn(self, game_id, branch_id, turn_id, citations=(),
                           settings=None, anchor_seq=None):
        """一次完整对话计一轮；只有模型明确引用的记忆才算“使用”。

        兼容旧调用：传入 (table, id) 元组集合时按引用处理。
        """
        with self.transaction():
            if self.conn.execute("SELECT 1 FROM memory_counted_turns WHERE game_id=? AND branch_id=? AND turn_id=?",
                                 (game_id, branch_id, turn_id)).fetchone():
                return
            self._initialize_memory_usage(game_id, branch_id, settings)
            self.conn.execute(
                "INSERT INTO memory_turn_counters(game_id,branch_id,turns,read_events,read_scenes) "
                "VALUES(?,?,1,0,0) ON CONFLICT(game_id,branch_id) DO UPDATE SET turns=turns+1",
                (game_id, branch_id),
            )
            clock = self.memory_clock(game_id, branch_id, settings)
            self.conn.execute("INSERT INTO memory_counted_turns VALUES(?,?,?,?)",
                              (game_id, branch_id, turn_id, clock))
            explicit: set[tuple[str, int]] = set()
            for citation in citations or ():
                resolved = self._resolve_citation(game_id, branch_id, citation, max_seq=anchor_seq)
                if resolved:
                    explicit.add(resolved)
            expanded = set(explicit)
            for table, ref in explicit:
                if table not in {"events", "facts", "associations", "relationships"}:
                    continue
                row = self.conn.execute(
                    f"SELECT * FROM {table} WHERE game_id=? AND branch_id=? AND id=?",
                    (game_id, branch_id, ref),
                ).fetchone()
                if not row:
                    continue
                fields = {"events": ("speaker",), "facts": ("subject",),
                          "associations": ("source", "target"),
                          "relationships": ("a", "b")}.get(table, ())
                for field in fields:
                    for character in self.characters_for_names(game_id, branch_id, {row[field]}, 20):
                        if anchor_seq is not None and character["last_seen_seq"] > anchor_seq:
                            continue
                        identity = self.conn.execute(
                            "SELECT id FROM characters WHERE game_id=? AND branch_id=? AND name=?",
                            (game_id, branch_id, character["name"]),
                        ).fetchone()
                        if identity:
                            expanded.add(("characters", int(identity[0])))
            for table, ref in expanded:
                self.conn.execute(
                    "INSERT OR IGNORE INTO memory_usage("
                    "game_id,branch_id,kind,ref_id,last_hit_turn,hits,last_hit_clock) "
                    "VALUES(?,?,?,?,?,0,?)",
                    (game_id, branch_id, table, ref, clock, clock),
                )
                self.conn.execute(
                    "UPDATE memory_usage SET last_hit_turn=?,hits=hits+1,last_hit_clock=? "
                    "WHERE game_id=? AND branch_id=? AND kind=? AND ref_id=? "
                    "AND (last_hit_clock IS NULL OR last_hit_clock<?)",
                    (clock, clock, game_id, branch_id, table, ref, clock),
                )
            for table, ref in explicit:
                self.conn.execute(
                    "INSERT OR IGNORE INTO memory_citations("
                    "game_id,branch_id,turn_id,kind,ref_id,created_at) VALUES(?,?,?,?,?,?)",
                    (game_id, branch_id, turn_id, table, ref, time.time()),
                )
            self.conn.execute("DELETE FROM memory_counted_turns WHERE game_id=? AND branch_id=? AND turn_no<?",
                              (game_id, branch_id, clock - 2000))

    def important_characters(self, game_id, branch_id, settings):
        scope, params = self._scope(game_id, branch_id, "last_seen_seq")
        return self.conn.execute(
            f"SELECT * FROM characters WHERE {scope} AND branch_id=? AND id IN "
            "(SELECT ref_id FROM memory_usage WHERE game_id=? AND branch_id=? AND kind='characters' AND hits>?)",
            (*params, branch_id, game_id, branch_id, settings.important_character_hits)).fetchall()

    def _retention_target(self, game_id, branch_id, category, count, limit):
        row = self.conn.execute("SELECT target FROM memory_retention_targets WHERE game_id=? AND branch_id=? AND category=?",
                                (game_id, branch_id, category)).fetchone()
        if row and (count <= row[0] or count <= limit):
            self.conn.execute("DELETE FROM memory_retention_targets WHERE game_id=? AND branch_id=? AND category=?",
                              (game_id, branch_id, category))
            row = None
        if row:
            return row[0]
        if count > limit:
            target = max(1, count // 2)
            self.conn.execute("INSERT OR REPLACE INTO memory_retention_targets VALUES(?,?,?,?)",
                              (game_id, branch_id, category, target))
            return target
        return count

    def _delete_memory_rows(self, table, ids):
        if not ids:
            return
        # 表名只能来自维护器的固定集合；逐条执行不受 SQLite 变量数量上限影响。
        if table not in {"events", "facts", "summaries", "characters", "character_versions",
                         "associations", "relationships", "predictions", "reactions", "memory_batches"}:
            raise ValueError("invalid retention table")
        if table == "facts":
            self.conn.executemany("DELETE FROM fact_supersessions WHERE fact_id=? OR replacement_id=?",
                                  [(i, i) for i in ids])
        if table == "characters":
            self.conn.executemany(
                "DELETE FROM character_versions WHERE (game_id,branch_id,name) IN "
                "(SELECT game_id,branch_id,name FROM characters WHERE id=?)", [(i,) for i in ids])
        if table == "events" and self.fts_enabled:
            self.conn.executemany("DELETE FROM events_fts WHERE rowid=?", [(i,) for i in ids])
        if table == "events":
            for ref in ids:
                row = self.conn.execute("SELECT game_id,branch_id,seq FROM events WHERE id=?", (ref,)).fetchone()
                if row:
                    self.conn.execute("INSERT OR IGNORE INTO pruned_event_ranges VALUES(?,?,?,?)", (*row, row[2]))
            self.conn.executemany("DELETE FROM raw_event_reviews WHERE event_id=?", [(ref,) for ref in ids])
        kind = {"facts": "fact", "summaries": "summary", "characters": "character"}.get(table)
        if kind and self.memory_fts_enabled:
            self.conn.executemany("DELETE FROM memory_fts WHERE kind=? AND ref_id=?",
                                  [(kind, str(i)) for i in ids])
        self.conn.executemany(f"DELETE FROM {table} WHERE id=?", [(i,) for i in ids])
        self.conn.executemany("DELETE FROM memory_usage WHERE kind=? AND ref_id=?", [(table, i) for i in ids])
        self.conn.executemany("DELETE FROM memory_citations WHERE kind=? AND ref_id=?",
                              [(table, i) for i in ids])

    def cap_ocr_history(self, game_id: str, branch_id: str, max_rows: int, max_chars: int) -> None:
        """硬上限为模型不可用时兜底；日常仍由后台先整理再淘汰。"""
        with self.transaction():
            old_rows = self.conn.execute(
                "SELECT id,seq FROM ("
                "SELECT id,seq,ROW_NUMBER() OVER recent AS n, "
                "SUM(LENGTH(COALESCE(text,''))) OVER recent AS chars "
                "FROM events WHERE game_id=? AND branch_id=? "
                "WINDOW recent AS (ORDER BY seq DESC ROWS UNBOUNDED PRECEDING)"
                ") WHERE n>? OR (n>1 AND chars>?)",
                (game_id, branch_id, max_rows, max_chars),
            ).fetchall()
            if old_rows:
                self._delete_memory_rows("events", [row["id"] for row in old_rows])
                cutoff = max(row["seq"] for row in old_rows)
                self.conn.execute(
                    "INSERT INTO retention_cursors VALUES(?,?,?) "
                    "ON CONFLICT(game_id,branch_id) DO UPDATE SET pruned_seq=MAX(pruned_seq,excluded.pruned_seq)",
                    (game_id, branch_id, cutoff),
                )
                self.conn.execute(
                    "DELETE FROM pruned_event_ranges WHERE game_id=? AND branch_id=? AND to_seq<=?",
                    (game_id, branch_id, cutoff),
                )
                self.conn.execute(
                    "DELETE FROM sessions WHERE game_id=? AND NOT EXISTS "
                    "(SELECT 1 FROM events WHERE session_id=sessions.id)",
                    (game_id,),
                )

    @staticmethod
    def _related_character_names(table, row, characters):
        fields = {"events": ("speaker", "text"), "facts": ("subject", "content"),
                  "associations": ("source", "target"), "relationships": ("a", "b"),
                  "summaries": ("text", "detail"), "predictions": ("text",), "reactions": ("say",)}.get(table, ())
        text = " ".join(str(row[f] or "") for f in fields)
        return [c["name"] for c in characters if any(
            name and name in text for name in [c["name"], *json.loads(c["aliases_json"] or "[]")])]

    def prune_memory_history(self, game_id, branch_id, settings):
        """只淘汰超容量候选中长期未使用的旧记录；保留近期、未整理和受保护内容。"""
        if not self.retention_allowed(game_id, branch_id):
            return
        with self.transaction():
            cap = min(self.cursor(game_id, branch_id)[1], self.memory_cursor(game_id, branch_id)[1])
            self._initialize_memory_usage(game_id, branch_id, settings)
            clock = self.memory_clock(game_id, branch_id, settings)
            eligible = {(table, row["id"]) for table, row in
                        self.retention_candidates(game_id, branch_id, settings)}
            important = self.important_characters(game_id, branch_id, settings)
            names = {r["name"] for r in important}
            # 跨路线的修订引用必须保留，否则删除修订关系会让旧事实重新出现。
            protected = {r[0] for r in self.conn.execute(
                "SELECT fact_id FROM fact_supersessions WHERE branch_id!=? UNION "
                "SELECT replacement_id FROM fact_supersessions", (branch_id,))}
            # 摘要只走容量压缩，不按未命中删除：它们是旧剧情唯一的压缩记录。
            for table, seq, threshold in (
                ("facts", "last_seen_seq", settings.fact_miss_limit),
                ("associations", "evidence_seq", settings.association_miss_limit),
                ("relationships", "evidence_seq", settings.association_miss_limit),
                ("characters", "last_seen_seq", settings.character_miss_limit),
                ("predictions", "made_at_seq", settings.prediction_miss_limit),
                ("reactions", "at_seq", settings.reaction_miss_limit),
            ):
                rows = self.conn.execute(
                    f"SELECT * FROM {table} WHERE game_id=? AND branch_id=? AND {seq}<=? AND id IN "
                    "(SELECT ref_id FROM memory_usage WHERE game_id=? AND branch_id=? AND kind=? "
                    "AND ?-COALESCE(last_hit_clock,last_hit_turn)>=?)",
                    (game_id, branch_id, cap, game_id, branch_id, table, clock, threshold)).fetchall()
                doomed = [r["id"] for r in rows
                          if (table, r["id"]) in eligible
                          and not (table == "characters" and r["name"] in names)
                          and not (table == "predictions" and r["outcome"] == "open")
                          and (table != "facts" or r["id"] not in protected)
                          and not self._related_character_names(table, r, important)]
                self._delete_memory_rows(table, doomed)
            recent_ids = {r[0] for r in self.conn.execute(
                "SELECT id FROM events WHERE game_id=? AND branch_id=? ORDER BY seq DESC LIMIT ?",
                (game_id, branch_id, settings.max_recent_lines))}
            expired = self.conn.execute(
                "SELECT * FROM events WHERE game_id=? AND branch_id=? AND seq<=? AND id IN "
                "(SELECT ref_id FROM memory_usage WHERE game_id=? AND branch_id=? AND kind='events' "
                "AND ?-COALESCE(last_hit_clock,last_hit_turn)>=?)",
                (game_id, branch_id, cap, game_id, branch_id, clock, settings.plot_miss_limit)).fetchall()
            self._delete_memory_rows("events", [r["id"] for r in expired if ("events", r["id"]) in eligible and r["id"] not in recent_ids
                                                and not self._related_character_names("events", r, important)])
            versions = self.conn.execute(
                "SELECT id FROM (SELECT id,ROW_NUMBER() OVER(PARTITION BY name ORDER BY last_seen_seq DESC,id DESC) AS n "
                "FROM character_versions WHERE game_id=? AND branch_id=? AND last_seen_seq<=?) WHERE n>?",
                (game_id, branch_id, cap, settings.character_version_limit)).fetchall()
            self._delete_memory_rows("character_versions", [r[0] for r in versions])
            self.conn.execute(
                "DELETE FROM memory_batches WHERE game_id=? AND branch_id=? AND id NOT IN "
                "(SELECT id FROM memory_batches WHERE game_id=? AND branch_id=? ORDER BY id DESC LIMIT ?)",
                (game_id, branch_id, game_id, branch_id, settings.stored_scene_limit))
            # 引用日志只用于审计/衰减，保留最近一批即可，不参与剧情记忆容量。
            self.conn.execute(
                "DELETE FROM memory_citations WHERE game_id=? AND branch_id=? AND id NOT IN "
                "(SELECT id FROM memory_citations WHERE game_id=? AND branch_id=? ORDER BY id DESC LIMIT 5000)",
                (game_id, branch_id, game_id, branch_id))

    def retention_candidates(self, game_id, branch_id, settings):
        """容量压缩候选：只处理超过硬上限的旧条目，不按未命中做淘汰。"""
        if not self.retention_allowed(game_id, branch_id):
            return []
        candidates = []
        important_ids = {c["id"] for c in self.important_characters(game_id, branch_id, settings)}
        cap = min(self.cursor(game_id, branch_id)[1], self.memory_cursor(game_id, branch_id)[1])
        for table, seq, limit, extra, order in (
            ("events", "seq", settings.raw_event_limit, "", "seq DESC,id DESC"),
            ("facts", "last_seen_seq", settings.stored_fact_limit, "", "first_seen_seq DESC,id DESC"),
            ("associations", "evidence_seq", settings.stored_association_limit, "", "evidence_seq DESC,id DESC"),
            ("relationships", "evidence_seq", settings.stored_association_limit, "", "evidence_seq DESC,id DESC"),
            ("predictions", "made_at_seq", settings.stored_fact_limit, "", "made_at_seq DESC,id DESC"),
            ("reactions", "at_seq", settings.stored_fact_limit, "", "at_seq DESC,id DESC"),
            ("characters", "last_seen_seq", settings.stored_character_limit, "", "first_seen_seq DESC,id DESC"),
            ("summaries", "to_seq", settings.stored_scene_limit, " AND level='scene'", "to_seq DESC,id DESC"),
            ("summaries", "to_seq", settings.stored_chapter_limit, " AND level='chapter'", "to_seq DESC,id DESC"),
        ):
            scope, params = self._scope(game_id, branch_id, seq)
            rows = self.conn.execute(
                f"SELECT * FROM {table} WHERE {scope} AND branch_id=? {extra} ORDER BY {order}",
                (*params, branch_id)).fetchall()
            category = table + extra
            target = self._retention_target(game_id, branch_id, category, len(rows), limit)
            if table == "events":
                size = sum(len(r["text"] or "") + len(r["choices_json"] or "") for r in rows)
                if size > settings.raw_text_char_limit:
                    target = min(target, max(1, len(rows) // 2))
                    self.conn.execute("INSERT OR REPLACE INTO memory_retention_targets VALUES(?,?,?,?)",
                                      (game_id, branch_id, category, target))
                target = max(settings.max_recent_lines, target)
            excess_ids = {r["id"] for r in rows[target:]}
            for row in reversed(rows):
                if row[seq] > cap:
                    continue
                if table == "predictions" and row["outcome"] == "open":
                    continue
                if table == "events" and row in rows[:settings.max_recent_lines]:
                    continue
                if table == "characters" and row["id"] in important_ids:
                    continue
                if row["id"] not in excess_ids and table != "characters":
                    continue
                if table == "facts" and self.conn.execute(
                    "SELECT 1 FROM fact_supersessions WHERE fact_id=? OR replacement_id=? LIMIT 1",
                    (row["id"], row["id"])).fetchone():
                    continue
                item = dict(row)
                tracked = self.conn.execute(
                    "SELECT last_hit_clock,hits FROM memory_usage "
                    "WHERE game_id=? AND branch_id=? AND kind=? AND ref_id=?",
                    (game_id, branch_id, table, row["id"])).fetchone()
                item["_usage"] = tuple(tracked) if tracked else None
                if table == "characters":
                    version = self.conn.execute(
                        "SELECT detail FROM character_versions WHERE game_id=? AND branch_id=? AND name=? "
                        "AND last_seen_seq<=? ORDER BY last_seen_seq DESC LIMIT 1",
                        (game_id, branch_id, row["name"], row["last_seen_seq"])).fetchone()
                    item["detail"] = version[0] if version else row["profile"]
                    if row["id"] not in excess_ids and sum(len(str(item.get(k) or "")) for k in
                        ("detail", "aliases_json", "relationships_json")) <= 4000:
                        continue
                candidates.append((table, item))
        self._commit()
        return candidates

    def commit_retention(self, game_id, branch_id, cursor, previous, selected, data, *, settings=None):
        with self.transaction():
            if self.cursor(game_id, branch_id)[1] < cursor[1] or not self.retention_allowed(game_id, branch_id):
                return False
            if settings is not None:
                eligible = {(table, row["id"]) for table, row in
                            self.retention_candidates(game_id, branch_id, settings)}
                if any((table, row["id"]) not in eligible for table, row in selected):
                    return False
            current = self.latest_summary(game_id, branch_id, "archive")
            if (current["id"] if current else None) != (previous["id"] if previous else None):
                return False
            for table, row in selected:
                current_row = self.conn.execute(f"SELECT * FROM {table} WHERE id=?", (row["id"],)).fetchone()
                if current_row is None or any(row[k] != current_row[k] for k in current_row.keys()):
                    return False
                if "_usage" in row:
                    usage = self.conn.execute("SELECT last_hit_clock,hits FROM memory_usage WHERE game_id=? AND branch_id=? AND kind=? AND ref_id=?",
                                              (game_id, branch_id, table, row["id"])).fetchone()
                    if (tuple(usage) if usage else None) != row["_usage"]:
                        return False
            updates = data.get("character_updates", [])
            for item in updates:
                expected = item["expected"]
                version = self.characters_for_names(game_id, branch_id, {item["name"]}, 1)
                if not version or dict(version[0]) != expected:
                    return False
            for item in updates:
                self.upsert_character(game_id, branch_id, item["name"], profile=item["brief"],
                                      detail=item["detail"], seq=cursor[1], last_event_id=cursor[0])
                # 同一剧情游标可有多批归档，更新这一版本而不丢掉合并结果。
                self.conn.execute("UPDATE character_versions SET profile=?,detail=? WHERE game_id=? AND branch_id=? AND name=? AND last_seen_seq=?",
                                  (item["brief"], item["detail"], game_id, branch_id, item["name"], cursor[1]))
            archive = {k: data[k] for k in ("plot", "characters", "facts", "threads", "associations")}
            detail = "\n".join(f"{key}：{value}" for key, value in archive.items() if value)
            self.add_summary(game_id, branch_id, "archive", 0, cursor[1], data["plot"],
                             detail=detail, meta_json=json.dumps(archive, ensure_ascii=False))
            for table, row in selected:
                self._delete_memory_rows(table, [row["id"]])
            # 滚动简介自身也有固定大小，旧版只保留在尚存的其他路线中。
            if previous and previous["branch_id"] == branch_id:
                self._delete_memory_rows("summaries", [previous["id"]])
            # 合并相邻已删除区间；只跨越没有保留事件的空隙，保留明确的删除范围。
            ranges = self.conn.execute("SELECT from_seq,to_seq FROM pruned_event_ranges WHERE game_id=? AND branch_id=? ORDER BY from_seq",
                                       (game_id, branch_id)).fetchall()
            merged = []
            for start, end in ranges:
                if merged and not self.conn.execute("SELECT 1 FROM events WHERE game_id=? AND branch_id=? AND seq>? AND seq<? LIMIT 1",
                                                     (game_id, branch_id, merged[-1][1], start)).fetchone():
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            self.conn.execute("DELETE FROM pruned_event_ranges WHERE game_id=? AND branch_id=?", (game_id, branch_id))
            self.conn.executemany("INSERT INTO pruned_event_ranges VALUES(?,?,?,?)",
                                  [(game_id, branch_id, start, end) for start, end in merged])
        return True

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
