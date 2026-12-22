"""Responses API 支持（2026-12-01 用户需求）。

覆盖：

- 模型档案 ``api_type`` 字段（默认 completions、非法值回退、字段顺序）；
- Responses 端点 URL 推导；
- 请求体转换（instructions / input items / function_call / tool schema）；
- 非流式响应解析（message / reasoning / function_call / usage）；
- 流式事件解析（output_text / reasoning / function_call_arguments / usage）；
- 客户端请求的端点与请求体（monkeypatch httpx 客户端，离线）。
"""

from __future__ import annotations

import json

import pytest

import src.api.client_async as client_async
import src.config as config_pkg
import src.config.model_profiles as model_profiles
from src.api.adapters.base import (
    _convert_messages_for_responses,
    _extract_responses_usage,
)
from src.api.adapters.deepseek import DeepSeekAdapter
from src.api.client_async import _responses_url
from src.config.model_profiles import (
    API_TYPE_ANTHROPIC,
    API_TYPE_CHAT_COMPLETIONS,
    API_TYPE_RESPONSES,
    FIELD_KEYS,
    api_type_choices,
    base_url_for_api_type,
    empty_profile,
    normalize_api_type,
    normalize_profile,
    profile_api_type,
    validate_profile,
)


# ── 配置层 ────────────────────────────────────────────────


def test_api_type_normalization_defaults_to_completions():
    assert normalize_api_type("") == API_TYPE_CHAT_COMPLETIONS
    assert normalize_api_type(None) == API_TYPE_CHAT_COMPLETIONS
    assert normalize_api_type("bogus") == API_TYPE_CHAT_COMPLETIONS
    assert normalize_api_type("Responses") == API_TYPE_RESPONSES


def test_profile_field_and_defaults():
    assert "api_type" in FIELD_KEYS
    # 顺序：提供商 → API 类型 → 模型名（新增时的交互引导顺序）
    assert FIELD_KEYS.index("api_type") == FIELD_KEYS.index("provider") + 1

    profile = empty_profile()
    assert profile["api_type"] == API_TYPE_CHAT_COMPLETIONS

    assert api_type_choices()[0][0] == API_TYPE_CHAT_COMPLETIONS
    assert [value for value, _ in api_type_choices()] == [
        API_TYPE_CHAT_COMPLETIONS, API_TYPE_RESPONSES, API_TYPE_ANTHROPIC,
    ]


def test_normalize_and_validate_profile_keep_api_type():
    profile = normalize_profile({"model": "m", "api_type": "responses"})
    assert profile["api_type"] == API_TYPE_RESPONSES
    assert profile_api_type(profile) == API_TYPE_RESPONSES

    # 非法值回退默认，校验后就地规范化
    legacy = {"model": "m", "name": "m", "api_type": "nope"}
    profile = normalize_profile(legacy)
    assert validate_profile(profile, []) == ""
    assert profile["api_type"] == API_TYPE_CHAT_COMPLETIONS

    # 历史档案（无字段）→ 默认 Completions
    assert profile_api_type({"model": "m"}) == API_TYPE_CHAT_COMPLETIONS


# ── 请求体转换 ────────────────────────────────────────────


def test_responses_url_derivation():
    assert _responses_url("https://api.deepseek.com/v1/chat/completions") == \
        "https://api.deepseek.com/v1/responses"
    assert _responses_url("https://api.openai.com/v1") == \
        "https://api.openai.com/v1/responses"
    assert _responses_url("https://example.com/responses") == \
        "https://example.com/responses"
    assert _responses_url("") == ""


def test_base_url_for_api_type_roundtrip():
    chat = "https://api.deepseek.com/v1/chat/completions"
    resp = "https://api.deepseek.com/v1/responses"

    assert base_url_for_api_type(chat, API_TYPE_RESPONSES) == resp
    assert base_url_for_api_type(resp, API_TYPE_CHAT_COMPLETIONS) == chat
    # 幂等：已是目标端点时原样返回
    assert base_url_for_api_type(resp, API_TYPE_RESPONSES) == resp
    assert base_url_for_api_type(chat, API_TYPE_CHAT_COMPLETIONS) == chat
    # 自定义根地址：切 responses 追加端点，切 completions 不改写
    assert base_url_for_api_type("https://api.openai.com/v1", API_TYPE_RESPONSES) == \
        "https://api.openai.com/v1/responses"
    assert base_url_for_api_type("https://api.anthropic.com/v1", API_TYPE_CHAT_COMPLETIONS) == \
        "https://api.anthropic.com/v1"
    # 空地址保持空（调用方回退 provider 默认）
    assert base_url_for_api_type("", API_TYPE_RESPONSES) == ""


