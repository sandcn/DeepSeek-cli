"""后台 bash / subagent 结果合并为一条用户消息 — 回归测试。

用户需求：后台 bash、subagent 要插入用户消息时，如果有多个要合并成一个
用户消息（同一轮多个完成任务，或 bash 与 subagent 混合结果，都只插入一条
``role=user`` 消息，内容为 JSON 数组）。

覆盖：
  - ``_merge_background_result_messages``：空 / 单条原样 / 多条 JSON 数组 /
    非 JSON 回退换行拼接；
  - ``_append_background_result_messages``：多条只插入一条用户消息，单条
    保持单个 JSON 对象格式，空列表不插入；
  - ``_collect_background_task_messages`` / ``_collect_subagent_task_messages``：
    已完成任务收集后清表、managed_by_tool 不生成消息、多个超时运行中任务
    的结果可合并为一条；
  - ``Agent.run``：同一轮 bash + subagent 结果统一合并为一条用户消息；
  - ``is_human_user_text``：合并后的 JSON 数组不被当作人类消息。
"""

from __future__ import annotations

import json

import pytest

from src.core.agent import Agent
from src.core.base_agent import (
    BaseAgent,
    _merge_background_result_messages,
)
from src.core.interrupt_state import reset_kill_background
from src.core.loop_prompt.provider import is_human_user_text
from src.core.pipeline import PipelineContext


@pytest.fixture(autouse=True)
def _reset_kill_background_flag():
    reset_kill_background()
    yield
    reset_kill_background()


class _FakeInterruptPort:
    async def reset(self):
        return None


class _FakePipeline:
    """假 pipeline：每轮立即结束（无工具调用），记录调用次数。"""

    def __init__(self):
        self.calls = 0

    async def run_round_async(self, ctx: PipelineContext) -> bool:
        self.calls += 1
        return False


class _FakeTask:
    def __init__(self):
        self._done = False

    def done(self) -> bool:
        return self._done


def _make_agent() -> Agent:
    """最小 Agent：不构造模型/工具注册表，只装配后台结果插入链路所需属性。"""
    agent = Agent.__new__(Agent)
    BaseAgent.__init__(agent)
    agent.messages = []
    agent._subagent_tasks = {}
    agent._skip_sandbox_update = True
    agent._interrupt_port = _FakeInterruptPort()
    agent._pipeline = _FakePipeline()
    agent.context_manager = None
    return agent


def _bash_result(task_id: str, stdout: str) -> str:
    return json.dumps({
        "task_id": task_id,
        "status": "completed",
        "stdout": stdout,
        "stderr": "",
        "returncode": 0,
    }, ensure_ascii=False)


def _subagent_result(task_id: str, output: str) -> str:
    return json.dumps({
        "task_id": task_id,
        "command": "subagent(盘点)",
        "status": "completed",
        "output": output,
    }, ensure_ascii=False)


# ── 合并函数 ────────────────────────────────────────────


def test_merge_empty_single_multiple_and_non_json():
    assert _merge_background_result_messages([]) == ""

    single = _bash_result("bg-1", "ok")
    assert _merge_background_result_messages([single]) == single

    first = _bash_result("bg-1", "a")
    second = _subagent_result("sa-1", "b")
    merged = json.loads(_merge_background_result_messages([first, second]))
    assert merged == [json.loads(first), json.loads(second)]

    # 任一条不是合法 JSON：回退换行拼接，结果不丢
    assert _merge_background_result_messages(["not-json", "also"]) == "not-json\nalso"


# ── 插入用户消息 ────────────────────────────────────────


def test_append_multiple_results_inserts_single_user_message():
    agent = _make_agent()
    msgs = [_bash_result("bg-1", "a"), _subagent_result("sa-1", "b")]

    agent._append_background_result_messages(msgs)

    assert len(agent.messages) == 1
    assert agent.messages[0]["role"] == "user"
    payload = json.loads(agent.messages[0]["content"])
    assert isinstance(payload, list)
    assert [item["task_id"] for item in payload] == ["bg-1", "sa-1"]
    assert payload[0]["stdout"] == "a"
    assert payload[1]["output"] == "b"


