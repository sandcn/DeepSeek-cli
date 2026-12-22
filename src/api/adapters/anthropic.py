"""Anthropic API 适配器 — 消息格式转换

Anthropic 使用 /v1/messages 端点，消息格式与 OpenAI 不兼容。
此适配器在 OpenAI 格式和 Anthropic 格式之间做双向转换。
"""
from __future__ import annotations

import base64
import json
import logging
from typing import Any, Optional

from .base import BaseLLMAdapter

_logger = logging.getLogger(__name__)


def _convert_image_url_to_anthropic(url: str) -> dict | None:
    """将 OpenAI image_url data URI 转换为 Anthropic image block。

    支持 ``data:image/<type>;base64,<data>`` 格式（OpenAI 兼容 image_url）。
    无法解析时返回 None（调用方跳过该 block，不中断消息转换）。
    """
    if not url or not isinstance(url, str) or not url.startswith("data:"):
        return None
    try:
        header, _, data = url.partition(",")
        if not header.startswith("data:image/"):
            return None
        media_type = header[len("data:"):].split(";")[0].strip() or "image/png"
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        }
    except Exception:
        _logger.debug("image_url 转 Anthropic image block 失败", exc_info=True)
        return None


def _convert_tool_content_blocks(blocks: list) -> list:
    """将 OpenAI 兼容 content blocks 转为 Anthropic tool_result blocks。

    - text block → {"type": "text", "text": ...}
    - image_url block（data URI）→ {"type": "image", "source": {...}}
    - 其他已知 block 原样保留；无法转换的跳过。
    """
    converted: list = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            converted.append({"type": "text", "text": block.get("text", "")})
        elif btype == "image_url":
            url_container = block.get("image_url")
            url = url_container.get("url", "") if isinstance(url_container, dict) else ""
            img = _convert_image_url_to_anthropic(url)
            if img is not None:
                converted.append(img)
        elif btype == "image":
            attachment = block.get("attachment")
            if isinstance(attachment, dict):
                # DSH 附件图片引用（防御路径：正常发送前已 resolve 为
                # image_url；直接调用适配器的调用方仍可正确转换）。
                try:
                    from ...core.attachments import load_block_image
                    media_type, data, _meta = load_block_image(block)
                    converted.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": base64.b64encode(data).decode("ascii"),
                        },
                    })
                except Exception:
                    _logger.debug("附件图片转 Anthropic image block 失败", exc_info=True)
                continue
            # 已是 Anthropic image block，原样保留
            converted.append(block)
        elif btype in ("tool_result", "text_delta"):
            continue  # 嵌套结果/增量块无意义，跳过
        else:
            converted.append(block)
    return converted


#: 历史保守默认值（保留导出兼容；``None`` 现按「不限制」处理）。
_DEFAULT_MAX_OUTPUT_TOKENS = 4096
#: 调用方要求「不限制」（``max_tokens <= 0``）或未指定（``None``）时的输出
#: 上限。Anthropic 的 ``max_tokens`` 为必填字段，无法真正省略，故取项目内置
#: 模型元数据（``config.defaults.PROVIDERS``）标注的最大输出量级
#: （claude-opus-5-5 128K 输出）。此前 ``None`` 用 4096 保守值，主对话路径
#: 从不传 max_tokens → Anthropic 主对话被永久限制在 4096 tokens（长回答 /
#: 大工具参数被截断）。更老模型若上限更低，由 API 返回明确错误。
_UNLIMITED_MAX_OUTPUT_TOKENS = 128_000


def _resolve_max_tokens(max_tokens: int | None) -> int:
    """把通用的 ``max_tokens`` 语义映射为 Anthropic 必填字段。

    - ``None``：未指定 → 不限制（最大输出常量，与 OpenAI 兼容路径
      「不主动设置 = 交给服务端默认/最大」语义对齐）；
    - ``<= 0``：不限制 → 最大输出常量；
    - ``> 0``：使用调用方指定的值。
    """
    if max_tokens is None:
        return _UNLIMITED_MAX_OUTPUT_TOKENS
    value = int(max_tokens)
    return _UNLIMITED_MAX_OUTPUT_TOKENS if value <= 0 else value