def test_convert_messages_for_responses():
    messages = [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "你好"},
        {
            "role": "assistant",
            "content": "调用工具",
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "read", "arguments": {"path": "a.py"}},
            }],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "文件内容"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA"},
                },
            ],
        },
    ]
    instructions, items = _convert_messages_for_responses(messages)

    assert instructions == "你是助手"
    assert items[0] == {
        "type": "message", "role": "user",
        "content": [{"type": "input_text", "text": "你好"}],
    }
    assert items[1] == {
        "type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": "调用工具"}],
    }
    assert items[2] == {
        "type": "function_call",
        "call_id": "call_1",
        "name": "read",
        "arguments": json.dumps({"path": "a.py"}, ensure_ascii=False),
    }
    assert items[3] == {
        "type": "function_call_output",
        "call_id": "call_1",
        "output": "文件内容",
    }
    assert items[4]["content"] == [
        {"type": "input_text", "text": "看图"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
    ]


def test_build_responses_request_kwargs(monkeypatch):
    monkeypatch.setattr(model_profiles, "request_temperature", lambda *a, **k: 0.5)
    monkeypatch.setattr(model_profiles, "thinking_enabled", lambda *a, **k: True)
    monkeypatch.setattr(
        model_profiles, "effective_reasoning_effort", lambda *a, **k: "max",
    )

    adapter = DeepSeekAdapter()
    tools = [{
        "type": "function",
        "function": {
            "name": "read",
            "description": "读取文件",
            "parameters": {"type": "object", "properties": {}},
        },
    }]
    kwargs = adapter.build_responses_request_kwargs(
        [{"role": "user", "content": "hi"}],
        "deepseek-v4-pro",
        tools=tools,
        stream=True,
        max_tokens=100,
    )

    assert kwargs["model"] == "deepseek-v4-pro"
    assert kwargs["stream"] is True
    assert kwargs["input"][0]["content"][0]["type"] == "input_text"
    assert kwargs["tools"] == [{
        "type": "function",
        "name": "read",
        "description": "读取文件",
        "parameters": {"type": "object", "properties": {}},
    }]
    assert kwargs["max_output_tokens"] == 100
    assert kwargs["temperature"] == 0.5
    # DeepSeek 支持 reasoning.effort=max，不得像 OpenAI 那样降级为 high
    assert kwargs["reasoning"] == {"effort": "max"}
    # 无状态回放：显式关闭服务端存储
    assert kwargs["store"] is False
    # Chat Completions 专有字段不得混入 Responses 请求
    assert "stream_options" not in kwargs
    assert "messages" not in kwargs
    assert "max_tokens" not in kwargs


def test_build_responses_request_kwargs_thinking_disabled(monkeypatch):
    monkeypatch.setattr(model_profiles, "request_temperature", lambda *a, **k: 0.2)
    monkeypatch.setattr(model_profiles, "thinking_enabled", lambda *a, **k: False)

    adapter = DeepSeekAdapter()
    kwargs = adapter.build_responses_request_kwargs(
        [{"role": "user", "content": "hi"}], "model-x",
    )
    # 关闭思考必须显式发 none：省略该字段等于服务端默认开启思考
    assert kwargs["reasoning"] == {"effort": "none"}
    assert kwargs["temperature"] == 0.2
    assert "max_output_tokens" not in kwargs


def test_responses_effort_mapping_per_provider():
    from src.api.adapters.base import BaseLLMAdapter
    from src.api.adapters.openai_compat import OpenAICompatAdapter

    # 基类（OpenAI 语义）：max 不在允许值内 → high
    base_effort = BaseLLMAdapter._responses_reasoning_effort
    deepseek = DeepSeekAdapter()
    openai = OpenAICompatAdapter()

    assert deepseek._responses_reasoning_effort("max", True) == "max"
    assert deepseek._responses_reasoning_effort("medium", True) == "high"
    assert deepseek._responses_reasoning_effort("minimal", True) == "low"
    assert deepseek._responses_reasoning_effort("max", False) == "none"

    assert openai._responses_reasoning_effort("max", True) == "high"
    assert openai._responses_reasoning_effort("medium", True) == "medium"
    assert openai._responses_reasoning_effort("max", False) == "none"
    assert base_effort(openai, "max", True) == "high"


# ── 响应解析 ──────────────────────────────────────────────


def test_parse_responses_response():
    adapter = DeepSeekAdapter()
    response = {
        "id": "resp_1",
        "object": "response",
        "status": "completed",
        "output": [
            {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "先思考"}],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "答案"}],
            },
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "read",
                "arguments": '{"path": "a.py"}',
            },
        ],
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "input_tokens_details": {"cached_tokens": 40},
        },
    }
    parsed = adapter.parse_responses_response(response)

    assert parsed["content"] == "答案"
    assert parsed["reasoning_content"] == "先思考"
    assert parsed["tool_calls"] == [{
        "id": "call_1", "name": "read", "arguments": {"path": "a.py"},
    }]
    assert parsed["usage"] == {
        "input": 100, "output": 20,
        "input_cache_hit": 40, "input_cache_miss": 60,
    }


