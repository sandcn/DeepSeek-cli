"""Anthropic API 类型支持（/models 选择 Anthropic API + 请求/流式端到端）。

覆盖：

- 档案 ``api_type = "anthropic"`` 的规范化、候选列表、接口地址联动；
- ``chat_completions_async_anthropic`` 端点规范化（根地址 / ``.../messages``
  幂等）与动态 API 密钥请求头；
- ``stream_call_async`` 在 ``api_type == "anthropic"`` 时强制走 Anthropic
  Messages 协议（即使模型名是 deepseek-*），流式文本 / 工具调用 / usage 正常；
- 流终止事件（Anthropic ``message_stop``）识别，避免流挂起至空闲超时；
- 非流式 ``_call_sync_async`` 同样按 api_type 强制 Anthropic 协议。
"""

from __future__ import annotations

import pytest

import src.api.adapters.base as adapters_base
import src.api.client_async as client_async
import src.api.model_async as model_async
import src.api.stream.pipeline_async as pipeline_async
import src.config as config_pkg
import src.config.model_profiles as model_profiles
from src.api.adapters.anthropic import AnthropicAdapter
from src.api.errors import APIError
from src.api.stream.context import StreamContext
from src.api.stream.pipeline_async import (
    AsyncStreamPipeline,
    _normalize_stream_chunk,
)
from src.config.model_profiles import (
    API_TYPE_ANTHROPIC,
    API_TYPE_CHAT_COMPLETIONS,
    API_TYPE_RESPONSES,
    anthropic_messages_url,
    api_type_choices,
    base_url_for_api_type,
    default_anthropic_base_url,
    effective_base_url,
    normalize_api_type,
    normalize_profile,
    validate_profile,
)


# ── 配置层 ────────────────────────────────────────────────


def test_api_type_accepts_anthropic():
    assert normalize_api_type("anthropic") == API_TYPE_ANTHROPIC
    assert normalize_api_type("Anthropic") == API_TYPE_ANTHROPIC
    assert [v for v, _ in api_type_choices()] == [
        API_TYPE_CHAT_COMPLETIONS, API_TYPE_RESPONSES, API_TYPE_ANTHROPIC,
    ]


def test_validate_profile_accepts_anthropic_for_any_provider():
    for provider in ("anthropic", "deepseek", "custom"):
        profile = normalize_profile({
            "model": "m", "provider": provider, "api_type": API_TYPE_ANTHROPIC,
        })
        assert profile["api_type"] == API_TYPE_ANTHROPIC
        assert validate_profile(profile, []) == ""


def test_base_url_for_api_type_anthropic_roundtrip():
    chat = "https://api.deepseek.com/v1/chat/completions"
    resp = "https://api.deepseek.com/v1/responses"
    anthropic = "https://api.deepseek.com/anthropic"

    # 厂商专属 Anthropic 兼容 base（DeepSeek 官方文档）
    assert base_url_for_api_type(chat, API_TYPE_ANTHROPIC, provider="deepseek") == anthropic
    assert base_url_for_api_type(resp, API_TYPE_ANTHROPIC, provider="deepseek") == anthropic
    assert base_url_for_api_type(anthropic, API_TYPE_ANTHROPIC, provider="deepseek") == anthropic
    # 切回 chat completions / responses 可逆
    assert base_url_for_api_type(anthropic, API_TYPE_CHAT_COMPLETIONS, provider="deepseek") == chat
    assert base_url_for_api_type(anthropic, API_TYPE_RESPONSES, provider="deepseek") == resp
    # Anthropic 官方 provider：base 保持 /v1
    assert base_url_for_api_type("https://api.anthropic.com/v1", API_TYPE_ANTHROPIC, provider="anthropic") == \
        "https://api.anthropic.com/v1"
    # 未传 provider 的自定义地址：按端点后缀转换
    assert base_url_for_api_type(chat, API_TYPE_ANTHROPIC) == "https://api.deepseek.com/v1/messages"
    assert base_url_for_api_type("", API_TYPE_ANTHROPIC) == ""


