"""subagent_opt ``op="send_msg"`` — 向指定 id 的 agent 插话（用户消息 JSON：from/content）。

用户需求：``subagent_opt`` 增加 ``op=send_msg``——指定 id（task_id）插话到对应
agent 的用户消息里，消息是一个 JSON，包含「来自哪个 id」（``from``）与「内容」
（``content``）。

用户需求（2026-12）：``send_msg`` **仅子代理（sa-xxx）可用**——主 Agent 调用被
拒绝（主 Agent 经 ``wait`` / ``wait_all`` 读取子代理发来的消息）；子代理可向
main / 其他子代理发消息。

覆盖：
- schema 暴露 ``send_msg`` op 与 ``content`` 参数（task_id 描述给出目标口径）；
- ``display_params`` 展示 ``'send_msg <task_id>'``；
- **仅子代理可调用**：主 Agent 调用 send_msg 被拒绝且不投递消息；
- **content 参数是纯文本（不是 JSON）**：``{"from", "content"}`` 的 JSON 在
  投递到目标 agent 时才拼装（运行中目标 → deliver_user_message；目标未创建
  → pending_messages 暂存原始数据，SubAgent 构造 adopt 时拼 JSON）；
- 投递到运行中的 agent 实例：消息进入其收件箱，JSON
  ``{"from": 调用方 id, "content": 内容}``；
- ``_inject_inbox_messages`` 把收件箱消息追加为 user 消息（并清空，不重复）；
- Pipeline ``_inject_interjections`` 同步注入收件箱消息；
- 缺少 task_id / 空 content / 目标不存在 / 目标已结束 → 明确错误提示；
- SubAgent 实例尚未创建但任务已登记 → 暂存 ``pending_messages``，
  ``_adopt_pending_inbox`` 在 SubAgent 构造侧转入收件箱；
- ``SubAgent._run_impl``：循环顶部注入（工具调用后下一次模型调用可见）与
  无工具调用准备返回时收到插话 → 注入后继续下一轮（不提前结束任务）；
- ``op=wait`` / ``op=wait_all``：等待期间调用方收件箱收到其他子代理发来的
  消息 → 立即读取并随结果 ``messages`` 字段返回（任务继续运行、记录保留）。
"""

from __future__ import annotations

import asyncio
import json
from collections import deque

import pytest

from src.core.base_agent import BaseAgent, find_active_agent
from src.core.pipeline import _inject_interjections
from src.core.subagent import SubAgent
from src.tools.subagent_opt import SubagentOptFunc


class _MainAgent(BaseAgent):
    """最小主 Agent 替身（BaseAgent 默认 agent_id="main" / agent_type="main"）。"""


class _SubAgentLike(BaseAgent):
    """最小 SubAgent 替身：提供 label / agent_id / 类型 / 描述。"""

    def __init__(self, task_id: str, agent_type: str = "execute", description: str = ""):
        super().__init__()
        self.label = task_id
        self.agent_id = task_id
        self.agent_type = agent_type
        self.description = description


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


def test_schema_exposes_send_msg_op_and_content() -> None:
    schema = SubagentOptFunc.to_tool_schema()
    function = schema["function"]
    props = function["parameters"]["properties"]

    assert "send_msg" in props["op"]["enum"]
    assert "send_msg" in props["op"]["description"]
    assert "send_msg" in function["description"]
    # send_msg 仅子代理可用（主 Agent 调用被拒）+ wait/wait_all 读取子代理消息
    assert "仅子代理" in function["description"]
    assert "主 Agent 调用会被拒绝" in function["description"]
    assert "其他子代理发来的消息" in function["description"]
    assert "content" in props
    assert "send_msg" in props["content"]["description"]
    assert "仅子代理" in props["content"]["description"]
    # content 参数是纯文本（不是 JSON）；JSON 由投递到目标 agent 时拼装
    assert "纯文本" in props["content"]["description"]
    assert "非 JSON" in props["content"]["description"]
    assert "投递时才拼成 JSON" in props["content"]["description"]
    assert "纯文本内容（非 JSON" in function["description"]
    assert "投递到目标 agent 时" in function["description"]
    assert "send_msg" in props["task_id"]["description"]
    assert "目标子代理 id" in props["task_id"]["description"]
    # 只要求 op 必填；content 由 send_msg 的 execute 校验给出明确错误
    assert function["parameters"]["required"] == ["op"]
    # description 示例数保持在 1-2 条（与 test_tool_schema_prompts 同口径）
    assert 1 <= function["description"].count('({"') <= 2


