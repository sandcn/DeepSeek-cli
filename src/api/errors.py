"""API 调用错误分类体系 — 语义化异常、统一重试判定与退避策略

集中管理错误处理的四个决策点（此前分散在 client_async / _retry /
core.exceptions 三处，且依赖字符串关键词匹配推断错误类别）：
1. 分类：classify_http_error() 将 HTTP 状态码映射为语义化异常类型
2. 判定：is_retryable() 统一回答「该错误是否值得重试」
3. 退避：compute_retry_delay() 指数退避 + 抖动，429 时优先尊重 Retry-After
4. 呈现：format_user_error() 按状态码生成可操作的用户提示
"""
from __future__ import annotations

import asyncio
import json
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

# 可重试的 HTTP 状态码（瞬时错误）：请求超时/速率限制/服务端过载/网关超时。
# 其余（400/401/403/404/422 等）为永久错误，重试无意义。
RETRYABLE_HTTP_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

# Retry-After 绝对上限（秒）：防御服务端返回异常大的值导致近乎挂起
RETRY_AFTER_CAP = 120.0

# 指数退避单次等待上限（秒）
MAX_BACKOFF_SEC = 60.0

# 空响应（EmptyResponseError）自动重发的等待策略：起点短、指数增长后封顶。
# 空响应通常是单次抖动，2 秒后原样重发即可恢复；持续为空时逐步拉长等待
# （2 → 4 → 8 → 15 → 15 …）避免无限重试变成对服务端的持续冲击。
EMPTY_RESPONSE_BASE_DELAY = 2.0
EMPTY_RESPONSE_MAX_DELAY = 15.0

# 连接类错误（网络层瞬时故障，始终可重试）
CONNECTION_ERRORS = (
    ConnectionError,
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
)


# ── 异常体系 ────────────────────────────────────────────────

class APIError(Exception):
    """API 调用错误基类。

    Attributes:
        status_code: HTTP 状态码
        message: 服务端返回的错误正文（截断后）
        retry_after: 服务端建议的等待秒数（来自 Retry-After 头），可能为 None
        retryable: 该状态码是否属于瞬时错误（可重试）
    """

    def __init__(self, status_code: int, message: str, *, retry_after=None):
        self.status_code = status_code
        self.message = message
        if isinstance(retry_after, str):
            retry_after = parse_retry_after(retry_after)
        self.retry_after = retry_after
        super().__init__(f"API error {status_code}: {message}")

    @property
    def retryable(self) -> bool:
        return self.status_code in RETRYABLE_HTTP_STATUS


class RateLimitError(APIError):
    """429 速率限制 / 额度不足（可重试，应尊重 Retry-After）。"""

    def __init__(self, message: str = "rate limited", *, retry_after=None):
        super().__init__(429, message, retry_after=retry_after)


class AuthError(APIError):
    """401/403 认证或授权失败（永久错误，重试无意义）。"""


class NotFoundError(APIError):
    """404 接口地址或模型不存在（永久错误）。"""


class InvalidRequestError(APIError):
    """400/422 请求参数错误（永久错误）。"""


class ServerError(APIError):
    """5xx / 408 / 425 服务端瞬时错误（可重试）。"""


class EmptyResponseError(APIError):
    """模型返回**完全空**响应（无正文、无推理、无工具调用）——瞬时异常，可重试。

    成因：服务端偶发返回没有任何有效 delta 的流（或携带 ``error`` 字段的
    200 响应）。空响应不是合法的模型回答——若直接落库，本轮会以占位文本
    「(无内容)」结束，用户必须手动「继续」才能继续对话（且回答内容永久丢失）。

    因此归类为**可重试**瞬时错误：交由重试层原样重发该请求（此时尚未渲染
    任何内容，重启流幂等安全）；重试用尽后返回可读错误文本，而不是静默占位。

    ``retry_after`` 默认给一个**短**等待（而非指数退避的 30s 起步）——空响应
    通常是单次抖动，立即重发即可恢复，不应让用户等待过久。

    状态码固定 200（HTTP 层面调用成功，是**响应内容**异常），但 ``retryable``
    显式覆盖为 True（不走 ``RETRYABLE_HTTP_STATUS`` 判定）。
    """

    def __init__(self, message: str = "模型返回空响应（无正文、无推理、无工具调用）",
                 *, retry_after: float | None = 2.0):
        super().__init__(200, message, retry_after=retry_after)

    @property
    def retryable(self) -> bool:
        return True

    def __str__(self) -> str:
        # 沿用 APIError 前缀（msg="API error 200: ..."）会误导用户以为 HTTP 失败
        return self.message


