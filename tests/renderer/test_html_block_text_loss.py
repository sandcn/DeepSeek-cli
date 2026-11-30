"""HTML 块行内文本保全回归：开/闭标签同行文本与闭合后剩余文本不得丢失。

三类真实缺陷（同一根因「HTML 块行内非标签文本没有产出 Token」）：

1. **开标签同行文本被丢弃**：``<div>开头\\n中间\\n结尾</div>`` 的 ``开头``
   只存在于起始行（``_start_html_block`` 只把整行用于结构化收集），非结构化
   容器（``div`` / ``section`` / ``figure`` / ``article`` …）的同行文本被静默
   丢弃；``<table>说明`` / ``<ul>列表说明`` 的说明文本同理（只参与
   ``<tr>``/``<li>`` 提取）。
2. **闭合行同行文本被丢弃**：``结尾</div>`` 的 ``结尾`` 在 HTML_BLOCK 状态
   的「深度归零」分支只用于关闭块，闭合标签之前的文本未产出内容行。
3. **闭合标签之后的剩余文本被丢弃**：``<div>a</div> 后文`` /
   ``<p>a</p><p>b</p>`` / ``</ul> 后文`` 的剩余部分此前被整行消费；
   另：孤立闭合标签（``</div>``）被当作 HTML 块起始，吞掉后续全部文档。

修复：开标签同行文本与闭合行前缀文本以 ``HTML_BLOCK_LINE`` 产出；闭合标签
之后的剩余文本回灌 NORMAL 解析；孤立闭合标签静默消费（不产 Token）。
"""

from __future__ import annotations

import pytest

from src.renderer.ansi import AnsiStreamRenderer


def _one_shot(text: str, width: int = 80) -> list:
    """一次性渲染 → 纯文本行。"""
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    renderer.close()
    return [line.plain for line in renderer.take_lines()]


def _stream(text: str, chunk: int = 1, width: int = 80) -> list:
    """分块流式写入 → 纯文本行（收尾与一次性渲染对比）。"""
    renderer = AnsiStreamRenderer(width=width)
    for i in range(0, len(text), chunk):
        renderer.write(text[i:i + chunk])
    renderer.close()
    return [line.plain for line in renderer.take_lines()]


def _assert_all_present(rows: list, expected: list) -> None:
    """每段期望文本都出现在某一行（子串匹配——表格/列表/引用行带边框前缀）。"""
    for item in expected:
        assert any(item in row for row in rows), (item, rows)


# ── 1. 开标签同行文本 + 闭合行同行文本 ──────────────────────


def test_div_open_tail_and_close_line_text_kept() -> None:
    """``<div>开头`` 的同行文本与 ``结尾</div>`` 的前缀文本都不得丢失。"""
    rows = _one_shot("<div>开头文字\n中间文字\n结尾文字</div>\n")
    _assert_all_present(rows, ["开头文字", "中间文字", "结尾文字"])


@pytest.mark.parametrize("tag,open_text,close_text", [
    ("section", "章节开头", "章节结尾"),
    ("figure", "插图说明", "图注文字"),
    ("article", "文章开头", "文章正文"),
    ("header", "页眉开头", "页眉结尾"),
])
def test_block_container_text_kept(tag: str, open_text: str, close_text: str) -> None:
    """各块级容器的开标签同行文本/闭合行文本都不丢（同一根因）。"""
    rows = _one_shot(f"<{tag}>{open_text}\n{close_text}</{tag}>\n")
    _assert_all_present(rows, [open_text, close_text])


def test_nested_div_order_preserved() -> None:
    """嵌套 div：外层开头 → 内层文本 → 外层结尾（顺序与原文一致）。"""
    rows = _one_shot(
        "<div>外层开头\n<div>内层文字</div>\n外层结尾</div>\n")
    texts = [row.strip() for row in rows if row.strip() and not row.startswith("▸")]
    assert texts == ["外层开头", "内层文字", "外层结尾"], rows


def test_centered_div_keeps_content() -> None:
    """``<div align="center">`` 的同行文本与闭合行文本都不丢。"""
    rows = _one_shot('<div align="center">居中开头\n居中结尾</div>\n')
    joined = "".join(rows)
    assert "居中开头" in joined and "居中结尾" in joined, rows


# ── 2. 结构化标签（table / ul）起始行说明文本 ────────────────


def test_table_intro_text_kept() -> None:
    """``<table>表格说明`` 的说明文本不参与单元格提取，但仍须显示。"""
    rows = _one_shot("<table>表格说明\n<tr><td>甲</td></tr>\n</table>\n")
    _assert_all_present(rows, ["表格说明", "甲"])


def test_list_intro_text_kept() -> None:
    """``<ul>列表说明`` 的说明文本与列表项都要显示。"""
    rows = _one_shot("<ul>列表说明\n<li>甲</li>\n</ul>\n")
    _assert_all_present(rows, ["列表说明", "甲"])


def test_structured_start_line_with_child_tag_not_duplicated() -> None:
    """``<ul><li>a</li>`` 起始行含子标签 → 交给结构化解析，不重复显示。"""
    rows = _one_shot("<ul><li>甲</li><li>乙</li></ul>\n")
    assert sum(1 for row in rows if row.strip() == "• 甲") == 1, rows
    assert sum(1 for row in rows if row.strip() == "• 乙") == 1, rows


# ── 3. 闭合标签之后的剩余文本回灌 NORMAL ────────────────────


