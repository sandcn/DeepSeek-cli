"""主题编辑核心逻辑测试（规格序列化 / 颜色解析 / 预览 / 保存 / 加载 / schema）。

保留编辑功能依赖的纯逻辑契约（不启动 TUI）：
  - Palette ↔ JSON 规格往返（含 TrueColor）；
  - 颜色输入文本解析（0-255 / #rrggbb）；
  - 编辑预览（内存优先于注册表）与清除；
  - ``save_custom_theme`` 写 RC ``custom_themes`` 并注册运行时主题；
  - ``load_custom_themes`` 启动加载与撤销；
  - 配置 schema 对 ``custom_themes`` 的结构清洗。
"""

from __future__ import annotations

import pytest

from src.config.schema import _validate_rc
from src.tui.core import _theme as theme_core
from src.tui.core.color import TrueColor
from src.tui.core.style import Style


@pytest.fixture(autouse=True)
def _isolate_rc(monkeypatch):
    """隔离真实 RC 文件（_invalidate_palette_cache 会经 proxy 读 config）。"""
    rc = {"theme": "dark", "custom_themes": {}}
    monkeypatch.setattr("src.config.loader.get_rc", lambda: rc)
    yield
    theme_core._invalidate_palette_cache()


def _spec_with(slot: str, value: dict) -> dict:
    spec = theme_core.palette_to_spec(theme_core.ThemeRegistry.resolve("dark"))
    spec[slot] = dict(value)
    return spec


def test_palette_spec_roundtrip_preserves_styles():
    original = theme_core.ThemeRegistry.resolve("dark")
    spec = theme_core.palette_to_spec(original)
    rebuilt = theme_core.palette_from_spec(spec)
    assert theme_core.palette_to_spec(rebuilt) == spec
    assert rebuilt.accent == original.accent
    assert rebuilt.accent_bold == original.accent_bold
    assert rebuilt.code_bg == original.code_bg
    assert rebuilt.selection_bg == original.selection_bg


def test_palette_from_spec_supports_truecolor_and_keeps_other_slots():
    spec = _spec_with("accent", {"fg": "#ff8800", "bold": True})
    palette = theme_core.palette_from_spec(spec)
    assert palette.accent == Style(fg=TrueColor.from_hex("ff8800"), bold=True)
    assert palette.code_bg == theme_core.ThemeRegistry.resolve("dark").code_bg
    # 规则回读仍为字符串十六进制
    assert theme_core.palette_to_spec(palette)["accent"]["fg"] == "#ff8800"


def test_palette_from_spec_ignores_invalid_values():
    spec = _spec_with("accent", {"fg": 999, "bold": "yes"})
    palette = theme_core.palette_from_spec(spec)
    base = theme_core.Palette()
    assert palette.accent.fg == base.accent.fg
    assert palette.accent.bold == base.accent.bold


def test_palette_preview_formats_truecolor_without_ansi():
    """预览右栏的 TrueColor 槽位须显示 #rrggbb（str(TrueColor) 是 ANSI 序列）。"""
    from src.tui.app.theme_view import _palette_preview_rows

    preview = theme_core.palette_from_spec(
        _spec_with("accent", {"fg": "#ff8800"}),
    )
    theme_core.preview_theme("dark", preview)
    try:
        rows = _palette_preview_rows("dark", 60)
    finally:
        theme_core.clear_theme_preview("dark")
    accent_row = next(row for row in rows if row and row[0].text.startswith("accent"))
    value_text = accent_row[-1].text.strip()
    assert value_text == "#ff8800"
    assert "\x1b" not in value_text


def test_parse_color_text_accepts_index_and_hex():
    assert theme_core.parse_color_text("45") == 45
    assert theme_core.parse_color_text(" 0 ") == 0
    assert theme_core.parse_color_text("#FF8800") == TrueColor(255, 136, 0)
    assert theme_core.parse_color_text("ff8800") == TrueColor(255, 136, 0)
    assert theme_core.parse_color_text("123456") == TrueColor(0x12, 0x34, 0x56)
    assert theme_core.parse_color_text("256") is None
    assert theme_core.parse_color_text("#12345") is None
    assert theme_core.parse_color_text("") is None
    assert theme_core.parse_color_text("zzzzzz") is None


