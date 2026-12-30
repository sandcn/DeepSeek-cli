"""
bash_opt — 按 task_id 顺序执行 ops 中的后台 bash / GUI 操作

配合 bash 工具后台模式（timeout 给负数立即后台，或超时自动转后台）使用。bash 后台启动后返回
{"task_id": "bg-xxx", "status": "running"}，大模型可据此用 bash_opt 工具
按 task_id 操作。

参数形态：``ops`` 是操作数组（原 ``op`` 参数已删除），每项是
``{"op": "...", ...该 op 自己的参数}``，按数组顺序逐个执行，某项失败即停
（后续项不再执行）；顶层只保留任务级参数（task_id / timeout / max_lines），
元素内同名键可覆盖。无论 1 项还是多项，结果一律返回
``{"results": [{"op": "...", "ok": true/false, ...}, ...]}``（失败项带
``error``，成功纯文本结果放 ``text``，JSON 结果平铺原字段）。
支持的 op：

- op=read   读取后台命令**当前已产生**的全部输出并清空缓冲，立即返回（不等待完成）
- op=wait_all  等待任意一个后台 bash 任务完成即返回**所有**后台 bash 任务
            （无需 task_id；JSON：count/completed/running/timed_out/tasks，
            tasks 每项含 task_id/status/stdout/stderr/returncode/duration_ms
             （命令运行时长，毫秒；运行中为 null）；超时同样
            返回所有任务并带 timed_out=true，任务继续运行）
- op=kill   杀死后台命令的所有进程树（进程组 + 全部递归后代），杀完后
            **校验**进程是否真正退出（僵尸视为已终止）；仍有存活则**自动
            补杀**（最多 3 轮尝试），返回信息报告校验结论与残留 PID
- op=stdin  向后台命令的 stdin 发送文本输入（text 参数，newline 可选是否追加
            换行，encoding 指定文本编码；缺省 **utf-8**——与 bash 工具为子进程
            统一设置的 stdio 编码一致）。需要按系统 ANSI 代码页（中文 Windows =
            gbk）写入原生控制台程序时显式传 encoding='gbk'
- op=close_stdin  关闭后台命令的 stdin（发送 EOF）：bash 任务统一在 PTY 中
            运行，**没有真正的 EOF**——只是写入 EOT（ConPTY 为 \x1a /
            POSIX 为 \x04）模拟按键。依赖 stdin EOF 的命令请用 op=kill 结束
            任务。**PTY 的 stdin 通道不会因此关闭**，之后仍可继续
            op=stdin / op=keys
- op=keys   向后台命令发送光标/键盘消息（自动路由：目标进程有 GUI 窗口时
            作为窗口级键盘消息注入该窗口，否则回退写入终端——跨平台
            ANSI/VT100 转义序列；支持 ctrl+c 等修饰键组合、esc/pageup 等
            别名、单个字符与 f1-f24）。无响应时用 op=kill
- op=list_app  枚举当前系统已安装的 GUI 应用（无需 task_id / Agent 上下文，
            只读、不接管任何任务）：返回 JSON ``count`` / ``apps``，每项含
            ``name``（显示名）、``command``（可执行文件绝对路径，当前平台本地
            路径形态，可直接交给 bash 启动）、``args``（默认启动参数，可空）、
            ``category``（英文类别：browser / editor / terminal / file_manager /
            media / image / office / communication / development / game /
            other）、``source``（来源）；可选 ``app_type`` 按类别过滤（上述
            类别名 + all，省略/all=全部，多个类别用逗号分隔），``filter``
            按名称 / 命令子串过滤（忽略大小写）。拿到 command 后可用
            ``bash(command=..., timeout=-1)`` 启动程序，再按 task_id 用
            screenshot / 输入 op 操作窗口。Windows 枚举开始菜单快捷方式
            （COM 解析 .lnk）、打包应用（explorer.exe +
            shell:AppsFolder\<AppID>）与注册表 App Paths；macOS 枚举 .app 包；
            Linux 枚举 XDG .desktop 条目

典型 GUI 流程（先用 bash 后台启动程序，再用本工具操作）：

1. ``bash({"command": "notepad.exe", "timeout": -1})`` → 返回
   ``{"task_id": "bg-xxx", "status": "running"}``。窗口创建有延迟，
   screenshot / 输入 op 会自动等待窗口出现（约 5 秒）；
2. ``bash_opt({"task_id": "bg-xxx", "ops": [{"op": "screenshot"}]})``
   → 截图直接作为图片随结果返回（与 read_image 相同的图片块，不保存文件），
   按截图左上角像素坐标定位控件；
3. ``bash_opt({"task_id": "bg-xxx", "ops": [{"op": "click", "x": 120, "y": 80}, {"op": "type", "text": "hello"}]})``
   可一次顺序执行多个 op（每项带自己的参数）；每次输入注入完成后自动截图
   并随结果返回图片，可直接复核；
4. 结束：``bash_opt({"task_id": "bg-xxx", "ops": [{"op": "kill"}]})`` 终止程序，
   或 ``bash_opt({"ops": [{"op": "wait_all"}]})`` 取所有后台任务结果。

GUI 能力只保留三类：**鼠标 / 光标操作、截图、键盘输入**。

- op=screenshot  把后台命令（及其子进程）的窗口，或整个屏幕，截图并直接
                 作为图片返回（不保存截图文件：PNG 字节存入内容寻址附件库，
                 结果同时含文本元信息与图片块；可选 crop 指定只截取的像素
                 区域，window 选择目标窗口；screen=true（含字符串 'true'）/
                 'primary'/序号 做整屏 / 多显示器截取（不需要进程句柄））
- op=move / hover / click / drag / scroll / key / type / release
                 向后台命令的 **GUI 窗口**注入鼠标 / 键盘 / 文本输入
                 （window 选择目标窗口；鼠标按钮、双击、拖动、滚轮、组合键、
                  任意 Unicode 文本；release 释放按下的键与鼠标按钮，清理
                  长按留下的悬空状态）。除 release 外，输入注入完成后都会
                  自动截取目标窗口并随结果返回图片（无需 path 参数）

坐标口径（输入 op 通用）：x / y **只接受截图像素整数**（>= 0），原点为
**窗口截图左上角**（与 op=screenshot 产物一致，便于「先截图看清界面，
再按截图像素点操作」）；'center' / '50%' / 'center+20' / 'top+5' 等语义
坐标一律按输入参数非法拒绝。

多个操作能合并时**必须合并进同一次调用的 ops 数组**（如 click + type、
click + type + key）：无依赖的多个 op 一次顺序执行，禁止拆成多次调用逐个
op；仅当后一步参数依赖前一步返回的截图 / 结果时才分次调用。

read 为**增量读取**：后台任务运行期间的每一行输出都会累积到内部缓冲，
每次 read 取走当前全部累积内容并清空，适合实时观察长时任务（编译/下载/
日志流）的进度；任务最终完整结果由 op=wait_all 获取。

read 属**只读观察**：不接管任务生命周期——任务完成后的结果仍由对话轮次正常
回灌，不会因为「read 看一眼进度」而丢失。缓冲有内存上限（超限丢弃最旧
内容），单次返回默认最多 **1000 行**（``max_lines`` 可调，``0`` 不按行截断），
并且还有字符上限（超限只返回尾部最新内容并标注 truncated），避免超长输出
撑爆上下文。

需要**接管任务**（不再由对话轮次自动等待 / 回灌结果）的 op 只有：
stdin / close_stdin / keys / kill / wait_all 与窗口输入（click 等）——它们
要么与任务交互、要么显式终止 / 批量取结果、要么向 GUI 注入输入，此后须由
模型主动 wait_all 取最终输出。

op=list_app 与任何后台任务无关（无需 task_id，可在没有 Agent 上下文时执行）：
只读枚举本机已安装 GUI 应用。

多窗口选择（window 参数，截图 / 输入 op 通用）：一个 GUI 程序往往同时存在
多个顶层窗口（主窗口、弹出菜单、下拉浮层、文件对话框），因此 screenshot /
输入 op 都接受 window 选择器——'main'（缺省主窗口，可见性优先）、
'active'（前台窗口）、'#N'（**可操作窗口**按 Z 序第 N 个，1 = 最靠前）、
'handle:0x…'、'title:子串'、'class:子串'、'pid:1234'、'popup'（无标题弹层）、
'dialog'（对话框）。不可见（visible=false）或已最小化的窗口不会被 'main' /
'#N' / 'popup' / 'dialog' 选中。

截图结果 JSON 附带被截窗口的句柄 / 标题 / 候选窗口总数，便于确认选对了窗口。

窗口输入同样按 task_id 定位该命令进程树的可见窗口：click 支持左/右/中键与
双击，drag 支持按住左/右/中键拖拽（带轨迹插值），scroll 支持上下左右滚动，
key 支持 ctrl+shift+s 之类的组合键，type 逐字符输入任意 Unicode 文本。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections import deque
from typing import TYPE_CHECKING

from .base import Func
from .bash import (
    READ_BUFFER_DROPPED_KEY,
    READ_BUFFER_LEN_KEY,
    _remember_echo_lines,
    kill_process_tree,
)
from ._bash_opt_schema import build_bash_opt_schema
from ._process_output import CHILD_STDIO_ENCODING

if TYPE_CHECKING:  # 仅类型检查；运行时经 _screenshot_api() 惰性导入
    from ._screenshot import CropRegion

logger = logging.getLogger(__name__)

#: 窗口输入 op 名（与 ``_window_input.INPUT_OPS`` 必须一致，测试断言同步）。
#: ★ 用字面量而非顶层导入：``INPUT_OPS`` 来自 GUI 模块，导入它会拖慢
#: ``bash_opt`` 的工具加载；而 op 分派（read / wait_all 等纯文本 op）每次调用
#: 都要判断是否属于输入类。GUI 能力在真正执行 screenshot / 输入 op 时才导入。
_INPUT_OPS_LITERAL: tuple[str, ...] = (
    "click", "move", "hover", "drag", "scroll", "key", "type", "release",
)


class _ToolError(str):
    """标记为「错误结果」的工具返回文本（仍是 str，兼容既有文本消费与断言）。

    bash_opt 的成功结果也常以 ``(`` 开头的说明文本返回（如「(已向后台任务 …
    发送 stdin 输入…)」），不能仅凭括号前缀判定错误；各 op 的错误出口统一
    返回本类型，``_execute_single_op`` 据此给出 ``ok=False``，供「出错即停」
    与 results 项标记使用。
    """


def _screenshot_api():
    """惰性导入截图能力（仅 screenshot / 输入后复核截图使用）。"""
    from . import _screenshot
    return _screenshot


def _window_input_api():
    """惰性导入窗口输入能力（仅 GUI 输入 op 使用）。"""
    from . import _window_input
    return _window_input


def _terminal_keys_api():
    """惰性导入终端按键映射（仅 op=keys 的终端回退使用）。"""
    from . import _terminal_keys
    return _terminal_keys


def _app_listing_api():
    """惰性导入已安装应用枚举能力（仅 op=list_app 使用）。"""
    from . import _app_listing
    return _app_listing


def _parse_bash_fields(text: str):
    """惰性导入 bash 三元结果解析（仅 ``op=wait_all`` 的回退路径使用）。

    顶层导入 ``..core.base_agent`` 会给工具加载多付约 46ms（独立导入时）；
    该模块只在 wait_all 回退解析时需要。
    """
    from ..core.base_agent import _parse_bash_result_fields
    return _parse_bash_result_fields(text)


def _parse_bash_duration_ms(text: str):
    """惰性导入 bash 结果 ``duration_ms`` 解析（仅 wait_all 已完成任务回退用）。"""
    from ..core.base_agent import _parse_bash_result_duration_ms
    return _parse_bash_result_duration_ms(text)


def default_stdin_encoding() -> str:
    """``op=stdin`` 的默认文本编码：跟随 bash 工具的 stdio 约定（``utf-8``）。

    为什么不再按系统 ANSI 代码页（``GetACP``，中文 Windows = cp936）取默认：

      - bash 工具启动**每个**后台任务时，包装脚本都会把子进程 stdio 统一为
        无 BOM UTF-8——``[Console]::InputEncoding`` / ``OutputEncoding`` /
        ``$OutputEncoding`` 与 ``PYTHONIOENCODING`` / ``PYTHONUTF8``（见
        ``bash._powershell_encoding_line``）；
      - 于是 Python / Node / PowerShell 等程序都按 UTF-8 读 stdin：按 GBK
        写入的中文会被当成非法字节直接抛错（实测 Python 3.11：
        ``UnicodeDecodeError: 'utf-8' codec can't decode byte 0xd6``）；
      - 原生控制台程序（``cmd /c sort`` / ``findstr``）在包装脚本设置
        ``Console.InputEncoding = UTF-8`` 后同样按 UTF-8 解码，实测中文
        输入 / 输出均正常——旧的 ``gbk`` 默认反而是少数派。

    需要按系统 ANSI 代码页（中文 Windows = GBK）写入旧式程序时显式传
    ``encoding='gbk'``。Cygwin / MSYS2 与原生 Windows 一致返回 ``utf-8``。
    """
    return CHILD_STDIO_ENCODING


#: PTY master 写入的总超时（秒）——子进程长时间不读取输入时，写缓冲区会持续
#: 占满；无上限重试会让工具调用永久挂住，这里给出兜底超时（超时转可读错误）。
_PTY_WRITE_TIMEOUT: float = 5.0
#: PTY 写入遇 EAGAIN 时的重试间隔（秒）
_PTY_WRITE_RETRY_INTERVAL: float = 0.01

# 终端按键名 → ANSI/VT100 序列的解析见 ``_terminal_keys`` 模块：它复用
# ``_window_input.keys`` 的键名别名与组合键语法（与 op=key 完全一致），
# 支持 esc/del/pageup/ctrl+c 等别名、修饰键组合、单个字符与 f1-f20。


async def _write_pty_all(fd: int, data: bytes, *,
                         timeout: float = _PTY_WRITE_TIMEOUT,
                         retry_interval: float = _PTY_WRITE_RETRY_INTERVAL) -> None:
    """向 PTY master 写入全部数据，处理非阻塞 EAGAIN（缓冲区满时短暂重试）。

    PTY master 被包装进 asyncio 读管道后处于非阻塞模式；子进程不读取时
    写缓冲区可能短暂占满，os.write 抛 BlockingIOError，这里等待后重试
    直至写完。写入失败（fd 关闭 / EIO 等）抛 OSError 由调用方处理。

    ★ 重试有**总超时**（``timeout``）：目标进程长时间不读取输入（如挂起 /
    死循环）时，缓冲区会一直占满；没有上限的话本协程会永久挂住工具调用。
    超时抛 :class:`TimeoutError`（``OSError`` 子类），由调用方转成可读错误。

    Args:
        fd: PTY master 文件描述符。
        data: 待写入字节。
        timeout: 写入总超时（秒，<= 0 表示不限制）。
        retry_interval: EAGAIN 之后的重试间隔（秒）。
    """
    view = memoryview(data)
    total = 0
    deadline = time.monotonic() + float(timeout) if timeout and timeout > 0 else None
    while total < len(view):
        try:
            written = os.write(fd, view[total:])
        except BlockingIOError:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"PTY 写入超时（超过 {timeout:g} 秒）：目标进程未读取输入，"
                    f"写缓冲区持续占满"
                ) from None
            await asyncio.sleep(retry_interval)
            continue
        total += written


def _write_pty_all_blocking(fd: int, data: bytes) -> None:
    """阻塞 fd 上写完 ``data``（Windows ConPTY 输入管道；在工作线程里调用）。

    Windows 匿名管道不支持 CRT 非阻塞模式（``os.set_blocking`` 对管道 fd
    无效），``os.write`` 在缓冲区满时**直接阻塞**而不是抛 BlockingIOError。
    因此不能在事件循环线程里调用——否则目标程序不读输入时整个应用冻结
    （TUI 无响应、其他工具也停摆）。调用方用 ``asyncio.to_thread`` 包一层，
    并用 ``asyncio.wait_for`` 提供超时（见 :func:`_write_pty_bytes`）。

    Args:
        fd: 写端文件描述符。
        data: 待写入字节。
    """
    view = memoryview(data)
    total = 0
    while total < len(view):
        written = os.write(fd, view[total:])
        if written <= 0:  # pragma: no cover - 管道关闭时会抛 OSError
            raise OSError("PTY 写入返回 0（写端已关闭）")
        total += written


async def _write_pty_bytes(fd: int, data: bytes) -> None:
    """向 PTY / ConPTY 写端写完数据（按平台选择非阻塞或线程化写入）。

    - POSIX：master fd 已被 ``connect_read_pipe`` 设为非阻塞，走
      :func:`_write_pty_all`（EAGAIN 重试 + 总超时）；
    - Windows ConPTY：写端是阻塞匿名管道，必须放到工作线程（否则阻塞事件
      循环），用 ``asyncio.wait_for`` 限制等待时间。

    Raises:
        OSError: 写入失败 / 超时（``TimeoutError`` 是 ``OSError`` 子类）。
    """
    if os.name == "nt":
        await asyncio.wait_for(
            asyncio.to_thread(_write_pty_all_blocking, fd, data),
            timeout=_PTY_WRITE_TIMEOUT,
        )
        return
    await _write_pty_all(fd, data)


def _format_position(arguments: dict, x_key: str = "x", y_key: str = "y") -> str:
    """把窗口内坐标显示为 ``@x,y``（缺省为 ``@center``，仅用于工具调用展示）。"""
    x = arguments.get(x_key)
    y = arguments.get(y_key)
    if x is None and y is None:
        return "@center"
    return f"@{x},{y}"


class BashOptFunc(Func):
    """按 task_id 操作后台 bash 任务（bash timeout=-1 启动）。"""

    name = "bash_opt"
    _DEFAULT_WAIT_TIMEOUT: int = 300
    #: 截图「等待窗口出现」的总时长（秒）：GUI 程序启动后窗口创建有延迟，
    #: 首轮未找到窗口时按 _SCREENSHOT_RETRY_INTERVAL 轮询重试。
    _SCREENSHOT_WAIT_SECONDS: float = 5.0
    #: 截图重试轮询间隔（秒）
    _SCREENSHOT_RETRY_INTERVAL: float = 1.0
    #: 单轮截图操作的硬超时（秒）——GDI/外部命令卡死时兜底
    _SCREENSHOT_TIMEOUT: float = 30.0
    #: 输入注入「等待窗口出现」的总时长（秒）：GUI 程序窗口创建有延迟
    _INPUT_WAIT_SECONDS: float = 5.0
    #: 输入注入重试轮询间隔（秒）
    _INPUT_RETRY_INTERVAL: float = 1.0
    #: 单轮输入注入的硬超时（秒）——注入调用阻塞时兜底
    _INPUT_TIMEOUT: float = 30.0
    #: op=read 单次返回的字符上限（保留尾部最新内容）
    #: 长时任务的累积输出可能极大，原样返回会撑爆模型上下文；这里在返回时
    #: 截断并明确标注（内存侧的缓冲上限见 ``bash._READ_BUFFER_MAX_CHARS``）。
    _READ_OUTPUT_MAX_CHARS: int = 100_000
    #: op=read 单次返回的**行数**上限（保留尾部最新行；与 bash 工具的
    #: ``MAX_LINES`` 对齐，避免一次 read 把几十万行日志灌进上下文）。
    #: ``max_lines=0`` 表示不按行截断，只受 ``_READ_OUTPUT_MAX_CHARS`` 约束。
    _READ_MAX_LINES_DEFAULT: int = 1000
    #: op=close_stdin 关闭写端时的等待上限（秒）——管道对端不响应时不无限挂住
    _STDIN_CLOSE_TIMEOUT: float = 3.0
    #: op=list_app 枚举系统已安装应用的硬超时（秒）——Windows 下要经 PowerShell
    #: Get-StartApps 列打包应用（实测约 4 秒），系统卡死时兜底
    _APP_LIST_TIMEOUT: float = 20.0
    #: stdin 的默认文本编码：跟随 bash 工具为子进程统一设置的 stdio 编码
    #: （见 :func:`default_stdin_encoding` 与
    #: ``_process_output.CHILD_STDIO_ENCODING``）。
    _DEFAULT_STDIN_ENCODING: str = CHILD_STDIO_ENCODING
    #: 由 bash_opt **接管生命周期**的 op：这些操作要么输入交互（stdin /
    #: close_stdin / keys / 窗口输入）、要么显式终止任务（kill），任务不再由
    #: 对话轮次自动等待与回灌结果。
    #: ★ 只读观察型 op（read / screenshot）**不接管**：否则模型「read 看一眼
    #: 进度」就会让任务完成结果再也回灌不到对话（被
    #: _collect_done_background_messages 静默清理）——见模块行为说明。
    #: ★ release 也从集合中排除：它释放的是**全局**按下的键 / 鼠标按钮，
    #: 与后台任务生命周期无关；若照旧接管，一次 release 就会让任务完成结果
    #: 不再自动回灌（静默丢失）。
    _MANAGED_OPS: tuple[str, ...] = (
        "stdin", "close_stdin", "keys", "kill",
        *(_op for _op in _INPUT_OPS_LITERAL if _op != "release"),
    )
    #: 与具体进程 / 窗口无关、**无需 task_id** 即可执行的 op（其余 op 仍需要
    #: 后台任务的进程句柄 / 窗口）。wait_all 批量操作所有后台 bash 任务，
    #: 不按单个 task_id 定位；list_app 枚举本机已安装 GUI 应用；screenshot 的
    #: 整屏形态见 :meth:`_can_run_without_task`。
    _TASKLESS_OPS: tuple[str, ...] = ("release", "wait_all", "list_app")
    #: 已结束后台任务的记忆条数（FIFO）——供再次操作同一 task_id 时给出
    #: 「已被 wait_all 取走结果 / 已被 kill 终止」这类精确提示，而不是误导性的
    #: 「任务不存在（请先用 bash 启动）」。
    _FINISHED_MEMORY: int = 50
    #: 存放「已结束任务」记忆的 agent 属性名（由本工具在运行时惰性创建）
    _FINISHED_ATTR: str = "_bashopt_finished_tasks"

    @classmethod
    def to_tool_schema(cls):
        # schema 字面量已抽至 ``src/tools/_bash_opt_schema.py``（本方法原为
        # 880 行纯数据函数）；每次调用返回全新 dict（调用方可安全修改）。
        return build_bash_opt_schema()

    @classmethod
    def display_params(cls, arguments: dict, max_len: int = 80) -> str:
        """ops 参数摘要（单 op 沿用原展示格式；多 op 以逗号连接各 op 名）。"""
        ops = arguments.get("ops")
        task_id = arguments.get("task_id") or ""  # 防御 None（模型传 null）
        if isinstance(ops, dict):
            ops = [ops]
        if not isinstance(ops, list):
            ops = []
        steps = [item for item in ops if isinstance(item, dict)]
        if len(steps) == 1:
            return cls._step_display(steps[0], task_id)
        names = ",".join(str(item.get("op") or "") for item in steps)
        display = f"{names} {task_id}" if task_id else names
        if not display:
            return ""
        return f"'{cls._sanitize_display(display)}'"

    @classmethod
    def _step_display(cls, step: dict, default_task_id: str = "") -> str:
        """单个 op 元素的显示文本（沿用原单 op 的展示格式）。"""
        op = str(step.get("op") or "")
        if op == "wait_all":
            # wait_all 批量操作所有后台任务，不使用 task_id（不展示它）
            return "'wait_all'"
        if op == "list_app":
            # list_app 枚举本机已安装 GUI 应用，不使用 task_id（不展示它）
            parts = []
            app_type = step.get("app_type")
            if app_type:
                parts.append(f"app_type={app_type}")
            filt = step.get("filter")
            if filt:
                parts.append(str(filt))
            if parts:
                return f"'list_app {cls._sanitize_display(' '.join(parts))}'"
            return "'list_app'"
        task_id = step.get("task_id") or default_task_id
        extra = ""
        if op == "stdin":
            extra = str(step.get("text", ""))
            encoding = step.get("encoding")
            if encoding:
                extra = (f"{extra} encoding={encoding}" if extra
                         else f"encoding={encoding}")
        elif op == "close_stdin":
            extra = "关闭 stdin"
        elif op == "keys":
            extra = str(step.get("key", ""))
        elif op == "screenshot":
            crop = step.get("crop")
            if crop:
                extra = f"crop={crop}"
            window = step.get("window")
            if window:
                extra = f"{extra} window={window}" if extra else f"window={window}"
            screen = step.get("screen")
            if screen:
                extra = f"{extra} screen={screen}" if extra else f"screen={screen}"
        elif op in _INPUT_OPS_LITERAL:
            extra = cls._input_display(op, step)
            window = step.get("window")
            if window:
                extra = f"{extra} window={window}" if extra else f"window={window}"
        display = f"{op} {task_id}"
        if extra:
            display += f" {cls._sanitize_display(extra)}"
        return f"'{display}'"

    @staticmethod
    def _input_display(op: str, arguments: dict) -> str:
        """窗口输入动作的显示摘要（按钮/次数/坐标/按键/文本）。"""
        if op == "type":
            return str(arguments.get("text", ""))
        if op == "key":
            return str(arguments.get("key", ""))
        if op == "release":
            return "全部"
        if op == "click":
            button = str(arguments.get("button") or "left")
            count = arguments.get("count")
            label = f"{button}"
            if count not in (None, 1, "1"):
                label += f"x{count}"
            return f"{label} {_format_position(arguments)}"
        if op == "hover":
            return _format_position(arguments)
        if op == "move":
            return _format_position(arguments)
        if op == "scroll":
            direction = str(arguments.get("direction") or "down")
            amount = arguments.get("amount") or 3
            return f"{direction}*{amount} {_format_position(arguments)}"
        if op == "drag":
            start = _format_position(arguments, "from_x", "from_y")
            end = _format_position(arguments, "to_x", "to_y")
            return f"{arguments.get('button') or 'left'} {start}->{end}"
        return ""

    def __init__(self, task_id: str = "", ops=None, timeout=None,
                 max_lines=None):
        super().__init__()
        # task_id 归一化（防御 None/缺失）：模型传 {"task_id": null} 时
        # from_args 把 None 传入（默认值不生效），后续 startswith 崩溃。
        self.task_id = task_id or ""
        # ops 原始入参（对象数组：每项 {"op": "...", ...该 op 自己的参数}）。
        # 执行期由 _parse_steps 解析校验，非法时返回可读错误。
        self.ops = ops
        # ── 任务级默认参数（ops 元素内同名键可覆盖） ──
        self._base_task_id = self.task_id
        # timeout 仅对 wait_all 生效：省略/None → 默认；<=0 → 无限等待。
        self._base_timeout_given = timeout is not None
        self._base_timeout = self._normalize_timeout(timeout)
        # read 的行数上限（默认 1000 行，与 bash 工具的 MAX_LINES 对齐）：
        # None = 默认；0 / 负数 = 不按行截断；非法值回退默认。
        self._base_max_lines = self._normalize_max_lines(max_lines)
        # ── 当前正在执行的 op 及其参数（每步 _apply_step 重置） ──
        self.op = ""
        self.timeout_given = self._base_timeout_given
        self.timeout = self._base_timeout
        self.max_lines = self._base_max_lines
        self._reset_op_params()

    # ── 参数归一化 ───────────────────────────────────────

    @classmethod
    def _normalize_timeout(cls, timeout):
        """归一化等待超时秒数：None/非法/NaN → 默认 300；<=0/Inf → None（无限）。

        使用 float 保留小数（如 0.5 秒短超时）。inf（+∞）归一化为无限等待
        （None）：asyncio.wait 对 inf 超时的 deadline 计算不可预期，显式映射
        为「无限」语义更安全。
        """
        if timeout is None:
            return cls._DEFAULT_WAIT_TIMEOUT
        try:
            value = float(timeout)
        except (TypeError, ValueError):
            return cls._DEFAULT_WAIT_TIMEOUT
        # NaN 防御：NaN <= 0 恒为 False，会以 NaN 传入 asyncio.wait
        # 导致行为未定义——按缺省超时处理
        if math.isnan(value):
            return cls._DEFAULT_WAIT_TIMEOUT
        return None if value <= 0 or math.isinf(value) else value

    def _reset_op_params(self) -> None:
        """把当前 op 的参数重置为缺省值（每步执行前由 _apply_step 重新设置）。"""
        self.text = None
        # newline 三态：None = 未指定（stdin 默认追加换行、type 默认原样）
        self.newline = None
        # stdin 文本编码（缺省 utf-8——与 bash 工具为子进程统一设置的 stdio
        # 编码一致，Python / Node / PowerShell 都按 UTF-8 读 stdin）。
        self.encoding = self._normalize_encoding(None)
        self.key = None
        self.crop = None
        # ── 窗口输入参数（move/click/drag/scroll/key/type） ──
        self.x = None
        self.y = None
        self.to_x = None
        self.to_y = None
        self.from_x = None
        self.from_y = None
        self.button = None
        self.count = None
        self.direction = None
        self.amount = None
        # ── 目标窗口选择（screenshot / 输入 op 通用）──
        self.window = None
        # ── 整屏 / 多显示器截取 ──
        self.screen = None
        # ── 已安装应用枚举过滤（list_app；省略 / 空 = 不过滤） ──
        self.filter = None
        self.app_type = None

    def _parse_steps(self) -> tuple[list[dict] | None, str | None]:
        """解析并校验 ``ops``：必须是非空数组，每项是含 op 字符串的对象。

        Returns:
            ``(steps, error)``：成功时 error 为 None；非法时 steps 为 None、
            error 为可读错误文本（如 ``(缺少 ops 参数：...)``）。
        """
        raw = self.ops
        if raw is None:
            return None, ("(缺少 ops 参数：需要 ops 数组，每项 "
                          "{\"op\":\"...\", ...}，如 [{\"op\":\"screenshot\"}])")
        if not isinstance(raw, list) or not raw:
            if isinstance(raw, list):
                return None, ("(ops 不能为空：至少提供 1 个 op 对象，如 "
                              "[{\"op\":\"screenshot\"}])")
            return None, (f"(ops 必须是数组：每项 {{\"op\":\"...\", ...}} 对象，"
                          f"如 [{{\"op\":\"screenshot\"}}]；当前: "
                          f"{type(raw).__name__})")
        steps: list[dict] = []
        for index, item in enumerate(raw, start=1):
            if not isinstance(item, dict):
                return None, (f"(ops 第 {index} 项必须是对象："
                              f"{{\"op\":\"...\", ...}}，当前: {item!r})")
            op_name = item.get("op")
            if not isinstance(op_name, str) or not op_name.strip():
                return None, (f"(ops 第 {index} 项缺少 op 字段（非空字符串），"
                              f"如 {{\"op\":\"screenshot\"}})")
            step = {key: value for key, value in item.items() if key != "op"}
            step["op"] = op_name.strip()
            steps.append(step)
        return steps, None

    def _apply_step(self, step: dict) -> None:
        """把 ops 元素应用为「当前 op 状态」（任务级键覆盖顶层默认）。"""
        self.op = str(step.get("op") or "")
        self._reset_op_params()
        # ── 任务级参数（元素内同名键优先；缺省继承顶层） ──
        step_task_id = step.get("task_id")
        self.task_id = (str(step_task_id) if step_task_id not in (None, "")
                        else self._base_task_id)
        if "timeout" in step:
            self.timeout_given = step.get("timeout") is not None
            self.timeout = self._normalize_timeout(step.get("timeout"))
        else:
            self.timeout_given = self._base_timeout_given
            self.timeout = self._base_timeout
        self.max_lines = (self._normalize_max_lines(step.get("max_lines"))
                          if "max_lines" in step else self._base_max_lines)
        # ── 该 op 自己的参数 ──
        self.text = step.get("text")
        newline = step.get("newline")
        self.newline = None if newline is None else bool(newline)
        self.encoding = self._normalize_encoding(step.get("encoding"))
        self.key = step.get("key")
        self.crop = step.get("crop")
        self.window = step.get("window")
        self.screen = step.get("screen")
        self.x = step.get("x")
        self.y = step.get("y")
        self.to_x = step.get("to_x")
        self.to_y = step.get("to_y")
        self.from_x = step.get("from_x")
        self.from_y = step.get("from_y")
        self.button = step.get("button")
        self.count = step.get("count")
        self.direction = step.get("direction")
        self.amount = step.get("amount")
        self.filter = step.get("filter")
        self.app_type = step.get("app_type")

    @classmethod
    def _normalize_encoding(cls, encoding) -> str:
        """归一化 stdin 文本编码名（缺省 / 空串 → 默认编码 ``utf-8``）。

        默认值见 :func:`default_stdin_encoding`：跟随 bash 工具为子进程
        统一设置的 stdio 编码（UTF-8）；需要 GBK 的原生控制台程序显式传
        ``encoding='gbk'``。

        不在构造期校验编码名是否合法：非法编码名在真正写入时由
        :meth:`_op_stdin` 返回可读错误（``encoding='utf8x'`` 这类笔误能直接
        看到提示，而不是被静默改成默认值）。
        """
        if encoding is None:
            return default_stdin_encoding()
        text = str(encoding).strip()
        return text or default_stdin_encoding()

    @classmethod
    def _normalize_max_lines(cls, max_lines) -> int:
        """归一化 ``max_lines``：None/非法 → 默认 1000 行；<=0 → 0（不限）。"""
        if max_lines is None:
            return cls._READ_MAX_LINES_DEFAULT
        if isinstance(max_lines, bool):
            return cls._READ_MAX_LINES_DEFAULT
        try:
            value = int(str(max_lines).strip())
        except (TypeError, ValueError):
            return cls._READ_MAX_LINES_DEFAULT
        return value

    # ── execute ──────────────────────────────────────────

    async def execute(self) -> str:
        """按 ops 顺序执行后台 bash / GUI 操作，返回 results JSON。

        统一异常兜底：任何未预期的内部错误都转为可读文本（并记日志），
        避免异常穿透到工具框架、导致整轮对话失败；返回形态与正常结果一致
        （``{"results": [...]}``）。
        """
        try:
            return await self._execute_inner()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 工具层统一兜底
            logger.exception("bash_opt 执行异常 op=%s task=%s", self.op, self.task_id)
            error = f"(bash_opt 内部错误（op={self.op}）: {exc})"
            return self._serialize_results(
                [self._error_item(self.op, error)], task_id=self._base_task_id)

    async def _execute_inner(self) -> str:
        """解析 ops 并顺序执行，组装 ``{"results": [...]}`` 结果。

        ★ 每个元素是 ``{"op": "...", ...该 op 自己的参数}``，按数组顺序执行；
        某项失败（返回 ``_ToolError`` 或抛异常）即停止后续项。
        ★ 无论 1 项还是多项，结果都包在 ``results`` 列表里（含单个 op）；
        每项含 ``op`` / ``ok``，失败项带 ``error``，纯文本成功结果放
        ``text``，JSON 结果平铺原字段。
        ★ 多模态图片块（screenshot / GUI 输入后的自动截图）按执行顺序合并
        进同一个 ``result_blocks``（首个 text 块为整个 results 文本）。
        """
        # 每次执行前重置多模态结果（同一 Func 实例可能被多次调用，避免旧
        # 图片块残留被执行链路误包装为本次结果——与 read_image 同一约定）。
        self.result_blocks = None
        steps, error = self._parse_steps()
        if error is not None:
            return self._serialize_results(
                [], error=error, task_id=self._base_task_id)
        results: list[dict] = []
        image_blocks: list[dict] = []
        for step in steps:
            self._apply_step(step)
            self.result_blocks = None
            text, ok = await self._execute_single_op()
            results.append(self._result_item(self.op, text, ok))
            if self.result_blocks:
                image_blocks.extend(
                    block for block in self.result_blocks
                    if isinstance(block, dict) and block.get("type") != "text"
                )
            if not ok:
                # 出错即停：后续 op 不再执行（结果里保留已执行项与失败项）
                break
        text = self._serialize_results(results, task_id=self._base_task_id)
        if image_blocks:
            self.result_blocks = [{"type": "text", "text": text}, *image_blocks]
        return text

    @staticmethod
    def _serialize_results(results: list[dict], *,
                           task_id: str = "", error: str | None = None) -> str:
        """把逐项结果序列化为 ``{"task_id"?, "results": [...], "error"?}``。"""
        payload: dict = {}
        if task_id:
            payload["task_id"] = task_id
        payload["results"] = results
        if error is not None:
            payload["error"] = str(error)
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _error_item(op: str, error: str) -> dict:
        """失败项（``ok=False`` + ``error`` 文本）。"""
        return {"op": op, "ok": False, "error": str(error)}

    @classmethod
    def _result_item(cls, op: str, text: str, ok: bool) -> dict:
        """单个 op 的结果项：成功 JSON 结果平铺字段，纯文本放 ``text``。"""
        if not ok:
            return cls._error_item(op, text)
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict):
            item = dict(data)
            item["op"] = op
            item["ok"] = True
            return item
        return {"op": op, "ok": True, "text": str(text)}

    @staticmethod
    def _err(message: str) -> tuple[str, bool]:
        """校验 / 分派阶段的错误出口（返回 ``(_ToolError, False)``）。"""
        return _ToolError(message), False

    async def _execute_single_op(self) -> tuple[str, bool]:
        """执行当前 op（校验 + 分派），返回 ``(结果文本, 是否成功)``。

        ★ 并非所有 op 都依赖后台任务：release 与具体进程 / 窗口无关；
        wait_all 批量操作所有后台 bash 任务（不使用 task_id）；screenshot 在
        screen=… 时截整屏 / 多显示器。这些 op 允许省略 task_id（或传一个已
        结束的 task_id），不再被任务生命周期绑死；其余 op 仍要求有效的
        ``bg-xxx`` 记录，并给出与「任务不存在 / 已结束」相符的提示。
        """
        # list_app 枚举本机已安装 GUI 应用：与后台任务 / Agent 上下文无关
        # （不查任务表、不接管任务生命周期），在任务前置校验之前直接分派。
        if self.op == "list_app":
            text = await self._op_list_app()
            return text, not isinstance(text, _ToolError)
        agent = getattr(self, 'agent', None)
        if agent is None:
            return self._err("(后台任务操作需要关联 Agent 上下文，当前未关联)")
        background_tasks = getattr(agent, "_background_tasks", None)
        if background_tasks is None:
            # 无需任务的 op（release / wait_all / screen 截图）不依赖该表；
            # 其余 op 仍要求已关联 Agent 的后台任务上下文。
            if not self._can_run_without_task():
                return self._err("(后台任务操作需要关联 Agent 上下文，当前未关联)")
            background_tasks = {}

        supported_ops = ("read", "wait_all", "kill", "stdin", "close_stdin",
                         "keys", "screenshot", "list_app", *_INPUT_OPS_LITERAL)
        if self.op not in supported_ops:
            return self._err(f"(未知操作: {self.op}。支持: {'/'.join(supported_ops)})")

        taskless = self._can_run_without_task()

        # ★ task_id 前缀校验（与 subagent_opt 对称，双保险）：bash 后台任务
        #   id 恒为 "bg-xxx"，且注册在 bash 专用表 _background_tasks——subagent
        #   后台任务（sa-xxx）注册在独立的 _subagent_tasks 表，本工具查不到也
        #   不该操作；误传时直接提示走 subagent_opt。
        #   无需任务的 op 不受此前缀约束（它们本就与任务无关）。
        if self.task_id and not self.task_id.startswith("bg-") and not taskless:
            return self._err(
                f"(错误：task_id 必须是 bash 后台启动（timeout=-1）返回的 "
                f"'bg-xxx' 格式 ID，当前: {self.task_id}。"
                f"subagent 后台任务请用 subagent_opt 操作)")

        rec = (background_tasks.get(self.task_id)
               if self.task_id and self.task_id.startswith("bg-") else None)
        if rec is None and not taskless:
            if not self.task_id:
                return self._err(
                    f"(错误：op={self.op} 需要 task_id（bash timeout=-1 "
                    f"返回的 'bg-xxx' 格式 ID）。subagent 后台任务请用 "
                    f"subagent_opt 操作。无需任务的 op 只有 wait_all、"
                    f"release、list_app 与 screen=… 的 screenshot)")
            reason = self._finished_reason(agent, self.task_id)
            if reason:
                return self._err(
                    f"(后台任务 {self.task_id} 已结束：{reason}。"
                    f"该任务已从后台任务表移除，无法再读取输出；"
                    f"需要新的后台任务请用 bash timeout=-1 启动)")
            return self._err(
                f"(后台任务不存在: {self.task_id}。"
                f"请先用 bash timeout=-1 启动后台任务获取 task_id)")

        # ★ 只有**接管型** op 才标记 managed_by_tool（见 _MANAGED_OPS 说明）：
        #   该任务的结果由大模型通过本工具主动获取（wait_all 拿到全部输出 /
        #   kill 终止 / stdin / keys 交互），后续 _process_background_tasks 不再
        #   把结果作为用户消息自动插入，也不自动等待其完成（避免交互任务阻塞
        #   对话轮次）。只读观察型 op（read / screenshot）**不标记**，
        #   否则模型「read 看一眼进度」就会让任务完成结果再也回灌不到对话
        #   （被 _collect_done_background_messages 静默清理而模型毫不知情）。
        if rec is not None and self.op in self._MANAGED_OPS:
            rec["managed_by_tool"] = True

        if self.op == "read":
            text = await self._op_read(rec)
        elif self.op == "wait_all":
            # wait_all 是批量操作：不使用 task_id（传了也忽略），按所有后台
            # bash 任务汇总；在 _op_wait_all 内部把全部任务标为 managed_by_tool
            text = await self._op_wait_all(agent, background_tasks)
        elif self.op == "kill":
            text = await self._op_kill(agent, rec)
        elif self.op == "stdin":
            text = await self._op_stdin(rec)
        elif self.op == "close_stdin":
            text = await self._op_close_stdin(rec)
        elif self.op == "keys":
            text = await self._op_keys(rec)
        elif self.op == "screenshot":
            text = await self._op_screenshot(rec)
        elif self.op in _INPUT_OPS_LITERAL:
            text = await self._op_input(rec)
        else:
            return self._err(f"(未知操作: {self.op}。支持: {'/'.join(supported_ops)})")
        return text, not isinstance(text, _ToolError)

    def _can_run_without_task(self) -> bool:
        """当前 op 是否可在没有后台任务记录时执行。

        与具体进程 / 窗口无关的 op（release / wait_all）不依赖 task_id；
        screenshot 只有走整屏形态时才与任务无关。其余 op（read / kill /
        stdin / keys / 窗口输入）都需要任务记录里的进程句柄或窗口。
        """
        if self.op in self._TASKLESS_OPS:
            return True
        if self.op == "screenshot":
            return self._screen_requested()
        return False

    # ── 已结束后台任务的记忆（精确提示用） ───────────────

    @classmethod
    def _remember_finished(cls, agent, task_id: str, reason: str) -> None:
        """记下「任务已结束」及其原因（供后续同 task_id 操作给出精确提示）。

        记录挂在 agent 上一个轻量 FIFO 字典上（最多 :data:`_FINISHED_MEMORY`
        条），不改变 agent 的既有接口；写失败时静默忽略（仅影响提示友好度）。
        """
        if agent is None or not task_id:
            return
        try:
            memory = getattr(agent, cls._FINISHED_ATTR, None)
            if not isinstance(memory, dict):
                memory = {}
                setattr(agent, cls._FINISHED_ATTR, memory)
            memory[task_id] = str(reason)
            while len(memory) > cls._FINISHED_MEMORY:
                memory.pop(next(iter(memory)))
        except Exception:  # noqa: BLE001 - 记忆失败不影响主流程
            logger.debug("记录已结束后台任务失败（task=%s）", task_id, exc_info=True)

    @classmethod
    def _finished_reason(cls, agent, task_id: str) -> str | None:
        """查询 task_id 是否在「已结束」记忆中，返回原因（未记录时 None）。"""
        memory = getattr(agent, cls._FINISHED_ATTR, None)
        if not isinstance(memory, dict):
            return None
        reason = memory.get(task_id)
        return str(reason) if reason else None

    # ── op=read ──────────────────────────────────────────

    @staticmethod
    def _read_buffer_text(rec: dict) -> str:
        """读取 read_buffer 的当前内容（**不清空**缓冲）。

        缓冲是**块队列**（``collections.deque[str]``，见
        ``bash.READ_BUFFER_LEN_KEY``）：后台任务每行输出只 append 一块，
        读取时一次性 join，避免「每行拼接字符串」在满缓冲时反复复制整个
        200KB。兼容旧记录里的字符串 / list 形态。
        """
        chunks = rec.get("read_buffer")
        if isinstance(chunks, str):
            return chunks
        if chunks:
            return "".join(chunks)  # list / deque[str]
        return ""

    @staticmethod
    def _limit_tail_lines(output: str, max_lines: int) -> tuple[str, int, int]:
        """按行数上限保留尾部最新内容，返回 ``(输出, 总行数, 丢弃行数)``。

        ``max_lines`` 为 0 表示不按行截断（只统计总行数）。
        """
        lines = output.splitlines(keepends=True)
        total_lines = len(lines)
        dropped_lines = 0
        if max_lines and total_lines > max_lines:
            dropped_lines = total_lines - max_lines
            output = "".join(lines[-max_lines:])
        return output, total_lines, dropped_lines

    @classmethod
    def _take_read_buffer(cls, rec: dict) -> tuple[str, int]:
        """取走并清空 read_buffer，返回 ``(文本, 因上限丢弃的字符数)``。"""
        output = cls._read_buffer_text(rec)
        rec["read_buffer"] = deque()
        rec[READ_BUFFER_LEN_KEY] = 0
        dropped = int(rec.pop(READ_BUFFER_DROPPED_KEY, 0) or 0)
        return output, dropped

    async def _op_read(self, rec: dict) -> str:
        """读取后台任务当前已产生的全部输出并清空缓冲，立即返回。

        read 为增量读取：任务运行期间的每一行输出累积到 read_buffer，
        本次读走全部内容并清空；任务继续运行，后续 read 只返回新输出，
        所有后台任务的最终结果由 op=wait_all 获取。

        返回 JSON（task_id/status/output/total_lines/returned_lines/max_lines）：
          - status: 任务当前状态（running / completed）
          - output: 本次读取到的累积输出（读取后已清空缓冲）
          - 默认最多返回最后 :data:`_READ_MAX_LINES_DEFAULT` 行（``max_lines``
            可调整，``0`` 表示不按行截断）；超出行数时附 ``truncated`` /
            ``dropped_lines``，只保留**尾部最新**行。
          - 输出超过 :data:`_READ_OUTPUT_MAX_CHARS` 时同样只返回尾部最新内容
            并附 ``dropped_chars``；缓冲因内存上限裁剪过时附
            ``buffer_overflow_chars``（提示更早的输出已被丢弃）。

        ★ 本 op 属只读观察，**不接管任务生命周期**（不标记 managed_by_tool）：
        任务完成后其结果仍会由对话轮次正常回灌，不会因为「看了一眼进度」
        而丢失。
        """
        lock = rec.get("io_lock")
        if lock is not None:
            async with lock:
                output, buffer_dropped = self._take_read_buffer(rec)
        else:
            output, buffer_dropped = self._take_read_buffer(rec)
        done = bool(rec.get("done"))
        status = rec.get("status") or ("completed" if done else "running")
        # ★ 行数截断（默认 1000 行，保留尾部最新行）：read 是增量读取，
        #   长时任务一次积压几万行时会整段灌进模型上下文；这里与 bash 工具的
        #   MAX_LINES 对齐，max_lines=0 关闭该限制（只受字符上限约束）。
        #   ★ 只切一次 splitlines(keepends=True)：行数与尾部内容一次拿到，
        #   不再先 splitlines() 统计行数、再 splitlines(True) 取尾部（两遍）。
        max_lines = self.max_lines if self.max_lines > 0 else 0
        output, total_lines, dropped_lines = self._limit_tail_lines(
            output, max_lines)
        payload = {
            "task_id": self.task_id,
            "status": status,
            "output": output,
            "total_lines": total_lines,
            "returned_lines": total_lines - dropped_lines,
            "max_lines": max_lines,
        }
        if dropped_lines:
            payload["truncated"] = True
            payload["dropped_lines"] = dropped_lines
        if len(output) > self._READ_OUTPUT_MAX_CHARS:
            dropped = len(output) - self._READ_OUTPUT_MAX_CHARS
            payload["output"] = output[-self._READ_OUTPUT_MAX_CHARS:]
            payload["truncated"] = True
            payload["dropped_chars"] = dropped
        if buffer_dropped:
            payload["buffer_overflow_chars"] = buffer_dropped
        if payload.get("truncated") or buffer_dropped:
            payload["hint"] = (
                "输出过大，仅返回尾部最新内容；更早的内容已被丢弃"
                f"（默认最多返回最后 {self._READ_MAX_LINES_DEFAULT} 行，"
                "可用 max_lines 调整、max_lines=0 不按行截断；"
                "op=wait_all 返回所有任务结果，但 stdout/stderr 同样按 bash 工具的"
                " 1000 行上限截断；需要完整输出请让命令把输出重定向到文件后"
                "再按需读取）"
            )
        return json.dumps(payload, ensure_ascii=False)

    # ── op=wait_all ──────────────────────────────────────

    @classmethod
    def _completed_result_fields(cls, rec: dict) -> tuple[str, str, "int | None"]:
        """读取已完成任务的 ``(stdout, stderr, returncode)``。

        命令输出按 bash 三元 JSON 结构展开：优先读取任务记录中
        _complete_background_task 写入的独立字段，缺失时回退解析 result
        原文（与对话轮次自动收集同一口径）。
        """
        if "stdout" in rec or "returncode" in rec:
            return rec.get("stdout", ""), rec.get("stderr", ""), rec.get("returncode")
        return _parse_bash_fields(rec.get("result", ""))

    @classmethod
    def _completed_duration_ms(cls, rec: dict) -> "int | None":
        """读取已完成任务的命令运行时长（毫秒）。

        优先读取任务记录 ``duration_ms``（_complete_background_task 写入），
        缺失 / 非法时回退解析 result 原文（与 stdout/stderr/returncode 同一
        口径）；旧格式结果没有该字段 → None。
        """
        value = rec.get("duration_ms")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value == value and value not in (float("inf"), float("-inf")):
                return max(0, int(round(value)))
        return _parse_bash_duration_ms(rec.get("result", ""))

    def _running_task_output(self, rec: dict) -> str:
        """运行中任务已产生但尚未被 op=read 消费的实时输出（只读、不消费缓冲）。

        按与 op=read 相同的上限（``max_lines`` 行 / 字符上限）保留尾部最新
        内容，避免 wait_all 一次把全部任务的大量输出灌进模型上下文。
        """
        output = self._read_buffer_text(rec)
        max_lines = self.max_lines if self.max_lines > 0 else 0
        output, _total, _dropped = self._limit_tail_lines(output, max_lines)
        if len(output) > self._READ_OUTPUT_MAX_CHARS:
            output = output[-self._READ_OUTPUT_MAX_CHARS:]
        return output

    async def _op_wait_all(self, agent, background_tasks: dict) -> str:
        """等待任一后台 bash 任务完成，返回**所有**后台 bash 任务的状态与结果。

        无需 task_id（传了也忽略）：等待**任意一个**后台 bash 任务完成即
        返回所有后台 bash 任务——有任务完成就立即返回（模型可先处理已完成
        的，再继续 op=wait_all 等其余），不是等全部任务完成。

        返回 JSON：{"count": N, "completed": M, "running": K,
        "timed_out": bool, "tasks": [{task_id, status, stdout, stderr,
        returncode, duration_ms}, ...]}：
          - 已完成任务（``done``，与已删除的 op=wait 同一完成判据）：stdout/
            stderr/returncode 为最终结果、duration_ms 为命令运行时长
            （毫秒），返回后从后台任务表**移除**（避免对话
            轮次重复插入用户消息），并记入「已结束任务」记忆（后续同 task_id
            操作给出精确提示）；
          - 运行中任务：status=running，stdout 为已产生但尚未被 op=read 消费的
            实时输出（只读、不消费缓冲），stderr 为空、returncode 与
            duration_ms 为 None；记录保留在表中、任务继续运行；
          - 进入时已有完成任务 → 不等待，立即返回所有；没有完成任务 →
            等到任意一个完成，或等到 timeout（默认 300 秒 / 0 表示无限）；
          - 等待超时（仍无任务完成）：timed_out=true，所有任务继续运行，可
            再次 op=wait_all / op=read / op=kill。

        ★ 所有任务标记 managed_by_tool：结果由本工具主动获取，对话轮次
        不再自动等待 / 回灌这些任务（与 subagent_opt op=wait_all 同一语义）。
        ★ 使用 asyncio.wait(..., return_when=FIRST_COMPLETED) 而非 wait_for：
        只观察不干预——超时 / 返回都不会取消后台任务（任务继续运行）。
        """
        records = list(background_tasks.items())
        if not records:
            return json.dumps({
                "count": 0, "completed": 0, "running": 0, "timed_out": False,
                "tasks": [],
            }, ensure_ascii=False)

        # 所有任务标记为工具管理（wait_all 语义与 subagent_opt wait_all 一致：
        # 结果由本工具主动获取，对话轮次不再自动等待 / 回灌其结果）。
        for _task_id, rec in records:
            rec["managed_by_tool"] = True

        def _completed(rec: dict) -> bool:
            # 完成判据与已删除的 op=wait 同一口径：任务记录 done=True（由
            # _complete_background_task 写入）。这里不用 _task_windows_alive：
            # 其「按可执行名 + 启动时间窗」兜底会把并发的同名后台任务进程
            # 误算到本任务上，导致已完成任务仍显示 running。
            return bool(rec.get("done"))

        has_completed = any(_completed(rec) for _tid, rec in records)
        # 待等待的任务：未完成且持 asyncio 任务句柄（不筛 task.done()——完成
        # 回调可能尚未写入 rec，交给 asyncio.wait 立即返回后再汇总）。
        pending_tasks = [
            rec.get("task") for _tid, rec in records
            if not rec.get("done") and rec.get("task") is not None
        ]
        timed_out = False
        if pending_tasks and not has_completed:
            try:
                if self.timeout:
                    done, _pending = await asyncio.wait(
                        set(pending_tasks), timeout=self.timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    timed_out = not done
                else:
                    await asyncio.wait(
                        set(pending_tasks),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
            except asyncio.CancelledError:
                return _ToolError("(等待后台任务被取消)")
            except Exception as e:
                logger.debug("后台任务 wait_all 异常: %s", e)
            # 让出一轮事件循环：_promote_to_background 的完成回调（call_soon）
            # 在此把 done / stdout / stderr / returncode 写入任务记录，汇总时
            # 才能读到刚完成任务的最终结果。
            await asyncio.sleep(0)

        # 汇总每个任务的最新状态（等待期间完成回调可能已更新 rec）
        tasks_payload: list[dict] = []
        completed_ids: list[str] = []
        for task_id, snapshot in records:
            rec = background_tasks.get(task_id, snapshot)
            if _completed(rec):
                stdout, stderr, returncode = self._completed_result_fields(rec)
                duration_ms = self._completed_duration_ms(rec)
                status = rec.get("status") or "completed"
                completed_ids.append(task_id)
            else:
                status = "running"
                stdout = self._running_task_output(rec)
                stderr = ""
                returncode = None
                duration_ms = None
            tasks_payload.append({
                "task_id": task_id,
                "status": status,
                "stdout": stdout,
                "stderr": stderr,
                "returncode": returncode,
                "duration_ms": duration_ms,
            })

        # 已完成任务：结果已由本工具返回，移除记录（避免对话轮次重复插入）
        for task_id in completed_ids:
            if hasattr(agent, "_remove_background_task"):
                agent._remove_background_task(task_id)
            else:
                background_tasks.pop(task_id, None)
            self._remember_finished(agent, task_id, "输出已被 op=wait_all 取走")

        running = len(tasks_payload) - len(completed_ids)
        payload = {
            "count": len(tasks_payload),
            "completed": len(completed_ids),
            "running": running,
            "timed_out": bool(timed_out),
            "tasks": tasks_payload,
        }
        if timed_out:
            payload["hint"] = (
                "等待超时：仍无任务完成，所有任务继续运行；"
                "可再次 op=wait_all 继续等，或用 op=read 查看实时输出、op=kill 终止"
            )
        elif completed_ids and running:
            payload["hint"] = (
                "已完成任务的结果已返回并从后台任务表移除；运行中任务仍在运行——"
                "可再次 op=wait_all 继续等（任一完成即返回所有），"
                "或用 op=read 查看实时输出、op=kill 终止"
            )
        return json.dumps(payload, ensure_ascii=False)

    # ── op=kill ──────────────────────────────────────────

    async def _op_kill(self, agent, rec: dict) -> str:
        """杀死后台任务的所有进程树并取消后台任务，从 tasklist 移除。

        ★ 杀死后**校验**：进程树杀（进程组 + 全部递归后代）在线程中执行，
        内部轮询确认进程是否真正退出（僵尸视为已终止），仍有存活则自动
        补杀（最多 3 轮尝试）。返回信息报告校验结论；确有残留（权限不足 /
        不可中断状态）时列出残留 PID，可再次 op=kill 重试补杀。
        """
        pid = rec.get("pid")
        process = rec.get("process")
        task = rec.get("task")

        # 1. 杀死进程树（进程组 + 递归后代；杀后校验、未死补杀）
        result = None
        target_pid = pid
        if target_pid is None and process is not None:
            target_pid = getattr(process, "pid", None)
        if target_pid is not None:
            try:
                # 同步重试 / 校验会短暂阻塞，移出事件循环线程执行。
                # create_time（Windows FILETIME）用于 pid 复用防护：任务早已
                # 结束、PID 被系统复用时拒绝杀，避免误杀无关进程树；
                # job_handle 用于 TerminateJobObject，覆盖 PPID 链断裂后
                # Toolhelp32 收集不到的孤儿后代。
                result = await asyncio.to_thread(
                    kill_process_tree, target_pid,
                    create_time=rec.get("pid_create_time"),
                    job_handle=rec.get("job_handle"),
                    extra_pids=rec.get("descendant_pids"),
                    extra_create_times=rec.get("descendant_create_times"),
                    winpid=rec.get("winpid"),
                    extra_win_pids=rec.get("descendant_win_pids"),
                    extra_win_create_times=rec.get("descendant_win_create_times"),
                    win_hint=rec.get("win_hint"),
                    win_hints=rec.get("win_hints"),
                    win_start_time=rec.get("win_start_time"),
                )
            except Exception as e:
                logger.debug("kill 进程树异常: %s", e)
        if result is None and process is not None:
            try:
                process.kill()
            except ProcessLookupError:
                pass  # 进程已退出
            except Exception as e:
                logger.debug("process.kill 异常: %s", e)

        # 2. 取消 asyncio 后台任务（若仍在运行）
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait({task}, timeout=2.0)
            except Exception:
                logger.debug("忽略异常（best-effort 路径）", exc_info=True)  # 任务取消过程异常忽略

        # 3. 校验仍有残留时保留任务记录，便于再次 op=kill 补杀
        residual = False
        if result is not None:
            residual = bool(
                getattr(result, "remaining_pids", ())
                or getattr(result, "remaining_win_pids", ())
                or getattr(result, "job_remaining", 0)
            )
        if residual:
            rec["managed_by_tool"] = True
            rec["status"] = "kill_failed"
            writer = rec.get("stdin_writer")
            if writer is not None:
                try:
                    writer.close()
                except Exception:  # pragma: no cover - 依赖底层句柄
                    logger.debug("kill 残留时关闭 stdin 写端失败", exc_info=True)
            rec["stdin_writer"] = None
            rec["master_fd"] = None
            return self._kill_report(result)

        # 4. 移除任务记录并更新 TUI 计数
        if hasattr(agent, "_remove_background_task"):
            agent._remove_background_task(self.task_id)
        else:
            agent._background_tasks.pop(self.task_id, None)
        self._remember_finished(agent, self.task_id, "已被 op=kill 终止")
        return self._kill_report(result)

    def _kill_report(self, result) -> str:
        """组装 op=kill 的结果说明（含杀后校验结论与残留进程）。

        Args:
            result: ``kill_process_tree`` 返回的 ``KillResult``（缺省 None——
                无进程句柄、或旧实现 / 测试替身未返回校验结果时）。
        """
        if result is None:
            return f"(已杀死后台任务 {self.task_id} 及其所有进程树)"
        remaining = tuple(getattr(result, "remaining_pids", ()) or ())
        remaining_win = tuple(getattr(result, "remaining_win_pids", ()) or ())
        attempts = int(getattr(result, "attempts", 0) or 0)
        if getattr(result, "pid_reused", False):
            return _ToolError(
                f"(未杀死后台任务 {self.task_id}：记录的 PID "
                f"{getattr(result, 'pid', 0)} 已被系统复用"
                f"（创建时间不匹配），为避免误杀无关进程已跳过进程树杀)")
        if not getattr(result, "verified", False):
            return (f"(已杀死后台任务 {self.task_id} 及其所有进程树"
                    f"（{attempts} 轮尝试，未做杀后校验）)")
        job_remaining = int(getattr(result, "job_remaining", 0) or 0)
        if not remaining and not remaining_win and not job_remaining:
            return (f"(已杀死后台任务 {self.task_id} 及其所有进程树"
                    f"（{attempts} 轮尝试后校验：无残留进程）)")
        parts: list[str] = []
        if remaining:
            parts.append(f"以下进程仍存活: {', '.join(str(p) for p in remaining)}")
        if remaining_win:
            parts.append(
                f"以下 Windows 进程仍存活: {', '.join(str(p) for p in remaining_win)}")
        if job_remaining:
            parts.append(f"Job 内仍有 {job_remaining} 个进程未退出")
        return _ToolError(
            f"(已尝试杀死后台任务 {self.task_id} 的进程树（{attempts} 轮），"
            f"但校验时{'；'.join(parts)} —— 可能权限不足或处于"
            f"不可中断状态，可稍后重试 op=kill 补杀)")

    # ── op=stdin ─────────────────────────────────────────

    async def _op_stdin(self, rec: dict) -> str:
        """向后台任务 stdin 发送文本输入（按 :attr:`encoding` 编码）。

        默认编码 ``utf-8``：bash 工具的包装脚本把每个后台任务的子进程 stdio
        统一为 UTF-8（Console Input/OutputEncoding 与 ``PYTHONIOENCODING`` /
        ``PYTHONUTF8``），Python / Node / PowerShell 都按 UTF-8 读 stdin——
        按系统 ANSI 代码页（中文 Windows = GBK）写入会直接被判非法字节
        （实测 Python 3.11 抛 ``UnicodeDecodeError``）。需要 GBK 的旧式原生
        控制台程序显式传 ``encoding='gbk'``。
        ``newline`` 未指定或为 true 时按同一编码追加换行。

        ★ PTY 任务的「回车」是 **CR**
        （``\\r``）而不是 ``\\n``：终端里 ``\\n`` 只是下移一行、不会提交输入
        行（实测 ConPTY / POSIX PTY 均如此，交互式程序会一直等下去）。bash
        任务统一在 PTY 中运行，因此换行自动用 ``\\r``，与真实键盘回车一致。
        """
        if self.text is None:
            return _ToolError("(stdin 操作需要 text 参数指定要发送的文本)")
        text = self.text if isinstance(self.text, str) else str(self.text)
        try:
            data = text.encode(self.encoding)
            # newline 未指定（None）或 true → 追加换行（保持「输入一行」语义）；
            # 显式 false 时原样发送。换行按同一编码编码（UTF-16 等宽编码不会
            # 退化成单字节 \n）；PTY 任务的「回车」是 CR（\r）。
            if self.newline is not False:
                newline = "\r" if rec.get("mode") == "pty" else "\n"
                data += newline.encode(self.encoding)
        except LookupError:
            return _ToolError(
                f"(未知编码: {self.encoding}。请使用 Python 编码名，"
                f"如 utf-8 / gbk / cp936 / gb18030)")
        except UnicodeEncodeError as exc:
            return _ToolError(
                f"(文本无法按编码 {self.encoding} 编码: {exc.reason}；"
                f"可改用 encoding='utf-8')")
        ok, err = await self._write_to_task(rec, data)
        if not ok:
            return _ToolError(err)
        # ★ 登记输入回显（仅 Windows ConPTY）：ConPTY 无法关闭终端驱动的
        #   回显，读取端（bash._read_loop）按行尾匹配丢弃一次。POSIX 分支
        #   已在 openpty 后关闭 ECHO，剩下的都是程序真实输出——再登记会
        #   误删真实输出（实测 cat 的 "hello" 被当成回显丢弃）。
        if rec.get("mode") == "pty" and os.name == "nt":
            _remember_echo_lines(rec.get("echo_filter"), text)
        return (f"(已向后台任务 {self.task_id} 发送 stdin 输入"
                f"（编码 {self.encoding}）: "
                f"{self._sanitize_display(text)})")

    # ── op=close_stdin ───────────────────────────────────

    async def _op_close_stdin(self, rec: dict) -> str:
        """关闭后台任务的 stdin（发送 EOF）。

        依赖 stdin EOF 才会输出 / 退出的命令（``sort`` / ``findstr`` /
        ``cat`` / ``more`` / cmd 的 ``set /p`` 等）用 pipe 模式关闭写端后
        子进程读到 EOF 即可正常走完并输出，不必 kill 丢掉结果。

        - ``mode='pipe'``：关闭 stdin 写端（StreamWriter.close），并等
          ``wait_closed`` 完成（有超时，避免对端不响应时挂住）；
        - ``mode='pty'``：PTY **没有真正的 EOF 语义**，只能写入 EOT
          （``0x04``，Windows ConPTY 为 ``0x1a``）模拟 Ctrl+D / Ctrl+Z 按键。
          程序不一定会因此退出（实测 ``python -i -q`` 收到 EOT 后仍在运行），
          返回文本会如实说明；依赖 EOF 的命令请用 ``op=kill`` 结束任务
          （PTY master 关闭会同时断开输出读取，
          因此这里不能直接关闭 PTY）。**PTY 的 stdin 通道不会因此关闭**：
          EOT 只是一次按键，之后仍可继续 ``op=stdin`` / ``op=keys``。
        """
        mode = rec.get("mode")
        if mode is None:
            return _ToolError(
                f"(后台任务 {self.task_id} 尚未就绪（进程句柄未建立），"
                f"请稍后重试)")
        if mode == "pty":
            if rec.get("eot_sent"):
                return (f"(已向后台任务 {self.task_id} 的 PTY 发送过 EOT；"
                        f"PTY 没有真正的 EOF，通道仍可用——可继续 op=stdin / "
                        f"op=keys 写入，或再次发送 EOT)")
        elif rec.get("stdin_closed"):
            return f"(后台任务 {self.task_id} 的 stdin 已关闭，无需重复操作)"
        lock = rec.get("io_lock")
        if lock is not None:
            async with lock:
                return await self._close_stdin_unlocked(rec, mode)
        return await self._close_stdin_unlocked(rec, mode)

    async def _close_stdin_unlocked(self, rec: dict, mode: str) -> str:
        """在 io_lock 保护下关闭 stdin（pipe 关写端 / pty 写 EOT）。"""
        if mode == "pty":
            master_fd = rec.get("master_fd")
            if master_fd is None:
                return _ToolError(f"(后台任务 {self.task_id} 无 PTY 句柄，进程可能已结束)")
            # Windows ConPTY 的 EOF 是 Ctrl+Z（\x1a）；POSIX PTY 是 Ctrl+D（\x04）
            eof_byte = b"\x1a" if os.name == "nt" else b"\x04"
            try:
                await asyncio.wait_for(
                    _write_pty_bytes(master_fd, eof_byte),
                    timeout=self._STDIN_CLOSE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                return _ToolError(
                    f"(向后台任务 {self.task_id} 的 PTY 写入 EOT 超时"
                    f"（{self._STDIN_CLOSE_TIMEOUT} 秒），进程可能已无响应；"
                    f"可用 op=kill 终止)")
            except OSError as exc:
                return _ToolError(f"(向后台任务 {self.task_id} 的 PTY 写入 EOT 失败: {exc})")
            # ★ 不置 stdin_closed（2026-10-20 修复）：PTY 没有真正的 EOF，
            #   写入 EOT 只是一次按键模拟（ICANON 下还只在行首生效，行内有
            #   内容时只是刷新输入缓冲）。把它当成「stdin 已关闭」会永久
            #   锁死交互通道——写一次 Ctrl+D 之后 op=stdin / op=keys 全部
            #   被拒，与实际语义不符。这里只记录「已发送过 EOT」用于提示。
            rec["eot_sent"] = True
            return (f"(已向后台任务 {self.task_id} 的 PTY 写入 EOT"
                    f"（ConPTY 为 Ctrl+Z、POSIX 为 Ctrl+D）；注意 PTY 没有真正的"
                    f" EOF：这只是模拟按键，程序不一定会退出（实测 python REPL "
                    f"收到 EOT 后仍在运行）。依赖 stdin EOF 才输出 / 退出的命令"
                    f"请用 op=kill 结束该"
                    f"任务。stdin 通道仍可用——需要继续交互可直接"
                    f" op=stdin / op=keys 继续写入)")

        if mode != "pipe":
            return _ToolError(f"(后台任务 {self.task_id} 写入模式异常: {mode})")

        stdin = rec.get("stdin_writer")
        if stdin is None:
            return _ToolError(f"(后台任务 {self.task_id} 无 stdin 管道（可能已关闭或进程已结束）)")
        try:
            stdin.close()
            wait_closed = getattr(stdin, "wait_closed", None)
            if wait_closed is not None:
                await asyncio.wait_for(
                    wait_closed(), timeout=self._STDIN_CLOSE_TIMEOUT)
        except asyncio.TimeoutError:
            # 写端已 close，只是底层关闭握手没在时限内完成；保留句柄便于排查，
            # 但明确告知结果，避免模型反复重试。
            rec["stdin_closed"] = True
            rec["stdin_writer"] = None
            return (f"(已关闭后台任务 {self.task_id} 的 stdin 写端，但等待关闭"
                    f"完成超时（{self._STDIN_CLOSE_TIMEOUT} 秒）；子进程通常已"
                    f"读到 EOF，可用 op=wait_all 确认状态)")
        except (OSError, RuntimeError, ValueError) as exc:
            return _ToolError(f"(关闭后台任务 {self.task_id} 的 stdin 失败: {exc})")
        rec["stdin_closed"] = True
        rec["stdin_writer"] = None
        return (f"(已关闭后台任务 {self.task_id} 的 stdin（写端已关闭，子进程将"
                f"读到 EOF）；依赖输入结束才输出 / 退出的命令现在可以正常完成，"
                f"用 op=wait_all 取最终结果)")

    # ── op=keys ──────────────────────────────────────────

    async def _op_keys(self, rec: dict) -> str:
        """向后台任务发送键盘消息（按被操作程序形态自动路由）。

        路由规则：

          - 目标进程（含其子进程）有可接收键盘输入的 **GUI 窗口** → 按键
            作为**窗口级键盘消息**注入该窗口（与 op=key 同一套合成事件，
            见 :meth:`_send_keys_to_window`）；
          - 没有 GUI 窗口 → 回退写入**终端**（PTY master / stdin 管道，
            ANSI/VT100 序列，见 :meth:`_send_keys_to_terminal`）；
          - 两者都不可用（无 GUI 窗口且无终端写入句柄）→ 返回错误说明。

        这样同一个 ``op=keys`` 既能操作 GUI 程序（游戏 / GUI 应用），
        也能操作纯命令行程序（编译 / 交互式 shell），无需模型先判断形态。
        """
        if self.key is None:
            return _ToolError("(keys 操作需要 key 参数指定按键，如 key='up' / key='ctrl_c')")
        key_text = str(self.key)
        pid = rec.get("pid")
        window_pid = (pid if isinstance(pid, int) and not isinstance(pid, bool)
                      and pid > 0 else None)
        window_failure: str | None = None
        if window_pid is not None and await self._probe_window_async(window_pid):
            winput = _window_input_api()
            try:
                return await self._send_keys_to_window(window_pid, key_text)
            except (winput.NoWindowError, winput.InputError) as exc:
                # 探测到窗口但注入失败（窗口已关闭 / 无法置前等）：尝试终端回退
                window_failure = str(exc)
        ok, message = await self._send_keys_to_terminal(rec, key_text)
        if ok:
            return message
        if window_failure is not None:
            return _ToolError(
                f"(按键发送失败：目标 GUI 窗口注入失败（{window_failure}）；"
                f"终端备选通道也不可用（{self._plain(message)}）")
        if message.startswith("(按键解析失败"):
            # 键名在终端不可用（错误提示已含「改用 op=key」），且无 GUI 窗口
            return _ToolError(f"{message}（目标进程也没有可接收键盘输入的 GUI 窗口）")
        return _ToolError(
            f"(按键发送失败：目标进程既没有可接收键盘输入的 GUI 窗口，"
            f"也没有可写入的终端句柄 —— {self._plain(message)}。"
            f"若为 GUI 程序请等窗口出现后用 op=key 注入（可用 op=screenshot "
            f"确认窗口状态）；纯命令行进程请确认已启动（可用 op=wait_all 查看状态）)")

    async def _probe_window_async(self, pid: int) -> bool:
        """探测目标进程是否有可接收键盘输入的 GUI 窗口（不阻塞事件循环）。

        ``probe_window`` 内部要枚举窗口 / 调系统 API（阻塞调用），因此放到
        线程池执行并加超时——与截图 / 输入注入的调用方式保持一致。超时或
        探测异常时按「没有 GUI 窗口」处理，交由终端通道兜底。
        """
        try:
            found = await asyncio.wait_for(
                asyncio.to_thread(_window_input_api().probe_window, pid),
                timeout=self._INPUT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.debug("窗口探测超时（pid=%s），按无 GUI 窗口处理", pid)
            return False
        except Exception:  # noqa: BLE001 - 探测失败不应中断按键发送
            logger.debug("窗口探测失败（pid=%s）", pid, exc_info=True)
            return False
        return found is not None

    async def _send_keys_to_window(self, pid: int, key_text: str) -> str:
        """把按键作为窗口级键盘消息注入目标 GUI 窗口。

        与 ``op=key`` 走同一条输入注入通道（Windows SendInput/PostMessage、
        X11 xdotool、macOS Quartz），键名规则亦共用；窗口创建有延迟时按
        :meth:`_send_input_with_retry` 的节奏重试。

        Args:
            pid: 目标进程 PID。
            key_text: 按键文本（与 ``op=key`` 同一套键名规则）。

        Raises:
            ActionError: 键名非法。
            InputNoWindowError: 注入时窗口已消失。
            InputError: 平台不支持或注入失败。
        """
        action = _window_input_api().build_action("key", {"key": key_text})
        result = await self._send_input_with_retry(pid, action)
        payload = {
            "task_id": self.task_id,
            "op": "keys",
            "channel": "gui",
            "hint": ("检测到目标进程有 GUI 窗口，按键已作为窗口级键盘消息注入该窗口；"
                     "可用 op=screenshot 直接截图返回图片核对界面变化"
                     "（纯 GUI 按键可直接用 op=key）"),
        }
        payload.update(result.to_dict())
        return json.dumps(payload, ensure_ascii=False)

    async def _send_keys_to_terminal(self, rec: dict,
                                     key_text: str) -> tuple[bool, str]:
        """回退通道：按键转 ANSI/VT100 序列写入终端（PTY master / stdin）。

        Args:
            rec: 后台任务记录。
            key_text: 按键文本（与 ``op=key`` 同一套键名规则）。

        Returns:
            ``(成功, 消息)``——成功时为提示文本，失败时为错误文本（解析失败
            或通道不可用）。
        """
        winput = _window_input_api()
        keys_api = _terminal_keys_api()
        try:
            sequence = keys_api.parse_terminal_key(key_text)
        except winput.ActionError as exc:
            return False, (
                f"(按键解析失败: {exc}。终端按键支持: "
                f"{', '.join(keys_api.SUPPORTED_TERMINAL_KEYS)}、"
                f"ctrl_a..ctrl_z、"
                f"alt+<字符>、shift+tab、单个字符；亦接受 esc/del/pageup/"
                f"return/ins/pgdn 等别名)"
            )
        payload = sequence.encode("utf-8")
        ok, err = await self._write_to_task(rec, payload)
        if not ok:
            return False, err
        note = self._terminal_key_note(rec, payload)
        return True, (f"(已向后台任务 {self.task_id} 发送终端按键: "
                      f"{key_text}{note})")

    @staticmethod
    def _terminal_key_note(rec: dict, payload: bytes) -> str:
        """按键写入「非终端」stdin（管道 / 重定向）时的提醒。

        控制字符与 ANSI 序列要靠终端（PTY）解释才会变成信号（``ctrl+c`` 的
        SIGINT）或按键事件；目标是管道时它们只是普通字节，程序既不中断也不
        会当快捷键处理。此时必须如实提示，避免「看起来发送成功、实际无效果」。
        """
        if not any(byte < 0x20 or byte == 0x7F for byte in payload):
            return ""
        mode = rec.get("mode")
        if mode == "pipe":
            return ("；注意：目标进程的 stdin 不是终端（PTY）而是管道 / 重定向，"
                    "控制字符不会被解释为信号或快捷键（例如 ctrl+c 不会中断进程，"
                    "需要结束任务请用 op=kill）")
        if mode == "pty":
            if os.name == "nt":
                return ("；提示：Windows ConPTY 下控制字符能否变成 Ctrl+C 事件"
                        "取决于目标程序（实测可中断 Python 等进程，但部分程序不"
                        "响应）——若进程没有反应，请用 op=kill 终止任务")
            # POSIX PTY：子进程已建立控制终端（setsid + TIOCSCTTY），正常情况下
            # ctrl+c 会变成 SIGINT；程序可能自行忽略 / 接管该信号，仍给出兜底提示。
            return ("；提示：若目标进程没有响应（例如自行忽略 SIGINT），"
                    "可用 op=kill 终止")
        return ""

    @staticmethod
    def _plain(message: str) -> str:
        """去掉错误文本最外层括号（嵌入更长的说明时避免括号嵌套）。"""
        text = str(message).strip()
        if text.startswith("(") and text.endswith(")"):
            return text[1:-1]
        return text

    # ── op=list_app ──────────────────────────────────────

    async def _op_list_app(self) -> str:
        """枚举当前系统已安装的 GUI 应用（显示名 + 可执行文件绝对路径 + 类别）。

        与后台任务无关：无需 task_id、不查任务表、不接管任何任务生命周期。
        平台后端（Windows 开始菜单快捷方式 / 打包应用 / 注册表 App Paths；
        macOS ``.app``；Linux ``.desktop``）在有阻塞系统调用（COM / PowerShell /
        文件扫描）的线程里执行，并受 :data:`_APP_LIST_TIMEOUT` 保护。

        返回 JSON：``{"op": "list_app", "count": N, "apps": [{name, command,
        args?, category, source?}], "filter"?, "app_type"?, "hint"}``。
        ``command`` 为绝对路径（当前平台本地路径形态），含空格时启动需加引号；
        ``app_type`` 按类别过滤（英文类别名 browser / editor / terminal /
        file_manager / media / image / office / communication / development /
        game / other，加 all；多个类别逗号分隔，非法值返回可读错误并列出可用
        类别）；``filter`` 按名称 / 命令子串过滤（忽略大小写）。
        """
        try:
            listing = _app_listing_api()
        except Exception as exc:  # noqa: BLE001 - 工具层转可读错误
            logger.debug("加载 _app_listing 失败", exc_info=True)
            return _ToolError(f"(list_app 不可用: 加载应用枚举模块失败: {exc})")
        query = "" if self.filter is None else str(self.filter).strip()
        app_type = "" if self.app_type is None else str(self.app_type).strip()
        try:
            apps = await asyncio.wait_for(
                asyncio.to_thread(
                    listing.list_installed_apps, query, app_type),
                timeout=self._APP_LIST_TIMEOUT,
            )
        except asyncio.TimeoutError:
            # 线程中的系统调用无法被取消，超时只保证本轮工具调用不被挂住
            return _ToolError(
                f"(list_app 超时（超过 {self._APP_LIST_TIMEOUT:g} 秒）："
                f"枚举系统已安装应用无响应)")
        except listing.AppListingError as exc:
            return _ToolError(f"(list_app 失败: {exc})")
        except Exception as exc:  # noqa: BLE001 - 工具层转可读错误
            logger.debug("list_app 枚举异常", exc_info=True)
            return _ToolError(f"(list_app 失败: {exc})")
        items = [app.to_dict() for app in apps]
        payload: dict = {"op": "list_app", "count": len(items), "apps": items}
        hint = ("command 为可执行文件绝对路径（含空格时启动请加引号）；"
                "启动用 bash(command=..., timeout=-1) 取得 task_id，"
                "再用 screenshot / 输入 op 操作窗口")
        if app_type:
            payload["app_type"] = app_type
        if query:
            payload["filter"] = query
        if not items and app_type:
            hint = (f"没有 app_type={app_type!r} 的已安装应用；"
                    f"可用类别: {listing.category_names()}")
            if query:
                hint = (f"没有同时满足 app_type={app_type!r} 与 "
                        f"filter={query!r} 的已安装应用；"
                        f"可用类别: {listing.category_names()}")
        elif not items and query:
            hint = (f"没有名称或命令包含「{query}」的已安装应用；"
                    f"去掉 filter 可查看全部")
        elif not items:
            hint = "未枚举到任何 GUI 应用（当前平台没有可用的应用目录 / 枚举来源）"
        payload["hint"] = hint
        return json.dumps(payload, ensure_ascii=False)

    # ── op=screenshot ────────────────────────────────────

    # ── 已结束任务的统一提示（screenshot / 输入 op） ──────────

    @staticmethod
    def _task_windows_alive(rec: dict) -> bool:
        """任务记录登记的原生 Windows 进程是否仍存活（委托公共判据）。

        判据真源在 ``_bash_support.task_windows_alive``——「后台任务是否
        仍算运行中」的计数（``BaseAgent._count_running_bash_tasks``）与本
        工具的「任务已结束」判定必须同一口径（同一 GUI 进程存活的判断）。
        保留本静态方法作为调用面 / 测试 patch 点。
        """
        from ._bash_support import task_windows_alive

        return task_windows_alive(rec)

    @classmethod
    def _ended_task_note(cls, rec: dict) -> str | None:
        """任务已结束时返回状态描述，否则返回 ``None``。

        screenshot / 输入 op 只对**运行中的进程**有意义：任务
        结束后进程（及其窗口）已不存在，继续按 PID 枚举窗口只会得到
        「没有可截图的可见窗口」，把「任务已结束」误报成「窗口不可见」，
        模型据此反复 restore / 重试。这里统一给出可读状态。

        ★ App Execution Alias / detached GUI：根进程退出但真实 GUI 进程
        仍存活（登记表可查），此时不算「任务已结束」。
        """
        if not rec.get("done"):
            return None
        if cls._task_windows_alive(rec):
            return None
        status = str(rec.get("status") or "completed")
        returncode = rec.get("returncode")
        rc = "" if returncode is None else f"，returncode={returncode}"
        return f"已结束（{status}{rc}），进程已退出，窗口不再存在"

    def _ended_task_reply(self, rec: dict, action: str) -> str | None:
        """任务已结束时生成统一错误回复（未结束返回 ``None``）。"""
        note = self._ended_task_note(rec)
        if note is None:
            return None
        return _ToolError(
            f"(后台任务 {self.task_id} {note}，无法{action}；"
            f"可用 op=wait_all 查看最终输出，需要{action}请用 bash "
            f"timeout=-1 重新启动程序并保持运行)")

    @staticmethod
    def _image_capability_error(agent) -> str | None:
        """当前模型不支持图像输入时返回可读错误（支持时返回 None）。

        与 ``read_image`` 使用同一判据（模型档案「多模态读图」开关）：
        截图结果以图片块返回给模型，模型未声明图像输入时发出去会失败，
        因此截图前先给出明确提示，而不是产出一个模型看不到的图片块。
        """
        from ..config.model_profiles import model_supports_multimodal
        model = ""
        if agent is not None:
            model = getattr(agent, "model", None) or ""
        if not model:
            try:
                from ..config import MODEL
                model = MODEL or ""
            except Exception:
                logger.debug("读取 MODEL 配置失败（视为非多模态）", exc_info=True)
                model = ""
        if model_supports_multimodal(model):
            return None
        shown = model if model else "<unknown>"
        return _ToolError(
            f"(当前模型 {shown!r} 未声明图像输入，无法返回截图图片；"
            f"请在 /models 开启「多模态读图」或切换到支持图像输入的模型)")

    @staticmethod
    def _store_capture_image(data: bytes) -> dict:
        """把截图 PNG 字节按 read_image 预算存入附件库（返回 store_png_image 结果）。"""
        from .read_image import store_png_image
        return store_png_image(data, name="bash_opt-screenshot.png")

    @staticmethod
    def _image_blocks(text: str, ref: dict) -> list[dict]:
        """构造多模态工具结果 blocks：文本 JSON + 附件图片块（同 read_image）。"""
        from ..core.attachments import attachment_image_block
        return [
            {"type": "text", "text": text},
            attachment_image_block(ref),
        ]

    @staticmethod
    def _apply_stored_size(shot: dict, stored: dict) -> str | None:
        """把降采样后的展示尺寸 / 原始尺寸写入截图元信息，返回坐标倍数提示。

        Returns:
            发生降采样时的提示文本；未降采样时返回 None。
        """
        original = stored.get("original_dimensions")
        if not original:
            return None
        ow, oh = int(original[0]), int(original[1])
        out_w, out_h = int(stored["width"]), int(stored["height"])
        shot["width"], shot["height"] = out_w, out_h
        shot["original_dimensions"] = {"width": ow, "height": oh}
        ratio_x = ow / float(out_w) if out_w else 1.0
        ratio_y = oh / float(out_h) if out_h else 1.0
        if f"{ratio_x:.2f}" == f"{ratio_y:.2f}":
            advice = f"把截图坐标乘 {ratio_x:.2f}"
        else:
            advice = f"把截图坐标 x 乘 {ratio_x:.2f}、y 乘 {ratio_y:.2f}"
        return (f"截图已按模型图像预算降采样：{ow}x{oh} → {out_w}x{out_h}；"
                f"换算为原始像素需{advice}")

    async def _op_screenshot(self, rec: dict) -> str:
        """把后台任务进程树（含其启动的 GUI 子进程）的窗口截图，作为图片返回。

        适用于后台命令运行图形程序的场景（游戏 / GUI 应用 / 渲染预览）：
        按 task_id 的进程 PID 定位窗口并抓取像素。截图**不保存文件**：PNG
        字节存入内容寻址附件库，结果同时包含文本元信息（JSON）与图片块
        （与 read_image 相同的返回形态，模型直接可见画面）。crop 非空时
        只截取指定像素区域（「指定大小」能力），省略时输出整窗原始像素。
        """
        # ★ 整屏截图不依赖任务窗口（任务结束后仍可截桌面），窗口截图才需要
        #   进程存活；先给出「任务已结束」而不是让窗口枚举报「没有可见窗口」。
        if not self._screen_requested():
            ended = self._ended_task_reply(rec, "截图")
            if ended:
                return ended if isinstance(ended, _ToolError) else _ToolError(ended)
        capability_error = self._image_capability_error(
            getattr(self, "agent", None))
        if capability_error:
            return (capability_error if isinstance(capability_error, _ToolError)
                    else _ToolError(capability_error))
        shot = _screenshot_api()
        try:
            crop = self._resolve_crop()
        except shot.CropError as exc:
            return _ToolError(f"(截图裁剪参数非法: {exc})")
        try:
            info = await self._screenshot_target(
                rec, crop=crop, window=self.window, screen=self.screen)
        except shot.MonitorError as exc:
            return _ToolError(f"(截图失败: {exc})")
        except (shot.SelectorError, shot.ScreenshotError,
                shot.CropError, ValueError) as exc:
            scope = f"（window 选择器 {self.window!r}）" if self.window else ""
            return _ToolError(f"(截图失败{scope}: {exc})")
        try:
            stored = self._store_capture_image(info["data"])
        except Exception as exc:  # noqa: BLE001 - 工具层转可读错误
            logger.debug("截图附件存储失败", exc_info=True)
            return _ToolError(f"(截图失败: 图片附件存储失败: {exc})")
        result = info["result"]
        region = info["region"]
        payload: dict = {"task_id": self.task_id, "op": "screenshot"}
        for key in ("screen", "monitor", "monitor_index", "monitors_total"):
            if info.get(key) is not None:
                payload[key] = info[key]
        payload.update(result.to_dict())
        notes = ["截图已作为图片随本结果返回（不保存文件）"]
        if self._screen_requested() and self.window:
            notes.append("整屏 / 多显示器截取与 window 无关，已忽略该参数")
        if region is not None:
            payload["crop"] = region.to_dict()
            notes.append("已按 crop 裁剪")
        if self.window:
            payload["window"] = str(self.window)
        downscale_note = self._apply_stored_size(payload, stored)
        if downscale_note:
            notes.append(downscale_note)
        notes.append(
            f"截图像素左上角对应屏幕坐标 ({result.window_x},{result.window_y})"
            f"（screen = 原点 + 截图像素；输入 op 的坐标即以本产物左上角为原点）"
        )
        if result.window_rect:
            rect = result.window_rect
            box_label = "显示器区域" if self._screen_requested() else "窗口外框"
            notes.append(
                f"{box_label} {rect['width']}x{rect['height']}"
                f"@({rect['x']},{rect['y']})（截图原始像素 {result.width}x{result.height} "
                f"与它的差值来自窗口装饰 / DWM 黑边 / crop，二者不必相等）"
            )
            offset_x = result.window_x - rect["x"]
            offset_y = result.window_y - rect["y"]
            if result.width != rect["width"] or result.height != rect["height"]:
                # ★ 坐标换算（真实用例：最大化窗口 2582x1390@(-11,-11) 截图
                #   只有 2560x1368，原点 (0,0)）：截图像素原点 = 屏幕
                #   (window_x, window_y)，与窗口外框左上角相差 (offset_x,
                #   offset_y)。模型若直接拿 window_rect 的坐标 + 像素偏移，
                #   会整体偏掉这几十像素；这里把换算公式写清楚。
                notes.append(
                    f"截图原点相对{box_label}左上角偏移 ({offset_x},{offset_y})"
                    f"（DWM 不可见边框 / 窗口超出屏幕被裁剪 / crop）；"
                    f"窗口内坐标 = 截图像素 + ({offset_x},{offset_y})，"
                    f"输入 op 仍以截图像素左上角为原点"
                )
            if not self._screen_requested() and (
                    rect["x"] < 0 or rect["y"] < 0
                    or result.width < rect["width"]
                    or result.height < rect["height"]):
                notes.append("窗口部分超出屏幕时，截图只包含屏幕内可见部分")
        if info.get("monitors_total", 0) > 1 and self._screen_requested():
            notes.append(
                f"当前共 {info['monitors_total']} 个显示器（本次为第 "
                f"{info.get('monitor_index')} 个）；screen=true/'all' 截取整个"
                f"虚拟桌面，screen=序号 只截单个显示器"
            )
        payload["hint"] = "，".join(notes)
        text = json.dumps(payload, ensure_ascii=False)
        self.result_blocks = self._image_blocks(text, stored["ref"])
        return text

    def _resolve_crop(self) -> "CropRegion | None":
        """解析 crop 参数为裁剪区域（省略 / 空白 → None，输出整窗）。

        Raises:
            CropError: 参数格式非法（非 4 个整数 / 数值非法）。
        """
        raw = self.crop
        if raw is None or not str(raw).strip():
            return None
        return _screenshot_api().CropRegion.parse(str(raw))

    async def _capture_with_retry(self, pid: int,
                                  crop: "CropRegion | None" = None,
                                  *, window: str | None = None):
        """截图（GUI 程序窗口创建有延迟时轮询重试），返回内存 PNG 字节。

        仅在「目标暂无可见窗口」时重试（NoWindowError）；其它错误（含
        裁剪参数越界、窗口选择器无匹配）立即返回。每轮截图在线程中执行
        （GDI 调用阻塞），并受 _SCREENSHOT_TIMEOUT 保护。截图字节通过
        ``capture_process_window_bytes`` 返回（临时文件用完即删，不落盘）。

        Args:
            pid: 目标进程 PID。
            crop: 可选裁剪区域。
            window: 可选窗口选择器（缺省 = 主窗口）。

        Returns:
            ``(CaptureResult, png_bytes)``（成功后）。

        Raises:
            ScreenshotError: 所有重试均失败，截图命令超时/异常，或裁剪越界。
            SelectorError: 窗口选择器无匹配窗口。
        """
        kwargs: dict = {}
        if crop is not None:
            kwargs["crop"] = crop
        if window:
            kwargs["window"] = window
        shot = _screenshot_api()
        deadline = time.monotonic() + self._SCREENSHOT_WAIT_SECONDS
        while True:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(
                        lambda: shot.capture_process_window_bytes(pid, **kwargs)),
                    timeout=self._SCREENSHOT_TIMEOUT,
                )
            except shot.NoWindowError as exc:
                if time.monotonic() >= deadline:
                    raise
                logger.debug("截图重试（暂无窗口）: %s", exc)
                await asyncio.sleep(self._SCREENSHOT_RETRY_INTERVAL)
            except asyncio.TimeoutError:
                raise shot.ScreenshotError(
                    f"截图超时（超过 {self._SCREENSHOT_TIMEOUT:g} 秒）："
                    f"窗口无响应或截图命令卡死"
                ) from None

    @staticmethod
    def _screen_spec_requested(raw) -> bool:
        """``screen`` 取值是否表示「整屏 / 多显示器」截取。

        ``true`` / ``'all'`` / ``'virtual'`` / ``0`` / ``'primary'`` / 序号都
        表示启用；``None`` / ``false`` / ``off`` / 空串表示关闭（窗口截图）。
        """
        if raw is None:
            return False
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        return text not in ("", "false", "no", "off")

    def _screen_requested(self) -> bool:
        """本工具实例是否要求整屏 / 多显示器截图。"""
        return self._screen_spec_requested(self.screen)

    async def _resolve_monitor(self, spec=None):
        """按 ``spec``（缺省取实例 ``screen``）挑出显示器，返回
        ``(Monitor, 序号, 总数)``。

        ``screen`` 的布尔真值（``True``）与文本真值（``'true'`` / ``'yes'`` /
        ``'on'``，大小写与空白不敏感）都表示整个虚拟桌面——上游常把 JSON
        布尔转成字符串，工具层必须与 ``op=screenshot`` 的文档语义一致。

        Raises:
            MonitorError: 平台枚举不到显示器或选择越界。
        """
        shot = _screenshot_api()
        try:
            monitors = await asyncio.wait_for(
                asyncio.to_thread(shot.list_monitors), timeout=self._INPUT_TIMEOUT)
        except asyncio.TimeoutError:
            raise shot.MonitorError(
                f"枚举显示器超时（超过 {self._INPUT_TIMEOUT:g} 秒）：系统无响应"
            ) from None
        value = self.screen if spec is None else spec
        monitor = shot.resolve_monitor(
            monitors, value if not isinstance(value, bool) else None)
        index = 0
        for position, item in enumerate(monitors, start=1):
            if item == monitor:
                index = position
                break
        return monitor, index, len(monitors)

    async def _capture_screen_with_retry(self, monitor, crop):
        """整屏 / 多显示器截图（在线程中执行并受超时保护），返回内存 PNG 字节。"""
        kwargs: dict = {}
        if crop is not None:
            kwargs["crop"] = crop
        shot = _screenshot_api()
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    lambda: shot.capture_screen_bytes(monitor, **kwargs)),
                timeout=self._SCREENSHOT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            raise shot.ScreenshotError(
                f"全屏截图超时（超过 {self._SCREENSHOT_TIMEOUT:g} 秒）"
            ) from None

    async def _screenshot_target(self, rec: dict, *, crop, window, screen):
        """执行一次截图（窗口 / 整屏），返回结果、像素字节与元信息。

        Returns:
            ``{result, data, region, screen?, monitor?, ...}``——``data`` 是
            PNG 字节（不落盘文件）。

        Raises:
            ScreenshotError / SelectorError / CropError: 截图失败。
        """
        if self._screen_spec_requested(screen):
            monitor, index, total = await self._resolve_monitor(screen)
            result, data = await self._capture_screen_with_retry(monitor, crop)
            return {
                "result": result, "data": data, "region": crop,
                "screen": screen, "monitor": monitor.to_dict(),
                "monitor_index": index, "monitors_total": total,
            }
        pid = rec.get("pid")
        if pid is None:
            raise _screenshot_api().ScreenshotError(
                f"后台任务 {self.task_id} 尚无进程句柄（命令未就绪或已退出），"
                f"无法截图；需要整屏截图可传 screen=true"
            )
        result, data = await self._capture_with_retry(
            pid, crop, window=window)
        return {"result": result, "data": data, "region": crop}

    # ── op=窗口输入（move/click/drag/scroll/key/type） ────

    async def _op_input(self, rec: dict) -> str:
        """向后台任务的目标 GUI 窗口注入鼠标 / 键盘 / 文本输入。

        坐标以窗口截图左上角为原点（与 op=screenshot 产物一致），便于
        「先截图看清界面，再按像素点操作」。``window`` 可把输入投向指定窗口
        （右键菜单、下拉浮层、对话框等独立顶层窗口）。除 ``release`` 外，
        输入注入完成后会**自动截取同一目标窗口并随结果返回图片**（与
        read_image 相同的图片块，不保存文件）；截图失败只写 ``screenshot_error``
        字段，不回滚 / 不掩盖已完成的输入。

        结果返回 JSON（task_id/op 与动作细节如按钮、坐标、屏幕坐标、按键序列、
        投递方式；以及 screenshot / screenshot_error），成功截图时另有图片块。
        """
        pid = rec.get("pid") if rec else None
        if pid is None and self.op != "release":
            if rec is None:
                return _ToolError(
                    f"(错误：op={self.op} 需要 task_id（后台任务的进程句柄）；"
                    f"只有 release 可以在没有任务时执行（全局释放按下的键 / "
                    f"鼠标按钮）)")
            return _ToolError(
                f"(后台任务 {self.task_id} 尚无进程句柄（命令未就绪或已退出），"
                f"无法注入输入。可用 op=wait_all 查看任务状态)")
        winput = _window_input_api()
        try:
            action = self._build_input_action()
        except (winput.ActionError, ValueError) as exc:
            return _ToolError(f"(输入参数非法: {exc})")
        try:
            result = await self._send_input_with_retry(pid, action)
        except (winput.NoWindowError, winput.InputError) as exc:
            message = str(exc)
            if "客户区" in message:
                return _ToolError(
                    f"(输入失败: {message}。该窗口没有可换算的客户区，无法投递"
                    f"窗口消息鼠标坐标；可先让目标窗口取得前台（点击其窗口区域）"
                    f"后用合成输入重试)")
            return _ToolError(f"(输入失败: {message})")
        # ★ GUI 输入 op 的自动截图：输入注入成功**之后**截目标窗口（同一
        #   window 选择器），图片随结果返回（不保存文件）。release 只释放
        #   全局按键 / 按钮，不产生截图。
        shot_requested = self.op != "release"
        hint = ("输入已注入；已自动截图并把图片随本结果返回，可直接查看"
                if shot_requested else
                "输入已注入；release 不产生截图，需要查看界面请用 op=screenshot")
        payload = {
            "task_id": self.task_id,
            "op": self.op,
            "hint": (hint + "（坐标原点为窗口截图左上角，与 op=screenshot "
                     "一致；window 选择器可用 'main' / '#N' / 'popup' / "
                     "'title:子串' / 'handle:0x…'）"),
        }
        if self.window:
            payload["window"] = str(self.window)
        payload.update(result.to_dict())
        shot_ref = None
        if shot_requested:
            shot_fields, shot_ref = await self._capture_after_input(rec)
            payload.update(shot_fields)
        text = json.dumps(payload, ensure_ascii=False)
        if shot_ref is not None:
            self.result_blocks = self._image_blocks(text, shot_ref)
        return text

    async def _capture_after_input(self, rec: dict) -> tuple[dict, dict | None]:
        """GUI 输入完成后自动截图，返回 ``(并入输入结果 JSON 的字段, 附件引用)``。

        成功时字段为 ``{"screenshot": {...}}``（字段与 op=screenshot 的结果
        一致：width/height/window_* 等，crop 生效时附 crop）并返回附件引用
        （调用方据此设置 ``result_blocks`` 图片块）；失败时字段为
        ``{"screenshot_error": "..."}``、引用为 None——输入已经生效，截图
        失败不得让整个操作看起来没做，模型可据提示改用 op=screenshot 重截。

        固定截**目标窗口**（与输入时的 ``window`` 选择器一致）；整屏 /
        多显示器形态仍只由 op=screenshot 的 ``screen`` 参数触发，输入 op
        不接受它，避免「点一下却截了整块桌面」的意外产物。
        """
        if not rec or rec.get("pid") is None:
            return {"screenshot_error": (
                "该操作没有可截图的窗口（release 可在无 task_id 时执行），"
                "未自动截图；需要截图请用 op=screenshot 指定 task_id 或 "
                "screen=true")}, None
        capability_error = self._image_capability_error(
            getattr(self, "agent", None))
        if capability_error:
            return {"screenshot_error": capability_error}, None
        shot_api = _screenshot_api()
        try:
            crop = self._resolve_crop()
        except shot_api.CropError as exc:
            return {"screenshot_error": f"截图裁剪参数非法: {exc}"}, None
        try:
            info = await self._screenshot_target(
                rec, crop=crop, window=self.window, screen=None)
        except (shot_api.MonitorError, shot_api.SelectorError,
                shot_api.ScreenshotError, shot_api.CropError, ValueError) as exc:
            scope = f"（window 选择器 {self.window!r}）" if self.window else ""
            return {"screenshot_error": f"截图失败{scope}: {exc}"}, None
        try:
            stored = self._store_capture_image(info["data"])
        except Exception as exc:  # noqa: BLE001 - 工具层转可读错误
            logger.debug("输入后截图附件存储失败", exc_info=True)
            return {"screenshot_error": f"截图已生成但图片附件存储失败: {exc}"}, None
        result = info["result"]
        shot: dict = result.to_dict()
        if info["region"] is not None:
            shot["crop"] = info["region"].to_dict()
        downscale_note = self._apply_stored_size(shot, stored)
        hint = (
            "输入已生效并已自动截图（图片随本结果返回，可直接查看）；"
            f"截图像素左上角对应屏幕坐标 ({result.window_x},{result.window_y})，"
            "输入 op 的坐标即以本产物左上角为原点"
        )
        if downscale_note:
            hint += f"；{downscale_note}"
        shot["hint"] = hint
        return {"screenshot": shot}, stored["ref"]

    def _build_input_action(self):
        """把工具参数打包为输入动作（type 的 newline 语义在此落地）。"""
        text = self.text
        if self.op == "type" and self.newline:
            text = (text or "") + "\n"
        params = {
            "x": self.x, "y": self.y,
            "to_x": self.to_x, "to_y": self.to_y,
            "from_x": self.from_x, "from_y": self.from_y,
            "button": self.button, "count": self.count,
            "key": self.key, "text": text,
            "direction": self.direction, "amount": self.amount,
            "window": self.window,
        }
        return _window_input_api().build_action(self.op, params)

    async def _send_input_with_retry(self, pid: int, action):
        """注入输入（GUI 程序窗口创建有延迟时轮询重试）。

        仅在「暂无窗口」时重试（InputNoWindowError）；参数类错误立即抛出。
        每轮注入在线程中执行（系统输入合成 / 外部命令调用阻塞），并受
        _INPUT_TIMEOUT 保护。

        Raises:
            ActionError / InputError: 参数非法、平台不支持、注入失败或超时。
        """
        winput = _window_input_api()
        deadline = time.monotonic() + self._INPUT_WAIT_SECONDS
        while True:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(winput.send_window_input, pid, action),
                    timeout=self._INPUT_TIMEOUT,
                )
            except winput.NoWindowError as exc:
                if time.monotonic() >= deadline:
                    raise
                logger.debug("输入注入重试（暂无窗口）: %s", exc)
                await asyncio.sleep(self._INPUT_RETRY_INTERVAL)
            except asyncio.TimeoutError:
                raise winput.InputError(
                    f"输入注入超时（超过 {self._INPUT_TIMEOUT:g} 秒）：注入调用无响应"
                ) from None

    # ── 写入辅助 ─────────────────────────────────────────

    async def _write_to_task(self, rec: dict, data: bytes) -> tuple[bool, str]:
        """向后台任务写入字节（PTY master 或 PIPE stdin），返回 (成功, 错误消息)。"""
        mode = rec.get("mode")
        if mode is None:
            return (False,
                    f"(后台任务 {self.task_id} 尚未就绪（进程句柄未建立），"
                    f"请稍后重试)")
        if rec.get("stdin_closed"):
            return (False,
                    f"(后台任务 {self.task_id} 的 stdin 已被 op=close_stdin 关闭，"
                    f"无法再写入；需要继续交互请重新启动任务)")
        lock = rec.get("io_lock")
        if lock is not None:
            async with lock:
                return await self._write_unlocked(rec, data, mode)
        return await self._write_unlocked(rec, data, mode)

    async def _write_unlocked(self, rec: dict, data: bytes, mode: str) -> tuple[bool, str]:
        """在 io_lock 保护下实际写入字节。"""
        try:
            if mode == "pty":
                master_fd = rec.get("master_fd")
                if master_fd is None:
                    return (False,
                            f"(后台任务 {self.task_id} 无 PTY 句柄，进程可能已结束)")
                # 平台差异由 _write_pty_bytes 处理：POSIX 非阻塞重试，
                # Windows ConPTY 在线程里写（阻塞管道不能阻塞事件循环）。
                await _write_pty_bytes(master_fd, data)
            elif mode == "pipe":
                stdin = rec.get("stdin_writer")
                if stdin is None:
                    return (False,
                            f"(后台任务 {self.task_id} 无 stdin 管道，进程可能已结束)")
                stdin.write(data)
                try:
                    await stdin.drain()
                except (ConnectionResetError, BrokenPipeError):
                    return (False,
                            f"(后台任务 {self.task_id} 的 stdin 管道已关闭，进程可能已结束)")
            else:
                return (False, f"(后台任务 {self.task_id} 写入模式异常: {mode})")
        except (OSError, ValueError, RuntimeError) as e:
            return (False, f"(写入后台任务 {self.task_id} 失败: {e})")
        return (True, "")
