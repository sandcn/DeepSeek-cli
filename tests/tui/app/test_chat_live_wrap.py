"""未提交（live）聊天行换行回归：与提交路径同一真源 + 词边界半行约束。

两个缺陷（同一根因的两个表现）：

1. ``chat_view._block_styled_lines`` 对 **未增量提交** 的 ``block.lines`` 行
   不按宽度预 wrap（此前只有 preview 行与 committed 行经 ``wrap_line``）——
   未提交行交给 ink 布局 ``wrap_runs_by_width`` 换行，该函数不消费
   ``AnsiLine.cont_prefix``（悬挂缩进）且词边界断点缺「半行约束」：
   长列表项在窄宽度下首行只剩项目符号（``•`` / ``1.``），内容顶格掉到下一行；
   提交后（``AppModel._block_to_ink_lines`` → ``wrap_line``）又恢复「标记 +
   内容同行、续行对齐内容列」→ 流式期间显示错乱、提交瞬间跳变。
2. ``wrap_runs_by_width`` 本身缺半行约束（任意未预 wrap 的 TEXT 行都会
   命中，如日志/浮窗/键位视图的行首标记）。

修复后：未提交行与已提交行共用 ``wrap_line``；``wrap_runs_by_width`` 的
词边界断点与 ``wrap_line`` 同口径（断点左侧内容须占半行以上）。
"""

from __future__ import annotations

import re

from src.renderer.ansi.helpers import AnsiLine, wrap_line
from src.tui._const import ContentCmd, PhaseDoneCmd, ToolOpenCmd
from src.tui.app.apply import apply_cmd
from src.tui.app.app import build_app_element
from src.tui.app.chat_view import _block_styled_lines
from src.tui.app.model import AppModel
from src.tui.app._state_types import ChatBlock
from src.tui.ink import StyledRun, wrap_runs_by_width
from src.tui.ink._render_api import renderToString
from src.tui.ink.helpers import strip_ansi

#: 聊天区宽度（足够窄以触发列表项折行，但不至于挤掉标记）。
_WIDTH = 40

#: 流式 spinner 帧（live content 末行追加；比较时剔除）。
_SPINNER = re.compile("[\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f]$")


def _wrap_texts(text: str, width: int) -> list[str]:
    """``wrap_runs_by_width`` 对单 run 文本的换行结果（纯文本行）。"""
    return [
        "".join(r.text for r in line.runs)
        for line in wrap_runs_by_width([StyledRun(text, None)], width)
    ]


def _rows_text(rows) -> list[str]:
    """``_block_styled_lines`` 产出的 rows → 纯文本行。"""
    return ["".join(r.text for r in row) for row in rows]


def _chat_rows(rendered: str) -> list[str]:
    """从整帧文本提取聊天区行（跳过顶栏/底栏与空行）。"""
    out: list[str] = []
    in_chat = False
    for line in strip_ansi(rendered).split("\n"):
        if line.startswith("\u258d"):  # 角色头 ▍💬 回答 / ▍💭 思考
            in_chat = True
            continue
        if not in_chat:
            continue
        if line.strip() == "":
            continue
        if (line.startswith("\u2501") or line.startswith("> 输入")
                or line.startswith("  \u2387")):
            break
        out.append(line)
    return out


# ── 1. wrap_runs_by_width 词边界半行约束 ──────────────────────


def test_marker_space_is_not_a_word_boundary_at_narrow_width() -> None:
    """行首标记后的唯一空格不得成为断点（首行不能只剩 ``•``）。"""
    rows = _wrap_texts("\u2022 这是一段中文", 10)
    assert rows[0] != "\u2022"
    assert rows == ["\u2022 这是一段", "中文"]


def test_ordered_marker_space_is_not_a_word_boundary() -> None:
    rows = _wrap_texts("1. 第一项内容很长", 10)
    assert rows[0] != "1."
    assert rows[0].startswith("1. 第一项")


def test_wrap_runs_matches_wrap_line_for_marker_lines() -> None:
    """无悬挂前缀时 ``wrap_runs_by_width`` 与 ``wrap_line`` 换行点一致。"""
    cases = [
        ("\u2022 这是一段中文", 10),
        ("1. 第一项内容很长", 10),
        ("\u2502 引用内容很长很长", 10),
        ("   缩进内容很长很长", 12),
        ("  \u25e6 子项内容很长很长", 10),
        ("The quick brown fox jumps", 20),
        ("hello world foo bar", 8),
    ]
    for text, width in cases:
        expected = [
            "".join(r.text for r in line.runs)
            for line in wrap_line(AnsiLine.of(text), width)
        ]
        assert _wrap_texts(text, width) == expected, (text, width)