def test_anthropic_base_url_per_provider():
    """其他厂商也使用各自的 Anthropic 兼容 base（官方文档给出的 base_url）。"""
    assert default_anthropic_base_url("deepseek") == "https://api.deepseek.com/anthropic"
    assert default_anthropic_base_url("anthropic") == "https://api.anthropic.com/v1"
    assert default_anthropic_base_url("glm") == "https://open.bigmodel.cn/api/anthropic"
    assert default_anthropic_base_url("mimo") == "https://token-plan-cn.xiaomimimo.com/anthropic"
    assert default_anthropic_base_url("custom") == ""
    assert default_anthropic_base_url("") == ""

    assert base_url_for_api_type(
        "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        API_TYPE_ANTHROPIC, provider="glm",
    ) == "https://open.bigmodel.cn/api/anthropic"
    assert base_url_for_api_type(
        "https://token-plan-cn.xiaomimimo.com/v1/chat/completions",
        API_TYPE_ANTHROPIC, provider="mimo",
    ) == "https://token-plan-cn.xiaomimimo.com/anthropic"
    # 旧版按后缀机械生成的 .../v1/messages 收敛回厂商 Anthropic base
    assert base_url_for_api_type(
        "https://api.deepseek.com/v1/messages",
        API_TYPE_ANTHROPIC, provider="deepseek",
    ) == "https://api.deepseek.com/anthropic"
    assert base_url_for_api_type(
        "https://open.bigmodel.cn/api/paas/v4/messages",
        API_TYPE_ANTHROPIC, provider="glm",
    ) == "https://open.bigmodel.cn/api/anthropic"
    # Anthropic 官方 provider 的完整端点保持幂等
    assert base_url_for_api_type(
        "https://api.anthropic.com/v1/messages",
        API_TYPE_ANTHROPIC, provider="anthropic",
    ) == "https://api.anthropic.com/v1/messages"


def test_anthropic_messages_url_endpoints():
    assert anthropic_messages_url("https://api.deepseek.com/anthropic") == \
        "https://api.deepseek.com/anthropic/v1/messages"
    assert anthropic_messages_url("https://open.bigmodel.cn/api/anthropic") == \
        "https://open.bigmodel.cn/api/anthropic/v1/messages"
    assert anthropic_messages_url("https://token-plan-cn.xiaomimimo.com/anthropic") == \
        "https://token-plan-cn.xiaomimimo.com/anthropic/v1/messages"
    assert anthropic_messages_url("https://api.anthropic.com/v1") == \
        "https://api.anthropic.com/v1/messages"
    # 已是完整端点 / v1 base：幂等
    assert anthropic_messages_url("https://api.anthropic.com/v1/messages") == \
        "https://api.anthropic.com/v1/messages"
    assert anthropic_messages_url("") == ""


def test_legacy_anthropic_profile_resolves_to_anthropic_api(monkeypatch):
    """provider=anthropic 的旧档案（无 api_type）按 Anthropic API 处理。"""
    from src.config.model_profiles import profile_api_type

    legacy = {"provider": "anthropic", "api_type": "", "base_url": "https://api.anthropic.com/v1"}
    assert profile_api_type(legacy) == API_TYPE_ANTHROPIC
    assert effective_base_url(legacy) == "https://api.anthropic.com/v1"
    # 非 anthropic provider 的 completions 档案不受影响
    assert profile_api_type({"provider": "deepseek", "api_type": "completions"}) == \
        API_TYPE_CHAT_COMPLETIONS


def test_effective_base_url_derives_by_api_type():
    assert effective_base_url({
        "provider": "anthropic", "api_type": "anthropic", "base_url": "",
    }) == "https://api.anthropic.com/v1"
    assert effective_base_url({
        "provider": "deepseek",
        "api_type": "anthropic",
        "base_url": "https://api.deepseek.com/v1/chat/completions",
    }) == "https://api.deepseek.com/anthropic"
    assert effective_base_url({
        "provider": "deepseek", "api_type": "anthropic", "base_url": "",
    }) == "https://api.deepseek.com/anthropic"
    assert effective_base_url({
        "provider": "glm",
        "api_type": "anthropic",
        "base_url": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
    }) == "https://open.bigmodel.cn/api/anthropic"


# ── 流式解析 / 管线 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_anthropic_stream_events_reach_pipeline():
    """Anthropic SSE（思考 + 正文 + 工具调用 + usage）经归一化产出完整结果。"""
    adapter = AnthropicAdapter()
    state: dict = {}
    events = [
        {
            "type": "message_start",
            "message": {"usage": {
                "input_tokens": 10, "cache_read_input_tokens": 2,
            }},
        },
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "thinking"}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "thinking_delta", "thinking": "先想"}},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "text"}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "text_delta", "text": "你好"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2,
         "content_block": {
             "type": "tool_use", "id": "toolu_1", "name": "read", "input": {},
         }},
        {"type": "content_block_delta", "index": 2,
         "delta": {"type": "input_json_delta",
                   "partial_json": '{"path": "a.py"}'}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]

    async def _stream():
        for event in events:
            parsed = adapter.parse_stream_chunk(event, state)
            yield _normalize_stream_chunk(parsed)

    ctx = StreamContext("deepseek-v4-pro", None, "test", True)
    reasoning, content, usage, tool_calls = await AsyncStreamPipeline().process(
        ctx, _stream(), True,
    )

    assert reasoning == "先想"
    assert content == "你好"
    assert tool_calls == [{
        "id": "toolu_1", "name": "read", "arguments": {"path": "a.py"},
    }]
    assert usage["input"] == 12 and usage["output"] == 5
    assert usage["input_cache_hit"] == 2 and usage["input_cache_miss"] == 10


