"""bash_opt 工具 JSON Schema — 纯数据定义（与执行逻辑分离）。

``bash_opt.py`` 只保留工具执行逻辑，``to_tool_schema`` 退化为一行委托；
本模块无副作用，``INPUT_OPS``（GUI 输入类 op 名单）的唯一真源在
``src/tools/_window_input/action.py``，此处延迟导入以避免导入环。

参数形态（2026-12 用户需求）：原 ``op`` 参数删除，改为 ``ops`` 对象数组
——每项是 ``{"op": "...", ...该 op 自己的参数}``，按数组顺序逐个执行
（某项失败即停）；顶层只保留任务级参数（``task_id`` / ``timeout`` /
``max_lines``），元素内同名键可覆盖。无论 1 项还是多项，结果一律返回
``{"results": [{"op": "...", "ok": true/false, ...}, ...]}``。

每个 op 的用法例 / 反例集中在 :data:`OP_GUIDE`（与 op 枚举同序，key 仍为
op 名），由 :func:`_render_op_guide` 渲染进模型可见的
``function.description``——模型常见的错误不是「不知道有某个 op」，而是
用错 op（read 当 wait、keys 代替 kill、屏幕绝对坐标点窗口、对 GUI 用 stdin
等），反例直接给出替代做法。

GUI 截图（op=screenshot 与 GUI 输入 op 的自动截图）**不保存文件**：截图
直接作为图片随工具结果返回（与 ``read_image`` 相同的图片块，存入内容寻址
附件库）。GUI 窗口输入 op（click / move / hover / drag / scroll / key / type）
在**输入注入完成后**会自动截取目标窗口（同一 ``window`` 选择器）并返回图片；
release 只释放全局按键 / 鼠标按钮，不截图。

GUI 能力只有三类：光标（鼠标）操作、截图、键盘输入；参数只保留完成这三类
操作所必需的项（坐标 / 按钮 / 次数 / 滚动 / 拖动 / 窗口 / 截图区域），
长按、连按、平滑、相对位移、投递方式、按键阶段、修饰键、悬停时长等调参项
以及窗口枚举 / 控件清单 / 剪贴板 / 图像文字定位 / 取色 / 标注 / 宏 / 序列
等能力均已移除。
"""

from __future__ import annotations

from typing import Any


def _input_ops() -> tuple:
    from ._window_input.action import INPUT_OPS

    return INPUT_OPS


#: 每个 op 的用法例（``usage``，可直接照抄的调用，均为 ``ops`` 数组形态）
#: 与反例（``counter``，最常见的误用及其替代做法）。顺序与 op 枚举一致，
#: 由 :func:`_render_op_guide` 渲染进模型可见的 ``function.description``。
#:
#: 写成「用法例 + 反例」而不是只列能力，是因为模型最容易犯的错不是不知道有
#: 这个 op，而是**用错 op**（拿 read 等完成、拿 keys 代替 kill、拿屏幕绝对
#: 坐标点窗口、对 GUI 用 stdin 等）。反例直接给出替代 op，模型据此即可自纠。
OP_GUIDE: dict[str, dict[str, str]] = {
    "read": {
        "usage": '{"task_id":"bg-1","ops":[{"op":"read"}]} 读增量、立即返回',
        "counter": "用 read 轮询等命令结束（等完成应 wait_all）",
    },
    "wait_all": {
        "usage": '{"ops":[{"op":"wait_all"}]} 任一后台 bash 完成即返回所有（无需 task_id）',
        "counter": "传 task_id 等单个任务（wait 已删除）",
    },
    "kill": {
        "usage": '{"task_id":"bg-1","ops":[{"op":"kill"}]} 杀进程树并校验',
        "counter": "用 keys 发 ctrl+c 代替 kill（常无效）",
    },
    "stdin": {
        "usage": '{"task_id":"bg-1","ops":[{"op":"stdin","text":"y"}]} 写一行',
        "counter": "给 GUI 输文本（用 type/key）",
    },
    "close_stdin": {
        "usage": '{"task_id":"bg-1","ops":[{"op":"close_stdin"}]} 送 EOF',
        "counter": "当结束任务（PTY 无真 EOF，用 kill）",
    },
    "keys": {
        "usage": '{"task_id":"bg-1","ops":[{"op":"keys","key":"ctrl+c"}]} 单键',
        "counter": "一次多键或整段文本（分次或 type）",
    },
    "screenshot": {
        "usage": '{"task_id":"bg-1","ops":[{"op":"screenshot"}]} 截图直接返回图片',
        "counter": "另存截图文件再 read_image（截图结果本身就是图片）；截桌面传 screen=true",
    },
    "click": {
        "usage": ('{"task_id":"bg-1","ops":[{"op":"click","x":120,'
                  '"y":80,"count":2}]} 点击后自动返回截图图片'),
        "counter": ("屏幕绝对坐标 / 把截图坐标当屏幕坐标 / 用 center、50%、"
                    "top+5 等语义坐标（只接受截图像素整数）"),
    },
    "move": {
        "usage": ('{"task_id":"bg-1","ops":[{"op":"move","x":100,"y":80}]} '
                  '只移光标，操作后自动返回截图图片'),
        "counter": "代替 click/hover（不会点击/悬停）",
    },
    "hover": {
        "usage": ('{"task_id":"bg-1","ops":[{"op":"hover","x":120,'
                  '"y":80}]} 悬停后自动返回截图图片'),
        "counter": "当点击用（悬停不按下）；用语义坐标（只接受像素整数）",
    },
    "drag": {
        "usage": ('{"task_id":"bg-1","ops":[{"op":"drag","to_x":200,'
                  '"to_y":120}]} 起点省略=窗口中心，操作后自动返回截图图片'),
        "counter": "漏 to_x/to_y 或只给一半起点",
    },
    "scroll": {
        "usage": ('{"task_id":"bg-1","ops":[{"op":"scroll","direction":"down",'
                  '"amount":5}]} 滚动后自动返回截图图片'),
        "counter": "移动/点击（只滚轮）；amount≤100",
    },
    "key": {
        "usage": ('{"task_id":"bg-1","ops":[{"op":"key","key":"ctrl+shift+s"}]} '
                  '按键后自动返回截图图片'),
        "counter": "输整段文本（用 type）",
    },
    "type": {
        "usage": ('{"task_id":"bg-1","ops":[{"op":"type","text":"hello",'
                  '"newline":true}]} 输入后自动返回截图图片'),
        "counter": "终端输入命令（用 stdin）；以为默认带回车",
    },
    "release": {
        "usage": '{"ops":[{"op":"release"}]} 无需 task_id',
        "counter": "传 task_id 想续命/重启任务",
    },
    "list_app": {
        "usage": ('{"ops":[{"op":"list_app","app_type":"browser"}]} '
                  '枚举本机已安装 GUI 应用（app_type 按类别过滤，省略=all；'
                  '返回 name + command 绝对路径 + args + category）'),
        "counter": ("手工翻开始菜单找 exe（先 list_app 拿 command 再用 bash "
                    "启动）；app_type 写目录路径（只接受英文类别名：browser/"
                    "editor/terminal/file_manager/media/image/office/"
                    "communication/development/game/other/all）"),
    },
}


