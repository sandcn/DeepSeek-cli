"""LLM 适配器基类 — 提供默认实现骨架"""
from __future__ import annotations
import json
from abc import ABC, abstractmethod
from typing import Any, Optional


def _extract_cache_usage(raw_usage: dict) -> tuple[int, int]:
    """从 OpenAI 兼容格式的原始 usage 中提取缓存命中/未命中输入 token。

    兼容两种返回格式：
    - DeepSeek：``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``
    - OpenAI：``prompt_tokens_details.cached_tokens``（命中数，未命中 = 总输入 - 命中）

    修复「真实 0 命中被判为无缓存数据」：字段**存在**且值为 0 时按
    ``(0, prompt_tokens)`` 返回，而不是 ``(0, 0)``——否则
    ``compute_cache_hit_rate`` 把 0% 命中显示成「—」，且未命中 token 漏计。

    Returns:
        (input_cache_hit, input_cache_miss) 均为 int；无任何缓存字段返回 (0, 0)。
    """
    if not isinstance(raw_usage, dict):
        return 0, 0
    try:
        total = int(raw_usage.get("prompt_tokens", raw_usage.get("input_tokens", 0)) or 0)
    except (TypeError, ValueError):
        total = 0
    has_deepseek = (
        "prompt_cache_hit_tokens" in raw_usage or "prompt_cache_miss_tokens" in raw_usage
    )
    if has_deepseek:
        try:
            hit = int(raw_usage.get("prompt_cache_hit_tokens", 0) or 0)
        except (TypeError, ValueError):
            hit = 0
        try:
            miss = int(raw_usage.get("prompt_cache_miss_tokens", 0) or 0)
        except (TypeError, ValueError):
            miss = 0
        hit = max(0, hit)
        miss = max(0, miss)
        if miss <= 0 and total > hit:
            miss = total - hit
        return hit, miss
    details = raw_usage.get("prompt_tokens_details")
    if isinstance(details, dict) and "cached_tokens" in details:
        try:
            cached = int(details.get("cached_tokens", 0) or 0)
        except (TypeError, ValueError):
            cached = 0
        cached = max(0, cached)
        if total > 0:
            cached = min(cached, total)
        return cached, max(total - cached, 0)
    return 0, 0


# ── Responses API（/responses）消息 / 工具转换 ─────────────────

def _content_to_text(content) -> str:
    """content（字符串 / OpenAI 兼容 content blocks）→ 纯文本。"""
    if isinstance(content, str):
        return content
    if not content:
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text"):
                parts.append(str(block.get("text", "") or ""))
            elif btype in ("image_url", "input_image"):
                parts.append("[image]")
            elif isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "\n".join(part for part in parts if part)


def _responses_message_content(content, role: str = "user") -> list:
    """OpenAI 兼容 content → Responses API ``input`` 消息 content 数组。

    - 纯文本 → ``input_text``（user/system）或 ``output_text``（assistant）；
    - ``image_url`` data URI → ``input_image``（Responses 的图片输入结构）；
    - 附件引用（``type=image``）正常发送前已由 ``resolve_attachment_blocks``
      展开为 ``image_url``，此处防御性跳过，避免上传无效结构。
    """
    text_type = "output_text" if role == "assistant" else "input_text"
    if isinstance(content, str):
        return [{"type": text_type, "text": content}]
    blocks: list = []
    for block in content or []:
        if isinstance(block, str):
            blocks.append({"type": text_type, "text": block})
            continue
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in ("text", "input_text", "output_text"):
            blocks.append({"type": text_type, "text": str(block.get("text", "") or "")})
        elif btype == "image_url":
            container = block.get("image_url")
            url = container.get("url", "") if isinstance(container, dict) else str(container or "")
            if not url:
                continue
            item: dict = {"type": "input_image", "image_url": url}
            if isinstance(container, dict) and container.get("detail"):
                item["detail"] = container["detail"]
            blocks.append(item)
        elif btype == "input_image":
            blocks.append(block)
        elif isinstance(block.get("text"), str):
            blocks.append({"type": text_type, "text": block["text"]})
    return blocks