def test_display_params_send_msg() -> None:
    assert SubagentOptFunc.display_params(
        {"op": "send_msg", "task_id": "sa-abc"},
    ) == "'send_msg sa-abc'"


def test_from_args_maps_content_and_normalizes_null() -> None:
    func = SubagentOptFunc.from_args(
        {"op": "send_msg", "task_id": "sa-x", "content": "hi"},
    )
    assert func.op == "send_msg"
    assert func.task_id == "sa-x"
    assert func.content == "hi"
    # 模型传 null / 非字符串时统一归一化（不抛异常）
    assert SubagentOptFunc.from_args(
        {"op": "send_msg", "content": None},
    ).content == ""
    assert SubagentOptFunc.from_args(
        {"op": "send_msg", "content": 123},
    ).content == "123"


# ── 投递到运行中的 agent ────────────────────────────────


async def test_send_msg_delivers_json_to_running_agent_inbox(make_agent) -> None:
    # send_msg 仅子代理可用：发送方是子代理（sa-xxx），目标是另一个运行中的子代理
    sender = make_agent(_SubAgentLike, "sa-send-sender", "execute")
    target = make_agent(_SubAgentLike, "sa-send-live", "execute")

    func = SubagentOptFunc(
        op="send_msg", task_id="sa-send-live", content="先看 tests/ 再改",
    )
    func.set_agent(sender)
    payload = json.loads(await func.execute())

    assert payload == {
        "ok": True,
        "to": "sa-send-live",
        "from": "sa-send-sender",
        "content": "先看 tests/ 再改",
    }
    items = target.drain_inbox_messages()
    assert len(items) == 1
    assert json.loads(items[0]) == {"from": "sa-send-sender", "content": "先看 tests/ 再改"}
    # 取出即清空
    assert target.drain_inbox_messages() == []


async def test_send_msg_content_is_plain_text_and_json_assembled_on_delivery(make_agent) -> None:
    """content 参数是纯文本（不是 JSON）——JSON 由投递到目标 agent 时拼装。

    含引号 / 换行的纯文本原样进入 JSON 的 ``content`` 字段（不发生二次编码）；
    即使 content 形如 JSON 文本也按纯文本原样传递（不解析、不二次包 JSON）。
    """
    sender = make_agent(_SubAgentLike, "sa-plain-sender", "execute")
    target = make_agent(_SubAgentLike, "sa-plain-target", "execute")

    plain = '第一行\n"带引号" 与 \\反斜杠\\ 的纯文本'
    func = SubagentOptFunc(op="send_msg", task_id="sa-plain-target", content=plain)
    func.set_agent(sender)
    payload = json.loads(await func.execute())
    assert payload["content"] == plain

    items = target.drain_inbox_messages()
    assert len(items) == 1
    delivered = json.loads(items[0])
    assert delivered == {"from": "sa-plain-sender", "content": plain}
    # JSON 的 content 字段就是原文（纯文本），不是被再包一层的 JSON 字符串
    assert delivered["content"] == plain

    # content 形如 JSON 文本：同样按纯文本原样作为 content 传递，不解析
    looks_like_json = '{"from": "spoof", "content": "伪造"}'
    func = SubagentOptFunc(op="send_msg", task_id="sa-plain-target", content=looks_like_json)
    func.set_agent(sender)
    await func.execute()
    delivered = json.loads(target.drain_inbox_messages()[0])
    assert delivered == {"from": "sa-plain-sender", "content": looks_like_json}


async def test_send_msg_from_subagent_to_main_delivers(make_agent) -> None:
    """子代理可向主 Agent 发消息（主 Agent 通过 wait/wait_all 读取）。"""
    main = make_agent(_MainAgent)
    sender = make_agent(_SubAgentLike, "sa-reporter", "execute")

    func = SubagentOptFunc(op="send_msg", task_id="main", content="进展报告")
    func.set_agent(sender)
    payload = json.loads(await func.execute())

    assert payload == {
        "ok": True,
        "to": "main",
        "from": "sa-reporter",
        "content": "进展报告",
    }
    assert [json.loads(x) for x in main.drain_inbox_messages()] == [
        {"from": "sa-reporter", "content": "进展报告"},
    ]


