"""LLM API 调用链路修复回归测试（离线，不发起真实网络请求）。

覆盖：
- 每事件循环独立 AsyncClient 锁（并发安全，不再共用跨循环 asyncio.Lock）；
- 流式 finish_reason 后继续 drain 捕获 usage 尾块（不再丢弃 usage）；
- 200 非 SSE 响应体抛不可重试错误（不再当作空响应无限重试）；
- 缓存 usage 的真实 0 命中 / 缺失拆分；
- Anthropic：默认 max_tokens 不限制、cache_creation 计入、stop_reason 截断、
  非法工具参数原样交给解析失败重试、空 text block 省略；
- 重试耗尽抛异常而非把错误文本当模型正文返回；
- 摘要 max_tokens=0（不限制）透传；
- 温度按模型 provider 判定（Anthropic 不再被 DeepSeek 思考开关吞掉）；
- 非推理模型（gpt-4o）Responses 请求不发送 reasoning；
- 流式 finish_reason=length 标记截断并丢弃工具调用。
"""

from __future__ import annotations

import asyncio
import threading

import pytest

import src.api.client_async as client_async
import src.config.model_profiles as model_profiles
from src.api._retry import retry_api_call_async
from src.api.adapters.anthropic import AnthropicAdapter
from src.api.adapters.base import _extract_cache_usage
from src.api.adapters.deepseek import DeepSeekAdapter
from src.api.adapters.openai_compat import OpenAICompatAdapter
from src.api.errors import APIError, EmptyResponseError, ServerError
from src.api.stream.context import StreamContext
from src.api.stream.pipeline_async import AsyncStreamPipeline
from src.core.compaction.summarizer import _invoke_summarize


class _FakeResponse:
    def __init__(self, chunks, *, status_code=200, headers=None, text=""):
        self._chunks = list(chunks)
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text

    async def aread(self):
        return b""

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        return None


class _FakeStreamContext:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc):
        return False


class _FakeStreamClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def stream(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        response = self._responses.pop(0)
        return _FakeStreamContext(response)


def _sse(payload):
    return f"data: {payload}\n".encode("utf-8")


def test_per_loop_client_locks_are_distinct():
    """两个并发事件循环各自持有独立 asyncio.Lock（不共用跨循环单锁）。"""
    barrier = threading.Barrier(2)
    lock_ids = {}

    def _worker(name):
        async def _probe():
            await client_async.get_async_client()
            state = client_async._get_client_state(asyncio.get_running_loop())
            lock_ids[name] = id(state.lock)
            barrier.wait(timeout=5)
            await client_async.close_async_clients()

        asyncio.run(_probe())

    threads = [
        threading.Thread(target=_worker, args=(name,)) for name in ("a", "b")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert len(set(lock_ids.values())) == 2


@pytest.mark.asyncio
async def test_stream_drains_usage_after_finish_reason(monkeypatch):
    chunks = [
        _sse('{"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}'),
        _sse('{"choices":[{"delta":{},"finish_reason":"stop"}]}'),
        _sse('{"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}'),
        b"data: [DONE]\n",
    ]
    fake = _FakeStreamClient([_FakeResponse(chunks)])

    async def _get_client():
        return fake

    monkeypatch.setattr(client_async, "get_async_client", _get_client)
    payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    received = [
        chunk
        async for chunk in client_async._stream_iter_async(
            "https://example.test/chat/completions", {}, payload, "m",
            copy_messages=False,
        )
    ]
    assert any(isinstance(c.get("usage"), dict) and c["usage"].get("prompt_tokens") == 10
               for c in received)


@pytest.mark.asyncio
async def test_non_sse_body_raises_non_retryable(monkeypatch):
    fake = _FakeStreamClient([_FakeResponse([b"<html>bad gateway</html>"])])

    async def _get_client():
        return fake

    monkeypatch.setattr(client_async, "get_async_client", _get_client)
    payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(APIError) as exc_info:
        async for _ in client_async._stream_iter_async(
            "https://example.test/chat/completions", {}, payload, "m",
            copy_messages=False,
        ):
            pass
    assert exc_info.value.status_code == 501
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_stream_options_400_falls_back_without_stream_options(monkeypatch):
    resp_400 = _FakeResponse([], status_code=400,
                             text='{"error":{"message":"unknown field stream_options"}}')
    ok_chunks = [
        _sse('{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}'),
        b"data: [DONE]\n",
    ]
    fake = _FakeStreamClient([resp_400, _FakeResponse(ok_chunks)])

    async def _get_client():
        return fake

    monkeypatch.setattr(client_async, "get_async_client", _get_client)
    payload = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "stream_options": {"include_usage": True},
    }
    received = [
        chunk
        async for chunk in client_async._stream_iter_async(
            "https://example.test/chat/completions", {}, payload, "m",
            copy_messages=False,
        )
    ]
    assert any(c.get("choices") for c in received)
    assert "stream_options" not in fake.calls[-1]["json"]


def test_extract_cache_usage_zero_hit_is_not_missing():
    assert _extract_cache_usage({
        "prompt_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 0},
    }) == (0, 100)
    assert _extract_cache_usage({
        "prompt_tokens": 100,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 0,
    }) == (0, 100)
    assert _extract_cache_usage({"prompt_tokens": 100}) == (0, 0)


def test_anthropic_stream_incomplete_cache_and_invalid_tool_args():
    adapter = AnthropicAdapter()
    state: dict = {}
    adapter.parse_stream_chunk({
        "type": "message_start",
        "message": {"usage": {
            "input_tokens": 10,
            "cache_read_input_tokens": 2,
            "cache_creation_input_tokens": 3,
        }},
    }, state)
    out = adapter.parse_stream_chunk({
        "type": "message_delta",
        "delta": {"stop_reason": "max_tokens"},
        "usage": {"output_tokens": 5},
    }, state)
    assert out["stream_status"] == "incomplete"
    assert out["incomplete_reason"] == "max_output_tokens"
    assert out["usage"]["input"] == 15
    assert out["usage"]["input_cache_hit"] == 2
    assert out["usage"]["input_cache_miss"] == 13

    adapter.parse_stream_chunk({
        "type": "content_block_start", "index": 0,
        "content_block": {
            "type": "tool_use", "id": "t1", "name": "read", "input": {},
        },
    }, state)
    adapter.parse_stream_chunk({
        "type": "content_block_delta", "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": '{"path": "a'},
    }, state)
    out = adapter.parse_stream_chunk(
        {"type": "content_block_stop", "index": 0}, state,
    )
    # 非法 JSON 原样保留为参数串（由下游解析失败重试处理），不包装成 dict
    assert out["tool_calls"][0]["arguments"] == '{"path": "a'


