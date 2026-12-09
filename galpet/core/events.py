"""所有采集适配器共用的当前页事件。

适配器只发已经显示的内容；数据库再给每行加 id，检索层只允许 cursor 之前的行。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any

EVENT_KINDS = {
    "line",
    "page_stable",
    "choice",
    "jump",
    "scene",
    "bgm",
    "sprite",
    "end",
    "game_start",
    "game_exit",
}

LINE_KINDS = {"line", "page_stable"}


def _clean_text(value: Any) -> str | None:
    # 统一换行并去掉首尾空白；空文本视为 None。
    if value is None:
        return None
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return text.strip() or None


@dataclass(frozen=True)
class GameEvent:
    game_id: str
    session_id: str
    source: str
    kind: str
    ts: float = field(default_factory=time.time)
    seq: int | None = None
    speaker: str | None = None
    text: str | None = None
    scene_label: str | None = None
    page_no: int | None = None
    branch_key: str | None = None
    choices: list[str] | None = None
    sprites: list[str] | None = None
    bg: str | None = None
    bgm: str | None = None
    waiting_input: bool | None = None

    def __post_init__(self) -> None:
        if not self.game_id:
            raise ValueError("game_id is required")
        if not self.session_id:
            raise ValueError("session_id is required")
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"unknown event kind: {self.kind!r}")
        if self.kind == "line" and not self.text:
            raise ValueError("line events require text")
        object.__setattr__(self, "text", _clean_text(self.text))
        object.__setattr__(self, "speaker", str(self.speaker).strip() if self.speaker else None)
        object.__setattr__(self, "scene_label", str(self.scene_label).strip() if self.scene_label else None)
        object.__setattr__(self, "bg", str(self.bg).strip() if self.bg else None)
        object.__setattr__(self, "bgm", str(self.bgm).strip() if self.bgm else None)
        if self.choices is not None:
            object.__setattr__(self, "choices", [str(c) for c in self.choices if str(c).strip()])
        if self.sprites is not None:
            object.__setattr__(self, "sprites", [str(s) for s in self.sprites if str(s).strip()])

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GameEvent":
        if not isinstance(data, dict):
            raise TypeError("event must be a JSON object")
        return cls(
            game_id=str(data.get("game_id", "")).strip(),
            session_id=str(data.get("session_id", "")).strip(),
            source=str(data.get("source", "unknown")).strip() or "unknown",
            kind=str(data.get("kind", "")).strip(),
            ts=float(data.get("ts") or time.time()),
            seq=int(data["seq"]) if data.get("seq") is not None else None,
            speaker=data.get("speaker"),
            text=data.get("text"),
            scene_label=data.get("scene_label"),
            page_no=int(data["page_no"]) if data.get("page_no") is not None else None,
            branch_key=data.get("branch_key"),
            choices=data.get("choices"),
            sprites=data.get("sprites"),
            bg=data.get("bg"),
            bgm=data.get("bgm"),
            waiting_input=data.get("waiting_input"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))

    @property
    def text_hash(self) -> str:
        # 台词去重/检索用；说话人参与计算，避免不同角色的同一句话混淆。
        payload = f"{self.speaker or ''}\x1f{self.text or ''}".encode("utf-8", "replace")
        return hashlib.sha1(payload).hexdigest()

    @property
    def is_line(self) -> bool:
        return self.kind in LINE_KINDS and bool(self.text)

    @property
    def is_intensity_signal(self) -> bool:
        return self.kind in {"choice", "jump", "scene", "bgm", "sprite", "end"}

    def short(self) -> str:
        speaker = f"{self.speaker}: " if self.speaker else ""
        text = (self.text or "").replace("\n", " ")
        if len(text) > 60:
            text = text[:57] + "..."
        return f"[{self.kind}] {speaker}{text}"