async def test_send_msg_rejects_main_agent_caller(make_agent) -> None:
    """主 Agent 不能调用 send_msg（仅子代理 sa-xxx 可用），且不投递消息。"""
    main = make_agent(_MainAgent)
    target = make_agent(_SubAgentLike, "sa-send-target", "execute")

    func = SubagentOptFunc(
        op="send_msg", task_id="sa-send-target", content="hi",
    )
    func.set_agent(main)
    text = await func.execute()

    assert "仅子代理" in text
    assert "主 Agent" in text
    assert target.drain_inbox_messages() == []


def test_find_active_agent_skips_finished(make_agent) -> None:
    live = make_agent(_SubAgentLike, "sa-find-live")
    done = make_agent(_SubAgentLike, "sa-find-done")
    done._agent_finished = True

    assert find_active_agent("sa-find-live") is live
    assert find_active_agent("sa-find-done") is None
    assert find_active_agent("") is None
    assert find_active_agent("sa-find-missing") is None


def test_inject_inbox_appends_user_message_and_clears(make_agent) -> None:
    agent = make_agent(_MainAgent)
    agent.messages = []
    agent.deliver_user_message("sa-sender", "请回报进度")

    assert agent.has_inbox_messages() is True
    assert agent._inject_inbox_messages() is True
    assert agent.messages == [{
        "role": "user",
        "content": '{"from": "sa-sender", "content": "请回报进度"}',
    }]
    # 取出即清空：再次注入不重复
    assert agent._inject_inbox_messages() is False
    assert len(agent.messages) == 1


async def test_inbox_event_set_on_deliver_and_cleared_on_drain(make_agent) -> None:
    """收件箱唤醒事件：入队 set、清空 clear（wait/wait_all 据此即时返回）。"""
    agent = make_agent(_MainAgent)
    event = agent._get_inbox_event()
    assert event.is_set() is False
    agent.deliver_user_message("sa-sender", "hi")
    assert event.is_set() is True
    agent.drain_inbox_messages()
    assert event.is_set() is False


def test_pipeline_inject_interjections_also_drains_inbox(make_agent) -> None:
    agent = make_agent(_MainAgent)
    agent.messages = []
    agent.deliver_user_message("sa-worker", "主 Agent 请优先处理 A")

    _inject_interjections(agent)

    assert agent.messages == [{
        "role": "user",
        "content": '{"from": "sa-worker", "content": "主 Agent 请优先处理 A"}',
    }]
    _inject_interjections(agent)
    assert len(agent.messages) == 1


# ── 错误路径 ────────────────────────────────────────────


async def test_send_msg_requires_task_id_and_content(make_agent) -> None:
    sender = make_agent(_SubAgentLike, "sa-send-req", "execute")

    func = SubagentOptFunc(op="send_msg", content="hi")
    func.set_agent(sender)
    assert "send_msg 需要 task_id" in await func.execute()

    func = SubagentOptFunc(op="send_msg", task_id="sa-any", content="   ")
    func.set_agent(sender)
    assert "send_msg 需要 content" in await func.execute()


async def test_send_msg_unknown_target_returns_error(make_agent) -> None:
    sender = make_agent(_SubAgentLike, "sa-send-unknown-sender", "execute")

    func = SubagentOptFunc(
        op="send_msg", task_id="sa-send-missing-xyz", content="hi",
    )
    func.set_agent(sender)
    text = await func.execute()

    assert "未找到运行中的 agent" in text
    assert "sa-send-missing-xyz" in text


async def test_send_msg_finished_task_record_returns_error(make_agent) -> None:
    sender = make_agent(_SubAgentLike, "sa-send-done-sender", "execute")
    sender._subagent_tasks = {
        "sa-send-done-rec": {
            "description": "已完成", "status": "completed", "done": True,
        },
    }

    func = SubagentOptFunc(
        op="send_msg", task_id="sa-send-done-rec", content="hi",
    )
    func.set_agent(sender)
    text = await func.execute()

    assert "已结束" in text
    assert "sa-send-done-rec" in text


# ── 实例尚未创建：pending_messages 暂存与转入 ───────────