def test_single_line_div_trailing_text_kept() -> None:
    """``<div>a</div> 后文`` 的「后文」不是块内内容，须按普通段落渲染。"""
    rows = _one_shot("<div>块内文字</div> 块后文字\n")
    _assert_all_present(rows, ["块内文字", "块后文字"])


def test_two_divs_on_one_line_both_rendered() -> None:
    """``<div>甲</div><div>乙</div>``：第二个块不得随首个闭合标签丢失。"""
    rows = _one_shot("<div>甲文字</div><div>乙文字</div>\n")
    _assert_all_present(rows, ["甲文字", "乙文字"])


def test_two_paragraphs_on_one_line_both_rendered() -> None:
    """``<p>甲</p><p>乙</p>``：两段都要显示（此前只剩第一段）。"""
    assert _one_shot("<p>甲段落</p><p>乙段落</p>\n") == ["甲段落", "乙段落"]


def test_paragraph_trailing_text_kept() -> None:
    rows = _one_shot("<p>段内文字</p> 段后文字\n")
    _assert_all_present(rows, ["段内文字", "段后文字"])


def test_pre_trailing_text_kept() -> None:
    """``</pre>`` 之后的文本不得随代码块关闭丢失。"""
    rows = _one_shot("<pre>代码一\n代码二</pre> 后置文字\n")
    _assert_all_present(rows, ["代码一", "代码二", "后置文字"])


def test_blockquote_trailing_text_kept() -> None:
    rows = _one_shot("<blockquote>引用文字</blockquote> 引用后文字\n")
    _assert_all_present(rows, ["引用文字", "引用后文字"])


def test_heading_trailing_text_kept() -> None:
    rows = _one_shot("<h2>标题文字</h2> 标题后文字\n")
    _assert_all_present(rows, ["标题文字", "标题后文字"])


def test_structured_list_trailing_text_kept() -> None:
    """``<ul><li>甲</li></ul> 尾部``：结构化块之后的文本回灌。"""
    rows = _one_shot("<ul><li>甲</li></ul> 列表后文字\n")
    _assert_all_present(rows, ["甲", "列表后文字"])


def test_table_trailing_text_kept() -> None:
    rows = _one_shot("<table>\n<tr><td>甲</td></tr>\n</table> 表格后文字\n")
    _assert_all_present(rows, ["甲", "表格后文字"])


def test_details_trailing_text_kept() -> None:
    """``</details>`` 之后的文本不得随折叠块关闭丢失。"""
    rows = _one_shot("<details>\n<summary>摘要</summary>\n\n内容\n</details> 后文\n")
    _assert_all_present(rows, ["摘要", "内容", "后文"])


def test_details_single_line_trailing_text_kept() -> None:
    rows = _one_shot("<details><summary>摘要</summary>正文</details> 后文\n")
    _assert_all_present(rows, ["摘要", "正文", "后文"])


def test_hr_trailing_text_kept() -> None:
    """``<hr>`` 同行标签之后的文本不得随分隔线丢失。"""
    rows = _one_shot("<hr> 后文\n")
    _assert_all_present(rows, ["后文"])


# ── 4. 孤立闭合标签不再开启伪 HTML 块 ───────────────────────


def test_stray_close_tag_does_not_swallow_following_text() -> None:
    """``</div>`` 单独成行：静默消费，后续段落照常渲染（不显示伪块头行）。"""
    rows = _one_shot("</div>\n孤立闭合后的文字\n")
    assert rows == ["孤立闭合后的文字"], rows


def test_stray_close_tag_after_paragraph_keeps_paragraph() -> None:
    rows = _one_shot("前面的段落\n</section>\n后面的段落\n")
    assert rows == ["前面的段落", "后面的段落"], rows


# ── 5. 敏感内容标签仍隐藏（修复不得泄漏原始内容） ────────────


def test_script_content_still_hidden() -> None:
    """``<script>`` 单行内容仍按原始内容隐藏（只显示省略提示）。"""
    rows = _one_shot("<script>var a=1;</script>\n")
    joined = "".join(rows)
    assert "var a=1;" not in joined, rows
    assert "已省略 1 行原始内容" in joined, rows


def test_svg_title_still_extracted() -> None:
    """``<svg>`` 内容不逐行显示，但 ``<title>`` 语义仍提取。"""
    rows = _one_shot("<svg><title>图标</title><circle r=\"1\"/></svg>\n")
    joined = "".join(rows)
    assert "图标" in joined, rows
    assert "<circle" not in joined, rows


# ── 6. 流式与一次性渲染一致 ─────────────────────────────────


@pytest.mark.parametrize("text", [
    "<div>开头文字\n中间文字\n结尾文字</div>\n",
    "<div>块内文字</div> 块后文字\n",
    "<p>甲段落</p><p>乙段落</p>\n",
    "<ul>列表说明\n<li>甲</li>\n</ul> 列表后文字\n",
    "<table>表格说明\n<tr><td>甲</td></tr>\n</table> 表格后文字\n",
    "</div>\n孤立闭合后的文字\n",
    "<h2>标题文字</h2> 标题后文字\n",
    "<details>\n<summary>摘要</summary>\n\n内容\n</details> 后文\n",
])
def test_streaming_matches_one_shot(text: str) -> None:
    """逐字符流式写入与一次性渲染结果一致（含尾部剩余文本回灌）。"""
    assert _stream(text) == _one_shot(text)
