"""bash_opt 多 op（ops 数组）契约测试。

覆盖：
- 结果一律为 ``{"results": [...]}``（单个 op 也一样）；
- 多 op 按数组顺序执行，每项带自己的参数，元素缺省继承顶层任务级参数、可覆盖；
- 某项失败即停（后续 op 不执行）；
- 多张自动截图图片块按顺序合并进 ``result_blocks``；
- 非法 ops（缺失 / 空 / 非数组 / 元素非对象 / 缺 op）返回可读 ``error``；
- 以 ``(`` 开头的成功文本（kill）不被误判为错误；
- 旧的顶层 ``op`` 参数已删除（不再可用）；
- ``display_params`` 对多 op 的展示。
"""

from __future__ import annotations

import json
from collections import deque

import pytest

from src.tools._screenshot import CaptureResult
from src.tools._window_input.result import InputResult
from src.tools.bash_opt import BashOptFunc


class _Agent:
    """最小 Agent 替身：后台任务表 + 移除接口。"""

    def __init__(self, tasks=None) -> None:
        self._background_tasks = dict(tasks or {})
        self.removed: list[str] = []

    def _remove_background_task(self, task_id):
        rec = self._background_tasks.pop(task_id, None)
        if rec is not None:
            self.removed.append(task_id)
        return rec


def _read_rec(text: str) -> dict:
    return {
        "task_id": None, "task": None, "done": False, "status": "running",
        "mode": "pipe", "read_buffer": deque([text]),
        "read_buffer_len": len(text),
    }


# ── 结果形态：results 列表 ──────────────────────────────


@pytest.mark.asyncio
async def test_single_op_is_wrapped_in_results() -> None:
    """单个 op 也返回 {"task_id"?, "results": [{op, ok, ...}]}。"""
    agent = _Agent({"bg-1": _read_rec("hello\n")})
    func = BashOptFunc(task_id="bg-1", ops=[{"op": "read"}])
    func.set_agent(agent)
    payload = json.loads(await func.execute())

    assert list(payload) == ["task_id", "results"]
    assert payload["task_id"] == "bg-1"
    assert len(payload["results"]) == 1
    item = payload["results"][0]
    assert item["op"] == "read" and item["ok"] is True
    assert item["output"] == "hello\n"


# ── 多 op 顺序执行 + 参数继承 / 覆盖 ─────────────────────


@pytest.mark.asyncio
async def test_multiple_ops_execute_in_order_with_own_params() -> None:
    agent = _Agent({
        "bg-1": _read_rec("".join(f"a{i}\n" for i in range(1, 6))),
        "bg-2": _read_rec("b\n"),
    })
    func = BashOptFunc(
        task_id="bg-1",
        max_lines=2,
        ops=[
            {"op": "read"},  # 继承顶层 task_id / max_lines
            {"op": "read", "task_id": "bg-2", "max_lines": 0},  # 元素覆盖
        ],
    )
    func.set_agent(agent)
    payload = json.loads(await func.execute())

    assert [item["op"] for item in payload["results"]] == ["read", "read"]
    first, second = payload["results"]
    assert first["task_id"] == "bg-1"
    assert first["output"] == "a4\na5\n"
    assert first["max_lines"] == 2
    assert second["task_id"] == "bg-2"
    assert second["output"] == "b\n"
    assert second["max_lines"] == 0
    # 第一个元素参数不泄漏到第二个元素（不按行截断 → 完整输出）
    assert second["total_lines"] == 1


# ── 出错即停 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_error_stops_remaining_ops(monkeypatch) -> None:
    """某项失败即停：后续 op 不执行（结果只含已执行项与失败项）。"""
    monkeypatch.setattr(
        BashOptFunc, "_image_capability_error",
        staticmethod(lambda agent: "(当前模型未声明图像输入（测试）)"),
    )
    agent = _Agent({"bg-1": {"pid": 4242}, "bg-2": _read_rec("should-not-read\n")})
    func = BashOptFunc(task_id="bg-1", ops=[
        {"op": "screenshot"},
        {"op": "read", "task_id": "bg-2"},
    ])
    func.set_agent(agent)
    payload = json.loads(await func.execute())

    assert len(payload["results"]) == 1
    item = payload["results"][0]
    assert item["op"] == "screenshot" and item["ok"] is False
    assert "图像输入" in item["error"]
    # 第二个 op 未执行：bg-2 的 read_buffer 未被消费
    assert len(agent._background_tasks["bg-2"]["read_buffer"]) == 1


