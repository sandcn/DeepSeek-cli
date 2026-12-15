"""工具卡 markdown 流式发布回归：chunk 换行必须保真。

``EventDispatcher._on_tool_output`` 修复前先对每个事件 ``rstrip("\\n")``：
markdown 工具按块流式发布时块尾换行被删、纯空行 chunk 被丢弃，导致标题 /
段落 / 代码块粘连成一行。修复后 markdown 分支保留原始 chunk。
"""

from __future__ import annotations

from src.core.events.display_types import ToolOutputChunkEvent
from src.renderer.ansi import AnsiStreamRenderer
from src.tui._dispatcher import EventDispatcher


def _dispatch_markdown(chunks: list[str]) -> list[str]:
    cmds: list = []
    dispatcher = EventDispatcher(push_cmd=cmds.append)
    for text in chunks:
        dispatcher._on_tool_output(ToolOutputChunkEvent(
            label="tool-1", tool_id="tool-1", text=text,
            source="agent", markdown=True,
        ))
    return [cmd.text for cmd in cmds]


def test_markdown_chunks_keep_trailing_newlines_and_blank_chunks() -> None:
    chunks = ["# Title\n", "\n", "body line\n", "next\n"]
    texts = _dispatch_markdown(chunks)
    assert texts == chunks

    renderer = AnsiStreamRenderer(width=60)
    for text in texts:
        renderer.write(text)
    renderer.close()
    rendered = ["".join(run.text for run in line.runs) for line in renderer.take_lines()]
    assert rendered == ["Title", "", "body line", "next"]


def test_markdown_chunk_blank_only_is_not_dropped() -> None:
    texts = _dispatch_markdown(["\n"])
    assert texts == ["\n"]
