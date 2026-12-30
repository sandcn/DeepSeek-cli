"""bash_opt op=wait_all（op=wait 已删除）的契约测试。

覆盖：
- schema / OP_GUIDE：wait 已删除，wait_all 无需 task_id；
- 空表：直接返回 count=0 的空结果；
- 已有完成任务：不等待，立即返回所有后台 bash 任务（已完成给结果并移除，
  运行中给 status=running 与未消费的实时输出）；
- 无完成任务：等任一任务完成即返回所有（不等待全部完成）；
- 超时：timed_out=true，任务继续运行、记录保留；
- task_id 传了也忽略；op=wait 返回「未知操作」；
- display_params 对 wait_all 不展示 task_id。
"""

from __future__ import annotations

import asyncio
import json
from collections import deque

import pytest

from src.tools._bash_opt_schema import OP_GUIDE, build_bash_opt_schema
from src.tools.bash_opt import BashOptFunc


class _FakeAgent:
    """最小 Agent 替身：bash 后台任务表 + 移除/结束记忆所需接口。"""

    def __init__(self) -> None:
        self._background_tasks: dict = {}
        self.removed: list[str] = []

    def _remove_background_task(self, task_id: str):
        rec = self._background_tasks.pop(task_id, None)
        if rec is not None:
            self.removed.append(task_id)
        return rec


def _make_rec(*, done: bool = False, stdout: str = "", returncode=None,
              output: str = "") -> dict:
    rec: dict = {
        "task": None,
        "done": done,
        "result": "",
        "status": "completed" if done else "running",
        "read_buffer": deque([output]) if output else deque(),
        "read_buffer_len": len(output),
    }
    if done:
        rec["stdout"] = stdout
        rec["stderr"] = ""
        rec["returncode"] = returncode
    return rec


async def _finish_after(rec: dict, delay: float, *, stdout: str,
                        returncode: int = 0) -> None:
    """模拟后台任务完成：先写入任务记录再结束（与 _run_background_task 同序）。"""
    await asyncio.sleep(delay)
    rec["done"] = True
    rec["status"] = "completed"
    rec["stdout"] = stdout
    rec["stderr"] = ""
    rec["returncode"] = returncode


async def _run(func: BashOptFunc, agent: _FakeAgent) -> dict:
    """执行并返回 ``results[0]``（wait_all 逐项结果项）。"""
    func.set_agent(agent)
    return json.loads(await func.execute())["results"][0]


def _wait_all(timeout=None, **kwargs) -> BashOptFunc:
    return BashOptFunc(ops=[{"op": "wait_all"}], timeout=timeout, **kwargs)


# ── schema / 参数面 ──────────────────────────────────────


def test_wait_removed_and_wait_all_in_schema() -> None:
    props = build_bash_opt_schema()["function"]["parameters"]["properties"]
    item_props = props["ops"]["items"]["properties"]
    enum = item_props["op"]["enum"]
    assert "wait" not in enum
    assert "wait_all" in enum
    assert "wait" not in OP_GUIDE
    assert "wait_all" in OP_GUIDE
    assert "wait_all" in props["task_id"]["description"]
    assert "wait_all" in props["timeout"]["description"]


def test_display_params_wait_all_omits_task_id() -> None:
    assert BashOptFunc.display_params(
        {"task_id": "bg-1", "ops": [{"op": "wait_all"}]}) == "'wait_all'"


@pytest.mark.asyncio
async def test_op_wait_returns_unknown() -> None:
    func = BashOptFunc(ops=[{"op": "wait"}], task_id="bg-1")
    func.set_agent(_FakeAgent())
    text = await func.execute()
    assert "未知操作: wait" in text
    assert "wait_all" in text


# ── 空表 / 无 task_id ────────────────────────────────────


@pytest.mark.asyncio
async def test_wait_all_empty_table_without_task_id() -> None:
    payload = await _run(_wait_all(timeout=1), _FakeAgent())
    assert payload == {
        "op": "wait_all", "ok": True,
        "count": 0, "completed": 0, "running": 0, "timed_out": False,
        "tasks": [],
    }


@pytest.mark.asyncio
async def test_wait_all_ignores_task_id() -> None:
    """wait_all 不用 task_id：传了（哪怕是 sa-xxx）也不报错、照常汇总所有任务。"""
    agent = _FakeAgent()
    agent._background_tasks["bg-1"] = _make_rec(done=True, stdout="ok\n", returncode=0)
    payload = await _run(
        _wait_all(task_id="sa-xyz", timeout=1), agent)
    assert payload["count"] == 1
    assert payload["completed"] == 1
    assert payload["tasks"][0]["task_id"] == "bg-1"


# ── 已有完成任务：立即返回所有 ────────────────────────────


