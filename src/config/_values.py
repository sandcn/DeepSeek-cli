"""配置值规范化小工具（零依赖，供 schema / model_profiles 共用）。

放在独立模块而非 ``model_profiles`` 中，避免 ``config.schema`` 反向导入
``config.model_profiles`` 形成 ``loader → schema → model_profiles → loader``
的循环（架构分层测试会检测完整 AST 导入环）。
"""

from __future__ import annotations

#: 模型档案 API 类型：OpenAI 兼容 Chat Completions（默认）。
API_TYPE_CHAT_COMPLETIONS = "completions"
#: 模型档案 API 类型：OpenAI Responses API。
API_TYPE_RESPONSES = "responses"
#: 模型档案 API 类型：Anthropic Messages API（``/messages``）。
API_TYPE_ANTHROPIC = "anthropic"

#: 允许的 API 类型（顺序即 /models 选择界面顺序：默认项在前）。
API_TYPES: tuple[str, ...] = (
    API_TYPE_CHAT_COMPLETIONS,
    API_TYPE_RESPONSES,
    API_TYPE_ANTHROPIC,
)


def normalize_api_type(value) -> str:
    """模型档案 API 类型 → ``"completions"`` / ``"responses"`` / ``"anthropic"``。

    缺失 / 空值 / 非法值一律回退默认 ``"completions"``——历史档案没有该
    字段时行为与旧版完全一致（继续走 Chat Completions 端点）。
    """
    text = str(value or "").strip().lower()
    return text if text in API_TYPES else API_TYPE_CHAT_COMPLETIONS


def normalize_multimodal(value) -> str:
    """多模态读图开关 → ``"true"`` / ``"false"``（缺失/非法 → false）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value or "").strip().lower()
    return "true" if text in ("true", "1", "yes", "on") else "false"


__all__ = [
    "API_TYPE_CHAT_COMPLETIONS",
    "API_TYPE_RESPONSES",
    "API_TYPE_ANTHROPIC",
    "API_TYPES",
    "normalize_api_type",
    "normalize_multimodal",
]
