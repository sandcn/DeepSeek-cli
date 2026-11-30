"""布局能力回归（2026-11-30 ui 渲染审查修复）。

覆盖：
  1. ``order``（普通流子节点排序；此前被忽略——docs 标注未实现但实际
     代码未消费，声明 order 的布局顺序错误）；
  2. ``flexDirection="column"`` + ``flexWrap``（新增：主轴纵向填列、超出
     可用高度换列；此前 column 方向 wrap 被忽略，容器无限向下堆叠）；
  3. column wrap 的 gap / alignItems / alignContent / justifyContent /
     wrap-reverse。
"""

from __future__ import annotations

from src.tui.ink import Box, Text, h
from src.tui.ink._render_api import renderToString


def _render(element, width: int = 20) -> list[str]:
    return renderToString(element, {"columns": width}).splitlines()


def _cell(width: int, height: int, text: str, **props):
    return h(
        Box,
        {"width": width, "height": height, "flexDirection": "column", **props},
        [h(Text, None, text)],
    )


def test_order_sorts_flow_children() -> None:
    element = h(
        Box,
        {"flexDirection": "row", "width": 20},
        [
            h(Text, {"key": "a", "order": 2}, "A"),
            h(Text, {"key": "b", "order": 0}, "B"),
            h(Text, {"key": "c", "order": 1}, "C"),
        ],
    )
    assert _render(element)[0].rstrip() == "BCA"


def test_column_wrap_moves_overflow_to_next_column() -> None:
    element = h(
        Box,
        {
            "flexDirection": "column",
            "flexWrap": "wrap",
            "width": 20,
            "height": 4,
            "alignItems": "flex-start",
            "columnGap": 1,
        },
        [
            _cell(3, 1, "A"),
            _cell(5, 1, "B"),
            _cell(2, 1, "C"),
            _cell(4, 1, "D"),
            _cell(6, 1, "E"),
        ],
    )
    lines = _render(element)
    assert len(lines) == 4, lines
    # 第一列宽 5（A/B/C/D 最大宽），第二列宽 6（E）；列间距 1 → E 在 x=6。
    assert lines[0].index("A") == 0
    assert lines[0].index("E") == 6, lines
    assert [line.strip() for line in lines] == ["A     E", "B", "C", "D"]


def test_column_wrap_align_content_center() -> None:
    element = h(
        Box,
        {
            "flexDirection": "column",
            "flexWrap": "wrap",
            "width": 20,
            "height": 4,
            "alignItems": "flex-start",
            "alignContent": "center",
            "columnGap": 1,
        },
        [
            _cell(3, 1, "A"),
            _cell(5, 1, "B"),
            _cell(2, 1, "C"),
            _cell(4, 1, "D"),
            _cell(6, 1, "E"),
        ],
    )
    lines = _render(element)
    # 内容宽 12，容器内宽 20 → extra 8 居中 → 列起点 4 / 10。
    assert lines[0].index("A") == 4
    assert lines[0].index("E") == 10


def test_column_wrap_justify_end_moves_last_column_item_down() -> None:
    element = h(
        Box,
        {
            "flexDirection": "column",
            "flexWrap": "wrap",
            "width": 20,
            "height": 4,
            "alignItems": "flex-start",
            "justifyContent": "flex-end",
            "columnGap": 1,
        },
        [
            _cell(3, 1, "A"),
            _cell(5, 1, "B"),
            _cell(2, 1, "C"),
            _cell(4, 1, "D"),
            _cell(6, 1, "E"),
        ],
    )
    lines = _render(element)
    # 第二列只有 E（高 1），列可用高 4 → flex-end 放到第 4 行（index 3）。
    assert lines[3].index("E") == 6, lines


def test_column_wrap_reverse_puts_first_column_rightmost() -> None:
    element = h(
        Box,
        {
            "flexDirection": "column",
            "flexWrap": "wrap-reverse",
            "width": 20,
            "height": 4,
            "alignItems": "flex-start",
            "columnGap": 1,
        },
        [
            _cell(3, 1, "A"),
            _cell(5, 1, "B"),
            _cell(2, 1, "C"),
            _cell(4, 1, "D"),
            _cell(6, 1, "E"),
        ],
    )
    lines = _render(element)
    # 首列（A-D，宽 5）在最右 x=7；第二列（E，宽 6）在最左 x=0。
    assert lines[0].index("E") == 0, lines
    assert lines[0].index("A") == 7, lines


def test_column_flex_basis_controls_height() -> None:
    element = h(
        Box,
        {"flexDirection": "column", "width": 10, "height": 6},
        [
            h(Text, {"flexBasis": 3}, "A"),
            h(Text, None, "B"),
        ],
    )
    lines = _render(element)
    # A 的 flexBasis 把高度扩到 3 → B 从第 4 行开始（index 3）；
    # renderToString 会去掉末尾空行，行数可能 < 显式 height。
    assert len(lines) >= 4, lines
    assert lines[3].rstrip() == "B", lines