def _tool_arguments_text(arguments) -> str:
    """工具调用 arguments → Responses 要求的 JSON 字符串。"""
    if isinstance(arguments, str):
        return arguments
    try:
        return json.dumps(arguments or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


def _convert_messages_for_responses(messages: list) -> tuple[str, list]:
    """OpenAI 兼容 messages → Responses API ``(instructions, input items)``。

    - ``system`` / ``developer`` 合并为 ``instructions``（Responses 的系统提示
      入口）；
    - ``assistant.tool_calls`` → 独立 ``function_call`` items（``call_id`` 与
      后续 ``function_call_output`` 对应）；
    - ``tool`` → ``function_call_output``（``content`` 为内容块列表时保留
      ``input_text`` / ``input_image``，图片不被压成文本）；
    - 其余消息 → ``{"type": "message", "role": ..., "content": [...]}``。
    """
    instructions_parts: list[str] = []
    items: list[dict] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "") or "")
        content = msg.get("content", "") or ""
        if role in ("system", "developer"):
            text = _content_to_text(content)
            if text:
                instructions_parts.append(text)
            continue
        if role == "tool":
            # Responses 的 ``function_call_output.output`` 支持「纯字符串」或
            # 「input_text / input_image 内容块列表」——工具返回的图片必须按
            # ``input_image`` 透传，否则 read_image / 截图类工具的结果在
            # Responses 模式下会被压成文本 "[image]"，模型看不到图片。
            if isinstance(content, list):
                blocks = _responses_message_content(content, role)
                output = blocks if blocks else _content_to_text(content)
            else:
                output = _content_to_text(content)
            items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id", "") or ""),
                "output": output,
            })
            continue
        if role == "assistant":
            text = _content_to_text(content)
            if text:
                items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": _responses_message_content(text, "assistant"),
                })
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                func = tc.get("function") or {}
                items.append({
                    "type": "function_call",
                    "call_id": str(tc.get("id") or func.get("id") or ""),
                    "name": str(func.get("name") or tc.get("name") or ""),
                    "arguments": _tool_arguments_text(
                        func.get("arguments", tc.get("arguments", ""))
                    ),
                })
            continue
        items.append({
            "type": "message",
            "role": role or "user",
            "content": _responses_message_content(content, role or "user"),
        })
    return "\n\n".join(part for part in instructions_parts if part), items


def _convert_tools_for_responses(tools) -> list:
    """OpenAI chat 工具 schema → Responses 扁平工具 schema。

    - ``{"type": "function", "function": {...}}`` → 顶层 ``name`` /
      ``description`` / ``parameters``（``strict`` 原样保留）；
    - 已经是扁平 function 工具（``{"type": "function", "name": ...}``）原样
      补齐可选字段；
    - 非 function 工具（``web_search`` / ``custom`` 等）原样透传，**不得**
      被改写成空名 function 工具（否则服务端会把内置工具当函数工具处理）。
    """
    result: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        if "function" in tool:
            func = tool.get("function") or {}
        elif tool.get("type") in (None, "function"):
            func = tool
        else:
            result.append(dict(tool))
            continue
        if not isinstance(func, dict):
            continue
        item: dict = {
            "type": "function",
            "name": str(func.get("name", "") or ""),
            "description": str(func.get("description", "") or ""),
            "parameters": func.get("parameters") or {},
        }
        strict = func.get("strict", tool.get("strict"))
        if strict is not None:
            item["strict"] = strict
        result.append(item)
    return result


def _extract_responses_usage(raw_usage) -> dict | None:
    """Responses ``usage`` → 统一 usage 结构（含缓存命中拆分）。"""
    if not isinstance(raw_usage, dict) or not raw_usage:
        return None
    try:
        input_tokens = int(raw_usage.get("input_tokens", raw_usage.get("prompt_tokens", 0)) or 0)
        output_tokens = int(raw_usage.get("output_tokens", raw_usage.get("completion_tokens", 0)) or 0)
    except (TypeError, ValueError):
        return None
    details = raw_usage.get("input_tokens_details") or raw_usage.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
    try:
        cached = int(cached or 0)
    except (TypeError, ValueError):
        cached = 0
    if not cached:
        # DeepSeek 风格：顶层 prompt_cache_hit_tokens / prompt_cache_miss_tokens
        try:
            cached = int(raw_usage.get("prompt_cache_hit_tokens", 0) or 0)
        except (TypeError, ValueError):
            cached = 0
    cached = max(0, min(cached, input_tokens))
    miss_raw = raw_usage.get("prompt_cache_miss_tokens")
    try:
        miss = int(miss_raw) if miss_raw is not None else None
    except (TypeError, ValueError):
        miss = None
    if miss is not None:
        # 服务端异常值防御：未命中数不得超过输入总数（否则 /usage 展示错乱）
        miss = max(0, min(miss, input_tokens))
    return {
        "input": input_tokens,
        "output": output_tokens,
        "input_cache_hit": cached,
        "input_cache_miss": miss if miss is not None else max(input_tokens - cached, 0),
    }


