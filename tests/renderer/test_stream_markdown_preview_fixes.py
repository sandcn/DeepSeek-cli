"""流式 markdown 预览修复回归：HTML / 引用 / 代码块预扫描 / 表格 / 容器 / TOC。

覆盖流式预览与提交路径不一致（或内容不可见）的缺陷：

1. HTML 块活动行预览丢失标签属性 / 语义类型（居中 div 不居中、``<pre>``
   代码块内完整行不可见、``<p>``/``<blockquote>``/``<h1>`` 预览带缩进、
   闭合标签活动行残留原文）。
2. 段落边界扫描漏掉跨行 HTML 标签 / ``{color:}`` / ``<math>``：预览泄漏
   标签原文或公式消失。
3. 块引用内活动行不做块级语法预览且丢嵌套深度（``> - a`` / ``> # H`` /
   ``> ---`` / ``> > b``）。
4. 参考链接/脚注预扫描不跳过代码块：代码内容污染 ref_map/fn_map，且
   流式与一次性渲染不一致。
5. 无分隔行表格：数据行缺列被拒（提交变文本）、行首 ``||spoiler||`` 被当
   表格候选（预览渲染成框线）。
6. 列表项内已闭合 ``<details>`` 预览丢失 summary（``▶ S`` 变 ``▶ ``）。
7. 容器收尾定界符活动行（``:::`` / ``</details``）进入预览。
8. 表格活动行（未换行半行）在预览中完全不可见。
9. 表格窄宽度 / CJK 单元格宽度溢出破坏行宽不变量。
10. ``[TOC]`` 活动行预览为字面文本（未在标记位置渲染目录）。
"""

from __future__ import annotations

from src.renderer.ansi import AnsiStreamRenderer


def _texts(lines) -> list:
    return ["".join(r.text for r in line.runs) for line in lines]


def _one(text: str, width: int = 70) -> list:
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    renderer.close()
    return _texts(renderer.take_lines())


def _preview(text: str, width: int = 70) -> list:
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    return _texts(renderer.take_preview_lines())


def _stream(text: str, chunk: int = 1, width: int = 70) -> list:
    renderer = AnsiStreamRenderer(width=width)
    committed: list = []
    for i in range(0, len(text), chunk):
        renderer.write(text[i:i + chunk])
        committed.extend(_texts(renderer.take_lines()))
    renderer.close()
    committed.extend(_texts(renderer.take_lines()))
    return committed


# ── 1. HTML 块预览 ────────────────────────────────────────


def test_html_pre_active_lines_visible_as_code_preview() -> None:
    p = _preview("<pre>\ncode line\nmore code\n")
    assert p[0] == "```"
    assert "code line" in p and "more code" in p


def test_html_p_active_line_preview_matches_commit() -> None:
    assert _preview("<p>\npara text") == ["para text"]
    assert _one("<p>\npara text\n</p>\n") == ["para text"]


def test_html_blockquote_active_line_has_quote_prefix() -> None:
    assert _preview("<blockquote>\nquote line") == ["│ quote line"]


def test_html_heading_active_line_preview() -> None:
    assert _preview("<h1>\nTitle") == ["Title"]


def test_html_center_attr_applies_in_preview() -> None:
    p = _preview("<div align='center'>\nhello", width=50)
    assert len(p) == 1 and p[0].lstrip() == "hello"
    assert p[0].startswith(" ")  # 前导居中填充


def test_html_closing_tag_activity_line_not_previewed() -> None:
    assert _preview("<div>\nhello\n</div") == []
    # 闭合标签同行文本仍预览
    assert _preview("<div>\nhello\n</div> tail") == ["tail"]


def test_html_structured_collect_preview() -> None:
    p = _preview("<ul>\n<li>a</li>\n<li>b</li>\n")
    assert p == ["• a", "• b"]
    t = _preview("<table>\n<tr><td>a</td><td>b</td></tr>\n")
    assert t and t[0].startswith("┌")


# ── 2. 段落边界扫描（跨行 HTML / color / math） ──────────


def test_cross_line_html_tag_preview_matches_one_shot() -> None:
    content = "pre <b>\nmid </b> post"
    assert _preview(content) == _one(content + "\n") == ["pre ", "mid  post"]


def test_cross_line_color_span_preview_matches_one_shot() -> None:
    content = "pre {color:red}\nmid {color} post"
    assert _preview(content) == _one(content + "\n") == ["pre ", "mid  post"]


