"""流式 markdown 渲染回归：分段空行（段落 / 块 / 列表边界）保真。

覆盖两类真实缺陷（同一根因「``EMPTY_LINE`` 被过度丢弃」的两处表现）：

1. **段落等块之前的空行被无条件吞掉**：``TokenStreamOptimizer`` 的
   ``EMPTY_LINE`` 分支在「上一 Token 是空行且当前是 PARAGRAPH」时丢弃空行
   ——该条件在 ``_empty_count > 0`` 时**恒成立**（上一 Token 必是空行），
   于是所有段落前的空行都被丢弃：多段回答的段落之间、代码块 / 表格 /
   标题 / 引用 / 告示与后续段落之间全部紧贴，且与「标题前空行保留」形成
   不对称排版。
2. **不同列表之间的空行被吞**：同级列表项一律按「同一列表」丢弃空行，
   ``1. a`` 后接 ``- b``（有序 → 无序，CommonMark 是两个列表）被并成一个
   紧凑列表。

3. **fenced 告示（``!!!`` / ``???``）尾部分段空行丢失**：告示正文可跨空行
   持续到首个非缩进行，修复前空行被并入正文、关闭时又作为「尾部空行」裁掉
   ——告示与后续段落紧贴。

另外锁定「流式预览补分段空行」：未闭合块预览不经过 pipeline，待发射空行
停留在优化器中，渲染器预览需自补（否则流式期间空行缺失、提交瞬间才出现）。
"""

from __future__ import annotations

from src.renderer.ansi import AnsiStreamRenderer


def _lines(lines) -> list:
    """AnsiLine 列表 → 纯文本行（断言用）。"""
    return ["".join(r.text for r in line.runs) for line in lines]


def _one_shot(text: str, width: int = 78) -> list:
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    renderer.close()
    return _lines(renderer.take_lines())


def _stream(text: str, chunk: int = 1, width: int = 78) -> list:
    renderer = AnsiStreamRenderer(width=width)
    committed: list = []
    for i in range(0, len(text), chunk):
        renderer.write(text[i:i + chunk])
        committed.extend(_lines(renderer.take_lines()))
    renderer.close()
    committed.extend(_lines(renderer.take_lines()))
    return committed


# ── 1. 段落 / 块之间的分段空行 ──────────────────────────


def test_paragraphs_separated_by_blank_line() -> None:
    """多段段落之间保留 1 个空行（修复前紧贴成连续行）。"""
    assert _one_shot("段一\n\n段二\n\n段三\n") == ["段一", "", "段二", "", "段三"]


def test_code_block_then_paragraph_keeps_blank_line() -> None:
    text = "前言\n\n```py\nx = 1\n```\n\n后记\n"
    assert _one_shot(text) == ["前言", "", "```py [py]", "x = 1", "```", "", "后记"]


def test_table_then_paragraph_keeps_blank_line() -> None:
    rows = _one_shot("| a |\n|---|\n| 1 |\n\n后\n")
    assert rows[-2:] == ["", "后"], rows


def test_heading_then_paragraph_keeps_blank_line() -> None:
    assert _one_shot("# h1\n\n## h2\n\n正文\n") == ["h1", "", "h2", "", "正文"]


def test_quote_then_paragraph_keeps_blank_line() -> None:
    assert _one_shot("> 引用\n\n段落\n") == ["│ 引用", "", "段落"]


def test_list_then_paragraph_keeps_blank_line() -> None:
    assert _one_shot("- a\n- b\n\n总结段落\n") == ["• a", "• b", "", "总结段落"]


def test_multiple_blank_lines_collapsed_to_one() -> None:
    """连续多个空行仍压缩为 1 个（不因保留空行而放大空行数量）。"""
    assert _one_shot("段一\n\n\n\n段二\n") == ["段一", "", "段二"]


def test_leading_and_trailing_blank_lines_dropped() -> None:
    """文档首尾空行丢弃（不在块开头/结尾产生无意义空行）。"""
    assert _one_shot("\n\n段\n\n\n") == ["段"]


# ── 2. 列表边界 ────────────────────────────────────────


def test_unordered_to_ordered_list_keeps_blank_line() -> None:
    assert _one_shot("- a\n- b\n\n1. one\n") == ["• a", "• b", "", "1. one"]


