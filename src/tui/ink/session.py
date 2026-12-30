"""InkSession — Ink 渲染会话：PriorityQueue + render 线程 + 生命周期。

移植 TuiEngine 的队列/优先级/批处理/崩溃恢复逻辑，替换其渲染
管线的渲染目标为：RenderCmd → AppModel 状态变更 → 组件树 → Frame →
InkRenderer 非全屏输出。

关键不变式（与 TuiEngine 一致）：
  - 命令优先级（_CRITICAL_CMDS / _STREAM_CMDS / ...）+ seq 保插入序
  - 关键命令（PhaseDone/ToolSummary/工具计数/主阶段/品牌屏）push 阻塞语义
  - 命令逐帧全量处理（每帧排空队列，无批处理长度上限）
  - 单 render 线程模型 + 崩溃自动恢复（max_recover_attempts）
  - render 循环：drain → clear → wait（event 清-wait 顺序防忙等）
"""

from __future__ import annotations

import itertools
import logging
import queue
import sys
import threading
import time
import weakref
from enum import Enum
from typing import Any, Callable

from .ansi import ANSI_EMERGENCY_RED, ANSI_EMERGENCY_RESET
from .command import CONTENT_COMMANDS
from .options import InkOptions
from .terminal import TerminalSizeCache
from ._locks import default_output_lock
from .reconciler import Reconciler
from .renderer import InkRenderer
from ._stream_height import StreamHeightLock
from .terminal import RawModeController, TerminalModeManager
from . import hooks as _hooks
# ★ 命令优先级策略（方向B 拆分，2026-08-05）：优先级常量与映射函数自
#   ._cmd_priority 导入（模块级 re-export——旧导入路径
#   ``from src.tui.ink.session import _get_cmd_priority`` 兼容）。
from ._cmd_priority import (
    _CRITICAL_CMDS,
    _COALESCE_CMDS,
    _STREAM_CMDS,
    _get_cmd_id,
    _get_cmd_priority,
)
# ★ 架构改进方向 A（2026-08-16，InkSession 上帝类拆分）：
#   - 命令队列管理（入队/背压/排空安全）→ _session_queue_mixin
#   - 渲染帧执行（组件树/调和/渲染/光标/系统监控）→ _session_frame_mixin
#   - InkSession 组合两 mixin，本模块保留渲染循环调度/生命周期/崩溃恢复/
#     注入/访问器（facade 职责）；下述模块级常量随方法迁移后 re-export
#     保持旧导入路径兼容（``src.tui.ink.session._KEEP_CONTENT_CMDS`` 等）。
from ._session_queue_mixin import (
    _SessionQueueMixin,
    _KEEP_CONTENT_CMDS,
    _PUT_NO_DROP_TIMEOUT,
)
from ._session_frame_mixin import (
    _SessionFrameMixin,
    _safe_int,
)
from ._metrics import FrameMetrics

_logger = logging.getLogger(__name__)

#: 活跃 InkSession 弱引用表（2026-10-24：单会话契约可观测）。
#: 框架的 hooks 状态已按会话隔离（``HookContext``），但表现层数据表
#: （``ink._data`` provider）与应用侧活跃 consumer 仍是进程级单例——多会话
#: 并存时只有 hooks 层是真正隔离的。构造时检测并 warning，避免"看起来支持
#: 多会话、实际串台"的静默问题（契约见 docs/architecture/tui.md「多会话」）。
_LIVE_SESSIONS: "weakref.WeakSet" = weakref.WeakSet()
# ── 内容命令集合（真源在 _const.CONTENT_COMMANDS） ──────────
_CONTENT_COMMANDS = CONTENT_COMMANDS

#: BUG-39：崩溃恢复后视为「稳定」的最小运行时长（秒）——恢复成功且持续运行
#: 超过该阈值后复位 ``_recover_attempts``（防长时间运行后恢复预算耗尽）。
_RECOVER_STABLE_SECS = 60.0

# ── 渲染线程自适应等待参数（★ 单帧耗时无上界约束） ──────────────
# 约束（2026-08-19）：渲染线程为 60Hz 循环，**单帧执行没有耗时上限**——
# 大量上文重放/超长 markdown 渲染一帧可达数秒以上。所有「等待渲染线程」
# 的逻辑不得把慢帧误判为超时/挂起：
#   - 帧号推进（``_frame_seq``）或帧执行中（``_frame_active``）= 有进展，
#     续期软超时继续等（每帧执行多久都可以）；
#   - 硬上限仅防**真挂起**（如 PTY 缓冲区满 write 永久阻塞）——远大于正常
#     帧耗时的兜底值，触达时降级并记 warning。
#: flush_input_router 总硬上限（秒）——真挂起防护（软超时仍由 timeout 参数决定）
_ROUTER_FLUSH_HARD_CEILING = 60.0
#: _wait_render_flush 无进展软超时（秒）——帧执行中/帧号推进时续期
_RENDER_FLUSH_SOFT_TIMEOUT = 5.0
#: _wait_render_flush 总硬上限（秒）——真挂起防护
_RENDER_FLUSH_HARD_TIMEOUT = 60.0
#: _join_render_thread 硬上限（秒）——真挂起防护（线程活着且未达上限就一直等）
_JOIN_RENDER_HARD_TIMEOUT = 30.0
#: flush() 队列排空总硬上限（秒）——真挂起防护（渲染线程存活但停滞时调用方
#: 不得永久阻塞；见 flush 实现）
_FLUSH_HARD_CEILING = 60.0

# ── 60Hz 节拍精度（2026-10-20 用户需求：render 线程跟 input 处理改成 60hz） ──
# （历史 ``_TICK_SPIN_GUARD`` 已于 2026-10-23 渲染循环去自旋后删除——常量
#   无任何消费方，保留只会误导读者以为仍有尾段自旋。）

#: 单帧输入处理预算（秒，2026-10-23 输入时间盒）：剩余字节留待下一帧。
_INPUT_FRAME_BUDGET = 0.008

#: 单帧命令应用预算（秒，2026-10-23 命令时间盒）：剩余命令留待下一帧。
_APPLY_FRAME_BUDGET = 0.010

#: 慢帧告警阈值（秒）——单帧（输入+命令+渲染）超过该值时限频告警；长帧会
#: 推迟下一次输入处理，是按键卡顿的直接线索（仅观测，不改变调度）。
_SLOW_FRAME_WARN_SEC = 0.5
#: 高分辨率定时器请求（仅 Windows/Cygwin）：线程所有者集合 + winmm 句柄。
#: 每个渲染线程在进入 ``_render`` 时申请、退出时释放；多个渲染线程/会话
#: 并存时只申请一次，最后一个线程退出时恢复系统默认分辨率。
_high_res_timer_lock = threading.Lock()
_high_res_timer_owners: set[int] = set()
_high_res_timer_lib = None


def _supports_high_resolution_timer() -> bool:
    """当前平台是否支持 ``timeBeginPeriod``（Windows 原生 / Cygwin）。"""
    return sys.platform == "win32" or sys.platform.startswith("cygwin")


def _acquire_high_resolution_timer() -> None:
    """为当前渲染线程申请 1ms 系统定时器分辨率（幂等，按线程标识）。

    ★ 2026-10-20（用户需求：60Hz 不能降减少和降级）：Windows/Cygwin 默认
    定时器粒度约 15.6ms，``Event.wait(16.67ms)`` 实测会睡 ~31ms（30Hz 时代
    实测目标 30Hz 实际仅 ~23Hz）。``timeBeginPeriod(1)`` 把粒度降到 ~1ms，
    使 60Hz 节拍可达；非 Windows 平台无此问题，直接跳过。申请失败仅记
    debug（回退平台默认节拍，不阻断渲染）。
    """
    if not _supports_high_resolution_timer():
        return
    tid = threading.get_ident()
    global _high_res_timer_lib
    with _high_res_timer_lock:
        if tid in _high_res_timer_owners:
            return
        if not _high_res_timer_owners:
            try:
                import ctypes
                lib = ctypes.CDLL("winmm.dll")
                lib.timeBeginPeriod(1)
                _high_res_timer_lib = lib
            except Exception:
                _logger.debug(
                    "申请 1ms 定时器分辨率失败（回退系统默认节拍）", exc_info=True,
                )
                _high_res_timer_lib = None
                return
        _high_res_timer_owners.add(tid)


def _release_high_resolution_timer() -> None:
    """释放当前渲染线程申请的定时器分辨率（幂等；最后一个线程恢复默认）。"""
    if not _supports_high_resolution_timer():
        return
    tid = threading.get_ident()
    global _high_res_timer_lib
    with _high_res_timer_lock:
        if tid not in _high_res_timer_owners:
            return
        _high_res_timer_owners.discard(tid)
        if not _high_res_timer_owners and _high_res_timer_lib is not None:
            try:
                _high_res_timer_lib.timeEndPeriod(1)
            except Exception:
                _logger.debug("恢复系统定时器分辨率异常", exc_info=True)
            _high_res_timer_lib = None

# ★ 架构改进方向 A：``_KEEP_CONTENT_CMDS`` / ``_PUT_NO_DROP_TIMEOUT`` 定义已
#   迁至 ``_session_queue_mixin``（唯一使用方），本模块 re-export 保持旧导入
#   路径兼容；``_safe_int`` 定义已迁至 ``_session_frame_mixin``（系统监控防御
#   工具），同上 re-export。


class RenderLoopPhase(Enum):
    """渲染循环单帧阶段（架构改进方向 E，2026-08-16：显式状态迁移）。

    ``_drain_queue`` 按本枚举驱动单帧八阶段处理，阶段迁移显式化：

      SIGWINCH → INPUT → FRAME_TICKS → PANELS → SYSTEM_STATS
      → DRAIN_COMMANDS → APPLY → RENDER（终态，返回本帧是否有命令变更）

    显式迁移收益：
      - 阶段顺序可读/可测（原隐式顺序仅靠注释维系）；
      - 未来插入新阶段（如崩溃恢复检查/预渲染挂钩）不破坏既有流程；
      - 每阶段失败可独立定位（异常栈带阶段上下文）。
    """
    #: SIGWINCH 轮询消费（信号处理器只置标志，此处正常线程上下文处理）
    SIGWINCH = "sigwinch"
    #: 输入事件分发（stdin 读取/解析/缓冲）
    INPUT = "input"
    #: 帧驱动回调（解析进度等——所有 60Hz 周期工作统一由本帧驱动）
    FRAME_TICKS = "frame_ticks"
    #: 面板刷新回调（subagent 面板等）
    PANELS = "panels"
    #: 系统监控采集（CPU/MEM，2s 节流）
    SYSTEM_STATS = "system_stats"
    #: 输出锁内排空渲染命令队列（锁不可用时跳过本帧）
    DRAIN_COMMANDS = "drain_commands"
    #: 锁外应用命令（纯模型状态变更，不写终端）
    APPLY = "apply"
    #: 渲染决策 + 渲染执行（含失败指数退避）
    RENDER = "render"


