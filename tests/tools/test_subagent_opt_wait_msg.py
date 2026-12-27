"""subagent_opt ``op="wait_msg"`` — 子代理等待收件箱消息（必须有超时）。

用户需求（2026-12）：子代理的 subagent_opt 增加 ``op=wait_msg`` 等消息，且
「一定要有超时」——必须显式传正数 timeout；未传 / <=0 / inf / NaN / 非数字
一律报错拒绝、不等待。仅子代理（``sa-xxx``）可用（主 Agent 调用被拒绝）。

覆盖：
- schema 暴露 wait_msg（op enum / 描述 / timeout 参数描述 / 两套提词）；
- ``display_params`` 展示 ``'wait_msg'``；
- 收件箱已有消息 → 立即读取（取出即清空）并返回 ``timed_out=false``；
- 等待期间收到消息 → 返回消息；无消息 → 超时返回 ``timed_out=true``；
- 超时规则：未传 / 0 / 负数 / inf / NaN / 非数字 → 报错且不等待；
- 主 Agent 调用 → 拒绝（子代理拒绝 / 未知 op 文案由
  ``test_subagent_opt_subagent_access.py`` 用真实 SubAgent 覆盖）。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from src.core.base_agent import BaseAgent
from src.tools.subagent_opt import (
    MAIN_DESCRIPTION,
    SUBAGENT_DESCRIPTION,
    SubagentOptFunc,
)


class _MainAgent(BaseAgent):
    """最小主 Agent 替身（BaseAgent 默认 agent_id="main" / agent_type="main"）。"""


class _SubAgentLike(BaseAgent):
    """最小子代理替身（agent_id = sa-xxx）。"""

    def __init__(self, task_id: str = "sa-wait-msg"):
        super().__init__()
        self.label = task_id
        self.agent_id = task_id
        self.agent_type = "execute"
        self.description = "等消息"


@pytest.fixture
def make_agent():
    """创建测试 Agent，并在用例结束后标记为结束（清理全局注册表视图）。"""
    created: list[BaseAgent] = []

    def _make(cls, *args, **kwargs):
        agent = cls(*args, **kwargs)
        created.append(agent)
        return agent

    yield _make

    for agent in created:
        agent._agent_finished = True


# ── schema / display ────────────────────────────────────


def test_schema_exposes_wait_msg_and_timeout_rule() -> None:
    schema = SubagentOptFunc.to_tool_schema()
    function = schema["function"]
    props = function["parameters"]["properties"]

    assert "wait_msg" in props["op"]["enum"]
    assert "wait_msg" in props["op"]["description"]
    # 两套提词都列出 wait_msg（子代理可用；主 Agent 版说明「仅子代理」）
    assert "wait_msg" in MAIN_DESCRIPTION
    assert "wait_msg" in SUBAGENT_DESCRIPTION
    assert "必须显式" in MAIN_DESCRIPTION
    assert "必须显式" in SUBAGENT_DESCRIPTION
    # timeout 参数描述写明 wait_msg 必填正数
    assert "wait_msg" in props["timeout"]["description"]
    assert "必填正数" in props["timeout"]["description"]
    # 示例数保持 1-2 条（与 test_tool_schema_prompts 同口径）
    assert 1 <= function["description"].count('({"') <= 2
    assert 1 <= SUBAGENT_DESCRIPTION.count('({"') <= 2


def test_display_params_wait_msg() -> None:
    assert SubagentOptFunc.display_params({"op": "wait_msg"}) == "'wait_msg'"
    assert SubagentOptFunc.display_params(
        {"op": "wait_msg", "timeout": 60},
    ) == "'wait_msg'"


# ── 超时规则：必须显式传正数（一定要有超时） ─────────────


async def test_wait_msg_requires_explicit_positive_timeout(make_agent) -> None:
    sub = make_agent(_SubAgentLike, "sa-wait-timeout-rule")

    # 未传 timeout
    func = SubagentOptFunc(op="wait_msg")
    func.set_agent(sub)
    started = time.monotonic()
    text = await func.execute()
    elapsed = time.monotonic() - started

    assert "必须显式提供正数 timeout" in text
    assert elapsed < 0.5  # 报错拒绝、不等待

    for bad in (0, -1, float("inf"), float("nan"), "abc", None):
        func = SubagentOptFunc(op="wait_msg", timeout=bad)
        func.set_agent(sub)
        started = time.monotonic()
        text = await func.execute()
        assert "必须显式提供正数 timeout" in text, bad
        assert time.monotonic() - started < 0.5, bad
    # 报错不消耗收件箱
    assert sub.has_inbox_messages() is False


# ── 仅子代理可用 ────────────────────────────────────────


async def test_wait_msg_rejects_main_agent(make_agent) -> None:
    main = make_agent(_MainAgent)

    func = SubagentOptFunc(op="wait_msg", timeout=5)
    func.set_agent(main)
    started = time.monotonic()
    text = await func.execute()

    assert "仅子代理" in text
    assert "主 Agent" in text
    assert time.monotonic() - started < 0.5


# ── 收件箱已有消息：立即返回 ────────────────────────────


async def test_wait_msg_returns_existing_inbox_messages(make_agent) -> None:
    sub = make_agent(_SubAgentLike, "sa-wait-existing")
    sub.deliver_user_message("sa-other", "第一条")
    sub.deliver_user_message("main", "第二条")

    func = SubagentOptFunc(op="wait_msg", timeout=5)
    func.set_agent(sub)
    payload = json.loads(await func.execute())

    assert payload == {
        "timed_out": False,
        "count": 2,
        "messages": [
            {"from": "sa-other", "content": "第一条"},
            {"from": "main", "content": "第二条"},
        ],
    }
    # 取出即清空：不重复返回
    assert sub.has_inbox_messages() is False


# ── 等待期间收到消息：返回消息（不等满超时） ─────────────


async def test_wait_msg_returns_message_delivered_later(make_agent) -> None:
    sub = make_agent(_SubAgentLike, "sa-wait-later")

    async def deliver_soon() -> None:
        await asyncio.sleep(0.02)
        sub.deliver_user_message("main", "新任务补充")

    deliverer = asyncio.ensure_future(deliver_soon())
    try:
        func = SubagentOptFunc(op="wait_msg", timeout=5)
        func.set_agent(sub)
        started = time.monotonic()
        payload = json.loads(await func.execute())
        elapsed = time.monotonic() - started
    finally:
        deliverer.cancel()
        await asyncio.gather(deliverer, return_exceptions=True)

    assert payload == {
        "timed_out": False,
        "count": 1,
        "messages": [{"from": "main", "content": "新任务补充"}],
    }
    assert elapsed < 2.0
    assert sub.has_inbox_messages() is False


# ── 超时：返回 timed_out=true ───────────────────────────


async def test_wait_msg_times_out(make_agent) -> None:
    sub = make_agent(_SubAgentLike, "sa-wait-timeout")

    func = SubagentOptFunc(op="wait_msg", timeout=0.05)
    func.set_agent(sub)
    started = time.monotonic()
    payload = json.loads(await func.execute())
    elapsed = time.monotonic() - started

    assert payload == {"timed_out": True, "count": 0, "messages": []}
    assert elapsed >= 0.04
    assert elapsed < 2.0


# ── 子代理拒绝 / 未知 op 文案 ───────────────────────────
# 说明：这两段文案走 ``isinstance(agent, SubAgent)`` 分支，需要真实 SubAgent
# 实例，由 ``tests/tools/test_subagent_opt_subagent_access.py`` 的
# ``test_subagent_task_table_ops_rejected`` / ``test_subagent_unknown_op_reports_supported_ops``
# 覆盖（断言已更新为包含 wait_msg）——本文件不重复（此处的最小替身不是
# ``SubAgent`` 实例，会落到「需要关联 Agent 上下文」分支）。
