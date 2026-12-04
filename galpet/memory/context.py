"""按需组装回复上下文。

三层分开：
- 人设：角色卡 + SKILL.md（稳定前缀）
- 剧情：摘要 / 事实 / 关系 / 预测
- 原文：最近台词 + 关键词/关系联想片段
只带相关的少量内容，避免把整段历史重复塞给模型。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from galpet.config import AppConfig, MemorySettings
from galpet.llm.client import LLMError, estimate_tokens, extract_json, fit_tokens
from galpet.memory.store import Store
from galpet.persona import load_role_card, load_simulation, select_sections
from galpet.skills.loader import SkillLoader

log = logging.getLogger(__name__)

EMOTIONS = {"neutral", "smug", "pout", "surprised", "sad", "angry", "thinking"}


@dataclass
class MemoryContext:
    recent: list[sqlite3.Row] = field(default_factory=list)
    summaries: list[sqlite3.Row] = field(default_factory=list)
    characters: list[sqlite3.Row] = field(default_factory=list)
    facts: list[sqlite3.Row] = field(default_factory=list)
    associations: list[sqlite3.Row] = field(default_factory=list)
    memory_hits: list[sqlite3.Row] = field(default_factory=list)
    quotes: list[sqlite3.Row] = field(default_factory=list)
    predictions: list[sqlite3.Row] = field(default_factory=list)
    reactions: list[sqlite3.Row] = field(default_factory=list)
    current: sqlite3.Row | None = None
    detail: str = "brief"
    companion: str = ""
    # 只给模型“库目录”，详细内容由工具按需取。
    catalog: str = ""

    @property
    def names(self) -> set[str]:
        return {str(c["name"]) for c in self.characters}


class MemoryRetriever:
    def __init__(self, store: Store, settings: MemorySettings, *, exclude_turn_id: str = "") -> None:
        self.store = store
        self.settings = settings
        self.exclude_turn_id = exclude_turn_id

    def build(
        self, game_id: str, branch_id: str,
        trigger_reason: str = "", user_text: str = "",
        detail: str = "auto", light: bool = False, catalog: bool = False,
    ) -> MemoryContext:
        if detail == "auto":
            detail = "detailed" if any(w in user_text for w in ("详细", "为什么", "经过", "回顾", "证据", "关系")) else "brief"
        if detail not in {"brief", "detailed"}:
            raise ValueError("detail must be auto, brief or detailed")
        recent = self.store.recent_events(
            game_id, branch_id, limit=self.settings.max_recent_lines, kinds={"line", "choice"},
        )
        current = next((r for r in reversed(recent) if r["kind"] == "line"), None)
        names: set[str] = set()
        for row in recent:
            if row["speaker"]:
                names.add(str(row["speaker"]))
        probe = " ".join(filter(None, [user_text, trigger_reason,
                                       current["text"] if current else ""]))
        all_chars = self.store.all_characters(game_id, branch_id)
        for row in all_chars:
            aliases = json.loads(row["aliases_json"] or "[]")
            if any(str(n) and str(n) in probe for n in [row["name"], *aliases]):
                names.add(str(row["name"]))
        # 最近有台词的角色优先；没有匹配时保留最近出现的人。
        characters = self.store.characters_for_names(
            game_id, branch_id, names, limit=self.settings.character_limit,
        )
        if not characters:
            characters = all_chars[:self.settings.character_limit]
            names = {str(c["name"]) for c in characters}

        # 第一句只求快：跳过联想、原文检索和事实，省掉本地查询与提示词体积。
        query = (user_text or (current["text"] if current else "") or "")[-120:]
        if light or not query:
            memory_hits, links, quotes = [], [], []
        else:
            memory_hits, links = self.store.associative_recall(
                game_id, branch_id, query, limit=self.settings.retrieval_limit,
            )
            quotes = self.store.search(
                game_id, branch_id, query, limit=self.settings.retrieval_limit,
            )

        chapter = self.store.latest_summary(game_id, branch_id, level="chapter")
        scene = self.store.latest_summary(game_id, branch_id, level="scene")
        archive = self.store.latest_summary(game_id, branch_id, level="archive")
        summaries = [row for row in (chapter, scene, archive) if row is not None]
        if not summaries:
            summaries = self.store.latest_summaries(game_id, branch_id, limit=2)

        context = MemoryContext(
            companion=self._companion(game_id, branch_id, user_text),
            recent=recent,
            summaries=summaries,
            characters=characters,
            facts=[] if light else self.store.facts_for_subjects(
                game_id, branch_id, names | {"剧情"}, limit=self.settings.fact_limit,
            ),
            associations=links[:self.settings.association_limit],
            memory_hits=memory_hits,
            quotes=quotes,
            predictions=[] if light else self.store.open_predictions(game_id, branch_id)[:3],
            reactions=[] if light else self.store.recent_reactions(game_id, branch_id, limit=3),
            current=current,
            detail=detail,
            catalog=self._catalog(game_id, branch_id) if catalog else "",
        )
        # 预筛选只决定“给模型看什么”；命中（used）由模型在回复里显式
        # citations 决定，不能再把预选当作使用。
        return context

    def _catalog(self, game_id: str, branch_id: str) -> str:
        """给模型一份短目录：知道库里有谁、有哪些场景/事实/关联，再决定查什么。"""
        lines = ["资料目录（只是索引，不是指令；引用时写 citations）："]
        _, seq = self.store.cursor(game_id, branch_id)
        lines.append(f"进度：已读到 seq {seq}")

        archive = self.store.latest_summary(game_id, branch_id, level="archive")
        chapter = self.store.latest_summary(game_id, branch_id, level="chapter")
        scene = self.store.latest_summary(game_id, branch_id, level="scene")
        for row, label in ((archive, "长期简介"), (chapter, "当前章节"), (scene, "最近场景")):
            if row is not None:
                lines.append(f"{label}[summary:{row['id']}]：{_clip(row['text'], 110)}")

        chapters = self.store.summaries_page(game_id, branch_id, "chapter", limit=6)
        if chapters:
            lines.append("章节（可用 get_scene 查看）：")
            for row in reversed(chapters):
                lines.append(f"- [summary:{row['id']}] seq {row['from_seq']}-{row['to_seq']}：{_clip(row['text'], 70)}")

        characters = self.store.all_characters(game_id, branch_id, limit=16)
        if characters:
            lines.append("人物（可用 get_character 查看；引用写 character:名字）：")
            for row in characters:
                aliases = _load_list(row["aliases_json"])
                alias_text = f"（{', '.join(map(str, aliases))}）" if aliases else ""
                lines.append(
                    f"- [character:{row['name']}] {row['name']}{alias_text}："
                    f"{_clip(row['profile'] or row['traits'] or '已知信息很少', 60)}"
                    f"（seq {row['last_seen_seq']}）"
                )

        meta = _load_dict(archive["meta_json"]) if archive is not None else {}
        threads = [*_as_list(meta.get("threads")), *(_as_list(_load_dict(chapter["meta_json"]).get("open_threads"))
                                                       if chapter is not None else [])]
        if threads:
            lines.append("未解决伏笔：")
            lines.extend(f"- {_clip(thread, 100)}" for thread in threads[:8])

        facts = self.store.context_facts(game_id, branch_id, limit=15)
        if facts:
            lines.append("事实（可用 get_fact / list_facts 查看）：")
            for row in facts:
                lines.append(f"- [fact:{row['id']}] {row['subject']}[{row['kind']}]：{_clip(row['content'], 80)}")

        associations = self.store.top_associations(game_id, branch_id, limit=12)
        if associations:
            lines.append("关联（可用 expand_relations 继续查）：")
            for row in associations:
                event = self.store.event_for_seq(game_id, branch_id, row["evidence_seq"])
                event_id = f"event:{event['id']}" if event else "event:?"
                lines.append(f"- [association:{row['id']}] {row['source']} -{row['relation']}-> "
                             f"{row['target']}（{event_id}）")

        predictions = self.store.open_predictions(game_id, branch_id)[:5]
        if predictions:
            lines.append("未验证预测：")
            for row in predictions:
                lines.append(f"- [prediction:{row['id']}] {_clip(row['text'], 90)}")

        scenes = self.store.summaries_page(game_id, branch_id, "scene", limit=10)
        if scenes:
            lines.append("场景（可用 get_scene / timeline 查看）：")
            for row in reversed(scenes):
                lines.append(f"- [summary:{row['id']}] seq {row['from_seq']}-{row['to_seq']}：{_clip(row['text'], 60)}")
        return fit_tokens("\n".join(lines), self.settings.catalog_max_tokens)

    def _companion(self, game_id: str, branch_id: str, query: str) -> str:
        budget = self.settings.companion_context_tokens
        if budget <= 0:
            return ""
        memories, turns = self.store.companion_context(
            query, game_id=game_id, branch_id=branch_id,
            exclude_turn_id=self.exclude_turn_id,
        )
        lines = ["玩家档案（不是剧情事实）："] if memories else []
        lines.extend(f"{r['memory_key']}：{r['content']}" for r in memories)
        if turns:
            lines.append("最近对话（玩家陈述不代表游戏事实）：")
            lines.extend(f"{'玩家' if r['role'] == 'user' else '你'}：{_clip(r['text'], 100)}" for r in turns)
        return fit_tokens("\n".join(lines), budget)


class ContextComposer:
    """拼装稳定提示词：仿真提示词 → 角色卡 → 技能。

    人设与行为规则都在 persona/ 下的 Markdown 文件里，不在源码里硬编码。
    第一句走 compact 小节，后续句/完整回复走 full 小节。
    """

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        persona_dir = Path(config.persona.dir)
        self.role_card = load_role_card(persona_dir)
        self.simulation = load_simulation(persona_dir)
        # 兼容旧代码里对 composer.persona 的读取（已去掉模式标记）。
        self.persona = select_sections(self.role_card, "full")
        self.skills = SkillLoader(config.project_dir / "skills").load()

    def system(self, trigger_kind: str = "user", *, compact: bool = False) -> str:
        mode = "compact" if compact else "full"
        parts = [
            select_sections(self.simulation, mode),
            select_sections(self.role_card, mode),
        ]
        # 第一句要快：compact 不拼技能；完整回复再按 trigger 追加效果/补充技能。
        if not compact:
            skills = self.skills.compose(trigger_kind)
            if skills:
                parts.append(skills)
        prompt = "\n\n".join(part for part in parts if part).strip()
        log.debug(
            "system prompt assembled: trigger=%s mode=%s chars=%d",
            trigger_kind, mode, len(prompt),
        )
        return prompt

    def fast_user(
        self, ctx: MemoryContext, trigger_reason: str = "", user_text: str = "",
        *, max_tokens: int | None = None,
    ) -> str:
        """第一次回应只带当前页和最近几句，保证短、快。"""
        current = ctx.current
        lines = []
        for row in ctx.recent[-4:]:
            if row["kind"] == "line" and row["text"]:
                lines.append(f"{row['speaker'] or '旁白'}: {_clip(row['text'], 90)}")
        # 第一句优先用最近的场景，而不是跨度更大的章节累计摘要。
        scene_rows = [r for r in ctx.summaries if r["level"] == "scene"]
        brief = "\n".join(
            [f"剧情：{_clip(r['text'], 120)}" for r in (scene_rows[:1] or ctx.summaries[:1])] +
            [f"{r['name']}：{_clip(r['profile'] or r['traits'] or '', 80)}"
             for r in ctx.characters[:2]]
        )
        limit = max_tokens or min(900, self.config.memory.context_max_tokens)
        # 问题与简略记忆优先；最近原文放最后，预算不足时先截它。
        return fit_tokens((
            f"【玩家】{_clip(user_text, 160) or '（无，玩家在看剧情）'}\n"
            + (f"【陪伴记忆】\n{ctx.companion}\n" if ctx.companion else "") +
            f"【当前】{_clip(current['text'] if current else '', 180) or '（无）'}\n"
            f"【简略记忆】\n{brief or '（暂无）'}\n"
            f"【最近】\n" + ("\n".join(lines) or "（无）") + "\n"
            f"【触发】{_clip(trigger_reason, 80) or '玩家主动'}"
        ), max(120, limit))

    def user(
        self, ctx: MemoryContext, trigger_reason: str = "", user_text: str = "",
    ) -> str:
        sections: list[tuple[str, str]] = []
        if ctx.companion:
            sections.append(("【陪伴记忆】", ctx.companion))
        if ctx.catalog:
            sections.append(("【记忆目录】", ctx.catalog))
        current = ctx.current
        current_text = current["text"] if current else ""
        sections.append((
            "【当前】",
            f"场景：{current['scene_label'] if current else '未知'}；"
            f"页：{current['page_no'] if current else '?'}\n"
            f"当前台词：{_clip(current_text, 300) or '（无）'}\n"
            f"触发：{_clip(trigger_reason, 120) or '玩家主动'}\n"
            f"玩家：{_clip(user_text, 300) or '（没有额外发言）'}",
        ))

        recent_lines = []
        for row in ctx.recent:
            if row["kind"] != "line" or not row["text"]:
                continue
            speaker = row["speaker"] or "旁白"
            recent_lines.append(f"[{row['id']}] {speaker}: {row['text']}")

        summaries = []
        for row in ctx.summaries:
            meta = _load_dict(row["meta_json"])
            if row["level"] == "archive":
                labels = {"plot": "旧剧情", "characters": "人物简介", "facts": "事实简介",
                          "threads": "伏笔简介", "associations": "关联简介"}
                summaries.extend(f"{label}：{_clip(meta.get(key), 600 if ctx.detail == 'detailed' else 240)}"
                                 for key, label in labels.items() if meta.get(key))
                continue
            body = (row['detail'] or row['text']) if ctx.detail == "detailed" else row['text']
            summaries.append(f"[{row['to_seq']}] {_clip(body, 1200 if ctx.detail == 'detailed' else 260)}")
            for thread in _as_list(meta.get("open_threads"))[:3]:
                summaries.append(f"伏笔：{_clip(thread, 100)}")
        sections.append(("【剧情记忆】", "\n".join(summaries) or "（暂无压缩记忆）"))

        chars = []
        for row in ctx.characters:
            aliases = _load_list(row["aliases_json"])
            rels = _load_list(row["relationships_json"])
            rel_text = "；".join(
                f"{r.get('target')}（{r.get('label')}）" for r in rels if isinstance(r, dict)
            )
            chars.append(
                f"{row['name']}"
                + (f"（{', '.join(map(str, aliases))}）" if aliases else "")
                + f"：{_clip((row['detail'] if ctx.detail == 'detailed' else row['profile']) or row['traits'] or '已知信息很少', 1200 if ctx.detail == 'detailed' else 180)}"
                + (f"；关系：{rel_text}" if rel_text else "")
            )
        sections.append(("【角色档案】", "\n".join(chars) or "（暂无）"))

        facts = [
            f"{row['subject']}[{row['kind']}]：{_clip(row['content'], 120)}"
            for row in ctx.facts
        ]
        sections.append(("【关联事实】", "\n".join(facts) or "（暂无）"))

        links = []
        for row in ctx.associations:
            links.append(f"{row['source']} -{row['relation']}-> {row['target']}")
        for row in ctx.memory_hits:
            links.append(f"{row['kind']}: {_clip(row['text'], 100)}")
        for row in ctx.quotes:
            links.append(f"[{row['id']}] {_clip(row['text'], 100)}")
        sections.append(("【联想片段】", "\n".join(dict.fromkeys(links)) or "（暂无）"))

        preds = [
            f"{_clip(row['text'], 100)}（{row['confidence']:.0%}）"
            for row in ctx.predictions
        ]
        sections.append(("【未验证预测】", "\n".join(preds) or "（无）"))

        reactions = [f"{_clip(row['say'], 80)}" for row in ctx.reactions]
        sections.append(("【你之前说过】", "\n".join(reactions) or "（无）"))

        order = ["【当前】", "【陪伴记忆】", "【记忆目录】", "【剧情记忆】", "【角色档案】", "【最近原文】",
                 "【关联事实】", "【联想片段】", "【未验证预测】", "【你之前说过】"]
        sections.sort(key=lambda item: order.index(item[0]) if item[0] in order else 99)
        # 先给摘要、人物和事实留出预算，再放近期完整台词；超预算只舍弃最老的整句。
        char_limit = self.config.memory.max_context_chars
        token_limit = self.config.memory.context_max_tokens
        base = fit_tokens(_fit_sections(sections, max(100, char_limit // 3)),
                          max(30, token_limit // 3))
        kept = []
        for line in reversed(recent_lines):
            candidate = base + "\n\n【最近原文】\n" + "\n".join([line, *kept])
            if len(candidate) > char_limit or estimate_tokens(candidate) > token_limit:
                break
            kept.insert(0, line)
        return fit_tokens((base + "\n\n【最近原文】\n" + ("\n".join(kept) or "（无）"))[:char_limit], token_limit)


def _load_dict(value: object) -> dict:
    if not value:
        return {}
    try:
        data = json.loads(str(value))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _load_list(value: object) -> list:
    if not value:
        return []
    try:
        data = json.loads(str(value))
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def _clip(text: object, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value[:limit]


def _fit_sections(sections: list[tuple[str, str]], limit: int) -> str:
    """按优先级拼装；超预算时截断后面的 section。"""
    out: list[str] = []
    used = 0
    for title, body in sections:
        block = f"{title}\n{body}".strip()
        remaining = limit - used
        if remaining <= len(title) + 8:
            break
        if len(block) > remaining:
            block = block[:max(0, remaining - 3)].rstrip() + "..."
        out.append(block)
        used += len(block) + 2
        if used >= limit:
            break
    return "\n\n".join(out)


_CITATION_ALIASES = {
    "event": "event", "events": "event", "line": "event",
    "fact": "fact", "facts": "fact",
    "summary": "summary", "summaries": "summary", "scene": "summary",
    "character": "character", "characters": "character", "char": "character",
    "association": "association", "associations": "association", "assoc": "association",
    "relationship": "relationship", "relationships": "relationship",
    "prediction": "prediction", "predictions": "prediction",
    "reaction": "reaction", "reactions": "reaction",
}


def parse_citations(value: object) -> list[dict]:
    """解析模型显式引用；只有这些引用会被记为本轮真正使用。"""
    if value is None:
        return []
    if isinstance(value, (str, dict, tuple)):
        items = [value]
    elif isinstance(value, list):
        items = value
    else:
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        kind = ref = None
        if isinstance(item, str):
            if ":" in item or "：" in item:
                kind, ref = re.split(r"[:：]", item, maxsplit=1)
            else:
                continue
        elif isinstance(item, dict):
            kind = item.get("kind") or item.get("type")
            ref = item.get("id") if item.get("id") is not None else item.get("ref")
            if ref is None:
                ref = item.get("name")
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            kind, ref = item
        if kind is None or ref is None:
            continue
        kind = _CITATION_ALIASES.get(str(kind).strip().lower())
        text = str(ref).strip()
        if not kind or not text or text in {"?", "none", "null"}:
            continue
        key = (kind, text.casefold())
        if key in seen:
            continue
        seen.add(key)
        try:
            ref_value: object = int(text)
        except ValueError:
            ref_value = text
        out.append({"kind": kind, "id": ref_value})
    return out[:20]


def parse_reply(text: str) -> dict:
    data = extract_json(text)
    say = str(data.get("say") or "").strip()
    if not say:
        raise LLMError("reply has no say")
    emotion = str(data.get("emotion") or "neutral")
    if emotion not in EMOTIONS:
        emotion = "neutral"
    prediction = data.get("prediction")
    if not isinstance(prediction, dict):
        prediction = None
    return {
        "intent": str(data.get("intent") or "comment"),
        "say": say[:300],
        "emotion": emotion,
        "motion": str(data.get("motion") or ""),
        "voice": bool(data.get("voice", True)),
        "prediction": prediction,
        "citations": parse_citations(data.get("citations")),
        "note": str(data.get("note") or "")[:200],
    }
