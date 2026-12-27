"""subagent 加入 subagent_opt 工具 + 按「是不是 SubAgent」两套工具提词。

用户需求：
- SubAgent 可用 ``subagent_opt``（list / release / send_msg；read / wait /
  kill / wait_all 仍仅主 Agent——子代理没有后台 subagent 任务表
  ``_subagent_tasks``）；
- **按调用方是不是 SubAgent 给两套不同的工具提词**，机制在 ``Func`` 基类
  （``subagent_description`` / ``tool_description_for`` / ``to_tool_schema_for``）。

覆盖：
- ``Func`` 基类两套提词的判定与生成（主 Agent → 原样 ``to_tool_schema()``；
  SubAgent → ``subagent_description``，深拷贝、不污染 ``to_tool_schema()``）；
- 子代理类型排除表：``subagent`` 仍排除、``subagent_opt`` 不再排除；
- SubAgent 构建工具集时 subagent_opt 的提词为子代理版（主 Agent 版不受影响）；
  极简注册表（无 ``get_tools``）兼容；
- 执行层：SubAgent 可用 list / send_msg / release；任务表类 op 明确拒绝、
  未知 op 给出子代理可用清单；
- ``send_msg`` 仅子代理（sa-xxx）可用：子代理可向 main / 其他子代理发消息，
  主 Agent 调用被拒绝。
"""

from __future__ import annotations

import json

import pytest

from src.core.base_agent import BaseAgent
from src.core.subagent import SubAgent
from src.tools.base import Func
from src.tools.read import ReadFunc
from src.tools.registry import discover_builtin_tools
from src.tools.subagent_opt import (
    MAIN_DESCRIPTION,
    SUBAGENT_DESCRIPTION,
    SubagentOptFunc,
)


# ── Func 基类：两套提词机制 ─────────────────────────────


def test_base_picks_prompt_by_caller_type() -> None:
    """主 Agent（None / 空串 / "main"）不覆盖；SubAgent 类型给子代理版提词。"""
    for agent_type in (None, "", "main"):
        assert SubagentOptFunc.tool_description_for(agent_type) is None
        assert (
            SubagentOptFunc.to_tool_schema_for(agent_type)
            == SubagentOptFunc.to_tool_schema()
        )
    for agent_type in ("map", "review", "plan", "execute"):
        assert SubagentOptFunc.tool_description_for(agent_type) == SUBAGENT_DESCRIPTION
        assert (
            SubagentOptFunc.to_tool_schema_for(agent_type)["function"]["description"]
            == SUBAGENT_DESCRIPTION
        )


def test_base_default_tools_have_no_subagent_override() -> None:
    """未声明 ``subagent_description`` 的工具：两套提词相同（沿用默认）。"""
    assert Func.tool_description_for("execute") is None
    for name, tool_cls in discover_builtin_tools().items():
        if name == "subagent_opt":
            continue
        assert tool_cls.subagent_description is None, name
        assert tool_cls.to_tool_schema_for("execute") == tool_cls.to_tool_schema(), name


def test_custom_func_subagent_description_override() -> None:
    """基类机制通用：任意 Func 子类覆盖 ``subagent_description`` 即可给两套提词。"""

    class _MainOnly(Func):
        name = "tmp_two_prompts"

        @classmethod
        def to_tool_schema(cls):
            return {
                "type": "function",
                "function": {
                    "name": cls.name,
                    "description": "主版",
                    "parameters": {"type": "object", "properties": {}},
                },
            }

        async def execute(self) -> str:
            return "ok"

    class _WithSubPrompt(_MainOnly):
        name = "tmp_two_prompts_with_sub"
        subagent_description = "子代理版"

    assert _WithSubPrompt.tool_description_for("main") is None
    assert _WithSubPrompt.tool_description_for(None) is None
    assert _WithSubPrompt.tool_description_for("execute") == "子代理版"
    assert _WithSubPrompt.tool_description_for("plan") == "子代理版"
    assert _WithSubPrompt.to_tool_schema_for("main")["function"]["description"] == "主版"
    assert _WithSubPrompt.to_tool_schema_for("execute")["function"]["description"] == "子代理版"


def test_subagent_schema_uses_subagent_prompt_without_mutating_default() -> None:
    default_schema = SubagentOptFunc.to_tool_schema()
    sub_schema = SubagentOptFunc.to_tool_schema_for("execute")

    assert default_schema["function"]["description"] == MAIN_DESCRIPTION
    assert sub_schema["function"]["description"] == SUBAGENT_DESCRIPTION
    assert default_schema["function"]["description"] != sub_schema["function"]["description"]
    # 参数 schema 相同（两套提词只换 description）
    assert sub_schema["function"]["parameters"] == default_schema["function"]["parameters"]
    # 不污染 to_tool_schema() 的返回对象（注册表缓存共享 schema）
    assert SubagentOptFunc.to_tool_schema()["function"]["description"] == MAIN_DESCRIPTION


