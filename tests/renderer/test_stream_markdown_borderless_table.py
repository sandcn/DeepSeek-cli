"""流式 markdown：无分隔行表格候选的容错建表（预览 / 提交同一真源）。

真实缺陷：模型输出的表格经常漏写 GFM 的 delimiter row（``|---|``）。修复前
解析器的**提交路径**严格按 GFM 把整张表降级为纯文本段落（屏幕上是一排
``|``），而**流式预览路径**却对 ≥2 行候选无条件按表格渲染——于是同一条内容
在「流式期间是表格 → 提交瞬间变文本」跳变。

修复后由 ``_table_utils.parse_borderless_table`` 做**强结构**判定（≥2 行、
每行首尾未转义 ``|``、表头 ≥2 列、数据行按 GFM 归一化），预览与提交共用：
成立即按 TABLE 渲染，否则两边都按段落（消除形态跳变）；反引号边界的普通
含 pipe 正文 / 单行候选仍按段落，避免误判。
"""

from __future__ import annotations

from src.renderer._block_parser import RegexFreeBlockParser
from src.renderer.ansi import AnsiStreamRenderer
from src.renderer.types import TokenType

#: 用户真实场景：5 列数据表，缺少 ``|---|`` 分隔行。
BORDERLESS_TABLE = """\
| n | 值域 | 反例总数 | 极小反例 | 最小 target（全量） |
|5|0..12|870|870|8（2 条）|
|6|0..9|906|357|7（1 条）|
|7|0..7|406|73|7（5 条，均非极小）|
|8|0..5|44|5|7（10 条，均非极小）|
"""


def _line_texts(lines) -> list:
    return ["".join(run.text for run in line.runs) for line in lines]


def _one_shot(text: str, width: int = 100) -> list:
    renderer = AnsiStreamRenderer(width=width)
    renderer.write(text)
    renderer.close()
    return _line_texts(renderer.take_lines())


def _stream(text: str, chunk_size: int, width: int = 100) -> list:
    renderer = AnsiStreamRenderer(width=width)
    for i in range(0, len(text), chunk_size):
        renderer.write(text[i:i + chunk_size])
    renderer.close()
    return _line_texts(renderer.take_lines())


def _tokens(text: str) -> list:
    parser = RegexFreeBlockParser()
    return parser.feed(text) + parser.flush()


# ── 1. 提交路径：无分隔行也按表格渲染 ───────────────────


def test_borderless_table_rendered_as_table() -> None:
    """缺分隔行的强结构表格候选提交为框线表格（修复前是一排 ``|`` 文本）。"""
    texts = _one_shot(BORDERLESS_TABLE + "\n")
    assert texts[0].startswith("┌"), texts
    assert texts[-1].startswith("└"), texts
    assert any("反例总数" in line for line in texts), texts
    assert any("8（2 条）" in line for line in texts), texts
    # 关键：提交行里不再出现字面 markdown 表格源（``| n | ...``）
    assert not any(line.lstrip().startswith("| n |") for line in texts), texts


def test_borderless_table_emits_table_token() -> None:
    """解析层直接产出 TABLE token（rows 与源一致，无分隔行）。"""
    tables = [t for t in _tokens(BORDERLESS_TABLE + "\n")
              if t.type is TokenType.TABLE]
    assert len(tables) == 1, tables
    rows = tables[0].meta["rows"]
    assert rows[0] == ["n", "值域", "反例总数", "极小反例", "最小 target（全量）"]
    assert rows[1] == ["5", "0..12", "870", "870", "8（2 条）"]
    assert len(rows) == 5
    assert tables[0].meta["alignments"] == ["left"] * 5


def test_borderless_table_streaming_matches_one_shot() -> None:
    """逐字符 / 小分块流式写入与一次性渲染结果完全一致（无形态跳变）。"""
    expected = _one_shot(BORDERLESS_TABLE + "\n")
    for chunk_size in (1, 2, 3, 7):
        assert _stream(BORDERLESS_TABLE + "\n", chunk_size) == expected


