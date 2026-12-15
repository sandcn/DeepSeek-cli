"""流式 markdown 渲染回归：预览快照 / 代码块分段 / 超长代码块 / 消毒 block 保真。

覆盖之前的四类缺陷：

1. ``take_preview_lines`` 把内部可变列表直接当作快照返回，内部列表原地
   ``del/extend`` 后快照与内容同步变化、身份比较恒真——TUI 侧按引用判断
   预览未变的缓存全部误命中，流式预览冻结在旧内容。
2. ``CodeBlockBatcher`` 分段刷出的续段未携带逻辑行偏移：同一逻辑代码块的
   后续段行号从 1 重新开始、``hl_lines`` 命中错行。
3. 解析器预览缓冲超过 ``_PREVIEW_CODE_LINES_MAX`` 丢弃最旧行后，
   ``_render_code_preview`` 的已提交偏移仍按块内绝对行数计算（与尾部窗口
   坐标不一致）——已提交行被误当未提交跳过，预览丢失尾部新行。
4. ``_sanitize_lines`` 慢路径重建 Run 时丢失 ``Run.block``（行内二维公式
   布局对象）。
"""

from __future__ import annotations

from src.renderer.ansi import AnsiStreamRenderer
from src.renderer.ansi.helpers import AnsiLine, Run


def _lines(lines) -> list:
    return ["".join(r.text for r in line.runs) for line in lines]


# ── 1. 预览快照必须与内部可变列表分离 ─────────────────────


def test_preview_snapshot_does_not_alias_internal_mutable_list() -> None:
    renderer = AnsiStreamRenderer(width=60)
    renderer.write("para a\n")
    snap1 = renderer.take_preview_lines()
    assert _lines(snap1) == ["para a"]
    # 内容未变：返回同一快照对象（跨帧稳定，缓存可命中）
    assert renderer.take_preview_lines() is snap1

    renderer.write("para b\n")
    snap2 = renderer.take_preview_lines()
    assert _lines(snap2) == ["para a", "para b"]
    assert snap2 is not snap1
    # 旧快照不随后续渲染被原地改写（修复前与内部可变列表同一对象）
    assert _lines(snap1) == ["para a"]

    renderer.write("para c\n")
    snap3 = renderer.take_preview_lines()
    assert _lines(snap3) == ["para a", "para b", "para c"]
    assert _lines(snap2) == ["para a", "para b"]


def test_markdown_paragraph_preview_per_chunk_tracks_latest_lines() -> None:
    renderer = AnsiStreamRenderer(width=60)
    assert _lines(renderer.take_preview_lines()) == []
    renderer.write("line a **x**\n")
    snap1 = renderer.take_preview_lines()
    renderer.write("line b **y**\n")
    snap2 = renderer.take_preview_lines()
    assert _lines(snap1) == ["line a x"]
    assert _lines(snap2) == ["line a x", "line b y"]


# ── 2. 分段代码块续接逻辑行号与 hl_lines ───────────────────


def test_segmented_code_block_continues_line_numbers_and_hl_lines() -> None:
    renderer = AnsiStreamRenderer(width=60)
    renderer.write("```text {linenos} {hl_lines=[1]}\n")
    for i in range(1, 2003):
        renderer.write(f"L{i}\n")
    renderer.write("```\n")
    lines = _lines(renderer.take_lines())

    # 首段第 1 行仍按 hl_lines=[1] 高亮且行号从 1 开始
    assert lines[1] == "   1 ▸ L1"
    # 续段行号续接（不再从 1 重新开始），hl_lines=[1] 不误命中续段首行
    assert lines[-3] == "2001 L2001"
    assert lines[-2] == "2002 L2002"
    assert lines[-1] == "```"
    assert not any("▸ L2001" in text for text in lines)


# ── 3. 超长代码块预览：已提交偏移与丢弃行坐标系一致 ────────


def test_oversized_code_block_preview_skips_committed_with_dropped_rows() -> None:
    renderer = AnsiStreamRenderer(width=60)
    renderer.write("```text\n")
    for i in range(1, 4501):
        renderer.write(f"L{i}\n")
    # 分段提交了 4000 行（2×2000），解析器预览缓冲丢弃了最旧 500 行
    assert renderer._committed_code_lines == 4000
    preview = _lines(renderer.take_preview_lines())
    # 未提交尾部 4001..4500 共 500 行，预览窗口只显示最后 200 行
    assert preview[0] == "… 前 300 行省略（本块结束后完整显示）"
    assert preview[1] == "L4301"
    assert preview[-1] == "L4500"
    assert "L4001" not in preview


# ── 4. 消毒路径保留 Run.block ──────────────────────────────


def test_sanitize_lines_preserves_inline_block() -> None:
    block = object()
    line = AnsiLine([
        Run("plain", None, None, block),
        Run("\x1b[31mred", None, None, block),
    ])
    out = AnsiStreamRenderer._sanitize_lines([line])
    assert len(out) == 1
    assert out[0].plain == "plainred"
    assert any(getattr(run, "block", None) is block for run in out[0].runs)


def test_ansiline_append_run_preserves_block() -> None:
    block = object()
    line = AnsiLine()
    line.append_run(Run("x", None, None, block))
    assert line.runs[0].block is block