def test_hard_wrap_still_ignores_word_boundaries() -> None:
    """``hard=True``（字符级硬拆）不受半行约束影响。"""
    rows = [
        "".join(r.text for r in line.runs)
        for line in wrap_runs_by_width(
            [StyledRun("hello world", None)], 5, hard=True,
        )
    ]
    assert rows == ["hello", " worl", "d"]


# ── 2. 未提交行预 wrap（与提交路径同源） ──────────────────────


def _block_with_list_item() -> ChatBlock:
    """构造未提交的 content 块（长列表项，折行需悬挂缩进）。"""
    line = AnsiLine.of("\u2022 一级内容很长很长很长很长很长很长很长很长很长很长很长很长很长很长")
    line.cont_prefix = "  "
    return ChatBlock(kind="content", lines=[line])


def test_uncommitted_rows_use_wrap_line_semantics() -> None:
    """未提交行的换行结果必须与 committed 路径（wrap_line）一致。"""
    block = _block_with_list_item()
    rows, ids = _block_styled_lines(block, 0, _WIDTH, with_ids=True)
    expected = [
        "".join(r.text for r in line.runs)
        for line in wrap_line(block.lines[0], _WIDTH)
    ]
    assert _rows_text(rows) == expected
    # 续行悬挂缩进（与首行内容列对齐）
    assert _rows_text(rows)[0].startswith("\u2022 一级内容")
    assert _rows_text(rows)[1].startswith("  长")
    # 多行产物 ⇒ 行标识带子行号（与 preview 多行源同口径）
    assert len(ids) == len(rows)
    assert all(isinstance(i, tuple) and i[0] == block.lines[0].sid for i in ids)


def test_uncommitted_rows_cache_invalidated_on_width_change() -> None:
    """宽度变化后重新换行（缓存键含宽度）。"""
    block = _block_with_list_item()
    narrow = _rows_text(_block_styled_lines(block, 0, 30, with_ids=True)[0])
    wide = _rows_text(_block_styled_lines(block, 0, 80, with_ids=True)[0])
    assert narrow != wide
    assert wide == ["\u2022 一级内容很长很长很长很长很长很长很长很长很长很长很长很长很长很长"]


def test_uncommitted_rows_short_line_unchanged() -> None:
    """不超宽的行零额外处理（单行、同一 sid 标识）。"""
    block = ChatBlock(kind="content", lines=[AnsiLine.of("短行")])
    rows, ids = _block_styled_lines(block, 0, _WIDTH, with_ids=True)
    assert _rows_text(rows) == ["短行"]
    assert ids == [block.lines[0].sid]


# ── 3. 端到端：被未关闭工具卡夹住的 live 块渲染 ────────────────


def _live_render(doc: str) -> list[str]:
    """工具卡未关闭（块被夹住 ⇒ content 不能增量提交）时的聊天区行。"""
    model = AppModel()
    model.width = _WIDTH
    apply_cmd(model, ToolOpenCmd(tool_id="t1", tool_name="bash", detail="echo hi"))
    for i in range(0, len(doc), 4):
        apply_cmd(model, ContentCmd(text=doc[i:i + 4]))
    rendered = renderToString(build_app_element(model, _WIDTH), {"columns": _WIDTH})
    return [_SPINNER.sub("", line) for line in _chat_rows(rendered)]


def _committed_render(doc: str) -> list[str]:
    """同一内容正常提交后的聊天区行（对照基线）。"""
    model = AppModel()
    model.width = _WIDTH
    apply_cmd(model, ContentCmd(text=doc))
    apply_cmd(model, PhaseDoneCmd(phase="segment_end"))
    rendered = renderToString(build_app_element(model, _WIDTH), {"columns": _WIDTH})
    return _chat_rows(rendered)


def test_live_list_rows_match_committed_rows() -> None:
    doc = "- 一级内容很长很长很长很长很长很长很长很长很长很长很长很长很长很长\n- 第二项\n"
    live = _live_render(doc)
    committed = _committed_render(doc)
    assert live == committed
    assert not any(line.strip() == "\u2022" for line in live)


def test_live_ordered_list_rows_match_committed_rows() -> None:
    doc = "1. 第一项内容很长很长很长很长很长很长很长很长很长很长很长很长\n   继续缩进行\n2. 第二项\n"
    live = _live_render(doc)
    committed = _committed_render(doc)
    assert live == committed
    assert not any(line.strip() == "1." for line in live)


def test_live_todo_rows_match_committed_rows() -> None:
    doc = "- [x] 已完成任务内容很长很长很长很长很长很长很长很长很长很长很长\n"
    live = _live_render(doc)
    committed = _committed_render(doc)
    assert live == committed