@pytest.mark.asyncio
async def test_parenthesized_success_text_is_not_error(monkeypatch) -> None:
    """以 "(" 开头的成功文本（kill 报告）按成功处理（ok=True）。"""
    monkeypatch.setattr("src.tools.bash_opt.kill_process_tree",
                        lambda *args, **kwargs: None)
    agent = _Agent({"bg-1": {"pid": 4242, "task": None}})
    func = BashOptFunc(task_id="bg-1", ops=[{"op": "kill"}])
    func.set_agent(agent)
    payload = json.loads(await func.execute())

    item = payload["results"][0]
    assert item["op"] == "kill" and item["ok"] is True
    assert item["text"].startswith("(已杀死后台任务 bg-1")
    assert "bg-1" not in agent._background_tasks


# ── 非法 ops ────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("ops,needle", [
    (None, "缺少 ops 参数"),
    ([], "ops 不能为空"),
    ("read", "ops 必须是数组"),
    ({"op": "read"}, "ops 必须是数组"),
    ([{"op": "read"}, "kill"], "第 2 项必须是对象"),
    ([{"x": 1}], "缺少 op 字段"),
])
async def test_invalid_ops_returns_error(ops, needle) -> None:
    func = BashOptFunc(task_id="bg-1", ops=ops)
    func.set_agent(_Agent({"bg-1": _read_rec("x\n")}))
    payload = json.loads(await func.execute())
    assert payload["results"] == []
    assert payload["task_id"] == "bg-1"
    assert needle in payload["error"]


@pytest.mark.asyncio
async def test_legacy_top_level_op_is_rejected() -> None:
    """旧的顶层 op 参数已删除：from_args 忽略它 → 报缺少 ops。"""
    func = BashOptFunc.from_args({"task_id": "bg-1", "op": "read"})
    func.set_agent(_Agent({"bg-1": _read_rec("x\n")}))
    payload = json.loads(await func.execute())
    assert payload["results"] == []
    assert "缺少 ops 参数" in payload["error"]


# ── 多张自动截图图片块合并 ──────────────────────────────


def _png_bytes(width: int = 4, height: int = 3) -> bytes:
    from src.tools._screenshot import png

    rgb = bytes((index * 37) & 0xFF for index in range(width * height * 3))
    return png.encode_png_rgb(width, height, rgb)


@pytest.mark.asyncio
async def test_multiple_ops_merge_auto_screenshots_in_order(
        monkeypatch, tmp_path) -> None:
    import src.paths as paths

    monkeypatch.setattr(paths, "CHAT_ATTACHMENTS_DIR", tmp_path / "attachments")
    monkeypatch.setattr(
        BashOptFunc, "_image_capability_error", staticmethod(lambda agent: None))
    png = _png_bytes()

    async def fake_capture(self, rec, *, crop, window, screen):
        return {
            "result": CaptureResult(
                path="", width=800, height=600, window_pid=4242,
                window_title="demo", backend="fake", window_x=10, window_y=20),
            "data": png,
            "region": None,
        }

    calls: list[str] = []

    async def fake_send(self, pid, act):
        calls.append(act.name)
        return InputResult(action=act.name, backend="fake", window_pid=4242,
                           window_title="demo", detail={})

    monkeypatch.setattr(BashOptFunc, "_screenshot_target", fake_capture)
    monkeypatch.setattr(BashOptFunc, "_send_input_with_retry", fake_send)

    agent = _Agent({"bg-1": {"pid": 4242}})
    func = BashOptFunc(task_id="bg-1", ops=[
        {"op": "click", "x": 120, "y": 80},
        {"op": "type", "text": "hello"},
    ])
    func.set_agent(agent)
    text = await func.execute()

    payload = json.loads(text)
    assert [item["op"] for item in payload["results"]] == ["click", "type"]
    assert all(item["ok"] for item in payload["results"])
    assert all("screenshot" in item for item in payload["results"])
    # 输入按 ops 顺序执行
    assert calls == ["click", "type"]
    # 两张自动截图图片块按顺序合并（首个 text 块为整个 results 文本）
    blocks = func.result_blocks
    assert blocks is not None and len(blocks) == 3
    assert blocks[0] == {"type": "text", "text": text}
    assert [block["type"] for block in blocks[1:]] == ["image", "image"]
    for block in blocks[1:]:
        assert block["attachment"]["attachmentId"].startswith("sha256:")


# ── display_params ──────────────────────────────────────


def test_display_params_multiple_ops() -> None:
    text = BashOptFunc.display_params({
        "task_id": "bg-1",
        "ops": [{"op": "click", "x": 1, "y": 2}, {"op": "type", "text": "hi"}],
    })
    assert text == "'click,type bg-1'"


def test_display_params_single_op_keeps_legacy_format() -> None:
    assert BashOptFunc.display_params({
        "task_id": "bg-1",
        "ops": [{"op": "screenshot", "window": "title:demo"}],
    }) == "'screenshot bg-1 window=title:demo'"
