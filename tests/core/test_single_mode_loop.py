"""单次模式（``chat.py -p``）底部框显示/操作回归测试。

覆盖：
  - ``run_single`` 与交互模式共用 ``_bootstrap_runtime``（``interactive=False``
    ——不推送欢迎卡，但完整启动 EscapeMonitor 输入接线）；
  - 首条 prompt 按正常输入路由（普通消息进队列 / 斜杠命令直连）；
  - 生成期间排队（Enter 提交）的输入逐条处理，直到没有排队输入才退出；
  - 排队输入为 ``exit`` 时回显并退出，不发给模型；
  - 单次模式退出前等待标题并保存（脚本语义：无排队输入即退出）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.app_loop._loop import InteractiveLoop
from src.app_loop._session_setup import SessionState


class _FakeBottomBar:
    def __init__(self):
        self.models = []
        self.tool_resets = 0

    def set_model_name(self, name):
        self.models.append(name)

    def reset_tool_count(self):
        self.tool_resets += 1


class _FakeUI:
    def __init__(self):
        self.lines = []
        self.bottom_bar = _FakeBottomBar()
        self.input = SimpleNamespace()
        self.splash = 0
        self.setup_bottom_bar_calls = 0
        self.user_messages = []
        self.flushed = 0
        # 事件顺序（显示顺序回归用）：("line", text) / ("flush",) / ("user", text)
        self.events = []

    def write_line(self, text):
        self.lines.append(str(text))
        self.events.append(("line", str(text)))

    def setup_bottom_bar(self):
        self.setup_bottom_bar_calls += 1

    def push_splash(self):
        self.splash += 1

    def on_user_message(self, text):
        self.user_messages.append(str(text))
        self.events.append(("user", str(text)))

    def flush(self):
        self.flushed += 1
        self.events.append(("flush",))


def _make_loop() -> InteractiveLoop:
    loop = InteractiveLoop()
    loop._chat_ui = _FakeUI()
    return loop


def _make_session() -> SimpleNamespace:
    return SimpleNamespace(
        captured_prefill="",
        retry_pending=False,
        messages=[],
        model="test-model",
        pending_messages=[],
    )


def _patch_run_single_deps(monkeypatch, loop, session, state, sent, exited, shutdown,
                           queue=None):
    """把 run_single 的外部边界替换为可观测的假实现。"""
    async def fake_bootstrap(*, interactive=True):
        # 单次模式必须走 interactive=False（不推送欢迎卡、不打开模型选择器）
        assert interactive is False
        return session, state, queue or SimpleNamespace(), asyncio.Event(), SimpleNamespace()

    async def fake_put(q, msg, done):
        sent.append(msg)

    async def fake_title(sess):
        return None

    async def fake_shutdown(sess, task):
        shutdown.append(True)

    monkeypatch.setattr(loop, "_bootstrap_runtime", fake_bootstrap)
    monkeypatch.setattr("src.app_loop._loop._put_and_wait", fake_put)
    monkeypatch.setattr("src.app_loop._loop.await_title_before_save", fake_title)
    monkeypatch.setattr(
        "src.app_loop._loop._exit_save_and_stop",
        lambda sess, ui: exited.append(True),
    )
    monkeypatch.setattr(loop, "_shutdown_runtime", fake_shutdown)
    monkeypatch.setattr("src.app_loop._loop.missing_model_profile_notice", lambda: None)


# ── run_single 主流程 ─────────────────────────────────


@pytest.mark.asyncio
async def test_run_single_sends_prompt_and_exits_without_queued_input(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    sent, exited, shutdown = [], [], []

    _patch_run_single_deps(monkeypatch, loop, session, state, sent, exited, shutdown)
    monkeypatch.setattr(loop, "_should_direct_command", lambda text: False)

    await loop.run_single("hello")

    assert sent == ["hello"]
    assert exited == [True]
    assert shutdown == [True]
    assert any("单次模式" in line for line in loop._chat_ui.lines)


@pytest.mark.asyncio
async def test_run_single_processes_queued_input_until_empty(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    sent, exited, shutdown = [], [], []

    async def fake_put(q, msg, done):
        sent.append(msg)
        if msg == "hello":
            # 模拟首轮生成期间按 Enter 排队的输入（round_end 写入 loop_state）
            loop._loop_state["queued_input"] = "第二个问题"

    _patch_run_single_deps(monkeypatch, loop, session, state, sent, exited, shutdown)
    monkeypatch.setattr(
        "src.app_loop._loop._put_and_wait", fake_put,
    )
    monkeypatch.setattr(loop, "_should_direct_command", lambda text: False)

    await loop.run_single("hello")

    assert sent == ["hello", "第二个问题"]
    assert exited == [True]
    assert shutdown == [True]


@pytest.mark.asyncio
async def test_run_single_queued_exit_echoes_and_stops(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    sent, exited, shutdown = [], [], []
    echoes = []

    async def fake_put(q, msg, done):
        sent.append(msg)
        loop._loop_state["queued_input"] = "exit"

    _patch_run_single_deps(monkeypatch, loop, session, state, sent, exited, shutdown)
    monkeypatch.setattr("src.app_loop._loop._put_and_wait", fake_put)
    monkeypatch.setattr(loop, "_should_direct_command", lambda text: False)
    monkeypatch.setattr(loop, "_echo_exit_message", lambda text: echoes.append(text))

    await loop.run_single("hello")

    assert sent == ["hello"]
    assert echoes == ["exit"]
    assert exited == [True]


@pytest.mark.asyncio
async def test_run_single_missing_model_profile_exits_without_sending(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    sent, exited, shutdown = [], [], []

    _patch_run_single_deps(monkeypatch, loop, session, state, sent, exited, shutdown)
    monkeypatch.setattr(
        "src.app_loop._loop.missing_model_profile_notice", lambda: "未配置模型档案",
    )

    await loop.run_single("hello")

    assert sent == []
    assert exited == [True]
    assert shutdown == [True]
    assert any("未配置模型档案" in line for line in loop._chat_ui.lines)


@pytest.mark.asyncio
async def test_run_single_routes_first_prompt_as_direct_command(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    sent, exited, shutdown = [], [], []
    direct = []

    async def fake_direct(text, sess, st):
        direct.append(text)

    _patch_run_single_deps(monkeypatch, loop, session, state, sent, exited, shutdown)
    monkeypatch.setattr(loop, "_should_direct_command", lambda text: True)
    monkeypatch.setattr(loop, "_run_direct_command", fake_direct)

    await loop.run_single("/help")

    assert direct == ["/help"]
    assert sent == []
    assert exited == [True]


# ── 排队输入路由（交互/单次共用） ─────────────────────────


@pytest.mark.asyncio
async def test_dispatch_queued_input_exit_echoes_and_returns_true(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    echoes = []

    monkeypatch.setattr(loop, "_echo_exit_message", lambda text: echoes.append(text))

    should_exit = await loop._dispatch_queued_input(
        "exit", session, state, SimpleNamespace(), asyncio.Event(),
    )

    assert should_exit is True
    assert echoes == ["exit"]


@pytest.mark.asyncio
async def test_dispatch_queued_input_plain_message_goes_queue(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    sent = []

    async def fake_put(q, msg, done):
        sent.append(msg)

    monkeypatch.setattr(loop, "_should_direct_command", lambda text: False)
    monkeypatch.setattr("src.app_loop._loop._put_and_wait", fake_put)

    should_exit = await loop._dispatch_queued_input(
        "hello", session, state, SimpleNamespace(), asyncio.Event(),
    )

    assert should_exit is False
    assert sent == ["hello"]


@pytest.mark.asyncio
async def test_dispatch_queued_input_direct_command(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    direct = []

    async def fake_direct(text, sess, st):
        direct.append(text)

    async def forbidden_put(*args, **kwargs):
        raise AssertionError("直连命令不应进入 MessageQueue")

    monkeypatch.setattr(loop, "_should_direct_command", lambda text: True)
    monkeypatch.setattr(loop, "_run_direct_command", fake_direct)
    monkeypatch.setattr("src.app_loop._loop._put_and_wait", forbidden_put)

    should_exit = await loop._dispatch_queued_input(
        "/help", session, state, SimpleNamespace(), asyncio.Event(),
    )

    assert should_exit is False
    assert direct == ["/help"]


# ── 启动装配：单次模式完整接线输入 ─────────────────────


class _FakeQueue:
    async def async_consume(self, handler):  # noqa: D401 - 测试桩
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_bootstrap_runtime_wires_input_for_single_mode(monkeypatch):
    """``interactive=False`` 仍必须启动 EscapeMonitor 输入接线（可操作）。"""
    loop = InteractiveLoop()
    loop._chat_ui = _FakeUI()
    session = _make_session()
    session.start_autosave = lambda: None
    state = SessionState(model="test-model")
    calls = []

    monkeypatch.setattr(loop, "_setup_chat_ui", lambda: calls.append("ui"))
    monkeypatch.setattr(loop, "_create_monitor", lambda: calls.append("monitor"))

    def fake_setup_session(loaded_data, *, push_splash=True):
        calls.append(("session", push_splash))
        return session, state

    monkeypatch.setattr(loop, "_setup_session_and_handlers", fake_setup_session)
    monkeypatch.setattr(
        loop, "_setup_monitor", lambda sess, st: calls.append("input_wiring"),
    )
    monkeypatch.setattr(
        loop, "_maybe_prompt_model_setup",
        lambda sess, st: calls.append("model_setup"),
    )
    monkeypatch.setattr(
        "src.app_loop._loop._create_message_queue", lambda: _FakeQueue(),
    )
    monkeypatch.setattr(
        "src.app_loop._loop._make_pending_input_probe", lambda queue, inp: None,
    )

    consume_task = None
    try:
        _, _, _, _, consume_task = await loop._bootstrap_runtime(interactive=False)
        assert calls == ["ui", "monitor", ("session", False), "input_wiring"]
    finally:
        if consume_task is not None:
            consume_task.cancel()
            await asyncio.gather(consume_task, return_exceptions=True)


# ── 启动装配：单次模式不推送欢迎卡 ─────────────────────


def test_setup_session_and_handlers_push_splash_flag(monkeypatch):
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    monkeypatch.setattr(
        "src.app_loop._loop._setup_session", lambda loaded, ui: (session, state),
    )
    monkeypatch.setattr("src.app_loop._loop._register_session_handlers", lambda *a, **k: None)

    loop._setup_session_and_handlers(None, push_splash=False)
    assert loop._chat_ui.splash == 0

    loop._setup_session_and_handlers(None, push_splash=True)
    assert loop._chat_ui.splash == 1
    assert loop._chat_ui.setup_bottom_bar_calls == 2


# ── 用户消息回显（含单次模式）与首屏顺序 ─────────────────


def test_echo_user_message_shows_user_message():
    loop = _make_loop()
    loop._echo_user_message("hello")
    assert loop._chat_ui.user_messages == ["hello"]


def test_echo_exit_message_shows_user_message_and_flushes():
    loop = _make_loop()
    loop._echo_exit_message("exit")
    assert loop._chat_ui.user_messages == ["exit"]
    assert loop._chat_ui.flushed == 1


async def _run_regular_msg(loop, content: str):
    session = _make_session()
    state = SessionState(model="test-model")

    async def fake_run_round(text):
        return {"interrupted": False}

    async def fake_pending_loop(max_iter=10):
        return False, []

    session.run_round = fake_run_round
    session.save_checkpoint = lambda: None
    session.run_pending_loop = fake_pending_loop
    session._force_state_recovery = lambda: None

    import src.app_loop._loop as loop_mod

    original = loop_mod.reset_interrupt_async
    loop_mod.reset_interrupt_async = lambda **kw: None
    try:
        return await loop._handle_regular_msg(content, session, state)
    finally:
        loop_mod.reset_interrupt_async = original


@pytest.mark.asyncio
async def test_handle_regular_msg_echoes_user_message_before_round():
    loop = _make_loop()
    await _run_regular_msg(loop, "hello")
    assert loop._chat_ui.user_messages == ["hello"]
    assert loop._chat_ui.bottom_bar.models == ["test-model"]
    assert loop._chat_ui.bottom_bar.tool_resets == 1


@pytest.mark.asyncio
async def test_run_single_mode_entry_uses_default_loop(monkeypatch):
    created = []

    class _FakeLoop:
        def __init__(self, *args, **kwargs):
            created.append((args, kwargs))

        async def run_single(self, prompt):
            created.append(("prompt", prompt))

    monkeypatch.setattr("src.app_loop._loop.InteractiveLoop", _FakeLoop)

    from src.app_loop._single import run_single_mode_async

    await run_single_mode_async("ls")

    assert created[0] == ((), {})
    assert created[1] == ("prompt", "ls")


@pytest.mark.asyncio
async def test_run_single_shows_title_and_separator_before_user_message(monkeypatch):
    """单次模式首屏顺序：标题行 → 分隔线 → flush → 用户消息。"""
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    sent, exited, shutdown = [], [], []

    async def fake_put(q, msg, done):
        sent.append(msg)
        # 模拟消费者处理该消息时的用户消息回显（_handle_regular_msg 行为）
        loop._echo_user_message(msg)

    _patch_run_single_deps(monkeypatch, loop, session, state, sent, exited, shutdown)
    monkeypatch.setattr("src.app_loop._loop._put_and_wait", fake_put)
    monkeypatch.setattr(loop, "_should_direct_command", lambda text: False)

    await loop.run_single("ls")

    events = loop._chat_ui.events
    title_idx = next(
        i for i, e in enumerate(events)
        if e[0] == "line" and "单次模式" in e[1]
    )
    sep_idx = next(
        i for i, e in enumerate(events)
        if e[0] == "line" and "─" in e[1]
    )
    flush_idx = next(i for i, e in enumerate(events) if e[0] == "flush")
    user_idx = next(i for i, e in enumerate(events) if e[0] == "user")

    assert title_idx < sep_idx < flush_idx < user_idx
    assert events[user_idx] == ("user", "ls")
    assert loop._chat_ui.user_messages == ["ls"]


@pytest.mark.asyncio
async def test_run_single_flushes_before_sending_prompt(monkeypatch):
    """put 之前必须已 flush 一次（保证标题先于用户消息上屏）。"""
    loop = _make_loop()
    session = _make_session()
    state = SessionState(model="test-model")
    sent, exited, shutdown = [], [], []
    flush_count_at_put = []

    async def fake_put(q, msg, done):
        sent.append(msg)
        flush_count_at_put.append(loop._chat_ui.flushed)

    _patch_run_single_deps(monkeypatch, loop, session, state, sent, exited, shutdown)
    monkeypatch.setattr("src.app_loop._loop._put_and_wait", fake_put)
    monkeypatch.setattr(loop, "_should_direct_command", lambda text: False)

    await loop.run_single("hello")

    assert sent == ["hello"]
    assert flush_count_at_put == [1]