def test_borderless_table_preview_matches_commit() -> None:
    """块未闭合时的预览行与随后提交的确定行完全一致（同一真源判定）。"""
    renderer = AnsiStreamRenderer(width=100)
    renderer.write(BORDERLESS_TABLE)
    preview = _line_texts(renderer.take_preview_lines())
    assert preview and preview[0].startswith("┌"), preview

    renderer.write("\n")
    committed = _line_texts(renderer.take_lines())
    assert committed == preview, (committed, preview)


def test_borderless_table_data_rows_normalized() -> None:
    """数据行列数与表头不一致时按 GFM 归一化：缺列补空、多列忽略。"""
    texts = _one_shot("| a | b | c |\n| 1 | 2 |\n| 4 | 5 | 6 | 7 |\n")
    assert texts[0].startswith("┌"), texts
    body = [line for line in texts if line.startswith("│")]
    # 短行补空单元格、长行截断到 3 列（表格仍是 3 列宽）
    assert body[1] == "│ 1 │ 2 │   │", body
    assert body[2] == "│ 4 │ 5 │ 6 │", body


# ── 2. 不误判：非强结构仍按段落 ─────────────────────────


def test_multiline_pipe_text_without_borders_stays_paragraph() -> None:
    """无反引号边界的多行 pipe 正文（``a | b | c``）不建表。"""
    texts = _one_shot("a | b | c\n1 | 2 | 3\n")
    assert texts == ["a | b | c", "1 | 2 | 3"], texts


def test_single_bordered_row_stays_paragraph() -> None:
    """单行候选不足以判定为表格 → 仍按段落提交（与修复前一致）。"""
    assert _one_shot("| a | b |\n\n") == ["| a | b |"]


def test_escaped_trailing_pipe_is_not_table_border() -> None:
    """行尾是转义管道（字面 ``|``）→ 没有尾随边框，不建表。"""
    texts = _one_shot("| a | b \\|\n| 1 | 2 |\n\n")
    assert not any(line.startswith("┌") for line in texts), texts


def test_code_fence_content_not_turned_into_table() -> None:
    """代码围栏内的 pipe 行仍是代码（不受容错建表影响）。"""
    texts = _one_shot("```\n| a | b |\n| 1 | 2 |\n```\n")
    assert texts[0] == "```", texts
    assert "| a | b |" in texts and "| 1 | 2 |" in texts, texts
    assert not any(line.startswith("┌") for line in texts), texts


# ── 3. 既有路径不回归 ───────────────────────────────────


def test_table_with_separator_row_unchanged() -> None:
    """带分隔行的表格仍走原 ``_start_table`` 路径（对齐 / 列数不变）。"""
    texts = _one_shot("| a | b |\n|:--|--:|\n| 1 | 2 |\n")
    assert texts[0].startswith("┌"), texts
    assert any("│ 1 │ 2 │" in line for line in texts), texts
    tables = [t for t in _tokens("| a | b |\n|:--|--:|\n| 1 | 2 |\n")
              if t.type is TokenType.TABLE]
    assert tables and tables[0].meta["alignments"] == ["left", "right"]


def test_pending_paragraph_before_borderless_table_keeps_order() -> None:
    """候选行紧跟在未完成段落之后：顺序为「段落 → 表格」，内容不丢。"""
    texts = _one_shot("上文\n| a | b |\n| 1 | 2 |\n")
    assert texts[0] == "上文", texts
    assert any(line.startswith("┌") for line in texts), texts


def test_borderless_table_inside_blockquote_keeps_prefix() -> None:
    """引用块内的无分隔行表格带 ``│`` 前缀（与引用内其它块一致）。"""
    texts = _one_shot("> | a | b |\n> | 1 | 2 |\n>\n")
    assert any("│ ┌" in line for line in texts), texts
    assert any("│ │ a │ b │" in line for line in texts), texts
