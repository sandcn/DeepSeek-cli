"""Async HTTP 客户端 — 基于 httpx.AsyncClient。

特性：
- 每事件循环独立连接池与独立 asyncio.Lock（可跨线程并发，不共享跨循环锁）
- SSE 流式解析（async generator，finish_reason 后短暂 drain 以捕获 usage）
- 连接错误自动恢复（重置客户端后重试）
"""

from __future__ import annotations

import json
import copy
import asyncio
import logging
import threading
import weakref
from typing import AsyncIterator, Any, Optional

import httpx

from ..config import (
    HTTP_CONNECT_TIMEOUT, HTTP_READ_TIMEOUT, HTTP_WRITE_TIMEOUT,
    HTTP_MAX_CONNECTIONS, HTTP_MAX_CONNECTIONS_PER_HOST, HTTP_KEEP_ALIVE_TIMEOUT,
    HTTP_ENABLE_POOL, HTTP_ENABLE_HTTP2,
)
from .errors import (  # noqa: F401  （re-export 保持既有导入路径兼容）
    APIError, InvalidRequestError, RateLimitError, ServerError,
    classify_http_error, classify_stream_error, parse_retry_after,
)
from .errors import CONNECTION_ERRORS as _CONNECTION_ERRORS

_logger = logging.getLogger(__name__)

# 快速 JSON 解析器
try:
    import orjson
    _json_loads = orjson.loads
    _JSON_DECODE_ERRORS = (json.JSONDecodeError, orjson.JSONDecodeError, ValueError)
except ImportError:
    _json_loads = json.loads
    _JSON_DECODE_ERRORS = (json.JSONDecodeError, ValueError)


# HTTP/2 可用性缓存（模块级单次检查）
_HTTP2_AVAILABLE: bool | None = None


def _is_http2_available() -> bool:
    """检查 HTTP/2 是否可用（h2 包已安装）。结果模块级缓存，仅首次检查。"""
    global _HTTP2_AVAILABLE
    if _HTTP2_AVAILABLE is not None:
        return _HTTP2_AVAILABLE
    try:
        import importlib.util

        _HTTP2_AVAILABLE = importlib.util.find_spec("h2") is not None
        if not _HTTP2_AVAILABLE:
            _logger.warning("h2 包未安装，HTTP/2 不可用，回退 HTTP/1.1")
    except Exception:  # pragma: no cover - 探测失败按不可用处理
        _HTTP2_AVAILABLE = False
    return _HTTP2_AVAILABLE


def _create_async_client() -> httpx.AsyncClient:
    """创建并返回配置好的 httpx.AsyncClient 实例。"""
    timeout = httpx.Timeout(
        connect=HTTP_CONNECT_TIMEOUT,
        read=HTTP_READ_TIMEOUT,
        write=HTTP_WRITE_TIMEOUT,
        pool=HTTP_KEEP_ALIVE_TIMEOUT,
    )
    http2_enabled = HTTP_ENABLE_HTTP2 and _is_http2_available()

    limits = httpx.Limits(
        max_connections=HTTP_MAX_CONNECTIONS,
        max_keepalive_connections=HTTP_MAX_CONNECTIONS_PER_HOST,
    ) if HTTP_ENABLE_POOL else None

    # follow_redirects=True：http→https / 补斜杠等 3xx 重定向不再被当作永久
    # API 错误（此前默认 False，遇到 301/307 直接 classify 成不可重试错误）。
    return httpx.AsyncClient(
        timeout=timeout, limits=limits, http2=http2_enabled, follow_redirects=True,
    )


#: 流式请求的 HTTP 读取超时（秒）。推理模型在思考阶段可能长时间无可见输出，
#: 用与普通请求相同的 120s 读超时会导致「深度思考中途被掐断」；流空闲由
#: pipeline 的 ``_STREAM_IDLE_TIMEOUT``（同为 300s）兜底并可被中断轮询唤醒。
_STREAM_HTTP_READ_TIMEOUT = 300.0


def _stream_timeout() -> httpx.Timeout:
    """流式请求使用的超时配置（读取阶段放宽至 300s）。"""
    try:
        read_timeout = max(float(HTTP_READ_TIMEOUT or 0), _STREAM_HTTP_READ_TIMEOUT)
    except (TypeError, ValueError):
        read_timeout = _STREAM_HTTP_READ_TIMEOUT
    return httpx.Timeout(
        connect=HTTP_CONNECT_TIMEOUT,
        read=read_timeout,
        write=HTTP_WRITE_TIMEOUT,
        pool=HTTP_KEEP_ALIVE_TIMEOUT,
    )