class InkSession(_SessionQueueMixin, _SessionFrameMixin):
    """Ink 渲染会话（facade）— 渲染循环调度 + 生命周期 + 崩溃恢复 + 注入。

    ★ 架构改进方向 A（2026-08-16，上帝类拆分）：命令队列管理（入队/背压/
    排空安全）与渲染帧执行（组件树/调和/渲染/光标/系统监控）已分别拆至
    ``_SessionQueueMixin`` / ``_SessionFrameMixin``；本类保留**会话协调**职责：
      - 渲染循环调度（_render / _drain_queue / _should_render）
      - 线程生命周期（start / stop / suspend / resume / flush）
      - 崩溃自动恢复（_handle_render_crash / _drain_queue_safe 委托队列 mixin）
      - 依赖注入与访问器（set_input / set_line_tracker / request_* 等）
      - React Ink hooks 回调接线（useApp / useInput / useWindowSize / useCursor）

    Args:
        model: AppModel 实例。
        apply_cmd: ``(model, RenderCmd) -> None`` 命令应用函数（app.apply）。
        build_tree: ``(model) -> Element`` 组件树构建函数（app.app）。
        width_cache: 终端宽度缓存。
        config: TuiConfig。
        stream: 输出流（InkRenderer 用）。
    """

    def __init__(
        self,
        model,
        apply_cmd: Callable | None = None,
        build_tree: Callable | None = None,
        width_cache: Any | None = None,
        config: Any | None = None,
        stream=None,
        *,
        command_coalescer: Callable[[list], list] | None = None,
        view_refresh_provider: Callable[[Any], float | None] | None = None,
        system_stats_probe: Any | None = None,
        frame_tick_registry: Any | None = None,
        blocking_runner: Callable[[Any], Any] | None = None,
        cursor_provider: Callable[[Any, int, Any], bool] | None = None,
        output_lock: Callable[..., Any] | None = None,
        sigwinch_processor: Callable[[], Any] | None = None,
        sigwinch_unregister: Callable[[Any], None] | None = None,
        input_fiber_finder: Callable[[Any], Any] | None = None,
        data_provider: Any | None = None,
    ):
        self._model = model
        self._apply_fn = apply_cmd
        self._build_tree = build_tree
        #: 会话选项：应用注入 ``TuiConfig``（字段超集）或使用框架默认
        #: ``InkOptions``——框架不再 import 应用配置模块（见 options.py）。
        self._config: Any = config or InkOptions()
        self._width_cache = width_cache or TerminalSizeCache.get_default()

        # ── 应用侧能力注入（框架不 import app/core/renderer/api）──
        #: 命令合并器（同帧相邻增量合并；None = 不合并，逐条应用）。
        self._command_coalescer = command_coalescer
        #: 视图定时刷新间隔提供者（``model -> float | None``）。
        self._view_refresh_provider = view_refresh_provider
        #: 系统监控探针（``start(interval)`` / ``get_cpu_and_mem()``）。
        self._system_stats_probe = system_stats_probe
        #: 帧 tick 注册表（``run()``，由应用把周期任务挂进来）。
        self._frame_tick_registry = frame_tick_registry
        #: 协程阻塞桥（suspend 回调返回 awaitable 时使用）。
        self._blocking_runner = blocking_runner
        #: 光标定位策略（``(renderer, width, root_fiber) -> bool``）。
        self._cursor_provider = cursor_provider
        #: 输出锁工厂（contextmanager，yield 是否获取成功）。
        self._output_lock = output_lock or default_output_lock
        #: SIGWINCH 消费函数（每帧调用一次；None = 无信号集成）。
        self._sigwinch_processor = sigwinch_processor
        #: SIGWINCH 回调注销（stop 时调用；None = 未注册过）。
        self._sigwinch_unregister = sigwinch_unregister
        #: 输入区 fiber 查找器（应用注入；None = 无输入区概念）。
        self._input_fiber_finder = input_fiber_finder
        #: 兼容字段（历史名字；生产不再使用）。
        self._system_monitor = None

        self._reconciler = Reconciler(schedule_callback=self._schedule_render)
        #: 本会话的 hooks 上下文（P0 架构修复·多会话隔离）：注入接线写入它，
        #: 渲染线程整个生命周期激活它（``_render`` push/pop）——同一进程可
        #: 并存多个 InkSession / render() 会话而互不覆盖状态。
        self._hook_ctx = self._reconciler.hook_context
        # ★ 2026-10-24（多会话补缺）：表现层数据表（边框字符/UI 默认值/Spinner）
        #   挂到本会话上下文——``ink._data`` 读取时优先会话级 provider，
        #   多渲染根不再互相覆盖；未传时回退模块级默认（兼容独立 render()）。
        self._hook_ctx.data_provider = data_provider
        self._root_fiber = self._reconciler.create_root()
        # ★ 增量渲染屏幕坐标（方向1）：渲染器接收终端屏幕高度——文档高于屏幕
        #   时按屏幕坐标跟踪物理光标（防 cursor_up 越出屏幕顶部错位）、可见区
        #   上方（滚动区）的行跳过重写（头部动画不再引发整帧重写）。
        self._ink_renderer = InkRenderer(
            stream=stream, height=self._width_cache.get_height(),
            # ★ 2026-11-30（ui 渲染审查修复）：渲染器写终端段与
            #   OutputConsumer 直写共用同一把输出锁（render_lock），
            #   防止外来行插入帧序列中间（撕裂/错位）。
            write_lock=self._output_lock,
        )

        # ── 队列 / 线程 ──
        self._cmd_queue: queue.PriorityQueue = queue.PriorityQueue(maxsize=self._config.cmd_queue_maxsize)
        # ★ 2026-10-23（命令时间盒）：本帧未应用完的命令（已出队/task_done，
        #   下一帧 DRAIN 阶段优先取回，保持原顺序）。
        self._deferred_commands: list = []
        # ★ 2026-10-23（跨线程竞态修复）：deferred 列表由渲染线程（APPLY 产生 /
        #   DRAIN 取回）与 flush 超时兜底线程（_drain_queue_safe）共同读写——
        #   统一经本锁做「取空/前插」原子操作。锁序约定：**只在 _cmd_queue
        #   锁外**持有本锁（禁止嵌套），避免与 queue 的 mutex 形成锁序环。
        self._deferred_lock = threading.Lock()
        #: APPLY 阶段进行中标志（flush 等待方据此避免「命令已出队但未应用」
        #: 时提前返回）。
        self._apply_in_progress = False
        #: DRAIN 阶段进行中标志（deferred 在前插/取回窗口内短暂不在共享列表，
        #: flush 等待方须把该窗口也算作「未排空」）。
        self._drain_in_progress = False
        self._cmd_event = threading.Event()
        self._render_thread: threading.Thread | None = None
        self._render_running = False
        self._consecutive_full = 0
        # ★ 方向2 P7：连续渲染失败计数（_drain_queue 渲染异常指数退避基准；
        #   成功渲染后复位 0）
        self._consecutive_render_failures = 0
        # ★ BUG-39（review 方向）：上次崩溃恢复时间（monotonic）——恢复成功后
        #   置位；稳定运行超过 ``_RECOVER_STABLE_SECS`` 后复位 ``_recover_attempts``
        #   （修复前计数永不复位：进程运行数小时后的第 max_recover_attempts 次
        #   偶发崩溃将永久终止渲染线程，UI 冻结）。
        self._last_recover_time: float = 0.0
        self._bottom_redraw_requested = threading.Event()
        self._panel_refresh_cb: Callable[[], None] | None = None
        # ★ 渲染帧序号 + router flush 等待者（2026-08-19，editmsg「很多上文
        #   时按回车不能编辑对应消息」根因修复）：弹窗清理后渲染线程发布
        #   新 input router 前存在窗口——旧 router（含已卸载弹窗的
        #   SelectInput handler + use_modal 吞噬）仍会把用户的 Enter 消费
        #   掉（``_enter()`` 不执行 → prefill 不提交）。``flush_input_router``
        #   同步等待渲染线程完成「清理后状态」的帧（router 已更新）再返回。
        self._frame_seq: int = 0
        self._frame_seq_lock = threading.Lock()
        self._frame_flush_waiters: list = []
        # ★ 渲染互斥（可重入）：串行化「渲染线程常规帧」与「外部线程同步渲染」
        #   （request_bottom_redraw / flush_input_router 主动渲染）——消除并发
        #   写 stream（输出撕裂）并让调用方可直接执行一帧。
        self._render_lock = threading.RLock()
        self._cmd_queue_dropped: int = 0
        self._render_crashed: threading.Event = threading.Event()
        # ★ 终端尺寸主动轮询时刻（SIGWINCH 兜底，2026-10-05）：渲染帧定期
        #   ``_poll_terminal_size`` 重探尺寸的节流时间戳（monotonic）。
        self._last_size_poll: float = 0.0
        # ★ 脏标记：模型有变更（命令应用/输入/重绘请求）时置位——
        #   渲染线程恒定 60Hz 渲染（不因空闲跳过），本标记供等待方
        #   （waitUntilRenderFlush / flush）判断「待渲染变更是否已消费」。
        self._dirty: bool = False
        # ★ 帧执行标记（2026-08-19，单帧耗时无上界约束）：``_render_frame``
        #   进入置位 / finally 复位——等待方据此区分「正在执行超长单帧」
        #   （有进展，续期等待）与「渲染线程挂起」（无进展，降级）。
        self._frame_active: bool = False
        self._recover_attempts: int = 0
        self._render_version: int = 0
        self._cmd_seq = itertools.count()
        self._input = None  # Phase F 接线注入
        # ★ P2（review）：``_line_tracker`` 显式初始化——修复前首帧赋值仅在
        #   ``set_line_tracker``（属性初始化依赖调用时序），消费方
        #   ``_lifecycle.py`` 走 ``getattr(self._engine, "_line_tracker", None)``
        #   防御式访问；显式 None 后直接属性访问不再抛 AttributeError。
        self._line_tracker = None
        # use_input router 发布缓存（_input 未注入时记录，set_input 后补发）
        self._pending_input_router = None
        # ★ hooks 全局接线约束（review 方向，单会话约束声明）：下方
        #   set_input_router_callback / set_app_control / set_std_accessors /
        #   set_window_size_accessor / set_cursor_position_fn /
        #   set_render_flush_fn / set_suspend_terminal_fn 为**模块级全局**
        #   （hooks 模块字段），持有本 session 强引用——本框架为单 InkSession
        #   会话模型（reconciler P3-17 同约束）：重复 assemble 时旧会话回调被
        #   新会话覆盖（最后一次构造者生效），stop() 不注销 hooks（与
        #   SIGWINCH 回调按 token 注销不对称——hooks 全局无多会话注册表，
        #   引入即多会话支持改造，超出单会话约束范围）。
        # ★ hooks 接线（多会话隔离）：全部注入写入**本会话的 HookContext**
        #   （``ctx=self._hook_ctx``）——修复前写入模块级全局，第二个会话构造
        #   即覆盖第一个（重渲染回调/router/app control 串台）。stop() 不复位
        #   本会话上下文（会话对象生命周期内保持；重建会话走新 HookContext）。
        _hooks.set_input_router_callback(self._on_input_router, ctx=self._hook_ctx)
        # ★ useApp 控制（方向B 步骤10）：session 注入 exit/clear 回调
        self._exit_requested = False
        #: useApp().exit(value) 的退出结果（官方语义：waitUntilExit 以该值
        #: resolve；值为 Exception 时 reject）。None = 无结果。
        self._exit_result = None
        #: render({onRender}) 每帧渲染后回调（React Ink v6 RenderMetrics）。
        self._on_render_callback: Callable | None = None
        #: 退出提示文本（「再见 / 恢复: python chat.py --load …」）——由宿主
        #: 经 ``set_exit_note`` 登记，``stop()`` 在渲染线程结束后输出到
        #: **TUI 内容下方一行**（不清屏，见 ``InkRenderer.emit_exit_note``）。
        self._exit_note: str | None = None
        self._wire_hooks()
        # ★ P5：input-area fiber 引用缓存（方向2 P5）——_render_frame 仅在失效时
        #   重建（None/deleted/类型不符），_position_cursor 复用（避免每帧全树
        #   递归查找 input-area）。
        self._input_fiber = None
        # ★ 方向6：上次渲染帧宽度（resize 后向开放通道 renderer 传播 set_width；
        #   初始 0 → 首帧必触发传播，renderer 创建时已用当前宽度，重复 set_width
        #   幂等无副作用）。
        self._last_render_width: int = 0
        # ★ 增量渲染屏幕高度（方向1）：上次传播给 InkRenderer 的高度（初始 0 →
        #   首帧必触发 set_height 同步，与 renderer 创建时已用当前高度幂等）。
        self._last_render_height: int = 0
        # ★ 方向3（宽度变化整篇重绘）：终端**宽度**变化置位，_render_frame
        #   消费后清屏并按新宽度**整篇全量重写**全部文档行（``reset(full=True)``，
        #   2026-12-01 用户需求「终端宽度改变全量刷新所有历史消息」——历史
        #   消息全部按新宽度重新上屏，超出屏幕高度的行滚入 scrollback）。
        #   高度**单独**变化仍走 ``_viewport_repaint_pending`` 视口重绘。
        #   CLEAR_MSGS（内容重放）**不**置本标志——它走独立的
        #   ``_content_repaint_pending``（同样整篇全量重写，但触发源与输出
        #   历史基线处理不同）。
        self._resize_pending: bool = False
        # ★ 2026-12-01（用户需求：/editmsg 重放历史消息须所有历史全量刷新）：
        #   内容重放标志——CLEAR_MSGS（清空 ``committed_lines`` 后重新渲染
        #   剩余历史，/editmsg、/deitmsg 编辑确认后）置位，_render_frame 消费
        #   后调用 ``reset(full=True)`` **整篇全量重写**全部文档行（含全部历史
        #   消息）。与宽度变化（``_resize_pending``）同样走整篇重写，但两者
        #   触发源独立：本标志由命令驱动且需归零输出历史基线
        #   （``reset_content_lines``）；高度单独变化的视口重绘
        #   （``_viewport_repaint_pending``）不写本标志。
        self._content_repaint_pending: bool = False
        # ★ 2026-11-02（终端行数变化、宽度不变时不整篇全量刷新）：高度
        #   **单独**变化置位，_render_frame 消费后只重绘可见视口（文档末
        #   height 行）；宽度未变无需按新宽度重排历史，整篇重写只会把全部
        #   历史再写一遍（长会话 scrollback 重复副本 + O(文档) 写入）。
        self._viewport_repaint_pending: bool = False
        # ★ 2026-10-23（game_loop 单次调用）：清屏请求标志——外部线程/渲染
        #   线程内的 request_clear（useApp().clear、suspend→resume）只置位，
        #   由**帧内**统一执行 ``model.reset_display()`` +
        #   ``InkRenderer.full_clear()``（终端写入与模型变更都收敛到 render
        #   线程单次调用内）。
        self._clear_pending: bool = False
        # ★ 2026-12-31（用户需求：Ctrl+L 像终端尺寸变化一样重新渲染所有 TUI）：
        #   强制整篇重绘标志——``InkSession.clear_screen``（Ctrl+L）置位，帧内
        #   消费后与「终端宽度变化」走同一路径（``reset(full=True)`` 清屏 +
        #   全部文档行按当前宽度整篇重写、通知 useWindowSize 订阅者、resync
        #   内容行基线）；**不清空**聊天内容/模型显示状态（区别于
        #   ``_clear_pending`` 的 reset_display + full_clear）。
        self._force_repaint_pending: bool = False
        # ★ 2026-10-20（用户需求：启动时从「当前光标下一行」开始渲染）：
        #   首帧尺寸基准同步标志。上方 ``_last_render_*`` 初始为 0，首帧必然
        #   看到「尺寸变化」——修复前该变化被当作 resize 处理
        #   （``_resize_pending`` → ``reset(full=True)`` → ``_clear_before_full``），
        #   而首帧本就 ``_prev is None`` 走全量写入、无旧帧可清，副作用是：
        #   1) 清掉用户终端里已有的输出（ED 2，视觉上「打开即清屏」）；
        #   2) ``_write_full`` 在清屏分支里把「起始行锚定」关掉
        #      （``_start_anchor_pending = False``）→ 文档改按「贴屏幕底部」
        #      锚定，启动渲染位置需求（光标下一行）**完全失效**（该需求
        #      2026-10-06 加入后一直是死代码）。
        #   修复：首帧只把当前尺寸记录为基准（仍传播 set_width/set_height 与
        #   useWindowSize 通知、仍 resync 内容行基线），不置
        #   ``_resize_pending``；本帧渲染完成后由 ``_render_frame_impl`` 置
        #   False，此后真实 resize 行为不变。首帧尺寸在构造后、首帧前变化的
        #   场景（``render()`` 的 width/height 覆盖）同样只需基准同步——首帧
        #   本就会按当前尺寸全量绘制。
        self._first_frame_pending: bool = True
        # 系统监控（CPU/MEM；每 sys_stats_interval 秒刷新输入区顶部分隔线显示）
        self._system_monitor = None
        self._last_sys_stats_time: float = 0.0
        self._sys_stats_interval: float = self._config.sys_stats_interval
        # ★ React Ink render() options（官方 API 补齐）：
        #   - ``_debug``：调试模式（True 时每渲染帧输出统计到 stderr）
        #   - ``_exit_on_ctrl_c``：Ctrl+C 是否退出（True 时 render() 独立会话
        #     Ctrl+C → request_exit；False 时 Ctrl+C 交给 useInput handler）
        #   - ``_last_frame_lines``：最近渲染帧行数（debug 统计用；
        #     _render_frame 渲染后写入）
        self._debug: bool = False
        self._exit_on_ctrl_c: bool = True
        self._last_frame_lines: int = 0
        #: stderr 流（render() stderr 选项；useStderr().stderr 与 debug 帧统计共用）
        self._stderr_stream = sys.__stderr__
        # ── 终端能力（React Ink v7 对齐 + 框架扩展） ──
        # 备用屏/括号粘贴/鼠标模式经 TerminalModeManager 统一开关（写序列 +
        # 幂等还原）；raw 模式经 RawModeController（termios，不可用时降级）。
        # 由 render() 选项（alternateScreen / interactive / mouse）配置，
        # useStdin()/usePaste()/useMouseInput() 在组件侧读取能力状态。
        self._terminal_modes = TerminalModeManager(self._ink_renderer.stream)
        self._raw_mode: RawModeController | None = None
        self._interactive: bool = False
        self._raw_mode_supported: bool = False
        self._bracketed_paste_active: bool = False
        #: 鼠标上报是否启用（render() mouse 选项；mouse 事件路由据此放行）
        self._mouse_enabled: bool = False
        #: 已请求的终端模式（resume 时重新启用；exit_terminal_modes 只关不删）
        self._requested_modes: dict[str, bool] = {}
        # ── 空闲帧复用（2026-10-07 性能优化） ──
        #: 最近一帧（复用路径直接重放；None = 尚未渲染过任何帧）
        self._last_frame = None
        #: 宿主注入的「静态状态」预测函数（None = 恒不复用，默认行为与既有
        #: 恒定 60Hz 全量渲染完全一致）
        self._idle_frame_predicate: Callable[[], bool] | None = None
        #: 本拍「无变更」标记（``_should_render`` 写入；空闲帧复用的前置条件）
        self._idle_ok: bool = False
        #: 上一帧是否在「静态态」下构建（``_render_frame_impl`` 写入）——空闲帧
        #: 复用的前置条件：静态预测只描述当前状态，离开活跃态（如全屏视图
        #: 关闭）的第一拍预测刚翻真，上一帧仍是活跃态内容，直接复用会让已关闭
        #: 的视图残留在屏幕上（见 ``_should_reuse_idle_frame``）。
        self._last_frame_idle_static: bool = False
        #: 最近一帧**实际重建**时刻（monotonic；空闲帧复用不更新）——
        #: 浮窗 ``refresh_interval`` 到期判定基准（``_float_refresh_due``）。
        self._last_frame_built_at: float = 0.0
        # ── 流式高度锁定（2026-10-23，防内容整体跳行） ──
        #: 流式/工具执行期间按文档高度高水位补白（插在下屏之前），避免解析
        #: 进度行消失 / Markdown 预览重排等合法高度缩短让上方内容整体跳动。
        #: 见 ``_stream_height.StreamHeightLock`` 与
        #: ``_SessionFrameMixin._apply_stream_height_lock``。
        self._height_lock = StreamHeightLock()
        #: 下屏 fiber 缓存（补白锚点；``dataFloatAnchor="bottom_area"``）
        self._bottom_area_fiber = None
        #: 最近一帧实际补白行数（诊断/测试用）
        self._frame_bottom_pad: int = 0
        # ── 帧指标（2026-10-24）：分段耗时环形采样，debug 输出/测试断言用 ──
        self._metrics = FrameMetrics()
        # ── 单会话契约守卫（2026-10-24）：hooks 已按会话隔离，但表现层数据表
        #    （ink._data provider）与应用侧活跃 consumer 仍是进程级单例——
        #    多会话并存时只有 hooks 层真正隔离。检测到活跃实例时告警，避免
        #    「看起来支持多会话、实际串台」的静默问题。契约见
        #    docs/architecture/tui.md「多会话」。异常一律吞掉（诊断不影响构造）。
        try:
            active = [
                session for session in _LIVE_SESSIONS
                if session is not self and getattr(session, "_render_running", False)
            ]
            if active:
                _logger.warning(
                    "检测到 %d 个活跃 InkSession：hooks 状态按会话隔离，但表现层"
                    "数据表/应用 consumer 仍为进程级单例（多会话仅部分支持）",
                    len(active) + 1,
                )
            _LIVE_SESSIONS.add(self)
        except Exception:
            _logger.debug("单会话守卫检测异常", exc_info=True)

    # ── 注入 ─────────────────────────────────────────

    def _wire_hooks(self) -> None:
        """hooks 接线（会话级注入，``__init__`` 拆分）。

        统一把会话能力注入**本会话的 HookContext**（多会话隔离——修复前写
        模块级全局，第二个会话构造即覆盖第一个）：

          - ``useApp``：exit/clear 回调；
          - ``useStdin/useStdout/useStderr``：惰性流访问器（stdin 为 Input
            实例、stdout 为渲染器输出流、stderr 为 ``sys.__stderr__``）；
          - ``useWindowSize``：终端尺寸访问器；
          - ``useCursor``：光标定位函数；
          - ``useApp().waitUntilRenderFlush`` / ``suspendTerminal``：渲染 flush
            等待与终端挂起回调。
        """
        _hooks.set_app_control(
            {"exit": self.request_exit, "clear": self.request_clear},
            ctx=self._hook_ctx,
        )
        _hooks.set_std_accessors(
            lambda: self._input,
            lambda: self._ink_renderer.stream,
            lambda: sys.__stderr__,
            ctx=self._hook_ctx,
        )
        # ★ P1 修复（useStdout 裸写破坏帧）：TUI 帧存在时把外部写重定向到
        #   stderr；headless/未渲染时仍写真实 stdout。
        self._hook_ctx.stdout_write_fn = self._write_stdout_safe
        _hooks.set_window_size_accessor(
            lambda: (self._width_cache.get_width(), self._width_cache.get_height()),
            ctx=self._hook_ctx,
        )
        _hooks.set_cursor_position_fn(self._set_ink_cursor_position, ctx=self._hook_ctx)
        _hooks.set_render_flush_fn(self._wait_render_flush, ctx=self._hook_ctx)
        _hooks.set_suspend_terminal_fn(self._suspend_terminal, ctx=self._hook_ctx)

    def set_input(self, input_instance) -> None:
        """注入 Input 实例（render 循环输入分发）。

        ★ React Ink useStdin().isAnyKeyPressed 接线：向 InputDispatcher 注入
        任意键按下回调 → hooks 置位标志（``mark_any_key_pressed``）。Input
        外观委托存在（``set_key_pressed_callback``），异常（外部/测试构造的
        桩实例无此方法）吞掉记 debug——置位缺失仅影响 isAnyKeyPressed 读取，
        不阻断输入主路径。
        """
        self._input = input_instance
        # isAnyKeyPressed 置位接线（官方 React Ink useStdin 字段）
        try:
            input_instance.set_key_pressed_callback(_hooks.mark_any_key_pressed)
        except Exception:
            _logger.debug("set_input 注入 key pressed 回调异常", exc_info=True)
        # ★ use_input router 补发：构造期（_input 未注入）发布的 router 缓存于此，
        #   set_input 后补发最新 router，保证 useInput 钩子完整接线。
        if self._pending_input_router is not None and self._input is not None:
            try:
                self._input.set_input_hook_router(self._pending_input_router)
                self._pending_input_router = None
            except Exception:
                _logger.debug("set_input 补发 input router 异常", exc_info=True)

    def set_stderr(self, stream) -> None:
        """注入 stderr 流（render() stderr 选项；useStderr().stderr 读取）。

        默认 ``sys.__stderr__``（构造期注入）；替换后 useStderr 返回新流，
        debug 帧统计（``_debug_log_frame``）亦写入该流。传入 None 时恢复
        默认（``sys.__stderr__``）。
        """
        self._stderr_stream = stream if stream is not None else sys.__stderr__
        _hooks.set_std_accessors(
            lambda: self._input,
            lambda: self._ink_renderer.stream,
            lambda: self._stderr_stream,
            ctx=self._hook_ctx,
        )

    def set_exit_on_ctrl_c(self, enabled: bool) -> None:
        """设置 Ctrl+C 退出标志（render() exitOnCtrlC 选项）。

        True（默认）：render() 独立会话 Ctrl+C 经 interrupt 回调请求退出；
        False：Ctrl+C 事件放行给 useInput handler（React Ink 语义）——由
        render() 按本标志配置 Input 的 interrupt 注入/放行。
        """
        self._exit_on_ctrl_c = bool(enabled)

    # ── 终端能力（React Ink v7 对齐：alternateScreen/interactive + 扩展） ──

    def set_terminal_modes(self, *, alternate_screen: bool = False, mouse: bool = False,
                           bracketed_paste: bool | None = None,
                           kitty_keyboard: bool = False) -> None:
        """配置并启用终端模式（render() 选项）。

        Args:
            alternate_screen: 启用备用屏缓冲（退出时还原）。
            mouse: 启用鼠标上报（SGR 扩展坐标）。
            bracketed_paste: 括号粘贴（None=按 interactive 自动决定）。
            kitty_keyboard: 启用带修饰键按键的 CSI u 上报（Ctrl+Enter →
                ``\\x1b[13;5u``，输入层据此区分 Ctrl+Enter 与普通 Enter 的
                「插话」）。实现二选一：终端应答支持 kitty 键盘协议
                （``CSI ? u`` 查询）→ 启用 kitty 协议（``CSI > 1 u``）；
                应答不支持/无应答（如 mintty 2.9.6）→ 回退 xterm
                modifyOtherKeys=2（``CSI > 4 ; 2 m``，mintty 实测同样以
                CSI u 上报 Ctrl+Enter）。非 TTY 时 ``TerminalModeManager``
                不写任何序列（行为与未启用一致）。
        """
        if bracketed_paste is None:
            bracketed_paste = self._interactive
        kitty_enabled = bool(kitty_keyboard) and self._probe_kitty_keyboard()
        # ★ 2026-12（Ctrl+Enter 插话 bug 修复）：kitty 协议探测失败（不支持/
        #   无应答的终端，如 mintty）时回退 xterm modifyOtherKeys=2——实测
        #   mintty 2.9.6 对 ``CSI ? u`` 无应答但支持 ``CSI > 4 ; 2 m``，
        #   开启后 Ctrl+Enter 上报 ``\x1b[13;5u``（与 kitty 同形）。修复前
        #   只启用 kitty 协议 → mintty 中 Ctrl+Enter 仍是 0x1e（与 Ctrl+^
        #   同码）→ 输入层 unknown → no-op（「Ctrl+Enter 没有插话」根因）。
        modify_other_keys = bool(kitty_keyboard) and not kitty_enabled
        self._requested_modes = {
            "alternateScreen": bool(alternate_screen),
            "mouse": bool(mouse),
            "bracketedPaste": bool(bracketed_paste),
            "kittyKeyboard": kitty_enabled,
            "modifyOtherKeys": modify_other_keys,
        }
        self._apply_requested_modes()

    def _probe_kitty_keyboard(self) -> bool:
        """查询终端是否支持 kitty 键盘协议（disambiguateEscapeCodes）。

        经 ``query_kitty_support`` 写 ``CSI ? u`` 查询并解析应答；仅当应答
        标志掩码含 ``disambiguateEscapeCodes``（位 1）时返回 True（启用后
        带修饰键的按键以 CSI u 上报）。非 TTY / 无应答 / 异常返回 False
        （不启用，行为与启用前一致）。
        """
        try:
            from .kitty import query_kitty_support
        except Exception:
            return False
        try:
            fd = self._input_fd()
            stream = getattr(getattr(self, "_ink_renderer", None), "stream", None)
            reported = query_kitty_support(fd, stream)
            if reported is None:
                return False
            return bool(int(reported) & 1)
        except Exception:
            _logger.debug("kitty 键盘协议探测失败（不启用）", exc_info=True)
            return False

    def _apply_requested_modes(self) -> None:
        """按已记录请求启用终端模式（set_terminal_modes / resume 共用）。

        ★ 防御：``_LifecycleStub``（``object.__new__(InkSession)`` 借用生命周期
        方法的测试桩）无本字段——缺失时跳过（与 ``_hook_ctx`` 同模式）。
        """
        modes = getattr(self, "_terminal_modes", None)
        requested = getattr(self, "_requested_modes", None) or {}
        if modes is None:
            return
        for name, wanted in requested.items():
            if wanted:
                modes.enable(name)
        self._mouse_enabled = bool(requested.get("mouse"))
        self._bracketed_paste_active = bool(
            requested.get("bracketedPaste")
        ) and modes.is_enabled("bracketedPaste")

    def exit_terminal_modes(self) -> None:
        """还原全部终端模式（stop/suspend/unmount 路径，幂等）。"""
        modes = getattr(self, "_terminal_modes", None)
        if modes is not None:
            modes.disable_all()
        self._bracketed_paste_active = False

    def write_terminal_sequence(self, data: str) -> None:
        """写入一次性终端序列（窗口标题/光标形状等）。"""
        self._terminal_modes.write_raw(data)
        # ★ 2026-10-23：外部序列可能移动光标——失效 place_cursor 缓存。
        try:
            self._ink_renderer._placed_cursor = None
        except Exception:
            pass

    def set_interactive(self, enabled: bool, stdin_fd: int | None = None) -> None:
        """声明本会话是否交互模式（render() ``interactive`` 选项解析结果）。

        interactive=True 时：进入 raw 模式（termios cbreak，stdin 为 TTY 时）
        并把 ``useStdin().isRawModeSupported`` 置 True；False 时不触碰终端
        （非交互环境/管道输入安全降级）。
        """
        self._interactive = bool(enabled)
        if stdin_fd is None and self._input is not None:
            stdin_fd = self._input_fd()
        self._raw_mode = RawModeController(stdin_fd) if (enabled and stdin_fd is not None) else None
        self._raw_mode_supported = bool(self._raw_mode is not None and self._raw_mode.supported)
        _hooks.set_raw_mode_accessor(
            lambda: self._raw_mode_supported,
            self.set_raw_mode,
            ctx=self._hook_ctx,
        )

    def _input_fd(self) -> int | None:
        """尽力取得 stdin 文件描述符（Input 外观 / 原始流均可）。"""
        for attr in ("fileno", "fd"):
            value = getattr(self._input, attr, None)
            if callable(value):
                try:
                    return int(value())
                except Exception:
                    continue
            elif isinstance(value, int):
                return value
        return None

    @property
    def raw_mode_supported(self) -> bool:
        """本会话是否支持 raw 模式切换（useStdin().isRawModeSupported）。"""
        return self._raw_mode_supported

    def set_raw_mode(self, enabled: bool) -> bool:
        """切换 raw 模式（useStdin().setRawMode / session 生命周期内部调用）。

        未配置 raw 支持（非交互/无 fd）时返回 False（不抛异常，官方
        ``isRawModeSupported`` 语义的降级路径）。用户显式关闭 raw
        （``setRawMode(False)``）后渲染线程不再自动重开；``resume()`` 重新
        进入交互时按 ``_interactive`` 恢复。
        """
        raw_mode = getattr(self, "_raw_mode", None)
        if raw_mode is None:
            return False
        if enabled:
            return raw_mode.enable()
        return raw_mode.disable()

    @property
    def interactive(self) -> bool:
        """交互模式标志（render() interactive 解析结果，None 表示自动）。"""
        return self._interactive


    def _on_input_router(self, router) -> None:
        """use_input composite router 发布回调（reconciler 每帧调用）。

        记录最新 router（供 set_input 补发）；_input 已注入时直接接线
        InputDispatcher.set_input_hook_router（消费端只读注入点）。
        """
        self._pending_input_router = router
        if self._input is not None:
            try:
                self._input.set_input_hook_router(router)
            except Exception:
                _logger.debug("_on_input_router 注入异常", exc_info=True)

    def set_model(self, model) -> None:
        """替换模型（测试用）。"""
        self._model = model

    def set_idle_frame_predicate(self, predicate: Callable[[], bool] | None) -> None:
        """注入「空闲帧复用」预测函数（宿主接线，2026-10-07 性能优化）。

        ``predicate() -> bool``：True 表示**当前宿主处于静态状态**——组件树
        在无输入/无命令时不会因时间推进而改变（无呼吸动画/spinner/流式占位
        等时间驱动内容）。会话据此在本拍跳过组件树重建/调和/布局/绘制并复用
        上一帧（帧号照常推进，对外仍恒定 60Hz），降低空闲空转 CPU。

        None（默认）表示不复用——行为与既有「恒定 60Hz 全量渲染」完全一致
        （宿主未声明静态性时框架不擅自跳过渲染）。
        """
        self._idle_frame_predicate = predicate

    def set_build_tree(self, fn: Callable | None) -> None:
        self._build_tree = fn

    @property
    def renderer(self) -> "InkRenderer":
        """公开访问底层 InkRenderer（读取渲染器实例）。

        ★ P3（review 2026-08-22）：装配层 ``_assembly_steps`` 曾直读私有字段
        ``session._ink_renderer``——经本 property 统一走公开接口（封装）。
        """
        return self._ink_renderer

    def set_line_tracker(self, tracker) -> None:
        """绑定输出行追踪器（输出历史落盘 + line callback 接线）。

        2026-08-05 装配层重构：取代装配对 ``session._line_tracker`` /
        ``session._ink_renderer.set_line_callback`` 的**私有字段直写**——
        装配经本公开方法注入：
          - 新增内容行回调 ``tracker.track``（输出历史跟踪）；
          - ``self._line_tracker`` 供 ``TuiLifecycle.stop`` 流程调用
            ``close()``（flush 剩余行 + 停止 daemon 刷盘定时器）。
        None 可清除绑定（line callback 置空）。
        """
        self._line_tracker = tracker
        try:
            self._ink_renderer.set_line_callback(
                tracker.track if tracker is not None else None,
            )
        except Exception:
            _logger.debug("set_line_tracker 接线 line callback 异常", exc_info=True)

    # ── 紧急输出 ─────────────────────────────────────

    def _write_emergency(self, text: str, stream: str = "stderr") -> None:
        try:
            f = sys.__stderr__ if stream == "stderr" else sys.__stdout__
            if f is None:  # 无 TTY / 流已分离：紧急输出无处可写
                return
            f.write(text)
            f.flush()
        except (OSError, ValueError):
            # ★ P3（review）：紧急写失败留痕（不裸吞）——紧急路径失败完全
            #   不可观测会掩盖流已关闭等问题；仅记 debug（紧急路径不宜
            #   再生副作用）。
            _logger.debug("紧急输出写入失败 stream=%s", stream, exc_info=True)

    def _write_stdout_safe(self, data: str) -> None:
        """useStdout().write 的安全写入口（P1 修复）。

        TUI 帧存在时，裸写渲染流会在光标当前位置插入文本，破坏
        ``InkRenderer`` 的 ``_cursor_row``/``_buf_h`` 记账。没有 viewport
        insert 协议时无法安全地“插入到 TUI 上方”，因此这里把外部写重定向
        到 stderr（内容不丢、TUI 不被破坏），并记 warning 使调用方可见；
        未渲染/headless 时仍写真实 stdout（保持 useStdout 语义）。
        """
        if not data:
            return
        try:
            if self._render_running:
                _logger.warning(
                    "useStdout().write 在 TUI 渲染期间调用，已重定向到 stderr；"
                    "请改用 useStderr 或结构化输出",
                )
                target = getattr(self, "_stderr_stream", sys.__stderr__)
            else:
                target = self._ink_renderer.stream
            write = getattr(target, "write", None)
            if write is not None:
                write(data)
                flush = getattr(target, "flush", None)
                if flush is not None:
                    flush()
        except (OSError, ValueError):
            _logger.debug("useStdout().write 安全写失败", exc_info=True)

    # ── 公开访问器 ───────────────────────────────────

    @property
    def render_crashed(self) -> bool:
        return self._render_crashed.is_set()

    @property
    def exit_requested(self) -> bool:
        """是否已请求退出（useApp().exit 置位）。"""
        return self._exit_requested

    def request_exit(self, result=None) -> None:
        """请求退出（useApp().exit 触发）。

        官方 React Ink 语义：``exit()`` 以 undefined resolve；``exit(value)``
        以 value resolve ``waitUntilExit()``；``exit(error)`` 以 error reject。

        P3-2（渲染期死锁修复）：**渲染线程内**（组件渲染期调用 useApp().exit）
        仅置位 ``_exit_requested``、延迟到渲染循环本帧结束后退出——直接
        ``stop()`` 会 ``join(timeout=2.0)`` 自身（渲染线程）造成死锁；
        **非渲染线程**调用时同步 ``stop()``（幂等：render 线程未启动/已停止
        时安全返回）。

        Args:
            result: 退出结果（传给 ``waitUntilExit()``；Exception 实例将被
                reject）。
        """
        if result is not None:
            self._exit_result = result
        self._exit_requested = True
        if threading.current_thread() is self._render_thread:
            # 渲染线程内：仅置位 + 唤醒循环（下一帧退出）
            self._cmd_event.set()
            return
        self.stop()

    @property
    def exit_result(self):
        """退出结果（useApp().exit(value) 的 value；未传 → None）。"""
        return self._exit_result

    def clear_screen(self) -> None:
        """Ctrl+L：像终端尺寸变化一样全量重新渲染所有 TUI（2026-12-31 用户需求）。

        不再清空聊天内容（**不**调用 ``model.reset_display``）：置
        ``_force_repaint_pending`` → 渲染线程下一帧与「终端宽度变化」走同一
        路径——``reset(full=True)`` 清屏 + 全部文档行按当前宽度整篇重写（历史
        消息全部重新上屏，含聊天区 / 浮窗 / 下屏 / 全屏视图 / 子代理面板等
        所有 TUI 内容），同时通知 ``useWindowSize`` 订阅者重渲染并 resync
        输出历史的内容行基线。用于屏幕被外部输出打乱 / 终端显示错乱时把全部
        TUI 重新画一遍；会话消息内存与显示内容均保留。

        ★ 2026-10-23（game_loop 单次调用）：请求统一收敛到 render 线程的
        **下一帧单次调用内**（``_force_repaint_pending`` 由
        ``_render_frame_impl`` 消费）——非渲染线程不直接改模型 / 写终端 /
        渲染帧。仅 render 线程未运行（suspend 期间）保留同步例外路径：此时
        没有 game_loop 可用，交互工具仍需要立即重绘。
        """
        self._force_repaint_pending = True
        self._dirty = True
        self._idle_ok = False
        self._bottom_redraw_requested.set()
        self._cmd_event.set()
        if threading.current_thread() is self._render_thread:
            # 渲染线程内（INPUT 阶段回调）：交给本帧 RENDER 阶段统一执行，
            # 不重入调和/渲染（避免嵌套帧与 router 替换）。
            return
        if self._render_running:
            # 等下一帧完成全量重渲染（正常 ≤1/60s；慢帧按超时降级，不永久阻塞）。
            self._await_frame_advance(1, timeout=2.0)
            return
        # 例外（render 线程未运行）：无 game_loop 驱动，同步渲染一帧。
        try:
            # 显式渲染请求 → 禁用空闲帧复用
            self._idle_ok = False
            self._render_frame()
        except Exception:
            # ★ P2-1（review 方向）：渲染失败后补置 ``_dirty``——渲染线程
            #   恒定 60Hz（下一拍必渲染），补置脏标记保持等待方语义一致
            #   （配合 _drain_queue 既有指数退避防刷屏）。
            self._dirty = True
            _logger.debug("clear_screen 全量重渲染异常", exc_info=True)

    def _apply_pending_clear(self) -> None:
        """帧内消费清屏请求：重置模型显示 + 终端全帧清屏（幂等）。

        调用时机：``_render_frame_impl`` 开头（render 线程单次调用内；消费
        ``request_clear`` 置位的 ``_clear_pending``）。Ctrl+L 不走本路径——
        它走 ``_force_repaint_pending``（保留内容的全量重渲染，见
        ``clear_screen``）。
        """
        if not getattr(self, "_clear_pending", False):
            return
        self._clear_pending = False
        if self._model is not None:
            try:
                self._model.reset_display()
            except Exception:
                _logger.debug("清屏 reset_display 异常", exc_info=True)
        try:
            self._ink_renderer.full_clear()
        except Exception:
            _logger.debug("清屏 full_clear 异常", exc_info=True)
        # 清屏后必须全量重建（禁用空闲帧复用）。
        self._idle_ok = False
        self._dirty = True

    def _await_frame_advance(self, count: int = 1, timeout: float = 2.0) -> bool:
        """等待 render 线程再完成 ``count`` 帧（不触发外部同步渲染）。

        供非渲染线程的「请求—等待下一帧」语义使用（``clear_screen`` 等）：
        只投递请求并等帧序号推进，渲染工作全部由 game_loop 单次调用完成。

        Returns:
            True — 目标帧已完成；False — 超时 / render 线程未运行。
        """
        thread = self._render_thread
        if thread is None or not thread.is_alive():
            return False
        event = threading.Event()
        with self._frame_seq_lock:
            target = self._frame_seq + max(1, int(count))
            self._frame_flush_waiters.append((target, event))
        # 唤醒渲染线程（若其正在节流等待）
        self._cmd_event.set()
        done = event.wait(timeout)
        if not done:
            with self._frame_seq_lock:
                self._frame_flush_waiters = [
                    w for w in self._frame_flush_waiters if w[1] is not event
                ]
        return done

    # ── deferred 命令（跨线程安全） ─────────────────

    def _swap_deferred(self) -> list:
        """原子取出并清空未应用命令（跨线程安全；返回新列表）。

        渲染线程 APPLY 阶段与 flush/suspend 的兜底清理可能并发访问
        ``_deferred_commands``——统一经 ``_deferred_lock`` 做整体 swap，避免
        一边遍历一边被另一线程替换（丢命令 / 重复应用）。
        """
        lock = getattr(self, "_deferred_lock", None)
        if lock is None:
            deferred = list(getattr(self, "_deferred_commands", None) or [])
            self._deferred_commands = []
            return deferred
        with lock:
            deferred = list(getattr(self, "_deferred_commands", None) or [])
            self._deferred_commands = []
        return deferred

    def _prepend_deferred(self, commands: list) -> None:
        """把命令前插到 deferred 队列（保持相对顺序；跨线程安全）。"""
        if not commands:
            return
        lock = getattr(self, "_deferred_lock", None)
        if lock is None:
            self._deferred_commands = list(commands) + list(
                getattr(self, "_deferred_commands", None) or []
            )
            return
        with lock:
            self._deferred_commands = list(commands) + list(
                getattr(self, "_deferred_commands", None) or []
            )

    def _has_deferred(self) -> bool:
        """是否存在未应用命令（跨线程安全读取）。"""
        lock = getattr(self, "_deferred_lock", None)
        if lock is None:
            return bool(getattr(self, "_deferred_commands", None))
        with lock:
            return bool(getattr(self, "_deferred_commands", None))

    def request_clear(self) -> None:
        """请求全帧清屏重绘（useApp().clear 触发）。

        非全屏模型无 DECSTBM 清屏——实现为**先清屏再强制全量重绘**：
        ``full_clear()`` 写入 ``clear_screen()``（``\\033[2J\\033[H``）并重置
        渲染状态 → 下一帧从空文档全量写入。修复前仅 ``reset()``（置 prev=None）
        不清屏——新帧比旧文档短时旧行残留在可见区。

        ★ 2026-10-23（game_loop 单次调用）：清屏动作统一置
        ``_clear_pending``，由下一帧（或 render 线程未运行时的同步例外路径）
        在帧内执行，不在调用线程直接写终端。
        """
        self._clear_pending = True
        self.request_bottom_redraw()

    def is_render_running(self) -> bool:
        return self._render_running

    def set_panel_refresh_callback(self, callback: Callable[[], None] | None) -> None:
        self._panel_refresh_cb = callback

    def request_bottom_redraw(self) -> None:
        self._bottom_redraw_requested.set()
        self._dirty = True
        self._cmd_event.set()
        # ★ render 线程停止时（suspend 期间交互工具如 user_select），
        #   同步渲染一帧使补全弹窗立即可见——否则模型更新无人渲染。
        #   方向1（suspend 同步渲染竞态修复）：同步渲染路径与 _drain_queue
        #   共用 _try_acquire_output_lock（同一 output lock）——避免 suspend
        #   期间同步渲染与外部输出竞争撕裂；locked=False（锁超时）时跳过
        #   并记 debug（弹窗显示延迟一帧可接受，与 _drain_queue 超时跳过一致）。
        #   ★ P3-20 竞态窗口说明（review 方向，2026-08-19 修正表述；
        #   ★ 2026-10-23 再修正）：``not self._render_running`` 检查与同步渲染
        #   之间存在竞态窗口——render 线程可能恰在检查后启动。**当前实现下
        #   该窗口不再造成并发写 stream**：两条路径都经 ``_render_frame`` 内的
        #   ``_render_lock``（可重入）串行化整帧执行（含调和/绘制/写流），
        #   output lock 另负责串行化「同步帧 + DRAIN 阶段」与外部写入方。
        #   历史注释「彻底消除需独立渲染互斥（未来方向）」已过时——该互斥
        #   已由 ``_render_lock`` 落地。
        if not self._render_running:
            with self._output_lock(
                name="ink_session.sync_render",
                timeout=self._config.drain_lock_timeout,
            ) as locked:
                if not locked:
                    _logger.debug("request_bottom_redraw 同步渲染跳过（输出锁不可用）")
                    return
                try:
                    # 同步渲染为显式请求（重绘请求）→ 禁用空闲帧复用
                    self._idle_ok = False
                    self._render_frame()
                except Exception:
                    _logger.debug("request_bottom_redraw 同步渲染异常", exc_info=True)

    def flush_input_router(self, timeout: float = 2.0) -> bool:
        """同步等待渲染线程完成「当前调用之后」状态的帧（input router 已更新）。

        ★ 2026-08-19（editmsg「很多上文时按回车不能编辑对应消息」根因修复）：
        模态弹窗（EditMsgSelectPopup / UserSelectPopup 等）清理后，渲染线程
        发布**新 input router** 前存在窗口——旧 router（含已卸载弹窗的
        ``SelectInput`` use_input handler + ``use_modal`` 吞噬）仍会把用户的
        Enter **消费掉**（router 返回 True → InputDispatcher 跳过 ``_enter()``
        → prefill 不提交 →「按回车没反应，要再按一次」）。窗口时长 =
        清理时刻 → 渲染线程完成下一帧（60Hz 节流 + 帧耗时——大量上文重放
        时一帧 100ms~1s+）——「很多上文时大概率复现，1 条消息快速连按也
        会命中」。

        本方法阻塞等待渲染线程完成两帧（``_frame_seq + 2``）后返回，保证
        调用方此前的模型清理（如 ``model.editmsg_select`` 重置、
        ``bottom_view`` 复位）已被至少一帧渲染消费——新 router 不再含弹窗
        hooks，用户的 Enter 走正常 ``_enter()`` 提交路径。

        等两帧（而非一帧）的原因：调用时渲染线程可能正在渲染「读到清理前
        模型」的旧帧（该帧发布的 router 仍含弹窗 hooks，早退会误判完成）；
        再等一帧确保读到清理后状态。

        ★ W5 加固（慢渲染自适应，2026-08-19）：固定 2s 超时在慢渲染场景
        （一帧 >1s，大量上文 clear+display 重放）下会过早降级（两帧 >2s →
        返回 False → 旧 router 残留 → 用户 Enter 仍被吞）。改为**分段等待 +
        进展续期**：每段 0.5s；段末检查进展——**帧号推进 或 帧执行中
        （``_frame_active``）**则续期软超时继续等；无进展最多等满
        ``timeout``；总时长硬上限 ``max(timeout, _ROUTER_FLUSH_HARD_CEILING)``
        （渲染线程真挂起时不死锁调用方）。

        ★ 单帧耗时无上界（2026-08-19）：超长单帧执行期间帧号不推进（帧号
        仅在帧完成时递增）——``_frame_active`` 信号保证「正在渲染」被视作
        有进展（每帧执行多久都可以），不因慢帧误降级。

        Args:
            timeout: 软超时（秒）——无进展时的最长等待；有进展时按段续期，
                受硬上限（``max(timeout, 60)``）约束。

        Returns:
            True — 目标帧已完成（新 router 已发布）；
            False — 超时（渲染线程未完成两帧/已挂起）。
        """
        if not self._render_running:
            # render 线程未运行（suspend 等）：request_bottom_redraw 内部
            # 同步渲染一帧（router 随 reconciler.render 发布）——无需等待。
            self.request_bottom_redraw()
            return True
        # ★ P1 修复（渲染线程重入）：render 线程的 INPUT/RENDER 阶段内调用
        #   本方法时，RLock 可重入，会嵌套执行 _render_frame（调和/布局/绘制
        #   中途再次进入），破坏 fiber/渲染器状态。这里只请求下一帧，返回
        #   False 表示“本次调用未能同步完成”（调用方应按异步语义处理）。
        if threading.current_thread() is self._render_thread:
            self._dirty = True
            self._bottom_redraw_requested.set()
            self._cmd_event.set()
            _logger.warning("flush_input_router 在渲染线程内调用，改为请求下一帧")
            return False
        # ★ 2026-10-23（game_loop 单次调用）：不再由调用线程主动渲染一帧
        #   ——渲染只允许由 render 线程的每拍单次调用完成。这里只投递重绘
        #   请求并等待帧序号推进（目标 2 帧：避免等到「清理前模型」的旧帧）。
        ev = threading.Event()
        with self._frame_seq_lock:
            target = self._frame_seq + 2
            base_seq = self._frame_seq
            self._frame_flush_waiters.append((target, ev))
        # 唤醒渲染线程（置脏 + 命令事件）——恒定 60Hz 节拍下渲染线程按
        # 下一拍完成目标帧（≤1/60s），不再提前执行。
        self._bottom_redraw_requested.set()
        self._dirty = True
        self._cmd_event.set()
        now = time.monotonic()
        soft_deadline = now + timeout
        hard_deadline = now + max(timeout, _ROUTER_FLUSH_HARD_CEILING)
        while True:
            limit = min(soft_deadline, hard_deadline)
            remain = limit - time.monotonic()
            if remain <= 0:
                break
            if ev.wait(min(0.5, remain)):
                return True
            # 段末检查进展：帧号推进 或 帧执行中（超长单帧——帧号仅在帧
            # 完成时递增，帧内执行多久都视作有进展）→ 慢渲染场景续期软
            # 超时（硬上限内继续等）；无进展 → 可能是线程挂起，按软超时
            # 继续分段等。
            with self._frame_seq_lock:
                cur = self._frame_seq
            if cur > base_seq or self._frame_active:
                base_seq = cur
                soft_deadline = time.monotonic() + timeout
        # 超时：移除 waiter（防列表增长；事件无人等待，唤醒无害但清理干净）
        with self._frame_seq_lock:
            self._frame_flush_waiters = [
                w for w in self._frame_flush_waiters if w[1] is not ev
            ]
        _logger.warning(
            "flush_input_router 等待渲染帧超时——旧 router 可能短暂残留，"
            "弹窗后首次 Enter 可能被吞",
        )
        return False

    def _advance_frame_seq(self) -> None:
        """帧序号递增并唤醒达到目标的 flush 等待者（渲染线程调用）。

        由 ``_render_frame`` 末尾调用——reconciler.render 已发布本帧的
        input router，达到 ``target <= _frame_seq`` 的等待者可以安全返回。
        """
        with self._frame_seq_lock:
            self._frame_seq += 1
            seq = self._frame_seq
            ready = [w for w in self._frame_flush_waiters if w[0] <= seq]
            if ready:
                self._frame_flush_waiters = [
                    w for w in self._frame_flush_waiters if w[0] > seq
                ]
        for _target, ev in ready:
            ev.set()

    # ── React Ink v6 hooks 回调（useCursor / useApp 扩展） ──

    def _set_ink_cursor_position(self, position) -> None:
        """useCursor().setCursorPosition：定位终端光标（相对 Ink 输出）。

        position 为 ``{"x": int, "y": int}``（0-based 列/行）——直接调用
        InkRenderer 光标定位（1-based 转换）。None 隐藏光标（简化：重置到
        文档底部——当前框架无 IME 组合光标隐藏协议，文档注明差异）。
        """
        if position is None:
            return
        try:
            col = int(position.get("x", 0))
            row = int(position.get("y", 0))
            self._ink_renderer.place_cursor(max(1, row + 1), max(1, col + 1))
        except Exception:
            _logger.debug("set_ink_cursor_position 异常", exc_info=True)

    def _wait_render_flush(self):
        """useApp().waitUntilRenderFlush：等待渲染 flush 的 awaitable。

        当前渲染模型为同步渲染线程处理命令队列——返回协程：等待队列排空
        且无脏标记（渲染完成）后返回。

        ★ 单帧耗时无上界（2026-08-19）：原固定 5s 死线在慢渲染场景（超长
        单帧 >5s，大量上文 markdown 重放）下会提前返回——调用方误以为渲染
        已完成。改为自适应等待：
          - 完成（队列排空 + 无脏标记 + **无帧执行中**——渲染线程时序为
            DRAIN 取空队列 → 清 ``_dirty`` → ``_render_frame`` 执行，若只判
            前两者会在帧执行中提前返回假阳性）或渲染线程停止 → 立即返回；
          - 帧号推进 或 帧执行中（``_frame_active``）= 有进展 → 续期软超时
            （``_RENDER_FLUSH_SOFT_TIMEOUT``，每帧执行多久都可以）；
          - 无进展超软超时 / 达硬上限（``_RENDER_FLUSH_HARD_TIMEOUT``，
            真挂起防护）→ 降级返回（记 warning，与 flush_input_router /
            _join_render_thread 同族降级日志对齐）。
        """
        async def _waiter():
            import asyncio
            try:
                import time as _t
                soft_deadline = _t.monotonic() + _RENDER_FLUSH_SOFT_TIMEOUT
                hard_deadline = _t.monotonic() + _RENDER_FLUSH_HARD_TIMEOUT
                last_seq = self._frame_seq
                while True:
                    if (
                        self._cmd_queue.empty()
                        and not self._dirty
                        and not self._frame_active
                    ) or not self._render_running:
                        return
                    thread = self._render_thread
                    if thread is None or not thread.is_alive():
                        return
                    now = _t.monotonic()
                    if now >= min(soft_deadline, hard_deadline):
                        reason = (
                            "硬上限（渲染线程可能挂起）"
                            if now >= hard_deadline
                            else "无进展软超时"
                        )
                        _logger.warning(
                            "wait_render_flush 降级返回（%s）：seq=%d queue_empty=%s "
                            "dirty=%s frame_active=%s",
                            reason, self._frame_seq,
                            self._cmd_queue.empty(), self._dirty,
                            self._frame_active,
                        )
                        return
                    await asyncio.sleep(0.01)
                    with self._frame_seq_lock:
                        cur = self._frame_seq
                    if cur != last_seq or self._frame_active:
                        last_seq = cur
                        soft_deadline = _t.monotonic() + _RENDER_FLUSH_SOFT_TIMEOUT
            except Exception:
                _logger.debug("wait_render_flush 异常", exc_info=True)
        return _waiter()

    def _join_render_thread(self, *, hard_timeout: float | None = None) -> bool:
        """自适应等待渲染线程退出（stop/suspend/resume 共用）。

        ★ 单帧耗时无上界（2026-08-19）：原固定 join(timeout=2.0) 在渲染
        线程执行超长单帧（>2s）时误判「卡住」→ 强制清理与仍在写 stream
        的渲染线程并发（输出撕裂）/ resume 强启新线程（双线程双写终端）。
        改为分段 join（每段 0.2s）：线程活着且未达硬上限就一直等——线程
        正在执行慢帧（无论多久）终会退出；硬上限（真挂起，如 PTY 缓冲区
        满 write 永久阻塞）触达时放弃并返回 False（调用方按既有降级语义
        处理）。每段重读 ``self._render_thread``——崩溃恢复重启新线程
        （BUG-T9）时自动跟随 join 新线程。

        Args:
            hard_timeout: 硬上限秒数；None 用 ``_JOIN_RENDER_HARD_TIMEOUT``。

        Returns:
            True — 线程已退出（或本就无线程）；
            False — 达硬上限放弃（线程可能仍在运行）。
        """
        if hard_timeout is None:
            hard_timeout = _JOIN_RENDER_HARD_TIMEOUT
        deadline = time.monotonic() + hard_timeout
        while True:
            thread = self._render_thread
            if thread is None or not thread.is_alive():
                return True
            thread.join(timeout=0.2)
            if not thread.is_alive():
                return True
            if time.monotonic() >= deadline:
                _logger.warning(
                    "等待 render 线程退出超时（硬上限 %.0fs，版本=%d），放弃等待",
                    hard_timeout, self._render_version,
                )
                return False

    def _suspend_terminal(self, callback=None):
        """useApp().suspendTerminal：终端挂起（近似）。

        React Ink 语义：将终端交给子进程（editor/less/fzf），结束后恢复并
        全量重绘。当前框架无通用挂起协议——callback 提供时同步执行并请求
        全量清屏重绘；无 callback 时返回 no-op 挂起对象（resume 同步请求
        重绘）。交互工具（user_select/editor）已有独立挂起流程，本方法为
        React Ink 生态组件提供近似入口。
        """
        if callback is not None:
            try:
                result = callback()
                import inspect as _i
                if _i.isawaitable(result):
                    # ★ 协程在本框架**唯一**的共享桥接事件循环上执行（见
                    #   ``src/api/_sync_bridge``）——替代「每次回调新建一条
                    #   事件循环再 close」的写法：既消除 ``get_event_loop()``
                    #   的线程绑定/弃用问题（原 BUG），也不再为每次回调复制
                    #   事件循环与绑定循环的资源（httpx.AsyncClient 等）。
                    # ★ 协程经注入的阻塞桥执行（生产装配注入 ``src.api._sync_bridge``
                    #   的共享事件循环桥）；未注入时用 ``asyncio.run`` 兜底——
                    #   框架不再 import API 层。
                    if self._blocking_runner is not None:
                        self._blocking_runner(result)
                    else:
                        import asyncio as _asyncio

                        _asyncio.run(result)
            except Exception:
                _logger.debug("suspend_terminal callback 异常", exc_info=True)
            self.request_clear()
            return None
        return {"resume": self.request_clear}

    # ── 输入更新（echo 回调） ─────────────────────────

    def update_input(self, text: str, cursor_pos: int = -1) -> None:
        """更新模型输入状态并请求重渲染（Input echo 回调）。"""
        if self._model is None:
            return
        self._model.input_text = text
        self._model.input_cursor = len(text) if cursor_pos < 0 else cursor_pos
        self._request_render()

    def _request_render(self) -> None:
        """请求下一帧渲染（标记脏 + 唤醒循环）。"""
        self._bottom_redraw_requested.set()
        self._dirty = True
        self._cmd_event.set()

    def _schedule_render(self) -> None:
        """hooks 状态更新回调：请求重渲染。"""
        self._request_render()

    # ── 生命周期 ─────────────────────────────────────

    def start(self) -> None:
        if self._render_running:
            _logger.warning("start() 被重复调用，render 线程仍在运行，跳过")
            return
        # ★ 2026-11-30（ui 渲染审查修复）：**单会话强制**——两个 InkSession
        #   同时 start 时，表现层数据表 / 应用侧活跃 consumer / 终端写入仍为
        #   进程级单例（见 docs/architecture/tui.md §7），并存会互相清屏、
        #   光标/输入路由串台，且静默 warning 不足以阻止错误使用。这里在
        #   启动第二个会话时显式拒绝（构造但未 start 的会话/独立 render()
        #   仍允许），把「部分支持」的隐性风险变为确定的行为契约。
        try:
            active = [
                session for session in _LIVE_SESSIONS
                if session is not self
                and getattr(session, "_render_running", False)
                and (
                    getattr(session, "_render_thread", None) is None
                    or session._render_thread.is_alive()
                )
            ]
        except Exception:
            active = []
        if active:
            raise RuntimeError(
                "检测到另一个活跃的 InkSession：本框架仅支持单会话并存"
                "（表现层数据表/活跃 consumer/终端写入为进程级单例）。"
                "请先停止已有会话（stop()）再启动新会话。"
            )
        if self._render_thread is not None:
            if self._render_thread.is_alive():
                _logger.warning("start() 被重复调用，render 线程仍在运行，跳过")
                return
            self._render_thread.join()
        # ★ P3（review）：复位 ``_exit_requested``——该标志由 useApp().exit /
        #   request_exit 置位后从不清除，渲染循环首帧即 ``break``；修复前
        #   start()/resume() 重启会话时旧标志残留 → 重启后首个渲染帧立刻
        #   自行终止（状态不一致）。
        self._exit_requested = False
        self._render_running = True
        # ★ 交互模式：进入 raw 模式（render() interactive=True 且 stdin 为 TTY
        #   时；termios 不可用/非 TTY 自动降级，不影响渲染循环）。
        raw_mode = getattr(self, "_raw_mode", None)
        if getattr(self, "_interactive", False) and raw_mode is not None:
            raw_mode.enable()
        # 请求首帧渲染：resume 后立即重绘（prev 已重置 → 全量写入）
        self._bottom_redraw_requested.set()
        self._dirty = True
        self._cmd_event.set()
        self._render_thread = threading.Thread(target=self._render, daemon=True)
        self._render_thread.start()

    def prepare_exit(self) -> None:
        """退出前刷出最后一帧（**保留 TUI 内容，不清屏**）。

        ★ 2026-10-20（用户需求：退出时在所有 TUI 内容下面一行打印
        「再见 / 恢复: python chat.py --load …」，不再清屏）：修复前这里调用
        ``InkRenderer.full_clear()``（``\\033[2J`` 清屏）——整屏 TUI 被抹掉，
        退出提示随之消失，只剩 ``Goodbye!`` 落在屏幕左上角。
        现在只 flush 最终帧；退出提示由 ``stop()``（渲染线程已 join）经
        ``InkRenderer.emit_exit_note`` 输出在 TUI 下方一行。
        """
        try:
            self._ink_renderer.flush()
        except Exception:
            _logger.debug("prepare_exit flush 异常", exc_info=True)

    def set_exit_note(self, text: str | None) -> None:
        """登记退出提示（``stop()`` 时输出在 TUI 内容下方一行，不清屏）。

        Args:
            text: 提示文本（「再见   恢复: python chat.py --load <sid>」等，
                可含 ANSI 样式）；None/空串表示不输出。

        ★ 幂等：重复登记以最后一次为准；输出后清空（``stop()`` 重复调用不会
        重复打印）。
        """
        note = text.strip() if isinstance(text, str) else ""
        self._exit_note = note or None

    def stop(self) -> None:
        # ★ P1 修复（自 join 死锁）：渲染线程内直接调用 stop() 会在
        #   _join_render_thread 中 join 自身（RuntimeError）。渲染线程内的
        #   退出路径应使用 request_exit()；这里仅置停止标志并唤醒循环，由
        #   渲染线程自然退出后由外部/生命周期完成清理。
        if threading.current_thread() is self._render_thread:
            _logger.warning("stop() 在渲染线程内调用，改为请求退出（避免自 join）")
            self._render_running = False
            self._cmd_event.set()
            return
        self._render_running = False
        # ★ 单帧耗时无上界（2026-08-19）：自适应 join——渲染线程正在执行
        #   超长单帧（>2s 的 markdown 重放等）时不再按固定 2s 误判「卡住」
        #   强制清理（与仍在写 stream 的线程并发 → 输出撕裂）。线程活着
        #   就等到它退出（每帧执行多久都可以）；仅真挂起时硬上限放弃。
        #   BUG-T9：崩溃恢复重启新线程——_join_render_thread 每段重读
        #   self._render_thread，自动跟随 join 新线程。
        joined = self._join_render_thread()
        if not joined:
            # 兜底：线程仍存活（真挂起）→ 记 warning 并排空队列（不无限等待）
            _logger.warning(
                "stop() 等待 render 线程超时（版本=%d），排空队列后退出",
                self._render_version,
            )
        # 重置渲染器状态（suspend/resume 路径：下次 start 全量重绘）。
        # ★ P2-4（review 方向）：join 超时（渲染线程仍存活）时**跳过渲染器
        #   suspend**——修复前超时后仍无条件执行 ``_ink_renderer.suspend()``
        #   + ``_drain_queue_safe()``：渲染线程若仍在写 stream 会与清理并发
        #   （输出撕裂/渲染状态错乱）。渲染器状态保留至线程真正退出（stop 后
        #   该线程/渲染器不再复用；确需重启走 start/resume 的 reset/full
        #   路径）。``_drain_queue_safe()`` 保留——排空队列为 stop 必要语义，
        #   队列操作线程安全（mutex 保护），不写 stream 无撕裂风险。
        if self._render_thread is None or not self._render_thread.is_alive():
            self._ink_renderer.suspend()
            # ★ 2026-10-22（用户需求：渲染期间隐藏光标）：退出时恢复光标可见
            #   ——渲染期间光标在写帧前统一隐藏、写完后由输入区决定是否显示；
            #   最后一帧若是无输入区的全屏视图（或帧写入后被异常打断），光标
            #   会保持隐藏并泄漏到 shell，用户终端里看不到光标。渲染线程已
            #   join（本分支），此处写入安全（不与渲染线程并发写 stream）。
            try:
                self._ink_renderer.set_cursor_visible(True)
            except Exception:
                _logger.debug("stop 恢复光标可见异常", exc_info=True)
        self._drain_queue_safe()
        # ★ 2026-10-20（用户需求）：退出提示输出在**全部 TUI 内容下方一行**，
        #   且不清屏。须在渲染线程 join 之后（本句之前）输出——否则渲染线程
        #   的下一帧会按旧布局重写该区域把提示覆盖掉。提示文本由宿主经
        #   ``set_exit_note`` 登记（「再见   恢复: python chat.py --load <sid>」），
        #   输出后清空（stop 幂等不重复打印）。
        note = getattr(self, "_exit_note", None)
        if note:
            self._exit_note = None
            try:
                self._ink_renderer.emit_exit_note(note)
            except Exception:
                _logger.debug("退出提示输出异常", exc_info=True)
        # ★ 架构改进方向 C：stop 时注销本会话的 SIGWINCH 回调——释放回调
        #   注册表对会话实例的强引用（修复前回调从不注销，stop 后会话对象
        #   仍被全局注册表持有；重复 assemble 时旧会话回调仍被触发）。
        #   幂等：未注册/已注销时无操作。stop 后再次 start 会经装配层重新
        #   注册（InkSession 生命周期为「装配注册一次，stop 注销」）。
        try:
            unregister = self._sigwinch_unregister
            if unregister is not None:
                unregister(self)
        except Exception:
            _logger.debug("stop 注销 SIGWINCH 回调异常", exc_info=True)
        # ★ 终端能力还原：退出 raw 模式 + 关闭备用屏/括号粘贴/鼠标上报
        #   （幂等；未启用时无操作）——终端交还调用方时状态干净。
        raw_mode = getattr(self, "_raw_mode", None)
        if raw_mode is not None:
            raw_mode.disable()
        self.exit_terminal_modes()
        # 系统监控后台线程（darwin/windows 无 psutil 时启动）随会话停止——
        # 修复前 daemon 线程无停止入口，会话结束后仍持续起子进程采样。
        monitor = getattr(self, "_system_monitor", None)
        if monitor is not None:
            try:
                monitor.stop()
            except Exception:
                _logger.debug("系统监控停止异常", exc_info=True)
        # ★ 2026-10-20（用户需求：退出程序时把原来的终端标题还原）：本会话
        #   可能经 ``render(windowTitle=...)`` 改写过窗口标题——渲染线程已
        #   join、终端模式已还原后写回原标题（``CHAT_TERMINAL_TITLE`` 指定值，
        #   否则清空让终端回退自身默认标题）。幂等：应用主入口 / atexit 再次
        #   调用时不会重复写。
        try:
            from .._window_title import restore_terminal_title

            restore_terminal_title()
        except Exception:
            _logger.debug("还原终端窗口标题异常", exc_info=True)

    def flush(self, timeout: float | None = 5.0, hard_timeout: float | None = None) -> None:
        """等待队列处理完成。

        超时后若渲染线程仍存活（仅消费慢，非崩溃/停止），继续等待队列排空
        而非丢弃——修复前超时即 ``_drain_queue_safe()`` 丢弃队列中未消费命令
        （含 reasoning/content），长任务大量工具输出积压时 flush 超时 → 后几轮
        思考/回答命令被丢弃（工具卡因 CRITICAL 阻塞语义不丢），视觉上「只显示
        工具调用」。渲染线程存活则持续消费，等待直至排空；仅当渲染线程停止
        （``_render_running=False`` / 线程退出）才丢弃兜底，避免无限等待。

        Args:
            timeout: 无进展软超时（秒）——渲染线程仍存活时的分段等待上限。
            hard_timeout: 总硬上限（秒）。None 时用 ``_FLUSH_HARD_CEILING``
                （60s）；``suspend()`` 等会阻塞交互的调用方传更短值（修复前
                挂起路径最长可阻塞 60s → user_select/外部编辑器无响应）。
        """
        if self._render_thread is None or not self._render_thread.is_alive():
            self._drain_queue_safe()
            return
        # ★ P1-1（review 方向）：daemon=True——修复前 ``daemon=False`` 泄漏
        #   非 daemon 线程：flush 超时后 ``_drain_queue_safe(keep_content=True)``
        #   保留内容命令不消费、不 task_done → ``unfinished_tasks`` 永不归零 →
        #   本线程永远阻塞在 ``queue.join()``，进程退出时挂起。daemon=True 后
        #   进程退出不等待本线程（渲染线程停止时 ``_drain_queue_safe`` 兜底
        #   已清理队列；线程随进程退出自然终止，无资源泄漏）。flush() 其余
        #   创建线程处（start/resume/崩溃恢复）均已 daemon=True，仅此一处遗漏。
        def _drain_done() -> None:
            """等待命令队列 + deferred 命令全部应用完成。

            ★ 2026-10-23（命令时间盒）：deferred 命令已 task_done 但未应用，
            仅 ``queue.join()`` 会提前返回——循环直到队列空、无 deferred、
            且 APPLY 阶段结束。
            """
            while True:
                self._cmd_queue.join()
                # ★ 2026-10-23（跨线程竞态修复）：deferred 读取经 _has_deferred
                #   加锁（flush 兜底线程与渲染线程并发访问）；DRAIN 阶段
                #   deferred 短暂在前插窗口内不在共享列表，该窗口同样视为
                #   「未排空」。
                if (
                    not self._has_deferred()
                    and not getattr(self, "_apply_in_progress", False)
                    and not getattr(self, "_drain_in_progress", False)
                ):
                    return
                time.sleep(0.002)

        drain_waiter = threading.Thread(target=_drain_done, daemon=True)
        drain_waiter.start()
        # ★ P1（review）：timeout 为 None/非正时用硬上限——修复前
        #   ``join(timeout=None)`` 无限等待（渲染线程停滞时调用方永久阻塞）。
        wait_timeout = timeout if (timeout is not None and timeout > 0) else _FLUSH_HARD_CEILING
        drain_waiter.join(timeout=wait_timeout)
        if drain_waiter.is_alive():
            # ★ 修复（长任务思考/回答丢失）：超时后渲染线程存活则继续等待排空
            #   （每次 1s 轮询），仅当渲染线程停止（_render_running=False 或
            #   线程退出）才丢弃剩余命令兜底——避免超时即丢内容命令。
            #   ★ P1（review）：增加总时长硬上限——修复前该 ``while`` 无时间
            #   上界（渲染线程存活但停滞时，如输出锁被外部长期占用致每帧
            #   ``locked=False`` 跳过消费，或渲染线程阻塞在慢 I/O），调用方
            #   （可能是事件循环/退出流程）永久挂起；其它等待方
            #   （``_ROUTER_FLUSH_HARD_CEILING``/``_RENDER_FLUSH_HARD_TIMEOUT``/
            #   ``_JOIN_RENDER_HARD_TIMEOUT``）均有硬上限，本处是唯一缺口。
            hard_limit = (
                hard_timeout
                if (hard_timeout is not None and hard_timeout > 0)
                else _FLUSH_HARD_CEILING
            )
            hard_deadline = time.monotonic() + max(wait_timeout, hard_limit)
            while (
                drain_waiter.is_alive()
                and self._render_running
                and self._render_thread is not None
                and self._render_thread.is_alive()
            ):
                # ★ 2026-10-23（硬上限响应性）：按「剩余时间」分段 join（最长
                #   0.2s）——原固定 1s 让命中硬上限时仍多等近 1s（suspend 等
                #   交互路径可感知）。
                remain = hard_deadline - time.monotonic()
                if remain <= 0:
                    break
                drain_waiter.join(timeout=min(0.2, remain))
                if time.monotonic() >= hard_deadline:
                    _logger.warning(
                        "flush 排队排空超过硬上限 %.1fs，降级丢弃未消费命令",
                        max(wait_timeout, hard_limit),
                    )
                    break
            if drain_waiter.is_alive():
                # ★ 2026-08-15（短内容丢失修复）：flush 超时兜底丢弃时保留
                #   内容命令（思考/回答/工具卡）——修复前超时即丢弃队列中
                #   未消费的 reasoning/content，长任务/渲染暂停后短内容丢失。
                self._drain_queue_safe(keep_content=True)
                drain_waiter.join(timeout=1.0)

    def suspend(self) -> None:
        """暂停渲染（供交互工具独占终端）。

        先 flush 提交 live 区，再停止 render 线程并重置渲染器状态，
        使工具独占终端（非全屏模型：文档已是 scrollback 行，无 DECSTBM）。

        suspend 后交互工具（user_select）经 request_bottom_redraw 触发
        **同步渲染**（render 线程已停）显示补全弹窗——光标先定位到终端底部，
        使同步渲染从干净位置开始。
        """
        try:
            # ★ 2026-10-23（交互工具响应性修复）：suspend 会阻塞交互工具
            #   （user_select / 外部编辑器）的进入——使用短上限（软 2s / 硬 5s），
            #   不再沿用 flush 默认的 60s 硬上限（渲染线程停滞时交互工具
            #   最长无响应 60s）。
            self.flush(timeout=2.0, hard_timeout=5.0)
        except Exception:
            _logger.debug("suspend flush 异常", exc_info=True)
        self._render_running = False
        # ★ 单帧耗时无上界（2026-08-19）：自适应 join（原固定 2s+2s——渲染
        #   线程执行超长单帧时被误判卡住，强制清理与仍在写 stream 的线程
        #   并发 → 让出终端后输出撕裂）。真挂起时硬上限放弃 + warning。
        joined = self._join_render_thread()
        if not joined:
            _logger.warning(
                "suspend() render 线程等待超时仍存活（版本=%d），强制继续清理",
                self._render_version,
            )
        self._ink_renderer.suspend()
        # ★ 2026-10-22（用户需求：渲染期间隐藏光标）：交还终端前恢复光标可见
        #   ——渲染期间光标在写帧前隐藏、写完后由输入区决定是否显示；挂起时
        #   最后一帧可能无输入区（全屏视图）而保持隐藏，交互工具/子进程继承
        #   隐藏光标后用户看不到光标。仅在渲染线程确认退出后写入（joined），
        #   避免与仍在写 stream 的线程并发。
        if joined:
            try:
                self._ink_renderer.set_cursor_visible(True)
            except Exception:
                _logger.debug("suspend 恢复光标可见异常", exc_info=True)
        # ★ 终端交还：交互工具/子进程独占终端前还原 raw 模式与终端模式
        #   （备用屏/括号粘贴/鼠标）——子进程继承干净终端；resume() 重新进入。
        raw_mode = getattr(self, "_raw_mode", None)
        if raw_mode is not None:
            raw_mode.disable()
        self.exit_terminal_modes()
        # ★ 2026-08-15（短内容丢失修复）：suspend 清空队列时**保留内容命令**
        #   （思考/回答/工具卡等）——模型在交互工具挂起期间输出的短内容命令
        #   不丢弃，resume 后渲染线程处理显示（修复前无条件丢弃 → 偶发丢失）。
        self._drain_queue_safe(keep_content=True)
        # 定位光标到终端底部：交互工具同步渲染弹窗的起点
        # ★ P3（review）：经 InkRenderer 公开 API（``goto_bottom``）——修复前
        #   跨对象直写私有成员 ``_ink_renderer._stream``。
        try:
            _, h = self._width_cache.get_dimensions()
            self._ink_renderer.goto_bottom(max(1, h))
        except Exception:
            _logger.debug("suspend 光标定位异常", exc_info=True)

    def resume(self) -> None:
        """恢复渲染：保持渲染器布局记账并立即增量渲染一帧。"""
        if self._render_running:
            return
        # ★ P2-3（review 方向）：resume 前检查旧线程是否已退出——修复前
        #   无条件覆盖 ``_render_thread``：suspend() join 超时旧线程仍存活时
        #   直接启动新线程 → 两个渲染线程并发（双写终端）。仍存活则先
        #   join(timeout=...) 等待确认退出（suspend 已置 ``_render_running=
        #   False``，旧线程解除阻塞后自然退出）；二次等待仍存活记 warning 并
        #   强制启动新线程（resume 必须恢复渲染，输出锁互斥防撕裂，旧线程
        #   终将退出）。
        if self._render_thread is not None and self._render_thread.is_alive():
            _logger.warning(
                "resume() 旧 render 线程仍存活（版本=%d），先等待其退出",
                self._render_version,
            )
            # ★ 单帧耗时无上界（2026-08-19）：自适应 join（原固定 2s——超长
            #   单帧误判 → 强启新线程 → 双渲染线程并发双写终端）。真挂起时
            #   硬上限放弃后才强制启动新线程。
            joined = self._join_render_thread()
            if not joined:
                _logger.warning(
                    "resume() 旧 render 线程等待超时仍存活（版本=%d），强制启动新线程",
                    self._render_version,
                )
        self._render_running = True
        # ★ P3（review）：复位 ``_exit_requested``（同 start()）——修复前
        #   exit 后 resume 重启会话时首帧即退出。
        self._exit_requested = False
        # ★ 2026-10-20（resume 重复渲染修复）：**不再 reset 渲染器**——
        #   suspend 已保留最后一帧/物理缓冲/光标记账（见 InkRenderer.suspend
        #   docstring）。修复前此处软重置（空帧 prev + cursor_row=1）：resume
        #   后首帧把整篇文档当成「首次写入」从终端底部追加，文档矮于屏幕时
        #   旧帧只被推出 doc_h-1 行 → 屏幕上同时出现两份 UI、scrollback 被
        #   重复写入（user_select / 外部编辑器返回后必现）。保持 prev 后，
        #   suspend 期间的同步渲染与 resume 首帧一律增量 diff，只重写变化行。
        # ★ 终端能力恢复（suspend 已还原）：raw 模式 + 备用屏/括号粘贴/鼠标
        raw_mode = getattr(self, "_raw_mode", None)
        if getattr(self, "_interactive", False) and raw_mode is not None:
            raw_mode.enable()
        self._apply_requested_modes()
        # 立即渲染一帧（从当前位置重绘文档）
        try:
            # 恢复渲染为显式请求 → 禁用空闲帧复用（模型可能在挂起期间变更）
            self._idle_ok = False
            self._render_frame()
        except Exception:
            _logger.debug("resume 立即渲染异常", exc_info=True)
        self._render_thread = threading.Thread(target=self._render, daemon=True)
        self._render_thread.start()

    def ensure_cursor_upper(self) -> None:
        """非全屏模型无 DECSTBM：no-op（保留 API 兼容）。"""
        pass

    # ── 渲染循环 ─────────────────────────────────────

    def _render(self) -> None:
        entry_version = self._render_version
        # ★ 2026-10-20（用户需求：60Hz 节拍）：Windows/Cygwin 申请 1ms 定时器
        #   分辨率——默认 15.6ms 粒度无法表达 16.67ms 的 60Hz 帧间隔。按渲染
        #   线程标识申请（崩溃恢复新线程会重新申请），线程退出时释放。
        _acquire_high_resolution_timer()
        # ★ PERF-8（防忙循环）：下次允许唤醒的时刻（monotonic）——subagent
        #   执行工具期间高频命令（ToolCountInc/DecCmd、SUBAGENT_FRAME、
        #   ParseInfoCmd 等）持续 ``_cmd_event.set()``：原 ``_cmd_event.wait
        #   (timeout=0.1)`` 被 set 立即唤醒 → 渲染循环失去 60Hz 节流变成
        #   忙循环（每轮循环固定开销 × 高频唤醒 → CPU 100%，实测 5ms 事件
        #   频率下 174Hz/27% CPU）。修复：节流时刻跨循环持久，wait 即使被
        #   唤醒也等到 ``next_loop``——高频命令在队列中堆积，每
        #   render_interval 一轮全量排空（无批处理长度上限），渲染循环稳定
        #   60Hz；用户输入/关键命令仍经 ``_drain_queue`` 每轮处理（延迟
        #   ≤ render_interval，与空闲 60Hz 行为一致）。
        next_loop: float = time.monotonic()
        # ★ 多会话隔离（P0 架构修复）：渲染线程整个生命周期激活本会话的
        #   HookContext——INPUT 阶段（_phase_process_input）的输入分发、
        #   use_input router 回调、key pressed 标志、焦点切换都发生在
        #   reconciler.render 之外，需要
        #   「当前上下文」是本会话（否则多会话下串台 / 落到默认上下文）。
        #   stub（``object.__new__(InkSession)`` 借用本方法的测试）无
        #   ``_hook_ctx`` → 跳过激活（走默认上下文，行为同旧）。
        _ctx = getattr(self, "_hook_ctx", None)
        if _ctx is not None:
            _hooks.push_context(_ctx)
        try:
            while self._render_running:
                # ── 节流等待（PERF-8 / 2026-10-23 去忙等）：等待到 next_loop ──
                # ★ 2026-10-23（去 1ms 忙等）：原实现尾段 ≤1ms 用
                #   ``while time.monotonic() < next_loop: pass`` 自旋，60Hz 下
                #   最高约 6% 单核常驻。改为纯 Event.wait（1ms 定时器分辨率
                #   已由 ``_acquire_high_resolution_timer`` 申请）；event 被
                #   高频命令唤醒时重新计算剩余时间继续等待，不忙循环。
                now = time.monotonic()
                while now < next_loop and self._render_running:
                    self._cmd_event.wait(timeout=next_loop - now)
                    self._cmd_event.clear()
                    now = time.monotonic()
                # ★ 2026-10-23（空闲自适应降频，默认关闭）：宿主静态预测为真
                #   时按 ``idle_render_interval`` 降频；输入/命令仍每拍处理。
                interval = self._config.render_interval
                if getattr(self._config, "idle_reduce_rate", False):
                    try:
                        if self._idle_static_now():
                            idle_interval = float(self._config.idle_render_interval)
                            interval = max(interval, idle_interval)
                    except Exception:
                        pass
                next_loop += interval
                # ★ 2026-10-23（慢帧不补跑）：起算时刻仅用于度量本帧耗时；
                #   若本帧耗时超过节拍，在下方 ``finally`` 里把节拍重新锚定到
                #   「帧结束 + 一个间隔」，避免连续补跑（补偿风暴）。
                frame_started = time.monotonic()
                try:
                    # 方向5（死代码清理）：返回值未使用——has_content 删除。
                    self._drain_queue()
                    # ★ 2026-10-23（慢帧可观测）：单帧耗时超过阈值时限频告警
                    #   （默认 0.5s，5s 内至多一条）——长帧会让输入处理推迟，
                    #   日志是定位「按键卡顿」的唯一线索。
                    frame_elapsed = time.monotonic() - frame_started
                    if frame_elapsed >= _SLOW_FRAME_WARN_SEC:
                        now_slow = time.monotonic()
                        last_slow = float(
                            getattr(self, "_last_slow_frame_log", 0.0) or 0.0
                        )
                        if now_slow - last_slow >= 5.0:
                            self._last_slow_frame_log = now_slow
                            _logger.warning(
                                "单帧耗时 %.3fs 超过阈值 %.2fs（输入处理被推迟；"
                                "队列=%d deferred=%s）",
                                frame_elapsed,
                                _SLOW_FRAME_WARN_SEC,
                                self._cmd_queue.qsize(),
                                self._has_deferred(),
                            )
                    self._cmd_event.clear()
                    # ★ 重绘请求未消费时保持唤醒（下一轮节流等待立即返回后仍
                    #   等到 ``next_loop``，帧率恒定 60Hz）。
                    if self._bottom_redraw_requested.is_set():
                        self._cmd_event.set()
                    # ★ BUG-39：稳定运行复位崩溃恢复计数——上次恢复后持续运行
                    #   超过阈值视为已稳定（偶发崩溃重新从头计数），防长时间
                    #   运行后 max_recover_attempts 耗尽导致 UI 永久冻结。
                    if self._recover_attempts > 0 and self._last_recover_time > 0:
                        if time.monotonic() - self._last_recover_time >= _RECOVER_STABLE_SECS:
                            self._recover_attempts = 0
                            self._last_recover_time = 0.0
                    # ★ P3-2：渲染线程内 request_exit 的延迟退出语义——
                    #   仅置位后本帧结束检查此处退出（stop 由外部线程调用或
                    #   自然结束；渲染线程自身不 join）。
                    #   ★ BUG-12：exit 路径渲染线程自置 ``_render_running=False``
                    #   ——request_exit 在渲染线程内不调用 stop（防 join 自身
                    #   死锁），若不置位则线程退出后 ``_render_running`` 恒 True，
                    #   ``start()`` 判 ``_render_running`` 为 True 直接 return →
                    #   无法重启（exit 语义下用户不应重启，但状态一致性应保持：
                    #   exit 后 stop()/start() 行为与「线程已停止」一致）。
                    if self._exit_requested:
                        self._render_running = False
                        break
                except Exception as exc:
                    if self._handle_render_crash(exc):
                        return
                    else:
                        break
                finally:
                    # ★ 2026-10-23（慢帧不补跑）：本帧耗时超过节拍时，下一拍
                    #   从「当前时刻 + 一个间隔」重新起算——否则 ``next_loop``
                    #   落在过去会让后续帧**连续无等待补跑**（0.5s 慢帧后约 30
                    #   帧连跑，CPU 100%、输入节奏被打乱）。慢帧后只等一个完整
                    #   间隔，不累积追帧。
                    if not self._render_running:
                        pass
                    else:
                        _now = time.monotonic()
                        if next_loop <= _now:
                            next_loop = _now + interval
        finally:
            if _ctx is not None:
                _hooks.pop_context()
            # ★ 2026-10-20（用户需求：60Hz 节拍）：渲染线程退出（stop /
            #   request_exit / 崩溃结束）时释放 1ms 定时器分辨率——覆盖
            #   render() 独立会话 unmount 不调用 stop() 的路径（幂等）。
            _release_high_resolution_timer()
            if self._render_version != entry_version:
                _logger.debug("render 线程版本已更新（新线程已启动），跳过排空")
            else:
                # ★ 2026-08-15（短内容丢失修复）：渲染线程退出时保留内容命令
                #   （思考/回答/工具卡等）——suspend 流程中 ``_render_thread.join()``
                #   等待本线程退出，若 finally 以 keep_content=False 排空，会丢弃
                #   suspend 清理刚保留的内容命令（模型输出短内容永久丢失）；统一
                #   保留，resume 后新线程处理显示。stop() 的排空仍会清空全部。
                dropped = self._drain_queue_safe(keep_content=True)
                _logger.debug("render 线程 finally 排空 %d 条命令", dropped)
                if dropped > 0:
                    self._write_emergency(
                        f"{ANSI_EMERGENCY_RED}[ChatUI] render 线程已终止，"
                        f"丢弃 {dropped} 条待处理命令{ANSI_EMERGENCY_RESET}\n",
                        stream="stderr",
                    )

    def _drain_queue(self) -> bool:
        """单帧处理：八阶段显式状态机（架构改进方向 E，2026-08-16）。

        阶段迁移：``SIGWINCH → INPUT → FRAME_TICKS → PANELS → SYSTEM_STATS
        → DRAIN_COMMANDS → APPLY → RENDER``（RENDER 为终态，返回本帧是否有
        命令变更）。各阶段职责与改动前完全一致（行为零变化）——仅将隐式
        顺序改写为显式阶段迁移（``RenderLoopPhase``），阶段可独立测试/
        扩展，未来插入新阶段（如崩溃恢复检查）不破坏既有流程。

        ★ 2026-10-23（用户需求：单次调用完成所有工作，像游戏引擎的
        game_loop）：本方法是 render 线程**每拍唯一一次**帧入口——一次调用
        内依次完成输入排空、全部 60Hz 帧驱动工作、面板刷新、系统采集、
        命令排空/应用、渲染与提交，不把任何阶段的工作留给另一次调用。

        设计要点（保留自重构前注释）：
          - 输出锁仅保护队列排空（DRAIN_COMMANDS 阶段）——命令应用（APPLY）
            与渲染（RENDER）在锁外执行：``_apply_commands`` 含 markdown
            全量渲染等耗时操作，持锁会阻塞其他写入方；渲染失败退避 sleep
            亦不持锁。
          - 锁不可用（DRAIN_COMMANDS 超时未获取）→ 跳过本帧（返回 False，
            不渲染），与旧行为一致。
          - 渲染互斥（``_render_lock``）已在 ``_render_frame`` 内串行化外部
            同步帧（仅 render 线程未运行时的例外路径——suspend 期间）。
        """
        phase = RenderLoopPhase.SIGWINCH
        commands: list = []
        changed = False
        while True:
            if phase is RenderLoopPhase.SIGWINCH:
                self._phase_process_sigwinch()
                phase = RenderLoopPhase.INPUT
            elif phase is RenderLoopPhase.INPUT:
                self._phase_process_input()
                phase = RenderLoopPhase.FRAME_TICKS
            elif phase is RenderLoopPhase.FRAME_TICKS:
                self._phase_run_frame_ticks()
                phase = RenderLoopPhase.PANELS
            elif phase is RenderLoopPhase.PANELS:
                self._phase_pre_update_panels()
                phase = RenderLoopPhase.SYSTEM_STATS
            elif phase is RenderLoopPhase.SYSTEM_STATS:
                self._update_system_stats()
                phase = RenderLoopPhase.DRAIN_COMMANDS
            elif phase is RenderLoopPhase.DRAIN_COMMANDS:
                commands, changed, locked = self._drain_commands_locked()
                if not locked:
                    return False  # 锁超时：跳过本帧（不渲染），与旧行为一致
                phase = RenderLoopPhase.APPLY
            elif phase is RenderLoopPhase.APPLY:
                # 锁外应用命令（review 方向）：apply_cmd 是纯模型状态变更
                # （AppModel），不直接写终端——移出输出锁避免 markdown 渲染
                # 等耗时操作持锁阻塞其他写入方。模型仅 render 线程修改
                # （push_cmd 只入队不应用），线程安全。
                if commands:
                    # 方向3（宽度源统一）：应用命令前刷新 model.width——committed
                    # 行（按 model.width wrap）与 live 行（按渲染宽度 wrap）同源，
                    # 避免 resize/首帧批次提交用陈旧宽度（_render_frame 中更新
                    # 发生在命令应用之后）。幂等：_render_frame 的
                    # ``model.width = width`` 保持。
                    if self._model is not None and hasattr(self._model, "width"):
                        try:
                            self._model.width = self._width_cache.get_width()
                        except Exception:
                            _logger.debug("应用命令前刷新 model.width 异常", exc_info=True)
                    # ★ P1 修复（命令应用与同步渲染竞态）：APPLY 与
                    #   _render_frame 共用 _render_lock（RLock）——外部线程
                    #   的 flush_input_router/request_bottom_redraw 同步渲染
                    #   不会在模型半更新时取帧。
                    _apply_lock = getattr(self, "_render_lock", None)
                    self._apply_in_progress = True
                    # ★ 2026-10-23（UnboundLocalError 防御）：先置空——修复前
                    #   ``_apply_commands`` 抛异常时 finally 后仍引用 ``deferred``
                    #   → UnboundLocalError 掩盖真实异常（渲染线程按崩溃恢复处理）。
                    deferred: list = []
                    try:
                        if _apply_lock is None:
                            deferred = self._apply_commands(commands, budget=_APPLY_FRAME_BUDGET)
                        else:
                            with _apply_lock:
                                deferred = self._apply_commands(commands, budget=_APPLY_FRAME_BUDGET)
                        # ★ 2026-10-23（flush 一致性）：前插必须发生在清除
                        #   ``_apply_in_progress`` **之前**——否则「命令已出队、尚未
                        #   进 deferred」的窗口会让 flush 误判已排空提前返回。
                        #   经 _prepend_deferred 在独立锁内前插（flush 超时兜底
                        #   线程可能并发清理）。
                        if deferred:
                            self._prepend_deferred(deferred)
                    finally:
                        self._apply_in_progress = False
                    # ★ BUG（2026-10-07 空闲帧复用引入）：命令即模型变更，必须
                    #   置脏——``_should_render`` 据此落位 ``_idle_ok=False``，
                    #   禁止本拍复用上一帧。修复前命令在 DRAIN_COMMANDS 阶段已
                    #   出队（``_should_reuse_idle_frame`` 的「队列非空」判据随之
                    #   失效）、``_dirty`` 又未被置位 → 静态状态下应用的单条命令
                    #   被陈旧帧吞掉（退出提示「再见 恢复: …」、通知等永不显示；
                    #   其余场景靠输入回显/系统统计的偶发置脏才延迟补渲）。
                    self._dirty = True
                phase = RenderLoopPhase.RENDER
            elif phase is RenderLoopPhase.RENDER:
                # 渲染与失败处理（锁外）：渲染失败退避 sleep 不持有输出锁
                # （修复前 sleep 在锁块内 → render_lock 阻塞其他写入方输出）。
                if self._should_render():
                    try:
                        self._render_frame()
                    except Exception:
                        # P3-16（设计说明）：无 boundary 异常端到端不触发崩溃
                        # 恢复——reconciler 层对无边界异常 re-raise 保留，但
                        # session 层在此吞掉仅记 warning：**单帧失败 + 60Hz
                        # 重试**（render 线程不崩溃不重启）。reconciler.
                        # _handle_render_crash 崩溃恢复仅服务 render 循环级异常
                        # （队列/输入/面板回调等）。
                        # P7（方向2）：持久性渲染异常从 60Hz 无限重试降为指数
                        # 退避（0.1→0.2→0.4→…→1.0 封顶，≤1Hz），日志刷屏缓解；
                        # 正常路径无 sleep（渲染帧率 60Hz 不降低）。
                        # 方向1（渲染失败帧不重试修复）：_should_render 已清
                        # _dirty，失败帧若不补置脏标记下一拍不会重试（仅退避
                        # 等待）——补置 _dirty = True，下一 60Hz 拍重试，配合
                        # 既有指数退避防刷屏（退避封顶 1s，不会无限重试）。
                        self._consecutive_render_failures += 1
                        delay = min(0.1 * 2 ** (self._consecutive_render_failures - 1), 1.0)
                        time.sleep(delay)
                        self._dirty = True
                        _logger.warning(
                            "渲染帧失败（连续 %d 次，退避 %.2fs）",
                            self._consecutive_render_failures,
                            delay,
                            exc_info=True,
                        )
                    else:
                        # 成功渲染 → 复位连续失败计数（P7 退避语义）
                        self._consecutive_render_failures = 0
                        # ★ render() debug 选项（官方 React Ink）：调试模式下
                        #   每渲染帧输出统计到 stderr（帧号/行数/队列积压），
                        #   便于观察渲染节奏与性能。非渲染帧（跳过）无输出。
                        if self._debug:
                            self._debug_log_frame()
                return changed

    def _debug_log_frame(self) -> None:
        """debug 模式帧统计输出（render() debug 选项）。

        渲染帧成功后将统计写入 stderr 流（``_stderr_stream``，render()
        stderr 选项注入；缺省 sys.__stderr__）：帧行数 + 队列积压 + 渲染
        失败计数。异常吞掉（debug 输出为观测辅助，不阻断渲染循环）。
        """
        try:
            out = self._stderr_stream
            if out is None:  # stderr 被关闭/分离：debug 输出无从写入
                return
            metrics = self._metrics.summary()
            out.write(
                f"[ink:debug] frame lines={self._last_frame_lines} "
                f"queue={self._cmd_queue.qsize()} "
                f"failures={self._consecutive_render_failures} "
                f"{FrameMetrics.format_summary(metrics)}\n"
            )
            out.flush()
        except Exception:
            _logger.debug("debug 帧统计输出异常", exc_info=True)

    def _drain_commands_locked(self):
        """输出锁内排空渲染命令队列（DRAIN_COMMANDS 阶段）。

        锁块内**仅排空命令**——命令应用（``_apply_commands``）与渲染在锁外
        执行（见 ``_drain_queue`` APPLY/RENDER 阶段说明）。

        ★ 2026-10-20（用户需求：每帧处理的渲染 cmd **无限长度**，并且要
        **处理完所有**）：本帧**排空队列全部命令**——不再按批处理上限
        （原 ``max_batch_size``）截断。队列中所有待处理命令都在本帧 APPLY
        阶段应用，低优先级命令不会再被高优先级洪流饿死（有界批处理下的
        饥饿问题从根上消除，原 ``_pop_starved_state_cmd`` 防饥饿捞取随之
        移除）。

        Returns:
            (commands, changed, locked) 三元组：
              - commands: 本帧排空的**全部**命令（无长度上限）；
              - changed:  是否有命令被排空；
              - locked:   True=锁已获取；False=锁超时（调用方跳过本帧）。
        """
        commands: list = []
        # ★ 2026-10-23（flush 等待一致性）：DRAIN 窗口（deferred 已取出但尚未
        #   并入 commands）同样算「未排空」——避免 flush 在该微窗口提前返回。
        self._drain_in_progress = True
        try:
            # ★ 2026-10-23（跨线程竞态修复）：先原子取回 deferred（独立锁，**不**
            #   与 _cmd_queue 锁嵌套）；取不到输出锁时原样放回，避免命令丢失。
            deferred = self._swap_deferred()
            with self._output_lock(
                name="ink_session.drain_queue",
                timeout=self._config.drain_lock_timeout,
            ) as locked:
                if not locked:
                    self._prepend_deferred(deferred)
                    return [], False, False
                # ★ 2026-10-23（命令时间盒）：上一帧未应用完的命令优先取回
                #   （顺序先于本帧新命令）。
                if deferred:
                    commands.extend(deferred)
                while True:
                    try:
                        _, _, cmd = self._cmd_queue.get_nowait()
                        self._cmd_queue.task_done()
                        commands.append(cmd)
                    except queue.Empty:
                        break
            return commands, bool(commands), True
        finally:
            self._drain_in_progress = False

    def _should_render(self) -> bool:
        """是否需渲染本帧：**恒定 True**——渲染线程每拍都渲染。

        ★ 2026-10-20（用户需求「render 线程跟 input 处理改成 60hz，不能降减少
        和降级」）：移除「空闲按需渲染」与「force 提前渲染」——任何状态
        （空闲/无命令/无动画）都恰按 ``render_interval``（1/60s）节拍渲染
        一帧，既不跳过也不提前，帧率严格 60Hz 且不可被配置/参数改变
        （``TuiConfig`` 的 ``__post_init__`` 强制 ``render_interval`` 及帧率
        派生节流参数恒为 60Hz 真源；``render(maxFps=...)`` 不再改变帧率）。
        输入处理 ``_phase_process_input`` 位于同一帧的 INPUT 阶段，因此输入
        轮询频率随本方法保证的节拍同步为 60Hz（不降低、不降级）。

        节拍由 ``_render`` 循环的 ``next_loop``（``render_interval``）保证，
        本方法不再重复节流。重绘请求（``_bottom_redraw_requested``）消费为
        脏标记，供等待方（``waitUntilRenderFlush`` / ``flush``）判断「待渲染
        变更是否已消费」。

        Returns:
            True — 固定渲染本拍。
        """
        redraw_requested = self._bottom_redraw_requested.is_set()
        self._bottom_redraw_requested.clear()
        # ★ 空闲帧复用（2026-10-07）：捕获「本拍是否有变更」——``_dirty`` 在此
        #   清除（供等待方判断变更已消费），空闲复用判定在 ``_render_frame_impl``
        #   内需读取清除前的语义，故显式落位 ``_idle_ok``。
        self._idle_ok = not self._dirty and not redraw_requested
        self._dirty = False
        return True

    # ── 阶段 ─────────────────────────────────────────

    def _phase_process_sigwinch(self) -> None:
        """轮询处理 SIGWINCH（BUG-T4：信号处理器只置标志，渲染循环此处消费）。

        process_sigwinch() 返回 True 时，回调已触发 force_refresh / 请求重绘，
        无需额外置脏。
        """
        try:
            processor = self._sigwinch_processor
            if processor is not None:
                processor()
        except Exception:
            _logger.debug("_phase_process_sigwinch 异常", exc_info=True)

    # ── SIGWINCH 回调（架构改进方向 C：实例方法替代模块级全局态） ──

    def _on_sigwinch(self, cols: int, rows: int) -> None:
        """SIGWINCH 回调：刷新宽度缓存 + 请求底部重绘。

        架构改进方向 C（2026-08-16）：以**实例方法**替代旧模块级
        ``_active_session`` 全局引用 + 稳定闭包组合——多 TUI 实例各持自身
        回调（经 ``register_sigwinch_callback(self._on_sigwinch, token=self)``
        按 token 去重注册，``stop()`` 时注销），消除全局可变引用与陈旧
        会话刷新错乱。
        """
        try:
            self._width_cache.force_refresh()
            self.request_bottom_redraw()
        except Exception:
            # P2-9：不裸吞异常——记录 debug 日志（SIGWINCH 刷新异常属非关键
            # 降级，不阻断信号处理）。
            _logger.debug("SIGWINCH 刷新异常", exc_info=True)

    def _phase_process_input(self) -> None:
        """INPUT 阶段：每渲染帧调用一次 ``Input.process_events()``。

        ★ 2026-10-20（用户需求：input 处理改成 60Hz）：本阶段位于
        ``_drain_queue`` 的固定阶段链（SIGWINCH → INPUT → ...），由
        ``_render`` 循环每拍调用一次；渲染线程 60Hz 节拍下输入轮询同为
        60Hz，不跳帧、不降采样。

        ★ 2026-10-23（game_loop 单次调用）：``process_events`` 已改为
        **单次调用排空全部输入**（无 4096 事件 / 20ms 预算），本阶段一次性
        处理完本帧所有待处理输入再进入后续阶段。

        ★ 2026-11-03（/models 编辑不刷新修复）：本帧处理过任何输入即置
        ``_dirty``——禁止空闲帧复用（``_should_reuse_idle_frame`` 读
        ``_idle_ok``）。组件输入处理器可能直接修改外部状态而**不**经过
        ``use_state``（如 ModelView 的字段编辑只写 ``ModelViewState``）；
        此前无脏标记 → 全屏视图声明 ``idle_static`` 时复用旧帧，按键后
        界面最长要等系统统计（≤2s）或其它偶发脏事件才刷新（用户反馈
        「编辑时刷新很慢 / 不刷新」）。输入是明确的「界面可能已变」信号，
        置脏后本帧正常重建，空闲无输入时仍照常复用（不影响性能优化）。
        """
        if self._input is not None:
            processed = False
            try:
                # ★ 2026-10-23（输入时间盒）：单帧最多 8ms 处理输入，剩余
                #   字节留给下一帧——大段粘贴/高速输入不再把单帧拉长到
                #   几十~几百 ms（会推迟下一次按键处理）。
                processed = bool(
                    self._input.process_events(budget=_INPUT_FRAME_BUDGET)
                )
            except TypeError as exc:
                # 仅当 TypeError 明确来自「不接受 budget 参数」时才回退无参
                # 调用（内部逻辑 TypeError 不能重复执行一次）。
                if "budget" in str(exc):
                    try:
                        processed = bool(self._input.process_events())
                    except Exception:
                        _logger.warning("_phase_process_input 兼容调用异常", exc_info=True)
                else:
                    _logger.warning("_phase_process_input 异常", exc_info=True)
            except Exception:
                _logger.warning("_phase_process_input 异常", exc_info=True)
            if processed:
                # 输入已改变（或可能改变）界面：本拍必须重建，不能复用旧帧。
                self._dirty = True

    def _phase_run_frame_ticks(self) -> None:
        """FRAME_TICKS 阶段：本帧单次驱动全部 60Hz 周期工作。

        ★ 2026-10-23（用户需求：render 线程只有 60Hz 且不能改变；单次调用
        完成所有工作，像游戏引擎的 game_loop）：解析进度等原先各自持有
        60Hz 定时任务/线程的子系统，统一注册到 ``core.frame_tick`` 注册表，
        由本阶段每拍调用一次——不再有多套独立节拍。
        """
        try:
            registry = self._frame_tick_registry
            if registry is not None:
                registry.run()
        except Exception:
            _logger.warning("帧驱动回调阶段异常", exc_info=True)

    def _phase_pre_update_panels(self) -> None:
        if self._panel_refresh_cb is not None:
            try:
                self._panel_refresh_cb()
            except Exception:
                _logger.warning("panel_refresh_cb 异常", exc_info=True)

    # ── 崩溃恢复 ─────────────────────────────────────

    def _handle_render_crash(self, exc: Exception) -> bool:
        self._render_crashed.set()
        try:
            _logger.critical("cmd_queue.qsize=%d", self._cmd_queue.qsize())
            _logger.critical("render 线程异常崩溃", exc_info=True)
            self._write_emergency(
                f"{ANSI_EMERGENCY_RED}[ChatUI] render 线程异常终止: "
                f"{type(exc).__name__}: {exc}{ANSI_EMERGENCY_RESET}\n",
                stream="stderr",
            )
        except Exception:
            # ★ P3（review 2026-08-22）：修复前 ``except Exception: pass`` 空捕获
            #   丢弃紧急输出失败——补日志（exc_info）供崩溃恢复排障。
            _logger.debug("_handle_render_crash 紧急输出失败", exc_info=True)
        self._recover_attempts += 1
        if self._render_running and self._recover_attempts <= self._config.max_recover_attempts:
            _logger.info("render 线程将在 %.1f 秒后自动恢复 (第 %d/%d 次)",
                         self._config.recover_delay, self._recover_attempts,
                         self._config.max_recover_attempts)
            # ★ P3-20 sleep 行为说明（review 方向）：崩溃恢复前**阻塞 sleep**
            #   （recover_delay）——期间渲染线程挂起不处理命令（队列堆积，
            #   命令经 PriorityQueue 保序不丢失，恢复后批量处理）。已知权衡：
            #   阻塞 sleep 避免崩溃恢复风暴（持续性异常下立即重启会反复崩溃
            #   刷屏/忙循环），代价是恢复期间 UI 无渲染（延迟 recover_delay
            #   可见）；恢复前置 ``_drain_queue_safe()`` 丢弃待处理命令（防
            #   陈旧命令在恢复帧被应用），队列清空语义由 finally 排空兜底。
            time.sleep(self._config.recover_delay)
            # ★ 2026-08-15（短内容丢失修复）：崩溃恢复清空队列时**保留内容
            #   命令**（思考/回答/工具卡）——修复前恢复前置 ``_drain_queue_safe()``
            #   丢弃待处理命令，崩溃瞬间模型输出的短内容永久丢失；保留后恢复
            #   帧批量处理（队列经 PriorityQueue 保序不丢失）。
            self._drain_queue_safe(keep_content=True)
            self._render_version += 1
            # ★ BUG-39：恢复成功置位稳定计时起点 + 清除崩溃标志——修复前
            #   ``_render_crashed`` Event 恢复后不清除（外部 render_crashed 判断
            #   恒 True）；``_recover_attempts`` 由 _render 循环在稳定运行后复位。
            self._last_recover_time = time.monotonic()
            try:
                self._render_crashed.clear()
            except Exception:
                # ★ P2（review）：不裸吞——崩溃恢复路径的二次故障须可观测。
                _logger.debug("清除崩溃标志异常", exc_info=True)
            # ★ P3（review）：删除死状态 ``_recovering_event``——原字段仅在此
            #   ``set()`` 从未被读取/清除（全项目无消费方），崩溃恢复进行中
            #   的可观测性已由 ``_render_crashed`` / 日志覆盖。
            self._render_thread = threading.Thread(target=self._render, daemon=True)
            self._render_thread.start()
            _logger.info("render 线程已自动恢复 (第 %d/%d 次)",
                         self._recover_attempts, self._config.max_recover_attempts)
            return True
        else:
            self._render_running = False
            self._cmd_event.set()
            return False