@pytest.mark.asyncio
async def test_wait_all_returns_all_immediately_when_any_completed() -> None:
    agent = _FakeAgent()
    done_rec = _make_rec(done=True, stdout="done-out\n", returncode=0)
    running_rec = _make_rec(output="running-out\n")
    running_rec["task"] = asyncio.ensure_future(asyncio.sleep(30))
    agent._background_tasks["bg-done"] = done_rec
    agent._background_tasks["bg-run"] = running_rec
    try:
        func = _wait_all(timeout=30)
        # 已有完成任务 → 不等待（运行中任务还要跑 30 秒，超时 30 秒也远大于测试时限）
        payload = json.loads(await asyncio.wait_for(
            _execute(func, agent), timeout=5))["results"][0]
    finally:
        running_rec["task"].cancel()
        with pytest.raises(asyncio.CancelledError):
            await running_rec["task"]

    assert payload["count"] == 2
    assert payload["completed"] == 1
    assert payload["running"] == 1
    assert payload["timed_out"] is False
    by_id = {item["task_id"]: item for item in payload["tasks"]}
    assert by_id["bg-done"]["status"] == "completed"
    assert by_id["bg-done"]["stdout"] == "done-out\n"
    assert by_id["bg-done"]["stderr"] == ""
    assert by_id["bg-done"]["returncode"] == 0
    assert by_id["bg-run"]["status"] == "running"
    # 运行中任务的实时输出只读返回、不消费缓冲
    assert by_id["bg-run"]["stdout"] == "running-out\n"
    assert list(running_rec["read_buffer"]) == ["running-out\n"]
    # 已完成记录移除并记入「已结束」记忆；运行中记录保留且标记工具管理
    assert "bg-done" not in agent._background_tasks
    assert "bg-run" in agent._background_tasks
    assert running_rec["managed_by_tool"] is True
    memory = getattr(agent, BashOptFunc._FINISHED_ATTR)
    assert "wait_all" in memory["bg-done"]


async def _execute(func: BashOptFunc, agent: _FakeAgent) -> str:
    func.set_agent(agent)
    return await func.execute()


# ── 无完成：等任一完成即返回所有 ──────────────────────────


@pytest.mark.asyncio
async def test_wait_all_waits_for_first_completion_and_returns_all() -> None:
    agent = _FakeAgent()
    fast = _make_rec()
    fast["task"] = asyncio.ensure_future(
        _finish_after(fast, 0.01, stdout="fast\n"))
    slow = _make_rec(output="slow-so-far\n")
    slow["task"] = asyncio.ensure_future(asyncio.sleep(30))
    agent._background_tasks["bg-fast"] = fast
    agent._background_tasks["bg-slow"] = slow
    try:
        payload = await asyncio.wait_for(
            _execute(_wait_all(timeout=10), agent), timeout=5)
    finally:
        slow["task"].cancel()
        with pytest.raises(asyncio.CancelledError):
            await slow["task"]

    payload = json.loads(payload)["results"][0]
    assert payload["completed"] == 1
    assert payload["running"] == 1
    assert payload["timed_out"] is False
    by_id = {item["task_id"]: item for item in payload["tasks"]}
    assert by_id["bg-fast"]["status"] == "completed"
    assert by_id["bg-fast"]["stdout"] == "fast\n"
    assert by_id["bg-slow"]["status"] == "running"
    assert by_id["bg-slow"]["stdout"] == "slow-so-far\n"
    assert "bg-fast" not in agent._background_tasks
    assert "bg-slow" in agent._background_tasks
    assert fast["managed_by_tool"] is True
    assert slow["managed_by_tool"] is True


# ── 超时：返回所有，任务继续运行 ──────────────────────────


@pytest.mark.asyncio
async def test_wait_all_timeout_keeps_running_tasks() -> None:
    agent = _FakeAgent()
    recs = []
    for task_id in ("bg-a", "bg-b"):
        rec = _make_rec(output=f"{task_id}-out\n")
        rec["task"] = asyncio.ensure_future(asyncio.sleep(30))
        agent._background_tasks[task_id] = rec
        recs.append(rec)
    try:
        payload = json.loads(await _execute(
            _wait_all(timeout=0.05), agent))["results"][0]
    finally:
        for rec in recs:
            rec["task"].cancel()
            with pytest.raises(asyncio.CancelledError):
                await rec["task"]

    assert payload["count"] == 2
    assert payload["completed"] == 0
    assert payload["running"] == 2
    assert payload["timed_out"] is True
    assert "hint" in payload
    for item in payload["tasks"]:
        assert item["status"] == "running"
        assert item["stdout"] == f"{item['task_id']}-out\n"
    # 超时不取消、不移除任务，全部标记为工具管理
    assert set(agent._background_tasks) == {"bg-a", "bg-b"}
    assert all(rec["managed_by_tool"] for rec in recs)
    assert agent.removed == []


