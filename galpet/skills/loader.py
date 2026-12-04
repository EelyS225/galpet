"""读取 skills/*/SKILL.md。

格式与 Claude Code Skill 类似：frontmatter + Markdown。调度器按触发类型选技能；
技能本身不能授予联网或文件权限。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

ALWAYS = {"always", "*"}


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    when_to_use: tuple[str, ...]
    tools: tuple[str, ...]
    model: str
    body: str
    path: Path

    def applies_to(self, trigger: str) -> bool:
        return bool(set(self.when_to_use) & (ALWAYS | {trigger}))


def _parse_list(value: str) -> tuple[str, ...]:
    value = value.strip()
    if not value:
        return ()
    if value.startswith("["):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return tuple(str(item).strip() for item in parsed if str(item).strip())
        except json.JSONDecodeError:
            pass
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _parse_skill(path: Path) -> Skill | None:
    # 只解析本项目用到的简单 frontmatter；不引 YAML 依赖。
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return None

    meta: dict[str, str] = {}
    for raw in lines[1:end]:
        if ":" not in raw:
            continue
        key, value = raw.split(":", 1)
        meta[key.strip().lower()] = value.strip()

    body = "\n".join(lines[end + 1:]).strip()
    name = meta.get("name") or path.parent.name
    return Skill(
        name=name,
        description=meta.get("description", ""),
        when_to_use=_parse_list(meta.get("when_to_use", "always")),
        tools=_parse_list(meta.get("tools", "")),
        model=meta.get("model", "text"),
        body=body,
        path=path,
    )


class SkillLoader:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._skills: dict[str, Skill] = {}

    def load(self) -> "SkillLoader":
        self._skills.clear()
        for path in sorted(self.root.glob("*/SKILL.md")):
            try:
                skill = _parse_skill(path)
            except OSError as exc:
                log.warning("cannot read skill %s: %s", path, exc)
                continue
            if skill is None:
                log.warning("invalid skill frontmatter: %s", path)
                continue
            self._skills[skill.name] = skill
        log.info("loaded %d skills from %s", len(self._skills), self.root)
        return self

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def for_trigger(self, trigger: str) -> list[Skill]:
        return [s for s in self._skills.values() if s.applies_to(trigger)]

    def all(self) -> list[Skill]:
        return list(self._skills.values())

    def compose(self, trigger: str) -> str:
        skills = self.for_trigger(trigger)
        parts = []
        for skill in skills:
            parts.append(f"## Skill: {skill.name}\n{skill.body}")
        return "\n\n".join(parts)
