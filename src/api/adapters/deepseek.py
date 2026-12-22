"""DeepSeek API 专用适配器

封装 DeepSeek 特有的 API 差异：
- V4 thinking mode（reasoning_content 校验修复、thinking 参数注入）
- 模型分类（reasoner / V4 / classic）
- DeepSeek 特有的错误码处理（未来扩展）
- 权限/认证错误的中文化提示

设计原则：
- 与 OpenAI 兼容 API 共享 HTTP 传输层（client_async.py）
- 仅封装 DeepSeek 特有的请求构造/响应解析逻辑
- 出厂即正确：所有 DeepSeek 消息自动修复 reasoning_content
"""

from __future__ import annotations

import logging
from typing import Optional

from .base import BaseLLMAdapter
from ._utils import ensure_reasoning_content, reasoner_patterns, is_deepseek_v4_model

_logger = logging.getLogger(__name__)


# ── DeepSeek 模型系列常量 ──────────────────────────────────

# Classic 系列（无 thinking 参数）
_CLASSIC_MODELS: set[str] = {
    "deepseek-chat",
    "deepseek-coder",
}


# ═══════════════════════════════════════════════════════════════
# DeepSeekAdapter
# ═══════════════════════════════════════════════════════════════

def _get_reasoning_effort(model: str | None = None) -> str:
    """读取模型的思考级别（low/medium/high/max）。

    取值 = 按 ``model`` 定位的模型档案 ``reasoning_effort``（空则回退全局
    默认）；无匹配档案回退当前生效档案。延迟导入避免模块加载循环依赖。
    """
    try:
        from ...config.model_profiles import (
            effective_reasoning_effort,
            model_profile_for_model,
        )
        profile = model_profile_for_model(model) if model else None
        if profile is not None:
            return effective_reasoning_effort(profile)
        return effective_reasoning_effort()
    except Exception:
        return "max"


def _get_thinking_enabled() -> bool:
    """读取全局思考模式开关（Ctrl+T 切换，默认开启）；异常回退 True。"""
    try:
        from ...config.model_profiles import thinking_enabled
        return bool(thinking_enabled())
    except Exception:
        return True


def _get_temperature(model: str | None = None) -> float | None:
    """读取请求应携带的温度（0.0~2.0）；DeepSeek 思考模式开启时返回 None。

    取值 = 按 ``model`` 定位的模型档案 ``temperature``（空则回退全局默认）；
    ``/models`` 中可对每个模型独立设置。DeepSeek 思考模式不支持温度
    （设置不报错但被忽略），故思考模式开启时返回 ``None``，由调用方省略
    该键；关闭思考模式（Ctrl+T）后温度才真正生效。
    """
    try:
        from ...config.model_profiles import request_temperature
        return request_temperature(model=model)
    except Exception:
        return 0.2


