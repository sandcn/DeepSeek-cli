"""`/models` 表单：API 类型 ↔ 接口地址联动（2026-12-01 用户需求）。

选择 API 类型后，表单的「接口地址」字段同步改为对应端点：

- Completions → `.../chat/completions`；
- Responses   → `.../responses`；
- 提供商切换时若当前 API 类型为 responses，默认地址同样落到 responses 端点。

直接调用事件层纯函数 ``_commit_select``（不启动 TUI）。
"""

from __future__ import annotations

from src.config.model_profiles import (
    API_TYPE_ANTHROPIC,
    API_TYPE_CHAT_COMPLETIONS,
    API_TYPE_RESPONSES,
    FIELD_KEYS,
    default_base_url,
)
from src.tui.app._state_types import ModelViewState
from src.tui.app.model_view import _commit_select, _detail_runs, _start_form


_API_TYPE_OPTIONS = [
    API_TYPE_CHAT_COMPLETIONS, API_TYPE_RESPONSES, API_TYPE_ANTHROPIC,
]


def _make_state(api_type: str, base_url: str, provider: str = "deepseek") -> ModelViewState:
    mv = ModelViewState()
    mv.form_values = {
        "provider": provider,
        "api_type": api_type,
        "base_url": base_url,
        "model": "demo-model",
        "name": "demo-model",
    }
    mv.form_select_options = list(_API_TYPE_OPTIONS)
    mv.form_select_index = 1
    return mv


def _select_api_type(mv: ModelViewState, value: str) -> None:
    mv.form_selected = FIELD_KEYS.index("api_type")
    mv.form_select_options = list(_API_TYPE_OPTIONS)
    mv.form_select_index = _API_TYPE_OPTIONS.index(value)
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


def test_switch_to_anthropic_updates_base_url_to_deepseek_anthropic_base():
    """DeepSeek 切 Anthropic API：接口地址切到厂商专属 Anthropic 兼容 base。"""
    mv = _make_state(
        API_TYPE_CHAT_COMPLETIONS,
        "https://api.deepseek.com/v1/chat/completions",
    )
    _select_api_type(mv, API_TYPE_ANTHROPIC)

    assert mv.form_values["api_type"] == API_TYPE_ANTHROPIC
    assert mv.form_values["base_url"] == "https://api.deepseek.com/anthropic"
    assert "Anthropic API" in mv.message
    assert "接口地址已更新" in mv.message


def test_switch_to_anthropic_updates_base_url_per_provider():
    """其他厂商切 Anthropic API 同样使用各自 Anthropic 兼容 base。"""
    mv = _make_state(
        API_TYPE_CHAT_COMPLETIONS,
        "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        provider="glm",
    )
    _select_api_type(mv, API_TYPE_ANTHROPIC)
    assert mv.form_values["base_url"] == "https://open.bigmodel.cn/api/anthropic"

    mv = _make_state(
        API_TYPE_CHAT_COMPLETIONS,
        "https://token-plan-cn.xiaomimimo.com/v1/chat/completions",
        provider="mimo",
    )
    _select_api_type(mv, API_TYPE_ANTHROPIC)
    assert mv.form_values["base_url"] == "https://token-plan-cn.xiaomimimo.com/anthropic"


def test_anthropic_base_url_kept_for_anthropic_provider():
    mv = _make_state(
        API_TYPE_CHAT_COMPLETIONS,
        "https://api.anthropic.com/v1",
        provider="anthropic",
    )
    _select_api_type(mv, API_TYPE_ANTHROPIC)

    assert mv.form_values["base_url"] == "https://api.anthropic.com/v1"


def test_provider_switch_to_anthropic_selects_anthropic_api_and_endpoint():
    mv = _make_state(API_TYPE_CHAT_COMPLETIONS, "https://api.deepseek.com/v1/chat/completions")
    mv.form_selected = FIELD_KEYS.index("provider")
    mv.form_select_options = ["anthropic"]
    mv.form_select_index = 0

    _commit_select(mv)

    assert mv.form_values["provider"] == "anthropic"
    assert mv.form_values["api_type"] == API_TYPE_ANTHROPIC
    assert mv.form_values["base_url"] == "https://api.anthropic.com/v1"
    assert "API 类型已设为 Anthropic API" in mv.message


def test_provider_switch_keeps_anthropic_endpoint_when_api_type_anthropic():
    mv = _make_state(API_TYPE_ANTHROPIC, "https://old.example.com/v1/messages", provider="custom")
    mv.form_selected = FIELD_KEYS.index("provider")
    mv.form_select_options = ["deepseek"]
    mv.form_select_index = 0

    _commit_select(mv)

    assert mv.form_values["api_type"] == API_TYPE_ANTHROPIC
    assert mv.form_values["base_url"] == "https://api.deepseek.com/anthropic"


