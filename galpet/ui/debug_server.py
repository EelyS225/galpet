"""本地调试台。

Web 页面读取 SQLite 记忆和运行时 trace，并提供 OCR 总开关。
"""

from __future__ import annotations

import errno
import json
import logging
import socket
import sqlite3
import threading
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from galpet.config import AppConfig
from galpet.core.trace import TraceBus
from galpet.memory.store import Store
from galpet.memory.context import ContextComposer, MemoryRetriever
from galpet.llm.client import estimate_tokens
from galpet.ocr_control import OCRControl

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).with_name("web")
_ASSETS = {"/", "/index.html", "/app.js", "/style.css"}
_TABLES = {
    "summaries", "characters", "facts", "associations", "predictions",
    "reactions", "events", "memory_batches", "memory_cursors", "cursors",
    "branches", "games",
}


class DebugHandler(SimpleHTTPRequestHandler):
    config: AppConfig
    game_id: str
    db_path: Path
    session_id: str
    trace_bus: TraceBus
    trace_after: int

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        port = self.server.server_address[1]
        if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self.send_error(403)
            return False
        return True

    def log_message(self, fmt: str, *args) -> None:
        log.debug("debug http: " + fmt, *args)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            try:
                self._api(parsed.path, parse_qs(parsed.query))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                log.exception("调试接口读取失败：%s", parsed.path)
                self._json({"error": "读取失败，请查看本地日志"}, status=500)
            return
        super().do_GET()

    def send_head(self):
        if urlparse(self.path).path not in _ASSETS:
            self.send_error(404)
            return None
        return super().send_head()

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        super().end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if urlparse(self.path).path != "/api/ocr":
            self._json({"error": "not found"}, status=404)
            return
        origin = self.headers.get("Origin")
        if origin != f"http://{self.headers.get('Host')}":
            self._json({"error": "origin not allowed"}, status=403)
            return
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            self._json({"error": "expected application/json"}, status=415)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024:
                raise ValueError("invalid body size")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
                raise ValueError("enabled must be a boolean")
        except (ValueError, UnicodeError) as exc:
            self._json({"error": str(exc)}, status=400)
            return
        try:
            status = OCRControl(self.config.data_dir).set_enabled(data["enabled"])
            self._json(self._ocr_status(status))
        except OSError as exc:
            self._json({"error": str(exc)}, status=500)

    # ------------------------------------------------------------------ api
    def _api(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/api/ocr":
            self._json(self._ocr_status(OCRControl(self.config.data_dir).status()))
            return
        if path == "/api/health":
            self._json({"ok": True, "db": str(self.db_path), "game": self.game_id})
            return
        if path == "/api/games":
            self._json(self._games())
            return
        game = self._arg(query, "game", self.game_id)
        if game != self.game_id:
            self._json({"error": "游戏已切换，请刷新调试台"}, status=409)
            return
        if path == "/api/overview":
            self._json(self._overview(game, self._arg(query, "branch", "*")))
            return
        if path == "/api/memory":
            self._json(self._memory(
                game=game,
                branch=self._arg(query, "branch", "*"),
                table=self._arg(query, "table", "summaries"),
                limit=int(self._arg(query, "limit", "300")),
                offset=int(self._arg(query, "offset", "0")),
                query_text=self._arg(query, "q", ""),
                level=self._arg(query, "level", ""),
            ))
            return
        if path == "/api/companion":
            self._json(self._companion())
            return
        if path == "/api/recall":
            self._json(self._recall(game, self._arg(query, "branch"),
                                    self._arg(query, "q")[:300]))
            return
        if path == "/api/trace":
            self._json(self._trace(
                since=int(self._arg(query, "since", "0")),
                limit=int(self._arg(query, "limit", "1000")),
            ))
            return
        self._json({"error": "not found"}, status=404)

    @staticmethod
    def _arg(query: dict[str, list[str]], name: str, default: str = "") -> str:
        values = query.get(name)
        return values[0] if values else default

    def _json(self, data: object, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        return conn

    def _ocr_status(self, status: dict) -> dict:
        return {"enabled": status["enabled"], "workers": [
            {"game_id": self.game_id, "state": worker["state"]}
            for worker in status["workers"] if worker.get("game_id") == self.game_id
        ]}

    def _games(self) -> dict:
        conn = self._conn()
        try:
            games = [dict(r) for r in conn.execute(
                "SELECT id, title, engine, created_at FROM games WHERE id=?", (self.game_id,))]
            branches: dict[str, list[dict]] = {}
            for game in games:
                branches[game["id"]] = [dict(r) for r in conn.execute(
                    "SELECT id, branch_key, parent_id, fork_seq, fork_event_id, created_at "
                    "FROM branches WHERE game_id=? ORDER BY branch_key",
                    (game["id"],),
                )]
            return {"games": games, "branches": branches, "session": self.session_id}
        finally:
            conn.close()

    def _overview(self, game_id: str, branch_id: str) -> dict:
        conn = self._conn()
        try:
            branch_sql, params = self._branch_where(game_id, branch_id)
            counts = {}
            for table in ("events", "summaries", "character_versions", "facts",
                          "associations", "predictions", "reactions", "memory_batches"):
                counts[table] = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {branch_sql}", params,
                ).fetchone()[0]
            cursors = [dict(r) for r in conn.execute(
                f"SELECT * FROM cursors WHERE {branch_sql}", params)]
            memory_cursors = [dict(r) for r in conn.execute(
                f"SELECT * FROM memory_cursors WHERE {branch_sql}", params)]
            pending = None
            if game_id and branch_id not in ("", "*"):
                reader = Store.reader(self.db_path)
                try:
                    pending = len(reader.events_since_memory(game_id, branch_id, 10000))
                finally:
                    reader.close()
            return {"game": game_id, "branch": branch_id, "counts": counts,
                    "cursors": cursors, "memory_cursors": memory_cursors,
                    "pending_events": pending}
        finally:
            conn.close()

    def _companion(self) -> dict:
        reader = Store.reader(self.db_path)
        try:
            memories = [dict(r) for r in reader.companion_memories()]
            turns = [dict(r) for r in reader.conn.execute(
                "SELECT * FROM companion_turns ORDER BY id DESC LIMIT 100")]
            history = [dict(r) for r in reader.conn.execute(
                "SELECT * FROM companion_memory_history ORDER BY id DESC LIMIT 100")]
            cursor, attempted = reader.companion_cursor()
            pending = reader.conn.execute(
                "SELECT COUNT(*) FROM companion_turns WHERE id>? AND role='user'", (cursor,)
            ).fetchone()[0]
            return dict(memories=memories, turns=turns, history=history, cursor=cursor,
                        last_attempt_at=attempted, pending_user_turns=pending,
                        min_turns=self.config.memory.companion_min_turns,
                        context_budget=self.config.memory.companion_context_tokens)
        finally:
            reader.close()

    def _recall(self, game: str, branch: str, query: str) -> dict:
        if not game or branch in {"", "*"}:
            return {"error": "请选择一个具体游戏和路线，再预览实际可见记忆"}
        reader = Store.reader(self.db_path)
        try:
            event_id, seq = reader.cursor(game, branch)
            reader.pin_cursor(game, branch, event_id, seq)
            retriever = MemoryRetriever(reader, self.config.memory)
            composer = ContextComposer(self.config)
            fast = composer.fast_user(retriever.build(game, branch, user_text=query, light=True),
                                      user_text=query, max_tokens=self.config.agent.fast_context_tokens)
            full = composer.user(
                retriever.build(game, branch, user_text=query, light=True, catalog=True),
                user_text=query,
            )
            hits, links = reader.associative_recall(game, branch, query)
            indexes = [dict(r) for r in reader.conn.execute(
                "SELECT name,type FROM sqlite_master WHERE type='index' OR name IN "
                "('events_fts','memory_fts','companion_fts') ORDER BY name")]
            return dict(fast=fast, full=full, fast_tokens=estimate_tokens(fast),
                        full_tokens=estimate_tokens(full), cursor=[event_id, seq],
                        hits=[dict(r) for r in hits], links=[dict(r) for r in links], indexes=indexes,
                        search_strategy="中文关键词/双字片段、别名、最多两层关系扩展；当前查询按主表可见版本排序，FTS表是辅助索引。")
        finally:
            reader.close()

    @staticmethod
    def _branch_where(game_id: str, branch_id: str) -> tuple[str, list]:
        params: list = [game_id]
        sql = "game_id=?"
        if branch_id not in ("", "*"):
            sql += " AND branch_id=?"
            params.append(branch_id)
        return sql, params

    def _memory(self, *, game: str, branch: str, table: str,
                limit: int, offset: int, query_text: str, level: str) -> dict:
        if table not in _TABLES:
            return {"error": f"unknown table: {table}"}
        limit = max(1, min(limit, 2000))
        offset = max(0, offset)
        where, params = self._branch_where(game, branch)
        extra = ""
        if table == "branches":
            where = "game_id=?"
            params = [game]
        if table == "games":
            where = "id=?"
        if table == "events" and query_text:
            extra = " AND (text LIKE ? OR speaker LIKE ? OR scene_label LIKE ?)"
            like = f"%{query_text}%"
            params = [*params, like, like, like]
        if table == "summaries" and level:
            extra = " AND level=?"
            params = [*params, level]
        if table == "characters":
            select = (
                "SELECT *, ROW_NUMBER() OVER (PARTITION BY name "
                "ORDER BY last_seen_seq DESC, id DESC) AS version_rank "
                "FROM character_versions"
            )
            order = "version_rank, last_seen_seq DESC, id DESC"
            table_sql = select + f" WHERE {where}{extra}"
            count_sql = f"SELECT COUNT(*) FROM character_versions WHERE {where}{extra}"
        elif table == "facts":
            select = (
                "SELECT f.*, (SELECT s.replacement_id FROM fact_supersessions s "
                "WHERE s.game_id=f.game_id AND s.branch_id=f.branch_id "
                "AND s.fact_id=f.id ORDER BY s.evidence_seq DESC LIMIT 1) AS superseded_by "
                "FROM facts f"
            )
            order = "f.id DESC"
            table_sql = select + f" WHERE {where.replace('game_id', 'f.game_id').replace('branch_id', 'f.branch_id')}"
            count_sql = f"SELECT COUNT(*) FROM facts WHERE {where}"
        elif table == "memory_batches":
            order = "id DESC"
            table_sql = f"SELECT * FROM memory_batches WHERE {where}{extra}"
            count_sql = f"SELECT COUNT(*) FROM memory_batches WHERE {where}{extra}"
        elif table == "memory_cursors":
            order = "updated_at DESC"
            table_sql = f"SELECT * FROM memory_cursors WHERE {where}{extra}"
            count_sql = f"SELECT COUNT(*) FROM memory_cursors WHERE {where}{extra}"
        elif table == "cursors":
            order = "updated_at DESC"
            table_sql = f"SELECT * FROM cursors WHERE {where}{extra}"
            count_sql = f"SELECT COUNT(*) FROM cursors WHERE {where}{extra}"
        elif table == "branches":
            order = "branch_key"
            table_sql = f"SELECT * FROM branches WHERE {where}{extra}"
            count_sql = f"SELECT COUNT(*) FROM branches WHERE {where}{extra}"
        elif table == "games":
            order = "id"
            table_sql = f"SELECT * FROM games WHERE {where}"
            count_sql = f"SELECT COUNT(*) FROM games WHERE {where}"
        else:
            order = "id DESC"
            table_sql = f"SELECT * FROM {table} WHERE {where}{extra}"
            count_sql = f"SELECT COUNT(*) FROM {table} WHERE {where}{extra}"

        conn = self._conn()
        try:
            total = conn.execute(count_sql, params).fetchone()[0]
            rows = [dict(r) for r in conn.execute(
                f"{table_sql} ORDER BY {order} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )]
            return {"table": table, "rows": rows, "total": total,
                    "limit": limit, "offset": offset}
        finally:
            conn.close()

    def _trace(self, *, since: int, limit: int) -> dict:
        events = self.trace_bus.since(max(since, self.trace_after), limit)
        return {"session": self.session_id, "events": [
            event for event in events
            if event["data"].get("game_id") in (None, self.game_id)
        ]}


@dataclass
class DebugServer:
    httpd: ThreadingHTTPServer
    url: str
    thread: threading.Thread

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()


class _LocalHttpServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            # Windows SO_REUSEADDR can let two listeners serve the same port.
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def start_debug_server(config: AppConfig, trace_bus: TraceBus, *, trace_after: int,
                       port: int | None = None) -> DebugServer:
    handler_cls = type(
        "BoundDebugHandler",
        (DebugHandler,),
        {"config": config, "game_id": config.game.id, "db_path": config.db_path,
         "session_id": uuid4().hex, "trace_bus": trace_bus, "trace_after": trace_after},
    )
    handler = partial(handler_cls, directory=str(WEB_DIR))
    try:
        httpd = _LocalHttpServer(("127.0.0.1", 8765 if port is None else port), handler)
    except OSError as exc:
        if exc.errno not in {errno.EADDRINUSE, errno.EACCES} and getattr(exc, "winerror", None) != 10048:
            raise
        httpd = _LocalHttpServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1},
                              name="debug-http", daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    log.info("调试台 %s", url)
    return DebugServer(httpd, url, thread)
