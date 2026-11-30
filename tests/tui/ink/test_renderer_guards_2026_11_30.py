"""渲染器守卫回归（2026-11-30 ui 渲染审查修复）。

覆盖：
  1. 空帧（``full_clear`` / ``reset(full=False)``）后的首帧**底部锚定**
     （修复前走增量平移快路径，文档从屏幕顶部开始、底栏悬空）；
  2. 真实光标被外部移动（``goto_bottom`` / ``set_height`` / ``full_clear``）
     后 ``_placed_cursor`` 缓存失效，下一次 ``place_cursor`` 必须真实写终端；
  3. 渲染器所有写终端段经注入的 ``write_lock`` 互斥（与 OutputConsumer
     直写共用同一把 render_lock，防帧序列被外来行插入）。
"""

from __future__ import annotations

import io
from contextlib import contextmanager

import pytest

from src.tui.ink.output import Frame, Line
from src.tui.ink.renderer import InkRenderer


def _frame(texts: list[str]) -> Frame:
    return Frame([Line.of(t) for t in texts])


def _screen_output(renderer: InkRenderer, stream: io.StringIO):
    pyte = pytest.importorskip("pyte")
    screen = pyte.Screen(renderer._width or 20, renderer._height or 6)
    pyte.Stream(screen).feed(stream.getvalue())
    return [line.rstrip() for line in screen.display]


def test_empty_frame_then_render_is_bottom_anchored() -> None:
    """空帧后首帧必须全量底部锚定（不是顶部逐行追加）。"""
    stream = io.StringIO()
    renderer = InkRenderer(stream=stream, height=6)
    renderer.set_width(20)
    renderer.render(_frame(["A", "B"]))
    renderer.render(Frame([]))  # 等价 full_clear 后的软重置状态（空帧）
    stream.seek(0)
    stream.truncate(0)
    renderer.render(_frame(["X"]))

    lines = _screen_output(renderer, stream)
    assert lines == ["", "", "", "", "", "X"], lines


def test_goto_bottom_invalidates_placed_cursor() -> None:
    stream = io.StringIO()
    renderer = InkRenderer(stream=stream, height=6)
    renderer.set_width(10)
    renderer.render(_frame(["A", "B"]))

    renderer.place_cursor(3, 1)
    stream.seek(0)
    stream.truncate(0)
    renderer.place_cursor(3, 1)
    assert stream.getvalue() == "", "相同目标应命中缓存、零写入"

    renderer.goto_bottom(6)
    assert renderer._placed_cursor is None
    stream.seek(0)
    stream.truncate(0)
    renderer.place_cursor(3, 1)
    assert stream.getvalue() != "", "真实光标被移动后必须重新定位"


def test_set_height_and_full_clear_invalidate_placed_cursor() -> None:
    stream = io.StringIO()
    renderer = InkRenderer(stream=stream, height=6)
    renderer.set_width(10)
    renderer.render(_frame(["A", "B"]))
    renderer.place_cursor(3, 1)
    assert renderer._placed_cursor is not None

    renderer.set_height(5)
    assert renderer._placed_cursor is None

    renderer.place_cursor(3, 1)
    renderer.full_clear()
    assert renderer._placed_cursor is None


def test_renderer_write_segments_hold_injected_lock() -> None:
    """所有写终端段都在注入锁内（与 OutputConsumer 共用 render_lock）。"""
    state = {"depth": 0}

    class _CheckedStream(io.StringIO):
        def write(self, text: str) -> int:  # noqa: D401 - 测试桩
            assert state["depth"] > 0, "渲染器在锁外写终端"
            return super().write(text)

    @contextmanager
    def _lock(timeout: float = 1.0, name: str = "render"):
        state["depth"] += 1
        try:
            yield True
        finally:
            state["depth"] -= 1

    renderer = InkRenderer(stream=_CheckedStream(), height=4, write_lock=_lock)
    renderer.set_width(10)
    renderer.render(_frame(["A"]))
    renderer.set_cursor_visible(True)
    renderer.place_cursor(1, 1)
    renderer.full_clear()
    renderer.emit_error_line("boom")
    assert state["depth"] == 0