def test_parse_responses_stream_chunk_sequence():
    adapter = DeepSeekAdapter()
    state: dict = {}

    # 新流开始：清空残留状态
    state["stale"] = True
    adapter.parse_responses_stream_chunk({"type": "response.created"}, state)
    assert state == {}

    out = adapter.parse_responses_stream_chunk({
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {
            "id": "fc_1", "type": "function_call",
            "call_id": "call_1", "name": "read", "arguments": "",
        },
    }, state)
    assert out["tool_calls"] == []

    out = adapter.parse_responses_stream_chunk({
        "type": "response.output_text.delta", "delta": "你好",
    }, state)
    assert out["content"] == "你好"

    out = adapter.parse_responses_stream_chunk({
        "type": "response.reasoning_summary_text.delta", "delta": "思考",
    }, state)
    assert out["reasoning_content"] == "思考"

    out = adapter.parse_responses_stream_chunk({
        "type": "response.function_call_arguments.delta",
        "output_index": 0,
        "item_id": "fc_1",
        "delta": '{"path":',
    }, state)
    assert out["tool_calls"] == [{
        "index": 0,
        "id": "call_1",
        "function": {"name": "read", "arguments": '{"path":'},
    }]

    adapter.parse_responses_stream_chunk({
        "type": "response.function_call_arguments.delta",
        "output_index": 0,
        "item_id": "fc_1",
        "delta": ' "a.py"}',
    }, state)

    out = adapter.parse_responses_stream_chunk({
        "type": "response.completed",
        "response": {
            "usage": {
                "input_tokens": 50,
                "output_tokens": 10,
                "input_tokens_details": {"cached_tokens": 0},
            },
        },
    }, state)
    assert out["usage"] == {
        "input": 50, "output": 10, "input_cache_hit": 0, "input_cache_miss": 50,
    }
    assert state["tool_0"]["args"] == '{"path": "a.py"}'


def test_parse_responses_stream_failed_raises():
    from src.api.errors import ServerError

    adapter = DeepSeekAdapter()
    with pytest.raises(ServerError):
        adapter.parse_responses_stream_chunk({
            "type": "response.failed",
            "response": {"error": {"message": "boom"}},
        })


def test_extract_responses_usage_handles_missing_fields():
    assert _extract_responses_usage(None) is None
    assert _extract_responses_usage({}) is None
    assert _extract_responses_usage({"input_tokens": "x"}) is None


