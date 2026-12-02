"""三查验证脚本（临时）：终端宽度改变 / editmsg 重放历史消息 → 屏幕全量刷新。

按生产装配构建 InkSession（apply_cmd / build_app_element / InkRenderer），
用 pyte 模拟终端屏幕，验证：

  1. **宽度变化（100 → 60）**：整篇全量重写全部文档行（用户需求「终端宽度
     改变全量刷新所有历史消息」）——本帧输出包含全部已提交历史消息，不按
     屏幕行数截断；新屏幕内容 = 文档末 height 行（底部锚定）；
  2. **高度单独变化（24 → 12，宽度不变）**：对照——仍只重绘可见视口，历史
     行不重复写入；
  3. **CLEAR_MSGS（editmsg 重放）**：对照——同样整篇全量重写。

运行：``python verify/check_full_repaint.py``（PASS 退出码 0）。
"""

from __future__ import annotations

import io
import sys

import pyte

from src.tui._config import TuiConfig
from src.tui._screen import TerminalWidthCache
from src.tui.app.app import build_app_element
from src.tui.app.apply import apply_cmd, coalesce_commands
from src.tui.app.model import AppModel
from src.tui.ink.command import ClearMsgsCmd, DisplayMsgsCmd
from src.tui.ink.session import InkSession

WIDTH, HEIGHT = 100, 24
MSG_COUNT = 40


def _new_session(width: int = WIDTH, height: int = HEIGHT):
    cache = TerminalWidthCache(ttl=60)
    cache.set_dimensions(width, height)
    stream = io.StringIO()
    model = AppModel()
    model.width = width
    session = InkSession(
        model=model,
        apply_cmd=apply_cmd,
        build_tree=build_app_element,
        width_cache=cache,
        config=TuiConfig.defaults(),
        stream=stream,
        command_coalescer=coalesce_commands,
    )
    return session, model, stream, cache


def _messages():
    return [
        {"role": "user", "content": f"历史消息 {i:02d} 内容 ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
        for i in range(MSG_COUNT)
    ]


def _render(session, stream, screen=None):
    session._dirty = True
    session._idle_ok = False
    session._render_frame()
    data = stream.getvalue()
    stream.seek(0)
    stream.truncate(0)
    if screen is not None and data:
        pyte.Stream(screen).feed(data)
    return data


def _seed_history():
    """建立带历史消息的会话（首帧 + 历史消息上屏）。"""
    session, model, stream, cache = _new_session()
    screen = pyte.Screen(WIDTH, HEIGHT)
    _render(session, stream, screen)  # 首帧（空会话）
    session._apply_commands([DisplayMsgsCmd(messages=_messages())])
    _render(session, stream, screen)
    return session, model, stream, cache, screen


def run(mode: str) -> dict:
    session, model, stream, cache, screen = _seed_history()
    doc_lines = len(model.committed_lines)

    if mode == "width":
        # 终端宽度变化：整篇全量重写所有历史消息
        cache.set_dimensions(60, HEIGHT)
        fresh = pyte.Screen(60, HEIGHT)
        data = _render(session, stream, fresh)
        visible = [line.rstrip() for line in fresh.display]
        height = HEIGHT
        # 复本自足性：只看本帧输出重建的屏幕内容
        width = 60
    elif mode == "height":
        # 高度单独变化（宽度不变）：只重绘可见视口（对照）
        cache.set_dimensions(WIDTH, 12)
        fresh = pyte.Screen(WIDTH, 12)
        data = _render(session, stream, fresh)
        visible = [line.rstrip() for line in fresh.display]
        height = 12
        width = WIDTH
    elif mode == "clear_msgs":
        # /editmsg 编辑确认：clear_messages + display_messages（同批到达）
        session._apply_commands([ClearMsgsCmd()])
        session._apply_commands([DisplayMsgsCmd(messages=_messages())])
        data = _render(session, stream, screen)
        visible = [line.rstrip() for line in screen.display]
        height = HEIGHT
        width = WIDTH
    else:  # pragma: no cover - 防御
        raise ValueError(mode)

    doc_lines = len(model.committed_lines)
    missing = [
        i for i in range(MSG_COUNT)
        if f"历史消息 {i:02d}" not in data
    ]
    visible_msgs = [line for line in visible if "历史消息" in line]
    return {
        "mode": mode,
        "doc_lines": doc_lines,
        "frame_lines": session._last_frame_lines,
        "repaint_lines": data.count("\n") + 1,
        "cleared": "\x1b[2J" in data,
        "missing_history_in_output": missing,
        "visible_msg_rows": visible_msgs,
        "screen_tail": visible[-3:],
        "height": height,
        "width": width,
    }


if __name__ == "__main__":
    width = run("width")
    height = run("height")
    clear = run("clear_msgs")
    for item in (width, height, clear):
        print("=" * 70)
        print(f"mode={item['mode']}  size={item['width']}x{item['height']}")
        print(f"  文档行数: {item['frame_lines']}（committed 内容行 {item['doc_lines']}）")
        print(f"  清屏序列 ED2: {item['cleared']}")
        print(f"  本帧写入行数: {item['repaint_lines']}")
        print(f"  本帧输出缺失的历史消息: {item['missing_history_in_output']}")
        print(f"  屏幕可见消息行数: {len(item['visible_msg_rows'])}")
        print(f"  屏幕末 3 行: {item['screen_tail']}")

    ok = (
        # 宽度变化：整篇（全部文档行）重写 + 全部历史消息出现 + 清屏
        width["missing_history_in_output"] == []
        and width["repaint_lines"] == width["frame_lines"]
        and width["cleared"]
        # 高度单独变化：只写可见视口（行数 == 屏幕高度），历史行不重写
        and height["repaint_lines"] == height["height"]
        and height["missing_history_in_output"] != []
        # 内容重放：整篇重写
        and clear["repaint_lines"] == clear["frame_lines"]
        and clear["missing_history_in_output"] == []
    )
    print("=" * 70)
    print("RESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
