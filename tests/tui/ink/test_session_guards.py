"""会话层守卫（2026-11-30 ui 渲染审查修复）。

覆盖：
  1. 单会话强制：第二个 InkSession ``start()`` 显式拒绝（修复前仅 warning，
     并存会清屏/光标/输入路由串台）；
  2. 空闲复用兜底：静态界面超过 ``idle_rebuild_interval`` 强制重建一帧
     （防读取外部状态的插件组件永久冻结）；
  3. 固定底栏局部滚动默认关闭：``_fixed_bottom_rows`` 不再注入 DECSTBM
     保留区（滚出内容进入终端 scrollback），开启配置后才返回固定区行数。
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


def test_fixed_bottom_rows_disabled_by_default() -> None:
    session = _make_session()
    # 默认配置：不注入固定区（整屏滚动 → 滚出内容进入 scrollback）。
    assert session._fixed_bottom_rows(20) == 0

    enabled = _make_session()
    enabled._config = TuiConfig.defaults().with_overrides(fixed_bottom_rows=True)
    # 无下屏 fiber → 固定区为 0（真实布局下由 test_float_scroll_reserved 覆盖）。
    assert enabled._fixed_bottom_rows(20) == 0
