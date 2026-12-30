"""--load 显示顺序回归测试（2026-12-30 用户需求）。

需求：``python chat.py --load <id>`` 启动时**先显示品牌页（启动欢迎卡
splash），再显示加载的历史消息内容**。

修复前：``_setup_session`` 内先 ``chat_ui.display_messages(...)`` +
``chat_ui.flush()``（历史消息先上屏），``_setup_session_and_handlers``
里才 ``push_splash()``——品牌页追加在消息下方。修复后：交互模式
（``push_splash=True``）下 ``_setup_session(show_messages=False)`` 只加载
会话，``push_splash()``（SplashCmd，优先级 CRITICAL=0）之后才由
``_display_loaded_messages`` 投递历史消息（DisplayMsgsCmd，优先级 LOW=3）。

覆盖：
  1. ``_setup_session_and_handlers`` 调用顺序：splash 早于加载消息显示；
  2. ``_setup_session(show_messages=...)`` 开关控制是否立即显示；
  3. ``SplashCmd`` 队列优先级先于 ``DisplayMsgsCmd``（品牌页先上屏）。
"""

from __future__ import annotations

from types import SimpleNamespace

from src.app_loop._loop import InteractiveLoop
from src.app_loop._session_setup import SessionState, _setup_session
from src.tui.ink._cmd_priority import _get_cmd_priority
from src.tui._const import DisplayMsgsCmd, SplashCmd


class _FakeChatUI:
    def __init__(self, events):
        self._events = events
        self.bottom_bar = SimpleNamespace(
            set_model_name=lambda name: events.append("set_model_name"),
        )

    def setup_bottom_bar(self):
        self._events.append("setup_bottom_bar")

    def push_splash(self):
        self._events.append("splash")

    def display_messages(self, messages, speed=0):
        self._events.append(("display_messages", len(messages)))

    def flush(self, timeout=None):
        self._events.append("flush")

    def write_line(self, text):
        self._events.append("write_line")


class _FakeSession:
    def __init__(self, messages=None, retry_pending=False):
        self.model = "old-model"
        self.messages = messages or []
        self.retry_pending = retry_pending
        self.loaded_id = None

    def load(self, session_id):
        self.loaded_id = session_id
        return {"model": "loaded-model", "title": ""}


# ── 1. 交互模式：splash 先于加载消息 ─────────────────────


def test_load_shows_splash_before_loaded_messages(monkeypatch):
    events = []
    fake_session = _FakeSession(messages=[{"role": "user", "content": "hi"}])
    state = SessionState(model="loaded-model")
    captured = {}

    def _fake_setup_session(loaded_data, chat_ui, *, show_messages=True):
        captured["show_messages"] = show_messages
        events.append("setup_session")
        return fake_session, state

    def _fake_display_loaded(session, chat_ui):
        events.append("display_loaded")

    monkeypatch.setattr("src.app_loop._loop._setup_session", _fake_setup_session)
    monkeypatch.setattr(
        "src.app_loop._loop._display_loaded_messages", _fake_display_loaded,
    )
    monkeypatch.setattr(
        "src.app_loop._loop._register_session_handlers",
        lambda *a, **k: events.append("register_handlers"),
    )

    loop = InteractiveLoop()
    loop._chat_ui = _FakeChatUI(events)
    loop._monitor = None
    loop._loop_state = {}

    loop._setup_session_and_handlers({"id": "sid"}, push_splash=True)

    assert captured["show_messages"] is False, "交互模式须延迟显示（等 splash 之后）"
    assert events.index("splash") < events.index("display_loaded"), events
    assert events == [
        "setup_session", "set_model_name", "setup_bottom_bar",
        "splash", "display_loaded", "register_handlers",
    ]


def test_single_mode_displays_messages_inside_setup_session(monkeypatch):
    """单次模式（push_splash=False）无品牌页：加载即显示、不重复显示。"""
    events = []
    captured = {}

    def _fake_setup_session(loaded_data, chat_ui, *, show_messages=True):
        captured["show_messages"] = show_messages
        events.append("setup_session")
        return _FakeSession(), SessionState(model="m")

    monkeypatch.setattr("src.app_loop._loop._setup_session", _fake_setup_session)
    monkeypatch.setattr(
        "src.app_loop._loop._display_loaded_messages",
        lambda session, chat_ui: events.append("display_loaded"),
    )
    monkeypatch.setattr(
        "src.app_loop._loop._register_session_handlers",
        lambda *a, **k: events.append("register_handlers"),
    )

    loop = InteractiveLoop()
    loop._chat_ui = _FakeChatUI(events)
    loop._monitor = None
    loop._loop_state = {}

    loop._setup_session_and_handlers({"id": "sid"}, push_splash=False)

    assert captured["show_messages"] is True
    assert "display_loaded" not in events
    assert "splash" not in events


# ── 2. _setup_session 的 show_messages 开关 ─────────────


def _patch_fake_session(monkeypatch, session):
    monkeypatch.setattr(
        "src.app_loop._session_setup.reset_agent_input_baseline", lambda: None,
    )
    monkeypatch.setattr(
        "src.app_loop._session_setup.create_session", lambda **kw: session,
    )


def test_setup_session_show_messages_false_skips_display(monkeypatch):
    session = _FakeSession(messages=[{"role": "user", "content": "hi"}])
    _patch_fake_session(monkeypatch, session)
    events = []
    chat_ui = _FakeChatUI(events)

    out_session, state = _setup_session({"id": "sid"}, chat_ui, show_messages=False)

    assert out_session is session
    assert state.model == "loaded-model"
    assert session.loaded_id == "sid"
    assert not [e for e in events if e == "flush" or (
        isinstance(e, tuple) and e[0] == "display_messages"
    )], events


def test_setup_session_show_messages_true_displays_and_flushes(monkeypatch):
    session = _FakeSession(messages=[{"role": "user", "content": "hi"}])
    _patch_fake_session(monkeypatch, session)
    events = []
    chat_ui = _FakeChatUI(events)

    _setup_session({"id": "sid"}, chat_ui, show_messages=True)

    assert ("display_messages", 1) in events
    assert events.index(("display_messages", 1)) < events.index("flush")


def test_display_loaded_messages_shows_retry_notice(monkeypatch):
    from src.app_loop._session_setup import _display_loaded_messages

    session = _FakeSession(
        messages=[{"role": "user", "content": "hi"}], retry_pending=True,
    )
    events = []
    _display_loaded_messages(session, _FakeChatUI(events))

    assert ("display_messages", 1) in events
    assert events.index(("display_messages", 1)) < events.index("flush")
    assert events.index("flush") < events.index("write_line")


# ── 3. 队列优先级：splash 先于加载消息上屏 ──────────────


def test_splash_priority_precedes_display_messages():
    splash = SplashCmd()
    display = DisplayMsgsCmd(messages=[], speed=0)
    assert _get_cmd_priority(splash) < _get_cmd_priority(display)
