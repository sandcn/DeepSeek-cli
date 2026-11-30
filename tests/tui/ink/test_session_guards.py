"""会话层守卫（2026-11-30 ui 渲染审查修复）。

覆盖：
  1. 单会话强制：第二个 InkSession ``start()`` 显式拒绝（修复前仅 warning，
     并存会清屏/光标/输入路由串台）；
  2. 空闲复用兜底：静态界面超过 ``idle_rebuild_interval`` 强制重建一帧
     （防读取外部状态的插件组件永久冻结）；
  3. 固定底栏局部滚动默认开启（2026-12-01）：``_fixed_bottom_rows`` 默认
     返回下屏行数（状态栏/输入区固定、不进入 scrollback）；显式置配置
     ``fixed_bottom_rows=False`` 才回退整屏滚动。
"""

from __future__ import annotations

import queue
import threading
import time
import weakref
from types import SimpleNamespace

import pytest

from src.tui._config import TuiConfig
from src.tui._screen import TerminalWidthCache
from src.tui.ink._session_frame_mixin import _SessionFrameMixin
from src.tui.ink.session import InkSession


def _make_session() -> InkSession:
    cache = TerminalWidthCache(ttl=60)
    cache.set_dimensions(80, 20)
    return InkSession(
        model=SimpleNamespace(width=80, reflow_committed=None),
        build_tree=None,
        width_cache=cache,
        config=TuiConfig.defaults(),
    )


def test_single_session_start_is_enforced(monkeypatch) -> None:
    import src.tui.ink.session as session_mod

    sessions = weakref.WeakSet()
    monkeypatch.setattr(session_mod, "_LIVE_SESSIONS", sessions)
    # 渲染线程阻塞在 Event 上（保持活跃会话的线程存活，模拟真实运行）。
    gate = threading.Event()
    monkeypatch.setattr(InkSession, "_render", lambda self: gate.wait(5))

    first = _make_session()
    second = _make_session()
    try:
        first.start()
        assert first.is_render_running()
        with pytest.raises(RuntimeError):
            second.start()
    finally:
        gate.set()
        first.stop()
        second.stop()


class _DummyIdleSession:
    """``_should_reuse_idle_frame`` 所需的最小状态。"""

    def __init__(self) -> None:
        self._last_frame = object()
        self._last_frame_idle_static = True
        self._idle_ok = True
        self._dirty = False
        self._resize_pending = False
        self._viewport_repaint_pending = False
        self._cmd_queue = queue.Queue()
        self._bottom_redraw_requested = threading.Event()
        self._hook_ctx = None
        self._config = TuiConfig.defaults().with_overrides(
            idle_rebuild_interval=0.05,
        )

    def _float_refresh_due(self) -> bool:
        return False

    def _view_refresh_due(self) -> bool:
        return False


def test_idle_reuse_expires_after_rebuild_interval() -> None:
    dummy = _DummyIdleSession()
    dummy._last_frame_built_at = time.monotonic()
    assert _SessionFrameMixin._should_reuse_idle_frame(dummy, True) is True

    dummy._last_frame_built_at = time.monotonic() - 1.0
    assert _SessionFrameMixin._should_reuse_idle_frame(dummy, True) is False


class _FakeBottomFiber:
    """``_find_bottom_area_fiber`` 识别所需的最小下屏 fiber。"""

    deleted = False
    props = {"dataFloatAnchor": "bottom_area"}

    def __init__(self, y: int = 17) -> None:
        self.layout_box = SimpleNamespace(y=y)


def test_fixed_bottom_rows_enabled_by_default() -> None:
    """固定底栏默认开启：下屏行数注入（状态栏/输入区不进 scrollback）。"""
    session = _make_session()
    session._bottom_area_fiber = _FakeBottomFiber(17)
    assert session._fixed_bottom_rows(20) == 3

    disabled = _make_session()
    disabled._bottom_area_fiber = _FakeBottomFiber(17)
    disabled._config = TuiConfig.defaults().with_overrides(fixed_bottom_rows=False)
    # 显式关闭 → 回退整屏滚动（滚出内容进 scrollback，底栏行会出现在历史中）。
    assert disabled._fixed_bottom_rows(20) == 0
