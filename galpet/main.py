"""启动 Windows 桌宠。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from galpet.config import PROJECT_DIR, load_config
from galpet.core.trace import TRACE
from galpet.runtime import setup_logging


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=PROJECT_DIR / "config.toml")
    parser.add_argument("--game", help="直接选择指定的游戏 ID")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("桌宠运行需要 Windows")
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as exc:
        parser.error(f"无法读取配置：{exc}")
    if args.game and args.game not in config.games:
        parser.error(f"未配置此游戏：{args.game}")
    setup_logging(config)
    TRACE.configure(config.trace_path)
    from galpet.ui.app import run_ui

    return run_ui(config, args.game)


if __name__ == "__main__":
    raise SystemExit(main())
