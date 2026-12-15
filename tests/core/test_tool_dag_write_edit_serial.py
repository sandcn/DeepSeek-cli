"""ToolDAG 规则 e 回归：write / edit 不能并行（不同文件也不行）。

需求：write、edit 两个工具之间任意两次调用都不得并行（包括不同文件、
不同工具名、同一工具名）；其他写工具（cp / mv / rm / mkdir）保持原有
路径依赖行为（不同路径仍可并行）。
"""

from __future__ import annotations

import asyncio

import pytest

from src.core.tool_dag import ToolDAG


class _Meta:
    def __init__(self, tool_category: str = "general") -> None:
        self.tool_category = tool_category
        self.parallel_safe = tool_category == "read"
        self.requires_terminal = False


class _Registry:
    """最小 metadata 桩：只提供 ToolDAG 构建所需字段。"""

    _METADATA = {
        "write": _Meta("write"),
        "edit": _Meta("write"),
        "cp": _Meta("write"),
        "mv": _Meta("write"),
        "rm": _Meta("write"),
        "mkdir": _Meta("write"),
        "read": _Meta("read"),
        "grep": _Meta("read"),
        "bash": _Meta("bash"),
    }

    def get_metadata(self, name: str):
        return self._METADATA.get(name, _Meta("general"))


def _write(tc_id: str, path: str, content: str = "x") -> dict:
    return {
        "id": tc_id,
        "name": "write",
        "arguments": {"file_path": path, "content": content},
    }


def _edit(tc_id: str, path: str) -> dict:
    return {
        "id": tc_id,
        "name": "edit",
        "arguments": {"file_path": path, "old_string": "a", "new_string": "b"},
    }


def _layers(tool_calls: list[dict]) -> list[list[str]]:
    dag = ToolDAG(tool_calls, _Registry())
    layers = dag.topological_sort()
    assert layers is not None
    return layers


def test_write_and_edit_different_files_are_serialized() -> None:
    layers = _layers([_write("w1", "a.txt"), _edit("e1", "b.txt")])
    assert layers == [["w1"], ["e1"]]


def test_edit_and_write_different_files_preserve_original_order() -> None:
    layers = _layers([_edit("e1", "a.txt"), _write("w1", "b.txt")])
    assert layers == [["e1"], ["w1"]]


def test_two_writes_and_two_edits_total_order() -> None:
    layers = _layers([
        _write("w1", "a.txt"),
        _edit("e1", "b.txt"),
        _write("w2", "c.txt"),
        _edit("e2", "d.txt"),
    ])
    assert layers == [["w1"], ["e1"], ["w2"], ["e2"]]


def test_other_write_tools_parallel_on_different_paths() -> None:
    calls = [
        {"id": "cp1", "name": "cp",
         "arguments": {"source": "src1.txt", "destination": "dst1.txt"}},
        {"id": "mv1", "name": "mv",
         "arguments": {"source": "src2.txt", "destination": "dst2.txt"}},
        {"id": "rm1", "name": "rm", "arguments": {"path": "gone.txt"}},
        {"id": "mk1", "name": "mkdir", "arguments": {"path": "newdir"}},
    ]
    layers = _layers(calls)
    assert len(layers) == 1
    assert set(layers[0]) == {"cp1", "mv1", "rm1", "mk1"}


def test_write_and_other_write_tool_not_serialized_on_different_paths() -> None:
    calls = [
        _write("w1", "a.txt"),
        {"id": "cp1", "name": "cp",
         "arguments": {"source": "src.txt", "destination": "dst.txt"}},
    ]
    layers = _layers(calls)
    assert len(layers) == 1
    assert set(layers[0]) == {"w1", "cp1"}


def test_same_path_other_write_tools_still_serialized() -> None:
    calls = [
        {"id": "rm1", "name": "rm", "arguments": {"path": "same.txt"}},
        _write("w1", "same.txt"),
    ]
    layers = _layers(calls)
    # 同路径写/删仍按 original_order 串行（既有路径依赖不变）
    assert layers == [["rm1"], ["w1"]]