class AnthropicAdapter(BaseLLMAdapter):
    """Anthropic API 适配器"""

    provider_name = "anthropic"
    _protocol: str = "anthropic"

    @staticmethod
    def _safe_json_loads(s: str | dict) -> dict:
        """安全解析 JSON 字符串，非合法 JSON 时返回空字典"""
        if isinstance(s, dict):
            return s
        try:
            return json.loads(s) if s else {}
        except json.JSONDecodeError:
            return {}

    def __init__(self, base_url: str = "https://api.anthropic.com/v1"):
        self._base_url = base_url.rstrip("/")
        # _stream_tool_acc 不再在 __init__ 中创建，改为在 parse_stream_chunk
        # 每次 message_start 时创建新实例，避免缓存适配器实例跨请求复用导致的残留污染。
        self._stream_tool_acc: dict = {}

    def is_reasoner_model(self, model: str) -> bool:
        return "thinking" in model

    def build_request_kwargs(
        self,
        messages: list,
        model: str,
        tools: Optional[list] = None,
        stream: bool = False,
        stream_options: Optional[dict] = None,
        max_tokens: Optional[int] = None,
    ) -> dict:
        """将 OpenAI 格式消息转换为 Anthropic 格式

        每次新请求开始前清理流式累积状态，防止缓存适配器实例
        跨请求复用导致的 _stream_tool_acc 残留污染。

        通过 _protocol 标记路由到 chat_completions_async_anthropic，
        使用 x-api-key 头和 /v1/messages 端点。

        Args:
            stream_options: 被忽略。Anthropic API 通过 message_delta
                事件自动返回 usage，无需通过 stream_options 显式请求。
            max_tokens: 输出上限；``None`` / ``<=0`` = 不限制（使用
                :data:`_UNLIMITED_MAX_OUTPUT_TOKENS`），``>0`` 用指定值。
        """
        # ★ 每次新请求开始时创建新的流式累积状态实例，而非 clear() 复用，
        #    彻底避免缓存适配器实例跨请求复用导致的残留污染。
        self._stream_tool_acc = {}

        system, anthro_messages = self._convert_messages(messages)
        kwargs: dict = {
            "model": model,
            "messages": anthro_messages,
            # max_tokens 为单次响应的最大输出 token 上限（Anthropic 必填）。
            # 未显式指定时按「不限制」使用最大输出常量（不再用 4096 保守值
            # ——主对话从不传该参数，否则长回答 / 大工具参数会被截断）。
            "max_tokens": _resolve_max_tokens(max_tokens),
        }
        # 温度（按模型档案 > 全局默认，Anthropic 官方支持 0.0~1.0，clamp 保证安全）。
        # 仅 DeepSeek 思考模式会忽略温度；Anthropic 模型始终按配置发送。
        try:
            from ...config.model_profiles import request_temperature as _request_temperature
            temperature = _request_temperature(model=model)
            if temperature is not None:
                kwargs["temperature"] = min(max(float(temperature), 0.0), 1.0)
        except (ImportError, TypeError, ValueError):
            pass
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = self._convert_tools(tools)
        if stream:
            kwargs["stream"] = True
        return kwargs

    def _convert_messages(self, messages: list) -> tuple:
        """转换消息格式。返回 (system_text, anthropic_messages)

        连续 tool 消息合并：OpenAI 格式一次多工具调用产生 N 条连续
        role=tool 消息，逐条转换会产生 N 条连续 user 消息——Anthropic
        API 要求消息角色交替，连续 user 消息报 400（"roles must
        alternate"）。因此 tool 消息先累积为 tool_result blocks，
        在遇到下一条非 tool 消息（或末尾）时统一 flush 为单个
        user 消息（多个 tool_result blocks）。
        """
        system_parts: list[str] = []
        anthro_msgs: list[dict] = []
        pending_tool_results: list[dict] = []

        def _flush_tool_results() -> None:
            """将累积的连续 tool_result blocks 输出为单个 user 消息。"""
            nonlocal pending_tool_results
            if not pending_tool_results:
                return
            if anthro_msgs and anthro_msgs[-1]["role"] == "user":
                # 防御异常历史（tool 紧跟 user）：合并进最后一个 user 消息，
                # 避免连续 user 消息再次触发 API 400
                anthro_msgs[-1]["content"] = (
                    anthro_msgs[-1]["content"] + pending_tool_results
                )
            else:
                anthro_msgs.append({
                    "role": "user",
                    "content": pending_tool_results,
                })
            pending_tool_results = []

        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "") or ""
            if role == "system":
                system_parts.append(content if isinstance(content, str) else str(content))
            elif role == "user":
                _flush_tool_results()
                if isinstance(content, list):
                    # 多模态用户消息（OpenAI 兼容 content blocks，如 image_url
                    # data URI）→ Anthropic content blocks（text/image）
                    anthro_msgs.append({
                        "role": "user",
                        "content": _convert_tool_content_blocks(content),
                    })
                else:
                    anthro_msgs.append({
                        "role": "user",
                        "content": [{"type": "text", "text": content}],
                    })
            elif role == "assistant":
                _flush_tool_results()
                tc = msg.get("tool_calls")
                if tc:
                    # 只有存在正文时才加入 text block：Anthropic 拒绝空的
                    # ``{"type": "text", "text": ""}`` 块（400），而模型只返回
                    # tool_use 无文本时 content 为空是最常见情形。
                    content_blocks: list[dict] = []
                    if content:
                        content_blocks.append({"type": "text", "text": content})
                    for t in tc:
                        func = t.get("function") or {}
                        content_blocks.append({
                            "type": "tool_use",
                            "id": t.get("id", ""),
                            "name": func.get("name", ""),
                            "input": AnthropicAdapter._safe_json_loads(func.get("arguments", "{}")),
                        })
                    anthro_msgs.append({"role": "assistant", "content": content_blocks})
                else:
                    anthro_msgs.append({
                        "role": "assistant",
                        "content": [{"type": "text", "text": content}],
                    })
            elif role == "tool":
                content_value: Any = content
                if isinstance(content, list):
                    # 多模态 content blocks（OpenAI 兼容格式，如 image_url
                    # data URI）→ Anthropic tool_result blocks（text/image）
                    content_value = _convert_tool_content_blocks(content)
                pending_tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": msg.get("tool_call_id", ""),
                    "content": content_value,
                })
        _flush_tool_results()
        return "\n".join(system_parts), anthro_msgs

    def _convert_tools(self, tools: list) -> list:
        """将 OpenAI 工具格式转换为 Anthropic 格式"""
        result = []
        for t in tools:
            func = t.get("function", t)
            result.append({
                "name": func.get("name", ""),
                "description": func.get("description", ""),
                "input_schema": func.get("parameters", {}),
            })
        return result

    def parse_response(self, response: dict) -> dict:
        """解析 Anthropic 非流式响应为统一格式"""
        content_blocks = response.get("content", [])
        content = ""
        reasoning_content = ""
        tool_calls = []
        for block in content_blocks:
            btype = block.get("type")
            if btype == "text":
                content += block.get("text", "")
            elif btype == "thinking":
                reasoning_content += block.get("thinking", "") or ""
            elif btype == "tool_use":
                tool_calls.append({
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "arguments": block.get("input", {}),
                })
        usage = response.get("usage", {})
        read = usage.get("cache_read_input_tokens", 0) or 0
        plain = usage.get("input_tokens", 0) or 0
        creation = usage.get("cache_creation_input_tokens", 0) or 0
        usage_out = {
            # 总输入 = 普通输入 + 缓存创建 + 缓存读取（此前漏算 cache_creation，
            # 导致 Anthropic 输入 token / 成本 / 上下文基线偏低）
            "input": plain + read + creation,
            "output": usage.get("output_tokens", 0),
            "input_cache_hit": read,
            "input_cache_miss": plain + creation,
        }
        stop_reason = str(response.get("stop_reason") or "")
        if stop_reason == "max_tokens":
            usage_out["_incomplete_reason"] = "max_output_tokens"
        elif stop_reason == "refusal":
            usage_out["_incomplete_reason"] = "content_filter"
        return {
            "content": content,
            "reasoning_content": reasoning_content,
            "usage": usage_out,
            "tool_calls": tool_calls,
        }

    def parse_stream_chunk(self, chunk: dict, state: dict | None = None) -> dict:
        """解析 Anthropic SSE 流式 chunk 为统一增量格式

        处理如下 Anthropic SSE 事件类型：
          - message_start：清空本流累积状态并记录 message.usage 的输入 token
          - content_block_start：工具块开始，记录 id/name（完整 input 直接输出）
          - content_block_delta：文本增量 (text_delta)、思考增量 (thinking_delta)
            或工具参数增量 (input_json_delta)
          - content_block_stop：工具块结束，输出累积的完整 tool_call
          - message_delta：用量信息（输入用量回退 message_start 记录值）

        工具调用条目为统一结构
        ``{"index", "id", "name", "arguments": dict}``——由管线归一化为
        OpenAI delta 形状（``function.name`` / ``function.arguments``）后交给
        ``ToolCallsHandler``（修复此前 Anthropic 工具调用因缺少 ``function``
        字段导致流式累积丢名 / 丢参数的问题）。

        Args:
            chunk: Anthropic SSE 事件 dict。
            state: 每流独立的累积状态 dict（并发流安全）。调用方（如
                pipeline_async 的 _anthropic_to_unified）为每条流传入独立
                dict；None 时回退到实例级 _stream_tool_acc（向后兼容，
                仅限单流调用方使用——并发流须显式传 state，否则工具参数
                会在流间交叉污染）。

        注意：每次新流式调用开始时（message_start type），清空残留的
        累积状态，防止因前一次调用中途中断（content_block_stop
        未触发）导致工具参数残留污染本次调用。
        """
        chunk_type = chunk.get("type", "")

        # 每流独立累积状态：state 显式传入时用它（并发安全）；
        # 否则回退实例级字典（向后兼容）。
        if chunk_type == "message_start":
            if state is not None:
                state.clear()
                acc = state
            else:
                self._stream_tool_acc = {}
                acc = self._stream_tool_acc
            message = chunk.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            if isinstance(usage, dict):
                try:
                    acc["_input_tokens"] = int(usage.get("input_tokens", 0) or 0)
                    acc["_cache_read_input_tokens"] = int(
                        usage.get("cache_read_input_tokens", 0) or 0
                    )
                    acc["_cache_creation_input_tokens"] = int(
                        usage.get("cache_creation_input_tokens", 0) or 0
                    )
                except (TypeError, ValueError):
                    acc["_input_tokens"] = 0
                    acc["_cache_read_input_tokens"] = 0
                    acc["_cache_creation_input_tokens"] = 0
        else:
            acc = state if state is not None else self._stream_tool_acc

        result: dict = {
            "content": "",
            "reasoning_content": "",
            "tool_calls": [],
            "usage": None,
        }

        if chunk_type == "content_block_delta":
            delta = chunk.get("delta", {})
            dtype = delta.get("type")
            if dtype == "text_delta":
                result["content"] = delta.get("text", "")
            elif dtype == "thinking_delta":
                # Anthropic extended thinking：思考增量（模型开启 thinking 块时）
                result["reasoning_content"] = delta.get("thinking", "")
            elif dtype == "input_json_delta":
                # 累积增量 JSON 片段
                partial_json = delta.get("partial_json", "")
                index = chunk.get("index", 0)
                key = f"tool_{index}"
                entry = acc.get(key)
                if not isinstance(entry, dict):
                    entry = {
                        "partial": "", "id": "", "name": "",
                        "index": index, "emitted": False,
                    }
                    acc[key] = entry
                if not entry.get("emitted"):
                    entry["partial"] += partial_json

        elif chunk_type == "content_block_start":
            block = chunk.get("content_block", {})
            if block.get("type") == "tool_use":
                index = chunk.get("index", 0)
                key = f"tool_{index}"
                entry = {
                    "partial": "",
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "index": index,
                    "emitted": False,
                }
                acc[key] = entry
                # 仅当 input 是**非空对象**时视为已完整下发（部分网关在
                # start 中直接给完整参数）。Anthropic 官方流式的 start 事件
                # 对工具调用固定携带 ``"input": {}`` 占位，随后再以
                # input_json_delta 发送参数——把空 {} 当完整参数会提前产出
                # 一个空工具调用，stop 时再产出完整参数 → 参数拼接成
                # ``{}{...}`` 非法 JSON（工具调用流式失败根因）。
                full_input = block.get("input")
                if isinstance(full_input, dict) and full_input:
                    entry["emitted"] = True
                    result["tool_calls"] = [{
                        "index": index,
                        "id": entry["id"],
                        "name": entry["name"],
                        "arguments": full_input,
                    }]

        elif chunk_type == "content_block_stop":
            index = chunk.get("index", 0)
            key = f"tool_{index}"
            acc_entry = acc.pop(key, None)
            if isinstance(acc_entry, dict) and not acc_entry.get("emitted"):
                partial = str(acc_entry.get("partial") or "")
                if partial:
                    try:
                        arguments = json.loads(partial)
                    except json.JSONDecodeError:
                        # 截断 / 非法 JSON：原样输出参数串（而不是包成
                        # {"raw": ...} 的「合法」对象）。下游
                        # convert_tool_calls_map_with_status 解析失败会置
                        # _parse_failed_ids → retry_on_parse_failure 重试；
                        # 此前包一层 dict 会让残缺参数被当作有效参数执行。
                        arguments = partial
                    else:
                        if not isinstance(arguments, dict):
                            arguments = {"value": arguments}
                else:
                    arguments = {}
                result["tool_calls"] = [{
                    "index": index,
                    "id": acc_entry.get("id", ""),
                    "name": acc_entry.get("name", ""),
                    "arguments": arguments,
                }]

        elif chunk_type == "message_delta":
            usage = chunk.get("usage", {})
            if isinstance(usage, dict) and usage:
                plain = usage.get("input_tokens")
                if plain is None:
                    plain = acc.get("_input_tokens", 0)
                read = usage.get("cache_read_input_tokens")
                if read is None:
                    read = acc.get("_cache_read_input_tokens", 0)
                creation = usage.get("cache_creation_input_tokens")
                if creation is None:
                    creation = acc.get("_cache_creation_input_tokens", 0)
                try:
                    plain_i = int(plain or 0)
                    read_i = int(read or 0)
                    creation_i = int(creation or 0)
                    output_i = int(usage.get("output_tokens", 0) or 0)
                except (TypeError, ValueError):
                    plain_i = read_i = creation_i = output_i = 0
                result["usage"] = {
                    "input": plain_i + read_i + creation_i,
                    "output": output_i,
                    "input_cache_hit": read_i,
                    "input_cache_miss": plain_i + creation_i,
                }
            # stop_reason 截断 / 拒绝：标记 incomplete，供流式管线丢弃残缺
            # 工具调用并提示用户（此前被忽略，截断输出当正常回答落库）。
            delta_obj = chunk.get("delta") if isinstance(chunk.get("delta"), dict) else {}
            stop_reason = str(
                delta_obj.get("stop_reason") or chunk.get("stop_reason") or ""
            )
            if stop_reason == "max_tokens":
                result["stream_status"] = "incomplete"
                result["incomplete_reason"] = "max_output_tokens"
            elif stop_reason == "refusal":
                result["stream_status"] = "incomplete"
                result["incomplete_reason"] = "content_filter"

        return result
