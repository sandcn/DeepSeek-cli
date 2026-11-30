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

    Returns:
        (input_cache_hit, input_cache_miss) 均为 int；无法识别时返回 (0, 0)。
    """
    if not isinstance(raw_usage, dict):
        return 0, 0
    hit = raw_usage.get("prompt_cache_hit_tokens", 0) or 0
    miss = raw_usage.get("prompt_cache_miss_tokens", 0) or 0
    if hit or miss:
        return int(hit), int(miss)
    details = raw_usage.get("prompt_tokens_details") or {}
    if isinstance(details, dict):
        cached = details.get("cached_tokens", 0) or 0
        if cached:
            total = raw_usage.get("prompt_tokens", 0) or 0
            cached = int(cached)
            return cached, max(int(total) - cached, 0)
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
            elif btype == "image_url":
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
    - ``tool`` → ``function_call_output``；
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
            items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id", "") or ""),
                "output": _content_to_text(content),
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
    """OpenAI chat 工具 schema → Responses 扁平工具 schema。"""
    result: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        func = tool.get("function", tool)
        result.append({
            "type": "function",
            "name": str(func.get("name", "") or ""),
            "description": str(func.get("description", "") or ""),
            "parameters": func.get("parameters") or {},
        })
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
    return {
        "input": input_tokens,
        "output": output_tokens,
        "input_cache_hit": cached,
        "input_cache_miss": max(0, miss) if miss is not None else max(input_tokens - cached, 0),
    }


def effective_api_type() -> str:
    """当前生效模型档案的 API 类型（无档案/异常 → ``completions``）。"""
    try:
        from ...config.model_profiles import current_api_type
        return current_api_type()
    except Exception:
        return "completions"


_RESPONSES_TOOL_KEY = "tool_{}"


def _responses_tool_index(chunk: dict, state: dict) -> int:
    """定位 Responses 工具调用事件对应的 output_index。"""
    raw = chunk.get("output_index")
    if isinstance(raw, int):
        return raw
    item_id = str(chunk.get("item_id") or "")
    mapping = state.get("item_index")
    if item_id and isinstance(mapping, dict) and item_id in mapping:
        return int(mapping[item_id])
    return 0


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
        - 工具 → 扁平 ``{"type": "function", "name": ..., "parameters": ...}``；
        - ``max_tokens`` → ``max_output_tokens``；不发 Chat Completions 特有的
          ``stream_options``（Responses 在 ``response.completed`` 中自带 usage）；
        - 思考级别 → ``reasoning.effort``（``max`` 映射为 ``high``；思考模式
          关闭时不发送，交给服务端默认）。

        默认实现适用于全部 OpenAI 兼容 provider（DeepSeek / GLM / MiMo /
        custom 等）；子类可覆盖以适配 provider 特有能力。
        """
        instructions, input_items = _convert_messages_for_responses(messages)
        kwargs: dict[str, Any] = {"model": model, "input": input_items}
        if instructions:
            kwargs["instructions"] = instructions
        if tools:
            kwargs["tools"] = _convert_tools_for_responses(tools)
        if stream:
            kwargs["stream"] = True
        if max_tokens is not None and int(max_tokens) > 0:
            kwargs["max_output_tokens"] = int(max_tokens)

        # 温度 / 思考级别（与 Chat Completions 路径同口径：思考模式开启时
        # DeepSeek 忽略温度，故不发；思考级别映射为 Responses 的 effort）。
        try:
            from ...config.model_profiles import (
                effective_reasoning_effort, request_temperature, thinking_enabled,
            )
            temperature = request_temperature()
            if temperature is not None:
                kwargs["temperature"] = float(temperature)
            if thinking_enabled():
                effort = str(effective_reasoning_effort() or "").strip().lower()
                kwargs["reasoning"] = {"effort": "high" if effort == "max" else effort}
        except Exception:
            pass
        return kwargs

    def parse_responses_response(self, response: dict) -> dict:
        """解析 Responses 非流式响应为统一格式。

        ``output`` 数组包含 ``message``（``output_text``）、``reasoning``
        （``summary`` / ``reasoning_text``）与 ``function_call`` 三类 item。
        """
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[dict] = []
        output = response.get("output") if isinstance(response, dict) else None
        for item in output or []:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "message":
                for block in item.get("content") or []:
                    if isinstance(block, dict) and block.get("type") in ("output_text", "text"):
                        content_parts.append(str(block.get("text", "") or ""))
            elif itype == "reasoning":
                for summary in item.get("summary") or []:
                    if isinstance(summary, dict):
                        reasoning_parts.append(str(summary.get("text", "") or ""))
                for block in item.get("content") or []:
                    if isinstance(block, dict) and block.get("type") in ("reasoning_text", "text"):
                        reasoning_parts.append(str(block.get("text", "") or ""))
            elif itype == "function_call":
                raw_args = item.get("arguments", "")
                try:
                    arguments = json.loads(raw_args) if isinstance(raw_args, str) and raw_args else {}
                except (json.JSONDecodeError, TypeError):
                    arguments = {"raw": raw_args}
                tool_calls.append({
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "name": str(item.get("name", "") or ""),
                    "arguments": arguments if isinstance(arguments, dict) else {},
                })
        usage = _extract_responses_usage(response.get("usage")) if isinstance(response, dict) else None
        return {
            "content": "".join(content_parts),
            "reasoning_content": "".join(reasoning_parts),
            "usage": usage or {
                "input": 0, "output": 0,
                "input_cache_hit": 0, "input_cache_miss": 0,
            },
            "tool_calls": tool_calls,
        }

    def parse_responses_stream_chunk(
        self, chunk: dict, state: dict | None = None,
    ) -> dict:
        """Responses SSE 事件 → 统一增量格式（供 AsyncStreamPipeline 消费）。

        支持事件：``response.created`` / ``response.output_item.added`` /
        ``response.output_text.delta`` / ``response.reasoning_*_text.delta`` /
        ``response.function_call_arguments.delta`` / ``response.completed`` /
        ``response.incomplete``；``response.failed`` / ``error`` 抛可重试的
        ``ServerError``（交由重试层处理）。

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
            idx = chunk.get("output_index", 0)
            if item.get("id"):
                acc.setdefault("item_index", {})[str(item["id"])] = idx
            if item.get("type") == "function_call":
                key = _RESPONSES_TOOL_KEY.format(idx)
                entry = acc.setdefault(key, {"id": "", "name": "", "args": ""})
                entry["id"] = str(item.get("call_id") or item.get("id") or "")
                entry["name"] = str(item.get("name", "") or "")
                # 少数实现会在 added 中直接给出完整参数；非空时作为一次完整
                # 增量下发（正常流式实现此处为空串，随后由 arguments.delta 累积）。
                full_args = item.get("arguments")
                if isinstance(full_args, str) and full_args:
                    result["tool_calls"] = [{
                        "index": idx,
                        "id": entry["id"],
                        "function": {"name": entry["name"], "arguments": full_args},
                    }]
            return result

        if etype == "response.output_text.delta":
            result["content"] = str(chunk.get("delta", "") or "")
            return result

        if etype in ("response.reasoning_summary_text.delta",
                     "response.reasoning_text.delta"):
            result["reasoning_content"] = str(chunk.get("delta", "") or "")
            return result

        if etype == "response.function_call_arguments.delta":
            idx = _responses_tool_index(chunk, acc)
            key = _RESPONSES_TOOL_KEY.format(idx)
            entry = acc.setdefault(key, {"id": "", "name": "", "args": ""})
            delta = str(chunk.get("delta", "") or "")
            entry["args"] += delta
            result["tool_calls"] = [{
                "index": idx,
                "id": entry["id"],
                "function": {"name": entry["name"], "arguments": delta},
            }]
            return result

        if etype in ("response.completed", "response.incomplete"):
            resp = chunk.get("response") or {}
            usage = _extract_responses_usage(
                resp.get("usage") if isinstance(resp, dict) else None
            )
            if usage is not None:
                result["usage"] = usage
            return result

        if etype in ("response.failed", "error"):
            payload = chunk.get("response") if etype == "response.failed" else chunk
            payload = payload if isinstance(payload, dict) else {}
            error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
            message = (
                error.get("message") or error.get("code") or error.get("type")
                or etype
            )
            from ..errors import ServerError
            raise ServerError(503, f"Responses API 错误: {message}")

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