def _parse_responses_arguments(raw_args) -> dict | None:
    """Responses ``function_call.arguments`` → 参数字典（解析失败返回 None）。

    DeepSeek 文档中该字段类型为 ``string | object``（服务端可直接返回 JSON
    对象）；非对象 JSON / 非法 JSON 一律返回 None，由调用方标记解析失败并
    触发重试——不得静默退化为 ``{}``（工具会收到空参数并可能做出错误操作）。
    """
    if isinstance(raw_args, dict):
        return raw_args
    if raw_args is None:
        return {}
    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return None
        return value if isinstance(value, dict) else None
    return None


def _extract_responses_output_items(output) -> tuple[str, str, list, list]:
    """Responses ``output`` 数组 → ``(content, reasoning, tool_calls, failed_ids)``。

    ``message`` item 之间以空行分隔（多 item 可能是 commentary + final_answer，
    直接拼接会粘连）；``reasoning`` 的 ``summary`` / ``reasoning_text`` 与
    ``message`` 的 ``output_text`` / ``refusal`` 均纳入；``function_call`` 的
    ``arguments`` 支持 string / object 两种形态。
    """
    message_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict] = []
    failed_ids: list[str] = []
    for item in output or []:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "message":
            texts: list[str] = []
            for block in item.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype in ("output_text", "text"):
                    texts.append(str(block.get("text", "") or ""))
                elif btype == "refusal":
                    texts.append(str(block.get("refusal") or block.get("text") or ""))
            text = "".join(texts)
            if text:
                message_parts.append(text)
        elif itype == "reasoning":
            for summary in item.get("summary") or []:
                if isinstance(summary, dict):
                    reasoning_parts.append(str(summary.get("text", "") or ""))
            for block in item.get("content") or []:
                if isinstance(block, dict) and block.get("type") in ("reasoning_text", "text"):
                    reasoning_parts.append(str(block.get("text", "") or ""))
        elif itype == "function_call":
            call_id = str(item.get("call_id") or item.get("id") or "")
            arguments = _parse_responses_arguments(item.get("arguments", ""))
            if arguments is None:
                failed_ids.append(call_id)
                continue
            tool_calls.append({
                "id": call_id,
                "name": str(item.get("name", "") or ""),
                "arguments": arguments,
            })
    return "\n\n".join(message_parts), "".join(reasoning_parts), tool_calls, failed_ids


def effective_api_type(model: str | None = None) -> str:
    """API 类型：按 ``model`` 定位模型档案，无匹配时回退当前生效档案。

    按 model 解析可避免「请求模型名来自档案 A、协议却来自激活档案 B」错配
    （SubAgent 低优先级模型 / ``--load`` 恢复会话 / ClawBot ``/model``）。
    无档案/异常 → ``completions``。
    """
    try:
        from ...config.model_profiles import api_type_for_model
        return api_type_for_model(model)
    except Exception:
        return "completions"


_RESPONSES_TOOL_KEY = "tool_{}"


def _responses_tool_index(chunk: dict, state: dict) -> int | None:
    """定位 ``function_call_arguments.delta`` 所属的工具序号（无法定位返回 None）。

    ``output_index`` 是响应 output 数组的稀疏下标（文本 message 也占位），
    不能直接当工具序号——``output_item.added`` 时按出现顺序分配 0..n-1 的
    工具序号，并建立 ``output_index`` / ``item_id`` 两种映射。

    返回 ``None`` 表示事件既无 output_index 也无已注册 item_id（非规范网关）：
    调用方以 ``-1`` 兜底聚合，**不得**回退到 0——否则多个工具的参数会全部
    并入 ``tool_0``，工具名 / ID 互相覆盖、参数串流。
    """
    raw = chunk.get("output_index")
    if isinstance(raw, int):
        mapping = state.get("output_to_tool")
        if isinstance(mapping, dict) and raw in mapping:
            return int(mapping[raw])
    item_id = str(chunk.get("item_id") or "")
    mapping = state.get("item_tool_index")
    if item_id and isinstance(mapping, dict) and item_id in mapping:
        return int(mapping[item_id])
    return None