def test_cross_line_math_preview_matches_one_shot() -> None:
    content = "pre <math><mi>x</mi>\nmid </math> post"
    assert _preview(content) == _one(content + "\n")


# ── 3. 块引用内活动行块级预览 / 嵌套深度 ────────────────


def test_blockquote_list_active_preview_has_bullet() -> None:
    assert _preview("> - a") == _one("> - a\n") == ["│ • a"]


def test_blockquote_heading_hr_active_preview() -> None:
    assert _preview("> # H") == _one("> # H\n") == ["│ H"]
    assert _preview("> ---") == _one("> ---\n")


def test_nested_blockquote_active_preview_keeps_depth() -> None:
    content = "> a\n> > b"
    assert _preview(content) == _one(content + "\n") == ["│ a", "│ │ b"]


# ── 4. 预扫描跳过代码块 ──────────────────────────────────


def test_fenced_code_link_definition_not_registered() -> None:
    text = "see [x][1]\n\n```\n[1]: http://a\n```\n"
    expected = _one(text)
    assert expected[0] == "see x[?1]"
    assert not any("引用链接" in line for line in expected)
    assert _stream(text, chunk=1) == expected


def test_fenced_code_footnote_definition_not_registered() -> None:
    text = "see[^n]\n\n```\n[^n]: inside code\n```\n"
    expected = _one(text)
    assert expected[0] == "see[1]"
    assert not any("inside code ↩" in line for line in expected)


def test_indented_code_link_definition_not_registered() -> None:
    text = "see [x][1]\n\n    [1]: http://a\n"
    expected = _one(text)
    assert expected[0] == "see x[?1]"
    assert _stream(text, chunk=1) == expected


# ── 5. 无分隔行表格 ─────────────────────────────────────


def test_borderless_table_missing_column_data_row_kept_as_table() -> None:
    lines = _one("| a | b |\n| 1 |\n")
    assert lines[0].startswith("┌")
    assert any("│ 1 │   │" in line for line in lines)


def test_double_pipe_spoiler_not_table_candidate() -> None:
    text = "||spoiler text||\nnext line\n"
    expected = _one(text)
    assert expected == ["███████ ████", "next line"]
    # 行首双管道剧透不得被当作表格候选预览（修复前渲染成框线表格）
    assert _preview("||spoiler text||\nnext line") == expected
    assert _stream(text) == expected


# ── 6. 列表项内已闭合 details 预览保留 summary ────────────


def test_list_block_details_preview_keeps_summary() -> None:
    content = (
        "- item\n\n  <details>\n  <summary>S</summary>\n  body\n"
        "  </details>\n  more"
    )
    p = _preview(content)
    assert any("▶ S" in line for line in p), p


# ── 7. 容器收尾定界符活动行不进入预览 ────────────────────


def test_container_closing_delimiters_not_previewed() -> None:
    assert _preview(":::note\nbody\n:::") == ["▪ NOTE", "  body"]
    assert _preview(":::note\nbody\n::::") == ["▪ NOTE", "  body"]
    assert _preview("<details>\n<summary>S</summary>\n\nbody\n\n</details") == [
        "▶ S", "", "  body",
    ]


# ── 8. 表格活动行预览可见 ────────────────────────────────


def test_table_active_tail_line_visible_in_preview() -> None:
    p = _preview("| a | b |\n|---|---|\n| 1 |")
    assert p[0].startswith("┌")
    assert p[-1] == "| 1 |"


# ── 9. 表格行宽不变量 ────────────────────────────────────


def test_table_narrow_width_never_overflows() -> None:
    cases = [
        (10, "| 名称 | 描述 |\n|---|---|\n| 测试 | 这是很长的中文描述内容需要换行显示 |\n"),
        (20, "| a | b | c | d | e |\n|---|---|---|---|---|\n| 1 | 2 | 3 | 4 | 5 |\n"),
    ]
    for width, text in cases:
        renderer = AnsiStreamRenderer(width=width)
        renderer.write(text)
        renderer.close()
        for line in renderer.take_lines():
            assert line.width <= width, (width, line.width, line.plain)


# ── 10. TOC 活动行 ───────────────────────────────────────


def test_toc_marker_active_line_renders_toc_preview() -> None:
    p = _preview("# A\n\n[TOC]", width=40)
    joined = "\n".join(p)
    assert "[TOC]" not in joined
    assert "目录" in joined
