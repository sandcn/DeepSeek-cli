"""`/models` 表单：API 类型 ↔ 接口地址联动（2026-12-01 用户需求）。

选择 API 类型后，表单的「接口地址」字段同步改为对应端点：

- Completions → `.../chat/completions`；
- Responses   → `.../responses`；
- 提供商切换时若当前 API 类型为 responses，默认地址同样落到 responses 端点。

直接调用事件层纯函数 ``_commit_select``（不启动 TUI）。
"""

from __future__ import annotations

from src.config.model_profiles import (
    API_TYPE_CHAT_COMPLETIONS,
    API_TYPE_RESPONSES,
    FIELD_KEYS,
    default_base_url,
)
from src.tui.app._state_types import ModelViewState
from src.tui.app.model_view import _commit_select


def _make_state(api_type: str, base_url: str, provider: str = "deepseek") -> ModelViewState:
    mv = ModelViewState()
    mv.form_values = {
        "provider": provider,
        "api_type": api_type,
        "base_url": base_url,
        "model": "demo-model",
        "name": "demo-model",
    }
    mv.form_select_options = [API_TYPE_CHAT_COMPLETIONS, API_TYPE_RESPONSES]
    mv.form_select_index = 1
    return mv


def _select_api_type(mv: ModelViewState, value: str) -> None:
    mv.form_selected = FIELD_KEYS.index("api_type")
    mv.form_select_options = [API_TYPE_CHAT_COMPLETIONS, API_TYPE_RESPONSES]
    mv.form_select_index = [API_TYPE_CHAT_COMPLETIONS, API_TYPE_RESPONSES].index(value)
    _commit_select(mv)


def test_switch_to_responses_updates_base_url():
    mv = _make_state(
        API_TYPE_CHAT_COMPLETIONS,
        "https://api.deepseek.com/v1/chat/completions",
    )
    _select_api_type(mv, API_TYPE_RESPONSES)

    assert mv.form_values["api_type"] == API_TYPE_RESPONSES
    assert mv.form_values["base_url"] == "https://api.deepseek.com/v1/responses"
    assert "接口地址已更新" in mv.message


def test_switch_back_to_completions_restores_base_url():
    mv = _make_state(
        API_TYPE_RESPONSES,
        "https://api.deepseek.com/v1/responses",
    )
    _select_api_type(mv, API_TYPE_CHAT_COMPLETIONS)

    assert mv.form_values["api_type"] == API_TYPE_CHAT_COMPLETIONS
    assert mv.form_values["base_url"] == "https://api.deepseek.com/v1/chat/completions"


def test_empty_base_url_falls_back_to_provider_default():
    mv = _make_state(API_TYPE_CHAT_COMPLETIONS, "")
    _select_api_type(mv, API_TYPE_RESPONSES)

    assert mv.form_values["base_url"] == "https://api.deepseek.com/v1/responses"


def test_custom_root_url_not_rewritten_when_switching_to_completions():
    mv = _make_state(API_TYPE_RESPONSES, "https://api.anthropic.com/v1", provider="anthropic")
    _select_api_type(mv, API_TYPE_CHAT_COMPLETIONS)

    # 自定义根地址保持原样（不追加 /chat/completions）
    assert mv.form_values["base_url"] == "https://api.anthropic.com/v1"


def test_provider_switch_keeps_responses_endpoint():
    mv = _make_state(API_TYPE_RESPONSES, "https://old.example.com/v1/responses", provider="custom")
    mv.form_selected = FIELD_KEYS.index("provider")
    mv.form_select_options = ["deepseek"]
    mv.form_select_index = 0

    _commit_select(mv)

    assert mv.form_values["provider"] == "deepseek"
    assert mv.form_values["base_url"] == "https://api.deepseek.com/v1/responses"


def test_provider_switch_completions_uses_default_endpoint():
    mv = _make_state(API_TYPE_CHAT_COMPLETIONS, "https://old.example.com/v1/responses", provider="custom")
    mv.form_selected = FIELD_KEYS.index("provider")
    mv.form_select_options = ["deepseek"]
    mv.form_select_index = 0

    _commit_select(mv)

    assert mv.form_values["base_url"] == default_base_url("deepseek")
    assert mv.form_values["base_url"].endswith("/chat/completions")