async def test_send_msg_queues_pending_then_subagent_adopts(make_agent) -> None:
    sender = make_agent(_SubAgentLike, "sa-send-pending-sender", "execute")
    sender._subagent_tasks = {
        "sa-send-pending": {
            "description": "待启动", "status": "running", "done": False,
        },
    }
    func = SubagentOptFunc(
        op="send_msg", task_id="sa-send-pending", content="启动后先看 README",
    )
    func.set_agent(sender)
    payload = json.loads(await func.execute())

    assert payload == {
        "ok": True,
        "to": "sa-send-pending",
        "from": "sa-send-pending-sender",
        "content": "启动后先看 README",
        "queued": True,
    }
    rec = sender._subagent_tasks["sa-send-pending"]
    # ★ 暂存的是原始 {"from", "content"}（content 为纯文本，尚未拼 JSON）：
    #   JSON 在目标 SubAgent 构造（真正投递到目标收件箱）时才拼装。
    assert rec["pending_messages"] == [
        {"from": "sa-send-pending-sender", "content": "启动后先看 README"},
    ]
    assert isinstance(rec["pending_messages"][0], dict)

    # SubAgent 构造侧（SubAgent.__init__ 调用的同一方法）转入自身收件箱（此时拼 JSON）
    sub = make_agent(_SubAgentLike, "sa-send-pending")
    assert sub._adopt_pending_inbox(sender._subagent_tasks, "sa-send-pending") == 1
    items = sub.drain_inbox_messages()
    assert len(items) == 1 and isinstance(items[0], str)
    assert json.loads(items[0]) == {
        "from": "sa-send-pending-sender",
        "content": "启动后先看 README",
    }
    # 已转入：记录里的 pending_messages 被移除，不重复投递
    assert "pending_messages" not in rec
    assert sub._adopt_pending_inbox(sender._subagent_tasks, "sa-send-pending") == 0


def test_adopt_pending_inbox_defensive_inputs() -> None:
    sub = _SubAgentLike("sa-adopt-defensive")
    assert sub._adopt_pending_inbox(None, "sa-adopt-defensive") == 0
    assert sub._adopt_pending_inbox({}, "sa-adopt-defensive") == 0
    assert sub._adopt_pending_inbox({"sa-adopt-defensive": "bad"}, "sa-adopt-defensive") == 0
    sub._agent_finished = True


class _FakeRegistry:
    def get_schemas(self):
        return [{"type": "function", "function": {"name": "read"}}]


class _FakePromptPort:
    def build_subagent_prompt(self, cwd=None):
        return ["subagent system prompt"]


class _FakeParent:
    """SubAgent 构造（真实 SubAgent.__init__）所需的最小父 Agent 桩。"""

    def __init__(self, tasks):
        self.model = None
        self._event_port = None
        self._async_model_port = None
        self._subagent_tasks = tasks

    def get_tool_registry(self):
        return _FakeRegistry()

    def get_prompt_builder_port(self):
        return _FakePromptPort()

    def get_config_port(self):
        return None


def test_real_subagent_init_adopts_pending_messages() -> None:
    """真实 SubAgent 构造：把任务记录 pending_messages 转入自身收件箱。

    新格式为原始 ``{"from", "content"}``（纯文本 content，投递时拼 JSON）；
    同时兼容旧格式（已是 JSON 字符串的 pending 项原样转入）。
    """
    early_plain = {"from": "main", "content": "早到插话（纯文本）"}
    early_legacy = json.dumps({"from": "sa-old", "content": "旧格式已拼 JSON"}, ensure_ascii=False)
    parent = _FakeParent({
        "sa-real-init": {
            "description": "待启动", "status": "running", "done": False,
            "pending_messages": [early_plain, early_legacy],
        },
    })
    sub = SubAgent(
        label="sa-real-init", description="待启动", prompt="做点事",
        parent_agent=parent, agent_type="execute",
    )
    try:
        items = sub.drain_inbox_messages()
        assert [json.loads(x) for x in items] == [
            {"from": "main", "content": "早到插话（纯文本）"},
            {"from": "sa-old", "content": "旧格式已拼 JSON"},
        ]
        assert "pending_messages" not in parent._subagent_tasks["sa-real-init"]
    finally:
        sub._agent_finished = True


