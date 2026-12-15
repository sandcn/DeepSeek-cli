"""流式模型/渲染协调修复回归（AppModel / ToolCard / 历史回放）。

1. resize（reflow）后开放块计数归零必须同步清理首次提交偏移——否则关闭时
   前向引用重渲染按陈旧偏移截断 committed_lines（前序块行丢失）。
2. 工具卡 markdown 流式正文 resize 后继续追加必须使用新宽度渲染器（修复前
   复用旧宽度渲染器，新旧宽度行混排）。
3. 历史回放（DisplayMsgsCmd）保留 content/reasoning 原始行首缩进与行尾空白。
4. 开放块稳定行缓存不再要求 rows/ids 列表对象身份（行标识前缀一致即可复用）。
5. 前向引用重渲染替换 committed_lines 列表对象（StaticLines 前缀缓存失效）。
6. resize 重排不得把未提交区（前面有开放块）的关闭块提前写入 committed_lines。
7. 新一轮无内容输出时 reopen/close 通道不得回头重复处理上一轮已关闭块。
"""

from __future__ import annotations

from src.renderer.ansi import AnsiStreamRenderer
from src.renderer.ansi.helpers import AnsiLine
from src.tui._const import (
    ContentCmd, DisplayMsgsCmd, MainPhaseCmd, PhaseDoneCmd, ReasoningCmd,
    UserMsgCmd,
)
from src.tui.app.apply import apply_cmd
from src.tui.app.chat_view import _build_open_children
from src.tui.app.model import AppModel
from src.tui.app.toolcard import tool_card_lines


def _plain(lines) -> list[str]:
    return ["".join(r.text for r in line.runs) for line in lines]


def test_reflow_resets_open_block_offset_before_close_rerender() -> None:
    model = AppModel()
    model.width = 80
    apply_cmd(model, UserMsgCmd(text="u" * 70))
    for ch in "[TOC]\n\n# Heading\n\nbody text\n":
        apply_cmd(model, ContentCmd(text=ch))
    model.reflow_committed(40)
    content_block = model.blocks[1]
    assert content_block.committed_line_count == 0
    assert "_first_committed_offset" not in content_block.extra

    apply_cmd(model, PhaseDoneCmd(phase="content"))
    lines = _plain(model.committed_lines)
    # 用户消息在 40 列下折为两行 + 卡片尾空行必须保留（旧偏移截断会删掉空行）
    assert lines[0].startswith("> u")
    assert lines[1].startswith("> u")
    assert lines[2] == ""
    assert lines[3] == "▍💬 回答"


def test_tool_markdown_resize_then_stream_uses_new_width_renderer() -> None:
    model = AppModel()
    model.width = 80
    model.open_tool_box("t1", "web_fetch", "https://example.com")
    model.append_tool_markdown(
        "t1",
        "| aaaaaaaaaa | bbbbbbbbbb | cccccccccc |\n"
        "|---|---|---|\n"
        "| 1 | 2 | 3 |\n\nafter\n\n",
    )
    block = model.blocks[0]
    # 终端 resize：宽度 40 → markdown 正文内容宽 38
    model.width = 40
    tool_card_lines(block, 40, 0, None)
    assert block.extra["_tool_md_render_width"] == 38
    assert block.extra["_tool_md_renderer"]._width == 38

    model.append_tool_markdown(
        "t1",
        "second table:\n\n"
        "| aaaaaaaaaa | bbbbbbbbbb | cccccccccc |\n"
        "|---|---|---|\n"
        "| 1 | 2 | 3 |\n\nend\n\n",
    )
    got = _plain(block.extra["_tool_md_lines"])
    ref_renderer = AnsiStreamRenderer(width=38)
    ref_renderer.write(block.extra["_tool_md_source"])
    ref_renderer.close()
    assert got == _plain(ref_renderer.take_lines())


def test_replay_preserves_leading_indentation() -> None:
    source = "    indented code line\n    second line\n"
    stream_renderer = AnsiStreamRenderer(width=60)
    stream_renderer.write(source)
    stream_renderer.close()
    stream_lines = _plain(stream_renderer.take_lines())

    model = AppModel()
    model.width = 60
    apply_cmd(model, DisplayMsgsCmd(messages=[
        {"role": "assistant", "content": source},
    ]))
    replay = _plain(model.committed_lines)
    assert replay[0] == "▍💬 回答"
    # 卡片尾空行（trailer）之外，回放正文与流式渲染完全一致
    assert replay[1:] == stream_lines + [""]


def test_open_block_stable_prefix_reuse_without_list_identity() -> None:
    from src.tui.app.model import ChatBlock

    block = ChatBlock("content")
    block.preview_lines = [AnsiLine.of(f"preview {i}") for i in range(5)]
    _build_open_children(block, 0, 60, 0, True, "a")
    cache = block._open_children_cache
    old_order = cache._stable_src[6]
    old_lines = cache._stable_src[7]

    _build_open_children(block, 0, 60, 0, True, "b")
    assert cache._stable_src[6] is old_order
    assert cache._stable_src[7] is old_lines


def test_forward_ref_rerender_replaces_committed_lines_list() -> None:
    model = AppModel()
    model.width = 60
    for ch in "see [link][1]\n\n[1]: https://example.com\n":
        apply_cmd(model, ContentCmd(text=ch))
    before = model.committed_lines
    apply_cmd(model, PhaseDoneCmd(phase="content"))
    after = model.committed_lines
    assert after is not before
    joined = "\n".join(_plain(after))
    assert "https://example.com" in joined
    assert "[?1]" not in joined


def test_reflow_does_not_commit_closed_block_behind_open_block() -> None:
    model = AppModel()
    model.width = 80
    open_block = model.append_block("content", [AnsiLine.of("open")])
    open_block.source_text = "open line\n"
    closed_block = model.append_block("content", [AnsiLine.of("old")])
    closed_block.closed = True
    closed_block.source_text = "closed block line\n"
    closed_block.committed_line_count = 0

    model.reflow_committed(40)
    assert closed_block.committed_line_count == 0
    assert "_first_committed_offset" not in closed_block.extra
    assert model.committed_lines == []


def test_reopen_content_without_new_content_skips_old_block_rerender() -> None:
    model = AppModel()
    model.width = 60
    for ch in "see [x][1]\n\n[1]: http://a\n":
        apply_cmd(model, ContentCmd(text=ch))
    apply_cmd(model, PhaseDoneCmd(phase="content"))

    calls: list = []
    orig = model._rerender_block_from_source

    def _spy(block):
        calls.append(block)
        return orig(block)

    model._rerender_block_from_source = _spy
    apply_cmd(model, MainPhaseCmd(phase="thinking"))
    assert model.content_block_index == -1
    apply_cmd(model, ReasoningCmd(text="thinking...\n"))
    apply_cmd(model, PhaseDoneCmd(phase="reasoning"))
    apply_cmd(model, PhaseDoneCmd(phase="segment_end"))
    assert calls == []

    joined = "\n".join(_plain(model.committed_lines))
    assert joined.count("see x ①") == 1
    assert joined.count("▍💬 回答") == 1


def test_close_content_is_idempotent() -> None:
    model = AppModel()
    model.width = 60
    apply_cmd(model, ContentCmd(text="hello world\n"))
    apply_cmd(model, PhaseDoneCmd(phase="content"))
    snapshot = _plain(model.committed_lines)
    model.close_content()
    assert _plain(model.committed_lines) == snapshot