def test_anthropic_tool_call_start_empty_input_not_duplicated():
    """官方 start 事件 input={} 占位不得提前输出空工具调用（否则参数拼接损坏）。"""
    adapter = AnthropicAdapter()
    state: dict = {}
    out = adapter.parse_stream_chunk({
        "type": "content_block_start", "index": 0,
        "content_block": {
            "type": "tool_use", "id": "toolu_1", "name": "read", "input": {},
        },
    }, state)
    assert out["tool_calls"] == []

    adapter.parse_stream_chunk({
        "type": "content_block_delta", "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": '{"path": "a.py"}'},
    }, state)
    out = adapter.parse_stream_chunk(
        {"type": "content_block_stop", "index": 0}, state,
    )
    assert out["tool_calls"] == [{
        "index": 0, "id": "toolu_1", "name": "read",
        "arguments": {"path": "a.py"},
    }]


def test_anthropic_no_arg_tool_call_emits_empty_arguments():
    adapter = AnthropicAdapter()
    state: dict = {}
    adapter.parse_stream_chunk({
        "type": "content_block_start", "index": 0,
        "content_block": {
            "type": "tool_use", "id": "toolu_1", "name": "ls", "input": {},
        },
    }, state)
    out = adapter.parse_stream_chunk(
        {"type": "content_block_stop", "index": 0}, state,
    )
    assert out["tool_calls"] == [{
        "index": 0, "id": "toolu_1", "name": "ls", "arguments": {},
    }]


