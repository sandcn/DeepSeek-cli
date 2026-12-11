"""read 工具上屏输出 — 纯文本（无语法高亮）回归测试。

背景（用户需求 2026-12-11：删除 read 工具的语法高亮）：``display()`` 曾用
Pygments 把文件内容渲染为 256 色 ANSI 再经 ``_publish_tool_text`` 上屏。
删除后要求：

- 上屏内容为**纯文本**（不含任何 ESC 转义序列）；
- 行号前缀与读取范围一致（行号范围读取时从实际起始行号起）；
- 事件仍携带 ``chat_hidden=True``（聊天区工具卡只显示标题行）；
- 返回给大模型的结果（``execute()`` 文本）不受影响。
"""

from __future__ import annotations

import pytest

from src.core.events.display_bus import DisplayEventBus
from src.core.events.display_types import ToolOutputChunkEvent
from src.tools.read import ReadFunc


def _capture_bus(monkeypatch) -> tuple[DisplayEventBus, list]:
    """把 ``emit`` 的默认总线替换为独立测试总线，返回 (bus, 事件列表)。"""
    import src.core.events.publish as publish_mod

    bus = DisplayEventBus()
    events: list = []

    def _record(event) -> None:
        if isinstance(event, ToolOutputChunkEvent):
            events.append(event)

    bus.subscribe(_record)
    monkeypatch.setattr(publish_mod, "default_bus", lambda: bus)
    return bus, events


@pytest.mark.asyncio
async def test_read_display_publishes_plain_text_without_highlight(monkeypatch, tmp_path) -> None:
    path = tmp_path / "demo.py"
    path.write_text("def f():\n    return 1\n", encoding="utf-8")

    _, events = _capture_bus(monkeypatch)
    tool = ReadFunc(str(path))
    output = await tool.display()

    # 返回给大模型的内容不变（整文件 + 路径头 + 原始正文）
    assert output == f"文件: {path}\ndef f():\n    return 1\n"

    assert len(events) == 1, "成功读取应只上屏一次内容块"
    event = events[0]
    assert event.chat_hidden is True, "read 内容行仍应标记为聊天卡隐藏"
    assert event.markdown is False
    assert "\x1b" not in event.text, "删除语法高亮后不得残留 ANSI 转义序列"
    # 行号列宽沿用原实现（最小 2 位，右对齐），断言去空白后的行内容
    assert [line.strip() for line in event.text.splitlines()] == [
        "1 def f():",
        "2     return 1",
    ]


@pytest.mark.asyncio
async def test_read_display_line_numbers_follow_read_range(monkeypatch, tmp_path) -> None:
    path = tmp_path / "demo.txt"
    path.write_text("a\nb\nc\nd\n", encoding="utf-8")

    _, events = _capture_bus(monkeypatch)
    tool = ReadFunc(str(path), start_line=2, end_line=3)
    output = await tool.display()

    assert output == f"文件: {path}\nb\nc\n"
    assert len(events) == 1
    assert [line.strip() for line in events[0].text.splitlines()] == ["2 b", "3 c"]
    assert "\x1b" not in events[0].text


@pytest.mark.asyncio
async def test_read_display_error_path_keeps_error_message(monkeypatch, tmp_path) -> None:
    """读取失败（文件不存在）仍照常上屏错误提示，不走内容上屏通道。"""
    _, events = _capture_bus(monkeypatch)
    tool = ReadFunc(str(tmp_path / "missing.txt"))
    output = await tool.display()

    assert output.startswith("(文件不存在")
    assert len(events) == 1
    assert "x" in events[0].text and "文件不存在" in events[0].text
    assert events[0].chat_hidden is False