# ── 每事件循环独立 AsyncClient 池 ──────────────────────────
# 不同事件循环（Agent 主循环 / 共享桥接循环 / asyncio.run() 临时循环）
# 各自持有独立的 httpx.AsyncClient **与 asyncio.Lock**，避免跨循环共享
# 导致 asyncio 原语 "bound to a different event loop" 错误。
#   - 跨线程访问 WeakKeyDictionary 由 threading.Lock（_client_states_guard）
#     保护（仅短临界区，不阻塞事件循环）；
#   - 每个事件循环内部用**该循环创建**的 asyncio.Lock 串行化客户端创建/重置
#     （Python 3.9 下 asyncio.Lock 绑定创建时的事件循环，竞争时会 throw
#     "got Future attached to a different loop"——模块级单锁无法跨循环复用）。
# ★ 原先模块级单个 _clients_lock 在「主循环 + 桥接循环」同时请求时必现该错误。
class _LoopClientState:
    """单事件循环持有的客户端与锁。"""

    __slots__ = ("client", "lock")

    def __init__(self) -> None:
        self.client: Optional[httpx.AsyncClient] = None
        self.lock = asyncio.Lock()


_client_states: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_client_states_guard = threading.Lock()


def _get_client_state(loop) -> _LoopClientState:
    """获取/创建某事件循环的状态（同步短临界区，可在任意线程调用）。"""
    with _client_states_guard:
        state = _client_states.get(loop)
        if state is None:
            state = _LoopClientState()
            _client_states[loop] = state
        return state


async def get_async_client() -> httpx.AsyncClient:
    """按当前事件循环获取或创建 AsyncClient。

    每一事件循环持有独立的 httpx.AsyncClient 与独立 asyncio.Lock，避免跨
    循环共享导致 asyncio 原语 "bound to a different event loop" 错误。
    """
    loop = asyncio.get_running_loop()
    state = _get_client_state(loop)
    async with state.lock:
        client = state.client
        if client is None or client.is_closed:
            client = _create_async_client()
            state.client = client
        return client


async def _close_state_client(state: _LoopClientState) -> None:
    """关闭并清空某状态持有的客户端（幂等）。"""
    async with state.lock:
        client = state.client
        state.client = None
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            _logger.debug("关闭 AsyncClient 异常（事件循环可能已关闭）", exc_info=True)


async def reset_async_client() -> None:
    """关闭并重建当前事件循环的 AsyncClient。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    with _client_states_guard:
        state = _client_states.get(loop)
    if state is None:
        return
    await _close_state_client(state)


async def close_async_clients() -> None:
    """关闭当前事件循环的 AsyncClient（应用退出路径调用）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    with _client_states_guard:
        state = _client_states.get(loop)
    if state is None:
        return
    await _close_state_client(state)


async def close_client_for_loop(loop) -> None:
    """关闭指定事件循环持有的 AsyncClient（供桥接循环关闭时调度）。"""
    with _client_states_guard:
        state = _client_states.get(loop)
    if state is None:
        return
    await _close_state_client(state)


# ── 请求头 ──────────────────────────────────────────────────

_api_key_warned = False
_api_key_warned_lock = threading.Lock()


def _current_api_key(model: str | None = None) -> str:
    """API 密钥：优先按 ``model`` 定位模型档案，否则当前生效档案。

    每次读取（不缓存），切换模型档案后立即生效。按 model 解析档案可避免
    「请求模型名来自档案 A、连接参数却来自当前激活档案 B」的跨厂商错配
    （SubAgent 低优先级模型 / ``--load`` 恢复会话 / ClawBot ``/model``）。
    """
    if model:
        try:
            from ..config.model_profiles import model_profile_for_model

            profile = model_profile_for_model(model)
            if profile is not None:
                return str(profile.get("api_key") or "").strip()
        except Exception:
            _logger.debug("按模型解析 API 密钥失败，回退当前档案", exc_info=True)
    from .. import config as _cfg
    return str(_cfg.API_KEY or "")