# ── 边界：无表 / 无移除方法 / 输出截断 ────────────────────


@pytest.mark.asyncio
async def test_wait_all_without_background_table_returns_empty() -> None:
    """Agent 没有 _background_tasks 表时按空表返回，不报错。"""
    class _NoTableAgent:
        pass

    func = _wait_all(timeout=1)
    func.set_agent(_NoTableAgent())
    payload = json.loads(await func.execute())["results"][0]
    assert payload == {
        "op": "wait_all", "ok": True,
        "count": 0, "completed": 0, "running": 0, "timed_out": False,
        "tasks": [],
    }


@pytest.mark.asyncio
async def test_wait_all_removes_completed_without_remove_method() -> None:
    """agent 没有 _remove_background_task 时回退直接 pop 任务表。"""
    class _PlainAgent:
        def __init__(self) -> None:
            self._background_tasks: dict = {}

    agent = _PlainAgent()
    agent._background_tasks["bg-1"] = {
        "task": None, "done": True, "result": "", "status": "completed",
        "stdout": "ok\n", "stderr": "", "returncode": 0,
    }
    func = _wait_all(timeout=1)
    func.set_agent(agent)
    payload = json.loads(await func.execute())["results"][0]
    assert payload["completed"] == 1
    assert payload["tasks"][0]["stdout"] == "ok\n"
    assert "bg-1" not in agent._background_tasks


@pytest.mark.asyncio
async def test_wait_all_completed_judged_by_done_only(monkeypatch) -> None:
    """完成判据只看任务记录 done：不因 _task_windows_alive 的同名进程兜底
    把已完成任务报成 running（并发同名后台任务的实测故障）。"""
    agent = _FakeAgent()
    agent._background_tasks["bg-1"] = _make_rec(
        done=True, stdout="ok\n", returncode=0)
    monkeypatch.setattr(
        BashOptFunc, "_task_windows_alive", staticmethod(lambda rec: True))
    payload = await _run(_wait_all(timeout=1), agent)
    assert payload["completed"] == 1
    assert payload["running"] == 0
    assert payload["tasks"][0]["status"] == "completed"
    assert "bg-1" not in agent._background_tasks


@pytest.mark.asyncio
async def test_wait_all_running_output_keeps_tail_lines() -> None:
    """运行中任务的实时输出按 max_lines 保留尾部，且不消费 read_buffer。"""
    agent = _FakeAgent()
    rec = _make_rec(output="".join(f"line{i}\n" for i in range(1, 6)))
    rec["task"] = asyncio.ensure_future(asyncio.sleep(30))
    agent._background_tasks["bg-1"] = rec
    try:
        payload = json.loads(await _execute(
            _wait_all(timeout=0.05, max_lines=2), agent))["results"][0]
    finally:
        rec["task"].cancel()
        with pytest.raises(asyncio.CancelledError):
            await rec["task"]
    assert payload["tasks"][0]["stdout"] == "line4\nline5\n"
    assert len(rec["read_buffer"]) == 1  # 缓冲未被消费


# ── 命令运行时长 duration_ms ──────────────────────────────


@pytest.mark.asyncio
async def test_wait_all_includes_duration_ms_for_completed_task() -> None:
    """wait_all 已完成任务项带 duration_ms（运行中为 None）。"""
    agent = _FakeAgent()
    done_rec = _make_rec(done=True, stdout="ok\n", returncode=0)
    done_rec["duration_ms"] = 456
    running_rec = _make_rec(output="run\n")
    running_rec["task"] = asyncio.ensure_future(asyncio.sleep(30))
    agent._background_tasks["bg-done"] = done_rec
    agent._background_tasks["bg-run"] = running_rec
    try:
        payload = json.loads(await asyncio.wait_for(
            _execute(_wait_all(timeout=30), agent), timeout=5))["results"][0]
    finally:
        running_rec["task"].cancel()
        with pytest.raises(asyncio.CancelledError):
            await running_rec["task"]
    by_id = {item["task_id"]: item for item in payload["tasks"]}
    assert by_id["bg-done"]["duration_ms"] == 456
    assert by_id["bg-run"]["duration_ms"] is None


@pytest.mark.asyncio
async def test_wait_all_duration_ms_falls_back_to_result_json() -> None:
    """任务记录无 duration_ms 字段时回退解析 result 原文（旧记录兼容）。"""
    agent = _FakeAgent()
    rec = _make_rec(done=True, stdout="", returncode=0)
    del rec["stdout"], rec["stderr"], rec["returncode"]
    rec["result"] = json.dumps({
        "stdout": "ok", "stderr": "", "returncode": 0, "duration_ms": 789,
    })
    agent._background_tasks["bg-old"] = rec
    payload = await _run(_wait_all(timeout=1), agent)
    assert payload["tasks"][0]["duration_ms"] == 789
