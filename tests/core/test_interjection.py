"""Ctrl+Enter 生成中「插话」回归测试（不打断、轮内注入）。

用户需求（2026-12）：AI 生成中按 Ctrl+Enter → 把输入框内容作为用户消息
插入当前轮上下文（不打断当前模型请求）；在当前轮下一次模型调用前生效
（工具循环中模型下一步可见）；纯文本流式回答进行中则本轮结束后按排队消息
（优先于此前 Enter 排队的消息）发送；空闲时 Ctrl+Enter 等同 Enter 提交。

覆盖：
  - InputBufferEditor：插话队列（``_enter(interject=True)`` / ``take_interjections``
    / ``has_interjection``）；不污染排队输入；drain_all 不含插话；reset 清理；
  - InputParser：CSI u Ctrl+Enter → enter modifier=5；CSI u Alt+字母 → alt_char；
  - InputDispatcher：生成中 Ctrl+Enter → 插话队列 + 通知回调；空闲 → 普通提交；
    空缓冲 → 普通 Enter；Enter 抑制（弹窗确认期）/ 搜索模式不插话；
    ESC 中断保留未注入插话；
  - BaseAgent：``set_interjection_provider`` / ``drain_interjections``；
  - Pipeline：每个模型调用步骤前把插话注入 ``agent.messages``（下一个模型
    调用即可见）；
  - app_loop：``_make_interjection_provider``（取出 + 用户消息上屏）；
    ``_make_pending_input_probe`` **不**因插话抢占（等思考/回答/工具调用
    结束后才执行插话）；``_on_round_end`` 剩余插话兜底转排队输入并排在最前。
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.app_loop._loop import (
    _make_interjection_provider,
    _make_pending_input_probe,
)
from src.app_loop._session_setup import _make_round_callbacks
from src.core.agent import Agent
from src.core.base_agent import BaseAgent
from src.core.pipeline import (
    Pipeline,
    PipelineContext,
    _inject_interjections,
)
from src.tui._input_buffer import InputBufferEditor
from src.tui._input_parser import InputParser, KeyEvent
from src.tui.ink.session import InkSession
from src.tui.ink.terminal import MODES, TerminalModeManager


# ── fakes / helpers ────────────────────────────────────


class _FakeHistoryIO:
    def append(self, text):  # noqa: D401 - 测试桩
        return True

    def read(self):
        return "", False

    def compact(self):
        return True


def _make_editor() -> InputBufferEditor:
    return InputBufferEditor(
        history_file=Path("unused-history"),
        history_io=_FakeHistoryIO(),
    )


def _submit(editor: InputBufferEditor, text: str, *, interject: bool = False) -> None:
    editor.handle_chars(text)
    editor._enter(append_history=lambda _text: None, interject=interject)


class _AgentStub(BaseAgent):
    """BaseAgent 最小实例（带插话提供者测试用）。"""


def _make_agent() -> Agent:
    agent = Agent.__new__(Agent)
    BaseAgent.__init__(agent)
    agent.messages = []
    agent.context_manager = None
    return agent


# ── InputBufferEditor：插话队列 ─────────────────────────


def test_editor_interject_goes_to_interjection_queue_not_queued():
    editor = _make_editor()
    _submit(editor, "插一句", interject=True)

    assert editor.has_interjection() is True
    assert editor.has_queued_input() is False
    assert editor.get_queued_input() is None
    assert editor.get_current_text() == ""
    assert editor.take_interjections() == ["插一句"]
    assert editor.has_interjection() is False
    assert editor.take_interjections() == []


def test_editor_drain_all_does_not_take_interjections():
    editor = _make_editor()
    _submit(editor, "排队消息")
    _submit(editor, "插话内容", interject=True)

    queued, _buffer = editor.drain_all()

    assert queued == ["排队消息"]
    # 插话未被 drain_all 取走（由 Pipeline 注入或 round_end 兜底）
    assert editor.has_interjection() is True
    assert editor.take_interjections() == ["插话内容"]


def test_editor_empty_interject_not_enqueued():
    editor = _make_editor()
    _submit(editor, "   ", interject=True)
    assert editor.has_interjection() is True  # 非空文本（空格）入队
    editor.take_interjections()

    editor._enter(append_history=lambda _t: None, interject=True)  # 空缓冲
    assert editor.has_interjection() is False


def test_editor_reset_clears_interjections_only_when_clear_queue():
    editor = _make_editor()
    _submit(editor, "插话", interject=True)

    editor.reset(clear_queue=False, clear_buffer=False)
    assert editor.has_interjection() is True

    editor.reset(clear_queue=True, clear_buffer=False)
    assert editor.has_interjection() is False


# ── InputParser：Ctrl+Enter / Alt+字母 CSI u ───────────


def test_parser_csi_u_ctrl_enter():
    event = InputParser._dispatch_csi([13, 5], "u")
    assert event.kind == "enter"
    assert event.modifier == 5
    assert event.raw == b"\x1b[13;5u"


def test_parser_csi_u_alt_letter_maps_alt_char():
    event = InputParser._dispatch_csi([98, 3], "u")
    assert event.kind == "alt_char"
    assert event.char == "b"


def test_parser_plain_enter_unchanged():
    event = InputParser._dispatch_csi([13, 1], "u")
    assert event.kind == "enter"
    assert event.modifier == 1


# ── InputDispatcher：生成中 Ctrl+Enter 插话 ─────────────


def _make_input(active: bool):
    import os

    from src.tui._input import Input

    read_fd, write_fd = os.pipe()
    inp = Input(fd=read_fd, history_file=None)
    inp.set_active_status_callback(lambda: active)
    return inp, read_fd, write_fd


def _close_pipe(read_fd, write_fd):
    import os

    os.close(read_fd)
    os.close(write_fd)


def test_dispatcher_ctrl_enter_active_submits_interjection():
    inp, r, w = _make_input(active=True)
    try:
        notified: list[str] = []
        inp.set_interjection_callback(notified.append)
        inp.handle_chars("插一句")

        inp._dispatcher._dispatch_key_event(
            KeyEvent(kind="enter", modifier=5, keycode=13, raw=b"\x1b[13;5u")
        )

        assert inp.has_interjection() is True
        assert inp.take_interjections() == ["插一句"]
        assert inp.has_queued_input() is False
        assert notified == ["插一句"]
        assert inp.get_current_text() == ""
    finally:
        _close_pipe(r, w)


def test_dispatcher_ctrl_enter_idle_behaves_like_enter():
    inp, r, w = _make_input(active=False)
    try:
        inp.set_interjection_callback(lambda _t: None)
        inp.handle_chars("普通消息")

        inp._dispatcher._dispatch_key_event(
            KeyEvent(kind="enter", modifier=5, keycode=13, raw=b"\x1b[13;5u")
        )

        assert inp.has_interjection() is False
        assert inp.has_queued_input() is True
        assert inp.get_queued_input() == "普通消息"
    finally:
        _close_pipe(r, w)


def test_dispatcher_ctrl_enter_empty_buffer_behaves_like_enter():
    inp, r, w = _make_input(active=True)
    try:
        inp.set_interjection_callback(lambda _t: None)
        inp._dispatcher._dispatch_key_event(
            KeyEvent(kind="enter", modifier=5, keycode=13, raw=b"\x1b[13;5u")
        )
        assert inp.has_interjection() is False
        assert inp.has_queued_input() is True  # 普通空 Enter 提交
        assert inp.get_queued_input() == ""
    finally:
        _close_pipe(r, w)


def test_dispatcher_ctrl_enter_suppressed_by_enter_suppression():
    inp, r, w = _make_input(active=True)
    try:
        inp.set_interjection_callback(lambda _t: None)
        inp.set_suppress_enter(True)
        inp.handle_chars("弹窗中确认")
        inp._dispatcher._dispatch_key_event(
            KeyEvent(kind="enter", modifier=5, keycode=13, raw=b"\x1b[13;5u")
        )
        assert inp.has_interjection() is False
        assert inp.get_current_text() == "弹窗中确认"
        inp.set_suppress_enter(False)
    finally:
        _close_pipe(r, w)


def test_dispatcher_esc_interrupt_keeps_pending_interjection():
    inp, r, w = _make_input(active=True)
    try:
        inp.handle_chars("先插一句")
        inp._dispatcher._dispatch_key_event(
            KeyEvent(kind="enter", modifier=5, keycode=13, raw=b"\x1b[13;5u")
        )
        assert inp.has_interjection() is True

        inp._dispatcher._do_interrupt()

        assert inp.has_interjection() is True
        assert inp.take_interjections() == ["先插一句"]
    finally:
        _close_pipe(r, w)


# ── BaseAgent：插话提供者 ───────────────────────────────


def test_base_agent_drain_interjections():
    agent = _AgentStub()
    try:
        assert agent.drain_interjections() == []
        provided = [["a", "", "b"], None]
        agent.set_interjection_provider(lambda: provided.pop(0))
        assert agent.drain_interjections() == ["a", "b"]
        assert agent.drain_interjections() == []
        agent.set_interjection_provider(None)
        assert agent.drain_interjections() == []
    finally:
        agent._agent_finished = True


def test_base_agent_interjection_provider_exception_returns_empty():
    agent = _AgentStub()
    try:
        def _boom():
            raise RuntimeError("boom")

        agent.set_interjection_provider(_boom)
        assert agent.drain_interjections() == []
    finally:
        agent._agent_finished = True


# ── Pipeline：模型调用前注入本轮上下文 ─────────────────


def test_inject_interjections_appends_user_messages():
    agent = _make_agent()
    agent.messages = []
    queue = [["插话一", "插话二"]]
    agent.set_interjection_provider(lambda: queue.pop(0))

    _inject_interjections(agent)

    assert [m["content"] for m in agent.messages] == ["插话一", "插话二"]
    assert all(m["role"] == "user" for m in agent.messages)
    # 已取空：再次注入不重复
    _inject_interjections(agent)
    assert len(agent.messages) == 2


class _PipelineFakeAgent:
    """Pipeline.run_round_async 最小 agent（含插话提供者）。"""

    def __init__(self, interjections):
        self.messages: list[dict] = []
        self.agent_id = "main"
        self._interjections = list(interjections)

    def maybe_compact(self):
        return None

    def drain_interjections(self):
        items = list(self._interjections)
        self._interjections.clear()
        return items

    def add_user_message(self, text):
        self.messages.append({"role": "user", "content": text})


@pytest.mark.asyncio
async def test_pipeline_injects_interjections_before_model_call(monkeypatch):
    agent = _PipelineFakeAgent(["插一句"])
    pipeline = Pipeline()
    seen_messages: list[list[str]] = []

    async def fake_model_call(_self, ctx):
        seen_messages.append([m["content"] for m in ctx.agent.messages])
        ctx.tool_calls = []
        ctx.round_complete = True

    monkeypatch.setattr(Pipeline, "_execute_model_call_async", fake_model_call)

    ctx = PipelineContext(agent)
    interrupted = await asyncio.wait_for(pipeline.run_round_async(ctx), timeout=5)

    assert interrupted is False
    assert seen_messages == [["插一句"]]


# ── app_loop：提供者 / 探测 / round_end 兜底 ────────────


class _FakeChatUI:
    def __init__(self):
        self.user_messages: list[str] = []

    def on_user_message(self, text):
        self.user_messages.append(text)


def test_make_interjection_provider_takes_and_echoes():
    class _FakeInput:
        def __init__(self):
            self._items = ["插一句"]

        def take_interjections(self):
            items, self._items = self._items, []
            return items

    chat_ui = _FakeChatUI()
    provider = _make_interjection_provider(_FakeInput(), chat_ui)

    assert provider() == ["插一句"]
    assert chat_ui.user_messages == ["插一句"]
    assert provider() == []
    assert chat_ui.user_messages == ["插一句"]


def test_make_pending_input_probe_ignores_interjection():
    """插话不触发「待处理用户输入」探测（等思考/回答/工具调用结束后才执行）。

    探测到插话即返回 True 会让 ``_wait_background_tasks`` 在后台任务（工具
    调用）尚未结束时提前结束等待——与「结束后再执行插话」冲突。队列消息与
    输入框排队输入（Enter）仍照旧触发。
    """
    class _FakeInput:
        def has_queued_input(self):
            return False

        def has_interjection(self):
            return True

    probe = _make_pending_input_probe(SimpleNamespace(qsize=0), _FakeInput())
    assert probe() is False

    class _QueuedInput:
        def has_queued_input(self):
            return True

        def has_interjection(self):
            return False

    assert _make_pending_input_probe(SimpleNamespace(qsize=0), _QueuedInput())() is True
    assert _make_pending_input_probe(SimpleNamespace(qsize=1), None)() is True


@pytest.mark.asyncio
async def test_wait_background_tasks_not_preempted_by_interjection():
    """等待后台任务（工具调用）期间有插话：不提前结束等待（结束后再执行插话）。"""
    from src.core import interrupt_state

    interrupt_state._interrupted.clear()

    async def _slow():
        await asyncio.sleep(0.05)

    class _FakeInput:
        def has_queued_input(self):
            return False

        def has_interjection(self):
            return True

    agent = _AgentStub()
    try:
        agent.set_pending_input_probe(
            _make_pending_input_probe(SimpleNamespace(qsize=0), _FakeInput())
        )
        task = asyncio.create_task(_slow())
        unfinished = await agent._wait_background_tasks([task], timeout=2.0)
        assert unfinished == set()
        assert agent._background_wait_preempted is False
        assert task.done()
    finally:
        agent._agent_finished = True


class _FakeRoundInput:
    def __init__(self, drained, captured="", interjections=()):
        self._drained = drained
        self._captured = captured
        self._interjections = list(interjections)

    def drain_all(self):
        return self._drained

    def drain_captured(self):
        return self._captured

    def take_interjections(self):
        items, self._interjections = self._interjections, []
        return items


class _FakeRoundChatUI:
    def __init__(self, input_):
        self._components = SimpleNamespace(input=input_)
        self.bottom_bar = SimpleNamespace(
            disable_status=lambda: None,
            get_status_elapsed=lambda: 0.0,
        )

    def get_model(self):
        return None

    def request_bottom_redraw(self):
        pass


class _FakeRoundSession:
    def __init__(self):
        self.captured_prefill = ""
        self.messages = []


def _run_on_round_end(monkeypatch, drained, interjections=()):
    input_ = _FakeRoundInput(drained, "", interjections)
    chat_ui = _FakeRoundChatUI(input_)
    session = _FakeRoundSession()
    loop_state: dict = {}
    monkeypatch.setattr(
        "src.app_loop._session_setup._notify_chat_completed",
        lambda *a, **k: None,
    )
    callbacks = _make_round_callbacks(session, None, loop_state, chat_ui)
    callbacks["on_end"](interrupted=False, delta=None, elapsed=0.0)
    return loop_state


def test_on_round_end_leftover_interjections_go_first(monkeypatch):
    loop_state = _run_on_round_end(
        monkeypatch, (["排队消息"], ""), interjections=["插话内容"],
    )
    assert loop_state["queued_input"] == ["插话内容", "排队消息"]


def test_on_round_end_leftover_interjections_alone(monkeypatch):
    loop_state = _run_on_round_end(monkeypatch, ([], ""), interjections=["插话"])
    assert loop_state["queued_input"] == ["插话"]


def test_on_round_end_no_interjections_unchanged(monkeypatch):
    loop_state = _run_on_round_end(monkeypatch, (["排队消息"], ""))
    assert loop_state["queued_input"] == ["排队消息"]


# ═══════════════════════════════════════════════════════════
# 终端编码修复（mintty 等不支持 kitty 协议的终端）——2026-12 bug 修复
# ═══════════════════════════════════════════════════════════
#
# 实测（mintty 2.9.6）：``CSI ? u`` 无应答（kitty 协议不支持）；Ctrl+Enter
# 默认编码 0x1e（与 Ctrl+^ 同码）；支持 xterm modifyOtherKeys=2
# （``CSI > 4 ; 2 m``）：开启后 Ctrl+Enter → ``\x1b[13;5u``（kitty 同形）、
# Ctrl+字母 → ``\x1b[<ascii>;5u``、Ctrl+/ → ``\x1b[47;5u``、Ctrl+C →
# ``\x1b[99;5u``，普通字母/Enter/Tab/Esc/方向键/Home/Delete/Backspace/
# Shift+Tab/F1 编码不变；``CSI > 4 ; 0 m`` 可还原。


def test_parser_csi_u_ctrl_symbol_maps_control():
    slash = InputParser._dispatch_csi([47, 5], "u")
    assert slash.kind == "ctrl_key"
    assert slash.char == "\x1f"

    caret = InputParser._dispatch_csi([94, 5], "u")
    assert caret.kind == "ctrl_key"
    assert caret.char == "\x1e"

    bracket = InputParser._dispatch_csi([91, 5], "u")
    assert bracket.kind == "escape"


def test_parser_csi_u_ctrl_c_still_interrupt():
    event = InputParser._dispatch_csi([99, 5], "u")
    assert event.kind == "interrupt"


def test_parser_xterm_modify_other_keys_forms():
    enter = InputParser._dispatch_csi([27, 5, 13], "~")
    assert enter.kind == "enter"
    assert enter.modifier == 5

    shift_enter = InputParser._dispatch_csi([27, 2, 13], "~")
    assert shift_enter.kind == "enter"
    assert shift_enter.modifier == 2

    slash = InputParser._dispatch_csi([27, 5, 47], "~")
    assert slash.kind == "ctrl_key"
    assert slash.char == "\x1f"

    alt_b = InputParser._dispatch_csi([27, 3, 98], "~")
    assert alt_b.kind == "alt_char"
    assert alt_b.char == "b"


def test_parser_control_char_0x1e_is_ctrl_key():
    event = InputParser._decode_control_char(0x1E)
    assert event.kind == "ctrl_key"
    assert event.char == "\x1e"


def test_keybindings_ctrl_enter_maps_to_interject():
    from src.tui._keybindings import resolve_binding

    assert resolve_binding("\x1e") == "interject"


def test_terminal_modes_modify_other_keys_sequences():
    assert MODES["modifyOtherKeys"] == ("\x1b[>4;2m", "\x1b[>4;0m")

    out = io.StringIO()
    manager = TerminalModeManager(out, is_tty=lambda: True)
    assert manager.enable("modifyOtherKeys") is True
    assert "\x1b[>4;2m" in out.getvalue()
    assert manager.disable("modifyOtherKeys") is True
    assert out.getvalue().endswith("\x1b[>4;0m")


def _make_terminal_mode_session(out: io.StringIO) -> InkSession:
    session = InkSession.__new__(InkSession)
    session._terminal_modes = TerminalModeManager(out, is_tty=lambda: True)
    session._requested_modes = {}
    session._interactive = True
    session._mouse_enabled = False
    session._bracketed_paste_active = False
    return session


def test_session_set_terminal_modes_falls_back_to_modify_other_keys(monkeypatch):
    monkeypatch.setattr(InkSession, "_probe_kitty_keyboard", lambda self: False)
    out = io.StringIO()
    session = _make_terminal_mode_session(out)

    session.set_terminal_modes(bracketed_paste=False, kitty_keyboard=True)

    text = out.getvalue()
    assert "\x1b[>4;2m" in text
    assert "\x1b[>1u" not in text
    session.exit_terminal_modes()
    assert "\x1b[>4;0m" in out.getvalue()


def test_session_set_terminal_modes_uses_kitty_when_supported(monkeypatch):
    monkeypatch.setattr(InkSession, "_probe_kitty_keyboard", lambda self: True)
    out = io.StringIO()
    session = _make_terminal_mode_session(out)

    session.set_terminal_modes(bracketed_paste=False, kitty_keyboard=True)

    text = out.getvalue()
    assert "\x1b[>1u" in text
    assert "\x1b[>4;2m" not in text


def test_dispatcher_0x1e_active_submits_interjection():
    """mintty 默认 Ctrl+Enter = 0x1e：生成中 → 插话（修复「Ctrl+Enter 没插话」）。"""
    inp, r, w = _make_input(active=True)
    try:
        notified: list[str] = []
        inp.set_interjection_callback(notified.append)
        inp.handle_chars("插一句")

        inp._dispatcher._dispatch_byte(0x1E)

        assert inp.has_interjection() is True
        assert inp.take_interjections() == ["插一句"]
        assert inp.has_queued_input() is False
        assert notified == ["插一句"]
        assert inp.get_current_text() == ""
    finally:
        _close_pipe(r, w)


def test_dispatcher_0x1e_idle_behaves_like_enter():
    inp, r, w = _make_input(active=False)
    try:
        inp.set_interjection_callback(lambda _t: None)
        inp.handle_chars("普通消息")

        inp._dispatcher._dispatch_byte(0x1E)

        assert inp.has_interjection() is False
        assert inp.has_queued_input() is True
        assert inp.get_queued_input() == "普通消息"
    finally:
        _close_pipe(r, w)


def test_dispatcher_0x1e_active_empty_buffer_behaves_like_enter():
    inp, r, w = _make_input(active=True)
    try:
        inp.set_interjection_callback(lambda _t: None)

        inp._dispatcher._dispatch_byte(0x1E)

        assert inp.has_interjection() is False
        assert inp.has_queued_input() is True
        assert inp.get_queued_input() == ""
    finally:
        _close_pipe(r, w)
