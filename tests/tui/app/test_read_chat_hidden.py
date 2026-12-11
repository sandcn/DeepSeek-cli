"""read 工具卡聊天区渲染 — 隐藏内容行（纯文本）回归测试。

实时路径：``ReadFunc.display`` 经 ``Func._publish_tool_text(chat_hidden=True)``
上屏内容行 → ``ToolOutputCmd(chat_hidden=True)`` → ``AppModel.append_tool_output``
登记 ``_chat_hidden_lines`` → ``tool_card_lines`` 聊天卡跳过这些行（只留标题行）。

本测试锚定删除语法高亮后的端到端显示契约：内容行仍进入工具块数据（轨迹可见），
但不出现在聊天卡正文，且不残留「… 后 N 行省略」提示。
"""

from __future__ import annotations

from src.tui._const import ToolOpenCmd, ToolOutputCmd
from src.tui.app.apply import apply_cmd
from src.tui.app.model import AppModel
from src.tui.app.toolcard import tool_card_lines


def _card_text(model: AppModel, tool_id: str, width: int = 60) -> str:
    block = model.tool_boxes[tool_id]
    return "\n".join(
        run.text for line in tool_card_lines(block, width) for run in line
    )


def test_read_chat_card_shows_title_only_for_plain_content() -> None:
    model = AppModel()
    apply_cmd(model, ToolOpenCmd(tool_name="read", tool_id="call-read", detail="demo.py"))
    apply_cmd(model, ToolOutputCmd(
        text=" 1 def f():\n 2     return 1", tool_id="call-read", chat_hidden=True,
    ))

    block = model.tool_boxes["call-read"]
    # 数据保留（轨迹 / 详情视图可见）
    assert "def f():" in "\n".join(line.plain for line in block.lines)
    # 聊天卡只显示标题行
    card = _card_text(model, "call-read")
    assert "Read" in card
    assert "demo.py" in card
    assert "def f():" not in card
    assert "return 1" not in card
    # 全隐藏时不留省略提示
    assert "省略" not in card


def test_read_chat_card_keeps_error_line_visible() -> None:
    """错误提示不标记 chat_hidden，聊天卡照常显示（不受隐藏逻辑影响）。"""
    model = AppModel()
    apply_cmd(model, ToolOpenCmd(tool_name="read", tool_id="call-err", detail="missing.txt"))
    apply_cmd(model, ToolOutputCmd(
        text="  x (文件不存在: missing.txt)", tool_id="call-err",
    ))

    card = _card_text(model, "call-err")
    assert "文件不存在" in card