class ResponseIncompleteError(APIError):
    """响应未完成（``response.incomplete``）且没有任何可用内容——**不可重试**。

    与 :class:`EmptyResponseError` 的区别：空响应是「什么都没拿到」（瞬时抖动，
    原样重发可恢复）；响应未完成（``max_output_tokens`` / ``content_filter``）
    是**确定性结果**——原样重发只会再次被同样截断 / 过滤，必须作为不可重试
    错误呈现，避免交互主对话落入「无限空响应重试」。
    """

    def __init__(self, reason: str = "", message: str | None = None):
        self.reason = str(reason or "")
        super().__init__(
            200,
            message or f"响应未完成（{describe_incomplete_reason(self.reason)}）",
        )

    @property
    def retryable(self) -> bool:
        return False

    def __str__(self) -> str:
        return self.message


#: ``response.incomplete`` 的 ``incomplete_details.reason`` → 可读说明。
_INCOMPLETE_REASON_TEXT = {
    "max_output_tokens": "达到 max_output_tokens 输出上限",
    "content_filter": "内容被安全过滤",
}


def describe_incomplete_reason(reason) -> str:
    """响应未完成原因 → 可读说明（未知原因原样返回）。"""
    text = str(reason or "").strip()
    if not text:
        return "未知原因"
    return _INCOMPLETE_REASON_TEXT.get(text, text)


# ── 状态码 → 用户可操作的提示 ────────────────────────────────
#
# 「一切皆插件」：提示文案上移为表现层数据注册表（``presentation_data`` →
# ``http_error_hint`` 表），可按 Patch/Overlay 覆盖或禁用；此处为兜底快照。

# ★ 键统一为 **str**（``str(status_code)``）：查询侧固定用 ``str(status_code)``，
#   兜底快照若用 int 键会在「数据注册表不可用」时全部落空（提示静默丢失）。
_STATUS_HINTS = {
    "400": "请求参数不合法",
    "401": "API 密钥无效或未设置，请在 /models 模型档案中检查 API 密钥",
    "403": "API 密钥无权访问（可能欠费或权限不足）",
    "404": "接口地址或模型不存在，请检查 BASE_URL 与模型名",
    "408": "请求超时",
    "422": "请求参数验证失败（如消息历史中 tool_calls 与 tool 响应不配对）",
    "425": "请求过早，请稍后重试",
    "429": "请求频率超限或额度不足",
    "500": "服务端内部错误",
    "502": "网关错误（上游服务不可用）",
    "503": "服务暂时不可用（过载或维护中）",
    "504": "网关超时",
}


def _status_hints() -> dict:
    """当前状态码提示表（数据注册表优先，缺席时回退兜底快照）。

    键一律归一化为 **str**：数据注册表（``presentation_data``）声明 str 键，
    兜底快照同为 str 键；异常表（含扩展插件注册的 int 键表）也在此统一转换，
    保证查询侧 ``str(status_code)`` 恒能命中——修复前兜底快照用 int 键，
    数据注册表不可用时所有 HTTP 错误提示静默消失。
    """
    from ..presentation_data import http_error_hints

    table = http_error_hints() or _STATUS_HINTS
    try:
        if any(not isinstance(key, str) for key in table):
            return {str(key): value for key, value in table.items()}
        return dict(table)
    except Exception:
        return dict(_STATUS_HINTS)


