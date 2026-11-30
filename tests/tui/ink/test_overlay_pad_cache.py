"""浮窗补白行缓存（2026-11-30 ui 渲染审查修复）。

窗口矩形内的行补满终端宽度是为避免 EL 清行闪烁；缓存让「同一底层 Line +
同宽度」的补白行跨帧复用（行级 diff 身份短路，覆盖区域不再每帧整行重写）。
"""

from __future__ import annotations

from src.tui.ink.components import _pad_line_cached
from src.tui.ink.output import Line


def test_pad_line_cached_reuses_same_line_object() -> None:
    prev: dict = {}
    new: dict = {}
    line = Line.of("ab")
    first = _pad_line_cached(prev, new, line, 10)
    assert first.width == 10
    assert first is not line

    prev, new = new, {}
    second = _pad_line_cached(prev, new, line, 10)
    assert second is first, "同一底层行 + 同宽度应复用 padded Line"


def test_pad_line_cached_misses_on_different_line_or_width() -> None:
    prev: dict = {}
    new: dict = {}
    first = _pad_line_cached(prev, new, Line.of("ab"), 10)

    prev, new = new, {}
    # 不同 Line 对象（内容相同也不复用——身份是 diff 短路语义）。
    other = _pad_line_cached(prev, new, Line.of("ab"), 10)
    assert other is not first

    prev, new = new, {}
    wider = _pad_line_cached(prev, new, Line.of("ab"), 12)
    assert wider is not other
    assert wider.width == 12