def test_format_color_and_color_to_spec():
    assert theme_core.format_color(45) == "45"
    assert theme_core.format_color(TrueColor(255, 136, 0)) == "#ff8800"
    assert theme_core.format_color(None) == "-"
    assert theme_core.color_to_spec(True) is None
    assert theme_core.color_to_spec(300) is None
    assert theme_core.color_to_spec(TrueColor(1, 2, 3)) == "#010203"


def test_preview_theme_overrides_resolve_and_clear_restores(monkeypatch):
    original = theme_core.ThemeRegistry.resolve("dark")
    preview = theme_core.palette_from_spec(_spec_with("accent", {"fg": 123, "bold": True}))
    theme_core.preview_theme("dark", preview)
    try:
        assert theme_core.ThemeRegistry.resolve("dark") is preview
    finally:
        theme_core.clear_theme_preview("dark")
    assert theme_core.ThemeRegistry.resolve("dark") == original


def test_save_custom_theme_persists_and_registers(monkeypatch):
    rc: dict = {}
    writes: list = []

    def fake_get_rc():
        return rc

    def fake_update_config(key, value, *, persist=True):
        writes.append((key, value, persist))
        rc[key] = value
        return True

    monkeypatch.setattr("src.config.loader.get_rc", fake_get_rc)
    monkeypatch.setattr("src.config.loader.update_config", fake_update_config)
    spec = _spec_with("accent", {"fg": "#ff8800", "bold": True})
    try:
        assert theme_core.save_custom_theme("custom-edit", spec) is True
        assert writes and writes[-1][0] == "custom_themes"
        assert writes[-1][2] is True
        assert "custom-edit" in rc["custom_themes"]
        assert "custom-edit" in theme_core.ThemeRegistry.names()
        palette = theme_core.ThemeRegistry.resolve("custom-edit")
        assert palette.accent == Style(fg=TrueColor.from_hex("ff8800"), bold=True)
    finally:
        theme_core.unregister_theme("custom-edit")
        theme_core._invalidate_palette_cache()


def test_save_custom_theme_rejects_invalid_inputs(monkeypatch):
    monkeypatch.setattr("src.config.loader.get_rc", lambda: {})
    monkeypatch.setattr(
        "src.config.loader.update_config",
        lambda key, value, *, persist=True: True,
    )
    assert theme_core.save_custom_theme("", {"accent": {"fg": 1}}) is False
    assert theme_core.save_custom_theme("bad name", {"accent": {"fg": 1}}) is False
    assert theme_core.save_custom_theme("name", "not-a-dict") is False


def test_save_custom_theme_reports_write_failure(monkeypatch):
    monkeypatch.setattr("src.config.loader.get_rc", lambda: {})
    monkeypatch.setattr(
        "src.config.loader.update_config",
        lambda key, value, *, persist=True: False,
    )
    assert theme_core.save_custom_theme("custom-fail", {"accent": {"fg": 1}}) is False
    assert "custom-fail" not in theme_core.ThemeRegistry.names()


def test_load_custom_themes_registers_and_undo():
    spec = _spec_with("accent", {"fg": "#010203"})
    undo = theme_core.load_custom_themes({"custom-load": spec})
    try:
        assert "custom-load" in theme_core.ThemeRegistry.names()
        assert theme_core.ThemeRegistry.resolve("custom-load").accent == Style(
            fg=TrueColor(1, 2, 3),
        )
    finally:
        undo()
    assert "custom-load" not in theme_core.ThemeRegistry.names()


def test_validate_rc_sanitizes_custom_themes():
    rc = _validate_rc({
        "custom_themes": {
            "ok": {"accent": {"fg": 45}, "bad": "not-dict"},
            "": {"accent": {"fg": 1}},
            "empty": {"accent": "not-dict"},
            "notdict": "x",
            " padded ": {"accent": {"fg": 2}},
        },
    })
    cleaned = rc["custom_themes"]
    assert set(cleaned) == {"ok", "padded"}
    assert cleaned["ok"] == {"accent": {"fg": 45}}
    assert cleaned["padded"] == {"accent": {"fg": 2}}

    rc_bad = _validate_rc({"custom_themes": []})
    assert rc_bad["custom_themes"] == {}


def test_custom_themes_config_key_registered():
    from src.config.defaults import CONFIG_KEYS, DEFAULTS

    assert DEFAULTS["custom_themes"] == {}
    assert CONFIG_KEYS["CUSTOM_THEMES"]["rc_path"] == ("custom_themes",)
    assert CONFIG_KEYS["CUSTOM_THEMES"]["type"] is dict
