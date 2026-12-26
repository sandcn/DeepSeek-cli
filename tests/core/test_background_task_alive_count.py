"""GUI 后台任务（根进程退出但原生进程仍存活）的「运行中」计数与结果收集。

背景：后台 bash 启动 GUI 程序（notepad / 启动器 / Store 应用等）时，根进程
（shell）很快退出 → 任务记录 ``done=True``；但 GUI 进程仍在运行
（``bash_opt`` 仍可操作它）。修复前：
  - ``BaseAgent._count_running_bash_tasks`` 只统计 ``not done`` → 模式行
    不显示 ``bash · N``（GUI 环境下的后台 bash 底部没有 bash 计数）；
  - ``BaseAgent._collect_done_background_messages`` 把这类任务当「已完成」
    收集并从表移除 → 计数归零 + 记录丢失。

修复后：``_bash_task_alive`` 与 ``bash_opt`` 的「任务已结束」判定
（``BashOptFunc._ended_task_note`` → ``_task_windows_alive``）同一口径：
done 但原生 Windows 进程仍存活 → 仍算运行中。

覆盖：
  - ``_bash_task_alive`` 判据；
  - ``_count_running_bash_tasks`` 计入 done-but-alive 任务；
  - ``_collect_done_background_messages`` 跳过 done-but-alive（不移除），
    进程退出后下一轮正常收集 / 移除；
  - ``_running_background_jobs``（压缩提词清单）同样保留 done-but-alive；
  - ``bash_opt.BashOptFunc._task_windows_alive`` 委托公共判据；
  - ``BashFunc._watch_background_process_exit``：进程退出后发布计数事件、
    记录被移除时直接退出。
"""

from __future__ import annotations

import asyncio

from src.core import base_agent as base_agent_module
from src.core.base_agent import BaseAgent, _bash_task_alive
from src.tools import _bash_support as bash_support
from src.tools.bash import BashFunc
from src.tools.bash_opt import BashOptFunc


def _agent_with(tasks):
    agent = BaseAgent.__new__(BaseAgent)
    agent._background_tasks = tasks
    return agent


# ── 判据 ────────────────────────────────────────────────


def test_bash_task_alive_not_done_is_alive():
    assert _bash_task_alive({"done": False}) is True


def test_bash_task_alive_done_without_live_process(monkeypatch):
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: False)
    assert _bash_task_alive({"done": True}) is False


def test_bash_task_alive_done_with_live_gui_process(monkeypatch):
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: True)
    assert _bash_task_alive({"done": True}) is True


# ── 运行中任务计数（模式行 bash · N） ─────────────────────


def test_count_running_bash_includes_done_but_alive(monkeypatch):
    """done 但 GUI 进程仍存活的任务计入 ``bash · N``；真正结束的不计。"""
    gui = {"done": True, "winpid": 111}
    dead = {"done": True, "winpid": 222}
    running = {"done": False}

    def fake_alive(rec):
        return rec is gui

    monkeypatch.setattr(bash_support, "task_windows_alive", fake_alive)
    agent = _agent_with({"bg-gui": gui, "bg-dead": dead, "bg-run": running})
    assert agent._count_running_bash_tasks() == 2


# ── 结果收集：done-but-alive 不收集、不移除 ───────────────


def test_collect_done_skips_done_but_alive_and_keeps_record(monkeypatch):
    gui = {"done": True, "stdout": "", "stderr": "", "returncode": 0, "winpid": 111}
    done = {"done": True, "stdout": "ok", "stderr": "", "returncode": 0, "winpid": 222}
    agent = _agent_with({"bg-gui": gui, "bg-done": done})
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: rec is gui)
    monkeypatch.setattr(BaseAgent, "_publish_background_task_event", lambda self: None)
    monkeypatch.setattr(base_agent_module, "_close_background_job", lambda rec: None)

    messages = BaseAgent._collect_done_background_messages(agent)

    assert len(messages) == 1
    assert "bg-done" in messages[0] and "bg-gui" not in messages[0]
    assert "bg-gui" in agent._background_tasks
    assert "bg-done" not in agent._background_tasks