def test_ordered_to_unordered_list_keeps_blank_line() -> None:
    assert _one_shot("1. one\n2. two\n\n- a\n- b\n") == [
        "1. one", "2. two", "", "• a", "• b",
    ]


def test_same_list_items_stay_compact() -> None:
    """同一列表内的空行不产生额外空行（紧凑列表，行为不回退）。"""
    assert _one_shot("- a\n\n- b\n") == ["• a", "• b"]
    assert _one_shot("1. a\n\n2. b\n") == ["1. a", "2. b"]


def test_nested_sublist_keeps_compact() -> None:
    """子列表（层级更深）仍属同一列表树——空行不额外放大。"""
    assert _one_shot("- a\n\n  - b\n") == ["• a", "  ◦ b"]


def test_ordered_delimiter_change_keeps_blank_line() -> None:
    """``1.`` → ``1)`` 是不同列表（CommonMark），空行保留。

    渲染层统一用 ``.`` 作为有序标记（``1)`` 渲染为 ``1.``），故只断言
    「空行分隔存在 + 两个项都可见」。
    """
    assert _one_shot("1. a\n\n1) b\n") == ["1. a", "", "1. b"]


# ── 3. fenced 告示（``!!!`` / ``???``）分段空行 ────────


def test_admonition_then_paragraph_keeps_blank_line() -> None:
    assert _one_shot("!!! note\n    body\n\n后\n") == ["■ NOTE", "    body", "", "后"]


def test_admonition_multi_paragraph_body_and_trailer() -> None:
    """告示正文内多段空行保留，块结束后另有分段空行（互不吞并）。"""
    rows = _one_shot("!!! warning \"标题\"\n    正文一\n\n    正文二\n\n后\n")
    assert rows == ["■ WARNING 标题", "    正文一", "", "    正文二", "", "后"], rows


def test_admonition_without_blank_line_stays_adjacent() -> None:
    """源文本无空行时不得凭空插入空行。"""
    assert _one_shot("!!! note\n    body\n后\n") == ["■ NOTE", "    body", "后"]


def test_two_admonitions_separated_by_blank_line() -> None:
    rows = _one_shot("!!! note\n    a\n\n!!! tip\n    b\n")
    assert rows == ["■ NOTE", "    a", "", "■ TIP", "    b"], rows


def test_admonition_at_document_end_has_no_trailing_blank() -> None:
    assert _one_shot("前\n\n!!! note\n    body\n") == ["前", "", "■ NOTE", "    body"]


# ── 4. 流式一致性（逐字符/小块与一次性结果相同） ───────


def _sample() -> str:
    return (
        "# 标题\n\n"
        "段一\n\n"
        "段二\n\n"
        "- a\n- b\n\n"
        "1. one\n\n"
        "- x\n\n"
        "```py\ny = 2\n```\n\n"
        "| a |\n|---|\n| 1 |\n\n"
        "> 引用\n\n"
        "!!! note\n    body\n\n"
        "结尾\n"
    )


def test_streaming_matches_one_shot_for_blank_lines() -> None:
    text = _sample()
    expected = _one_shot(text)
    for chunk in (1, 2, 3, 7, 17, len(text)):
        assert _stream(text, chunk) == expected, f"chunk={chunk}"


# ── 5. 预览补分段空行（未闭合块预览不经过 pipeline） ────


def test_preview_keeps_pending_blank_line() -> None:
    """写入「标题 + 空行 + 未闭合段落」后，预览首行应含该空行。"""
    renderer = AnsiStreamRenderer(width=78)
    renderer.write("# 标题\n\n正文\n")
    assert _lines(renderer.take_lines()) == ["标题"]
    assert _lines(renderer.take_preview_lines()) == ["", "正文"]
    renderer.close()
    assert _lines(renderer.take_lines()) == ["", "正文"]


def test_preview_without_prior_content_has_no_leading_blank() -> None:
    """文档开头（尚无已提交内容）的空行不进入预览。"""
    renderer = AnsiStreamRenderer(width=78)
    renderer.write("\n\n")
    assert _lines(renderer.take_preview_lines()) == []