def _render_op_guide() -> str:
    """把 :data:`OP_GUIDE` 渲染为模型可见的「用法例 / 反例」清单。

    Returns:
        以换行开头的多行文本（紧跟功能描述正文，避免与上句粘连）。每个 op
        占一行：``op：✓ <用法例>；✗ <反例>``。``✓`` / ``✗`` 便于模型与用户
        快速区分「照抄这条」与「别这么做」。
    """
    lines = ["", "每 op 用法例（✓）/ 反例（✗）："]
    for op, guide in OP_GUIDE.items():
        lines.append(f"{op}：✓ {guide['usage']}；✗ {guide['counter']}")
    return "\n".join(lines)


def _step_properties(INPUT_OPS: tuple) -> dict[str, Any]:
    """``ops`` 数组元素的参数定义（op 自身 + 该 op 的参数 + 任务级可覆盖键）。"""
    return {
        "op": {
            "type": "string",
            "enum": ["read", "wait_all", "kill", "stdin",
                     "close_stdin", "keys", "screenshot",
                     *INPUT_OPS, "list_app"],
            "description": "要执行的操作（见功能描述）",
        },
        "task_id": {
            "type": "string",
            "description": "该 op 的后台任务 ID（bg-xxx；缺省继承顶层 task_id）",
        },
        "timeout": {
            "type": "number",
            "description": "wait_all 超时秒数（缺省继承顶层 timeout）",
        },
        "max_lines": {
            "type": "integer",
            "description": "read 最多返回行数（缺省继承顶层 max_lines）",
        },
        "text": {
            "type": "string",
            "description": "输入文本（stdin/type 用；支持 Unicode）",
        },
        "newline": {
            "type": "boolean",
            "description": "stdin/type 末尾是否追加换行（stdin 默认 true）",
        },
        "encoding": {
            "type": "string",
            "description": "stdin 文本编码（默认 utf-8；GBK 控制台传 gbk）",
        },
        "key": {
            "type": "string",
            "description": "按键名（如 ctrl+c / f5 / esc / a，支持组合键）",
        },
        "window": {
            "type": "string",
            "description": "窗口选择器（缺省 main；active/#N/title:子串）",
        },
        "crop": {
            "type": "string",
            "description": "只截窗口内区域 x,y,width,height（原点为整窗左上角）",
        },
        "screen": {
            "type": ["boolean", "string", "number"],
            "description": "整屏/多显示器截取（true / primary / 序号；可省 task_id）",
        },
        "x": {
            "type": ["number", "string"],
            "description": "窗口内 X 坐标（截图像素整数；不接受 center/50% 等语义值）",
        },
        "y": {
            "type": ["number", "string"],
            "description": "窗口内 Y 坐标（截图像素整数；不接受 top/50% 等语义值）",
        },
        "button": {
            "type": "string",
            "enum": ["left", "right", "middle"],
            "description": "鼠标按钮：left（默认）/ right / middle",
        },
        "count": {
            "type": "number",
            "description": "点击次数（默认 1；2 = 双击）",
        },
        "direction": {
            "type": "string",
            "enum": ["up", "down", "left", "right"],
            "description": "滚动方向：up / down（默认）/ left / right",
        },
        "amount": {
            "type": "number",
            "description": "滚动量（默认 3，上限 100）",
        },
        "from_x": {
            "type": ["number", "string"],
            "description": "拖动起点 X（像素整数；省略时从窗口中心开始）",
        },
        "from_y": {
            "type": ["number", "string"],
            "description": "拖动起点 Y（像素整数；省略时从窗口中心开始）",
        },
        "to_x": {
            "type": ["number", "string"],
            "description": "拖动终点 X（像素整数，必填）",
        },
        "to_y": {
            "type": ["number", "string"],
            "description": "拖动终点 Y（像素整数，必填）",
        },
        "filter": {
            "type": "string",
            "description": "list_app 按名称/命令子串过滤（忽略大小写；省略返回全部）",
        },
        "app_type": {
            "type": "string",
            "description": ("list_app 类别过滤（英文类别名见功能描述；省略=all，逗号分隔多个）"),
        },
    }


