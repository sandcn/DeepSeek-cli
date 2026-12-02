"""流式 markdown 渲染回归：无语言围栏首行内容 + 前向引用收尾重渲染。

覆盖两个真实缺陷（同一「流式增量看不到后续文本」根因的两处表现）：

1. **无语言围栏的首行内容被当作语言吞掉**：解析器此前对 `` ``` ``（无 info
   string）延迟识别（``deferred fence``），把下一行当作语言名——当该行恰好是
   常见语言名（``python`` / ``c`` / ``js`` / ``bash``）或 mermaid 关键字时，
   整行内容丢失（`` ```\\nc\\n``` `` 渲染出空代码块）。修复后围栏行完整即
   立即开始代码块（CommonMark 语义：info string 只在围栏行上）。
2. **工具卡 markdown 正文的前向引用不修正**：参考式链接定义位于引用之后时，
   流式渲染先产出 ``[?id]`` 占位；主内容通道由 ``AppModel`` 关闭时整块重渲染
   修正，工具卡正文此前无对应处理（永久停留占位）。修复后工具卡关闭时按完整
   源文本重渲染（判据与主通道共用 ``_forward_ref.needs_final_rerender``）。
"""

from __future__ import annotations

import pytest

from src.renderer.ansi import AnsiStreamRenderer
from src.tui.app._forward_ref import needs_final_rerender
from src.tui.app.model import AppModel


def _line_texts(lines) -> list:
    """AnsiLine 列表 → 纯文本行（断言用）。"""
    return ["".join(r.text for r in line.runs) for line in lines]


def _one_shot(text: str, width: int = 80) -> list:
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    renderer.close()
    return _line_texts(renderer.take_lines())


def _stream(text: str, chunks: list, width: int = 80) -> list:
    renderer = AnsiStreamRenderer(width=width)
    for chunk in chunks:
        renderer.write(chunk)
    renderer.close()
    return _line_texts(renderer.take_lines())


# ── 1. 无语言围栏：首行是代码内容，不是语言 ──────────────


@pytest.mark.parametrize("first_line", ["python", "c", "js", "bash", "mermaid"])
def test_fenceless_code_block_first_line_kept_as_content(first_line: str) -> None:
    """`` ``` `` 后首行恰为语言名时不得被吞成 info string（内容不丢）。"""
    text = f"```\n{first_line}\nprint(1)\n```\n"
    texts = _one_shot(text)
    assert texts == ["```", first_line, "print(1)", "```"], texts


def test_fenceless_code_block_streaming_same_as_one_shot() -> None:
    """逐字符流式写入与一次性渲染结果一致（围栏识别不依赖后续行）。"""
    text = "```\nc\n```\n"
    assert _stream(text, list(text)) == _one_shot(text)


def test_explicit_fence_lang_still_parsed() -> None:
    """围栏行显式语言仍正常识别（修复不得回退语言标注）。"""
    texts = _one_shot("```python\nprint(1)\n```\n")
    assert texts[0] == "```python [python]", texts
    assert texts[1] == "print(1)"


def test_explicit_fence_lang_streaming_same_as_one_shot() -> None:
    text = "```python\nprint(1)\n```\n"
    assert _stream(text, list(text)) == _one_shot(text)


def test_fenceless_code_block_inside_quote_keeps_content() -> None:
    """引用块内无语言围栏同样不吞首行内容。"""
    texts = _one_shot("> ```\n> c\n> ```\n")
    assert any("c" in line for line in texts), texts
    assert not any("[c]" in line for line in texts), texts


# ── 2. 列表续行以行内格式开头时不得降级为独立段落 ───────


def test_list_continuation_starting_with_inline_code_keeps_order() -> None:
    """续行以反引号开头时仍属列表内容（修复前顺序错乱 + 缩进丢失）。

    修复前续行判定只在「字母快速通道」内执行：``  `instructions` 结构`` 这类
    行掉到段落 fallback，被当作新段落缓冲，随后又被后续续行越过——输出顺序
    变成「首行 → 全部续行 → 段落」，内容错位。
    """
    text = (
        "- 第一行\n"
        "  或 `\"responses\"` 说明\n"
        "  `instructions` 结构\n"
        "  最后一行\n"
    )
    assert _one_shot(text) == [
        "• 第一行",
        "  或 \"responses\" 说明",
        "  instructions 结构",
        "  最后一行",
    ]


