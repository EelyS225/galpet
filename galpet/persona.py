"""角色卡与仿真提示词的读取、分节和按模式选择。

两层分工（参考 dsh-qq-main 的 roles/<角色>.md + persona.prefix）：
- 角色卡：只写「你是谁」——身份、性格、语气、和玩家的关系；
- 仿真提示词：只写「怎么陪看」——安全边界、输出协议、反 AI 味、吐槽/预测规则。

两个文件都支持标题级模式标记：
    ## 说话风格〔compact〕  只在第一句的快路径注入
    ## 完整示例〔full〕      只在完整回复/追问路径注入
    ## 安全边界〔always〕    两条路径都注入
没有标记的小节默认 always。标记会在注入前从标题里去掉。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

VALID_MODES = {"compact", "full"}
_MODE_TAG = re.compile(r"[\[〔（(]\s*(compact|full|always)\s*[\]〕）)]", re.IGNORECASE)
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


@dataclass(frozen=True)
class PromptSection:
    """Markdown 里的一个小节；mode 为 always / compact / full。"""

    mode: str
    heading: str | None
    lines: tuple[str, ...]


def _section_mode(heading: str) -> str:
    match = _MODE_TAG.search(heading)
    return match.group(1).lower() if match else "always"


def _clean_heading(heading: str) -> str:
    cleaned = _MODE_TAG.sub("", heading)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def parse_sections(text: str) -> list[PromptSection]:
    """按 Markdown 标题切小节；标题里的模式标记会被去掉。"""
    sections: list[dict] = []
    current: dict | None = None
    for line in str(text or "").splitlines():
        heading = _HEADING.match(line)
        if not heading:
            if current is None:
                current = {"mode": "always", "heading": None, "lines": []}
                sections.append(current)
            current["lines"].append(line)
            continue
        raw_title = heading.group(2)
        title = _clean_heading(raw_title)
        rendered = f"{heading.group(1)} {title}".rstrip()
        current = {
            "mode": _section_mode(raw_title),
            "heading": rendered,
            "lines": [rendered],
        }
        sections.append(current)
    return [
        PromptSection(item["mode"], item["heading"], tuple(item["lines"]))
        for item in sections
    ]


def select_sections(text: str, mode: str = "full") -> str:
    """取出指定模式适用的小节（always + 该模式），去掉标记并压缩空行。"""
    mode = mode if mode in VALID_MODES else "full"
    parts: list[str] = []
    for section in parse_sections(text):
        if section.mode not in {"always", mode}:
            continue
        body = "\n".join(section.lines).strip()
        if body:
            parts.append(body)
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(parts)).strip()


def load_role_card(persona_dir: str | Path) -> str:
    """读取角色卡；优先 character.md，回退到 SillyTavern V2 的 card.json。"""
    root = Path(persona_dir)
    markdown = root / "character.md"
    if markdown.is_file():
        text = markdown.read_text(encoding="utf-8").strip()
        if text:
            return text
    card_path = root / "card.json"
    if not card_path.is_file():
        raise FileNotFoundError(f"角色卡不存在：{markdown} 或 {card_path}")
    try:
        card = json.loads(card_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"角色卡格式错误：{card_path}") from exc
    data = card.get("data", card) if isinstance(card, dict) else {}
    if not isinstance(data, dict):
        raise ValueError(f"角色卡 data 必须是对象：{card_path}")
    system_prompt = str(data.get("system_prompt") or "").strip()
    if system_prompt:
        return system_prompt
    # 没有 system_prompt 时，用 V2 的常用字段拼一个最小角色卡。
    parts = [
        str(data.get("description") or "").strip(),
        str(data.get("personality") or "").strip(),
        str(data.get("scenario") or "").strip(),
    ]
    text = "\n\n".join(part for part in parts if part).strip()
    if not text:
        raise ValueError(f"角色卡没有可用内容：{card_path}")
    return text


def load_simulation(persona_dir: str | Path) -> str:
    """读取仿真提示词；缺失时直接报错，避免安全边界静默消失。"""
    path = Path(persona_dir) / "simulation.md"
    if not path.is_file():
        raise FileNotFoundError(f"仿真提示词不存在：{path}")
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"仿真提示词为空：{path}")
    return text