def test_subagent_prompt_lists_available_and_rejected_ops() -> None:
    description = SUBAGENT_DESCRIPTION
    for op in ("list", "release", "send_msg", "wait_msg"):
        assert op in description, op
    # wait_msg 必须有超时（必须显式传正数 timeout）
    assert "必须显式" in description
    # read/wait/kill/wait_all 明确声明仅主 Agent 可用
    for op in ("read", "wait", "kill", "wait_all"):
        assert op in description, op
    assert "仅主 Agent 可用" in description
    assert 1 <= description.count('({"') <= 2
    assert "例：" in description


# ── 子代理类型排除表 ─────────────────────────────────────


def test_subagent_exclusion_map_opens_subagent_opt() -> None:
    from src.core.agent_types import excluded_tools

    for agent_type in ("map", "review", "plan", "execute"):
        excluded = excluded_tools(agent_type)
        assert "subagent_opt" not in excluded, agent_type
        assert "subagent" in excluded, agent_type

    for agent_type in ("map", "review", "plan", "execute"):
        assert Func.can_use("subagent_opt", agent_type) == (True, None), agent_type
        allowed, reason = Func.can_use("subagent", agent_type)
        assert not allowed and reason, agent_type


# ── SubAgent 工具集：subagent_opt 的提词为子代理版 ────────


class _RegistryStub:
    """真实 registry 形状的最小桩（get_schemas + get_tools）。"""

    def get_schemas(self):
        return (
            ReadFunc.to_tool_schema(),
            SubagentOptFunc.to_tool_schema(),
        )

    def get_tools(self):
        return {"read": ReadFunc, "subagent_opt": SubagentOptFunc}


class _FakePromptPort:
    def build_subagent_prompt(self, cwd=None):
        return ["subagent system prompt"]


class _FakeParent:
    """SubAgent 构造（真实 SubAgent.__init__）所需的最小父 Agent 桩。"""

    def __init__(self, tasks=None, registry=None):
        self.model = None
        self._event_port = None
        self._async_model_port = None
        self._subagent_tasks = tasks if tasks is not None else {}
        self._registry = registry if registry is not None else _RegistryStub()

    def get_tool_registry(self):
        return self._registry

    def get_prompt_builder_port(self):
        return _FakePromptPort()

    def get_config_port(self):
        return None


class _MainAgent(BaseAgent):
    """最小主 Agent 替身（BaseAgent 默认 agent_id="main" / agent_type="main"）。"""


@pytest.fixture
def make_subagent():
    """构造真实 SubAgent，用例结束后标记结束（清理全局活跃注册表视图）。"""
    created: list[SubAgent] = []

    def _make(label: str, agent_type: str = "execute", parent=None) -> SubAgent:
        sub = SubAgent(
            label=label,
            description="测试子任务",
            prompt="做点事",
            parent_agent=parent if parent is not None else _FakeParent(),
            agent_type=agent_type,
        )
        created.append(sub)
        return sub

    yield _make

    for sub in created:
        sub._agent_finished = True


def test_subagent_init_uses_subagent_prompt_for_subagent_opt(make_subagent) -> None:
    sub = make_subagent("sa-prompt-test")

    tools = {t["function"]["name"]: t for t in sub.tools}
    assert tools["subagent_opt"]["function"]["description"] == SUBAGENT_DESCRIPTION
    assert tools["read"]["function"]["description"] == (
        ReadFunc.to_tool_schema()["function"]["description"]
    )
    # 主 Agent 版 schema 不受影响（SubAgent 定制走深拷贝，不改共享缓存对象）
    assert SubagentOptFunc.to_tool_schema()["function"]["description"] == MAIN_DESCRIPTION


def test_subagent_init_tolerates_registry_without_get_tools(make_subagent) -> None:
    """注册表桩只有 get_schemas（无 get_tools）时不崩，原样过滤。"""

    class _MinRegistry:
        def get_schemas(self):
            return (SubagentOptFunc.to_tool_schema(),)

    sub = make_subagent("sa-min-registry", parent=_FakeParent(registry=_MinRegistry()))

    names = [t["function"]["name"] for t in sub.tools]
    assert names == ["subagent_opt"]


# ── 执行层：SubAgent 可用 op / 拒绝 op ───────────────────


