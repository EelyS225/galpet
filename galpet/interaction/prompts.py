"""交互模块的逐轮提示词。

稳定的人设与行为边界在 persona/character.md 和 persona/simulation.md；
这里只放每次调用都必须变化的机械约束：句长、JSON 形状、已说内容、move 菜单。
"""

from __future__ import annotations

from galpet.interaction.modes import ReplyTool


JSON_RULES = """【JSON 硬约束】只输出一个 JSON 对象，不要 Markdown 代码块、不要前后解释、不要思考过程。
字符串内不要出现未转义的换行或裸双引号，也不要用中文引号代替 JSON 双引号。
宁可把 say 写短一点，也要保证整个 JSON 完整可解析。"""


def fast_rules(tool: ReplyTool, max_chars: int) -> str:
    return f"""这是你的第一反应：只输出一句很短的话（不超过 {max_chars} 个汉字），先接住对方。
不要展开分析，不要列点，不要一次讲完，也不要把记忆里的长细节全倒出来。
首句不提供查询工具，只用眼前材料和简略记忆快速回应；详细查证留给后续回复。
资料不足时自然接住问题，不猜人物身份、原因或历史，不声称已经查证，也不要念查询过程。
{tool.first_instruction}
emotion 要跟着这句话的语气走：得意 smug、嘴硬 pout、惊讶 surprised、低落 sad、生气 angry、迟疑 thinking，
平常才用 neutral；不要每句都 neutral。
{JSON_RULES}
只输出 JSON：{{"say":"...","emotion":"neutral|smug|pout|surprised|sad|angry|thinking",
"citations":[]}}"""


def followup_rules(
    tool: ReplyTool, max_chars: int, *, flexible: bool = False,
    max_utterances: int = 5,
) -> str:
    style = (
        "按你选择的 move 自然推进；不要被固定流程绑住，也不要把一句话拆成模板。"
        if flexible else tool.followup_instruction
    )
    return f"""你在接着自己上一句话继续说，不是在重新回答。
{style}
后续整批约束：
- 一次输出剩余所有句子，放在 messages 数组里，每项是一句完整的话，不超过 {max_chars} 个汉字。
  每句分别设置 emotion、move、citations 和可选 prediction；口语化，不写旁白、括号动作或 Markdown。
- 不重复已经说过的话，不复述台词，不总结前文；换一种说法复述前面也算重复。
  每句必须带来一个新的观察、依据或结论；如果只剩下重复，返回空 messages。
- emotion 跟这句的语气一致；不要为了省事连续输出 neutral。
- 先判断这个问题需要几句：简单问题总共 2-3 句，复杂问题最多 {max_utterances} 句。
  自行决定剩余句数，包含已说首句不能超过总上限；不要为了用满句数硬凑。整批返回后结束本次回复。
- 你实际依据了哪些资料，就在 citations 里写它的 id，例如 ["event:123","fact:45","character:艾莉丝"]；
  只写目录、工具结果或上下文里真实出现的 id。工具返回过但你没用它推理的内容不要写。
  没有依据就写 []；citations 不会被念出来。
- 如果没有新内容，输出 {{"messages":[]}}。
{JSON_RULES}
prediction 可以是下面示例的对象；没有预测时写 null。
只输出 JSON：{{"messages":[{{"say":"...","emotion":"neutral|smug|pout|surprised|sad|angry|thinking",
"move":"recall_scene|explain_character|answer_question|predict_plot|quick_chat|roast_scene",
"citations":["event:1"],
"prediction":{{"text":"说不定……","confidence":0.6,"basis_line_ids":[1]}},
"note":"可选"}}]}}"""


def move_menu(tools: list[ReplyTool], plan: list[str] | None = None) -> str:
    lines = "\n".join(f"- {tool.name}：{tool.description}" for tool in tools)
    suggested = ""
    if plan:
        suggested = (
            "\n建议顺序：" + " → ".join(plan) +
            "。可以按问题调整，但如果问题同时问了人物/经过和后续，"
            "先用 explain_character 或 recall_scene 回答前者，再用 predict_plot 猜，"
            "不要整段回复都变成预测。"
        )
    return f"""可选推进（每句选一个 move，填进 JSON 的 move 字段）：
{lines}{suggested}
不要为了换 move 而换；也不必用满句数，没有新内容就 done。"""


def followup_user(
    context_text: str, *, question: str, said: list[str], index: int, total: int,
    last_move: str = "", suggested_move: str = "", tools_enabled: bool = False,
) -> str:
    said_lines = "\n".join(f"{i}. {text}" for i, text in enumerate(said, 1)) or "（还没说）"
    hint = (
        f"【建议下一步】{suggested_move}（可以按问题换，但不要整段只用一种推进）\n"
        if suggested_move else ""
    )
    tool_hint = (
        "首句已负责快速回应，本批可以按需详细查询已读记忆。上下文足够时直接回答；"
        "缺少依据时先按目录中的人物或ID定位，也可搜索关键词，"
        "再用 get_character(detail=detailed)、get_fact、get_event 或 get_events 查详情和原文。"
        "第一轮结果不足时可在允许轮数内继续查证；独立查询可以在同一轮一起调用。"
        "证据足够就停止查询，用同一批证据一次生成剩余所有句子，不逐句重查、不猜缺失信息。\n"
        if tools_enabled else
        "本批不再查库，直接用已有证据和上下文；没有依据就说不确定。\n"
    )
    return (
        f"{context_text}\n\n"
        f"【玩家】{question or '（没有额外提问，只是在看剧情）'}\n"
        f"【你已经说过】\n{said_lines}\n"
        f"【上一句推进】{last_move or '第一反应'}\n"
        f"{hint}"
        f"【现在】一次生成剩余回复，从第 {index + 1} 句开始，最多再说 {max(0, total - index)} 句"
        f"（含已说内容总共最多 {total} 句，不必用完）。"
        "按顺序放入 messages 数组，每项一句；如果没有可说的，返回空 messages。\n"
        f"{tool_hint}"
    )
