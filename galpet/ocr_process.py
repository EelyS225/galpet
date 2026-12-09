"""管理所选游戏的 OCR 子进程与心跳。"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

from galpet.config import AppConfig, GameProfile
from galpet.ocr_control import OCRControl

log = logging.getLogger(__name__)


@dataclass
class _Collector:
    game: GameProfile
    process: subprocess.Popen | None = None
    log_file: object | None = None
    last_start: float = 0.0


class OCRProcessManager:
    """启动、停止并轻量监护所有启用的 OCR 游戏采集器。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.control = OCRControl(config.data_dir)
        self.collector = _Collector(config.game)
        self._lock = threading.RLock()
        self._closed = False
        self._last_check = 0.0

    def start(self) -> None:
        """启动当前总开关允许的采集器。依赖缺失时只降级，不拖垮桌宠。"""
        if not self.control.read()["enabled"]:
            log.info("OCR 总开关为暂停；采集器暂不启动")
            return
        self.ensure_running(force=True)

    def ensure_running(self, *, force: bool = False) -> None:
        """补拉退出或心跳停滞的采集器；空剧情仍有心跳，不会被误杀。"""
        now = time.monotonic()
        if not force and now - self._last_check < 2.0:
            return
        self._last_check = now
        if self._closed or not self.control.read()["enabled"]:
            return
        with self._lock:
            self._ensure_one(self.collector, now, force)

    def _ensure_one(self, collector: _Collector, now: float, force: bool) -> None:
        proc = collector.process
        if proc is not None and proc.poll() is None:
            heartbeat = self.control.directory / f"worker-{proc.pid}.json"
            try:
                age = time.time() - heartbeat.stat().st_mtime
            except OSError:
                age = now - collector.last_start
            # Windows venv 的 python.exe 是启动器，真正心跳来自其子进程。
            if any(w.get("parent_pid") == proc.pid and w.get("game_id") == collector.game.id
                   for w in self.control.status().get("workers", [])):
                return
            # 首次加载模型留足两分钟；正常等待窗口/剧情不会触发重启。
            if now - collector.last_start < 120 or age < 120:
                return
            log.warning("OCR 心跳停滞，重启采集器：%s", collector.game.id)
            self._stop_one(collector)
            self._launch(collector)
            return
        if proc is not None:
            code = proc.poll()
            self._close_log(collector)
            collector.process = None
            log.warning("OCR 采集器 %s 已退出（code=%s）", collector.game.id, code)
            proc = None
        if not force and now - collector.last_start < 10.0:
            return
        if proc is None and any(
            item.get("game_id") == collector.game.id
            for item in self.control.status().get("workers", [])
        ):
            # 兼容升级前手工启动的采集器，避免同一游戏重复 OCR。
            return
        self._launch(collector)

    def toggle(self) -> bool:
        """切换 OCR；恢复时同时确保采集进程存在。"""
        enabled = not self.control.read()["enabled"]
        self.control.set_enabled(enabled)
        if enabled:
            self.ensure_running(force=True)
        return enabled

    def restart(self) -> None:
        """重启托管的采集器，并把总开关恢复为开启。"""
        self.control.set_enabled(True)
        with self._lock:
            self._stop_one(self.collector)
            self._launch(self.collector)

    def status_text(self) -> str:
        status = self.control.status()
        if not status["enabled"]:
            return "OCR：已暂停"
        workers = [item for item in status["workers"]
                   if item.get("game_id") == self.collector.game.id]
        if not workers:
            return "OCR：正在启动" if self._has_live_process() else "OCR：未运行"
        labels = {
            "waiting_window": "等待游戏",
            "waiting_foreground": "等待游戏前台",
            "loading": "加载模型",
            "scanning": "识别中",
            "recorded": "已记录",
            "no_dialogue": "等待对话",
            "stable_or_duplicate": "等待新对话",
            "paused": "已暂停",
        }
        states = [labels.get(str(item.get("state")), str(item.get("state"))) for item in workers]
        return "OCR：" + " / ".join(dict.fromkeys(states))

    def close(self) -> None:
        self._closed = True
        with self._lock:
            self._stop_one(self.collector)

    def _launch(self, collector: _Collector) -> None:
        game = collector.game
        collector.last_start = time.monotonic()
        log_path = self.config.data_dir / "ocr" / f"collector-{game.id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            output = log_path.open("a", encoding="utf-8")
        except OSError as exc:
            log.error("无法打开 OCR 日志 %s：%s", log_path, exc)
            return
        command = [
            sys.executable, "-u", "-X", "utf8", "-m", "galpet.ocr_capture",
            "--config", str(self.config.path), "--game", game.id,
            "--owner-pid", str(os.getpid()),
        ]
        startup = None
        creationflags = 0
        if sys.platform == "win32":
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            collector.process = subprocess.Popen(
                command,
                cwd=self.config.project_dir,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                startupinfo=startup,
                creationflags=creationflags,
            )
        except OSError as exc:
            output.close()
            log.error("OCR 采集器 %s 启动失败：%s", game.id, exc)
            return
        collector.log_file = output
        log.info("OCR 采集器已启动：%s (pid=%s)", game.id, collector.process.pid)

    def _has_live_process(self) -> bool:
        with self._lock:
            process = self.collector.process
            return process is not None and process.poll() is None

    def _stop_one(self, collector: _Collector) -> None:
        proc = collector.process
        collector.process = None
        if proc is not None and proc.poll() is None:
            try:
                if sys.platform == "win32":
                    # 只结束本管理器持有的子进程树，避免遗留实际 OCR 进程继续写入数据库。
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=False)
                else:
                    proc.terminate()
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            except OSError:
                pass
        self._close_log(collector)

    @staticmethod
    def _close_log(collector: _Collector) -> None:
        handle, collector.log_file = collector.log_file, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


__all__ = ["OCRProcessManager"]