def test_add_batch_serializes_new_write_edit_with_existing_nodes() -> None:
    dag = ToolDAG([_write("w1", "a.txt")], _Registry())
    dag.add_batch(
        [_edit("e1", "b.txt"), _write("w2", "c.txt")],
        _Registry(),
        prev_non_dispatch_ids=None,
    )
    layers = dag.topological_sort()
    assert layers is not None
    assert layers == [["w1"], ["e1"], ["w2"]]


class _Agent:
    agent_type = "main"


class _ConcurrencyProbe:
    """记录工具执行的重叠情况（用于验证调度器实际不并行执行 write/edit）。"""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.started: list[str] = []
        self.events: list[tuple[str, str]] = []

    def make_registry(self) -> "_Registry":
        probe = self

        class _Tool:
            def __init__(self, name: str, arguments: dict) -> None:
                self.name = name
                self.arguments = arguments
                self.agent_type = "main"

            async def execute(self) -> str:
                probe.active += 1
                probe.max_active = max(probe.max_active, probe.active)
                path = self.arguments.get("file_path", "?")
                probe.started.append(path)
                probe.events.append(("start", path))
                try:
                    await asyncio.sleep(0.05)
                finally:
                    probe.active -= 1
                    probe.events.append(("end", path))
                return "ok"

        class _DispatchRegistry(_Registry):
            def dispatch(self, name: str, arguments: dict, agent=None):
                return _Tool(name, arguments)

        return _DispatchRegistry()


@pytest.mark.asyncio
async def test_concurrent_schedule_calls_do_not_run_write_edit_in_parallel() -> None:
    """并发 schedule（并发 SubAgent 场景）的 write/edit 不得重叠执行。"""
    from src.core.tool_executor_async import ToolScheduler

    probe = _ConcurrencyProbe()
    scheduler = ToolScheduler(registry=probe.make_registry())
    try:
        results = await asyncio.gather(
            scheduler.schedule(
                [{"id": "w1", "name": "write",
                  "arguments": {"file_path": "a.txt", "content": "x"}}],
                agent_ref=_Agent(),
            ),
            scheduler.schedule(
                [{"id": "e1", "name": "edit",
                  "arguments": {"file_path": "b.txt", "old_string": "a", "new_string": "b"}}],
                agent_ref=_Agent(),
            ),
        )
    finally:
        scheduler._reset_global_state()

    assert probe.max_active == 1
    assert probe.started == ["a.txt", "b.txt"]
    # 两个并发 schedule 都拿到各自工具的完整结果（互斥锁等待不得导致提前返回）
    assert {item[0] for batch in results for item in batch} == {"w1", "e1"}


@pytest.mark.asyncio
async def test_cycle_fallback_still_serializes_write_edit() -> None:
    """DAG 显式依赖成环走并发兜底时，write/edit 仍需串行。"""
    from src.core.tool_executor_async import ToolScheduler

    probe = _ConcurrencyProbe()
    scheduler = ToolScheduler(registry=probe.make_registry())
    calls = [
        {"id": "call_w1", "name": "write",
         "arguments": {"file_path": "a.txt", "content": "ref $call_e1"}},
        {"id": "call_e1", "name": "edit",
         "arguments": {"file_path": "b.txt", "old_string": "a", "new_string": "ref $call_w1"}},
    ]
    try:
        await scheduler.schedule(calls, agent_ref=_Agent())
    finally:
        scheduler._reset_global_state()

    assert probe.max_active == 1
    assert set(probe.started) == {"a.txt", "b.txt"}


def test_reverse_explicit_dependency_does_not_cycle_and_stays_serial() -> None:
    # w1 显式引用后一个 edit 节点（反向依赖 call_e1 → call_w1）：
    # 规则 e 检测到该方向已可达后跳过补边，DAG 不成环且二者仍分属不同层。
    calls = [
        {"id": "call_w1", "name": "write",
         "arguments": {"file_path": "a.txt", "content": "ref $call_e1"}},
        {"id": "call_e1", "name": "edit",
         "arguments": {"file_path": "b.txt", "old_string": "a", "new_string": "b"}},
    ]
    dag = ToolDAG(calls, _Registry())
    assert dag.has_cycle() is False
    layers = dag.topological_sort()
    assert layers is not None
    assert layers == [["call_e1"], ["call_w1"]]
