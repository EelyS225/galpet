"""Game-independent dialogue regions, validation and stable text deduplication."""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

_NAME_WORDS = r"[^\W\d_]+(?:[ ·・.'’\-][^\W\d_]+)*"
_NAME_LABEL = rf"(?:{_NAME_WORDS}|「(?:{_NAME_WORDS}\?*|\?{{1,8}})」)"
_SPEAKER = re.compile(
    rf"(?P<name>{_NAME_LABEL}\?*)?(?:\((?P<note>{_NAME_LABEL}\?*|\?{{1,8}})\)\?*)?"
)


def clean_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=[\u3400-\u9fff\u3040-\u30ff])\s+(?=[\u3400-\u9fff\u3040-\u30ff])", "", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def text_key(text: str) -> str:
    return re.sub(r"\s+", "", clean_text(text))


def same_dialogue(first: str, second: str) -> bool:
    """连续正文匹配超过 90% 就视为同一句，忽略全半角和排版空白。"""
    first, second = text_key(first), text_key(second)
    return bool(first and second) and SequenceMatcher(None, first, second, autojunk=False).ratio() > .90


def clean_speaker(text: str) -> str:
    value = clean_text(text).strip("… .·•・")
    # OCR 可能将问号、圆括号和直角引号识别成同一行的独立框。
    return re.sub(r"\s*([()?「」])\s*", r"\1", value)


@dataclass(frozen=True)
class Region:
    left: float
    top: float
    right: float
    bottom: float

    def __post_init__(self):
        if not (0 <= self.left < self.right <= 1 and 0 <= self.top < self.bottom <= 1):
            raise ValueError("OCR 区域必须满足 0 <= left < right <= 1，0 <= top < bottom <= 1")

    def pixels(self, width: int, height: int) -> tuple[int, int, int, int]:
        return (int(width * self.left), int(height * self.top),
                int(width * self.right), int(height * self.bottom))


@dataclass(frozen=True)
class DialogueLayout:
    speaker: Region
    text: Region
    max_speaker_chars: int = 24
    ignored_names: tuple[str, ...] = ("跳过", "自动", "继续", "菜单", "返回", "确认", "取消", "Skip", "Auto")
    # 保留旧配置字段以便读取，但旁白回退已禁用。
    allow_narrator: bool = False
    subtitle_speaker: Region | None = None

    @classmethod
    def load(cls, profile: str, path: str = "") -> DialogueLayout:
        if path:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return cls(Region(*data["speaker"]), Region(*data["text"]),
                       int(data.get("max_speaker_chars", 24)),
                       tuple(data.get("ignored_names", cls.__dataclass_fields__["ignored_names"].default)),
                       False,
                       Region(*data["subtitle_speaker"]) if data.get("subtitle_speaker") else None)
        if profile == "zzz":
            # 两种姓名高度分开裁剪，不能让剧情第一行落入主姓名区。
            # 正文留出双行长句边缘，仍排除两侧 HUD 和桌宠气泡。
            return cls(Region(.38, .725, .62, .765), Region(.21, .80, .79, .90),
                       max_speaker_chars=12,
                       subtitle_speaker=Region(.40, .77, .60, .80))
        return cls(Region(.10, .65, .90, .73), Region(.10, .74, .90, .95))

    def valid_speaker(self, value: str) -> bool:
        if "\n" in value or "\r" in value:
            return False
        value = clean_speaker(value)
        if not value or len(value) > self.max_speaker_chars:
            return False
        if any(word in value for word in ("活跃度", "剩余时间", "主线章节", "教学", "等级", "奖励进度")):
            return False
        ignored = {name.casefold() for name in self.ignored_names}
        if value.casefold() in ignored:
            return False
        # 神秘角色常显示为“？？？”；OCR 可能带省略号，先去掉再判断。
        if re.fullmatch(r"\?{1,8}", value):
            return True
        match = _SPEAKER.fullmatch(value)
        if not match:
            return False
        name = (match["name"] or match["note"]).rstrip("?")
        # 引号保留在入库姓名中，菜单词与单字母检查使用其中的名字。
        name = name.removeprefix("「").removesuffix("」").rstrip("?")
        if name in {"旁白", "系统提示", "前往", "前仕", "领取", "已完成", "INGO", "BINGO", "SELECT", "TEAM"}:
            return False
        if name.casefold() in ignored:
            return False
        return not (name.isascii() and len(name) == 1)


@dataclass(frozen=True)
class Dialogue:
    speaker: str
    text: str


class DialogueFilter:
    """默认姓名和正文连续两帧稳定后记录；连续近似正文去重，并保留短时间精确防抖。"""

    def __init__(self, stable_frames: int = 2):
        self.stable_frames = stable_frames
        self.seen: OrderedDict[str, float] = OrderedDict()
        self.last_committed = None
        self.last_text = ""
        self.reset()

    def reset(self):
        self.pending = None
        self.count = 0

    @staticmethod
    def digest(text: str) -> str:
        return hashlib.sha256(text_key(text).encode("utf-8")).hexdigest()

    def observe(self, dialogue: Dialogue | None) -> Dialogue | None:
        if dialogue is None:
            self.reset()
            return None
        key = (text_key(dialogue.speaker), text_key(dialogue.text))
        self.count = self.count + 1 if key == self.pending else 1
        self.pending = key
        digest = self.digest(dialogue.text)
        recent = time.monotonic() - self.seen.get(digest, float('-inf')) < 30
        if (self.count < self.stable_frames or same_dialogue(self.last_text, dialogue.text)
                or digest == self.last_committed or recent):
            return None
        return dialogue

    def commit(self, dialogue: Dialogue):
        digest = self.digest(dialogue.text)
        self.last_committed = digest
        self.last_text = dialogue.text
        self.seen[digest] = time.monotonic()
        self.seen.move_to_end(digest)
        while len(self.seen) > 128:
            self.seen.popitem(last=False)