# ── SubAgent 主循环：插话注入 user 消息 ─────────────────


def _make_bare_subagent(task_id: str) -> SubAgent:
    """构造不走 __init__ 的 SubAgent 实例（只填主循环所需的最小属性）。"""
    sub = object.__new__(SubAgent)
    sub.messages = []
    sub._inbox_messages = deque()
    sub.model = None
    sub.tools = []
    sub.display = None
    sub.label = task_id
    sub.agent_id = task_id
    sub.result = ""
    sub.error = ""
    sub._agent_finished = False
    sub._update_display = lambda usage: None  # 显示层无关：跳事件端口
    return sub


async def test_subagent_loop_injects_inbox_before_next_model_call() -> None:
    """工具调用后回到主循环顶部：收件箱插话注入为 user 消息，下一次模型调用可见。"""
    sub = _make_bare_subagent("sa-loop-tools")
    calls: list[list[dict]] = []

    async def fake_call(messages, model=None, tools=None, display=None,
                        label=None, silent=False):
        calls.append([dict(m) for m in messages])
        if len(calls) == 1:
            return "", "先调工具", None, [
                {"id": "tc-1", "name": "read", "arguments": {}},
            ]
        return "", "第二轮回答", None, []

    async def fake_handle(content, tool_calls, reasoning=None):
        sub.deliver_user_message("main", "工具执行后插一句")

    sub._call_model_impl = fake_call
    sub._handle_tool_calls = fake_handle

    result = await sub._run_impl()

    assert result == "第二轮回答"
    assert len(calls) == 2
    # 第二次模型调用：插话已作为 user 消息（JSON from/content）注入
    assert calls[1] == [{
        "role": "user",
        "content": '{"from": "main", "content": "工具执行后插一句"}',
    }]
    assert sub.result == "第二轮回答"


async def test_subagent_loop_continues_when_inbox_arrives_before_return() -> None:
    """无工具调用准备返回时收到插话：注入后继续下一轮模型调用，不提前结束任务。"""
    sub = _make_bare_subagent("sa-loop-return")
    calls: list[list[dict]] = []

    async def fake_call(messages, model=None, tools=None, display=None,
                        label=None, silent=False):
        calls.append([dict(m) for m in messages])
        if len(calls) == 1:
            # 模型调用期间收到插话
            sub.deliver_user_message("main", "别忘写测试")
            return "", "第一轮回答", None, []
        return "", "第二轮回答", None, []

    sub._call_model_impl = fake_call

    result = await sub._run_impl()

    assert result == "第二轮回答"
    assert len(calls) == 2
    assert calls[1] == [{
        "role": "user",
        "content": '{"from": "main", "content": "别忘写测试"}',
    }]


# ── wait / wait_all：等待期间读取其他子代理发来的消息 ────


def _running_record(task, description: str = "跑任务") -> dict:
    return {
        "task": task,
        "description": description,
        "agent_type": "execute",
        "done": False,
        "result": "",
        "status": "running",
    }


def _main_with_tasks(make_agent):
    main = make_agent(_MainAgent)
    main._subagent_tasks = {}
    return main


async def test_wait_returns_inbox_message_from_other_subagent(make_agent) -> None:
    """wait 等待期间收到其他子代理消息：立即读取并随结果 messages 返回。"""
    main = _main_with_tasks(make_agent)
    task = asyncio.ensure_future(asyncio.sleep(30))
    main._subagent_tasks["sa-wait-me"] = _running_record(task)

    async def deliver_soon() -> None:
        await asyncio.sleep(0.02)
        main.deliver_user_message("sa-other", "另查明：A 文件已改完")

    deliverer = asyncio.ensure_future(deliver_soon())
    try:
        func = SubagentOptFunc(op="wait", task_id="sa-wait-me", timeout=5)
        func.set_agent(main)
        payload = json.loads(await func.execute())
    finally:
        deliverer.cancel()
        task.cancel()
        await asyncio.gather(deliverer, task, return_exceptions=True)

    assert payload["task_id"] == "sa-wait-me"
    assert payload["status"] == "running"
    assert payload["messages"] == [{"from": "sa-other", "content": "另查明：A 文件已改完"}]
    assert main.has_inbox_messages() is False  # 已读取（取出即清空）
    assert "sa-wait-me" in main._subagent_tasks  # 任务未完成：记录保留，可再次 wait
    assert main._subagent_tasks["sa-wait-me"]["managed_by_tool"] is True