def _parse_openai_stream_chunk(chunk: dict) -> dict:
    """解析 OpenAI 兼容格式的流式 chunk 为统一增量格式

    这是 OpenAI / DeepSeek 等使用标准 choices[0].delta 格式的适配器
    共享的流式解析逻辑，提取到基类消除代码重复。

    chunk 格式:
    {
        "choices": [{"delta": {"content": "...", "reasoning_content": "...", "tool_calls": [...]}}],
        "usage": {...}  # 可选，通常在最后一个 chunk
    }
    """
    result: dict = {
        "content": "",
        "reasoning_content": "",
        "tool_calls": [],
        "usage": None,
    }

    # 处理 usage（通常在最后一个 chunk）
    chunk_usage = chunk.get("usage")
    if chunk_usage:
        cache_hit, cache_miss = _extract_cache_usage(chunk_usage)
        result["usage"] = {
            "input": chunk_usage.get("prompt_tokens", 0),
            "output": chunk_usage.get("completion_tokens", 0),
            "input_cache_hit": cache_hit,
            "input_cache_miss": cache_miss,
        }

    choices = chunk.get("choices")
    if not choices:
        return result

    try:
        first = choices[0]
    except (IndexError, TypeError):
        return result

    if isinstance(first, dict):
        finish_reason = first.get("finish_reason")
        if finish_reason in ("length", "content_filter"):
            result["stream_status"] = "incomplete"
            result["incomplete_reason"] = (
                "max_output_tokens" if finish_reason == "length" else "content_filter"
            )

    delta = first.get("delta", {}) if isinstance(first, dict) else {}
    if not delta:
        return result

    result["content"] = delta.get("content", "") or ""
    result["reasoning_content"] = delta.get("reasoning_content", "") or ""
    result["tool_calls"] = delta.get("tool_calls", []) or []

    return result


