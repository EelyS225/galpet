"""不同回复要求的“回复工具”。

每类问题带自己的提示词、句数上限、记忆详细度和是否允许查记忆。
分类只用关键词，不额外调用模型，保证第一句的延迟不受分类影响。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReplyTool:
    name: str
    description: str
    max_utterances: int
    detail: str  # brief / detailed / auto
    allow_tools: bool
    first_instruction: str
    followup_instruction: str


QUICK_CHAT = ReplyTool(
    name="quick_chat",
    description="短聊、接话，最多两句。",
    max_utterances=2,
    detail="brief",
    allow_tools=False,
    first_instruction="先接住玩家，一句很短的反应；不要展开，不要讲道理。",
    followup_instruction="最多再补一句自己的看法、吐槽或追问；只补一个新点，没有就结束。",
)

ANSWER_QUESTION = ReplyTool(
    name="answer_question",
    description="回答玩家的问题；可以接话、给结论、补依据，像正常聊天。",
    max_utterances=3,
    detail="brief",
    allow_tools=True,
    first_instruction="先自然接住问题，用一句很短的话开头；不用急着把结论和依据一次说完。",
    followup_instruction="像聊天一样补充依据、例子或自己的看法；不要按固定格式，也不要复述已经说过的。",
)

RECALL_SCENE = ReplyTool(
    name="recall_scene",
    description="回顾经过、原因、证据或伏笔；可以按时间线补细节。",
    max_utterances=5,
    detail="detailed",
    allow_tools=True,
    first_instruction="先给一句自然的回顾开头，像“我记得……”，别一次倒完；如果玩家还要你猜后续，先把经过说清楚。",
    followup_instruction="按需要补经过、原因或证据；一句一个点，最后可以说不确定的地方。",
)

EXPLAIN_CHARACTER = ReplyTool(
    name="explain_character",
    description="说明人物身份、性格、关系；可以结合具体行为。",
    max_utterances=4,
    detail="detailed",
    allow_tools=True,
    first_instruction="先给一句对这个人的印象或身份判断；如果玩家还要你猜后续，第一句先别猜，把猜测留到后面。",
    followup_instruction="再补性格、行为依据或关系；信息不足就直说，不要编。",
)

PREDICT_PLOT = ReplyTool(
    name="predict_plot",
    description="基于已读内容猜后续，不用必须说我猜，要有真实对话感觉，最多三句。",
    max_utterances=3,
    detail="brief",
    allow_tools=False,
    first_instruction="先接住玩家的猜测请求，给一句短反应，不要立刻下结论。",
    followup_instruction="给一两个猜测，并带把握程度；绝不剧透未读内容。",
)

ROAST_SCENE = ReplyTool(
    name="roast_scene",
    description="主动吐槽当前页，最多两句。",
    max_utterances=2,
    detail="brief",
    allow_tools=False,
    first_instruction="抓住当前页一个具体动作或台词，短吐槽一句。",
    followup_instruction="最多再补一句观察或好奇，不要连续骂，也不要复述台词。",
)

# 让模型在回复过程中自行选择推进方式；描述会直接进入后续句提示词。
MOVE_BY_NAME = {
    tool.name: tool
    for tool in (RECALL_SCENE, EXPLAIN_CHARACTER, ANSWER_QUESTION,
                 PREDICT_PLOT, QUICK_CHAT, ROAST_SCENE)
}
MOVE_ORDER = (RECALL_SCENE, EXPLAIN_CHARACTER, ANSWER_QUESTION,
              PREDICT_PLOT, QUICK_CHAT, ROAST_SCENE)


def get_reply_tool(name: str) -> ReplyTool | None:
    return MOVE_BY_NAME.get(name)


# “剧透”常出现在“不要剧透”里，不能单独作为预测意图。
_PREDICT_WORDS = ("猜", "后面", "接下来", "以后", "结局", "会不会")
_RECALL_WORDS = ("回顾", "经过", "刚才", "发生了什么", "详细", "为什么",
                 "证据", "之前", "前面", "来龙去脉", "怎么回事", "伏笔")
_CHARACTER_WORDS = ("是谁", "关系", "人设", "性格", "介绍", "什么样的人",
                    "怎么样的人", "身份")


def classify_reply_tool(trigger_kind: str, user_text: str = "") -> ReplyTool:
    """按触发类型和玩家措辞选第一句从哪种推进开始；不调用模型。

    同时问了人物/回顾和后续时，先从理解开始，不要直接一路猜。
    """
    if not user_text:
        if trigger_kind in {"idle", "intensity"}:
            return ROAST_SCENE
        return QUICK_CHAT

    has_predict = any(word in user_text for word in _PREDICT_WORDS)
    has_recall = any(word in user_text for word in _RECALL_WORDS)
    has_character = any(word in user_text for word in _CHARACTER_WORDS)
    if has_recall:
        return RECALL_SCENE
    if has_character:
        return EXPLAIN_CHARACTER
    if has_predict:
        return PREDICT_PLOT
    return ANSWER_QUESTION


def suggest_flow(user_text: str, start: ReplyTool) -> list[str]:
    """给模型一个建议的推进顺序；模型仍可在每句覆盖 move。"""
    if not user_text:
        return [start.name]
    has_predict = any(word in user_text for word in _PREDICT_WORDS)
    has_recall = any(word in user_text for word in _RECALL_WORDS)
    has_character = any(word in user_text for word in _CHARACTER_WORDS)

    plan = [start.name]
    if has_character:
        _append_once(plan, EXPLAIN_CHARACTER.name)
    if has_recall:
        _append_once(plan, RECALL_SCENE.name)
    if has_character or has_recall:
        _append_once(plan, ANSWER_QUESTION.name)
    if has_predict:
        _append_once(plan, PREDICT_PLOT.name)
    _append_once(plan, QUICK_CHAT.name)
    return plan


def _append_once(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)