def _base_url_for_model(model: str | None = None) -> str:
    """接口地址：优先按 ``model`` 定位模型档案，否则当前生效档案。"""
    if model:
        try:
            from ..config.model_profiles import (
                effective_base_url,
                model_profile_for_model,
                resolve_provider,
            )

            profile = model_profile_for_model(model)
            if profile is not None:
                return effective_base_url(profile, resolve_provider(profile, ""))
        except Exception:
            _logger.debug("按模型解析接口地址失败，回退当前档案", exc_info=True)
    from .. import config as _cfg
    return str(_cfg.BASE_URL or "")


def _completions_url(base_url: str) -> str:
    """规范化 Chat Completions 请求端点（根地址 / ``/v1`` 补全端点）。

    - 已以 ``/chat/completions`` 结尾 → 原样；
    - 以 ``/responses`` / ``/messages`` 结尾 → 替换为 ``/chat/completions``；
    - 其它（如 ``https://api.openai.com/v1``）→ 追加 ``/chat/completions``。
    """
    base = str(base_url or "").strip()
    if not base:
        return ""
    lowered = base.lower()
    if lowered.endswith("/chat/completions"):
        return base
    for suffix in ("/responses", "/messages"):
        if lowered.endswith(suffix):
            return base[: -len(suffix)] + "/chat/completions"
    return base.rstrip("/") + "/chat/completions"


def _headers(model: str | None = None) -> dict[str, str]:
    global _api_key_warned
    api_key = _current_api_key(model)
    if not api_key:
        with _api_key_warned_lock:
            if not _api_key_warned:
                _api_key_warned = True
                _logger.warning("未设置 API 密钥。请在 /models 模型档案中填写 API 密钥。")
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _headers_anthropic(model: str | None = None) -> dict[str, str]:
    """构建 Anthropic API 请求头（x-api-key 认证 + anthropic-version）。

    同时携带 ``Authorization: Bearer`` 与 ``api-key`` 兼容头：Anthropic 官方
    以 ``x-api-key`` 为准，DeepSeek Anthropic 兼容端点支持 ``x-api-key`` /
    ``Authorization``，MiMo Anthropic 兼容协议使用 ``api-key``——同时发送可
    避免切换到兼容厂商时 401（各厂商均忽略不认识的请求头）。
    """
    global _api_key_warned
    api_key = _current_api_key(model)
    if not api_key:
        with _api_key_warned_lock:
            if not _api_key_warned:
                _api_key_warned = True
                _logger.warning("未设置 API 密钥。请在 /models 模型档案中填写 API 密钥。")
    return {
        "x-api-key": api_key,
        "api-key": api_key,
        "Authorization": f"Bearer {api_key}",
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }


# ── 响应检查 ────────────────────────────────────────────────

def _check_response(resp: httpx.Response) -> None:
    """非 200 响应统一转换为语义化异常（含 Retry-After 解析）。

    - 429 → RateLimitError（携带服务端建议的等待秒数）
    - 401/403 → AuthError；404 → NotFoundError；400/422 → InvalidRequestError
    - 5xx/408/425 → ServerError；其余未知状态码 → APIError
    """
    if resp.status_code == 200:
        return
    retry_after = parse_retry_after(resp.headers.get("retry-after"))
    raise classify_http_error(resp.status_code, resp.text[:500], retry_after=retry_after)


#: SSE 数据行前缀（字段名 ``data``，其后空格可选——见 _process_sse_line）
_SSE_DATA_PREFIX = b"data:"

# ── 响应内容编码（Content-Encoding）支持表 ──────────────────
# SSE 响应可能被服务端/网关压缩（DeepSeek 官方自 2026-10 起对
# /chat/completions 的流式响应返回 ``Content-Encoding: gzip``）。httpx 的
# ``aiter_bytes()`` 会按该头增量解码，但**对未知编码静默回退
# IdentityDecoder**（原样透传压缩字节）——此时 SSE 行匹配全部落空，退化成
# 「模型返回空响应」且无任何报错。这里取 httpx 解码器注册表用于提前识别，
# 私有 API 导入失败时保守回退到标准库可解码的集合。
try:  # pragma: no cover - 依赖 httpx 内部结构，仅作能力探测
    from httpx._decoders import SUPPORTED_DECODERS as _SUPPORTED_DECODERS
except Exception:  # pragma: no cover
    _SUPPORTED_DECODERS = {"identity": object, "gzip": object, "deflate": object}