def test_collect_done_collects_after_gui_process_exits(monkeypatch):
    """GUI 进程退出（task_windows_alive → False）后正常收集并移除。"""
    gui = {"done": True, "stdout": "", "stderr": "", "returncode": 0, "winpid": 111}
    agent = _agent_with({"bg-gui": gui})
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: False)
    monkeypatch.setattr(BaseAgent, "_publish_background_task_event", lambda self: None)
    monkeypatch.setattr(base_agent_module, "_close_background_job", lambda rec: None)

    messages = BaseAgent._collect_done_background_messages(agent)

    assert len(messages) == 1 and "bg-gui" in messages[0]
    assert agent._background_tasks == {}


def test_pending_stale_cleanup_keeps_done_but_alive(monkeypatch):
    """stale 清理（``_collect_background_task_messages`` 的 pending 分支 else）
    不得把 done-but-alive 的 GUI 任务当残留删除。"""

    class _DoneTask:
        def done(self):
            return True

    gui = {"done": True, "task": _DoneTask(), "winpid": 1}
    other = {"done": False, "task": _DoneTask()}
    agent = BaseAgent.__new__(BaseAgent)
    agent._background_tasks = {"bg-gui": gui, "bg-other": other}
    agent._background_wait_preempted = False
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: rec is gui)
    monkeypatch.setattr(BaseAgent, "_publish_background_task_event", lambda self: None)
    monkeypatch.setattr(base_agent_module, "_close_background_job", lambda rec: None)

    msgs = asyncio.run(BaseAgent._collect_background_task_messages(agent))

    assert msgs == []
    assert "bg-gui" in agent._background_tasks


# ── 压缩提词清单（_running_background_jobs）同样保留 ───────


def test_running_background_jobs_keeps_done_but_alive(monkeypatch):
    gui = {"done": True, "status": "completed"}
    done = {"done": True, "status": "completed"}
    running = {"done": False, "status": "running"}
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: rec is gui)
    agent = _agent_with({"bg-gui": gui, "bg-done": done, "bg-run": running})
    agent._subagent_tasks = {}
    jobs = agent._running_background_jobs()
    assert [j["task_id"] for j in jobs] == ["bg-gui", "bg-run"]


# ── bash_opt 判据委托（同一真源） ──────────────────────────


def test_bash_opt_task_windows_alive_delegates(monkeypatch):
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: True)
    assert BashOptFunc._task_windows_alive({"done": True}) is True
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: False)
    assert BashOptFunc._task_windows_alive({"done": True}) is False


# ── 退出守望：进程退出后重发计数事件（计数归零） ────────────


class _FakeAgent:
    def __init__(self, tasks):
        self._background_tasks = tasks
        self.published = 0

    def _publish_background_task_event(self):
        self.published += 1


def test_watch_background_process_exit_publishes_when_process_gone(monkeypatch):
    seq = iter([True, True, False])
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: next(seq))
    monkeypatch.setattr(BashFunc, "_BACKGROUND_EXIT_WATCH_INTERVAL", 0.0)
    agent = _FakeAgent({"bg-1": {"done": True}})

    asyncio.run(BashFunc("echo")._watch_background_process_exit(agent, "bg-1"))

    assert agent.published == 1


def test_watch_background_process_exit_stops_when_record_removed(monkeypatch):
    """记录被移除（bash_opt wait/kill / 收集）→ 守望直接退出，不重复发布。"""
    monkeypatch.setattr(bash_support, "task_windows_alive", lambda rec: True)
    monkeypatch.setattr(BashFunc, "_BACKGROUND_EXIT_WATCH_INTERVAL", 0.0)
    agent = _FakeAgent({})

    asyncio.run(BashFunc("echo")._watch_background_process_exit(agent, "bg-1"))

    assert agent.published == 0
