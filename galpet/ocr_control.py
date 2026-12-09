"""Shared OCR switch for the desktop UI and independent capture processes."""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from galpet.core.logging_policy import process_alive
from galpet.ocr import Region


def write_json(path: Path, data: dict, *, attempts: int = 6):
    """原子写 JSON；Windows 杀软/索引器短暂占用目标时退避重试。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False)
    last_error: OSError | None = None
    for attempt in range(max(1, attempts)):
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            temporary.write_text(payload, encoding="utf-8")
            os.replace(temporary, path)
            return
        except OSError as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(min(0.25, 0.015 * (2 ** attempt)))
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    assert last_error is not None
    raise last_error


class OCRControl:
    def __init__(self, data_dir: Path):
        self.directory = data_dir / "ocr"
        self.path = self.directory / "control.json"

    def read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data.get("enabled"), bool):
                raise ValueError("invalid OCR switch")
            return data
        except FileNotFoundError:
            return {"enabled": True, "revision": "initial"}
        except (OSError, ValueError, AttributeError):
            return {"enabled": False, "revision": "invalid"}

    def set_enabled(self, enabled: bool) -> dict:
        data = {**self.read(), "enabled": enabled, "revision": uuid.uuid4().hex}
        write_json(self.path, data)
        return self.status()

    def set_region(self, game_id: str, region: Region | None) -> None:
        data = self.read()
        regions = dict(data.get("regions", {}))
        if region is None:
            regions.pop(game_id, None)
        else:
            regions[game_id] = [region.left, region.top, region.right, region.bottom]
        write_json(self.path, {**data, "regions": regions, "revision": uuid.uuid4().hex})

    def report(self, game_id: str, state: str):
        try:
            if state == "stopped":
                (self.directory / f"worker-{os.getpid()}.json").unlink(missing_ok=True)
                return True
            write_json(
                self.directory / f"worker-{os.getpid()}.json",
                {"pid": os.getpid(), "parent_pid": os.getppid(), "game_id": game_id, "state": state,
                 "updated_at": time.time()},
            )
            return True
        except OSError:
            # 状态心跳只是可观测信息；写失败绝不能杀死真正的 OCR 采集。
            return False

    def status(self) -> dict:
        workers = []
        for path in self.directory.glob("worker-*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if (time.time() - data["updated_at"] < 15
                        and data["state"] != "stopped" and process_alive(int(data["pid"]))):
                    workers.append(data)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return {**self.read(), "workers": workers}
