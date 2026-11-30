"""scrollback 历史完整性回归测试（2026-12-01 用户报障）。

用户报障 1：「/load 命令后向上移动滚轮，看到前面一段截断」。
用户报障 2：「有时候会留下这在中间行」（历史中夹着状态栏/输入行）。

根因 1：``InkRenderer._scroll_grow``（底部对齐 + 文档贴底的整屏滚动增长快
路径）在单帧增长量 ``delta`` 超过一屏时：

  1. 预滚 ``delta`` 行——delta 超过屏幕高度后多出的滚动滚出的全是**空白
     行**，scrollback 出现一段空白；
  2. 位移区起点被钳到 ``vis_start``（新文档可见区首行）——新增行中位于
     屏幕上方的前段 ``[prev_h, vis_start)`` 从未写入终端，向上回滚时这些
     行缺失（表现为「内容截断」）。

根因 2：底栏（状态栏/输入区）位于文档末尾。整屏滚动（``tui_fixed_bottom_rows
=false``）时它们随内容一起滚动、被滚入 scrollback，向上回滚历史时出现旧
状态栏/输入行副本；且文档末尾有固定区时，新增行前 ``bottom`` 行落在旧底栏
位置，位移区从 ``prev_h`` 起写会跳过它们。

修复：
  - ``_scroll_grow``：预滚钳一屏；新增行超过一屏时位移区从 ``prev_h`` 起
    写入全部新增行（写入换行完成剩余滚动，总滚动恒为 delta）；
  - ``_scroll_grow_reserved``：位移区起点取 ``min(尾部锚点, 可见区起点)``、
    预滚行数按「写行自身能完成的滚动量」配平——底栏行永不进入滚动区域；
  - 默认开启固定底栏（DECSTBM，``tui_fixed_bottom_rows`` 默认 True），
    状态栏/输入区不再进入 scrollback（显式 False 可回退整屏滚动）。

覆盖：
  1. 整屏滚动：单帧大增长后 scrollback 与屏幕拼起来 == 完整新文档；
  2. 分批增长（模拟 /load 逐批回放）：每帧后 scrollback 连续、无空白；
  3. 文档矮于屏幕时的大增长：旧文档完整进入 scrollback；
  4. 固定底栏路径：大增长后内容行序列连续；
  5. 固定底栏路径：scrollback 中永不出现状态栏/输入行（用户报障 2）。
"""

from __future__ import annotations

import io

import pytest

from src.tui.ink.output import Frame, Line
from src.tui.ink.renderer import InkRenderer


def _line(text: str) -> Line:
    line = Line()
    line.append(text, None)
    return line


def _frame(texts: list[str]) -> Frame:
    return Frame([_line(t) for t in texts])


def _feed(stream: io.StringIO, parser, screen) -> str:
    data = stream.getvalue()
    stream.seek(0)
    stream.truncate(0)
    if data:
        parser.feed(data)
    return data


def _screen_lines(screen) -> list[str]:
    return [line.rstrip() for line in screen.display]


def _history_lines(screen) -> list[str]:
    rows = []
    for row in screen.history.top:
        if not row:
            rows.append("")
            continue
        rows.append("".join(row[i].data for i in range(max(row) + 1)).rstrip())
    return rows


def _visible_plus_history(screen) -> list[str]:
    """scrollback + 屏幕（自上而下）拼成的完整可见内容序列。"""
    return _history_lines(screen) + _screen_lines(screen)


def test_large_single_growth_keeps_scrollback_contiguous() -> None:
    """单帧增长超过一屏：scrollback 连续记录旧文档 + 新增行前段。"""
    pyte = pytest.importorskip("pyte")
    height = 20
    stream = io.StringIO()
    screen = pyte.HistoryScreen(40, height, history=4000)
    parser = pyte.Stream(screen)
    renderer = InkRenderer(stream=stream, height=height)

    old = [f"old{i:03d}" for i in range(30)]
    renderer.render(_frame(old))
    _feed(stream, parser, screen)

    new = old + [f"new{i:03d}" for i in range(80)]
    renderer.render(_frame(new))
    _feed(stream, parser, screen)

    # 屏幕 == 新文档最后 height 行；scrollback == 之前全部行（无空白、
    # 无缺失、顺序正确）。
    assert _screen_lines(screen) == new[-height:]
    assert _history_lines(screen) == new[:-height]
    assert renderer._buf_h == len(new)


