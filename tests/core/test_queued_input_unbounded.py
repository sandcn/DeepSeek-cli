"""生成期间排队输入无上限（多条排队不丢弃）回归测试。

用户需求：删除「第 2 条排队消息被静默丢弃」逻辑——AI 流式输出期间连续按
Enter 提交的消息全部排队，逐条处理（FIFO）。

覆盖：
  - InputBufferEditor 连续 Enter 多条（不早退丢弃，FIFO）；
  - drain_all 返回全部排队条目 + 未提交缓冲文本；
  - _submitted_text 兼容访问器；
  - _queued_input_items 字符串/列表兼容与空串过滤；
  - _on_round_end 把全部排队转入 loop_state["queued_input"]，并保留 buffer_text；
  - _handle_round / run_single 逐条 dispatch 排队输入。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.app_loop._loop import InteractiveLoop, _queued_input_items
from src.app_loop._session_setup import SessionState
from src.tui._input_buffer import InputBufferEditor


# ── fakes ──────────────────────────────────────────────


class _FakeHistoryIO:
    def append(self, text):  # noqa: D401 - 测试桩
        return True

    def read(self):
        return "", False

    def compact(self):
        return True


class _FakeBottomBar:
    def set_model_name(self, name):
        pass


class _FakeUI:
    def __init__(self):
        self.input = None
        self.bottom_bar = _FakeBottomBar()
        self.lines = []

    def flush(self):
        pass

    def write_line(self, text):
        self.lines.append(str(text))

    def wait_for_user_input(self, monitor, prefill="", input_=None):
        raise AssertionError("排队输入路径不应进入等待输入")


class _FakeSession:
    def __init__(self):
        self.captured_prefill = ""
        self.retry_pending = False
        self.pending_messages = []
        self.messages = []
        self.model = "test-model"


def _make_editor() -> InputBufferEditor:
    return InputBufferEditor(
        history_file=Path("unused-history"),
        history_io=_FakeHistoryIO(),
    )


def _submit(editor: InputBufferEditor, text: str) -> None:
    editor.handle_chars(text)
    editor._enter(append_history=lambda _text: None)


# ── InputBufferEditor 多条排队 ─────────────────────────


def test_editor_queues_multiple_enters_fifo():
    """连续 Enter 多条：全部保留，按 FIFO 逐条取出（不再丢弃第 2 条）。"""
    editor = _make_editor()
    _submit(editor, "第一条")
    _submit(editor, "第二条")
    _submit(editor, "第三条")

    assert editor.has_queued_input() is True
    assert editor.get_queued_input() == "第一条"
    assert editor.get_queued_input() == "第二条"
    assert editor.get_queued_input() == "第三条"
    assert editor.get_queued_input() is None
    assert editor.has_queued_input() is False


def test_editor_drain_all_returns_all_queued_and_buffer():
    """drain_all 返回全部排队条目的列表 + 未提交缓冲文本，并清空状态。"""
    editor = _make_editor()
    _submit(editor, "m1")
    _submit(editor, "m2")
    editor.handle_chars("draft")

    queued, buffer_text = editor.drain_all()

    assert queued == ["m1", "m2"]
    assert buffer_text == "draft"
    assert editor.has_queued_input() is False
    assert editor.get_queued_input() is None
    assert editor.get_current_text() == ""


def test_editor_submitted_text_compat_clears_queue():
    """_submitted_text 兼容访问器：读队首；写空串清空整个排队队列。"""
    editor = _make_editor()
    _submit(editor, "a")
    _submit(editor, "b")

    assert editor._submitted_text == "a"
    editor._submitted_text = ""
    assert editor.has_queued_input() is False
    assert editor.get_queued_input() is None


def test_editor_reset_clears_all_queued():
    editor = _make_editor()
    _submit(editor, "a")
    _submit(editor, "b")

    editor.reset(clear_queue=True, clear_buffer=False)

    assert editor.has_queued_input() is False
    assert editor.get_queued_input() is None


# ── _queued_input_items 规范化 ─────────────────────────


def test_queued_input_items_normalizes():
    assert _queued_input_items(None) == []
    assert _queued_input_items("") == []
    assert _queued_input_items("exit") == ["exit"]
    assert _queued_input_items(["a", "", "b"]) == ["a", "b"]
    assert _queued_input_items(()) == []


# ── _on_round_end 全量转交 + 保留缓冲 ──────────────────


class _FakeRoundInput:
    def __init__(self, drained, captured=""):
        self._drained = drained
        self._captured = captured

    def drain_all(self):
        return self._drained

    def drain_captured(self):
        return self._captured


class _FakeRoundBottomBar:
    def disable_status(self):
        pass

    def get_status_elapsed(self):
        return 0.5


class _FakeRoundChatUI:
    def __init__(self, input_):
        self._components = SimpleNamespace(input=input_)
        self.bottom_bar = _FakeRoundBottomBar()

    def get_model(self):
        return None

    def request_bottom_redraw(self):
        pass


class _FakeRoundSession:
    def __init__(self):
        self.captured_prefill = ""
        self.messages = []


def _run_on_round_end(monkeypatch, drained, captured=""):
    from src.app_loop._session_setup import _make_round_callbacks

    input_ = _FakeRoundInput(drained, captured)
    chat_ui = _FakeRoundChatUI(input_)
    session = _FakeRoundSession()
    loop_state: dict = {}
    monkeypatch.setattr(
        "src.app_loop._session_setup._notify_chat_completed",
        lambda *a, **k: None,
    )
    callbacks = _make_round_callbacks(session, None, loop_state, chat_ui)
    callbacks["on_end"](interrupted=False, delta=None, elapsed=0.0)
    return loop_state, session


def test_on_round_end_hands_all_queued_and_keeps_buffer(monkeypatch):
    """多条排队全部转入 loop_state（列表），未提交缓冲同时保留为 prefill。"""
    loop_state, session = _run_on_round_end(
        monkeypatch, (["第一条", "第二条"], "草稿"),
    )

    assert loop_state["queued_input"] == ["第一条", "第二条"]
    assert session.captured_prefill == "草稿"


def test_on_round_end_keeps_buffer_when_no_queued(monkeypatch):
    loop_state, session = _run_on_round_end(monkeypatch, ([], "草稿"))

    assert "queued_input" not in loop_state
    assert session.captured_prefill == "草稿"


def test_on_round_end_ignores_empty_queued_entries(monkeypatch):
    loop_state, session = _run_on_round_end(monkeypatch, (["", "第一条"], ""))

    assert loop_state["queued_input"] == ["第一条"]


# ── 主循环逐条 dispatch ────────────────────────────────


@pytest.mark.asyncio
async def test_handle_round_dispatches_all_queued_inputs_in_order(monkeypatch):
    loop = InteractiveLoop()
    loop._chat_ui = _FakeUI()
    session = _FakeSession()
    state = SessionState(model="test-model")
    loop._loop_state["queued_input"] = ["第一条", "第二条", "第三条"]
    seen = []

    async def fake_dispatch(queued, sess, st, queue, msg_done):
        seen.append(queued)
        return False

    monkeypatch.setattr(loop, "_dispatch_queued_input", fake_dispatch)
    monkeypatch.setattr("src.app_loop._loop.reset_interrupt_async", lambda **kw: None)

    from src.core.message_queue import MessageQueue

    result = await loop._handle_round(
        session, state, MessageQueue(), asyncio.Event(),
    )

    assert seen == ["第一条", "第二条", "第三条"]
    assert result.should_exit is False


@pytest.mark.asyncio
async def test_handle_round_stops_on_exit_in_queued(monkeypatch):
    loop = InteractiveLoop()
    loop._chat_ui = _FakeUI()
    session = _FakeSession()
    state = SessionState(model="test-model")
    loop._loop_state["queued_input"] = ["第一条", "exit", "第三条"]
    seen = []

    async def fake_dispatch(queued, sess, st, queue, msg_done):
        seen.append(queued)
        return queued == "exit"

    monkeypatch.setattr(loop, "_dispatch_queued_input", fake_dispatch)
    monkeypatch.setattr("src.app_loop._loop.reset_interrupt_async", lambda **kw: None)

    from src.core.message_queue import MessageQueue

    result = await loop._handle_round(
        session, state, MessageQueue(), asyncio.Event(),
    )

    assert seen == ["第一条", "exit"]
    assert result.should_exit is True


@pytest.mark.asyncio
async def test_handle_round_accepts_single_string_queued_input(monkeypatch):
    """兼容旧形态：loop_state["queued_input"] 为单条字符串仍可处理。"""
    loop = InteractiveLoop()
    loop._chat_ui = _FakeUI()
    session = _FakeSession()
    state = SessionState(model="test-model")
    loop._loop_state["queued_input"] = "exit"
    seen = []

    async def fake_dispatch(queued, sess, st, queue, msg_done):
        seen.append(queued)
        return queued == "exit"

    monkeypatch.setattr(loop, "_dispatch_queued_input", fake_dispatch)
    monkeypatch.setattr("src.app_loop._loop.reset_interrupt_async", lambda **kw: None)

    from src.core.message_queue import MessageQueue

    result = await loop._handle_round(
        session, state, MessageQueue(), asyncio.Event(),
    )

    assert seen == ["exit"]
    assert result.should_exit is True


@pytest.mark.asyncio
async def test_run_single_dispatches_multiple_queued_inputs(monkeypatch):
    loop = InteractiveLoop()
    loop._chat_ui = _FakeUI()
    session = _FakeSession()
    state = SessionState(model="test-model")
    seen = []

    async def fake_bootstrap(interactive=True):
        return (
            session, state, object(), asyncio.Event(),
            asyncio.create_task(asyncio.sleep(0)),
        )

    async def fake_put_and_wait(queue, msg, msg_done, *, watch_task=None):
        # 模拟生成期间用户连续 Enter 两条 → round_end 写入排队列表
        loop._loop_state["queued_input"] = ["第一条", "第二条"]
        return True

    async def fake_dispatch(queued, sess, st, queue, msg_done):
        seen.append(queued)
        return False

    async def fake_shutdown(sess, task):
        return None

    async def fake_title(sess):
        return None

    monkeypatch.setattr(loop, "_bootstrap_runtime", fake_bootstrap)
    monkeypatch.setattr(loop, "_shutdown_runtime", fake_shutdown)
    monkeypatch.setattr(loop, "_should_direct_command", lambda text: False)
    monkeypatch.setattr(loop, "_dispatch_queued_input", fake_dispatch)
    monkeypatch.setattr("src.app_loop._loop._put_and_wait", fake_put_and_wait)
    monkeypatch.setattr(
        "src.app_loop._loop.missing_model_profile_notice", lambda: None,
    )
    monkeypatch.setattr("src.app_loop._loop.await_title_before_save", fake_title)
    monkeypatch.setattr(
        "src.app_loop._loop._exit_save_and_stop", lambda *a, **k: None,
    )

    await loop.run_single("首条消息")

    assert seen == ["第一条", "第二条"]