def _unsupported_content_encodings(resp: httpx.Response) -> list[str]:
    """返回响应 ``Content-Encoding`` 中本地无法解码的编码（去重保序）。

    ``identity`` / 空值为无编码，不算不支持；编码列表按 HTTP 规范可逗号分隔
    （多重编码，如 ``gzip, br``）。
    """
    raw = resp.headers.get("content-encoding", "") or ""
    seen: list[str] = []
    for part in raw.split(","):
        enc = part.strip().lower()
        if not enc or enc == "identity" or enc in _SUPPORTED_DECODERS:
            continue
        if enc not in seen:
            seen.append(enc)
    return seen


def _has_finish_reason(chunk: dict) -> bool:
    """检查 chunk 是否携带非空 finish_reason（用于提前结束 SSE 流迭代）。

    对不发送 ``[DONE]`` 且连接不关闭的服务端，finish_reason 是可靠的流结束
    信号；返回 True 时调用方应在 yield 当前 chunk 后停止迭代（先消费最后一个
    delta 再结束）。不检查 null/空字符串 finish_reason（流式过程中 finish_reason
    为 null/缺失为常态，仅最终块非空）。
    """
    try:
        choices = chunk.get("choices")
        if not choices:
            return False
        first = choices[0]
        if not isinstance(first, dict):
            return False
        fr = first.get("finish_reason")
        return bool(fr and str(fr).strip())
    except (IndexError, TypeError, AttributeError):
        # chunk 结构异常（如 data: null 解析为 None）时保守返回 False，不中断
        return False


#: OpenAI ``finish_reason`` 之后等待 ``usage`` 尾块 / ``[DONE]`` 的最长时间。
#: ``stream_options.include_usage=true`` 时 usage chunk 跟在 finish_reason 之后；
#: 继续读取但给短超时，避免不关闭连接的服务端挂到空闲超时。
_STREAM_TERMINAL_DRAIN_TIMEOUT = 2.0

#: 各协议的流终止事件类型（非 OpenAI 兼容协议没有 finish_reason）。
_TERMINAL_EVENT_TYPES = frozenset({
    "message_stop",                          # Anthropic Messages API
    "response.completed",                    # OpenAI Responses API
    "response.incomplete",
    "response.failed",
})


def is_stream_terminal_event(chunk: dict) -> bool:
    """chunk 是否表示 SSE 流结束（应在 yield 当前 chunk 后停止迭代）。

    覆盖三类协议：

    - OpenAI / DeepSeek：非空 ``choices[0].finish_reason``；
    - Anthropic：``{"type": "message_stop"}``（官方消息流终止事件；不发送
      ``[DONE]``，若连接不主动关闭会一直等到 120s 空闲超时 → 「切换
      Anthropic 后流式卡住」）；
    - Responses：``response.completed`` / ``response.incomplete`` /
      ``response.failed``（部分兼容网关发完终态后不关闭连接）。
    """
    if not isinstance(chunk, dict):
        return False
    if _has_finish_reason(chunk):
        return True
    return str(chunk.get("type") or "") in _TERMINAL_EVENT_TYPES


# ── 公开接口 ────────────────────────────────────────────────

async def chat_completions_async(
    *,
    model: str,
    messages: list,
    tools: list | None = None,
    stream: bool = False,
    stream_options: dict | None = None,
    _copy_messages: bool = True,
    **extra: Any,
) -> dict | AsyncIterator[dict]:
    """异步调用 /v1/chat/completions 接口。

    非流式返回解析后的 JSON dict；
    流式返回 async generator，逐个 yield 解析后的 chunk dict。

    ``_copy_messages``：调用方已传入独立副本（model_async / 流式管线已
    deepcopy）时传 False，避免二次深拷贝（多图 base64 长会话开销显著）。
    """
    payload: dict = {"model": model, "messages": messages}
    if tools:
        payload["tools"] = tools
    if stream:
        payload["stream"] = True
    if stream_options:
        payload["stream_options"] = stream_options
    # 防止 extra 覆盖内部关键字段
    payload.update({k: v for k, v in extra.items()
                    if k not in ("model", "messages", "stream", "stream_options", "tools")})

    url = _completions_url(_base_url_for_model(model))
    if not url:
        raise APIError(
            400,
            "未配置 Chat Completions API 接口地址：请在 /models 中为该模型填写接口地址",
        )
    headers = _headers(model)

    if not stream:
        resp = await _call_with_recovery("post", url, headers=headers, json=payload)
        _check_response(resp)
        return resp.json()

    return _stream_iter_async(
        url, headers, payload, model, copy_messages=_copy_messages,
    )