def test_anthropic_non_stream_reasoning_cache_and_stop_reason():
    adapter = AnthropicAdapter()
    parsed = adapter.parse_response({
        "content": [
            {"type": "thinking", "thinking": "想一想"},
            {"type": "tool_use", "id": "t1", "name": "read", "input": {}},
        ],
        "usage": {
            "input_tokens": 5,
            "cache_read_input_tokens": 2,
            "cache_creation_input_tokens": 3,
            "output_tokens": 4,
        },
        "stop_reason": "max_tokens",
    })
    assert parsed["reasoning_content"] == "想一想"
    assert parsed["usage"]["input"] == 10
    assert parsed["usage"]["input_cache_hit"] == 2
    assert parsed["usage"]["input_cache_miss"] == 8
    assert parsed["usage"]["_incomplete_reason"] == "max_output_tokens"


def test_anthropic_tool_call_assistant_omits_empty_text_block():
    adapter = AnthropicAdapter()
    _system, messages = adapter._convert_messages([
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "t1",
                "function": {"name": "read", "arguments": "{}"},
            }],
        },
        {"role": "tool", "tool_call_id": "t1", "content": "ok"},
    ])
    assistant = next(m for m in messages if m["role"] == "assistant")
    assert assistant["content"] == [{
        "type": "tool_use", "id": "t1", "name": "read", "input": {},
    }]


@pytest.mark.asyncio
async def test_retry_exhaustion_raises_instead_of_returning_error_text():
    async def _fail(*_args, **_kwargs):
        raise ServerError(503, "down")

    with pytest.raises(ServerError):
        await retry_api_call_async(
            _fail, silent=True, override_max_retries=1,
        )


@pytest.mark.asyncio
async def test_empty_response_exhaustion_raises():
    async def _empty(*_args, **_kwargs):
        raise EmptyResponseError()

    with pytest.raises(EmptyResponseError):
        await retry_api_call_async(
            _empty, silent=True, override_max_retries=1, empty_response_retries=1,
        )


def test_summarize_forwards_zero_max_tokens():
    seen = {}

    def summarize_fn(messages, model=None, max_tokens=None):
        seen["max_tokens"] = max_tokens
        return "", "summary", {}, []

    _invoke_summarize(summarize_fn, [], "m", 0)
    assert seen["max_tokens"] == 0