def test_append_single_result_keeps_single_json_object():
    agent = _make_agent()
    single = _bash_result("bg-1", "ok")

    agent._append_background_result_messages([single])

    assert len(agent.messages) == 1
    assert agent.messages[0]["content"] == single

    # 空列表：不插入任何消息
    agent._append_background_result_messages([])
    assert len(agent.messages) == 1


# ── 收集逻辑（bash / subagent 两表） ────────────────────


async def test_collect_done_background_and_subagent_messages():
    agent = _make_agent()
    agent._background_tasks = {
        "bg-1": {
            "done": True, "stdout": "x", "stderr": "", "returncode": 0,
        },
        "bg-managed": {"done": True, "managed_by_tool": True},
    }
    agent._subagent_tasks = {
        "sa-1": {
            "done": True, "command": "subagent(盘点)",
            "result": "out", "status": "completed",
        },
    }

    bg_msgs = await agent._collect_background_task_messages()
    sa_msgs = await agent._collect_subagent_task_messages()

    assert len(bg_msgs) == 1
    assert json.loads(bg_msgs[0])["task_id"] == "bg-1"
    assert len(sa_msgs) == 1
    assert json.loads(sa_msgs[0])["task_id"] == "sa-1"
    # 已完成记录从两表移除；managed_by_tool 只清理、不生成消息
    assert "bg-1" not in agent._background_tasks
    assert "bg-managed" not in agent._background_tasks
    assert "sa-1" not in agent._subagent_tasks


async def test_multiple_running_tasks_merge_into_single_user_message():
    agent = _make_agent()
    task1, task2 = _FakeTask(), _FakeTask()
    agent._background_tasks = {
        "bg-1": {
            "done": False, "task": task1,
            "stdout": "", "stderr": "", "returncode": None,
        },
        "bg-2": {
            "done": False, "task": task2,
            "stdout": "", "stderr": "", "returncode": None,
        },
    }

    async def fake_wait(tasks, timeout=None):
        return set(tasks)

    agent._wait_background_tasks = fake_wait

    msgs = await agent._collect_background_task_messages()
    assert len(msgs) == 2
    assert all(json.loads(m)["status"] == "running" for m in msgs)
    assert all(
        rec.get("managed_by_tool") for rec in agent._background_tasks.values()
    )

    agent._append_background_result_messages(msgs)
    assert len(agent.messages) == 1
    payload = json.loads(agent.messages[0]["content"])
    # unfinished 为 set，合并顺序不保证；断言覆盖全部任务即可
    assert sorted(item["task_id"] for item in payload) == ["bg-1", "bg-2"]


# ── Agent.run 端到端（同一轮两类结果合并） ───────────────


async def test_agent_run_merges_bash_and_subagent_results_into_one_user_message():
    agent = _make_agent()
    agent._background_tasks = {
        "bg-1": {
            "done": True, "stdout": "a", "stderr": "", "returncode": 0,
        },
    }
    agent._subagent_tasks = {
        "sa-1": {
            "done": True, "command": "subagent(盘点)",
            "result": "out", "status": "completed",
        },
    }

    interrupted = await agent.run()

    assert interrupted is False
    assert agent._pipeline.calls == 2  # 插入后台结果后再跑一轮，第二轮无结果退出
    user_msgs = [m for m in agent.messages if m.get("role") == "user"]
    assert len(user_msgs) == 1
    payload = json.loads(user_msgs[0]["content"])
    assert [item["task_id"] for item in payload] == ["bg-1", "sa-1"]
    assert agent._background_tasks == {}
    assert agent._subagent_tasks == {}


# ── /loop 人类消息过滤 ─────────────────────────────────


def test_background_result_array_is_not_human_text():
    merged = json.dumps([
        {"task_id": "bg-1", "stdout": "ok", "stderr": "", "returncode": 0},
        {"task_id": "sa-1", "command": "subagent(盘点)", "output": "ok"},
    ], ensure_ascii=False)

    assert is_human_user_text(merged) is False
    assert is_human_user_text(json.dumps({"task_id": "bg-1"})) is False
    # 普通 JSON 数组（人类输入）不被误判为后台结果
    assert is_human_user_text('["a", "b"]') is True
    assert is_human_user_text("实现登录页") is True