async def chat_completions_async_anthropic(
    *,
    model: str,
    messages: list,
    tools: list | None = None,
    stream: bool = False,
    stream_options: dict | None = None,
    base_url: str | None = None,
    _copy_messages: bool = True,
    **extra: Any,
) -> dict | AsyncIterator[dict]:
    """异步调用 Anthropic Messages 接口。

    使用 x-api-key 头和 ``.../v1/messages`` 端点，区别于 OpenAI 的
    Bearer token + ``.../chat/completions`` 格式。

    ``base_url`` 缺省时读取当前生效模型档案的 ``BASE_URL``（动态读取，
    切换模型档案后立即生效）；其为各厂商 Anthropic 兼容 base（如
    ``https://api.deepseek.com/anthropic`` / ``https://open.bigmodel.cn/api/anthropic``
    / ``https://api.anthropic.com/v1``），经
    :func:`config.model_profiles.anthropic_messages_url` 补全为实际请求端点
    （``.../v1/messages``；base 已带 ``/v1`` 时补 ``/messages``；已是完整
    ``.../messages`` 端点时幂等）。

    非流式返回解析后的 JSON dict；
    流式返回 async generator，逐个 yield 解析后的 chunk dict。
    """
    payload: dict = {"model": model, "messages": messages}
    if tools:
        payload["tools"] = tools
    if stream:
        payload["stream"] = True
    # Anthropic 的 extra 参数（max_tokens, system 等）直接作为请求体字段
    payload.update({k: v for k, v in extra.items()
                    if k not in ("model", "messages", "stream", "tools")})

    from ..config.model_profiles import anthropic_messages_url

    effective_base = str(base_url or _base_url_for_model(model) or "").strip()
    url = anthropic_messages_url(effective_base)
    if not url:
        raise APIError(
            400,
            "未配置 Anthropic API 接口地址：请在 /models 中为该模型填写接口地址",
        )
    headers = _headers_anthropic(model)

    if not stream:
        resp = await _call_with_recovery("post", url, headers=headers, json=payload)
        _check_response(resp)
        return resp.json()

    return _stream_iter_async(
        url, headers, payload, model, copy_messages=_copy_messages,
    )


def _responses_url(base_url: str) -> str:
    """由 Chat Completions 端点 / 服务根地址推导 Responses 端点 URL。

    委托 ``config.model_profiles.base_url_for_api_type``（API 类型 ↔ 接口
    地址的唯一真源）：``.../chat/completions`` → ``.../responses``；已以
    ``/responses`` 结尾原样；其它地址（如 ``https://api.openai.com/v1``）
    追加 ``/responses``；空地址返回空串（调用方给出明确错误提示）。
    """
    from ..config.model_profiles import base_url_for_api_type
    return base_url_for_api_type(base_url, "responses")


async def chat_completions_async_responses(
    *,
    model: str,
    stream: bool = False,
    _copy_messages: bool = True,
    **fields: Any,
) -> dict | AsyncIterator[dict]:
    """异步调用 OpenAI Responses API（``/responses``）。

    请求体直接由 ``BaseLLMAdapter.build_responses_request_kwargs`` 产出
    （``input`` / ``instructions`` / ``tools`` / ``reasoning`` /
    ``max_output_tokens`` 等）经 ``fields`` 透传。

    非流式返回解析后的 JSON dict；流式返回 async generator，逐个 yield 原始
    SSE 事件 dict（由 ``BaseLLMAdapter.parse_responses_stream_chunk`` 转换为
    统一增量格式后再交给流式管线）。
    """
    payload: dict = {"model": model}
    payload.update({k: v for k, v in fields.items() if k not in ("model", "stream")})
    if stream:
        payload["stream"] = True

    url = _responses_url(_base_url_for_model(model))
    if not url:
        raise APIError(
            400,
            "未配置 Responses API 接口地址：请在 /models 中为该模型填写接口地址",
        )
    headers = _headers(model)

    if not stream:
        resp = await _call_with_recovery("post", url, headers=headers, json=payload)
        _check_response(resp)
        return resp.json()

    return _stream_iter_async(
        url, headers, payload, model, copy_messages=_copy_messages,
    )


async def _call_with_recovery(method: str, *args, **kwargs) -> httpx.Response:
    """发起 HTTP 调用，遇到连接错误时自动重置客户端并重试一次。"""
    client = await get_async_client()
    try:
        return await getattr(client, method)(*args, **kwargs)
    except _CONNECTION_ERRORS as e:
        _logger.warning("连接错误，重置 HTTP 客户端后重试: %s", e)
        await reset_async_client()
        client = await get_async_client()
        return await getattr(client, method)(*args, **kwargs)