def test_detail_row_shows_anthropic_api_label():
    runs = _detail_runs({
        "model": "claude-opus-5-5",
        "provider": "anthropic",
        "api_type": API_TYPE_ANTHROPIC,
        "multimodal": "false",
    }, 200)
    text = "".join(run.text for run in runs)
    assert "API Anthropic" in text


def test_provider_switch_to_anthropic_from_responses_selects_anthropic_endpoint():
    """提供商切到 anthropic 时，即使此前 API 类型是 responses 也切到 Anthropic API。"""
    mv = _make_state(API_TYPE_RESPONSES, "https://api.deepseek.com/v1/responses")
    mv.form_selected = FIELD_KEYS.index("provider")
    mv.form_select_options = ["anthropic"]
    mv.form_select_index = 0

    _commit_select(mv)

    assert mv.form_values["provider"] == "anthropic"
    assert mv.form_values["api_type"] == API_TYPE_ANTHROPIC
    assert mv.form_values["base_url"] == "https://api.anthropic.com/v1"
    assert "接口地址已更新" in mv.message


def test_switch_to_anthropic_without_provider_or_url_uses_anthropic_default(monkeypatch):
    """表单 provider / base_url 均为空时，选 Anthropic 仍自动填官方 base。"""
    monkeypatch.setattr(
        "src.config.model_profiles.current_provider", lambda *a, **k: "",
    )
    mv = _make_state(API_TYPE_CHAT_COMPLETIONS, "", provider="")
    _select_api_type(mv, API_TYPE_ANTHROPIC)

    assert mv.form_values["base_url"] == "https://api.anthropic.com/v1"


def test_edit_form_normalizes_anthropic_base_url(monkeypatch):
    """编辑旧 anthropic 档案时接口地址按 api_type 保持官方 Anthropic base。"""
    monkeypatch.setattr("src.tui.app.model_view._temperature_warning", lambda: "")
    mv = ModelViewState()
    _start_form(mv, {
        "kind": "profile",
        "index": 0,
        "provider": "anthropic",
        "api_type": API_TYPE_ANTHROPIC,
        "base_url": "https://api.anthropic.com/v1",
        "model": "claude-opus-5-5",
        "name": "claude",
    })

    assert mv.form_values["api_type"] == API_TYPE_ANTHROPIC
    assert mv.form_values["base_url"] == "https://api.anthropic.com/v1"


def test_edit_form_normalizes_deepseek_chat_url_to_anthropic_base(monkeypatch):
    """旧 deepseek 档案 api_type=anthropic 但地址仍是 chat 端点 → 规范为 anthropic base。"""
    monkeypatch.setattr("src.tui.app.model_view._temperature_warning", lambda: "")
    mv = ModelViewState()
    _start_form(mv, {
        "kind": "profile",
        "index": 0,
        "provider": "deepseek",
        "api_type": API_TYPE_ANTHROPIC,
        "base_url": "https://api.deepseek.com/v1/chat/completions",
        "model": "deepseek-v4-pro",
        "name": "deepseek",
    })

    assert mv.form_values["api_type"] == API_TYPE_ANTHROPIC
    assert mv.form_values["base_url"] == "https://api.deepseek.com/anthropic"


def test_edit_form_remaps_legacy_deepseek_messages_url(monkeypatch):
    """旧版生成的 deepseek ``.../v1/messages`` 编辑时收敛为厂商 Anthropic base。"""
    monkeypatch.setattr("src.tui.app.model_view._temperature_warning", lambda: "")
    mv = ModelViewState()
    _start_form(mv, {
        "kind": "profile",
        "index": 0,
        "provider": "deepseek",
        "api_type": API_TYPE_ANTHROPIC,
        "base_url": "https://api.deepseek.com/v1/messages",
        "model": "deepseek-v4-pro",
        "name": "deepseek",
    })

    assert mv.form_values["base_url"] == "https://api.deepseek.com/anthropic"


def test_new_form_uses_current_profile_provider(monkeypatch):
    """新增表单默认提供商取当前生效档案 provider（不再读已废弃的 RC provider 键）。"""
    monkeypatch.setattr(
        "src.config.model_profiles.current_provider", lambda *a, **k: "anthropic",
    )
    monkeypatch.setattr("src.tui.app.model_view._temperature_warning", lambda: "")
    mv = ModelViewState()
    _start_form(mv, None)

    assert mv.form_values["provider"] == "anthropic"
    assert mv.form_values["api_type"] == API_TYPE_ANTHROPIC
    assert mv.form_values["base_url"] == "https://api.anthropic.com/v1"
