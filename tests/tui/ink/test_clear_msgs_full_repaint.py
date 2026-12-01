"""CLEAR_MSGS（/editmsg、/deitmsg 重放历史）必须整篇全量重写。

需求（2026-12-01，用户报障「editmsg 后还原用户消息，屏幕行数截断要所有的
历史消息全量刷新」）：

  /editmsg（Ctrl+O）确认编辑后，插件先 ``chat_ui.clear_messages()``
  （CLEAR_MSGS）再 ``chat_ui.display_messages(剩余历史)`` 重放。修复前
  CLEAR_MSGS 复用终端尺寸变化（resize）的 ``_resize_pending``，渲染帧统一
  走 ``reset(viewport_only=True)``——清屏后**只写文档末 ``height`` 行**：
  屏幕被「屏幕行数」截断，更早的历史消息不再上屏（清屏已把旧内容抹掉，
  scrollback 只剩清屏前的旧副本）。

修复后 CLEAR_MSGS 置独立的 ``_content_repaint_pending``，渲染帧走
``reset(full=True)`` **整篇全量重写**：全部历史消息重新写入屏幕（超出屏幕
高度的行由终端自然滚入 scrollback）；resize 仍保持视口重绘（见
``test_height_only_resize_viewport.py``）。

验证口径：清屏 + 重写后，本帧输出必须包含**全部**文档行；新屏幕内容等于
文档末 height 行（底部锚定）。
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from src.tui._config import TuiConfig
from src.tui._screen import TerminalWidthCache
from src.tui.ink import Box, Text, h
from src.tui.ink.command import ClearMsgsCmd
from src.tui.ink.session import InkSession


def _tree(count: int):
    lines = [h(Text, None, f"L{i:02d}") for i in range(count)]
    return h(Box, {"flexDirection": "column"}, lines)


def _doc(count: int) -> list[str]:
    return [f"L{i:02d}" for i in range(count)]


class _Harness:
    """InkSession + 可改尺寸的宽度缓存 + 独立 pyte 屏幕。"""

    def __init__(self, *, doc_lines: int = 40, width: int = 40,
                 height: int = 20) -> None:
        pyte = pytest.importorskip("pyte")
        self._pyte = pyte
        self.doc_lines = doc_lines
        self.cache = TerminalWidthCache(ttl=60)
        self.cache.set_dimensions(width, height)
        self.stream = io.StringIO()
        self.session = InkSession(
            model=SimpleNamespace(width=width, reflow_committed=lambda _w: None),
            apply_cmd=lambda _model, _cmd: None,
            build_tree=lambda _m, _w: _tree(self.doc_lines),
            width_cache=self.cache,
            config=TuiConfig.defaults(),
            stream=self.stream,
        )
        self.screen = pyte.Screen(width, height)
        self.render()  # 首帧（建立基准）

    def render(self) -> str:
        self.session._dirty = True
        self.session._idle_ok = False
        self.session._render_frame()
        data = self.stream.getvalue()
        self.stream.seek(0)
        self.stream.truncate(0)
        if data:
            self._pyte.Stream(self.screen).feed(data)
        return data

    def lines(self) -> list[str]:
        return [line.rstrip() for line in self.screen.display]


# ── 1. 标志拆分：CLEAR_MSGS 置内容重放标志，不置 resize 标志 ──


def test_clear_msgs_sets_content_repaint_flag_only() -> None:
    h_ = _Harness()

    h_.session._apply_commands([ClearMsgsCmd()])

    assert h_.session._content_repaint_pending is True, (
        "CLEAR_MSGS 必须置内容重放标志（整篇全量重写）"
    )
    assert h_.session._resize_pending is False, (
        "CLEAR_MSGS 不得复用 resize 标志（视口重绘会按屏幕行数截断历史）"
    )


# ── 2. 全量重写：所有历史行都重新写入（不按屏幕高度截断） ──


def test_clear_msgs_repaints_all_history_lines() -> None:
    h_ = _Harness(doc_lines=40, width=40, height=20)
    assert h_.lines() == _doc(40)[-20:], "首帧：屏幕只显示文档末 20 行"

    # 模拟 /editmsg：清空模型显示后同批重放剩余历史（此处文档同长度）。
    h_.session._apply_commands([ClearMsgsCmd()])
    data = h_.render()

    assert "\x1b[2J" in data, "内容重放仍需清屏，避免旧显示残留"
    assert data.count("\n") == len(_doc(40)) - 1, (
        f"应重写全部 40 行历史，实际 {data.count(chr(10)) + 1} 行"
    )
    for text in _doc(40):
        assert text in data, f"历史行 {text} 必须全量刷新上屏"
    assert h_.lines() == _doc(40)[-20:], "重写后屏幕仍是文档末 20 行（底部锚定）"
    assert h_.session._content_repaint_pending is False, "标志应被本帧消费"


# ── 3. 内容重放优先于 resize：同时置位时整篇重写 ──────────


def test_content_repaint_takes_precedence_over_resize() -> None:
    h_ = _Harness(doc_lines=40, width=40, height=20)

    h_.session._content_repaint_pending = True
    h_.session._resize_pending = True
    data = h_.render()

    assert data.count("\n") == len(_doc(40)) - 1, (
        "内容重放与 resize 同时置位时须整篇全量重写（视口裁剪优先会丢历史行）"
    )
    assert "L00" in data


# ── 4. 内容重放后增量帧仍正常（记账与新文档一致） ─────────


def test_incremental_frame_after_full_repaint() -> None:
    h_ = _Harness(doc_lines=40, width=40, height=20)
    h_.session._apply_commands([ClearMsgsCmd()])
    h_.render()

    # 重放后追加一条新消息（文档 41 行）：走增量路径，只写变化行。
    h_.doc_lines = 41
    data = h_.render()

    assert "L00" not in data, "增量帧不得重写历史行"
    assert h_.lines() == _doc(41)[-20:], "增量帧后屏幕仍是文档末 20 行"