class BaseLLMAdapter(ABC):
    """LLM 适配器基类

    子类需实现:
    - build_request_kwargs()
    - parse_response()
    - parse_stream_chunk()  — 默认使用 _parse_openai_stream_chunk，非标准格式需重写
    """

    provider_name: str = "unknown"

    # ── 抽象方法 ───────────────────────────────────

    @abstractmethod
    def build_request_kwargs(
        self,
        messages: list,
        model: str,
        tools: Optional[list] = None,
        stream: bool = False,
        stream_options: Optional[dict] = None,
        max_tokens: Optional[int] = None,
    ) -> dict:
        ...

    @abstractmethod
    def parse_response(self, response: dict) -> dict:
        ...

    def parse_stream_chunk(self, chunk: dict) -> dict:
        """解析流式 chunk 为统一增量格式

        默认使用 OpenAI 兼容格式（choices[0].delta），
        非标准格式的适配器（如 Anthropic）需重写此方法。
        """
        return _parse_openai_stream_chunk(chunk)

    def is_reasoner_model(self, model: str) -> bool:
        """判断模型是否为推理模型（如 DeepSeek Reasoner / Claude Thinking）。

        子类可重写此方法提供特定判断逻辑。
        """
        return False

    def prepare_messages(self, messages: list, model: str) -> list:
        """准备消息列表。默认实现修复 tool_calls/tool 消息配对。

        这是所有适配器共用的最终防御层：修复「assistant 带 tool_calls 但
        缺少对应 tool 响应」的不完整消息历史（否则 OpenAI / DeepSeek 等
        provider 会返回 400：An assistant message with 'tool_calls' must
        be followed by tool messages responding to each 'tool_call_id'）。

        子类可先调用 super().prepare_messages() 再叠加 provider 特有修复
        （如 reasoning_content）。
        """
        from ._utils import ensure_tool_response_complete
        return ensure_tool_response_complete(messages, model)

    # ── 共享响应解析 ────────────────────────────────────────

    def _parse_openai_compat_response(self, response: dict, *,
                                      preserve_raw_usage: bool = False) -> dict:
        """解析 OpenAI 兼容格式的非流式响应为统一 dict

        子类可通过参数控制差异：
        - preserve_raw_usage: 是否在 usage 中保留 _raw 字段（DeepSeek 调试用）
        """
        choices = response.get("choices", [])
        if not choices:
            return {
                "content": "",
                "reasoning_content": "",
                "usage": {"input": 0, "output": 0},
                "tool_calls": [],
            }

        first = choices[0]
        msg = first.get("message", {}) if isinstance(first, dict) else {}

        content = msg.get("content", "") or ""
        reasoning_content = msg.get("reasoning_content", "") or ""

        usage = {"input": 0, "output": 0, "input_cache_hit": 0, "input_cache_miss": 0}
        resp_usage = response.get("usage")
        if resp_usage:
            usage["input"] = resp_usage.get("prompt_tokens", 0)
            usage["output"] = resp_usage.get("completion_tokens", 0)
            cache_hit, cache_miss = _extract_cache_usage(resp_usage)
            usage["input_cache_hit"] = cache_hit
            usage["input_cache_miss"] = cache_miss
            if preserve_raw_usage:
                usage["_raw"] = resp_usage
        # 非流式截断 / 内容过滤：与 Responses 路径同一语义（_call_sync_async
        # 读取 `_incomplete_reason`，给正文追加截断提示并丢弃工具调用）。
        finish_reason = first.get("finish_reason") if isinstance(first, dict) else None
        if finish_reason in ("length", "content_filter"):
            usage["_incomplete_reason"] = (
                "max_output_tokens" if finish_reason == "length" else "content_filter"
            )

        tool_calls = []
        raw_tool_calls = msg.get("tool_calls")
        if raw_tool_calls:
            from ..stream_parse import parse_raw_tool_calls_with_status
            parsed, _, _, failed_ids = parse_raw_tool_calls_with_status(raw_tool_calls)
            tool_calls = parsed
            if failed_ids:
                usage["_parse_failed_ids"] = failed_ids

        return {
            "content": content,
            "reasoning_content": reasoning_content,
            "usage": usage,
            "tool_calls": tool_calls,
        }

    # ── Responses API（/responses）────────────────────────────

    def build_responses_request_kwargs(
        self,
        messages: list,
        model: str,
        tools: Optional[list] = None,
        stream: bool = False,
        max_tokens: Optional[int] = None,
    ) -> dict:
        """构建 OpenAI Responses API（``/responses``）请求 kwargs。

        与 :meth:`build_request_kwargs` 的差异：

        - 消息 → ``input`` items + ``instructions``（system 提词）；
        - 工具 → 扁平 ``{"type": "function", "name": ..., "parameters": ...}``
          （``strict`` 保留，非 function 工具原样透传）；
        - ``max_tokens`` → ``max_output_tokens``；不发 Chat Completions 特有的
          ``stream_options``（Responses 在 ``response.completed`` 中自带 usage）；
        - ``store: false``——本项目每轮回传完整历史（无状态），不需要服务端
          存储响应；OpenAI 默认会保留 30 天，显式关闭以保护隐私（DeepSeek
          文档声明该字段不支持并被静默忽略，响应恒为 ``store: false``）；
        - 思考级别 → ``reasoning.effort``（见 :meth:`_responses_reasoning_effort`：
          关闭思考发 ``none``；``max`` 在 OpenAI 映射 ``high``，DeepSeek 原样发送）。

        默认实现适用于全部 OpenAI 兼容 provider（DeepSeek / GLM / MiMo /
        custom 等）；子类可覆盖以适配 provider 特有能力。
        """
        instructions, input_items = _convert_messages_for_responses(messages)
        kwargs: dict[str, Any] = {"model": model, "input": input_items, "store": False}
        if instructions:
            kwargs["instructions"] = instructions
        if tools:
            kwargs["tools"] = _convert_tools_for_responses(tools)
        if stream:
            kwargs["stream"] = True
        if max_tokens is not None and int(max_tokens) > 0:
            kwargs["max_output_tokens"] = int(max_tokens)

        # 温度 / 思考级别（与 Chat Completions 路径同口径：按 model 定位
        # 模型档案；仅 DeepSeek 思考模式忽略温度；思考级别映射为 effort）。
        try:
            from ...config.model_profiles import (
                effective_reasoning_effort, model_profile_for_model,
                request_temperature, thinking_enabled,
            )
            profile = model_profile_for_model(model)
            temperature = request_temperature(profile, model=model)
            if temperature is not None:
                kwargs["temperature"] = float(temperature)
            # 非推理能力模型不发送 reasoning（OpenAI 非推理模型会因未知参数
            # 400）；DeepSeek 适配器默认视为支持。
            if self._responses_supports_reasoning(model):
                effort_value = (
                    effective_reasoning_effort(profile)
                    if profile is not None
                    else effective_reasoning_effort()
                )
                effort = self._responses_reasoning_effort(
                    effort_value, thinking_enabled(),
                )
                if effort:
                    kwargs["reasoning"] = {"effort": effort}
        except Exception:
            pass
        return kwargs

    def _responses_supports_reasoning(self, model: str) -> bool:
        """该模型是否支持 Responses ``reasoning`` 参数（子类可收紧）。"""
        return True

    def _responses_reasoning_effort(
        self, effort: str, thinking_on: bool,
    ) -> str | None:
        """思考级别 → Responses ``reasoning.effort``（``None`` = 不发送）。

        基类按 OpenAI Responses 语义：``max`` 不在允许值内（``minimal`` /
        ``low`` / ``medium`` / ``high`` / ``none``），映射为 ``high``；思考
        模式关闭时显式发送 ``none``——**省略该字段等于不关闭**（服务端默认
        开启思考），这正是「Ctrl+T 关闭思考后 Responses 仍在思考」的根因。

        provider 特有映射（如 DeepSeek 支持 ``max`` 且 ``medium`` → ``high``）
        由子类覆盖。
        """
        if not thinking_on:
            return "none"
        value = str(effort or "").strip().lower()
        if not value:
            return None
        return "high" if value == "max" else value

    def parse_responses_response(self, response: dict) -> dict:
        """解析 Responses 非流式响应为统一格式。

        ``output`` 数组包含 ``message``（``output_text`` / ``refusal``）、
        ``reasoning``（``summary`` / ``reasoning_text``）与 ``function_call``
        三类 item。

        Raises:
            APIError: ``status == "failed"`` 时按 ``error`` 分类抛出（流式路径
                同语义）；``status == "incomplete"`` 且没有任何可用内容时抛
                :class:`ResponseIncompleteError`（不可重试——重发只会再次被
                截断 / 过滤）。
        """
        if not isinstance(response, dict):
            response = {}
        status = str(response.get("status") or "").strip().lower()
        if status == "failed":
            from ..errors import classify_stream_error

            raise classify_stream_error(response)

        content, reasoning, tool_calls, failed_ids = _extract_responses_output_items(
            response.get("output")
        )
        usage = _extract_responses_usage(response.get("usage"))
        if usage is None:
            usage = {"input": 0, "output": 0, "input_cache_hit": 0, "input_cache_miss": 0}
        if failed_ids:
            usage["_parse_failed_ids"] = failed_ids
        if status == "incomplete":
            details = response.get("incomplete_details")
            reason = ""
            if isinstance(details, dict):
                reason = str(details.get("reason") or "")
            if not content and not reasoning and not tool_calls:
                from ..errors import ResponseIncompleteError

                raise ResponseIncompleteError(reason)
            usage["_incomplete_reason"] = reason
        return {
            "content": content,
            "reasoning_content": reasoning,
            "usage": usage,
            "tool_calls": tool_calls,
        }

    def parse_responses_stream_chunk(
        self, chunk: dict, state: dict | None = None,
    ) -> dict:
        """Responses SSE 事件 → 统一增量格式（供 AsyncStreamPipeline 消费）。

        支持事件：

        - ``response.created``（清空本流累积状态）；
        - ``response.output_item.added``（分配工具序号 + 注册 output_index /
          item_id 映射）；
        - ``response.output_text.delta`` / ``response.refusal.delta``；
        - ``response.reasoning_text.delta`` / ``response.reasoning_summary_text.delta``；
        - ``response.function_call_arguments.delta``（按工具序号累积，已收到
          added 完整参数时忽略重复 delta）；
        - ``response.output_text.done`` / ``response.reasoning_*_done`` /
          ``response.function_call_arguments.done`` / ``response.output_item.done``
          ——作为 ``final_content`` / ``final_reasoning`` / ``final_tool_calls``
          下发，供管线在「网关只发终态、不发 delta」或「末尾 delta 丢失」时回退；
        - ``response.completed`` / ``response.incomplete``（usage + 最终 output
          回退 + 终态标记）；
        - ``response.failed`` / ``error``：按 :func:`classify_stream_error` 抛
          语义化异常（429 / 403 / 400 / 5xx 分类，不再统一 503）。

        Args:
            chunk: 单个 Responses SSE 事件 dict。
            state: 每流独立的累积状态（适配器实例按模型缓存共享，并发流必须
                传独立 dict，否则工具参数会串流）。None 时使用一次性的局部
                状态（仅适用于单流调试）。
        """
        acc = state if state is not None else {}
        result: dict[str, Any] = {
            "content": "",
            "reasoning_content": "",
            "tool_calls": [],
            "usage": None,
        }
        if not isinstance(chunk, dict):
            return result
        etype = str(chunk.get("type", "") or "")

        if etype == "response.created":
            acc.clear()
            return result

        if etype == "response.output_item.added":
            item = chunk.get("item") or {}
            if not isinstance(item, dict):
                return result
            output_index = chunk.get("output_index", 0)
            item_id = str(item.get("id") or "")
            if item.get("type") != "function_call":
                # 文本 / 推理 item 只登记 output_index（工具序号只分配给
                # function_call，避免 output_index 的稀疏占位把工具拆散）。
                if item_id:
                    acc.setdefault("item_index", {})[item_id] = output_index
                return result

            seq = int(acc.get("tool_count", 0) or 0)
            acc["tool_count"] = seq + 1
            if isinstance(output_index, int):
                acc.setdefault("output_to_tool", {})[output_index] = seq
            if item_id:
                acc.setdefault("item_tool_index", {})[item_id] = seq
            key = _RESPONSES_TOOL_KEY.format(seq)
            entry = acc.setdefault(key, {"id": "", "name": "", "args": ""})
            entry["id"] = str(item.get("call_id") or item.get("id") or "")
            entry["name"] = str(item.get("name", "") or "")
            # 少数实现会在 added 中直接给出完整参数（随后仍可能补发重复的
            # delta）——记入累积并标记 args_complete，delta 分支据此去重，
            # 修复「added 完整参数 + delta」被重复追加成非法 JSON 的问题。
            full_args = item.get("arguments")
            if isinstance(full_args, str) and full_args:
                entry["args"] = full_args
                entry["args_complete"] = True
                result["tool_calls"] = [{
                    "index": seq,
                    "id": entry["id"],
                    "function": {"name": entry["name"], "arguments": full_args},
                }]
            return result

        if etype == "response.output_text.delta":
            result["content"] = str(chunk.get("delta", "") or "")
            return result

        if etype == "response.refusal.delta":
            # 模型明确拒绝：与正文同等呈现（不能当空响应 → 无限重发）
            result["refusal"] = str(chunk.get("delta", "") or "")
            return result

        if etype in ("response.reasoning_summary_text.delta",
                     "response.reasoning_text.delta"):
            result["reasoning_content"] = str(chunk.get("delta", "") or "")
            return result

        if etype == "response.function_call_arguments.delta":
            idx = _responses_tool_index(chunk, acc)
            if idx is None:
                # 无法定位（非规范网关）：聚合到 -1，最终 output 会以
                # final_tool_calls 校正；不得回退 0 以免多工具参数互相覆盖。
                idx = -1
                acc["tool_params_unresolved"] = True
            key = _RESPONSES_TOOL_KEY.format(idx)
            entry = acc.setdefault(key, {"id": "", "name": "", "args": ""})
            delta = str(chunk.get("delta", "") or "")
            if not delta:
                return result
            if entry.get("args_complete"):
                # added 已给完整参数：重复 delta 直接忽略（去重）
                if delta in entry["args"] or entry["args"].startswith(delta):
                    return result
                entry.pop("args_complete", None)
            entry["args"] += delta
            result["tool_calls"] = [{
                "index": idx,
                "id": entry["id"],
                "function": {"name": entry["name"], "arguments": delta},
            }]
            return result

        if etype == "response.function_call_arguments.done":
            idx = _responses_tool_index(chunk, acc)
            if idx is None:
                idx = -1
            key = _RESPONSES_TOOL_KEY.format(idx)
            entry = acc.get(key) or {"id": "", "name": "", "args": ""}
            arguments = chunk.get("arguments")
            if isinstance(arguments, str) and arguments:
                entry["args"] = arguments
                entry["args_complete"] = True
            name = str(chunk.get("name") or entry.get("name") or "")
            call_id = str(chunk.get("item_id") or entry.get("id") or "")
            result["final_tool_calls"] = [{
                "index": idx,
                "id": call_id,
                "name": name,
                "arguments": entry.get("args", ""),
            }]
            return result

        if etype == "response.output_text.done":
            text = str(chunk.get("text", "") or "")
            if text:
                result["final_content"] = text
            return result

        if etype in ("response.reasoning_text.done",
                     "response.reasoning_summary_text.done"):
            text = str(chunk.get("text", "") or "")
            if text:
                result["final_reasoning"] = text
            return result

        if etype == "response.output_item.done":
            item = chunk.get("item") or {}
            if not isinstance(item, dict):
                return result
            if item.get("type") == "message":
                text = "".join(
                    str(block.get("text", "") or "")
                    for block in item.get("content") or []
                    if isinstance(block, dict)
                    and block.get("type") in ("output_text", "text")
                )
                if text:
                    result["final_content"] = text
            elif item.get("type") == "function_call":
                idx = _responses_tool_index(chunk, acc)
                if idx is None:
                    idx = -1
                arguments = item.get("arguments")
                if isinstance(arguments, str) and arguments:
                    key = _RESPONSES_TOOL_KEY.format(idx)
                    entry = acc.setdefault(key, {"id": "", "name": "", "args": ""})
                    entry["args"] = arguments
                    entry["args_complete"] = True
                result["final_tool_calls"] = [{
                    "index": idx,
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "name": str(item.get("name", "") or ""),
                    "arguments": str(arguments or ""),
                }]
            return result

        if etype in ("response.completed", "response.incomplete"):
            resp = chunk.get("response") or {}
            if not isinstance(resp, dict):
                resp = {}
            usage = _extract_responses_usage(resp.get("usage"))
            if usage is not None:
                result["usage"] = usage
            # 终态 output 回退：网关只发终态（无 delta）或末尾 delta 丢失时
            # 由管线按「补差 / 替换」吸收，不覆盖已渲染内容。
            content, reasoning, tool_calls, _failed = _extract_responses_output_items(
                resp.get("output")
            )
            if content:
                result["final_content"] = content
            if reasoning:
                result["final_reasoning"] = reasoning
            if tool_calls:
                result["final_tool_calls"] = [
                    {
                        "index": i,
                        "id": tc["id"],
                        "name": tc["name"],
                        "arguments": _tool_arguments_text(tc["arguments"]),
                    }
                    for i, tc in enumerate(tool_calls)
                ]
            if etype == "response.incomplete":
                details = resp.get("incomplete_details")
                reason = (
                    str(details.get("reason") or "")
                    if isinstance(details, dict) else ""
                )
                result["stream_status"] = "incomplete"
                result["incomplete_reason"] = reason
                acc["incomplete"] = True
                acc["incomplete_reason"] = reason
            else:
                result["stream_status"] = "completed"
            return result

        if etype in ("response.failed", "error"):
            from ..errors import classify_stream_error

            payload = chunk.get("response") if etype == "response.failed" else chunk
            payload = payload if isinstance(payload, dict) else {}
            error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
            message = str(
                error.get("message") or error.get("code") or error.get("type")
                or etype
            )
            acc["failed"] = True
            acc["failure_message"] = message
            raise classify_stream_error(payload)

        return result

    def _build_base_kwargs(self, model: str, messages: list,
                           tools: list | None = None,
                           stream: bool = False,
                           stream_options: dict | None = None,
                           max_tokens: int | None = None,
                           *,
                           extra_body: dict | None = None,
                           extra_kwargs: dict | None = None) -> dict:
        """构建 OpenAI 兼容格式的基础请求 kwargs。子类通过 extra_kwargs 注入差异。

        ``max_tokens``：``None`` / ``<=0`` 不写入请求（不限制，交给服务端默认），
        正数则显式写入。
        """
        kwargs: dict[str, Any] = {"model": model, "messages": messages}
        if stream:
            kwargs["stream"] = True
        if tools:
            kwargs["tools"] = tools
        if stream_options:
            kwargs["stream_options"] = stream_options
        if max_tokens is not None and int(max_tokens) > 0:
            kwargs["max_tokens"] = int(max_tokens)
        if extra_body:
            kwargs.setdefault("extra_body", {}).update(extra_body)
        if extra_kwargs:
            kwargs.update(extra_kwargs)
        return kwargs