def test_extract_responses_usage_deepseek_style_cache_fields():
    usage = _extract_responses_usage({
        "input_tokens": 100,
        "output_tokens": 5,
        "prompt_cache_hit_tokens": 30,
        "prompt_cache_miss_tokens": 70,
    })
    assert usage == {
        "input": 100, "output": 5,
        "input_cache_hit": 30, "input_cache_miss": 70,
    }


# ── 客户端请求（离线 monkeypatch） ────────────────────────


class _DummyResponse:
    status_code = 200
    text = ""

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _DummyClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls: list[dict] = []

    async def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        return _DummyResponse(self.payload)


@pytest.mark.asyncio
async def test_chat_completions_async_responses_request(monkeypatch):
    dummy = _DummyClient({"id": "resp_1", "output": []})

    async def _get_client():
        return dummy

    monkeypatch.setattr(client_async, "get_async_client", _get_client)
    monkeypatch.setattr(
        config_pkg, "BASE_URL",
        "https://api.deepseek.com/v1/chat/completions", raising=False,
    )

    result = await client_async.chat_completions_async_responses(
        model="deepseek-v4-pro",
        input=[{
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "hi"}],
        }],
        instructions="你是助手",
        stream=False,
    )

    assert result == {"id": "resp_1", "output": []}
    assert len(dummy.calls) == 1
    call = dummy.calls[0]
    assert call["url"] == "https://api.deepseek.com/v1/responses"
    assert call["json"] == {
        "model": "deepseek-v4-pro",
        "input": [{
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "hi"}],
        }],
        "instructions": "你是助手",
    }
    assert call["headers"]["Authorization"].startswith("Bearer ")
    assert "stream" not in call["json"]

# ── 流式管线契约（「切换 Responses 后无输出」回归） ──────────


def test_normalize_unified_delta_chunk():
    from src.api.stream.pipeline_async import _normalize_stream_chunk

    chunk = _normalize_stream_chunk({
        "content": "回答",
        "reasoning_content": "思考",
        "tool_calls": [],
        "usage": None,
    })
    assert chunk["choices"][0]["delta"] == {
        "content": "回答",
        "reasoning_content": "思考",
    }
    assert "usage" not in chunk


def test_normalize_keeps_openai_chunk_unchanged():
    from src.api.stream.pipeline_async import _normalize_stream_chunk

    raw = {"choices": [{"delta": {"content": "x"}}], "usage": None}
    assert _normalize_stream_chunk(raw) is raw


def test_normalize_unified_usage_only_chunk():
    from src.api.stream.pipeline_async import _normalize_stream_chunk

    chunk = _normalize_stream_chunk({
        "content": "",
        "reasoning_content": "",
        "tool_calls": [],
        "usage": {"input": 10, "output": 2},
    })
    assert chunk["choices"] == []
    assert chunk["usage"] == {"input": 10, "output": 2}


@pytest.mark.asyncio
async def test_responses_stream_events_reach_pipeline():
    """事件序列经归一化后必须产出思考 / 回答 / 工具调用（用户报告的症状）。"""
    from src.api.stream.context import StreamContext
    from src.api.stream.pipeline_async import AsyncStreamPipeline, _normalize_stream_chunk

    adapter = DeepSeekAdapter()
    state: dict = {}
    events = [
        {"type": "response.created"},
        {"type": "response.reasoning_summary_text.delta", "delta": "思考"},
        {"type": "response.output_text.delta", "delta": "回答"},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "id": "fc_1", "type": "function_call",
                "call_id": "call_1", "name": "read", "arguments": "",
            },
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "item_id": "fc_1",
            "delta": '{"path":',
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "item_id": "fc_1",
            "delta": ' "a.py"}',
        },
        {
            "type": "response.completed",
            "response": {"usage": {"input_tokens": 10, "output_tokens": 5}},
        },
    ]

    async def _stream():
        for event in events:
            parsed = adapter.parse_responses_stream_chunk(event, state)
            yield _normalize_stream_chunk(parsed)

    ctx = StreamContext("deepseek-v4-pro", None, "test", True)
    reasoning, content, usage, tool_calls = await AsyncStreamPipeline().process(
        ctx, _stream(), True,
    )

    assert reasoning == "思考"
    assert content == "回答"
    assert tool_calls == [{
        "id": "call_1", "name": "read", "arguments": {"path": "a.py"},
    }]
    assert usage["input"] == 10 and usage["output"] == 5