def build_bash_opt_schema() -> dict[str, Any]:
    """构建 bash_opt 的 OpenAI function schema（每次调用返回全新 dict）。"""
    INPUT_OPS = _input_ops()
    return {
        "type": "function",
        "function": {
            "name": "bash_opt",
            "description": (
                "按 task_id 操作后台 bash 任务或 GUI：ops 为操作数组（至少 1 项，"
                "每项 {\"op\":\"...\", ...该 op 参数}，按顺序执行、某项失败即停），"
                "始终返回 results 列表（每项含 op / ok，单 op 也包在 results 里，"
                "失败项带 error）。**ops 能一起操作强制一起操作**：无依赖的多个 op"
                "（如 click+type、click+type+key、screenshot+read、多个 read）"
                "必须合并进同一次调用的 ops 数组一次执行，禁止拆成多次 bash_opt "
                "调用逐个 op；只有后一步参数依赖前一步返回的截图/结果时才分次调用。"
                "read 为增量读取：读后清空、"
                "立即返回、不接管任务生命周期（默认最后 1000 行，max_lines=0 "
                "不限）；wait_all（无需 task_id）任一后台 bash 完成即返回所有"
                "任务（已完成给 stdout/stderr/returncode/duration_ms 并移除，未完成给 "
                "status=running 与实时输出，任务继续运行；timeout 默认 300、"
                "0 不限）；kill 杀进程树并校验残留。GUI 只有"
                "光标、截图、键盘：window 选目标窗口（缺省 main，可 #N/title:"
                "子串），坐标只接受截图像素整数（原点窗口截图左上角；center/50%/"
                "top+5 等语义坐标按输入参数非法拒绝）；截图不保存文件、直接作为"
                "图片随结果返回（可 crop/screen）；GUI 窗口输入 op（click/move/"
                "hover/drag/scroll/key/type）操作完成后自动截图并返回图片（固定截"
                "目标窗口），release 除外。list_app 枚举本机已安装 GUI 应用"
                "（name、command 绝对路径、args、category；app_type 按类别过滤"
                "——browser/editor/terminal/file_manager/media/image/office/"
                "communication/development/game/other/all；filter 按名称/命令"
                "子串过滤；无需 task_id）。"
                "GUI 流程例："
                "bash({\"command\": \"notepad.exe\", \"timeout\": -1}) 启动取得 "
                "task_id → bash_opt({\"task_id\": \"bg-1\", \"ops\": [{\"op\": "
                "\"screenshot\"}]}) "
                "截图并直接看到图片 → click/type 操作（每次操作后自动返回截图）→ "
                "wait_all 或 kill 结束。反例：bash 不带 timeout=-1（负数）启动 GUI（start "
                "立即返回、进程脱离任务，bash_opt 找不到窗口）。"
                + _render_op_guide()
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "后台任务 ID（bg-xxx）；wait_all / release / list_app 与 screen 截图可省略",
                    },
                    "ops": {
                        "type": "array",
                        "description": "按顺序执行的操作数组（至少 1 项；每项 {\"op\":\"...\", ...该 op 参数}，某项失败即停）",
                        "items": {
                            "type": "object",
                            "properties": _step_properties(INPUT_OPS),
                            "required": ["op"],
                        },
                    },
                    "timeout": {
                        "type": "number",
                        "description": "wait_all 超时秒数（默认 300，0 不限）；ops 元素可覆盖",
                    },
                    "max_lines": {
                        "type": "integer",
                        "description": "read 最多返回行数（默认 1000；0 不按行截断）；ops 元素可覆盖",
                    },
                },
                "required": ["ops"],
            },
        },
    }


__all__ = ["build_bash_opt_schema", "OP_GUIDE"]
