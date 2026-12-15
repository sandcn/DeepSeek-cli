"""TUI 流式预览实时刷新回归（预览快照稳定 + 滑窗复用）。

1. 未闭合段落预览每帧必须反映最新内容：渲染器快照与内部可变列表分离后，
   TUI 才能按 ``preview_lines`` 引用变化刷新（修复前第三帧仍停在前两行，
   单行格式流式时停在旧的未闭合标记文本）。
2. ``_block_styled_lines`` 的预览头部滑窗复用必须跳过正确位置
   （修复前 ``skip = reuse_end`` 多跳过 ``drop`` 行，滑窗预览少渲染行、
   ids 与行错位）。
"""

from __future__ import annotations

from src.renderer.ansi.helpers import AnsiLine
from src.tui._const import ContentCmd
from src.tui.app.apply import apply_cmd
from src.tui.app.app import build_app_element
from src.tui.app.chat_view import _block_styled_lines
from src.tui.app.model import AppModel, ChatBlock
from src.tui.ink._render_api import renderToString
from src.tui.ink.helpers import strip_ansi

_WIDTH = 80


def _render_text(model) -> str:
    rendered = renderToString(build_app_element(model, _WIDTH), {"columns": _WIDTH})
    return strip_ansi(rendered)


def test_live_preview_updates_each_frame_for_multiline_paragraph() -> None:
    model = AppModel()
    model.width = _WIDTH
    for line in ("para a", "para b", "para c"):
        apply_cmd(model, ContentCmd(text=line + "\n"))
        rendered = _render_text(model)
        assert line in rendered, (line, rendered)


def test_live_preview_updates_single_line_format_progress() -> None:
    model = AppModel()
    model.width = _WIDTH
    apply_cmd(model, ContentCmd(text="hello **wor"))
    assert "hello **wor" in _render_text(model)

    apply_cmd(model, ContentCmd(text="ld** again"))
    rendered = _render_text(model)
    assert "hello world again" in rendered


def test_preview_sliding_window_reuses_without_dropping_rows() -> None:
    block = ChatBlock("content")
    block.preview_lines = [AnsiLine.of(f"line{i}") for i in range(201)]
    rows1, ids1 = _block_styled_lines(block, 0, _WIDTH, with_ids=True)
    assert len(rows1) == 201
    assert len(ids1) == 201

    prev = block.preview_lines
    block.preview_lines = prev[1:] + [AnsiLine.of("tail")]
    rows2, ids2 = _block_styled_lines(block, 0, _WIDTH, with_ids=True)
    texts = ["".join(r.text for r in row) for row in rows2]
    assert len(rows2) == 201
    assert len(ids2) == 201
    assert texts[0] == "line1"
    assert texts[-2] == "line200"
    assert texts[-1] == "tail"