# ★ render() 轻量入口（方向 F1）已拆分至独立模块 _render_api.py
#   （2026-08-05 架构优化）——本模块 re-export 保持旧导入路径兼容
#   （``from src.tui.ink.session import render`` 仍可用，测试锁定）。
from ._render_api import (  # noqa: F401  re-export 兼容
    render,
    renderToString,
    measureElement,
    _SimpleModel,
    register_session_cls as _register_session_cls,
)

__all__ = [
    "InkSession",
    "render",
    "renderToString",
    "measureElement",
    "_get_cmd_priority",
    "_get_cmd_id",
    "_CRITICAL_CMDS",
    "_STREAM_CMDS",
    "_CONTENT_COMMANDS",
    # 架构改进方向 A：命令队列 mixin 常量 / 系统监控防御工具 re-export
    # （旧导入路径兼容：``src.tui.ink.session._KEEP_CONTENT_CMDS`` 等）
    "_KEEP_CONTENT_CMDS",
    "_PUT_NO_DROP_TIMEOUT",
    "_safe_int",
    # ★ 2026-09-20：可合并状态命令集合 re-export（真源 ``_cmd_priority``）
    "_COALESCE_CMDS",
    # 兼容面：``_render_api`` 的轻量入口实现符号 re-export
    "_SimpleModel",
]


# ── 注册 InkSession 类到 _render_api（打破 _render_api ↔ session 循环依赖）──
_register_session_cls(InkSession)
