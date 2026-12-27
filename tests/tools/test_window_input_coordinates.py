"""``bash_opt`` 窗口输入坐标口径 — 只接受截图像素整数（语义坐标一律拒绝）。

覆盖：
- ``parse_coordinate`` 只接受 int / 纯数字字符串；``center`` / ``50%`` /
  ``center+20`` / ``top+5`` 等语义坐标一律抛 ``ActionError``；
- ``build_action`` 对 ``click`` / ``move`` / ``hover`` / ``scroll`` / ``drag``
  的语义坐标在构建阶段即报参数非法；
- ``resolve_point`` / ``validate_point``（注入期解析）同样拒绝语义坐标，
  像素越界仍报「超出窗口范围」；
- 合法像素坐标（含数字字符串）解析为 int；
- ``BashOptFunc`` 执行含语义坐标的输入 op 时返回可读错误并停止后续 op。
"""

from __future__ import annotations

import json

import pytest

from src.tools._window_input.action import (
    COORD_HELP,
    Point,
    build_action,
    parse_coordinate,
    resolve_point,
    validate_point,
)
from src.tools._window_input.result import ActionError
from src.tools.bash_opt import BashOptFunc


@pytest.mark.parametrize("value", [
    "center", "middle", "top", "bottom", "left", "right",
    "50%", "12.5%", "center+20", "center-20", "left+20", "right-10",
    "top+5", "bottom-30", "Centre",
])
def test_parse_coordinate_rejects_semantic_values(value: str) -> None:
    with pytest.raises(ActionError) as excinfo:
        parse_coordinate(value)
    message = str(excinfo.value)
    assert "只接受像素整数" in message
    assert "语义坐标" in message


@pytest.mark.parametrize("value", [True, False, 1.5, None, [], {}, "12.5", "abc"])
def test_parse_coordinate_rejects_non_pixel_values(value) -> None:
    with pytest.raises(ActionError):
        parse_coordinate(value)


def test_parse_coordinate_accepts_pixel_ints_and_digit_strings() -> None:
    assert parse_coordinate(0) == 0
    assert parse_coordinate(120) == 120
    assert parse_coordinate("120") == 120
    assert parse_coordinate(" 7 ") == 7


def test_parse_coordinate_rejects_empty_and_negative() -> None:
    with pytest.raises(ActionError):
        parse_coordinate("")
    with pytest.raises(ActionError) as excinfo:
        parse_coordinate(-1)
    assert "不能为负数" in str(excinfo.value)


@pytest.mark.parametrize("op,params", [
    ("click", {"x": "center", "y": "50%"}),
    ("click", {"x": "center+20", "y": 10}),
    ("move", {"x": "top+1", "y": 10}),
    ("hover", {"x": 10, "y": "bottom-5"}),
    ("scroll", {"x": "50%", "y": 10}),
    ("drag", {"from_x": "center", "from_y": "50%", "to_x": 10, "to_y": 10}),
    ("drag", {"to_x": "right-10", "to_y": 10}),
])
def test_build_action_rejects_semantic_coordinates(op: str, params: dict) -> None:
    with pytest.raises(ActionError) as excinfo:
        build_action(op, params)
    message = str(excinfo.value)
    assert "只接受像素整数" in message
    assert "top+5" in message


def test_build_action_accepts_pixel_coordinates() -> None:
    click = build_action("click", {"x": 120, "y": 80, "count": 2})
    assert click.x == 120 and click.y == 80 and click.count == 2
    hover = build_action("hover", {"x": "120", "y": " 80 "})
    assert hover.x == 120 and hover.y == 80
    drag = build_action("drag", {
        "from_x": "1", "from_y": "2", "to_x": "3", "to_y": "4",
    })
    assert (drag.from_x, drag.from_y, drag.to_x, drag.to_y) == (1, 2, 3, 4)
    # 空白字符串视为未提供（与既有入参归一化一致）
    scroll = build_action("scroll", {"x": "  ", "y": "", "direction": "up"})
    assert scroll.x is None and scroll.y is None and scroll.direction == "up"


def test_resolve_and_validate_point_reject_semantic_values() -> None:
    with pytest.raises(ActionError) as excinfo:
        resolve_point("center", 10, 100, 100)
    assert "只接受像素整数" in str(excinfo.value)
    with pytest.raises(ActionError):
        validate_point(Point(x="50%", y=10), 100, 100)
    point = resolve_point(10, 20, 100, 100)
    assert (point.x, point.y) == (10, 20)


def test_resolve_point_rejects_out_of_range_pixels() -> None:
    with pytest.raises(ActionError) as excinfo:
        resolve_point(100, 0, 100, 100)
    assert "超出窗口范围" in str(excinfo.value)


@pytest.mark.asyncio
async def test_bash_opt_semantic_coordinate_error_stops_remaining_ops() -> None:
    class _Agent:
        def __init__(self) -> None:
            self._background_tasks = {"bg-1": {"pid": 4242}}

    func = BashOptFunc(task_id="bg-1", ops=[
        {"op": "click", "x": "center", "y": "50%"},
        {"op": "type", "text": "should-not-run"},
    ])
    func.set_agent(_Agent())
    payload = json.loads(await func.execute())

    assert len(payload["results"]) == 1
    item = payload["results"][0]
    assert item["op"] == "click" and item["ok"] is False
    assert "输入参数非法" in item["error"]
    assert "只接受像素整数" in item["error"]
    assert COORD_HELP in item["error"]