class DeepSeekAdapter(BaseLLMAdapter):
    """DeepSeek API 专用适配器

    当前支持的模型系列（官方 Models & Pricing，2026-10）：
    - deepseek-flash        — V4.1 Flash（最新一代，原生多模态，thinking mode）
    - deepseek-v4-pro       — V4-Pro（旗舰版，thinking mode）
    - deepseek-v4-flash     — V4-Flash（旧名，请求已路由到 V4.1 Flash）
    - deepseek-v4-flash-vision-exp — V4 视觉预览（旧名，同样路由到 V4.1 Flash）
    注：deepseek-chat / deepseek-reasoner（及 coder 系列）已于 2026-07-24
    正式退役，不再可用——模型名由模型档案（/models）配置。

    使用方式（由 provider 注册表 / model_async 路由）:
        adapter = DeepSeekAdapter()
        kwargs = adapter.build_request_kwargs(messages, model, tools)
        response = chat_completions(**kwargs)
        parsed = adapter.parse_response(response)
    """

    provider_name: str = "deepseek"

    # ── 模型分类 ──────────────────────────────────────────

    @staticmethod
    def is_reasoner_model(model: str) -> bool:
        """判断是否为推理模型（deepseek-reasoner 系列）

        推理模型需要特殊的 thinking 参数和 reasoning_content 处理。
        """
        return any(p in model for p in reasoner_patterns())

    @staticmethod
    def is_v4_model(model: str) -> bool:
        """判断是否为 V4 模型（deepseek-v4-* 系列）

        V4 模型使用 thinking mode，需要在 API 请求中注入 thinking 参数。
        """
        return is_deepseek_v4_model(model)

    # ── 消息预处理 ─────────────────────────────────────────

    def prepare_messages(self, messages: list, model: str) -> list:
        """发送前预处理消息（DeepSeek 特有的 reasoning_content 修复 + tool 配对修复）"""
        messages = super().prepare_messages(messages, model)
        return ensure_reasoning_content(messages, model)

    # ── 请求构造 ─────────────────────────────────────────

    def build_request_kwargs(
        self,
        messages: list,
        model: str,
        tools: Optional[list] = None,
        stream: bool = False,
        stream_options: Optional[dict] = None,
        max_tokens: Optional[int] = None,
    ) -> dict:
        # 温度：思考模式开启时 DeepSeek 会忽略该参数（官方文档「思考模式不
        # 支持 temperature」），此时不发送（避免「发了但被忽略」的误导）；
        # 关闭思考模式（Ctrl+T）后才携带并真正生效。
        temperature = _get_temperature(model)
        extra_kwargs = {} if temperature is None else {"temperature": temperature}
        kwargs = self._build_base_kwargs(
            model, messages, tools, stream, stream_options,
            max_tokens=max_tokens,
            extra_kwargs=extra_kwargs,
        )

        # ── V4 thinking mode ────────────────────────────
        # deepseek-v4-* 系列（非 reasoner）需要注入 thinking 参数
        # 以启用推理能力的流式输出。
        # reasoner 模型已有内置推理能力，不需要额外参数。
        # reasoning_effort 按当前模型档案设置（/models 中每个模型可独立
        # 配置 low/medium/high/max；空则回退全局默认）。
        if self.is_v4_model(model) and not self.is_reasoner_model(model):
            if _get_thinking_enabled():
                kwargs["thinking"] = {
                    "type": "enabled",
                    "reasoning_effort": _get_reasoning_effort(model),
                }
            else:
                # 关闭思考模式（Ctrl+T）：DeepSeek V4 官方默认 enabled，
                # 必须显式传 disabled 才能真正关闭（此时 temperature 生效）。
                kwargs["thinking"] = {"type": "disabled"}

        return kwargs

    # ── 响应解析 ─────────────────────────────────────────

    def parse_response(self, response: dict) -> dict:
        """解析 DeepSeek API 非流式响应为统一格式

        与 OpenAI 兼容格式共享基类解析逻辑，
        DeepSeek 额外保留原始 usage 字段 + V4 thinking 转置。
        """
        # 非流式解析与流式路径同口径：reasoning_content 保持在独立字段，
        # 不再把「只有推理无正文」的响应改写成 content（此前非流式与流式
        # 语义不一致；仅推理回答的落库由 pipeline 统一处理）。
        return self._parse_openai_compat_response(response, preserve_raw_usage=True)

    # parse_stream_chunk 继承自 BaseLLMAdapter 的默认实现
    # （_parse_openai_stream_chunk），DeepSeek 的 SSE 格式与 OpenAI 兼容，
    # 使用标准 choices[0].delta 格式解析，无需重复定义。

    # ── Responses API 思考级别映射 ──────────────────────

    def _responses_reasoning_effort(
        self, effort: str, thinking_on: bool,
    ) -> str | None:
        """DeepSeek Responses 的 ``reasoning.effort`` 映射。

        官方取值 ``none / low / high / max``（``minimal`` → ``low``，
        ``medium`` / ``xhigh`` → ``high``）；与 OpenAI 不同，DeepSeek **支持
        ``max``**，不得降级为 ``high``（否则全局默认 ``reasoning_effort=max``
        实际只按 high 思考）。思考模式关闭时显式发送 ``none``——不传等于
        服务端默认开启思考。
        """
        if not thinking_on:
            return "none"
        value = str(effort or "").strip().lower()
        if not value:
            return None
        return {"minimal": "low", "medium": "high", "xhigh": "high"}.get(value, value)

    def __repr__(self) -> str:
        return "<DeepSeekAdapter>"
