"""终端宽度改变：整篇全量刷新所有历史消息（2026-12-01 用户需求）。

需求：终端宽度变化后，全部历史消息必须按新宽度重新渲染并重新上屏——不能
只重绘可见视口（文档末 ``height`` 行），否则屏幕上方的历史消息停留在旧宽度
内容；也不能依赖终端自身的 reflow（表格/代码块等定宽结构由
``reflow_committed`` 按新宽度重建，必须整篇重写才会反映到屏幕上）。

实现口径：宽度变化置 ``_resize_pending`` → 渲染帧消费后
``reset(full=True)``：先清屏（ED2，不清 scrollback）再**整篇写入全部文档
行**；超出屏幕高度的行由终端自然滚入 scrollback，屏幕最终显示文档末
``height`` 行（底部锚定）。高度**单独**变化仍只重绘可见视口，见
``test_height_only_resize_viewport.py``。

验证口径：宽度变化那一帧的输出必须包含**全部**文档行（不只末 height 行），
并把该帧输出喂给新尺寸的 pyte 屏幕后，屏幕内容等于文档末 height 行。
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from src.tui._config import TuiConfig
from src.tui._screen import TerminalWidthCache
from src.tui.ink import Box, Text, h
from src.tui.ink.session import InkSession


def _tree(count: int):
    lines = [h(Text, None, f"L{i:02d}") for i in range(count)]
    return h(Box, {"flexDirection": "column"}, lines)


def _doc(count: int) -> list[str]:
    return [f"L{i:02d}" for i in range(count)]


def _expected_screen(texts: list[str], height: int) -> list[str]:
    """底部对齐：文档末 height 行，上方补空行。"""
    out = [""] * height
    tail = texts[-height:]
    out[height - len(tail):] = tail
    return out


class _Harness:
    """InkSession + 可改尺寸的宽度缓存 + 独立 pyte 屏幕。"""

    def __init__(self, *, doc_lines: int, width: int = 40, height: int = 20) -> None:
        pyte = pytest.importorskip("pyte")
        self._pyte = pyte
        self.doc_lines = doc_lines
        self.width = width
        self.height = height
        self.reflows: list[int] = []
        model = SimpleNamespace(width=width)
        model.reflow_committed = self.reflows.append
        self.cache = TerminalWidthCache(ttl=60)
        self.cache.set_dimensions(width, height)
        self.stream = io.StringIO()
        self.session = InkSession(
            model=model,
            build_tree=lambda _m, _w: _tree(self.doc_lines),
            width_cache=self.cache,
            config=TuiConfig.defaults(),
            stream=self.stream,
        )
        self.screen = pyte.Screen(width, height)
        self.render()  # 首帧（不清屏，建立基准）

    def _screen(self, width: int, height: int):
        return self._pyte.Screen(width, height)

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

    def resize(self, *, width: int | None = None,
               height: int | None = None) -> tuple[str, list[str]]:
        """改尺寸并渲染一帧；返回 ``(该帧输出, 新屏幕上的可见内容)``。"""
        if width is not None:
            self.width = width
        if height is not None:
            self.height = height
        self.cache.set_dimensions(self.width, self.height)
        data = self.render()
        if not data:
            return data, self.lines()
        # 自足性检查：只看本帧输出，新屏幕（新尺寸）重建可见内容。
        fresh = self._screen(self.width, self.height)
        self._pyte.Stream(fresh).feed(data)
        self.screen = fresh
        return data, [line.rstrip() for line in fresh.display]

    def lines(self) -> list[str]:
        return [line.rstrip() for line in self.screen.display]


# ── 1. 宽度变化：全部历史行都重新写入（不只末 height 行） ──


def test_width_change_repaints_all_history_lines() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    assert h_.lines() == _doc(30)[-20:], "首帧：屏幕只显示文档末 20 行"

    data, visible = h_.resize(width=20)

    assert "\x1b[2J" in data, "整篇重写仍需清屏，避免旧宽度内容残留"
    assert data.count("\n") == len(_doc(30)) - 1, (
        f"宽度变化应整篇重写全部 30 行，实际 {data.count(chr(10)) + 1} 行"
    )
    for text in _doc(30):
        assert text in data, f"历史行 {text} 必须按新宽度重新上屏"
    assert visible == _expected_screen(_doc(30), 20), "屏幕仍是文档末 20 行（底部锚定）"


# ── 2. 宽度 + 高度同时变化：仍整篇重写全部历史 ─────────────


def test_width_and_height_change_repaints_all_history_lines() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)

    data, visible = h_.resize(width=24, height=15)

    assert data.count("\n") == len(_doc(30)) - 1, (
        f"宽高同时变化应整篇重写全部 30 行，实际 {data.count(chr(10)) + 1} 行"
    )
    assert "L00" in data, "宽度变化时视口外的历史行也必须重写"
    assert visible == _expected_screen(_doc(30), 15), "屏幕为新尺寸下的文档末 15 行"


# ── 3. 文档矮于视口：宽度变化写全部行（底部锚定） ──────────


def test_short_document_width_change_writes_all_lines() -> None:
    h_ = _Harness(doc_lines=5, width=40, height=20)

    data, visible = h_.resize(width=20)

    assert data.count("\n") == 4, "矮文档只写 5 行（不补空白行）"
    assert visible == _expected_screen(_doc(5), 20), "文档底部仍贴视口底部"


# ── 4. 宽度变化走 reset(full=True)（不是视口裁剪） ─────────


def test_width_change_resets_full_not_viewport_only() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    calls: list[dict] = []
    original = h_.session._ink_renderer.reset

    def _spy(*args, **kwargs):
        calls.append({"args": args, "kwargs": dict(kwargs)})
        return original(*args, **kwargs)

    h_.session._ink_renderer.reset = _spy
    h_.resize(width=20)

    assert calls, "宽度变化必须重置渲染器"
    assert calls[-1]["kwargs"].get("full") is True, (
        f"宽度变化须整篇全量重写（reset(full=True)），实际 {calls[-1]}"
    )
    assert calls[-1]["kwargs"].get("viewport_only") in (None, False)
    assert h_.session._resize_pending is False, "标志应被本帧消费"


# ── 5. 宽度变化把新宽度传给 reflow_committed（历史内容重排） ──


def test_width_change_propagates_new_width_to_reflow() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    h_.reflows.clear()

    h_.resize(width=20)

    assert h_.reflows == [20], "宽度变化必须按新宽度重排已提交历史（reflow_committed）"


# ── 6. 整篇重写后的增量帧仍正常（记账与新文档一致） ───────


def test_incremental_frame_after_width_repaint() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    h_.resize(width=20)

    # 追加一行（文档 31 行）：走增量路径，只写变化的可见行。
    h_.doc_lines = 31
    h_.session._build_tree = lambda _m, _w: _tree(31)
    data = h_.render()

    assert "L00" not in data, "增量帧不得重写历史行"
    assert h_.lines() == _doc(31)[-20:], "增量帧后屏幕仍是文档末 20 行"


# ── 7. 渲染器状态：整篇重写后记账与完整文档一致 ────────────


def test_renderer_state_after_width_repaint() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)

    h_.resize(width=20)

    renderer = h_.session._ink_renderer
    assert renderer._width == 20
    assert renderer._buf_h == 30, "整篇写入后物理缓冲 = 文档行数（末 height 行在屏幕）"
    assert renderer.prev_frame is not None
    assert renderer.prev_frame.height == 30, "prev 是完整文档帧（增量 diff 基准）"
    assert renderer.cursor_row == 20, "光标停在屏幕最后一行（底部锚定）"


# ── 8. 整篇重写后的多次增长/缩短仍正确（记账与完整文档一致） ──


def test_growth_and_shrink_after_width_repaint() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    h_.resize(width=20)

    for count in (32, 25, 45, 20):
        h_.doc_lines = count
        h_.session._build_tree = lambda _m, _w, c=count: _tree(c)
        h_.render()
        assert h_.lines() == _doc(count)[-20:], f"doc={count}"