async def test_subagent_can_list_and_send_msg(make_subagent) -> None:
    main = _MainAgent()
    sub = make_subagent("sa-worker-1")
    peer = make_subagent("sa-worker-2")
    try:
        # list：子代理可用（列出当前所有 agent，含主 Agent 与自身）
        func = SubagentOptFunc(op="list")
        func.set_agent(sub)
        payload = json.loads(await func.execute())
        ids = {item["task_id"] for item in payload["agents"]}
        assert "main" in ids and "sa-worker-1" in ids

        # send_msg：子代理可向主 Agent 插话（from = 子代理 id）
        func = SubagentOptFunc(op="send_msg", task_id="main", content="进展报告")
        func.set_agent(sub)
        payload = json.loads(await func.execute())
        assert payload["ok"] is True
        assert payload["from"] == "sa-worker-1"
        items = main.drain_inbox_messages()
        assert len(items) == 1
        assert json.loads(items[0]) == {"from": "sa-worker-1", "content": "进展报告"}

        # send_msg：子代理也可向其他子代理插话（task_id = sa-xxx）
        func = SubagentOptFunc(op="send_msg", task_id="sa-worker-2", content="请汇合")
        func.set_agent(sub)
        payload = json.loads(await func.execute())
        assert payload["ok"] is True
        assert payload["to"] == "sa-worker-2"
        items = peer.drain_inbox_messages()
        assert [json.loads(x) for x in items] == [
            {"from": "sa-worker-1", "content": "请汇合"},
        ]
    finally:
        main._agent_finished = True


async def test_main_agent_cannot_use_send_msg(make_subagent) -> None:
    """send_msg 仅子代理（sa-xxx）可用：主 Agent 调用被拒且不投递消息。"""
    main = _MainAgent()
    target = make_subagent("sa-worker-target")
    try:
        func = SubagentOptFunc(op="send_msg", task_id="sa-worker-target", content="hi")
        func.set_agent(main)
        text = await func.execute()
    finally:
        main._agent_finished = True

    assert "仅子代理" in text
    assert "主 Agent" in text
    assert target.drain_inbox_messages() == []


async def test_subagent_can_wait_msg_for_inbox_message(make_subagent) -> None:
    """真实 SubAgent 调 op=wait_msg：等待到主 Agent 发来的消息后返回（不落入未知 op）。"""
    import asyncio

    sub = make_subagent("sa-wait-msg-real")

    async def deliver_soon() -> None:
        await asyncio.sleep(0.02)
        sub.deliver_user_message("main", "新指令")

    deliverer = asyncio.ensure_future(deliver_soon())
    try:
        func = SubagentOptFunc(op="wait_msg", timeout=5)
        func.set_agent(sub)
        payload = json.loads(await func.execute())
    finally:
        deliverer.cancel()
        await asyncio.gather(deliverer, return_exceptions=True)

    assert payload == {
        "timed_out": False,
        "count": 1,
        "messages": [{"from": "main", "content": "新指令"}],
    }
    assert sub.has_inbox_messages() is False


async def test_main_agent_cannot_use_wait_msg(make_subagent) -> None:
    """wait_msg 仅子代理（sa-xxx）可用：主 Agent 调用被拒且不等待。"""
    main = _MainAgent()
    try:
        func = SubagentOptFunc(op="wait_msg", timeout=5)
        func.set_agent(main)
        text = await func.execute()
    finally:
        main._agent_finished = True

    assert "仅子代理" in text
    assert "主 Agent" in text


@pytest.fixture
def sandbox():
    """每个用例使用独立 SandboxManager，结束后恢复全局状态。"""
    from src.core.sandbox_manager import (
        SandboxManager,
        clear_current_agent_id,
        get_sandbox_manager,
        set_sandbox_manager,
    )

    previous = get_sandbox_manager()
    manager = SandboxManager()
    set_sandbox_manager(manager)
    clear_current_agent_id()
    try:
        yield manager
    finally:
        manager.clear()
        set_sandbox_manager(previous)
        clear_current_agent_id()


async def test_subagent_can_release_own_lock(sandbox, tmp_path, make_subagent) -> None:
    path = str(tmp_path / "a.txt")
    assert sandbox.acquire_locks("sa-lock-1", [path], "write") == ""
    sub = make_subagent("sa-lock-1")

    func = SubagentOptFunc(op="release", file=path)
    func.set_agent(sub)
    text = await func.execute()

    assert "已释放" in text
    assert sandbox.get_lock_owner(path) == ""


@pytest.mark.parametrize("op", ["read", "wait", "kill", "wait_all"])
async def test_subagent_task_table_ops_rejected(op, make_subagent) -> None:
    """read/wait/kill/wait_all 操作主 Agent 独有任务表 → 子代理明确拒绝。"""
    sub = make_subagent(f"sa-deny-{op}")

    func = SubagentOptFunc(op=op, task_id="sa-any")
    func.set_agent(sub)
    text = await func.execute()

    assert "仅主 Agent 可用" in text
    assert "子代理可用 op: list/release/send_msg/wait_msg" in text
    # 不得落到「需要关联 Agent 上下文」的误导提示
    assert "需要关联 Agent 上下文" not in text


async def test_subagent_unknown_op_reports_supported_ops(make_subagent) -> None:
    sub = make_subagent("sa-unknown-op")

    func = SubagentOptFunc(op="pause")
    func.set_agent(sub)
    text = await func.execute()

    assert "未知操作: pause" in text
    assert "子代理支持: list/release/send_msg/wait_msg" in text
