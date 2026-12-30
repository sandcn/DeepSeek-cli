"""Ctrl+L：像终端尺寸变化一样重新渲染所有 TUI（2026-12-31 用户需求）。

需求口径：按 Ctrl+L 不再清空聊天内容，而是与终端尺寸变化走**同一路径** ——
``reset(full=True)`` 清屏 + 按当前宽度整篇重写全部文档行（聊天区 / 浮窗 /
下屏 / 全屏视图 / 子代理面板等全部 TUI 内容重新上屏）、通知 ``useWindowSize``
订阅者重渲染、resync 输出历史内容行基线；会话消息与模型显示状态保留
（不调用 ``model.reset_display``）。

验证口径：与原宽度变化测试（``test_width_change_full_repaint.py``）相同的
pyte 屏幕驱动——Ctrl+L 那一帧输出必须包含清屏序列（ED2）与**全部**文档行，
喂给 pyte 屏幕后可见内容等于文档末 ``height`` 行；另外覆盖「不清空内容」、
「通知窗口尺寸订阅者」、「resync 内容行基线」、「标志被本帧消费」以及
「Ctrl+L 按键经 InputDispatcher 分发（生成中也可用）」。
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from src.tui._config import TuiConfig
from src.tui._input_dispatcher import InputDispatcher
from src.tui._screen import TerminalWidthCache
from src.tui.ink import Box, Text, h
from src.tui.ink import _session_frame_mixin as frame_mixin
from src.tui.ink.session import InkSession


def _tree(count: int):
    lines = [h(Text, None, f"L{i:02d}") for i in range(count)]
    return h(Box, {"flexDirection": "column"}, lines)


def _doc(count: int) -> list[str]:
    return [f"L{i:02d}" for i in range(count)]


class _Harness:
    """InkSession + 固定尺寸宽度缓存 + 独立 pyte 屏幕（render 线程未运行）。"""

    def __init__(
        self, *, doc_lines: int = 30, width: int = 40, height: int = 20,
    ) -> None:
        pyte = pytest.importorskip("pyte")
        self._pyte = pyte
        self.doc_lines = doc_lines
        self.width = width
        self.height = height
        self.reflows: list[int] = []
        self.reset_display_calls = 0
        model = SimpleNamespace(width=width)
        model.reflow_committed = self.reflows.append

        def _reset_display() -> None:
            self.reset_display_calls += 1

        model.reset_display = _reset_display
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
        self.render()  # 首帧（建立宽度/高度基准，不清屏）

    def _drain(self) -> str:
        data = self.stream.getvalue()
        self.stream.seek(0)
        self.stream.truncate(0)
        if data:
            self._pyte.Stream(self.screen).feed(data)
        return data

    def render(self) -> str:
        self.session._dirty = True
        self.session._idle_ok = False
        self.session._render_frame()
        return self._drain()

    def ctrl_l(self) -> tuple[str, list[str]]:
        """按 Ctrl+L（render 线程未运行 → 同步渲染一帧）；返回该帧输出与屏幕。"""
        self.session.clear_screen()
        data = self._drain()
        return data, [line.rstrip() for line in self.screen.display]

    def lines(self) -> list[str]:
        return [line.rstrip() for line in self.screen.display]


# ── 1. Ctrl+L：清屏 + 整篇重写全部文档行（与宽度变化同一路径） ──


def test_ctrl_l_repaints_all_lines_like_resize() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    assert h_.lines() == _doc(30)[-20:], "首帧：屏幕只显示文档末 20 行"

    data, visible = h_.ctrl_l()

    assert "\x1b[2J" in data, "全量重绘前先清屏（ED2，不清 scrollback）"
    assert data.count("\n") == len(_doc(30)) - 1, (
        f"Ctrl+L 应整篇重写全部 30 行，实际 {data.count(chr(10)) + 1} 行"
    )
    for text in _doc(30):
        assert text in data, f"全部 TUI 内容行 {text} 必须重新上屏"
    assert visible == _doc(30)[-20:], "屏幕仍是文档末 20 行（底部锚定）"


# ── 2. Ctrl+L 不清空聊天内容（不调用 reset_display） ──────────


def test_ctrl_l_keeps_display_content() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)

    h_.ctrl_l()

    assert h_.reset_display_calls == 0, "Ctrl+L 不再清空模型显示状态"
    assert h_.lines() == _doc(30)[-20:], "重绘后内容仍在屏幕上"


# ── 3. Ctrl+L 走 reset(full=True)（整篇重写，不是视口裁剪） ──


def test_ctrl_l_resets_full_and_consumes_flag() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    calls: list[dict] = []
    original = h_.session._ink_renderer.reset

    def _spy(*args, **kwargs):
        calls.append({"args": args, "kwargs": dict(kwargs)})
        return original(*args, **kwargs)

    h_.session._ink_renderer.reset = _spy
    h_.ctrl_l()

    assert calls, "Ctrl+L 必须重置渲染器"
    assert calls[-1]["kwargs"].get("full") is True, (
        f"Ctrl+L 须整篇全量重写（reset(full=True)），实际 {calls[-1]}"
    )
    assert calls[-1]["kwargs"].get("viewport_only") in (None, False)
    assert h_.session._force_repaint_pending is False, "标志应被本帧消费"
    assert h_.session._resize_pending is False, "不得走宽度变化触发源"


# ── 4. Ctrl+L 通知 useWindowSize 订阅者重渲染（所有 TUI 一起重画） ──


def test_ctrl_l_notifies_window_size_subscribers() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    calls: list = []
    original = frame_mixin._hooks._notify_window_size

    def _spy(ctx=None):
        calls.append(ctx)
        return original(ctx=ctx)

    frame_mixin._hooks._notify_window_size = _spy
    try:
        h_.ctrl_l()
    finally:
        frame_mixin._hooks._notify_window_size = original

    assert len(calls) == 1, "Ctrl+L 像尺寸变化一样通知组件侧窗口尺寸订阅者"


# ── 5. Ctrl+L resync 输出历史内容行基线（整篇重写重建行号空间） ──


def test_ctrl_l_resyncs_content_line_baseline() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    flashes: list[bool] = []
    original = h_.session._ink_renderer.set_content_line_count

    def _spy(count, *, start=None, resync=False):
        flashes.append(bool(resync))
        return original(count, start=start, resync=resync)

    h_.session._ink_renderer.set_content_line_count = _spy
    h_.ctrl_l()

    assert flashes and flashes[-1] is True, (
        "Ctrl+L 全量重写须按尺寸变化同等 resync 内容行基线"
    )


# ── 6. Ctrl+L 整篇重写后的增量帧仍正常（记账与新文档一致） ──


def test_incremental_frame_after_ctrl_l() -> None:
    h_ = _Harness(doc_lines=30, width=40, height=20)
    h_.ctrl_l()

    h_.doc_lines = 31
    h_.session._build_tree = lambda _m, _w: _tree(31)
    data = h_.render()

    assert "L00" not in data, "增量帧不得重写历史行"
    assert h_.lines() == _doc(31)[-20:], "增量帧后屏幕仍是文档末 20 行"


# ── 7. Ctrl+L 按键经 InputDispatcher 分发（生成中也可触发） ──


class _StubDispatcher(InputDispatcher):
    """绕过真实 I/O 依赖的最小分发器（只测 Ctrl+L 回调分发）。"""

    def __init__(self, *, active: bool = False) -> None:
        self._clear_screen_callback = None
        self._active_status_fn = lambda: active
        self._input_hook_router = None


def test_ctrl_l_key_triggers_callback_while_streaming() -> None:
    called: list[int] = []
    dispatcher = _StubDispatcher(active=True)  # 生成中
    dispatcher.set_clear_screen_callback(lambda: called.append(1))

    dispatcher._handle_ctrl_key("\x0c")

    assert called == [1], (
        "Ctrl+L 像终端尺寸变化一样在生成中也可用（不再有流式保护）"
    )


def test_ctrl_l_key_without_callback_is_noop() -> None:
    dispatcher = _StubDispatcher()
    dispatcher._handle_ctrl_key("\x0c")  # 未注入回调：不抛异常


def test_ctrl_l_byte_decoded_to_ctrl_key_and_dispatched() -> None:
    """端到端解析路径：0x0c 字节 → ctrl_key 事件 → 分发 → clear_screen 回调。"""
    from src.tui._input_parser import InputParser

    event = InputParser._decode_control_char(0x0c)
    assert event is not None and event.kind == "ctrl_key"
    assert event.char == "\x0c"
    called: list[int] = []
    dispatcher = _StubDispatcher()
    dispatcher.set_clear_screen_callback(lambda: called.append(1))

    dispatcher._dispatch_key_event(event)

    assert called == [1]