# ── 2026-12 缺陷修复回归 ──────────────────────────────────


def test_responses_tool_output_keeps_input_image():
    """read_image 类工具的图片必须按 input_image 透传（不能压成 "[image]"）。"""
    messages = [
        {"role": "user", "content": "看图"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_1",
                "function": {"name": "read_image", "arguments": "{}"},
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": [
                {"type": "text", "text": "ok"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA"},
                },
            ],
        },
    ]
    _, items = _convert_messages_for_responses(messages)
    assert items[-1] == {
        "type": "function_call_output",
        "call_id": "call_1",
        "output": [
            {"type": "input_text", "text": "ok"},
            {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
        ],
    }


def test_responses_tools_keep_strict_and_non_function():
    from src.api.adapters.base import _convert_tools_for_responses

    converted = _convert_tools_for_responses([
        {"type": "function", "function": {
            "name": "read", "strict": True,
            "parameters": {"type": "object", "properties": {}},
        }},
        {"type": "web_search"},
    ])
    assert converted[0]["strict"] is True
    assert converted[0]["name"] == "read"
    # 非 function 工具原样透传，不能被改写成空名 function
    assert converted[1] == {"type": "web_search"}


def test_parse_responses_arguments_object_and_invalid():
    from src.api.adapters.base import _parse_responses_arguments

    assert _parse_responses_arguments({"path": "a.py"}) == {"path": "a.py"}
    assert _parse_responses_arguments('{"path": "a.py"}') == {"path": "a.py"}
    assert _parse_responses_arguments("") == {}
    # 非法 JSON / 非对象 JSON → None（由调用方标记解析失败并重试）
    assert _parse_responses_arguments("{bad") is None
    assert _parse_responses_arguments("[1,2]") is None


def test_parse_responses_response_arguments_object_form():
    adapter = DeepSeekAdapter()
    response = {
        "status": "completed",
        "output": [{
            "type": "function_call", "call_id": "c1", "name": "read",
            "arguments": {"path": "a.py"},
        }],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    parsed = adapter.parse_responses_response(response)
    assert parsed["tool_calls"] == [{
        "id": "c1", "name": "read", "arguments": {"path": "a.py"},
    }]
    assert "_parse_failed_ids" not in parsed["usage"]


def test_parse_responses_response_invalid_arguments_marks_failed():
    adapter = DeepSeekAdapter()
    response = {
        "status": "completed",
        "output": [{
            "type": "function_call", "call_id": "c1", "name": "read",
            "arguments": '{"path":',
        }],
    }
    parsed = adapter.parse_responses_response(response)
    assert parsed["tool_calls"] == []
    assert parsed["usage"]["_parse_failed_ids"] == ["c1"]


def test_parse_responses_response_failed_raises_classified():
    from src.api.errors import InvalidRequestError

    adapter = DeepSeekAdapter()
    with pytest.raises(InvalidRequestError):
        adapter.parse_responses_response({
            "status": "failed",
            "error": {"code": "invalid_request_error", "message": "bad"},
        })


def test_parse_responses_response_incomplete_without_output_raises():
    from src.api.errors import ResponseIncompleteError

    adapter = DeepSeekAdapter()
    with pytest.raises(ResponseIncompleteError) as exc:
        adapter.parse_responses_response({
            "status": "incomplete",
            "incomplete_details": {"reason": "content_filter"},
            "output": [],
        })
    assert exc.value.reason == "content_filter"
    assert exc.value.retryable is False


def test_parse_responses_response_incomplete_with_output_keeps_reason():
    adapter = DeepSeekAdapter()
    parsed = adapter.parse_responses_response({
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "output": [{
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "半截"}],
        }],
    })
    assert parsed["content"] == "半截"
    assert parsed["usage"]["_incomplete_reason"] == "max_output_tokens"


