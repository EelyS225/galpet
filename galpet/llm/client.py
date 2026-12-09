"""DeepSeek / Gemini 文本调用。

只用标准库 urllib，避免为了两次 HTTP 请求引入 SDK 依赖。
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from galpet.config import LLMSettings

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """模型调用失败；调用方决定是降级还是跳过。"""


class LLMContextLengthError(LLMError):
    """输入与预留输出超过模型窗口；调用方可缩小完整资料批次后重试。"""


class LLMTimeoutError(LLMError):
    """等待模型响应超时，未收到可提交的结果。"""


def _is_context_length_error(detail: str) -> bool:
    try:
        detail = json.dumps(json.loads(detail), ensure_ascii=False)
    except json.JSONDecodeError:
        # 部分中转返回纯文本错误，仍按原始信息识别。
        detail = str(detail)
    return bool(re.search(
        r"context[_ ](?:length|window)[_ ]exceeded|prompt_too_long|"
        r"maximum context length|context (?:length|window).{0,80}(?:exceed|limit|too long)|"
        r"(?:prompt|input).{0,40}(?:too long|exceeds? .{0,30}(?:token|limit))|"
        r"上下文.{0,20}(?:过长|超出|超过)|输入.{0,20}(?:超过.{0,10}(?:限制|上限)|过长)",
        detail, re.IGNORECASE | re.DOTALL,
    ))


def estimate_tokens(text: str) -> int:
    # 无供应商 tokenizer 时使用保守估算；中日文、标点和 emoji 不按英文折算。
    non_ascii = sum(not ch.isascii() for ch in text)
    return max(1, non_ascii * 2 + (len(text) - non_ascii + 2) // 3)


def fit_tokens(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens(text[:mid]) <= budget:
            low = mid
        else:
            high = mid - 1
    return text[:low]


def _history_excerpt(text: str) -> str:
    """超窗时使用本地摘录，保留首尾线索；不再次调用已经超窗的模型。"""
    budget = estimate_tokens(text) // 2
    marker = "\n（部分历史已省略，可按需查记忆）\n"
    if budget <= estimate_tokens(marker) + 32:
        return text
    available = budget - estimate_tokens(marker)
    head = fit_tokens(text, available // 3)
    # 反转仅用于寻找满足预算的后缀，不改变最终文本顺序。
    tail = fit_tokens(text[::-1], available * 2 // 3)[::-1]
    return head + marker + tail


def _compact_prompt(text: str) -> str:
    # 仅缩减回复提示词中明确的历史资料区；玩家问题、当前台词、推进约束保持原样。
    # 整理任务的 JSON 和【新增台词】不可裁剪，否则会错误推进整理游标。
    if "\n【新增台词】\n" in text:
        return text
    history_sections = {
        "陪伴记忆", "记忆目录", "剧情记忆", "角色档案", "关联事实", "联想片段",
        "未验证预测", "你之前说过", "最近原文", "简略记忆", "最近", "工具补充",
    }
    parts = re.split(r"(?m)^【([^】\n]+)】", text)
    for index in range(1, len(parts), 2):
        if parts[index] in history_sections:
            parts[index + 1] = _history_excerpt(parts[index + 1])
    return parts[0] + "".join(
        f"【{parts[index]}】{parts[index + 1]}" for index in range(1, len(parts), 2)
    )


def _compact_messages(messages: list[dict]) -> list[dict]:
    latest_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    result = []
    for index, message in enumerate(messages):
        item = dict(message)
        content = item.get("content")
        if isinstance(content, str) and item.get("role") not in {"system", "developer"}:
            if index < latest_user or item.get("role") == "tool":
                item["content"] = _history_excerpt(content)
            elif index == latest_user:
                item["content"] = _compact_prompt(content)
        # 保留 assistant.tool_calls 与 tool_call_id 的完整配对，不裁剪函数参数。
        result.append(item)
    return result


def extract_json(text: str) -> dict:
    """解析模型返回的 JSON；容忍 Markdown 代码块和前后废话。

    模型偶尔会在 JSON 前后写解释，或在对象后面跟第二段内容；这里按大括号
    配对截取第一个完整对象，而不是简单地从第一个 ``{`` 猜到最后一个 ``}``。
    """
    text = (text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        candidate = _first_json_object(text)
        if candidate is None:
            raise LLMError("model response is not JSON") from None
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            # 有些模型会在最后一个字段后多写一个逗号；这属于可修复的格式错误。
            repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
            try:
                data = json.loads(repaired)
            except json.JSONDecodeError as exc:
                raise LLMError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LLMError("model response JSON must be an object")
    return data


def _first_json_object(text: str) -> str | None:
    """返回第一个大括号配对完整的 JSON 对象；没有完整对象时返回 None。

    只从第一个 ``{`` 开始配对，不继续扫描后面的嵌套对象：外层 JSON 被截断时，
    里面的 prediction 对象可能是完整的，但那不是一句可用的回复。
    """
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None


@dataclass(frozen=True)
class LLMClient:
    provider: str
    model: str
    api_key: str = field(repr=False)
    base_url: str = "https://api.deepseek.com/v1"
    temperature: float = 0.8
    max_tokens: int = 8192
    timeout: float = 45.0
    output_retry_max_tokens: int = 8192
    disable_thinking: bool = False

    @classmethod
    def from_config(cls, cfg: LLMSettings) -> "LLMClient | None":
        provider = cfg.provider.lower()
        model = cfg.text_model or (cfg.gemini_model if provider == "gemini" else "")
        key = cfg.api_key.strip()
        if not key and cfg.api_key_env:
            key = os.environ.get(cfg.api_key_env, "").strip()
        if not key or not model or (provider != "gemini" and not cfg.base_url):
            return None
        return cls(
            provider=provider,
            model=model,
            api_key=key,
            base_url=cfg.base_url,
            temperature=cfg.temperature,
            max_tokens=cfg.max_tokens,
            timeout=cfg.timeout_seconds,
            disable_thinking=cfg.disable_thinking,
        )

    def chat(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str:
        if self.provider == "gemini":
            return self._gemini(system, user, json_mode, max_tokens, temperature)
        if self.provider in {"deepseek", "openai"}:
            return self._openai_compatible(system, user, json_mode, max_tokens, temperature)
        raise LLMError(f"unsupported LLM provider: {self.provider}")

    def chat_messages(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> dict:
        """返回 assistant message；DeepSeek/OpenAI 兼容端点支持 tool_calls。"""
        if self.provider == "gemini":
            # Gemini 的 tool 格式不同；先退化为普通文本，Agent 会按无工具处理。
            system = next((m.get("content", "") for m in messages if m.get("role") == "system"), "")
            user = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
            text = self._gemini(system, user, json_mode, max_tokens, temperature)
            return {"role": "assistant", "content": text}

        return self._openai_chat(
            messages, tools=tools, json_mode=json_mode,
            max_tokens=max_tokens, temperature=temperature,
        )

    def _openai_chat(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> dict:
        """OpenAI 兼容调用，并在思考模型耗尽预算时自动加大 max_tokens 重试。

        deepseek-flash 的 reasoning token 也计入 max_tokens；预算太小时
        content 会变成空串或半截 JSON。这里识别 finish_reason=length 和空
        content，把预算放大后重试，避免上层把“思考没写完”当成模型故障。
        """
        budget = max(64, int(self.max_tokens if max_tokens is None else max_tokens))
        if json_mode:
            # 调用方提供业务字段样例；底层保证所有 JSON 请求都有明确的格式指令。
            messages = [dict(m) for m in messages]
            rule = ('\n请输出一个完整的 JSON 对象，遵循任务中给出的字段和 JSON 样例。'
                    '不要代码块或解释，不要只返回空白。')
            system_index = next((i for i, m in enumerate(messages) if m.get("role") == "system"), None)
            if system_index is None:
                messages.insert(0, {"role": "system", "content": rule})
            else:
                messages[system_index]["content"] = (messages[system_index].get("content") or "") + rule
        url = self.base_url.rstrip("/") + "/chat/completions"
        message: dict = {}
        output_retries = context_retries = 0
        while True:
            payload = {
                "model": self.model,
                "messages": messages,
                "temperature": self.temperature if temperature is None else temperature,
                "max_tokens": budget,
                "stream": False,
            }
            if self.provider == "deepseek" and self.disable_thinking:
                payload["thinking"] = {"type": "disabled"}
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            try:
                data = self._post_json(url, payload, {"Authorization": f"Bearer {self.api_key}"})
            except LLMContextLengthError:
                compacted = _compact_messages(messages)
                before = estimate_tokens(json.dumps(messages, ensure_ascii=False))
                after = estimate_tokens(json.dumps(compacted, ensure_ascii=False))
                if context_retries >= 2 or after >= before:
                    raise
                log.warning("模型上下文过长，压缩历史后重试：估算输入 %d -> %d tokens", before, after)
                messages = compacted
                context_retries += 1
                continue
            try:
                choice = data["choices"][0]
                message = choice["message"]
                finish_reason = choice.get("finish_reason")
            except (KeyError, IndexError, TypeError) as exc:
                raise LLMError("unexpected chat completion response") from exc
            if not isinstance(message, dict):
                raise LLMError("unexpected chat completion message")
            content = message.get("content")
            has_calls = bool(message.get("tool_calls"))
            empty = not isinstance(content, str) or not content.strip()
            truncated = finish_reason == "length"
            # 空 content 只重试一次；截断则最多重试两次，尽量把完整 JSON 拿回来。
            retry = truncated or (not has_calls and empty and output_retries == 0)
            if not retry or output_retries >= 2:
                if has_calls and truncated:
                    raise LLMError(f"工具调用输出被截断（max_tokens={budget}），不执行不完整调用")
                if json_mode and not has_calls and (empty or truncated):
                    raise LLMError("JSON 输出为空（已重试）" if empty else
                                   f"JSON 输出被截断（max_tokens={budget}），输出预算不足")
                return message
            new_budget = max(budget, min(self.output_retry_max_tokens, max(budget * 3, budget + 256)))
            if new_budget <= budget:
                if truncated:
                    if has_calls:
                        raise LLMError(f"工具调用输出被截断（max_tokens={budget}），不执行不完整调用")
                    if json_mode:
                        raise LLMError(f"JSON 输出被截断（max_tokens={budget}），输出预算不足")
                    return message
                # JSON Output 可能返回全空格，即使已到预算上限也必须重试一次。
                log.warning("模型输出为空，保持 max_tokens=%d 重试", budget)
            else:
                log.warning(
                    "模型输出%s，扩大 max_tokens 重试：%d -> %d",
                    "被截断" if truncated else "为空", budget, new_budget,
                )
            budget = new_budget
            output_retries += 1

    def _openai_compatible(self, system, user, json_mode, max_tokens, temperature) -> str:
        message = self._openai_chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            json_mode=json_mode, max_tokens=max_tokens, temperature=temperature,
        )
        return str(message.get("content") or "")

    def _gemini(self, system, user, json_mode, max_tokens, temperature) -> str:
        gen_cfg = {
            "temperature": self.temperature if temperature is None else temperature,
            "maxOutputTokens": self.max_tokens if max_tokens is None else max_tokens,
        }
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        payload = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": gen_cfg,
        }
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent?key={self.api_key}"
        )
        for attempt in range(3):
            try:
                data = self._post_json(url, payload, {})
                break
            except LLMContextLengthError:
                compacted = _compact_prompt(user)
                if attempt >= 2 or compacted == user:
                    raise
                log.warning("模型上下文过长，压缩历史后重试：估算输入 %d -> %d tokens",
                            estimate_tokens(user), estimate_tokens(compacted))
                user = compacted
                payload["contents"] = [{"role": "user", "parts": [{"text": user}]}]
        try:
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(str(p.get("text", "")) for p in parts)
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("unexpected Gemini response") from exc

    def _post_json(self, url: str, payload: dict, headers: dict[str, str]) -> dict:
        # 传输中断不能当作 JSON 格式错误，也不能解析 partial 作为完整结果。
        # 只重试一次；失败转成 LLMError，让各整理器保留未提交数据并退避。
        for attempt in range(2):
            try:
                return self._post_json_once(url, payload, headers)
            except http.client.HTTPException as exc:
                if attempt == 0:
                    log.warning("模型 HTTP 响应传输中断（%s，model=%s），丢弃不完整响应并重试一次",
                                type(exc).__name__, self.model)
                    continue
                raise LLMError(
                    f"模型 HTTP 响应传输中断（{type(exc).__name__}，model={self.model}）；"
                    "已重试一次，未收到完整响应"
                ) from exc

    def _post_json_once(self, url: str, payload: dict, headers: dict[str, str]) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except (http.client.HTTPException, OSError):
                # 错误响应的正文也可能中断，仍保留 HTTP 状态，避免重试鉴权等错误。
                detail = "错误响应正文未完整接收"
            error_type = LLMContextLengthError if _is_context_length_error(detail) else LLMError
            raise error_type(f"LLM HTTP {exc.code}: {detail[:500]}") from exc
        except UnicodeEncodeError as exc:
            # HTTP 头只能放 latin-1；配置里的占位 Key 含中文时给出可读错误。
            raise LLMError(
                "LLM 请求头编码失败：API Key 含非 ASCII 字符，请检查配置或环境变量",
            ) from exc
        except http.client.HTTPException:
            # RemoteDisconnected 同时继承 OSError，必须先交给有限重试处理。
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                raise LLMTimeoutError(
                    f"模型响应读取超时（{self.timeout:g} 秒，model={self.model}）；未收到完整响应"
                ) from exc
            raise LLMError(f"LLM request failed: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMError("LLM returned non-JSON HTTP body") from exc
        if not isinstance(data, dict):
            raise LLMError("LLM returned unexpected JSON")
        if "error" in data:
            detail = json.dumps(data["error"], ensure_ascii=False)
            error_type = LLMContextLengthError if _is_context_length_error(detail) else LLMError
            raise error_type(f"LLM API error: {detail[:500]}")
        return data
