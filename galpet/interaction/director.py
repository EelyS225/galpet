"""交互导演：轻量首句先开口，后续一次生成多句并逐句预合成、播放。

线程分工：
- 生成线程：先用少量上下文出一句，再按需查询记忆，一次生成剩余句子。
- 播放线程：SpeechStream 顺序播放，播放阻塞时生成线程继续跑。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Iterator

from galpet.agent import TOOLS, MemoryTools
from galpet.config import AppConfig
from galpet.core.trace import TRACE
from galpet.interaction.modes import (
    MOVE_ORDER,
    ReplyTool,
    classify_reply_tool,
    get_reply_tool,
    suggest_flow,
)
from galpet.interaction.prompts import (
    JSON_RULES,
    fast_rules,
    followup_rules,
    followup_user,
    move_menu,
)
from galpet.interaction.speech import ConsoleSink, SpeechSink, SpeechStream, Utterance
from galpet.llm.client import LLMClient, LLMError, estimate_tokens, extract_json
from galpet.memory.context import (
    EMOTIONS,
    ContextComposer,
    MemoryRetriever,
    parse_citations,
)
from galpet.memory.store import Store

log = logging.getLogger(__name__)

_SENTENCE = re.compile(r"[^。！？!?]+[。！？!?]*")
_WHITESPACE = re.compile(r"\s+")
_TRIGGER_TEXT = {
    "idle": "玩家在这页停了一会儿",
    "intensity": "剧情刚才有明显变化",
}


class InteractionDirector:
    def __init__(
        self,
        config: AppConfig,
        store: Store,
        llm: LLMClient,
        composer: ContextComposer,
        *,
        reader_factory: Callable[[], Store] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.llm = llm
        self.composer = composer
        self.settings = config.agent
        # 后台生成使用独立只读连接，避免和主循环共享事务。
        self.reader_factory = reader_factory or (lambda: Store.reader(self.store.db_path))

    def start(
        self,
        game_id: str,
        branch_id: str,
        *,
        trigger_kind: str,
        trigger_reason: str = "",
        user_text: str = "",
        sink: SpeechSink | None = None,
        tool: ReplyTool | None = None,
    ) -> SpeechStream:
        tool = tool or classify_reply_tool(trigger_kind, user_text)
        event_id, seq = self.store.cursor(game_id, branch_id)
        stream = SpeechStream(sink or ConsoleSink(game_id), name=f"interaction-{game_id}")
        stream.anchor_event_id = event_id
        stream.anchor_seq = seq
        stream.tool_name = tool.name
        stream.moves = [tool.name]
        stream.branch_id = branch_id
        stream.trigger_kind = trigger_kind
        stream.turn_id = uuid.uuid4().hex[:12]
        stream.game_id = game_id
        stream.user_text = user_text
        if user_text:
            self.store.add_companion_turn(
                stream.turn_id, "user", user_text, game_id=game_id,
                branch_id=branch_id, at_seq=seq,
            )
        TRACE.emit(
            "turn_start", turn_id=stream.turn_id, game_id=game_id,
            branch_id=branch_id, trigger_kind=trigger_kind,
            trigger_reason=trigger_reason, user_text=user_text,
            tool=tool.name, anchor_seq=seq, anchor_event_id=event_id,
        )
        generator = self._produce(
            stream, game_id, branch_id, trigger_kind, trigger_reason, user_text,
            tool, event_id, seq,
        )
        return stream.start(generator)

    # --------------------------------------------------------------- generator
    def _produce(
        self, stream: SpeechStream, game_id: str, branch_id: str,
        trigger_kind: str, trigger_reason: str, user_text: str,
        tool: ReplyTool, event_id: int, seq: int,
    ) -> Iterator[Utterance]:
        reader = self.reader_factory()
        generated = False
        try:
            reader.pin_cursor(game_id, branch_id, event_id, seq)
            for utterance in self._utterances(
                stream, reader, game_id, branch_id, trigger_kind,
                trigger_reason, user_text, tool,
            ):
                generated = True
                yield utterance
        finally:
            # 只读检索连接收集命中；独立写连接提交轮数，不与 UI/采集共用事务。
            if generated:
                try:
                    with Store(self.store.db_path) as usage_store:
                        usage_store.record_memory_turn(
                            game_id, branch_id, stream.turn_id, stream.citations,
                            self.config.memory, anchor_seq=stream.anchor_seq,
                        )
                except Exception:
                    log.exception("记忆命中统计提交失败")
            TRACE.emit(
                "turn_generated", turn_id=stream.turn_id, game_id=game_id,
                branch_id=branch_id, moves=stream.moves,
                delivered=[u.say for u in stream.delivered],
                cancelled=stream.cancelled, error=str(stream.error or ""),
            )
            reader.close()

    def _utterances(
        self, stream: SpeechStream, reader: Store, game_id: str, branch_id: str,
        trigger_kind: str, trigger_reason: str, user_text: str, tool: ReplyTool,
    ) -> Iterator[Utterance]:
        retriever = MemoryRetriever(reader, self.config.memory, exclude_turn_id=stream.turn_id)
        said: list[str] = []
        # 玩家提问不强行按问题类型定长度：先给硬上限，模型读完记忆后用
        # planned_total 自己决定说几句；主动搭话仍保持短。
        if user_text:
            limit = self.settings.flow_max_utterances
        else:
            limit = tool.max_utterances
        current_move = tool.name
        plan = suggest_flow(user_text, tool) if user_text else [tool.name]
        plan_cursor = 0
        # 触发原因是给内部用的；提示词里换成不会让模型误会的自然语言。
        prompt_reason = trigger_reason if user_text else _TRIGGER_TEXT.get(
            trigger_kind, trigger_reason,
        )

        # 首句统一使用短上下文接住问题，详细回答交给后续整批生成。
        try:
            ctx = retriever.build(
                game_id, branch_id, prompt_reason or "玩家主动提问", user_text,
                detail="brief", light=True,
            )
            first_max_chars = min(
                self.settings.utterance_max_chars,
                max(8, self.settings.first_utterance_max_chars),
            )
            system = (
                self.composer.system("user" if user_text else trigger_kind, compact=True)
                + "\n\n" + fast_rules(tool, first_max_chars)
            )
            user = self.composer.fast_user(
                ctx, prompt_reason, user_text,
                max_tokens=self.settings.fast_context_tokens,
            )
            TRACE.emit(
                "fast_prompt", turn_id=stream.turn_id, game_id=game_id,
                system=system, user=user, max_tokens=self.settings.fast_max_tokens,
                context_tokens=estimate_tokens(user),
                tools_enabled=False,
            )
            raw = self.llm.chat(
                system, user, json_mode=True,
                max_tokens=self.settings.fast_max_tokens, temperature=0.85,
            )
            TRACE.emit("fast_response", turn_id=stream.turn_id, game_id=game_id, raw=raw)
            first = self._parse_reply(
                raw, max_chars=first_max_chars,
                retry_system=system, retry_user=user,
                turn_id=stream.turn_id, game_id=game_id, phase="fast",
            )
            if first is not None:
                first.move = tool.name
                known: set[str] = set()
                for utterance in self._split(first, len(said), 1,
                                             max_chars=first_max_chars):
                    normalized = _normalize(utterance.say)
                    if normalized in known or any(
                        _near_duplicate(utterance.say, prev) for prev in said
                    ):
                        TRACE.emit("utterance_repeat", turn_id=stream.turn_id,
                                   game_id=game_id, phase="fast", say=utterance.say)
                        continue
                    known.add(normalized)
                    said.append(utterance.say)
                    TRACE.emit("utterance", turn_id=stream.turn_id, game_id=game_id,
                               index=utterance.index, say=utterance.say,
                               emotion=utterance.emotion, move=utterance.move,
                               phase="fast", citations=utterance.citations)
                    stream.citations.extend(utterance.citations)
                    yield utterance
        except LLMError as exc:
            # 第一句失败不终止整次回复；后续会用完整上下文继续尝试。
            log.warning("第一反应生成失败，转入完整回复：%s", exc)
            if not said:
                stream.error = exc

        if stream.cancelled or not self.settings.analysis_enabled:
            return
        if len(said) >= limit:
            return

        # 首句之后不再把整库详细内容直接塞给模型：给当前页、轻量上下文和
        # 记忆目录，让模型用工具决定查谁、查多细。
        full_ctx = retriever.build(
            game_id, branch_id, prompt_reason or "玩家追问", user_text,
            detail=tool.detail, light=True, catalog=True,
        )
        context_text = self.composer.user(full_ctx, prompt_reason, user_text)
        system = (
            self.composer.system("user" if user_text else trigger_kind)
            + "\n\n" + followup_rules(
                tool, self.settings.utterance_max_chars, flexible=bool(user_text),
                max_utterances=limit,
            )
        )
        if user_text:
            system += "\n\n" + move_menu(list(MOVE_ORDER), plan)
        tools_enabled = (bool(user_text) or tool.allow_tools) and self.settings.tool_rounds > 0
        suggested = plan[min(1, len(plan) - 1)] if user_text else ""
        user_prompt = followup_user(
            context_text, question=user_text, said=said, index=len(said), total=limit,
            last_move=current_move, suggested_move=suggested, tools_enabled=tools_enabled,
        )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user_prompt}]
        TRACE.emit("followup_prompt", turn_id=stream.turn_id, game_id=game_id,
                   index=len(said), system=system, user=user_prompt, tools_enabled=tools_enabled,
                   suggested=suggested, last_move=current_move, context_tokens=estimate_tokens(user_prompt))
        try:
            raw, evidence, ask_messages = self._ask(
                reader, messages, game_id, branch_id, turn_id=stream.turn_id,
                tools_enabled=tools_enabled, tool_rounds=self.settings.tool_rounds,
            )
            if stream.cancelled:
                return
            items = self._parse_reply(
                raw, max_chars=self.settings.utterance_max_chars, batch=True,
                retry_messages=ask_messages, turn_id=stream.turn_id, game_id=game_id, phase="followup",
            )
            TRACE.emit("followup_response", turn_id=stream.turn_id, game_id=game_id,
                       index=len(said), raw=raw, evidence=evidence,
                       parsed={"messages": [{"say": item.say, "emotion": item.emotion,
                                             "move": item.move} for item in items]})
        except LLMError as exc:
            log.warning("后续回复生成失败：%s", exc)
            if not said:
                stream.error = exc
            return
        if items and not said:
            stream.error = None
        for item in items:
            if stream.cancelled or len(said) >= limit:
                return
            if get_reply_tool(item.move) is not None:
                current_move = item.move
                if current_move in plan[plan_cursor + 1:]:
                    plan_cursor = plan.index(current_move, plan_cursor + 1)
            else:
                plan_cursor = min(plan_cursor + 1, len(plan) - 1)
                current_move = plan[plan_cursor]
                item.move = current_move
            for utterance in self._split(item, len(said), limit):
                if stream.cancelled:
                    return
                if any(_near_duplicate(utterance.say, prev) for prev in said):
                    TRACE.emit("utterance_repeat", turn_id=stream.turn_id, game_id=game_id,
                               phase="followup", say=utterance.say)
                    continue
                utterance.index = len(said)
                said.append(utterance.say)
                stream.moves.append(current_move)
                TRACE.emit("utterance", turn_id=stream.turn_id, game_id=game_id,
                           index=utterance.index, say=utterance.say, emotion=utterance.emotion,
                           move=utterance.move, phase="followup", citations=utterance.citations)
                stream.citations.extend(utterance.citations)
                yield utterance

    def _ask(
        self, reader: Store, messages: list[dict], game_id: str, branch_id: str,
        *, tools_enabled: bool, tool_rounds: int = 1, turn_id: str = "",
    ) -> tuple[str, str, list[dict]]:
        """一次后续生成：允许时先查记忆，再一次输出全部后续句子。

        返回 (模型输出, 工具证据, 实际发送的消息历史)；
        消息历史用于输出格式坏掉时原地重试。
        """
        runner = MemoryTools(reader, game_id, branch_id, self.config.memory.tool_max_tokens)
        remaining = self.config.memory.context_max_tokens * 2
        rounds_left = max(0, int(tool_rounds)) if tools_enabled else 0
        tools = TOOLS if rounds_left > 0 else None
        evidence: list[str] = []
        for step in range(max(1, self.settings.max_steps)):
            # 有工具时不能强制 JSON（部分端点不允许两者同时用）；没有工具时
            # 一律使用 JSON 模式，尽量从源头避免纯文本回复。
            use_tools = tools
            TRACE.emit(
                "llm_call", turn_id=turn_id, game_id=game_id, step=step,
                messages=messages,
                tools=[t["function"]["name"] for t in use_tools] if use_tools else [],
                max_tokens=self.settings.followup_max_tokens,
            )
            msg = self.llm.chat_messages(
                messages, tools=use_tools, json_mode=(not use_tools
                    or self.config.llm.provider.lower() == "deepseek"
                    or "deepseek" in self.config.llm.text_model.lower()),
                max_tokens=self.settings.followup_max_tokens, temperature=0.75,
            )
            TRACE.emit("llm_response", turn_id=turn_id, game_id=game_id,
                       step=step, message=msg)
            # 只把协议字段写回历史；reasoning_content 之类不应再发回模型。
            messages.append(_assistant_message(msg))
            calls = (msg.get("tool_calls") or []) if use_tools else []
            if not calls:
                return str(msg.get("content") or ""), "\n".join(evidence), messages
            if step >= self.settings.max_steps - 1:
                break
            rounds_left = max(0, rounds_left - 1)
            # 后续允许先定位再查详情，同一批共享证据；轮数用尽后生成整批回复。
            tools = TOOLS if rounds_left > 0 else None
            for call in calls:
                fn = call.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                if remaining < 150:
                    result = '{"error":"memory budget exhausted; answer with existing evidence"}'
                else:
                    runner.token_budget = min(self.config.memory.tool_max_tokens, remaining)
                    result = runner.call(
                        str(fn.get("name", "")), args if isinstance(args, dict) else {},
                    )
                    remaining -= estimate_tokens(result)
                    evidence.append(result)
                TRACE.emit(
                    "tool_call", turn_id=turn_id, game_id=game_id,
                    name=str(fn.get("name", "")),
                    args=args if isinstance(args, dict) else {},
                    result=result, estimated_tokens=estimate_tokens(result),
                )
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": result,
                })
            if remaining < 150:
                break
        # 工具预算耗尽后用已有证据生成整批回复。
        TRACE.emit("llm_call", turn_id=turn_id, game_id=game_id, step="final",
                   messages=messages, tools=[], max_tokens=self.settings.followup_max_tokens)
        msg = self.llm.chat_messages(
            messages, json_mode=True,
            max_tokens=self.settings.followup_max_tokens, temperature=0.75,
        )
        TRACE.emit("llm_response", turn_id=turn_id, game_id=game_id,
                   step="final", message=msg)
        sanitized = _assistant_message(msg)
        messages.append(sanitized)
        return str(sanitized.get("content") or ""), "\n".join(evidence), messages

    # ------------------------------------------------------------- json repair
    def _parse_reply(
        self, raw: str, *, max_chars: int, batch: bool = False,
        retry_system: str = "", retry_user: str = "",
        retry_messages: list[dict] | None = None,
        turn_id: str = "", game_id: str = "", phase: str = "",
    ) -> Utterance | list[Utterance] | None:
        """解析一句回复；模型没按 JSON 回来时，先修复格式，再原地重问一次。

        纯文本仍由 parse_utterance 的兜底逻辑直接抢救，不额外花一次请求。
        """
        parser = parse_utterances if batch else parse_utterance
        original = None
        try:
            return parser(raw, max_chars)
        except LLMError as exc:
            original = exc
            TRACE.emit(
                "json_invalid", turn_id=turn_id, game_id=game_id,
                phase=phase, raw=raw, error=str(original),
            )
        fixed = ""
        if (raw or "").strip():
            # 最常见的是 JSON 被截断或前后夹了说明；只需把已有内容改成合法 JSON，
            # 不必重新发送整段剧情上下文，省时也省钱。
            fixed = self._repair_json(raw, turn_id=turn_id, game_id=game_id, phase=phase, batch=batch)
        elif retry_messages is not None:
            fixed = self._reask_messages(
                retry_messages, turn_id=turn_id, game_id=game_id, phase=phase,
            )
        elif retry_system or retry_user:
            fixed = self._reask_text(
                retry_system, retry_user, turn_id=turn_id, game_id=game_id, phase=phase,
            )
        if not fixed.strip():
            raise original
        try:
            return parser(fixed, max_chars)
        except LLMError:
            raise original

    def _repair_json(
        self, raw: str, *, turn_id: str = "", game_id: str = "", phase: str = "", batch: bool = False,
    ) -> str:
        system = (
            "你是 JSON 格式修复器。把用户给出的回复改写成合法 JSON，保留原意，"
            "不添加新内容，不解释。" + "\n\n" + JSON_RULES
        )
        user = (
            "原回复：\n" + raw + "\n\n"
            "只输出一个 JSON 对象，字段如下："
            '{"say":"要说的那句话","emotion":"neutral|smug|pout|surprised|sad|angry|thinking",'
            '"move":"recall_scene|explain_character|answer_question|predict_plot|quick_chat|roast_scene",'
            '"planned_total":3,"done":false,"citations":["event:1"]}。'
            '若原回复没有要说的内容，say 留空并写 done:true。'
        )
        if batch:
            user = ("原回复：\n" + raw + "\n只修复为完整 JSON，保留每一句及各自的情绪、move、"
                    "citations、prediction、voice，不补写、不合并或丢弃已有句子。格式："
                    '{"messages":[{"say":"原有句子","emotion":"neutral","citations":[]}]}。'
                    '没有内容则返回 {"messages":[]}。')
        msg = self.llm.chat_messages(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            json_mode=True, max_tokens=max(400, self.settings.followup_max_tokens),
            temperature=0.2,
        )
        content = str(msg.get("content") or "")
        TRACE.emit(
            "json_repair_response", turn_id=turn_id, game_id=game_id,
            phase=phase, raw=raw, repaired=content,
        )
        return content

    def _reask_messages(
        self, messages: list[dict], *, turn_id: str = "", game_id: str = "", phase: str = "",
    ) -> str:
        retry = list(messages) + [{
            "role": "user",
            "content": (
                "【重试】上一次没有返回任何内容。请只输出一个合法 JSON 对象，"
                "不要空着，也不要在 JSON 外写解释。"
            ),
        }]
        msg = self.llm.chat_messages(
            retry, json_mode=True,
            max_tokens=max(400, self.settings.followup_max_tokens * 2), temperature=0.6,
        )
        content = str(msg.get("content") or "")
        TRACE.emit(
            "json_retry", turn_id=turn_id, game_id=game_id, phase=phase,
            mode="messages", response=content,
        )
        return content

    def _reask_text(
        self, system: str, user: str, *,
        turn_id: str = "", game_id: str = "", phase: str = "",
    ) -> str:
        content = self.llm.chat(
            system + "\n\n" + JSON_RULES,
            user + "\n\n【重试】上一次没有返回可用的内容。请只输出一个合法 JSON 对象，不要空着。",
            json_mode=True,
            max_tokens=max(400, self.settings.fast_max_tokens * 2),
            temperature=0.6,
        )
        TRACE.emit(
            "json_retry", turn_id=turn_id, game_id=game_id, phase=phase,
            mode="text", response=content,
        )
        return content

    def _split(self, item: Utterance, start_index: int, limit: int,
               max_chars: int | None = None) -> Iterator[Utterance]:
        """模型偶尔会一次给多句；拆成多条气泡，仍然逐句入队。"""
        parts = _sentences(item.say) or [item.say]
        limit_chars = max_chars or self.settings.utterance_max_chars
        last = len(parts) - 1
        for offset, part in enumerate(parts):
            index = start_index + offset
            if index >= limit:
                return
            yield Utterance(
                say=_fit_say(part, limit_chars),
                emotion=item.emotion,
                motion=item.motion,
                voice=item.voice,
                move=item.move,
                index=index,
                prediction=item.prediction if offset == 0 else None,
                citations=item.citations,
                planned_total=item.planned_total if offset == 0 else 0,
                note=item.note if offset == 0 else "",
                final=item.final and offset == last,
            )


def parse_utterances(text: str, max_chars: int) -> list[Utterance]:
    """解析整批回复，逐句保留情绪、证据和预测；兼容旧单句和纯文本。"""
    try:
        data = extract_json(text)
    except LLMError:
        # 不把损坏的数组抢救成第一句，交给整批 JSON 修复保留后续内容。
        if '"messages"' in text:
            raise
        item = parse_utterance(text, max(len(text), max_chars))
        return [item] if item else []
    if not isinstance(data, dict):
        raise LLMError("reply batch must be an object")
    if '"messages"' in text and "messages" not in data:
        raise LLMError("incomplete reply batch")
    entries = data.get("messages") if "messages" in data else [data]
    if not isinstance(entries, list) or len(entries) > 20:
        raise LLMError("invalid reply messages")
    items = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("say", ""), str):
            raise LLMError("invalid reply message")
        if "say" not in entry and not entry.get("done"):
            raise LLMError("reply message has no say")
        # 先保留整条文本，_split 再按句限制长度，避免多句被总长度提前截掉。
        item = parse_utterance(json.dumps(entry, ensure_ascii=False), max(len(entry.get("say", "")), max_chars))
        if item is not None:
            items.append(item)
    return items


def parse_utterance(text: str, max_chars: int) -> Utterance | None:
    """解析单条回复；空 say 表示没有更多内容，done=true 表示这是最后一句。

    中转偶尔不遵守 JSON 模式；能抢救出 say 就继续，不能则把纯文本当一句。
    """
    try:
        data = extract_json(text)
    except LLMError:
        salvaged = _plain_say(text)
        if not salvaged:
            raise
        data = {"say": salvaged}
    say = str(data.get("say") or "").strip()
    if not say and isinstance(data.get("messages"), list):
        # 兼容旧协议；只取第一条，避免一口气把多句全塞进队列。
        for item in data["messages"]:
            if isinstance(item, dict) and str(item.get("say") or "").strip():
                data = item
                say = str(item["say"]).strip()
                break
    # 上下文里的证据 ID 是给模型看的，不能被念进气泡。
    say = re.sub(r"\s*\[\d+\]\s*", "", say).strip()
    say = re.sub(
        r"\s*\[(?:event|fact|summary|character|association|prediction|reaction):[^\]]+\]\s*",
        "", say,
    ).strip()
    if not say:
        return None

    emotion = str(data.get("emotion") or "neutral")
    if emotion not in EMOTIONS:
        emotion = "neutral"
    prediction = data.get("prediction")
    if not isinstance(prediction, dict) or not str(prediction.get("text") or "").strip():
        prediction = None
    try:
        planned_total = max(0, min(20, int(data.get("planned_total") or 0)))
    except (TypeError, ValueError):
        planned_total = 0
    return Utterance(
        say=_fit_say(" ".join(say.split()), max_chars),
        emotion=emotion,
        motion=str(data.get("motion") or ""),
        voice=bool(data.get("voice", True)),
        move=str(data.get("move") or ""),
        prediction=prediction,
        citations=parse_citations(data.get("citations")),
        planned_total=planned_total,
        note=str(data.get("note") or "")[:200],
        final=bool(data.get("done", False)),
    )


def _plain_say(text: str) -> str:
    """从非法 JSON / 纯文本里尽量抢救一句可说的话。"""
    value = (text or "").strip()
    if value.startswith("```"):
        lines = value.splitlines()
        if lines:
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        value = "\n".join(lines).strip()
    # 先找完整的 say 字段；JSON 被截断时闭引号可能还在。
    match = re.search(r'"say"\s*:\s*"((?:[^"\\]|\\.)*)"', value)
    if match:
        return _clean_say(match.group(1))
    # 再救一次被截断在 say 字符串中间的情况（没有闭引号）。
    match = re.search(r'"say"\s*:\s*"((?:[^"\\]|\\.)+)', value)
    if match:
        recovered = _clean_say(match.group(1))
        if recovered:
            return recovered
    value = value.strip().strip('"“”').strip()
    if not value or value.startswith(("{", "[")):
        return ""
    value = re.sub(r"^\s*(?:assistant|里奈|桌宠|助手)\s*[:：]\s*", "", value, flags=re.I)
    return " ".join(value.split())


def _clean_say(value: str) -> str:
    value = (
        value.replace("\\r", " ").replace("\\n", " ").replace("\\t", " ")
        .replace('\\"', '"').replace("\\\\", "\\")
    )
    return " ".join(value.split())


def _sentences(text: str) -> list[str]:
    parts: list[str] = []
    for line in text.splitlines():
        for match in _SENTENCE.finditer(line):
            part = match.group(0).strip()
            if part:
                parts.append(part)
    return parts


def _fit_say(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for mark in ("。", "！", "？", "!", "?"):
        pos = cut.rfind(mark)
        if pos >= limit // 2:
            return cut[:pos + 1]
    return cut.rstrip("，,、；;：: ")


def _assistant_message(msg: dict) -> dict:
    """整理写回历史的消息。

    DeepSeek 的 thinking 模式要求把 assistant 的 reasoning_content 原样带回；
    漏掉会导致带工具调用的下一轮直接 HTTP 400。content 为空时补空串。
    """
    content = msg.get("content")
    out: dict = {"role": "assistant", "content": "" if content is None else str(content)}
    if msg.get("reasoning_content") is not None:
        out["reasoning_content"] = msg["reasoning_content"]
    calls = msg.get("tool_calls")
    if calls:
        out["tool_calls"] = calls
    return out


def _normalize(text: str) -> str:
    return _WHITESPACE.sub("", re.sub(r"[^\w]+", "", text, flags=re.UNICODE)).casefold()


def _near_duplicate(text: str, previous: str) -> bool:
    """抓“换一种说法复述前面”的句子；只做保守判断，避免误删正常补充。"""
    a, b = _normalize(text), _normalize(previous)
    if len(a) < 2 or len(b) < 2:
        return False
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    if len(short) >= 4 and short in long and len(short) / len(long) >= 0.6:
        return True
    ga = {a[i:i + 2] for i in range(len(a) - 1)}
    gb = {b[i:i + 2] for i in range(len(b) - 1)}
    if not ga or not gb:
        return False
    return len(ga & gb) / len(ga | gb) >= 0.72