def test_parse_responses_stream_added_full_args_not_duplicated():
    adapter = DeepSeekAdapter()
    state: dict = {}
    adapter.parse_responses_stream_chunk({"type": "response.created"}, state)
    adapter.parse_responses_stream_chunk({
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {
            "id": "fc_1", "type": "function_call", "call_id": "call_1",
            "name": "read", "arguments": '{"path":"a.py"}',
        },
    }, state)
    # 网关重复发送同一参数（完整参数再次以 delta 形式到达）→ 不得重复累加
    adapter.parse_responses_stream_chunk({
        "type": "response.function_call_arguments.delta",
        "output_index": 0, "item_id": "fc_1", "delta": '{"path":"a.py"}',
    }, state)
    assert state["tool_0"]["args"] == '{"path":"a.py"}'


async def _run_responses_events(events):
    from src.api.stream.context import StreamContext
    from src.api.stream.pipeline_async import AsyncStreamPipeline, _responses_parsed_to_chunk

    adapter = DeepSeekAdapter()
    state: dict = {}

    async def _stream():
        for event in events:
            parsed = adapter.parse_responses_stream_chunk(event, state)
            yield _responses_parsed_to_chunk(parsed)

    ctx = StreamContext("deepseek-v4-pro", None, "test", True)
    result = await AsyncStreamPipeline().process(ctx, _stream(), True)
    return ctx, result


@pytest.mark.asyncio
async def test_responses_stream_incomplete_discards_tool_calls():
    """截断（max_output_tokens）时不得执行半截工具调用，且不当作空响应重试。"""
    from src.api.stream.pipeline_async import is_empty_stream_result

    ctx, (_, content, _usage, tool_calls) = await _run_responses_events([
        {"type": "response.created"},
        {
            "type": "response.output_item.added", "output_index": 0,
            "item": {
                "id": "fc_1", "type": "function_call", "call_id": "call_1",
                "name": "read", "arguments": "",
            },
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0, "item_id": "fc_1", "delta": '{"path":"a.py"',
        },
        {
            "type": "response.incomplete",
            "response": {
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {"input_tokens": 1, "output_tokens": 2},
            },
        },
    ])
    assert tool_calls == []
    assert "响应被截断" in content
    assert ctx.stream_incomplete is True
    assert is_empty_stream_result(ctx) is False


def test_responses_stream_failed_discards_tool_calls():
    """失败后保留已生成正文，但不得返回可执行的不完整工具调用。"""
    from src.api.stream.context import StreamContext
    from src.api.stream.pipeline_async import AsyncStreamPipeline

    ctx = StreamContext("deepseek-v4-pro", None, "test", True)
    ctx.tool_calls_map[0] = {
        "id": "call_1", "name": "read", "arguments": "",
        "_args_parts": ['{"path":"a.py"'], "_stream_label": "call_1",
    }
    ctx.content_full = "部分回答"
    ctx.stream_failed = True
    ctx.stream_failure_message = "boom"

    _, content, usage, tool_calls = AsyncStreamPipeline()._build_result(ctx)
    assert tool_calls == []
    assert content == "部分回答 (响应失败)"
    assert "_parse_failed_ids" not in usage