def classify_http_error(status_code: int, message: str, *, retry_after=None) -> APIError:
    """将 HTTP 状态码映射为语义化异常类型。

    未知状态码回退为通用 APIError（retryable 按 RETRYABLE_HTTP_STATUS 判定）。
    """
    if status_code == 429:
        return RateLimitError(message, retry_after=retry_after)
    if status_code in (401, 403):
        return AuthError(status_code, message, retry_after=retry_after)
    if status_code == 404:
        return NotFoundError(status_code, message, retry_after=retry_after)
    if status_code in (400, 422):
        return InvalidRequestError(status_code, message, retry_after=retry_after)
    if status_code in RETRYABLE_HTTP_STATUS:
        return ServerError(status_code, message, retry_after=retry_after)
    return APIError(status_code, message, retry_after=retry_after)


def classify_stream_error(payload) -> APIError:
    """把流内错误帧（``error`` 事件 / ``response.failed``）分类为语义化异常。

    Responses 协议在 HTTP 200 的 SSE 流里以错误事件报告失败；OpenAI / Azure
    文档给出的 ``error.type`` 为 ``server_error`` / ``too_many_requests`` /
    ``forbidden`` / ``user_error``，另有 ``code=content_filter`` 等业务码。

    此前统一压成 ``ServerError(503)``——429 / 403 / 400 也会被瞬时错误重试
    预算（``MAX_RETRIES``，默认 10 次 × 30s 退避）反复重发，鉴权失败与内容
    过滤也会被错误地当作「服务端过载」。本函数按 ``type`` / ``code`` /
    ``status`` 还原真实类别，使不可重试错误快速失败、429 尊重速率限制语义。

    Args:
        payload: 错误帧 dict，可以是 ``{"type": "error", "error": {...}}``、
            ``{"error": {...}}``，或直接是 ``error`` 对象本身。

    Returns:
        语义化 :class:`APIError`（调用方直接 ``raise``）。
    """
    payload = payload if isinstance(payload, dict) else {}
    inner = payload.get("error") if isinstance(payload.get("error"), dict) else None
    err = inner or payload
    message = str(
        err.get("message") or err.get("code") or err.get("type") or "流式响应错误"
    )
    etype = str(err.get("type") or "").strip().lower()
    code = str(err.get("code") or "").strip().lower()
    status = err.get("status")
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None

    # 内容过滤：确定性拒绝，重试无意义（DeepSeek / OpenAI 均以 400 语义返回）
    if code == "content_filter":
        return InvalidRequestError(400, message)
    if code in ("invalid_request_error", "invalid_value", "missing_required_parameter"):
        return InvalidRequestError(400, message)
    if code in ("invalid_api_key", "authentication_error"):
        return AuthError(401, message)
    if code == "model_not_found":
        return NotFoundError(404, message)
    if etype == "too_many_requests" or status == 429 or code in (
        "rate_limit_exceeded", "insufficient_quota",
    ):
        return RateLimitError(message)
    if etype == "forbidden" or status == 403:
        return AuthError(403, message)
    if etype in ("user_error", "invalid_request_error") or status in (400, 422):
        return InvalidRequestError(status or 400, message)
    if status == 401:
        return AuthError(401, message)
    if status == 404:
        return NotFoundError(404, message)
    if etype in ("server_error", "internal_error") or status in (500, 502, 503, 504):
        return ServerError(status or 500, message)
    # 未知类别保守按可重试处理（保持既有「瞬时错误」默认，避免误伤网关抖动）
    return ServerError(status or 503, message)


# ── 重试判定 ────────────────────────────────────────────────

def is_retryable(exc: BaseException) -> bool:
    """统一判定异常是否值得重试（瞬时错误）。

    规则：
    - APIError 及子类 → 按 status_code 是否属于 RETRYABLE_HTTP_STATUS
    - 连接类错误（CONNECTION_ERRORS）→ True
    - httpx 传输层错误（RequestError/HTTPStatusError）→ True
    - JSON 解析错误 / 超时 → True（响应损坏可能是网关瞬时故障）
    - 其余 → False（由调用方决定抛出）
    """
    if isinstance(exc, APIError):
        return exc.retryable
    if isinstance(exc, CONNECTION_ERRORS):
        return True
    if isinstance(exc, (httpx.RequestError, httpx.HTTPStatusError)):
        return True
    if isinstance(exc, (json.JSONDecodeError, TimeoutError, asyncio.TimeoutError)):
        return True
    return False