async def test_wait_returns_immediately_when_inbox_already_has_message(make_agent) -> None:
    main = _main_with_tasks(make_agent)
    task = asyncio.ensure_future(asyncio.sleep(30))
    main._subagent_tasks["sa-wait-pre"] = _running_record(task)
    main.deliver_user_message("sa-other", "已有消息")

    try:
        func = SubagentOptFunc(op="wait", task_id="sa-wait-pre", timeout=5)
        func.set_agent(main)
        payload = json.loads(await func.execute())
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert payload["messages"] == [{"from": "sa-other", "content": "已有消息"}]
    assert main.has_inbox_messages() is False
    assert "sa-wait-pre" in main._subagent_tasks


async def test_wait_completes_and_removes_record_without_inbox(make_agent) -> None:
    """回归：无收件箱消息时 wait 等待完成、返回结果并移除记录（无 messages 字段）。"""
    main = _main_with_tasks(make_agent)
    rec = {
        "description": "快速任务", "agent_type": "execute",
        "done": False, "result": "", "status": "running",
    }

    async def worker() -> None:
        await asyncio.sleep(0.01)
        rec["done"] = True
        rec["status"] = "completed"
        rec["result"] = "完成结果"

    task = asyncio.ensure_future(worker())
    rec["task"] = task
    main._subagent_tasks["sa-wait-done"] = rec

    func = SubagentOptFunc(op="wait", task_id="sa-wait-done", timeout=5)
    func.set_agent(main)
    payload = json.loads(await func.execute())

    assert payload == {
        "task_id": "sa-wait-done",
        "description": "快速任务",
        "agent_type": "execute",
        "status": "completed",
        "output": "完成结果",
    }
    assert "sa-wait-done" not in main._subagent_tasks


async def test_wait_timeout_without_inbox_message(make_agent) -> None:
    main = _main_with_tasks(make_agent)
    task = asyncio.ensure_future(asyncio.sleep(30))
    main._subagent_tasks["sa-wait-timeout"] = _running_record(task)

    try:
        func = SubagentOptFunc(op="wait", task_id="sa-wait-timeout", timeout=0.05)
        func.set_agent(main)
        text = await func.execute()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert "超时" in text
    assert "sa-wait-timeout" in main._subagent_tasks


async def test_wait_all_returns_inbox_message_and_keeps_running_tasks(make_agent) -> None:
    main = _main_with_tasks(make_agent)
    task_a = asyncio.ensure_future(asyncio.sleep(30))
    task_b = asyncio.ensure_future(asyncio.sleep(30))
    main._subagent_tasks["sa-all-a"] = _running_record(task_a, "任务A")
    main._subagent_tasks["sa-all-b"] = _running_record(task_b, "任务B")

    async def deliver_soon() -> None:
        await asyncio.sleep(0.02)
        main.deliver_user_message("sa-other", "A 已完成一半")

    deliverer = asyncio.ensure_future(deliver_soon())
    try:
        func = SubagentOptFunc(op="wait_all", timeout=5)
        func.set_agent(main)
        payload = json.loads(await func.execute())
    finally:
        deliverer.cancel()
        task_a.cancel()
        task_b.cancel()
        await asyncio.gather(deliverer, task_a, task_b, return_exceptions=True)

    assert payload["count"] == 2
    assert payload["completed"] == 0
    assert payload["running"] == 2
    assert payload["timed_out"] is False
    assert payload["messages"] == [{"from": "sa-other", "content": "A 已完成一半"}]
    assert main.has_inbox_messages() is False
    assert set(main._subagent_tasks) == {"sa-all-a", "sa-all-b"}


async def test_wait_all_empty_table_reads_existing_inbox(make_agent) -> None:
    main = _main_with_tasks(make_agent)
    main.deliver_user_message("sa-other", "空表时的消息")

    func = SubagentOptFunc(op="wait_all", timeout=5)
    func.set_agent(main)
    payload = json.loads(await func.execute())

    assert payload["count"] == 0
    assert payload["messages"] == [{"from": "sa-other", "content": "空表时的消息"}]
    assert main.has_inbox_messages() is False