async def _stream_iter_async(
    url: str,
    headers: dict,
    payload: dict,
    model: str | None = None,
    *,
    copy_messages: bool = True,
) -> AsyncIterator[dict]:
    """SSE 流式异步迭代器，yield 解析后的 JSON dict。

    终止语义：
      - ``[DONE]`` / Anthropic ``message_stop`` / Responses 终态事件 → 立即结束；
      - OpenAI ``finish_reason`` → **软终止**：继续读取至多 2 秒以捕获紧随其后
        的 ``usage`` 尾块（``include_usage=true``）与 ``[DONE]``，避免 usage
        丢失，也避免服务端不关闭连接时挂到空闲超时；
      - 收到非空响应体却解析不出任何 SSE data 帧 → 抛不可重试 APIError(501)，
        不再按空响应无限重试。
    """
    # 深拷贝 messages 层，防止并发修改竞态；调用方已传独立副本时可跳过。
    msgs = payload.get("messages") or []
    if copy_messages and msgs:
        payload["messages"] = copy.deepcopy(msgs)

    # 内层仅做 1 次连接级重试（外层 retry_api_call_async 有完整退避预算），
    # 避免内层 10 次无间隔重试与外层退避叠加成请求风暴。
    max_attempts = 2
    # ★ 修复重复渲染：标记是否已向调用方产出过 chunk。
    # 一旦已产出任何 chunk，断线时绝不能重启流（重启会从开头重新 yield
    # 已渲染过的内容 → 下游重复显示）；此时直接抛出连接错误，由
    # stream_call_async 保留已累积的部分内容。仅当未产出任何 chunk 时
    # （连接尚未建立 / 首个 SSE 块前断开）重启才是安全无损的。
    yielded_any = False
    for attempt in range(max_attempts):
        try:
            client = await get_async_client()
            async with client.stream(
                "POST", url, headers=headers, json=payload, timeout=_stream_timeout(),
            ) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                try:
                    _check_response(resp)
                except InvalidRequestError as e:
                    # 部分 OpenAI 兼容网关不支持 stream_options/include_usage：
                    # 400 且报文指向该字段时去掉后重试一次（兼容性兜底）。
                    message = str(e).lower()
                    if (
                        payload.get("stream_options")
                        and ("stream_options" in message or "include_usage" in message)
                        and attempt < max_attempts - 1
                    ):
                        _logger.warning(
                            "服务端不支持 stream_options，去掉该字段后重试: %s", e,
                        )
                        payload.pop("stream_options", None)
                        continue
                    raise

                # ★ 本地无法解码的压缩编码（如未安装 brotli 时的 br）：httpx 会
                #   静默按 IdentityDecoder 透传压缩字节 → SSE 一行都匹配不到。
                #   提前显式报错（501 非可重试：重试不会改变结果），给出可操作
                #   提示，而不是让上层误判成「模型返回空响应」重试 10 次。
                unsupported = _unsupported_content_encodings(resp)
                if unsupported:
                    raise APIError(
                        501,
                        "服务端响应使用了本地不支持的压缩编码 "
                        f"{', '.join(unsupported)}（流式响应无法解析）；"
                        "请安装对应解码库（br → brotli，zstd → zstandard）",
                    )

                buffer = b""
                consecutive_failures = 0
                # 已收到的（解码后）响应体字节数：用于「收到数据却解析不出任何
                # SSE data 帧」的诊断告警（区分「服务端真的什么都没返回」与
                # 「返回了但本地没解析出来」）。
                received_bytes = 0

                done = False

                def _process_sse_line(line_bytes: bytes):
                    """处理单行 SSE 数据（完整行与尾部残余无换行行共用）。

                    返回 ``(parsed, should_yield, hard_stop, soft_stop)``：
                      - parsed: JSON 解析结果（JSON 为 null 时可能为 None，
                        仍会 yield——与原完整行路径行为一致）
                      - should_yield: 是否应 yield parsed
                      - hard_stop: 立即停止（[DONE] / Anthropic message_stop /
                        Responses 终态事件）
                      - soft_stop: 软终止（OpenAI finish_reason 非空）——继续
                        读取少量时间以捕获 usage 尾块 / [DONE]
                    JSON 解析失败按既有 consecutive_failures 计数/跳过策略处理。
                    """
                    nonlocal consecutive_failures
                    # SSE 规范允许行尾 CRLF；调用方按 ``\n`` 切分后完整行仍带
                    # 尾部 ``\r``——不剥离会让 ``[DONE]\r`` 与 ``b"[DONE]"``
                    # 比较失败、被当作 JSON 解析错误（污染连续失败计数，
                    # 且不发送 finish_reason 的服务端无法提前结束迭代）。
                    line_bytes = line_bytes.rstrip(b"\r")
                    if not line_bytes:
                        return None, False, False, False
                    if not line_bytes.startswith(_SSE_DATA_PREFIX):
                        return None, False, False, False
                    data_bytes = line_bytes[len(_SSE_DATA_PREFIX):]
                    # SSE 规范：字段名 ``data`` 后是**可选的单个前导空格**。
                    # 此前只认 ``data: ``（带空格）——省略空格的 ``data:{...}``
                    # （部分 OpenAI 兼容网关这样发送）会被整条静默丢弃，再次
                    # 退化成「模型返回空响应」。两种写法都接受。
                    if data_bytes.startswith(b" "):
                        data_bytes = data_bytes[1:]
                    if data_bytes == b"[DONE]":
                        return None, False, True, False
                    try:
                        parsed = _json_loads(data_bytes.decode("utf-8"))
                        consecutive_failures = 0
                    except _JSON_DECODE_ERRORS:
                        consecutive_failures += 1
                        if consecutive_failures >= 3:
                            _logger.warning(
                                "流式数据 JSON 连续解析失败 %d 次: %s",
                                consecutive_failures, line_bytes[:100],
                            )
                        else:
                            _logger.debug(
                                "流式数据 JSON 解析失败，已跳过: %s",
                                line_bytes[:100], exc_info=True,
                            )
                        return None, False, False, False
                    # ★ 错误帧检测（2026-10-09）：部分 OpenAI 兼容服务端在 HTTP
                    #   200 的 SSE 流里以 ``{"error": {...}}`` 帧报告失败（不在
                    #   HTTP 层抛错）。本函数此前把它当普通帧 yield——该帧没有
                    #   choices，管线解析后「无产出」，于是本轮被当作空回答
                    #   （占位「(无内容)」）静默结束。现改为抛语义化异常：
                    #   服务端错误信息不再丢失，交由重试层决定重发。
                    #   ★ 分类（2026-12）：按 error.type / code 还原真实类别
                    #   （429 / 403 / 400 / 5xx）——此前统一 503 会把鉴权失败、
                    #   内容过滤也按瞬时错误重试 10 次。
                    error_payload = parsed.get("error") if isinstance(parsed, dict) else None
                    if error_payload:
                        raise classify_stream_error({"error": error_payload})
                    # finish_reason 为软终止（后面可能跟 usage 尾块 / [DONE]）；
                    # 协议级终态事件（message_stop / response.completed 等）为
                    # 硬终止——事件本身已携带终态，无需继续读。
                    soft_stop = _has_finish_reason(parsed)
                    hard_stop = (not soft_stop) and is_stream_terminal_event(parsed)
                    return parsed, True, hard_stop, soft_stop

                # ★ 2026-10-13 修复（「模型返回空响应（无正文、无推理、无工具
                #   调用）」根因）：官方 API 的 SSE 响应带 ``Content-Encoding:
                #   gzip``（非流式路径走 resp.json() 有解码，故只有流式对话受害）。
                #   此前用 ``aiter_raw()`` 读到的是**压缩后的原始字节**——压缩流里
                #   没有以 ``data: `` 开头的行，全部被静默跳过 → 零 chunk → 管线
                #   判定「完全无产出」→ EmptyResponseError 重试 10 次仍空 → 用户
                #   看到「API 调用失败 … 模型返回空响应」，回答永久丢失。
                #   ``aiter_bytes()`` 按 Content-Encoding 增量解码（gzip/deflate/
                #   br/zstd；无编码时与原 aiter_raw() 行为等价），且解码是流式的
                #   （服务端 Z_SYNC_FLUSH 逐帧压缩，首 token 延迟不受影响）。
                byte_iter = resp.aiter_bytes().__aiter__()
                soft_stopped = False
                while not done:
                    if soft_stopped:
                        # 软终止后最多再等 2 秒：捕获 usage 尾块与 [DONE]；
                        # 超时按正常结束处理（不关闭连接的服务端不再挂起）。
                        try:
                            chunk = await asyncio.wait_for(
                                byte_iter.__anext__(),
                                timeout=_STREAM_TERMINAL_DRAIN_TIMEOUT,
                            )
                        except (asyncio.TimeoutError, StopAsyncIteration):
                            break
                    else:
                        try:
                            chunk = await byte_iter.__anext__()
                        except StopAsyncIteration:
                            break
                    received_bytes += len(chunk)
                    buffer += chunk
                    if not chunk:
                        continue
                    while b"\n" in buffer:
                        line_bytes, buffer = buffer.split(b"\n", 1)
                        parsed, should_yield, hard_stop, soft_stop = _process_sse_line(line_bytes)
                        if should_yield:
                            yielded_any = True
                            yield parsed
                        if hard_stop:
                            done = True
                            break
                        if soft_stop:
                            soft_stopped = True
                # 循环结束后残余 buffer（尾部 data 行无 \n，原实现从不解析）——
                # 修复尾 token 丢失：残余行按与完整行相同逻辑处理（含 [DONE]/
                # finish_reason 结束检查；解析失败按既有策略跳过，不抛错）。
                # 已命中硬终止事件（done=True）时不再解析残余（终止后的事件忽略）。
                if buffer and not done:
                    line_bytes = buffer.rstrip(b"\r\n")
                    buffer = b""
                    parsed, should_yield, hard_stop, soft_stop = _process_sse_line(line_bytes)
                    if should_yield:
                        yielded_any = True
                        yield parsed
                    if hard_stop:
                        done = True
                # ★ 收到响应体却解析不出任何 SSE 帧：协议/编码错误（典型成因：
                #   服务端返回非 SSE 200 响应、Content-Encoding 不可解码、行前缀
                #   不是 data:）。确定性失败，重试不会改变结果 → 抛不可重试
                #   APIError(501)，避免上层判空响应无限重发。
                if not yielded_any and received_bytes > 0:
                    _logger.warning(
                        "流式响应收到 %d 字节但未解析出任何 SSE data 帧"
                        "（HTTP %s，Content-Encoding=%r）",
                        received_bytes, resp.status_code,
                        resp.headers.get("content-encoding"),
                    )
                    raise APIError(
                        501,
                        "流式响应收到数据但无法解析出任何 SSE data 帧"
                        "（可能不是 SSE 响应或响应编码不可解码）；"
                        "请检查接口地址与响应格式",
                    )
                break  # 正常完成 (含 [DONE] 正常结束)

        except _CONNECTION_ERRORS as e:
            # ★ 修复重复渲染：已产出过 chunk 时不再重启（重启会从开头重新
            # yield 已渲染内容 → 下游重复显示），直接抛出连接错误，由
            # stream_call_async 保留已累积的部分内容。
            if not yielded_any and attempt < max_attempts - 1:
                _logger.warning(
                    "流式连接错误 (尝试 %d/%d): %s — 重置客户端后重试",
                    attempt + 1, max_attempts, e,
                )
                await reset_async_client()
                await asyncio.sleep(0.2)
                continue
            if yielded_any:
                _logger.warning(
                    "流式中途断开（已产出部分内容），放弃重启以避免重复渲染，"
                    "保留已接收内容: %s", e,
                )
            else:
                _logger.error("流式连接错误，已重试 %d 次仍失败: %s", max_attempts, e)
            raise
        except httpx.DecodingError as e:
            # 压缩流解码失败（响应体损坏 / 中途截断）：未产出任何内容时可安全
            # 重发 → 转成可重试语义交由重试层；已产出部分内容时不重启（避免
            # 重复渲染），保留已接收内容。
            if not yielded_any:
                _logger.warning("流式响应解码失败（未产出内容），交由重试层重试: %s", e)
                raise ServerError(503, f"流式响应解码失败（Content-Encoding）: {e}") from e
            _logger.warning("流式中途解码失败（已产出部分内容），保留已接收内容: %s", e)
            raise
        except (RateLimitError, APIError):
            raise
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except RuntimeError as e:
            # 事件循环关闭时的连接清理错误（非致命，可忽略）
            if "Event loop is closed" in str(e):
                _logger.debug("流式连接清理时事件循环已关闭: %s", e)
                return
            raise
        except Exception:
            _logger.exception("SSE 流式迭代器异常")
            raise