# ── Retry-After 解析 ────────────────────────────────────────

def parse_retry_after(value) -> float | None:
    """解析 Retry-After 头值，支持秒数与 HTTP-date 两种格式。

    无效/缺失/负值返回 None（视为未提供）。
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
        return seconds if seconds >= 0 else None
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return max((target - datetime.now(timezone.utc)).total_seconds(), 0.0)


# ── 退避策略 ────────────────────────────────────────────────

def compute_retry_delay(
    attempt: int,
    base_delay: float,
    exc: BaseException | None = None,
    *,
    max_delay: float = MAX_BACKOFF_SEC,
) -> float:
    """计算第 attempt 次失败后的重试等待秒数。

    优先级：
    1. 异常携带 retry_after（429 场景服务端建议）→ min(retry_after, RETRY_AFTER_CAP)
    2. 指数退避：min(base_delay * 2^(attempt-1), max_delay) + 10% 抖动

    base_delay=0 时恒返回 0（快速失败场景，如 SubAgent）。
    """
    if exc is not None:
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None and retry_after > 0:
            return min(float(retry_after), RETRY_AFTER_CAP)
    base = max(float(base_delay), 0.0)
    exp = max(int(attempt), 1) - 1
    delay = min(base * (2 ** exp), max_delay)
    return delay + random.uniform(0.0, delay * 0.1)


def compute_empty_response_delay(
    attempt: int,
    *,
    base_delay: float = EMPTY_RESPONSE_BASE_DELAY,
    max_delay: float = EMPTY_RESPONSE_MAX_DELAY,
) -> float:
    """第 attempt 次**连续空响应**后的自动重发等待秒数。

    与 ``compute_retry_delay`` 的区别：不读异常的 ``retry_after``（空响应的
    ``retry_after`` 只是"短等待"的标记），也不加抖动——确定性等待便于测试与
    用户预期（2 → 4 → 8 → 15 → 15 …）。
    """
    base = max(float(base_delay), 0.0)
    exp = max(int(attempt), 1) - 1
    return min(base * (2 ** exp), max(float(max_delay), 0.0))


# ── 用户消息 ────────────────────────────────────────────────

def format_user_error(exc: BaseException) -> str:
    """生成用户可读、可操作的错误消息。

    消息前缀保持与 core.exceptions._NETWORK_ERROR_KEYWORDS 的关键词
    匹配兼容（「连接错误」/「API 调用出错」/「请求超时」）。
    """
    status_code = getattr(exc, "status_code", None)
    hint = _status_hints().get(str(status_code)) if isinstance(status_code, int) else None
    if isinstance(exc, APIError):
        msg = f"抱歉，API 调用出错: {exc}"
        if isinstance(exc, RateLimitError) and exc.retry_after:
            msg += f"，服务端建议 {exc.retry_after:.0f} 秒后重试"
        if hint:
            msg += f"（{hint}）"
        return msg
    if isinstance(exc, CONNECTION_ERRORS):
        return f"连接错误: {exc}"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return f"抱歉，API 调用出错: 请求超时（{exc}）"
    return f"抱歉，API 调用出错: {exc}"


__all__ = [
    "APIError", "RateLimitError", "AuthError", "NotFoundError",
    "InvalidRequestError", "ServerError", "EmptyResponseError",
    "ResponseIncompleteError",
    "CONNECTION_ERRORS", "RETRYABLE_HTTP_STATUS",
    "RETRY_AFTER_CAP", "MAX_BACKOFF_SEC",
    "EMPTY_RESPONSE_BASE_DELAY", "EMPTY_RESPONSE_MAX_DELAY",
    "classify_http_error", "classify_stream_error", "describe_incomplete_reason",
    "is_retryable", "parse_retry_after",
    "compute_retry_delay", "compute_empty_response_delay", "format_user_error",
]
