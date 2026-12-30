"""流式 markdown 活动行（未换行尾部）预览回归：块级起始语法与换行后语义一致。

修复前 ``_classify_preview_block`` 只覆盖列表 / 引用 / 分隔线 / 围栏 / 标题 /
TOC，以下块级起始语法在**活动行**阶段（尚未换行）以字面原文显示、换行瞬间
跳变成语义化块（或直接消失）：

1. HTML 块开标签（``<div>x`` / ``<p>x`` / ``<h1>x`` / ``<blockquote>x`` /
   ``<hr>`` / 空元素 ``<img>`` / ``<details>``）。
2. 告示（``!!! note`` / ``??? note "T"``）。
3. fenced div（``::: warning`` / ``::: warning "标题"``）。
4. 数学块（``$$`` / ``$$x$$`` / ``\\[x\\]``）。
5. Mermaid 围栏（`` ```mermaid ``）。
6. 表格表头行（``| a | b |``）与表格分隔行活动行（``|---`` / ``|---|---|``，
   修复前作为正文显示为 ``|—|—|``）。
7. 定义行 / 注释行（``[a]: url`` / ``[^1]: note`` / ``[//]: ...``）——
   换行后被解析器消费，活动行同样不应显示。
8. 容器预览节流 / 行级缓存键缺头参数（``<details open>`` / 告示折叠态 /
   fenced div 标题复用旧头）。
"""

from __future__ import annotations

from src.renderer.ansi import AnsiStreamRenderer


def _texts(lines) -> list:
    return ["".join(r.text for r in line.runs) for line in lines]


def _preview(text: str, width: int = 70) -> list:
    """写入（不 close）后的未闭合/活动行预览行。"""
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    return _texts(renderer.take_preview_lines())


def _one(text: str, width: int = 70) -> list:
    """一次性渲染（write + close）的提交行。"""
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    renderer.close()
    return _texts(renderer.take_lines())


def _committed_and_preview(text: str, width: int = 70) -> list:
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    return _texts(renderer.take_lines()) + _texts(renderer.take_preview_lines())


# ── 1. HTML 块开标签活动行 ─────────────────────────────────


def test_html_div_open_tag_active_line_preview() -> None:
    assert _preview("<div>x") == ["▸ <div 区块>", "  x"]
    assert _preview("<div>x") == _one("<div>x\n")


def test_html_p_heading_blockquote_active_line_preview() -> None:
    assert _preview("<p>x") == ["x"]
    assert _preview("<h1>x") == ["x"]
    assert _preview("<h2>标题") == ["标题"]
    assert _preview("<blockquote>x") == ["│ x"]


def test_html_hr_and_void_element_active_line_preview() -> None:
    hr = _preview("<hr>")
    assert len(hr) == 1 and hr[0].startswith("─")
    assert _preview("<img src=x>") == ["  ▣ 图片 (x)"]


def test_html_details_active_line_preview() -> None:
    assert _preview("<details>") == ["▶ "]
    assert _preview("<details open>") == ["▼ "]
    assert _preview("<details><summary>S</summary>") == ["▶ S"]


def test_html_active_line_inside_blockquote_keeps_prefix() -> None:
    assert _preview("> <div>x") == ["│ ▸ <div 区块>", "│   x"]


# ── 2. 告示活动行 ──────────────────────────────────────────


def test_fenced_admonition_active_line_preview() -> None:
    assert _preview("!!! note") == ["■ NOTE"]
    assert _preview('??? note "T"') == ["▾ NOTE T"]


# ── 3. fenced div 活动行 ───────────────────────────────────


def test_fenced_div_active_line_preview() -> None:
    assert _preview("::: warning") == ["▪ WARNING"]
    assert _preview('::: warning "标题"') == ["▪ WARNING 标题"]