@pytest.mark.asyncio
async def test_responses_stream_completed_final_output_fallback():
    """网关只发终态（无 delta）时必须回退最终 output，而不是空响应。"""
    ctx, (_, content, _usage, tool_calls) = await _run_responses_events([
        {"type": "response.created"},
        {
            "type": "response.completed",
            "response": {
                "output": [{
                    "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "完整回答"}],
                }],
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
        },
    ])
    assert content == "完整回答"
    assert tool_calls == []


@pytest.mark.asyncio
async def test_responses_stream_refusal_becomes_content():
    _, (_, content, _usage, _tool_calls) = await _run_responses_events([
        {"type": "response.created"},
        {"type": "response.refusal.delta", "delta": "I can't help with that."},
        {
            "type": "response.completed",
            "response": {"usage": {"input_tokens": 1, "output_tokens": 1}},
        },
    ])
    assert content == "I can't help with that."


def test_responses_stream_unresolved_tool_index_not_zero():
    """缺失 output_index / item_id 的 delta 不能并入 tool_0（会串流）。"""
    adapter = DeepSeekAdapter()
    state: dict = {}
    adapter.parse_responses_stream_chunk({"type": "response.created"}, state)
    out = adapter.parse_responses_stream_chunk({
        "type": "response.function_call_arguments.delta",
        "delta": '{"path":',
    }, state)
    assert out["tool_calls"][0]["index"] == -1
    assert "tool_0" not in state
    assert state["tool_-1"]["args"] == '{"path":'


@pytest.mark.asyncio
async def test_responses_stream_orphan_cleared_by_final_output():
    """delta 先于 added 时 -1 聚合残留必须被终态参数清除（避免重复执行）。"""
    _ctx, (_, _content, _usage, tool_calls) = await _run_responses_events([
        {"type": "response.created"},
        {
            "type": "response.function_call_arguments.delta",
            "delta": '{"path":"a.py"}',
        },
        {
            "type": "response.output_item.added", "output_index": 0,
            "item": {
                "id": "fc_1", "type": "function_call", "call_id": "call_1",
                "name": "read", "arguments": "",
            },
        },
        {
            "type": "response.completed",
            "response": {
                "output": [{
                    "type": "function_call", "call_id": "call_1",
                    "name": "read", "arguments": {"path": "a.py"},
                }],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        },
    ])
    assert len(tool_calls) == 1
    assert tool_calls[0]["id"] == "call_1"
    assert tool_calls[0]["arguments"] == {"path": "a.py"}


def test_responses_stream_error_classification():
    from src.api.errors import (
        AuthError, InvalidRequestError, RateLimitError, ServerError,
    )

    adapter = DeepSeekAdapter()
    cases = [
        ({"type": "too_many_requests", "message": "busy"}, RateLimitError),
        ({"type": "forbidden", "message": "no access"}, AuthError),
        ({"type": "user_error", "message": "bad"}, InvalidRequestError),
        ({"type": "server_error", "message": "oops"}, ServerError),
        ({"code": "content_filter", "message": "filtered"}, InvalidRequestError),
    ]
    for error, expected in cases:
        with pytest.raises(expected):
            adapter.parse_responses_stream_chunk({
                "type": "response.failed",
                "response": {"error": error},
            })


def test_responses_usage_cache_miss_clamped():
    usage = _extract_responses_usage({
        "input_tokens": 100,
        "output_tokens": 5,
        "prompt_cache_hit_tokens": 30,
        "prompt_cache_miss_tokens": 999,
    })
    assert usage["input_cache_miss"] == 100


def test_parse_responses_multi_message_items_separated():
    adapter = DeepSeekAdapter()
    parsed = adapter.parse_responses_response({
        "status": "completed",
        "output": [
            {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "分析"}],
            },
            {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "结论"}],
            },
        ],
    })
    assert parsed["content"] == "分析\n\n结论"


def test_validate_profile_rejects_responses_for_anthropic():
    profile = normalize_profile({
        "model": "claude-opus-5-5", "provider": "anthropic",
        "api_type": "responses",
    })
    assert "Responses API 不支持" in validate_profile(profile, [])

    ok = normalize_profile({
        "model": "deepseek-v4-pro", "provider": "deepseek",
        "api_type": "responses",
    })
    assert validate_profile(ok, []) == ""


@pytest.mark.asyncio
async def test_responses_sync_incomplete_adds_truncation_note(monkeypatch):
    """非流式截断必须提示且不返回工具调用（不能当完整回答）。"""
    from src.api import model_async as ma

    async def _fake_responses(**kwargs):
        return {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "半截"}],
            }],
            "usage": {"input_tokens": 3, "output_tokens": 2},
        }

    monkeypatch.setattr(ma, "_effective_api_type", lambda *a, **k: "responses")
    monkeypatch.setattr(ma, "get_adapter", lambda model: DeepSeekAdapter())
    monkeypatch.setattr(ma, "chat_completions_async_responses", _fake_responses)

    _reasoning, content, _usage, tool_calls = await ma._call_sync_async(
        [{"role": "user", "content": "hi"}], "m", None,
    )
    assert content == "半截 (响应被截断：达到 max_output_tokens 输出上限)"
    assert tool_calls == []