def test_list_continuation_starting_with_quote_char() -> None:
    """续行以引号开头（表格/JSON 片段常见）同样对齐列表内容列。"""
    text = '- 参数\n  "completions" 为默认值\n'
    assert _one_shot(text) == ["• 参数", '  "completions" 为默认值']


def test_list_continuation_starting_with_bold_marker() -> None:
    """续行以 ``**`` 开头时保持列表缩进（不当作新段落）。"""
    text = "- 说明\n  **重点** 内容\n"
    assert _one_shot(text) == ["• 说明", "  重点 内容"]


def test_paragraph_after_blank_line_is_not_swallowed_by_list() -> None:
    """空行打断列表后，非缩进段落仍是独立段落（并以 1 个空行分隔）。"""
    assert _one_shot("- 项\n\n独立段落\n") == ["• 项", "", "独立段落"]


def test_indented_paragraph_after_blank_line_belongs_to_list_item() -> None:
    """空行后缩进到列表内容列的段落按 CommonMark 属列表项第二段。

    列表项内的第二段同样保留 1 个空行分隔（修复前空行被无条件吞掉，
    ``• 项`` 与 ``  第二段`` 紧贴）。
    """
    assert _one_shot("- 项\n\n  第二段\n") == ["• 项", "", "  第二段"]


# ── 3. 前向引用判据（单一真源） ─────────────────────────


@pytest.mark.parametrize("source", [
    "[TOC]\n",
    "[[toc]]\n",
    "见 [a][1]\n\n[1]: https://x.y\n",
    "> [1]: https://x.y\n",
    "> > [TOC]\n",
])
def test_needs_final_rerender_hits(source: str) -> None:
    assert needs_final_rerender(source) is True


@pytest.mark.parametrize("source", [
    "",
    "普通段落\n",
    "脚注 [^1]\n\n[^1]: 内容\n",
    "[//]: # (注释)\n",
    "代码里的字符组 [^abc]$ 不是脚注定义\n",
])
def test_needs_final_rerender_misses(source: str) -> None:
    assert needs_final_rerender(source) is False


# ── 3. 工具卡 markdown 前向引用收尾重渲染 ────────────────


def _tool_md_texts(block) -> list:
    lines = list(block.extra.get("_tool_md_lines") or [])
    lines += list(block.extra.get("_tool_md_preview") or [])
    return _line_texts(lines)


def _tool_block_with_chunks(chunks: list):
    model = AppModel()
    model.width = 80
    model.open_tool_box("t1", "web_fetch", "")
    block = model.tool_boxes["t1"]
    for chunk in chunks:
        model.append_tool_markdown("t1", chunk)
    return model, block


def test_tool_markdown_forward_ref_fixed_on_close() -> None:
    """定义晚于引用（且被中间段落隔开）时，关闭后占位被修正为真实链接。"""
    model, block = _tool_block_with_chunks([
        "见 [a][1]\n\n",
        "中间段落\n\n",
        "[1]: https://x.y\n",
    ])
    assert "[?1]" in "\n".join(_tool_md_texts(block))

    model.close_tool_box("t1", True)

    text = "\n".join(_tool_md_texts(block))
    assert "[?1]" not in text
    assert "https://x.y" in text
    assert "中间段落" in text


def test_tool_markdown_without_forward_ref_not_rerendered() -> None:
    """无前向引用结构时不做整块重渲染（不追加引用链接附录）。"""
    model, block = _tool_block_with_chunks(["# 标题\n\n正文\n"])
    before = _tool_md_texts(block)

    model.close_tool_box("t1", True)

    after = _tool_md_texts(block)
    # 关闭时的 close() 只补刷未闭合尾部（内容前缀不变）——不得出现附录块。
    assert after[:len(before)] == before
    assert "🔗 引用链接" not in "\n".join(after)