def test_fenced_div_title_streaming_does_not_keep_stale_head() -> None:
    """同一活动行逐字追加标题：预览头不得冻结在空标题（节流键须含 head_text）。"""
    renderer = AnsiStreamRenderer(width=70)
    renderer.write("::: warning")
    assert _texts(renderer.take_preview_lines()) == ["▪ WARNING"]
    renderer.write(' "标题"')
    assert _texts(renderer.take_preview_lines()) == ["▪ WARNING 标题"]


# ── 4. 数学块活动行 ────────────────────────────────────────


def test_math_block_active_line_preview() -> None:
    assert _preview("$$") == _one("$$\n")
    assert _preview("$$x$$") == _one("$$x$$\n")
    assert _preview("\\[x\\]") == _one("\\[x\\]\n")
    rows = _preview("$$x$$")
    assert rows and "公式" in rows[0]


# ── 5. Mermaid 围栏活动行 ──────────────────────────────────


def test_mermaid_fence_active_line_preview() -> None:
    assert _preview("```mermaid") == ["📊 (空图表)"]


# ── 6. 表格表头行 / 分隔行活动行 ───────────────────────────


def test_table_header_active_line_preview_is_table() -> None:
    rows = _preview("| a | b |")
    assert rows[0].startswith("┌")
    assert "│ a │ b │" in rows


def test_table_separator_tail_line_not_previewed_as_text() -> None:
    """分隔行活动行不显示为正文（修复前显示 ``|—|—|``）。"""
    for tail in ("|", "|-", "|---", "|---|", "|---|---|", "|:--|--:|"):
        rows = _preview("| a | b |\n" + tail)
        assert not any("—" in r or "|---" in r for r in rows), (tail, rows)
        assert rows and rows[0].startswith("┌"), (tail, rows)


def test_table_data_row_tail_line_still_visible() -> None:
    """数据行（半行）活动行保持原有「表格下方文本预览」契约。"""
    rows = _preview("| a | b |\n|---|---|\n| 1 |")
    assert rows[0].startswith("┌")
    assert rows[-1] == "| 1 |"


# ── 7. 定义行 / 注释行活动行不显示 ─────────────────────────


def test_definition_lines_active_line_not_visible() -> None:
    assert _preview("[a]: http://x") == []
    assert _preview("[^1]: note") == []
    assert _preview("[//]: # (comment)") == []
    assert _preview("> [a]: http://x") == []


def test_definition_active_line_preview_does_not_pollute_context() -> None:
    """活动行预览解析不得把参考链接定义写进主 RenderContext。"""
    renderer = AnsiStreamRenderer(width=70)
    renderer.write("[a]: http://x")
    assert _texts(renderer.take_preview_lines()) == []
    assert "a" not in getattr(renderer._ctx, "ref_map", {})


# ── 8. 容器预览节流 / 行级缓存键含头参数 ───────────────────


def test_details_preview_head_not_stale_across_blocks() -> None:
    renderer = AnsiStreamRenderer(width=70)
    renderer.write("<details>\n<summary>S</summary>\nbody\n</details>\n")
    renderer.write("<details open>\n<summary>S</summary>\nbody\n</details>\n")
    texts = _texts(renderer.take_lines())
    assert texts == ["▶ S", "  body", "▼ S", "  body"]


def test_admonition_collapsed_preview_head_not_stale() -> None:
    assert _preview("> [!NOTE]+ 标题") != _preview("> [!NOTE]- 标题")


# ── 9. 增量（逐字符）与一次性预览一致 ──────────────────────


def test_incremental_streaming_preview_matches_fresh_prefix() -> None:
    doc = (
        "<div>x</div>\n"
        "!!! note\n"
        "    body\n"
        "| a | b |\n|---|---|\n| 1 | 2 |\n"
        "::: warning \"T\"\n"
        "body\n"
        ":::\n"
    )
    renderer = AnsiStreamRenderer(width=70)
    committed: list = []
    for i in range(len(doc)):
        renderer.write(doc[i])
        committed.extend(_texts(renderer.take_lines()))
        got = committed + _texts(renderer.take_preview_lines())
        assert got == _committed_and_preview(doc[:i + 1]), doc[:i + 1]
    renderer.close()
