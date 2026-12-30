"""启动期终端 cbreak 提前进入回归测试（2026-12-30 用户报障）。

用户报障：``python chat.py`` 之后一直按回车，TUI 会出现渲染错乱（重复
banner / 行错位）。

根因：``_bootstrap_runtime`` 里的渲染线程（``_setup_chat_ui`` →
``ChatUIConsumer.start`` → InkSession 渲染循环）先于 ``_setup_monitor``
里的 ``EscapeMonitor.start()`` 启动——从首帧上屏到终端进入 cbreak（关闭
ICANON/ECHO）之间隔着整个会话创建（约 1s）。该窗口内按 Enter 被终端行
规程回显成 ``\\r\\n`` 混进 TUI 输出流：屏幕被额外换行挤动，而渲染器的
屏幕记账不知情 → 后续增量重写落到错误行（重复 banner、内容错位）。

修复：
  1. ``_bootstrap_runtime``：创建 ChatUI（``_setup_chat_ui``，不再启动渲染）
     与 EscapeMonitor 后，先 ``monitor.apply_monitor_settings()`` 进入
     cbreak，再 ``_start_chat_ui()`` 启动渲染线程；
  2. ``EscapeMonitor``：``_old_settings`` / ``_saved_original_settings``
     仅在未保存时捕获——提前进入 cbreak 后 ``start()`` 再次 apply 不得用
     当前 cbreak 快照覆盖原始 cooked 快照（否则退出 / Ctrl+G 外部编辑器
     会「恢复」成 cbreak 而非 cooked/echo）。

覆盖：
  1. ``_setup_chat_ui`` 只创建不启动渲染；``_start_chat_ui`` 才启动；
  2. ``_bootstrap_runtime`` 事件顺序：cbreak 早于渲染线程启动；
  3. 提前 cbreak 后 ``start()`` 不覆盖原始 cooked 快照，
     ``restore_terminal_settings()`` 恢复 cooked/echo。
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from src.api.escape_monitor._monitor import EscapeMonitor
from src.app_loop._loop import InteractiveLoop


# ── 1. UI 创建与启动拆分 ───────────────────────────────


def test_setup_chat_ui_does_not_start_render(monkeypatch):
    from src.app_loop import _ui_factory

    events = []
    fake_ui = SimpleNamespace(
        input=object(),
        start=lambda: events.append("ui.start"),
    )
    monkeypatch.setattr(_ui_factory, "create_chat_ui", lambda: fake_ui)

    loop = InteractiveLoop()
    loop._setup_chat_ui()
    assert loop._chat_ui is fake_ui
    assert events == [], "创建 ChatUI 不得立即启动渲染线程"

    loop._start_chat_ui()
    assert events == ["ui.start"]


# ── 2. 启动顺序：cbreak 早于渲染线程启动 ────────────────


class _FakeQueue:
    def async_consume(self, callback):
        async def _run():
            await asyncio.sleep(0)

        return _run()


class _FakeSession:
    agent = None

    def start_autosave(self):
        return None


@pytest.mark.asyncio
async def test_bootstrap_enters_cbreak_before_starting_render(monkeypatch):
    from src.app_loop import _loop as loop_mod

    events = []
    fake_ui = SimpleNamespace(
        input=object(),
        start=lambda: events.append("ui.start"),
    )
    fake_monitor = SimpleNamespace(
        apply_monitor_settings=lambda: events.append("cbreak"),
    )

    loop = InteractiveLoop()
    monkeypatch.setattr(
        loop, "_setup_chat_ui",
        lambda: (setattr(loop, "_chat_ui", fake_ui), events.append("create_ui")),
    )
    monkeypatch.setattr(
        loop, "_create_monitor",
        lambda: (
            setattr(loop, "_monitor", fake_monitor),
            events.append("create_monitor"),
        ),
    )

    def _fake_session_setup(loaded_data, *, push_splash=True):
        events.append("session")
        return _FakeSession(), SimpleNamespace(model="m")

    monkeypatch.setattr(loop, "_setup_session_and_handlers", _fake_session_setup)
    monkeypatch.setattr(
        loop, "_setup_monitor",
        lambda session, state: events.append("monitor.start"),
    )
    monkeypatch.setattr(loop, "_maybe_prompt_model_setup", lambda session, state: None)
    monkeypatch.setattr(loop_mod, "_create_message_queue", lambda: _FakeQueue())

    await loop._bootstrap_runtime(interactive=True)

    assert events.index("cbreak") < events.index("ui.start"), events
    assert events == [
        "create_ui", "create_monitor", "cbreak", "ui.start",
        "session", "monitor.start",
    ]


# ── 3. EscapeMonitor 原始终端设置快照不被 cbreak 覆盖 ──


class _FakeTermios:
    ICANON = 0x100
    ECHO = 0x8
    TCSADRAIN = 1

    def __init__(self):
        self.cooked = self.ICANON | self.ECHO
        self.flags = self.cooked

    def tcgetattr(self, fd):
        return ["iflag", "oflag", "cflag", self.flags, "ispeed", "ospeed", ["cc"]]

    def tcsetattr(self, fd, when, attrs):
        self.flags = attrs[3]


class _FakeTty:
    def __init__(self, termios_stub):
        self._termios = termios_stub

    def setcbreak(self, fd, when=0):
        attrs = self._termios.tcgetattr(fd)
        attrs[3] = attrs[3] & ~(self._termios.ECHO | self._termios.ICANON)
        self._termios.tcsetattr(fd, when, attrs)


class _FakeInput:
    def __init__(self):
        self.echoes = []

    def reset(self, *a, **k):
        return None

    def load_history(self):
        return None

    def start_io(self):
        return None

    def stop_io(self):
        return None

    def echo(self, text):
        self.echoes.append(text)

    def get_current_text(self):
        return ""

    def flush_stdin_buffer(self, *a, **k):
        return False


def test_early_cbreak_does_not_overwrite_cooked_original(monkeypatch):
    from src.api.escape_monitor import _monitor as mon_mod

    fake_termios = _FakeTermios()
    fake_tty = _FakeTty(fake_termios)
    monkeypatch.setattr(mon_mod, "HAS_TERMIOS", True)
    monkeypatch.setattr(mon_mod, "termios", fake_termios)
    monkeypatch.setattr(mon_mod, "tty", fake_tty)
    monkeypatch.setattr(mon_mod, "termios_lock", lambda: contextlib.nullcontext())
    monkeypatch.setattr(mon_mod.sys, "stdin", SimpleNamespace(fileno=lambda: 0))

    monitor = EscapeMonitor(input_instance=_FakeInput())

    # 模拟 _bootstrap_runtime：渲染线程启动前先进入 cbreak
    monitor.apply_monitor_settings()
    assert fake_termios.flags == 0
    saved_old = list(monitor._old_settings)
    saved_original = list(monitor._saved_original_settings)
    assert saved_old[3] == fake_termios.cooked
    assert saved_original[3] == fake_termios.cooked

    # monitor.start() 再次 apply（此时终端已是 cbreak）：不得覆盖原快照
    monitor.start()
    assert fake_termios.flags == 0
    assert monitor._old_settings == saved_old
    assert monitor._saved_original_settings == saved_original

    # 恢复（退出 / Ctrl+G 外部编辑器）→ 回到 cooked/echo
    monitor.restore_terminal_settings()
    assert fake_termios.flags == fake_termios.cooked

    monitor.stop()
