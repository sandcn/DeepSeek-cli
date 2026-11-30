"""East Asian Ambiguous 宽度策略（2026-11-30 ui 渲染审查修复）。

背景：ambiguous 字符在部分终端/CJK locale 下按 2 列渲染，项目此前一律按 1
列计算——「恰好填满宽度」的行超宽 wrap，渲染器行号错位。策略默认 1（保持
既有行为），可显式/自动探测设为 2；切换后单字符缓存必须失效。
"""

from __future__ import annotations

import pytest

from src._text_width import (
    char_width,
    cluster_width,
    configure_width_policy,
    detect_ambiguous_width,
    get_ambiguous_width,
    get_vs16_wide,
    needs_grapheme_clusters,
    set_ambiguous_width,
    set_vs16_wide,
    string_width,
)


@pytest.fixture(autouse=True)
def _restore_width_policy():
    yield
    set_ambiguous_width(1)
    set_vs16_wide(False)


def test_default_is_narrow() -> None:
    assert get_ambiguous_width() == 1
    assert char_width("\u00b7") == 1  # ·
    assert char_width("\u25c7") == 1  # ◇
    assert char_width("\u2588") == 1  # █


def test_set_wide_updates_width_and_cache() -> None:
    # 先预热缓存（1 列），再切 2 列——必须重新计算。
    assert char_width("\u00b7") == 1
    set_ambiguous_width(2)
    assert get_ambiguous_width() == 2
    assert char_width("\u00b7") == 2
    assert char_width("\u25c7") == 2
    assert string_width("\u00b7\u25c7") == 4
    # 非 ambiguous（U+2591 ░ 不在 WIDE_EASTASIAN 表）仍为 1。
    assert char_width("\u2591") == 1


def test_configure_width_policy_values() -> None:
    assert configure_width_policy("1") == 1
    assert char_width("\u00b7") == 1
    assert configure_width_policy("2") == 2
    assert char_width("\u00b7") == 2
    # auto 不崩溃，返回 1/2（由终端/libc 决定）。
    assert configure_width_policy("auto") in (1, 2)
    # 非法值回退 auto（不抛异常）。
    assert configure_width_policy("bogus") in (1, 2)
    assert detect_ambiguous_width() in (1, 2)


def test_vs16_policy_defaults_narrow() -> None:
    text = "\u2764\ufe0f"  # ❤️（HEAVY BLACK HEART + VS16）
    assert get_vs16_wide() is False
    assert needs_grapheme_clusters(text) is False
    assert cluster_width(text) == 1
    assert string_width(text) == 1


def test_vs16_policy_wide() -> None:
    text = "\u2764\ufe0f"
    set_vs16_wide(True)
    assert get_vs16_wide() is True
    # 策略开启 → 含 VS16 的文本按字形簇测宽，emoji 呈现按 2 列。
    assert needs_grapheme_clusters(text) is True
    assert cluster_width(text) == 2
    assert string_width(text) == 2
    # 非 emoji 基字符 + VS16 不受影响（仍是 1 列）。
    assert cluster_width("a\ufe0f") == 1
    set_vs16_wide(False)
    assert string_width(text) == 1