def test_temperature_only_suppressed_for_deepseek(monkeypatch):
    monkeypatch.setattr(model_profiles, "thinking_enabled", lambda *a, **k: True)
    assert model_profiles.request_temperature(model="deepseek-v4-pro") is None
    assert model_profiles.request_temperature(model="claude-opus-5-5") is not None


def test_responses_reasoning_only_for_reasoning_models(monkeypatch):
    monkeypatch.setattr(model_profiles, "request_temperature", lambda *a, **k: None)
    monkeypatch.setattr(model_profiles, "thinking_enabled", lambda *a, **k: True)
    monkeypatch.setattr(
        model_profiles, "effective_reasoning_effort", lambda *a, **k: "max",
    )
    messages = [{"role": "user", "content": "hi"}]
    openai = OpenAICompatAdapter()
    assert "reasoning" not in openai.build_responses_request_kwargs(messages, "gpt-4o")
    assert "reasoning" in openai.build_responses_request_kwargs(messages, "o3-mini")
    deepseek = DeepSeekAdapter()
    kwargs = deepseek.build_responses_request_kwargs(messages, "deepseek-v4-pro")
    assert kwargs["reasoning"] == {"effort": "max"}


@pytest.mark.asyncio
async def test_stream_soft_stop_does_not_hang_when_server_keeps_connection(monkeypatch):
    monkeypatch.setattr(client_async, "_STREAM_TERMINAL_DRAIN_TIMEOUT", 0.05)

    class _HangingResponse:
        status_code = 200
        headers = {}
        text = ""

        async def aread(self):
            return b""

        async def aclose(self):
            return None

        async def aiter_bytes(self):
            yield _sse('{"choices":[{"delta":{},"finish_reason":"stop"}]}')
            await asyncio.sleep(10)
            yield b"data: [DONE]\n"

    class _Client:
        def stream(self, method, url, **kwargs):
            return _FakeStreamContext(_HangingResponse())

    async def _get_client():
        return _Client()

    monkeypatch.setattr(client_async, "get_async_client", _get_client)
    payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    chunks = [
        chunk
        async for chunk in client_async._stream_iter_async(
            "https://example.test/chat/completions", {}, payload, "m",
            copy_messages=False,
        )
    ]
    assert any(c.get("choices") for c in chunks)


def test_model_profile_resolution_for_base_url_and_key(monkeypatch):
    profile = {
        "provider": "anthropic",
        "api_type": "anthropic",
        "model": "claude-from-profile",
        "api_key": "sk-profile-key",
        "base_url": "https://api.anthropic.com/v1",
        "name": "",
        "temperature": "",
        "reasoning_effort": "",
        "multimodal": "false",
    }
    monkeypatch.setattr(
        model_profiles, "model_profile_for_model",
        lambda model, rc=None: profile if model == "claude-from-profile" else None,
    )
    assert client_async._base_url_for_model("claude-from-profile") == \
        "https://api.anthropic.com/v1"
    assert client_async._current_api_key("claude-from-profile") == "sk-profile-key"


def test_web_search_uses_deepseek_profile_key(monkeypatch):
    from src.tools import search_providers

    monkeypatch.setattr(
        model_profiles, "active_profile",
        lambda rc=None: {"provider": "anthropic", "api_key": "sk-ant-active"},
    )
    monkeypatch.setattr(
        model_profiles, "load_profiles",
        lambda rc=None: [
            {"provider": "anthropic", "api_key": "sk-ant-other"},
            {"provider": "deepseek", "api_key": "sk-deep"},
        ],
    )
    monkeypatch.setattr(
        model_profiles, "resolve_provider",
        lambda prof, current="": str((prof or {}).get("provider") or current),
    )
    assert search_providers._resolve_api_key() == "sk-deep"


@pytest.mark.asyncio
async def test_stream_length_finish_reason_marks_incomplete_and_drops_tool_calls():
    ctx = StreamContext("m", None, "main", True)

    async def _gen():
        yield {"choices": [{
            "delta": {
                "content": "半截",
                "tool_calls": [{
                    "index": 0, "id": "t1",
                    "function": {"name": "read", "arguments": '{"path":'},
                }],
            },
            "finish_reason": None,
        }]}
        yield {"choices": [{"delta": {}, "finish_reason": "length"}]}

    _reasoning, content, _usage, tool_calls = await AsyncStreamPipeline().process(
        ctx, _gen(), True,
    )
    assert "响应被截断" in content
    assert tool_calls == []
