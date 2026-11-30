"""流式末行 spinner 宽度回归：不得为放置 spinner 截掉行末内容。

修复前 ``chat_view._with_stream_indicator`` 无条件把末行截断到
``width - 1`` 再追加 spinner：末行恰好满宽时截掉 1 列——CJK 字符宽 2 被整字
删除，正在输出的最后一个字被 spinner 顶掉（用户看到行末少字/字被替换）。

修复后：内容宽 + spinner 宽超过布局宽度时**保留完整内容、不追加 spinner**
（内容优先；下一帧内容换行后 spinner 自然恢复）；未满宽时保持原行为
（截断到预算 + 追加 spinner，行宽恒 ``<= width``）。
"""

from __future__ import annotations

from src.tui.app.chat_view import _with_stream_indicator
from src.tui.ink import StyledRun


def _text(runs) -> str:
    return "".join(run.text for run in runs)


def _width(runs) -> int:
    return sum(run.width for run in runs)


def test_full_width_cjk_line_keeps_all_content() -> None:
    """满宽（40 列）行：不截断内容，末字不丢（修复前丢最后一个汉字）。"""
    line = "中" * 20  # 显示宽度 40
    out = _with_stream_indicator([StyledRun(line, None)], 40, "\u2826")
    assert _text(out) == line
    assert _width(out) <= 40


def test_full_width_ascii_line_keeps_all_content() -> None:
    line = "a" * 40
    out = _with_stream_indicator([StyledRun(line, None)], 40, "\u2826")
    assert _text(out) == line
    assert _width(out) <= 40


def test_line_with_one_spare_column_appends_spinner() -> None:
    """恰好留 1 列：追加 spinner 且不截断。"""
    line = "中" * 19  # 38 列 + spinner 1 列 = 39 <= 40
    out = _with_stream_indicator([StyledRun(line, None)], 40, "\u2826")
    assert _text(out) == line + "\u2826"
    assert _width(out) <= 40


def test_short_line_appends_spinner() -> None:
    out = _with_stream_indicator([StyledRun("hello", None)], 20, "\u2826")
    assert _text(out) == "hello\u2826"
    assert _width(out) <= 20


def test_overwide_line_is_not_truncated_when_spinner_cannot_fit() -> None:
    """超宽行（历史遗留）同样内容优先：不截断、不追加 spinner。"""
    line = "中" * 25  # 50 列 > 40
    out = _with_stream_indicator([StyledRun(line, None)], 40, "\u2826")
    assert _text(out) == line


def test_zero_width_returns_original_list() -> None:
    """``width<=0``（无截断基准）保持原行、零附加。"""
    runs = [StyledRun("abc", None)]
    assert _with_stream_indicator(runs, 0, "\u2826") is runs


def test_empty_spinner_returns_original_list() -> None:
    runs = [StyledRun("abc", None)]
    assert _with_stream_indicator(runs, 20, "") is runs