def test_incremental_replay_growth_keeps_scrollback_contiguous() -> None:
    """分批增长（模拟 /load 逐批回放）：每批后 scrollback 连续、无空白。"""
    pyte = pytest.importorskip("pyte")
    height = 16
    stream = io.StringIO()
    screen = pyte.HistoryScreen(48, height, history=4000)
    parser = pyte.Stream(screen)
    renderer = InkRenderer(stream=stream, height=height)

    doc: list[str] = ["boot"]
    renderer.render(_frame(doc))
    _feed(stream, parser, screen)
    for batch in range(6):
        doc.extend(f"b{batch}-l{i:02d}" for i in range(40))
        renderer.render(_frame(doc))
        _feed(stream, parser, screen)
        # 每批完成后：屏幕 + scrollback 的内容行必须与当前文档完全一致
        # （首帧时屏幕上方的既有空白行被滚动写入 scrollback，过滤掉）。
        content = [
            line for line in _visible_plus_history(screen) if line
        ]
        assert content == doc


def test_short_document_large_growth_keeps_old_content_in_history() -> None:
    """文档矮于屏幕时的大增长：旧文档完整进入 scrollback，不留空白夹层。"""
    pyte = pytest.importorskip("pyte")
    height = 20
    stream = io.StringIO()
    screen = pyte.HistoryScreen(40, height, history=4000)
    parser = pyte.Stream(screen)
    renderer = InkRenderer(stream=stream, height=height)

    old = [f"old{i}" for i in range(5)]
    renderer.render(_frame(old))
    _feed(stream, parser, screen)

    new = old + [f"new{i:03d}" for i in range(45)]
    renderer.render(_frame(new))
    _feed(stream, parser, screen)

    history = _history_lines(screen)
    content = [line for line in history if line]
    # 旧文档行按序出现在 scrollback 中，其后紧跟新增行前段（屏幕上方那
    # 15 行是首帧时屏幕上本来就有的空白，不属于文档内容）。
    assert content == new[: len(new) - height]
    assert _screen_lines(screen) == new[-height:]


def test_reserved_bottom_growth_keeps_content_order() -> None:
    """固定底栏路径（默认开启）：大增长后内容行序列连续。"""
    pyte = pytest.importorskip("pyte")
    height = 20
    bottom = 5
    stream = io.StringIO()
    screen = pyte.HistoryScreen(40, height, history=4000)
    parser = pyte.Stream(screen)
    renderer = InkRenderer(stream=stream, height=height)

    old = [f"old{i:03d}" for i in range(30)] + [f"bot{i}" for i in range(bottom)]
    renderer.set_bottom_reserved(bottom)
    renderer.render(_frame(old))
    _feed(stream, parser, screen)

    new = (
        [f"old{i:03d}" for i in range(30)]
        + [f"new{i:03d}" for i in range(50)]
        + [f"bot{i}" for i in range(bottom)]
    )
    renderer.set_bottom_reserved(bottom)
    renderer.render(_frame(new))
    _feed(stream, parser, screen)

    # 屏幕（内容 + 固定底栏）正确。
    assert _screen_lines(screen) == new[-height:]
    # scrollback 中内容行顺序连续（底栏不参与滚动，不会出现在历史中）。
    content = [line for line in _history_lines(screen) if line]
    assert content == new[: len(new) - height]


def test_reserved_bottom_never_enters_scrollback() -> None:
    """固定底栏（默认开启）：大增长后 scrollback 不含状态栏/输入行。

    2026-12-01 用户报障「/load 后向上滚动，历史中间夹着状态栏/输入行」：
    固定底栏局部滚动下，底栏行不参与滚动区域，因此不会进入 scrollback；
    内容区滚出的历史仍完整（pyte HistoryScreen 验证）。
    """
    pyte = pytest.importorskip("pyte")
    height = 20
    bottom = 3
    bot = ["STATUS", "INPUT>", "HINT"]
    stream = io.StringIO()
    screen = pyte.HistoryScreen(60, height, history=4000)
    parser = pyte.Stream(screen)
    renderer = InkRenderer(stream=stream, height=height)

    old = [f"content{i:03d}" for i in range(30)] + bot
    renderer.set_bottom_reserved(bottom)
    renderer.render(_frame(old))
    _feed(stream, parser, screen)

    for batch in range(4):
        new = [f"content{i:03d}" for i in range(30 + 40 * (batch + 1))] + bot
        renderer.set_bottom_reserved(bottom)
        renderer.render(_frame(new))
        _feed(stream, parser, screen)

        history = _history_lines(screen)
        assert not [line for line in history if line in bot], (
            f"状态栏/输入行进入 scrollback: {history[:40]}"
        )
        assert [line for line in history if line] == new[: len(new) - height]
        assert _screen_lines(screen) == new[-height:]