def test_stream_terminal_events():
    assert client_async.is_stream_terminal_event({"type": "message_stop"}) is True
    assert client_async.is_stream_terminal_event({"type": "response.completed"}) is True
    assert client_async.is_stream_terminal_event(
        {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    ) is True
    assert client_async.is_stream_terminal_event(
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x"}}
    ) is False


# ── 客户端请求 ────────────────────────────────────────────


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
async def test_anthropic_client_url_and_headers(monkeypatch):
    dummy = _DummyClient({"content": [{"type": "text", "text": "ok"}]})

    async def _get_client():
        return dummy

    monkeypatch.setattr(client_async, "get_async_client", _get_client)
    monkeypatch.setattr(config_pkg, "API_KEY", "sk-ant-test", raising=False)

    for base in ("https://api.anthropic.com/v1",
                 "https://api.anthropic.com/v1/messages",
                 "https://api.deepseek.com/anthropic",
                 "https://open.bigmodel.cn/api/anthropic",
                 "https://token-plan-cn.xiaomimimo.com/anthropic"):
        await client_async.chat_completions_async_anthropic(
            model="claude-opus-5-5",
            messages=[{"role": "user", "content": "hi"}],
            base_url=base,
            stream=False,
        )

    assert dummy.calls[0]["url"] == "https://api.anthropic.com/v1/messages"
    assert dummy.calls[1]["url"] == "https://api.anthropic.com/v1/messages"
    assert dummy.calls[2]["url"] == "https://api.deepseek.com/anthropic/v1/messages"
    assert dummy.calls[3]["url"] == "https://open.bigmodel.cn/api/anthropic/v1/messages"
    assert dummy.calls[4]["url"] == "https://token-plan-cn.xiaomimimo.com/anthropic/v1/messages"
    headers = dummy.calls[0]["headers"]
    assert headers["x-api-key"] == "sk-ant-test"
    assert headers["api-key"] == "sk-ant-test"
    assert headers["anthropic-version"] == "2023-06-01"


@pytest.mark.asyncio
async def test_anthropic_client_missing_base_url_raises(monkeypatch):
    monkeypatch.setattr(config_pkg, "BASE_URL", "", raising=False)
    with pytest.raises(APIError) as exc_info:
        await client_async.chat_completions_async_anthropic(
            model="claude-opus-5-5",
            messages=[{"role": "user", "content": "hi"}],
            stream=False,
        )
    assert exc_info.value.status_code == 400


# ── 请求路由（按 api_type 强制 Anthropic） ─────────────────


@pytest.mark.asyncio
async def test_stream_call_async_forces_anthropic_by_api_type(monkeypatch):
    monkeypatch.setattr(adapters_base, "effective_api_type", lambda *a, **k: "anthropic")
    monkeypatch.setattr(model_profiles, "request_temperature", lambda *a, **k: None)

    captured: dict = {}

    async def _fake_anthropic(**kwargs):
        captured.update(kwargs)

        async def _gen():
            yield {"type": "message_start",
                   "message": {"usage": {"input_tokens": 1}}}
            yield {"type": "content_block_start", "index": 0,
                   "content_block": {"type": "text"}}
            yield {"type": "content_block_delta", "index": 0,
                   "delta": {"type": "text_delta", "text": "Hi"}}
            yield {"type": "message_delta", "usage": {"output_tokens": 1}}
            yield {"type": "message_stop"}

        return _gen()

    async def _unexpected_openai(**kwargs):
        raise AssertionError("api_type=anthropic 不得走 OpenAI 兼容端点")

    monkeypatch.setattr(
        pipeline_async, "chat_completions_async_anthropic", _fake_anthropic,
    )
    monkeypatch.setattr(
        pipeline_async, "chat_completions_async", _unexpected_openai,
    )

    reasoning, content, usage, tool_calls = await pipeline_async.stream_call_async(
        messages=[{"role": "user", "content": "hi"}],
        model="deepseek-v4-pro",
        is_reasoner=False,
        silent=True,
        label="test",
    )

    assert content == "Hi"
    assert reasoning == ""
    assert tool_calls == []
    assert usage["input"] == 1 and usage["output"] == 1
    # 请求体是 Anthropic 消息格式；base_url 交给客户端按当前档案动态读取
    assert captured["model"] == "deepseek-v4-pro"
    assert captured["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    ]
    assert "base_url" not in captured


@pytest.mark.asyncio
async def test_stream_call_async_anthropic_streams_tool_call(monkeypatch):
    """完整 stream_call_async 路径：Anthropic 工具调用 SSE → 可执行 tool_calls。"""
    monkeypatch.setattr(adapters_base, "effective_api_type", lambda *a, **k: "anthropic")
    monkeypatch.setattr(model_profiles, "request_temperature", lambda *a, **k: None)

    async def _fake_anthropic(**kwargs):
        async def _gen():
            yield {"type": "message_start",
                   "message": {"usage": {"input_tokens": 3}}}
            yield {"type": "content_block_start", "index": 0,
                   "content_block": {"type": "tool_use", "id": "toolu_9",
                                     "name": "read", "input": {}}}
            yield {"type": "content_block_delta", "index": 0,
                   "delta": {"type": "input_json_delta",
                             "partial_json": '{"path": "b.py"}'}}
            yield {"type": "content_block_stop", "index": 0}
            yield {"type": "message_delta", "usage": {"output_tokens": 2}}
            yield {"type": "message_stop"}

        return _gen()

    monkeypatch.setattr(
        pipeline_async, "chat_completions_async_anthropic", _fake_anthropic,
    )
    monkeypatch.setattr(
        pipeline_async, "chat_completions_async",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("不得走 OpenAI")),
    )

    _reasoning, content, _usage, tool_calls = await pipeline_async.stream_call_async(
        messages=[{"role": "user", "content": "read b.py"}],
        model="claude-opus-5-5",
        is_reasoner=False,
        silent=True,
        label="test",
    )

    assert content == ""
    assert tool_calls == [{
        "id": "toolu_9", "name": "read", "arguments": {"path": "b.py"},
    }]


@pytest.mark.asyncio
async def test_sync_call_forces_anthropic_by_api_type(monkeypatch):
    monkeypatch.setattr(model_async, "_effective_api_type", lambda *a, **k: "anthropic")
    monkeypatch.setattr(model_profiles, "request_temperature", lambda *a, **k: None)

    def _fail_get_adapter(model):
        raise AssertionError("api_type=anthropic 不应按模型名路由适配器")

    captured: dict = {}

    async def _fake_anthropic(**kwargs):
        captured.update(kwargs)
        return {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 2, "output_tokens": 1},
        }

    monkeypatch.setattr(model_async, "get_adapter", _fail_get_adapter)
    monkeypatch.setattr(
        model_async, "chat_completions_async_anthropic", _fake_anthropic,
    )

    reasoning, content, usage, tool_calls = await model_async._call_sync_async(
        [{"role": "user", "content": "hi"}], "m", None,
    )

    assert content == "ok"
    assert reasoning == ""
    assert tool_calls == []
    assert captured["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    ]
    assert "base_url" not in captured
