"""TUI 流式指示回归：预览阶段行尾 spinner + 已提交角色头 spinner 刷新。

1. 回答内容全部处于未闭合段落预览（``block.lines`` 为空、``preview_lines``
   非空）时，末行同样追加流式 spinner（修复前要求 ``len(block.lines) > 0``
   → 首段预览期间无 spinner）。
2. 流式块首次增量提交后，角色头行进入 ``committed_lines``（静态）——
   ``AppModel.refresh_streaming_role_headers()`` 按 live 态刷新 spinner /
   呼吸色；块关闭后恢复静态 ``▍💬 回答``。
"""

from __future__ import annotations

from src.tui._const import ContentCmd, PhaseDoneCmd
from src.tui.app._fx import SPINNER_FRAMES
from src.tui.app.apply import apply_cmd
from src.tui.app.app import build_app_element
from src.tui.app.model import AppModel
from src.tui.ink._render_api import renderToString
from src.tui.ink.helpers import strip_ansi

_WIDTH = 50


def _render(model) -> str:
    return strip_ansi(
        renderToString(build_app_element(model, _WIDTH), {"columns": _WIDTH})
    )


def test_preview_only_content_shows_trailing_spinner() -> None:
    model = AppModel()
    model.width = _WIDTH
    apply_cmd(model, ContentCmd(text="hello world"))
    assert model.blocks[0].lines == []
    assert model.blocks[0].preview_lines
    rendered = _render(model)
    lines = [ln for ln in rendered.split("\n") if ln.startswith("hello world")]
    assert lines, rendered
    assert lines[0][-1] in SPINNER_FRAMES, lines[0]


def test_committed_role_header_refreshes_spinner_then_restores_static() -> None:
    model = AppModel()
    model.width = _WIDTH
    # 首段 + 空行 + 未闭合第二段：首段增量提交（头行进入 committed_lines）
    apply_cmd(model, ContentCmd(text="hello world\n\nnext"))
    block = model.blocks[0]
    assert block.committed_line_count > 0
    model.refresh_streaming_role_headers()
    header_text = "".join(r.text for r in model.committed_lines[0].runs)
    assert header_text.startswith("\u258d") and "回答" in header_text
    assert any(ch in SPINNER_FRAMES for ch in header_text), header_text

    apply_cmd(model, PhaseDoneCmd(phase="content"))
    closed_header = "".join(r.text for r in model.committed_lines[0].runs)
    assert closed_header == "\u258d\U0001f4ac 回答"


def test_closed_content_header_is_static_in_rendered_screen() -> None:
    model = AppModel()
    model.width = _WIDTH
    apply_cmd(model, ContentCmd(text="hello world\n\nnext"))
    model.refresh_streaming_role_headers()
    apply_cmd(model, PhaseDoneCmd(phase="content"))
    rendered = _render(model)
    assert "\u258d\U0001f4ac 回答" in rendered
