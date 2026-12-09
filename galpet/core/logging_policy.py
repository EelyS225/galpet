"""有界诊断日志；只处理明确列出的日志和失效 OCR 心跳。"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path

MIB = 1024 * 1024
KEEP_SECONDS = 7 * 86400


def trim_tail(path: Path, limit: int) -> int:
    """原地保留末尾完整行，兼容子进程持有的追加写句柄。"""
    if not path.is_file() or path.is_symlink():
        return 0
    size = path.stat().st_size
    if size <= limit:
        return 0
    with path.open("r+b") as stream:
        stream.seek(-limit, os.SEEK_END)
        tail = stream.read()
        tail = tail.partition(b"\n")[2]
        stream.seek(0)
        stream.write(tail)
        stream.truncate()
    return size - len(tail)


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # 权限不足时保守保留
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def cleanup_workers(directory: Path) -> int:
    removed = 0
    for path in directory.glob("worker-*.json"):
        if path.is_symlink() or not re.fullmatch(r"worker-\d+\.json", path.name):
            continue
        try:
            # 不靠心跳过期判断进程死亡；模型加载很慢时也可能暂时没有心跳。
            if time.time() - path.stat().st_mtime < 60:
                continue
            pid = int(path.stem.split("-")[1])
            if not process_alive(pid):
                path.unlink()
                removed += 1
        except (OSError, ValueError):
            continue
    return removed


def persistent_trace(kind: str, data: dict) -> dict | None:
    if not any(word in kind for word in ("error", "failed", "failure")):
        return None
    # 不把完整提示词、工具结果或台词作为错误附件写盘。
    allowed = {"game_id", "branch_id", "reason", "error", "stage", "model", "event_ids", "cursor"}
    return {key: (value[:2000] if isinstance(value, str) else value)
            for key, value in data.items() if key in allowed}


def prune_files(paths, max_bytes: int, keep_seconds: float, max_files: int) -> None:
    records = []
    for path in paths:
        try:
            if path.is_file() and not path.is_symlink():
                stat = path.stat()
                records.append((stat.st_mtime, stat.st_size, path))
        except OSError:
            continue
    total, count = sum(item[1] for item in records), len(records)
    now = time.time()
    for mtime, size, path in sorted(records):
        expired = keep_seconds > 0 and now - mtime > keep_seconds
        if not expired and total <= max_bytes and count <= max_files:
            break
        try:
            path.unlink()
            total -= size
            count -= 1
        except OSError:
            continue


def prune_voice_cache(config) -> None:
    cache = Path(config.voice.cache_dir or "voice_cache").expanduser()
    if not cache.is_absolute():
        cache = config.data_dir / cache
    prune_files(cache.glob("*.wav"), config.voice.cache_max_mb * MIB,
                config.voice.cache_keep_seconds, 4096)
    for path in cache.glob("*.wav*.tmp"):
        try:
            if not path.is_symlink() and time.time() - path.stat().st_mtime > 3600:
                path.unlink()
        except OSError:
            continue


def maintain_logs(config) -> dict:
    removed, reclaimed = 0, 0
    paths = [(config.log_path, 2 * MIB), (config.trace_path, MIB),
             (config.data_dir / "voice_server.log", MIB)]
    ocr_dir = config.data_dir / "ocr"
    paths += [(p, MIB) for p in ocr_dir.glob("collector-*.log")]
    prune_files(ocr_dir.glob("collector-*.log"), 16 * MIB, KEEP_SECONDS, 16)
    # 主日志轮转文件只保留三份，过期时直接删除。
    for p in config.log_path.parent.glob(config.log_path.name + ".*"):
        if p.name[len(config.log_path.name) + 1:].isdigit():
            paths.append((p, 2 * MIB))
    for path, limit in paths:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            suffix = path.name[len(config.log_path.name) + 1:]
            if (path != config.log_path and time.time() - path.stat().st_mtime > KEEP_SECONDS) or (
                    path.parent == config.log_path.parent and
                    path.name.startswith(config.log_path.name + ".") and suffix.isdigit() and int(suffix) > 3):
                reclaimed += path.stat().st_size
                path.unlink()
                removed += 1
            elif path != config.log_path:  # 当前主日志由 RotatingFileHandler 限制
                reclaimed += trim_tail(path, limit)
        except OSError:
            pass
    prune_voice_cache(config)
    for path in ocr_dir.glob("*.tmp"):
        try:
            if not path.is_symlink() and time.time() - path.stat().st_mtime > 3600:
                path.unlink()
        except OSError:
            continue
    return {"removed_logs": removed, "reclaimed_bytes": reclaimed,
            "removed_workers": cleanup_workers(config.data_dir / "ocr")}


_started = set()
_start_lock = threading.Lock()


def start_log_maintenance(config):
    key = str(config.data_dir.resolve())
    with _start_lock:
        if key in _started:
            return
        _started.add(key)
    maintain_logs(config)
    model_dir = config.data_dir / "models" / "rapidocr"
    prune_files(model_dir.glob("*.onnx"), 256 * MIB, 0, 12)

    def run():
        while True:
            time.sleep(60)
            try:
                maintain_logs(config)
            except OSError:
                pass
    threading.Thread(target=run, name="log-maintenance", daemon=True).start()
