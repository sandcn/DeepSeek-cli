"""应用主循环 InteractiveLoop — 从 app_loop.py 拆分

封装交互模式主循环（InteractiveLoop 类），
是 CLI 交互对话的核心编排器。
"""

from __future__ import annotations

import asyncio
import logging

from ._utils import (
    _put_and_wait, _merge_prefill,
    _exit_save_and_stop,
    _RETRY_SENTINEL,
    await_title_before_save,
    missing_model_profile_notice,
)
from ._special_keys import make_special_key_callback
from ._session_setup import (
    SessionState, _RoundResult,
    _setup_session, _display_loaded_messages, _register_session_handlers,
)
from ._handlers import (
    _handle_retry_sentinel,
)

from ..core.commands import CommandContext
from ..core.commands.plugins import get_interactive_registry
from ..core.message_queue import MessageQueue
from ..core.exceptions import is_fatal_exception
from ..core.constants import GREEN, RESET, YELLOW
from ..tui._screen import TerminalWidthCache
from ..api.escape_monitor import EscapeMonitor
from ..api.interrupt_async import (
    reset_interrupt_async,
    request_interrupt_async,
    request_kill_background,
)
from ..core.base_agent import schedule_kill_all_background_tasks
from ..tui.consumer import ChatUIConsumer


def _create_message_queue():
    """创建消息队列（「一切皆插件」：内核 ``ctx.message_queue`` 优先，内核缺失回退直接构造）。"""
    try:
        from ..kernel.runtime import active_service

        service = active_service("message_queue")
        if service is not None:
            return service.create()
    except Exception:
        _logger.debug("忽略异常（best-effort 路径）", exc_info=True)
    return MessageQueue()

_logger = logging.getLogger(__name__)

#: 退出时等待消息队列消费者结束的硬上限（秒）。
#: 消费者取消可能被下层（流式管线 / core pipeline）降级为「正常完成」，
#: 此时任务不会以 CancelledError 结束；``queue.stop()`` 的停止标志保证
#: ``async_consume`` 在 callback 返回后退出循环。仍不退出时放弃等待并告警，
#: 绝不允许 ``await consume_task`` 永久阻塞进程退出。
_CONSUME_SHUTDOWN_TIMEOUT = 5.0


def _queued_input_items(queued) -> list[str]:
    """把 ``_loop_state['queued_input']`` 规范化为非空文本列表。

    生成期间允许用户持续按 Enter 排队多条消息（不再单槽覆盖/丢弃）：
    ``_on_round_end`` 写入的是列表；旧代码/测试可能写入单条字符串，两种
    形态都兼容。空串条目（空提交按 Enter）按普通输入等待路径的语义忽略。
    """
    if not queued:
        return []
    if isinstance(queued, str):
        candidates = [queued]
    else:
        try:
            candidates = [str(item) for item in queued]
        except TypeError:
            candidates = [str(queued)]
    return [item for item in candidates if item]


def _make_pending_input_probe(queue, input_instance=None):
    """构造「待处理用户输入」探测回调（agent 等待后台任务时优先消费消息）。

    覆盖两类用户输入通道：
      - ``queue``：消息队列（``AsyncMessageQueue.qsize`` 是 **property**，
        ``asyncio.Queue.qsize`` 是**方法**——统一兼容两种形态）；
      - ``input_instance``：输入框排队输入（AI 生成 / 等待后台任务期间用户
        按 Enter 提交、尚未被 ``round_end`` 取走的文本，经
        ``has_queued_input()`` 检测）。

    ★ 插话不参与抢占（2026-12 用户确认语义）：Ctrl+Enter 提交的插话消息
    等**当前思考 / 回答 / 工具调用结束后**才执行——Pipeline 在下一模型调用
    前注入（``pipeline._inject_interjections``），本轮结束仍未注入的由
    ``_on_round_end`` 兜底转排队消息。插话**不**触发本探测（探测到即提前
    结束后台任务等待属于「中途打断工具调用」，与「结束后再执行插话」冲突）。

    探测回调由 ``_wait_background_tasks`` 在事件循环线程中每 0.2s 调用，
    返回 True 即提前结束后台任务等待，让当前轮结束、由消息队列消费者取走
    并处理该条用户消息（后台任务继续运行，不杀不标记 managed_by_tool）。

    ★ 命令直连（2026-10-22）：可直连的斜杠命令在 render 线程 Enter 时即被
    接管（不写入 ``_submitted_text`` / ``_input_ready``），因此不会触发本
    探测；探测继续只对普通消息与排队例外命令生效（保持既有「用户输入优先」
    语义）。

    Args:
        queue: 消息队列实例（MessageQueue / asyncio.Queue）。
        input_instance: Input 实例（可为 None——无输入框的上层）。

    Returns:
        无参探测函数，返回 bool。
    """
    def _probe() -> bool:
        try:
            size = getattr(queue, "qsize", None)
            if size is not None:
                value = size() if callable(size) else size
                if int(value) > 0:
                    return True
        except Exception:
            _logger.debug("消息队列非空探测失败", exc_info=True)
        if input_instance is not None:
            try:
                has_queued = getattr(input_instance, "has_queued_input", None)
                if callable(has_queued) and has_queued():
                    return True
            except Exception:
                _logger.debug("输入框排队输入探测失败", exc_info=True)
        # ★ 插话（Ctrl+Enter）不在此探测（2026-12 用户确认：等思考/回答/工具
        #   调用结束后再执行插话）——若探测到插话即返回 True，`_wait_background_tasks`
        #   会在后台任务（工具调用）尚未结束时提前结束等待，等于中途打断。
        return False

    return _probe


def _make_interjection_provider(input_instance, chat_ui=None):
    """构造「插话消息」提供者回调（agent 每个模型调用步骤前调用）。

    从输入框取出生成中按 Ctrl+Enter 提交的插话文本（``take_interjections``，
    取出即清空）；取到的每条先按用户消息上屏（``ChatUIConsumer.on_user_message``）。
    消息只显示一次：被 Pipeline 注入本轮时由本回调上屏；本轮结束仍未注入的
    由 ``_on_round_end`` 兜底转排队消息，走既有普通消息路径上屏。

    回调在**事件循环线程**（Pipeline 每步）调用，须快速返回；Input 缺失 /
    异常时返回空列表（不阻断主流程）。

    Args:
        input_instance: Input 实例（可为 None——无输入框的上层）。
        chat_ui: ChatUIConsumer 实例（上屏用；可为 None）。

    Returns:
        无参提供函数，返回 ``list[str]``（插话文本，FIFO）。
    """
    def _take() -> list[str]:
        if input_instance is None:
            return []
        take = getattr(input_instance, "take_interjections", None)
        if not callable(take):
            return []
        try:
            raw_items = take() or []
        except Exception:
            _logger.debug("插话消息提取失败", exc_info=True)
            return []
        try:
            items = [str(item) for item in raw_items if item]
        except TypeError:
            return []
        if not items:
            return []
        if chat_ui is not None:
            on_user_message = getattr(chat_ui, "on_user_message", None)
            if callable(on_user_message):
                for text in items:
                    try:
                        on_user_message(text)
                    except Exception:
                        _logger.debug("插话用户消息回显失败", exc_info=True)
        return items

    return _take



class InteractiveLoop:
    """交互模式主循环 — 封装循环状态和编排逻辑"""

    def __init__(self, loaded_data=None):
        self._loaded_data = loaded_data
        # 退出事件（惰性创建，见 ``_force_exit`` property）：Python 3.9 的
        # ``asyncio.Event()`` 构造时要求当前线程有事件循环，而 InteractiveLoop
        # 在无当前事件循环的同步上下文（单测）也会被构造，故不在 __init__
        # 内直接创建。
        self._force_exit_event: asyncio.Event | None = None
        self._msg_done_ref: asyncio.Event | None = None
        # ChatUI 消费者 — 通过事件系统渲染聊天内容到终端。
        # ★ 类型：构造期为 None，``run()`` 注入实例后恒可用；使用点统一经
        #   ``_ui`` property 取非 Optional 视图（注入前访问抛可读错误）。
        self._chat_ui: ChatUIConsumer | None = None
        # ★ EscapeMonitor — 始终开启，捕获所有键盘输入
        self._monitor: EscapeMonitor | None = None
        # ★ 流式输入状态共享：round_end 回调与 _handle_round 之间传递
        self._loop_state: dict = {}
        # ★ EscapeMonitor 恢复计数器（防止无限重启）
        self._monitor_recovery_count = 0
        # ★ ESC 杀后台任务跨线程调度用的主事件循环（run() 中保存——
        #   render 线程中 asyncio.get_event_loop() 不可用）
        self._loop: asyncio.AbstractEventLoop | None = None
        # ★ 命令直连（2026-10-22 用户需求）：命令不再一律投递到用户消息队列。
        #   - ``_round_active``：消费者正在处理队列消息（生成本轮 / 队列命令），
        #     此时只允许只读命令（``direct_during_round``）直连；
        #   - ``_generation_active``：正在跑 AI 生成轮（普通消息 / retry 哨兵，
        #     含后台任务等待）——render 线程只在此窗口拦截只读命令；
        #     队列例外命令执行期间不拦截，避免与交互弹窗/全屏视图并发；
        #   - ``_command_active_depth``：正在执行的命令数（直连或队列命令），
        #     >0 时同样只允许只读命令直连，避免两个改写状态的命令并发；
        #   - ``_direct_cmd_lock``：直连命令串行锁（run() 内创建，绑定运行循环）；
        #   - ``_direct_tasks``：直连命令后台任务（run() 退出时统一取消）。
        self._round_active = False
        self._generation_active = False
        self._command_active_depth = 0
        self._direct_cmd_lock: asyncio.Lock | None = None
        self._direct_tasks: set[asyncio.Task] = set()
        # ★ 消息队列引用（run() 中创建）：接管启动前检测是否已有新的用户
        #   消息排队（有则取消接管，让正常对话先处理）。
        self._message_queue = None
        # ★ 消息队列消费者任务引用（_bootstrap_runtime 中创建）：
        #   ``_put_and_wait`` 的 ``watch_task`` 用它检测「消费者已退出」——
        #   只有消费者消失才允许放弃等待本轮（超时不再视为完成）。
        self._consume_task: asyncio.Task | None = None

    @property
    def _force_exit(self) -> asyncio.Event:
        """强制退出事件（惰性创建，首次访问时绑定当前事件循环）。

        Python 3.9 的 ``asyncio.Event()`` 构造时要求当前线程有事件循环；
        改为惰性创建后，``InteractiveLoop()`` 在无当前事件循环的同步上下文
        （如单测）构造不再抛 RuntimeError（生产路径在事件循环内访问，行为
        不变）。
        """
        event = getattr(self, "_force_exit_event", None)
        if event is None:
            event = asyncio.Event()
            self._force_exit_event = event
        return event

    @property
    def _ui(self) -> ChatUIConsumer:
        """已注入的 ChatUI 消费者（注入前访问属编程错误，抛可读错误）。"""
        ui = self._chat_ui
        if ui is None:
            raise RuntimeError("ChatUI 消费者尚未注入（run() 之前不可访问）")
        return ui

    def _get_term_width(self) -> int:
        return TerminalWidthCache.get_default().get_width()

    # ── 用户消息 / 命令回显（2026-10-22 用户需求） ──────────────
    #
    # 命令按 Enter 后先以「用户消息」样式上屏（白色粗体 + tool_card 背景，
    # 样式由渲染层统一处理；此处只负责投递 UserMsgCmd），再执行命令逻辑。
    # 回显只在 Enter 时发生一次：直连 / 队列 / 普通消息路径均不重复回显。

    def _echo_user_message(self, text: str) -> None:
        """把一条文本按用户消息样式上屏（普通消息 / 命令 / exit 回显）。

        普通消息、斜杠命令、``exit`` 都经本方法上屏（唯一入口，避免某条路径
        绕过而漏回显或重复回显）。
        """
        if self._chat_ui is None:
            return
        try:
            self._ui.on_user_message(text)
        except Exception:
            _logger.debug("用户消息回显失败", exc_info=True)

    def _echo_exit_message(self, text: str) -> None:
        """exit 回显并同步 flush（确保退出前消息已上屏）。"""
        self._echo_user_message(text)
        try:
            self._ui.flush()
        except Exception:
            _logger.debug("exit 回显 flush 失败", exc_info=True)

    def _notify_consumer_gone(self) -> None:
        """消息队列消费者已退出、本轮未完成时写一条用户可见提示。

        「本轮未完成」不再被静默当作完成（历史缺陷：``-p`` 长回答在 30 秒
        超时处被当成完成、UI 被拆掉、回答被截断）。消费者消失后已无人能
        处理后续消息，调用方必须退出，但要让用户看到原因。
        """
        if self._chat_ui is None:
            return
        try:
            self._ui.write_line(
                f"  {YELLOW}\u26a0{RESET} 消息队列消费者已退出，本轮未完成"
            )
        except Exception:
            _logger.debug("消费者退出提示写入失败", exc_info=True)

    # ── 命令直连策略（2026-10-22 用户需求） ──────────────
    #
    # 规则（由 CommandMeta.queue_only / direct_during_round 声明，见
    # ``src/core/commands/base.py``）：
    #   1. 空闲（无生成、无命令执行）：除 ``queue_only`` 例外命令外，斜杠命令
    #      一律直连执行，不进入 MessageQueue；
    #   2. 生成中 / 其他命令执行中：只有展示 / 审查类命令（``direct_during_round``
    #      ——/usage、/changes）与未知命令直连（无状态副作用），其余命令保持原有
    #      排队语义，等当前轮 / 当前命令结束后再处理；
    #   3. ``queue_only`` 命令（改写会话历史 / 触发新一轮生成 / 改写上下文预算 /
    #      独占交互界面）始终经消息队列串行执行。
    #
    # 判定两处使用：render 线程（InputBufferEditor._enter）仅在
    # ``_generation_active``（AI 生成轮 / 后台任务等待）期间拦截只读命令
    # （Enter 时不写入排队输入）；空闲时命令仍由 _handle_round 内联直连执行，
    # 保证命令与后续输入严格串行。

    @staticmethod
    def _command_name(text: str) -> str:
        """从命令文本提取命令名（首词、去 ``/``、小写）。"""
        parts = str(text or "").split(maxsplit=1)
        if not parts:
            return ""
        return parts[0].lstrip("/").lower()

    @staticmethod
    def _command_meta(name: str):
        """取命令元数据（注册表优先，未注册时回退已声明插件；未知返回 None）。"""
        if not name:
            return None
        plugin = get_interactive_registry().get(name)
        if plugin is None:
            try:
                from ..core.commands.base import declared_command_plugin

                plugin = declared_command_plugin(name)
            except Exception:
                _logger.debug("直连策略：读取声明命令失败", exc_info=True)
                plugin = None
        return getattr(plugin, "meta", None) if plugin is not None else None

    def _should_direct_command(self, text: str) -> bool:
        """该输入是否应立即直连执行（而非投递到用户消息队列）。

        - 非斜杠输入（普通用户消息）→ False；
        - ``queue_only`` 命令 → False（始终排队）；
        - 生成中 / 命令执行中 → 仅 ``direct_during_round`` 命令为 True；
        - 空闲 → 其余命令（含未注册命令，仅打印未知提示）为 True。
        """
        if not isinstance(text, str) or not text.startswith("/"):
            return False
        meta = self._command_meta(self._command_name(text))
        if meta is not None:
            if bool(getattr(meta, "queue_only", False)):
                return False
            direct_during_round = bool(getattr(meta, "direct_during_round", False))
        else:
            # 未知命令只输出「未知命令」提示，无会话/配置副作用。
            direct_during_round = True
        busy = self._round_active or self._generation_active or self._command_active_depth > 0
        return direct_during_round if busy else True

    def _ensure_direct_lock(self) -> asyncio.Lock:
        """返回直连命令串行锁（首次使用时在运行中的事件循环内创建）。"""
        lock = self._direct_cmd_lock
        if lock is None:
            lock = asyncio.Lock()
            self._direct_cmd_lock = lock
        return lock

    def _make_direct_submit_callback(self, session, state: SessionState):
        """构造 render 线程调用的「命令直连」判定回调。

        回调必须快速、非阻塞：只做策略判断 + ``call_soon_threadsafe`` 调度，
        实际命令执行由主事件循环中的 ``_run_direct_command`` 串行完成。
        """

        def _on_direct_submit(text: str) -> bool:
            if self._force_exit.is_set():
                return False
            # ★ 命令回显（2026-10-22 用户需求）：所有斜杠命令在 Enter 时先按
            #   用户消息上屏（含队列例外 / 未知命令），再决定是否直连执行。
            #   只在此处回显一次：_handle_command_msg 不再回显，避免重复。
            if text.startswith("/"):
                self._echo_user_message(text)
            # ★ 仅在 AI 生成轮进行中拦截：空闲时命令由 _handle_round 内联
            #   直连执行，保持命令与后续输入严格串行；队列例外命令（如
            #   /model 弹窗）执行期间也不拦截，避免与其交互视图并发。
            if not self._generation_active:
                return False
            # ★ 流式接管（2026-10-22 用户需求）：生成中用 ``/loop <批次数>``
            #   省略提词 → 接管当前正在流式输出的这一轮。命令不进入消息队列：
            #   立即登记接管请求并调度浮窗/提示；本轮结束后由消费者把当前轮
            #   计为第 1 批第 1 次运行并继续循环。
            if not self._loop_state.get("_loop_mode"):
                try:
                    from ..core.commands.plugins.loop_plugin import (
                        parse_loop_takeover_command,
                    )

                    takeover_count = parse_loop_takeover_command(text)
                except Exception:
                    _logger.debug("解析 /loop 接管命令失败", exc_info=True)
                    takeover_count = None
                if takeover_count is not None:
                    event_loop = self._loop
                    if event_loop is None or event_loop.is_closed():
                        return False
                    self._loop_state["_loop_takeover"] = {
                        "count": takeover_count,
                        "prompt": "",
                    }
                    try:
                        event_loop.call_soon_threadsafe(
                            self._activate_loop_takeover_ui,
                            takeover_count, session,
                        )
                    except RuntimeError:
                        _logger.debug(
                            "接管命令调度失败（事件循环已关闭）", exc_info=True,
                        )
                        self._loop_state.pop("_loop_takeover", None)
                        return False
                    return True
            if not self._should_direct_command(text):
                return False
            loop = self._loop
            if loop is None or loop.is_closed():
                return False
            try:
                loop.call_soon_threadsafe(
                    self._schedule_direct_command, text, session, state,
                )
            except RuntimeError:
                _logger.debug("直连命令调度失败（事件循环已关闭）", exc_info=True)
                return False
            return True

        return _on_direct_submit

    # ── /loop 流式接管（2026-10-22 用户需求） ────────────────
    #
    # 生成期间提交的 ``/loop <批次数>``（无提词）不进入消息队列：render 线程
    # 回调先登记 ``_loop_takeover`` 并调度本组方法；当前轮结束后由消费者把
    # 它交给 ``LoopPlugin``。当前轮计为第 1 批第 1 次运行（不重跑、不清空），
    # 循环提词取当前会话最早的一条人类用户消息。

    @staticmethod
    def _first_human_prompt(session) -> str:
        """当前会话中最早的一条人类用户消息（无则空串）。"""
        try:
            from ..core.loop_prompt import first_human_user_text

            return first_human_user_text(getattr(session, "messages", []) or [])
        except Exception:
            _logger.debug("读取接管提词失败", exc_info=True)
            return ""

    def _message_queue_pending(self) -> bool:
        """消息队列中是否有待处理消息（兼容 property / 方法两种 qsize）。"""
        queue = self._message_queue
        if queue is None:
            return False
        try:
            size = getattr(queue, "qsize", None)
            value = size() if callable(size) else size
            return int(value or 0) > 0
        except Exception:
            _logger.debug("接管前消息队列非空探测失败", exc_info=True)
            return False

    def _activate_loop_takeover_ui(self, count: int, session) -> None:
        """接管请求被接收后立即打开循环浮窗并提示（事件循环线程）。"""
        request = self._loop_state.get("_loop_takeover")
        if not isinstance(request, dict):
            return
        try:
            request_count = int(request.get("count") or 0)
        except (TypeError, ValueError):
            return
        if request_count != int(count):
            return
        prompt = self._first_human_prompt(session)
        request["prompt"] = prompt
        # 接管轮属于循环：保持状态行活跃、跳过本轮结束的冻结 / 通知。
        self._loop_state["_loop_mode"] = True
        chat_ui = self._chat_ui
        if chat_ui is None:
            return
        try:
            from ._float_window import open_loop_window, set_loop_window_status

            open_loop_window(
                chat_ui, count, prompt or "（等待当前轮结束）",
            )
            set_loop_window_status(
                chat_ui,
                total=count,
                round=1,
                run=1,
                runs_per_round=1,
                prompt=prompt or "（等待当前轮结束）",
                next_prompt="",
                generating=False,
                new_batch=True,
            )
        except Exception:
            _logger.debug("打开 /loop 接管浮窗失败", exc_info=True)
        try:
            chat_ui.bottom_bar.enable_status()
        except Exception:
            _logger.debug("接管时启用状态行失败", exc_info=True)
        try:
            chat_ui.write_line(
                f"  {GREEN}+ 已接管当前流式轮（{count} 批），"
                f"等待本轮结束后生成续跑提词…{RESET}"
            )
        except Exception:
            _logger.debug("接管提示写入失败", exc_info=True)

    def _cancel_loop_takeover(self, session, reason: str) -> None:
        """取消待执行的 /loop 接管：关闭浮窗、复位循环状态（幂等）。"""
        request = self._loop_state.pop("_loop_takeover", None)
        if request is None and not self._loop_state.get("_loop_mode"):
            return
        self._loop_state["_loop_mode"] = False
        chat_ui = self._chat_ui
        try:
            from ._float_window import close_loop_window

            close_loop_window(chat_ui)
        except Exception:
            _logger.debug("关闭 /loop 接管浮窗失败", exc_info=True)
        if chat_ui is not None:
            try:
                chat_ui.bottom_bar.disable_status()
                chat_ui.bottom_bar.reset_tool_count()
            except Exception:
                _logger.debug("取消接管时重置底部栏失败", exc_info=True)
        try:
            from ..core.stats import reset_token_speed

            reset_token_speed()
        except Exception:
            _logger.debug("取消接管时重置 token 速度失败", exc_info=True)
        service = getattr(session, "loop_prompt_service", None)
        if service is not None:
            try:
                service.end_loop()
            except Exception:
                _logger.debug("取消接管时清理提词服务失败", exc_info=True)
        if request is not None and chat_ui is not None:
            try:
                chat_ui.write_line(
                    f"  {YELLOW}+ 取消接管：{reason}，继续正常对话{RESET}"
                )
            except Exception:
                _logger.debug("取消接管提示写入失败", exc_info=True)

    async def _maybe_start_loop_takeover(self, result, session, state: SessionState) -> None:
        """生成轮结束后启动待执行的 /loop 接管（若无待处理请求则跳过）。

        取消条件（2026-10-22 用户确认）：ESC 中断、程序退出、批次数无效、
        检测到新的用户输入、当前会话没有人类用户消息可作提词。取消时保留
        本轮输出、关闭浮窗并恢复普通对话；用户输入仍由主循环正常处理。
        """
        request = self._loop_state.pop("_loop_takeover", None)
        if not isinstance(request, dict):
            return
        try:
            count = int(request.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        reason = ""
        if self._force_exit.is_set():
            reason = "程序正在退出"
        elif isinstance(result, dict) and result.get("interrupted", False):
            reason = "ESC 中断"
        elif count <= 0:
            reason = "批次数无效"
        else:
            try:
                from ..core.commands.plugins.loop_plugin import _has_pending_input

                pending_input = bool(_has_pending_input(self))
            except Exception:
                _logger.debug("检测接管期间用户输入失败", exc_info=True)
                pending_input = False
            if pending_input or self._message_queue_pending():
                reason = "检测到用户输入"
            else:
                # 轮内排队 / 熔断遗留的用户消息同样视为新输入。
                try:
                    pending_messages = session.pending_messages
                except Exception:
                    pending_messages = None
                if pending_messages:
                    reason = "检测到用户输入"

        prompt = ""
        if not reason:
            prompt = self._first_human_prompt(session)
            if not prompt:
                reason = "当前会话没有可用于接管的人类用户消息"

        if reason:
            self._loop_state["_loop_takeover"] = request
            self._cancel_loop_takeover(session, reason)
            return

        self._loop_state["_loop_takeover"] = {
            "count": count,
            "prompt": prompt,
        }
        try:
            await self._handle_command_msg(
                f"/loop {count}", session, state, reset_interrupt=False,
            )
        except Exception:
            _logger.exception("接管 /loop 执行失败")
            self._cancel_loop_takeover(session, "内部错误")
            raise
        finally:
            self._loop_state.pop("_loop_takeover", None)

    def _schedule_direct_command(self, text: str, session, state: SessionState) -> None:
        """在事件循环线程中为直连命令创建后台任务（串行执行）。"""
        if self._force_exit.is_set():
            return
        try:
            task = asyncio.create_task(
                self._run_direct_command(text, session, state),
            )
        except RuntimeError:
            _logger.debug("直连命令任务创建失败（事件循环已关闭）", exc_info=True)
            return
        self._direct_tasks.add(task)
        task.add_done_callback(self._on_direct_task_done)

    def _on_direct_task_done(self, task: asyncio.Task) -> None:
        """直连命令任务完成回调：清理集合，异常对用户可见。"""
        self._direct_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        _logger.warning("直连命令执行失败", exc_info=exc)
        if self._chat_ui is not None:
            try:
                self._ui.write_line(
                    f"  {YELLOW}\u26a0{RESET} 命令执行失败: {exc}"
                )
            except Exception:
                _logger.debug("直连命令失败提示写入异常", exc_info=True)

    async def _run_direct_command(self, text: str, session, state: SessionState) -> None:
        """串行执行一条直连命令（不经过 MessageQueue）。"""
        async with self._ensure_direct_lock():
            await self._handle_command_msg(
                text, session, state, reset_interrupt=False,
            )

    def _check_consumer_exception(self, task: asyncio.Task) -> None:
        """检查消费者任务是否有未捕获的异常。异常时设置 _force_exit 并唤醒 msg_done 防止死锁。"""
        if not task.done():
            return
        # 任务取消是正常退出路径，不设置 _force_exit
        if task.cancelled():
            _logger.info("消息队列消费者任务被取消")
            if self._msg_done_ref is not None and not self._msg_done_ref.is_set():
                self._msg_done_ref.set()
            return
        try:
            exc = task.exception()
        except asyncio.InvalidStateError as e:
            _logger.warning("检查消费者异常时出错: %s", e)
            return
        if exc is not None:
            if is_fatal_exception(exc):
                _logger.critical("消息队列消费者致命异常: %s", exc, exc_info=exc)
                self._force_exit.set()
            else:
                _logger.warning("消息队列消费者非致命异常 [non-fatal]: %s", exc, exc_info=exc)
            # 无论致命/非致命，都需要唤醒 msg_done 防止死锁
            if self._msg_done_ref is not None and not self._msg_done_ref.is_set():
                self._msg_done_ref.set()

    def _pop_queued_inputs(self) -> list[str]:
        """取出 loop_state 中全部排队输入（生成期间 Enter 提交，可多条）。"""
        return _queued_input_items(self._loop_state.pop("queued_input", None))

    async def _dispatch_queued_input(
        self,
        queued: str,
        session,
        state: SessionState,
        queue: MessageQueue,
        msg_done: asyncio.Event,
    ) -> bool:
        """处理一条生成期间排队（Enter 提交）的输入，返回是否应退出。

        交互模式（``_handle_round``）与单次模式（``run_single``）共用：
          - ``exit``：按用户消息回显后退出（不能当普通消息发给模型）；
          - 斜杠命令：``_should_direct_command`` 直连执行，其余投递队列；
          - 普通消息：投递 MessageQueue 由消费者生成回复。

        单次模式复用本方法，使"生成期间按 Enter 的输入"获得与正常打开
        完全一致的处理语义。
        """
        # ★ exit 回显（2026-10-22 用户需求）：流式期间排队的 exit
        #   先按用户消息上屏再退出（不能当普通消息发给模型）。
        if queued.strip().lower() == "exit":
            self._echo_exit_message(queued)
            return True
        # 直连命令不进入消息队列；例外命令保持原排队语义。
        if self._should_direct_command(queued):
            await self._run_direct_command(queued, session, state)
        else:
            completed = await _put_and_wait(
                queue, queued, msg_done, watch_task=self._consume_task,
            )
            if not completed:
                self._notify_consumer_gone()
                return True
        return False

    async def _handle_round(
        self,
        session,
        state: SessionState,
        queue: MessageQueue,
        msg_done: asyncio.Event,
    ) -> _RoundResult:
        """执行一轮对话交互。

        ★ 用户输入路由（2026-10-22 直连改造）：
          - 斜杠命令：``_should_direct_command`` 判定为直连时直接执行
            （不进入 MessageQueue）；``queue_only`` 例外命令仍投递队列；
          - 普通用户消息：始终通过 MessageQueue 投递给消费者。
        """
        try:
            # ★ Bug 7: 确保 msg_done 为 cleared 状态，避免异常路径遗留 set 状态导致逻辑混乱
            msg_done.clear()
            # ★ 同步当前模型名到底部栏状态行（覆盖所有可能修改模型的路径）
            self._ui.bottom_bar.set_model_name(state.model)

            # ★ prefill 优先：先消费 prefill，再决定路由。
            #    当 prefill 非空时（/deitmsg /editmsg 等编辑命令预设），
            #    跳过 retry_pending / queued_input 短路检查，直接进入用户输入等待，
            #    避免 retry_pending 哨兵优先短路导致预填内容丢失（Bug 修复）。
            _logger.debug("_handle_round: before _merge_prefill, state.prefill='%s', len=%d", state.prefill[:80] if state.prefill else '', len(state.prefill))
            _cp_len_before = len(session.captured_prefill) if hasattr(session, 'captured_prefill') else 0
            prefill = _merge_prefill(state, session)
            _logger.debug("_handle_round: after _merge_prefill, merged prefill len=%d, captured_prefill len was=%d", len(prefill) if prefill else 0, _cp_len_before)

            # ── retry / retry_pending：仅在无 prefill 时触发 ──
            if not prefill and (state.retry or session.retry_pending):
                state.retry = False
                reset_interrupt_async(input_instance=self._ui.input if self._chat_ui else None)
                completed = await _put_and_wait(
                    queue, _RETRY_SENTINEL, msg_done, watch_task=self._consume_task,
                )
                return _RoundResult(should_exit=not completed)

            # ★ 流式期间用户按了 Enter → 仅在无 prefill 时触发
            #   （生成期间可累计多条排队消息，FIFO 逐条处理，不再丢弃第 2 条）
            if not prefill:
                queued_items = self._pop_queued_inputs()
                if queued_items:
                    for queued in queued_items:
                        if await self._dispatch_queued_input(
                            queued, session, state, queue, msg_done,
                        ):
                            return _RoundResult(should_exit=True)
                    return _RoundResult(should_exit=False)

            # ★ 等待 render 线程处理完待渲染内容
            self._ui.flush()
            # ★ 显式将光标定位到输入行（flush 返回时 render 线程可能尚未执行 _position_cursor）
            self._ui.bottom_bar.ensure_cursor_in_lower()

            # ★ 获取输入前清除残留中断信号
            reset_interrupt_async(input_instance=self._ui.input if self._chat_ui else None)

            try:
                user_input = await asyncio.to_thread(
                    self._ui.wait_for_user_input, self._monitor, prefill,
                    input_=self._ui.input,
                )
            except RuntimeError as e:
                if "EscapeMonitor" in str(e):
                    _logger.warning("EscapeMonitor I/O 不可用，尝试恢复: %s", e)
                    self._ui.write_line(
                        "\n  ⚠ EscapeMonitor I/O 中断，正在重启…"
                    )
                    for attempt in range(1, 6):
                        try:
                            self._teardown_monitor()
                            self._setup_monitor(session, state)
                            # 验证恢复后 I/O 确实激活
                            if not self._monitor.is_alive:
                                raise RuntimeError(
                                    "EscapeMonitor 恢复后 I/O 未激活"
                                )
                            _register_session_handlers(
                                session, self._monitor,
                                self._loop_state, self._chat_ui,
                            )
                            self._monitor_recovery_count += 1
                            break  # 恢复成功，退出重试循环
                        except Exception as recovery_err:
                            _logger.warning(
                                "EscapeMonitor 恢复尝试 %d/5 失败: %s",
                                attempt, recovery_err,
                            )
                            if attempt >= 5:
                                _logger.critical(
                                    "EscapeMonitor 恢复失败（已重试 5 次）: %s",
                                    recovery_err, exc_info=recovery_err,
                                )
                                self._ui.write_line(
                                    f"\n  [错误] 无法恢复输入监听"
                                    f"（已重试 5 次）: {recovery_err}"
                                )
                                return _RoundResult(should_exit=True)
                            # 指数退避: 1s, 2s, 4s, 8s
                            backoff = min(1.0 * (2 ** (attempt - 1)), 30.0)
                            await asyncio.sleep(backoff)
                            self._ui.write_line(
                                f"\n  ⚠ 正在重试恢复 ({attempt + 1}/5)…"
                            )
                    if self._monitor_recovery_count > 10:
                        _logger.warning(
                            "EscapeMonitor 累计恢复 %d 次，可能存在持续问题，"
                            "终止主循环避免紧密错误循环",
                            self._monitor_recovery_count,
                        )
                        return _RoundResult(should_exit=True)
                    return _RoundResult(should_exit=False)
                # 非 monitor 死亡的 RuntimeError 重新抛出
                raise
            except (EOFError, KeyboardInterrupt):
                return _RoundResult(should_exit=True)

            _logger.debug("_handle_round: wait_for_user_input returned, len=%d", len(user_input) if user_input else 0)

            # ★ 成功获取输入 → 重置恢复计数器
            self._monitor_recovery_count = 0

            if user_input.strip().lower() == 'exit':
                # ★ exit 回显（2026-10-22 用户需求）：先按用户消息上屏再退出
                self._echo_exit_message(user_input)
                pending = session.pending_messages
                if pending:
                    self._ui.write_line(f"\n  [警告] 还有 {len(pending)} 条排队消息未处理，已丢弃")
                    session.pop_pending_messages()
                return _RoundResult(should_exit=True)

            if not user_input:
                return _RoundResult(should_exit=False)

            # ── 斜杠命令直连；普通消息 / 队列例外命令仍走 MessageQueue ──
            if self._should_direct_command(user_input):
                await self._run_direct_command(user_input, session, state)
            else:
                completed = await _put_and_wait(
                    queue, user_input, msg_done, watch_task=self._consume_task,
                )
                if not completed:
                    # 消费者已退出：本轮未完成，主循环无法继续处理输入。
                    self._notify_consumer_gone()
                    return _RoundResult(should_exit=True)
            return _RoundResult(should_exit=False)

        except asyncio.CancelledError:
            _logger.warning("对话轮次被取消")
            self._ui.write_line("\n  ⚠ 对话轮次被取消，继续运行")
            self._force_exit.set()
            return _RoundResult(should_exit=True)
        except Exception as e:
            _logger.exception("对话轮次异常")
            self._ui.write_line(f"\n  [错误] {e}，可继续输入")
            if not msg_done.is_set():
                msg_done.set()
            return _RoundResult(should_exit=False)

    async def _handle_regular_msg(self, content: str, session, state: SessionState) -> dict:
        """处理普通用户消息；返回 ``session.run_round`` 的轮次结果。

        ★ 2026-10-22：返回结果供 ``_cli_msg_consumer`` 判断本轮是否被 ESC
        中断——流式期间提交的 ``/loop <批次数>`` 接管只在正常完成的轮后启动。
        """
        reset_interrupt_async(input_instance=self._ui.input if self._chat_ui else None)
        # ★ 重置工具计数（新轮开始）
        if self._chat_ui is not None:
            self._ui.bottom_bar.reset_tool_count()
        # 用户消息回显：统一经 ``_echo_user_message``（交互模式与单次模式
        # 都显示用户消息；斜杠命令 / exit 走同一入口，避免某条路径漏回显
        # 或重复回显）。上屏发生在 ``session.run_round`` 之前——消息先出现，
        # 思考 / 回答紧随其后。
        self._echo_user_message(content)
        result = await session.run_round(content)
        # ★ Bug3 修复：首轮消息完成后保存 checkpoint，确保异常时已成功处理的消息不丢失。
        #   中断路径在 _emit_round_events 中已调用 save_checkpoint()，此处避免重复保存。
        if not result.get("interrupted", False):
            try:
                session.save_checkpoint()
            except Exception:
                _logger.exception("_handle_regular_msg: save_checkpoint 异常，不阻断消息处理")
        state.model = session.model
        if self._chat_ui is not None:
            self._ui.bottom_bar.set_model_name(state.model)
        breached, _ = await session.run_pending_loop(max_iter=10)
        if breached:
            self._ui.write_line("\n  [错误] 系统繁忙，部分消息未能处理，请重新发送")
            session._force_state_recovery()
        # ★ 等待 ChatUI 渲染完所有待处理命令（工具输出/汇总等）
        #   确保输入提示符出现在完整渲染内容之后，不重叠。
        if self._chat_ui is not None:
            await asyncio.to_thread(self._ui.flush)
        return result

    async def _handle_command_msg(
        self,
        content: str,
        session,
        state: SessionState,
        *,
        reset_interrupt: bool = True,
    ) -> None:
        """处理 / 命令分发 — 统一走插件路径。

        Args:
            reset_interrupt: 是否在命令执行前清除中断标志（队列路径默认 True）；
                直连命令在生成期间执行时必须传 False——否则会误清用户刚发出的
                ESC / Ctrl+C 中断请求。

        ★ 命令直连（2026-10-22）：本方法同时服务消息队列路径与
          ``_run_direct_command`` 直连路径。``_command_active_depth`` 在
          整个执行期间 >0，使 render 线程的直连判定只放行只读命令，避免
          两个会改写状态的命令并发。
        """
        self._command_active_depth += 1
        try:
            if reset_interrupt:
                reset_interrupt_async(
                    input_instance=self._ui.input if self._chat_ui else None,
                )
            cmd_name = content.split()[0].lower()

            # 插件命令分发（统一路径）
            registry = get_interactive_registry()
            plugin = registry.get(cmd_name)
            if plugin is not None:
                # 确保插件绑定了当前 loop 实例（仅 InteractiveCommandPlugin 子类有此属性）
                if hasattr(plugin, 'loop') and hasattr(plugin, 'bind_loop'):
                    if plugin.loop is None or plugin.loop is not self:
                        plugin.bind_loop(self)
                state_dict = {"model": state.model, "retry": False, "prefill": ""}
                arg = content.split(maxsplit=1)[1] if len(content.split(maxsplit=1)) > 1 else ""
                from ..core.commands import CommandUiAdapter
                _ui_adapter = CommandUiAdapter()
                input_ = self._ui.input
                ctx = CommandContext(
                    messages=session.messages, state=state_dict, arg=arg,
                    build_system_prompt=session.agent.build_system_prompt,
                    get_user_input=lambda prompt="": self._ui.wait_for_user_input(
                        self._monitor, prefill=prompt, input_=input_),
                    context_manager=session.context_manager,
                    session=session,
                    config_port=getattr(session, "_config_port", None),
                    ui_adapter=_ui_adapter,
                )
                # 优先 async_execute（InteractiveCommandPlugin 子类有），
                # 否则回退到同步 execute（纯 CommandPlugin 子类）
                if hasattr(plugin, 'async_execute'):
                    handled = await plugin.async_execute(ctx)
                else:
                    handled = await asyncio.to_thread(plugin.execute, ctx)
                if handled:
                    state.model = state_dict.get("model", state.model)
                    self._ui.bottom_bar.set_model_name(state.model)
                    state.retry = state_dict.get("retry", False)
                    state.prefill = state_dict.get("prefill", "")
                    _logger.debug("_handle_command_msg: state.prefill set, len=%d, retry=%s", len(state.prefill), state.retry)
                else:
                    self._ui.write_line(f"  {YELLOW}未知命令: {content}，输入 / 查看可用命令（F1 帮助）{RESET}")
            else:
                self._ui.write_line(f"  {YELLOW}未知命令: {content}，输入 / 查看可用命令（F1 帮助）{RESET}")
        finally:
            self._command_active_depth -= 1

    async def _cli_msg_consumer(self, msg, session, state: SessionState, msg_done: asyncio.Event) -> None:
        """CLI 消息消费者：处理放入队列的所有消息（命令 + 普通消息）。

        ``_round_active`` 在整条消息处理期间为 True：此时只有只读命令
        （``direct_during_round``）可被 render 线程直连执行，其余命令继续排队。
        """
        self._round_active = True
        try:
            content = msg.content

            # ── retry 哨兵（生成轮） ──
            if content is _RETRY_SENTINEL:
                self._generation_active = True
                result = None
                try:
                    result = await _handle_retry_sentinel(session)
                finally:
                    self._generation_active = False
                # ★ 流式接管：重试轮正常完成后再启动 /loop。
                await self._maybe_start_loop_takeover(result, session, state)
                return

            # ── / 命令（队列例外命令：不开放 render 线程直连） ──
            if isinstance(content, str) and content.startswith('/'):
                await self._handle_command_msg(content, session, state)
                return

            # ── 普通用户消息（AI 生成轮：只读命令可直连） ──
            self._generation_active = True
            result = None
            try:
                result = await self._handle_regular_msg(content, session, state)
            finally:
                self._generation_active = False
            # ★ 流式接管：本轮结束后把当前轮计为 /loop 的第 1 批第 1 次运行。
            await self._maybe_start_loop_takeover(result, session, state)
        except asyncio.CancelledError:
            _logger.info("CLI 消息消费者被取消")
            raise
        except Exception as exc:
            if is_fatal_exception(exc):
                _logger.critical("CLI 消息消费者致命异常: %s", exc, exc_info=exc)
                self._force_exit.set()
            else:
                _logger.warning("CLI 消息消费者非致命异常 [non-fatal]: %s", exc, exc_info=exc)
                # ★ 给用户可见错误消息，终结"静默无响应"问题
                if self._chat_ui is not None:
                    try:
                        self._ui.write_line(
                            f"  {YELLOW}\u26a0{RESET} \u5904\u7406\u6d88\u606f\u65f6\u51fa\u9519: {exc}"
                        )
                    except Exception:
                        _logger.warning("非致命异常用户反馈写入失败", exc_info=True)
        finally:
            # ★ 异常 / 取消路径：接管请求尚未交给 LoopPlugin 时回收浮窗与状态，
            #   避免 `_loop_mode` / 浮窗残留影响后续对话。
            if self._loop_state.get("_loop_takeover") is not None:
                self._cancel_loop_takeover(session, "本轮异常结束")
            self._round_active = False
            if not msg_done.is_set():
                msg_done.set()

    # ── UI 生命周期管理 ──────────────────────────────────

    def _setup_chat_ui(self):
        """创建 ChatUI 消费者（不启动渲染线程；内核 ui 服务优先）。

        ★ 2026-12-30（启动期一直按回车导致渲染错乱修复）：创建与启动拆开
        ——``_bootstrap_runtime`` 在创建 EscapeMonitor 后先进入 cbreak
        （关闭 ICANON/ECHO）再调 ``_start_chat_ui()`` 启动渲染线程。修复前
        渲染线程创建后立即启动，而终端此时仍是规范+回显模式（直到
        ``_setup_monitor`` 里 ``monitor.start()`` 才切 cbreak，中间隔着整个
        会话创建，约 1s）：启动窗口内按 Enter 被行规程回显成 ``\\r\\n``
        混进 TUI 输出流——屏幕被额外换行挤动而同期的渲染器屏幕记账并不
        知情 → 渲染错乱（重复 banner、行错位）。
        """
        from ._ui_factory import create_chat_ui

        self._chat_ui = create_chat_ui()

    def _start_chat_ui(self):
        """启动 ChatUI 渲染线程（须在终端进入 cbreak 之后调用）。"""
        if self._chat_ui is not None:
            self._ui.start()

    def _teardown_chat_ui(self):
        """停止 ChatUI 消费者"""
        if self._chat_ui is not None:
            self._ui.stop()
            self._chat_ui = None

    # ── EscapeMonitor 生命周期管理 ───────────────────────

    def _create_monitor(self):
        """创建 EscapeMonitor 实例（仅创建，不绑定回调，不启动）。

        传入共享的 Input 实例，EscapeMonitor 仅负责原始 I/O，
        所有输入事件在 render 线程中通过 read_stdin_once() 直接分发。

        必须在 _register_session_handlers 之前调用，确保 _setup_session_and_handlers
        中 _register_session_handlers 传入的 self._monitor 为非 None 的 EscapeMonitor。
        """
        input_instance = self._ui.input
        self._monitor = EscapeMonitor(input_instance=input_instance)

    def _setup_monitor(self, session, state):
        """初始化 EscapeMonitor 并注册回调（假设 self._monitor 已由 _create_monitor 创建）

        防御性重建：若 monitor 为 None，或 monitor 曾启动后 is_alive 为 False，
        先清理再创建新实例。首次调用时 _create_monitor 已创建的未启动
        monitor（_started=False）不会被误判为需要重建，确保
        _register_session_handlers 闭包中持有的引用与最终启动的是同一实例。

        回调注册在 Input 实例上（render 线程中统一分发），
        EscapeMonitor 仅负责原始 I/O。
        """
        input_instance = self._ui.input
        if self._monitor is None or (self._monitor._started and not self._monitor.is_alive):
            if self._monitor is not None:
                try:
                    self._teardown_monitor()
                except Exception:
                    _logger.debug(
                        "_setup_monitor: teardown 已死 monitor 时异常 (预期内)",
                        exc_info=True,
                    )
            self._monitor = EscapeMonitor(input_instance=input_instance)
        # 回调设置在 Input 实例上（render 线程中统一分发）
        input_instance.set_special_key_callback(
            make_special_key_callback(self, session, state, self._chat_ui, monitor=self._monitor)
        )
        # ★ interrupt 回调注入（方向A 步骤1）：_input.py 不再直接 import
        #   src.api.interrupt_async，改为经本注入点回调 request_interrupt_async()。
        #   ESC 中断路径（_do_interrupt）行为不变：注入后仍 set 全局中断信号。
        def _on_interrupt() -> None:
            request_interrupt_async()

        input_instance.set_interrupt_callback(_on_interrupt)
        # ★ 纯 Esc 杀后台任务回调注入（2026-08-21 用户需求：按 Esc 后杀掉
        #   所有后台 bash 和 subagent）：仅纯 Esc（kind="escape"）触发；
        #   Ctrl+C/双 Esc 只走 _on_interrupt（普通中断，不杀后台任务）。
        #   置位独立 kill_background 标志 + 跨线程调度杀任务（事件循环线程
        #   执行 task.cancel；调度失败由 Agent.run interrupted 分支 /
        #   _wait_background_tasks 中断检查兜底，最终一致）。
        def _on_escape_kill() -> None:
            request_kill_background()
            if self._loop is None:
                # 防御：run() 之外调用 _setup_monitor 时 self._loop 未设置，
                # 调度跳过——由 Agent.run interrupted 分支 / _wait_background_tasks
                # 中断检查兜底（kill 标志已置位，最终一致）
                _logger.debug(
                    "_on_escape_kill: self._loop 未设置，调度跳过（由处理点兜底）",
                )
                return
            schedule_kill_all_background_tasks(self._loop)

        input_instance.set_kill_background_callback(_on_escape_kill)
        input_instance.set_echo_callback(
            lambda text, cursor_pos=-1: self._ui.refresh_bottom_bar(text, cursor_pos)
        )
        # ★ 命令直连（2026-10-22 用户需求）：Enter 提交斜杠命令时由 render
        #   线程询问是否直接调度（不写入排队输入 → 不进 MessageQueue）。
        #   回调只做判定 + call_soon_threadsafe，实际执行在事件循环中串行完成。
        input_instance.set_direct_submit_callback(
            self._make_direct_submit_callback(session, state)
        )
        # ★ 插话提交提示（2026-12 用户需求：Ctrl+Enter 生成中插话）：render
        #   线程提交插话后立即给一行提示（消息本体在 Pipeline 注入本轮时按
        #   用户消息上屏：_make_interjection_provider；本轮未注入的由
        #   _on_round_end 兜底转排队消息后走普通消息路径上屏——两者互斥，
        #   不重复显示）。提示文案明确时机：等**当前思考 / 回答 / 工具调用
        #   结束后**才生效（用户确认语义，不打断当前步骤）。
        def _on_interjection(text: str) -> None:
            if self._chat_ui is None:
                return
            try:
                self._ui.on_notification("+ 已插话（当前步骤结束后生效）")
            except Exception:
                _logger.debug("插话提示写入失败", exc_info=True)

        input_instance.set_interjection_callback(_on_interjection)
        if self._chat_ui is not None:
            self._ui.setup_completion(input_instance)
        self._monitor.start()

    def _teardown_monitor(self):
        """停止 EscapeMonitor 并恢复终端设置"""
        if self._monitor is not None:
            self._monitor.stop()
            self._monitor = None

    # ── 会话生命周期辅助 ──────────────────────────────────

    def _setup_session_and_handlers(self, loaded_data, *, push_splash: bool = True):
        """初始化会话并注册事件处理器。

        Args:
            loaded_data: 恢复的会话数据（``--load``），None 表示新会话。
            push_splash: 是否推送启动欢迎卡（交互模式 True；单次模式 False
                ——保留「单次模式」标题行，不显示欢迎卡）。
        """
        # ★ 2026-12-30（load 命令行：先品牌页、后消息内容）：交互模式
        #   （push_splash=True）下加载的历史消息不在 _setup_session 内立即
        #   显示——延后到 push_splash()（品牌页欢迎卡）之后由
        #   _display_loaded_messages 投递（SplashCmd 先入队，先上屏；随后
        #   DisplayMsgsCmd 显示历史消息）。单次模式（push_splash=False）无
        #   品牌页，保持「加载即显示」。
        session, state = _setup_session(
            loaded_data, self._chat_ui, show_messages=not push_splash,
        )
        self._ui.bottom_bar.set_model_name(state.model)
        self._ui.setup_bottom_bar()
        # 启动欢迎卡须在模型名已知后推送：卡片内容与聊天区空态同源
        # （模型/模式/主题/目录 + 操作引导），模型名未设置时无法构建。
        # 单次模式（``-p``）不推送欢迎卡：保留其原首屏「单次模式」标题行，
        # 底部框与交互模式一致（push_splash=False）。
        if push_splash:
            push = getattr(self._chat_ui, "push_splash", None)
            if callable(push):
                try:
                    push()
                except Exception:
                    _logger.debug("推送启动欢迎卡失败", exc_info=True)
        # ★ 2026-12-30（load 命令行：先品牌页、后消息内容）：品牌页之后显示
        #   加载的历史消息（push_splash 为 True 时上一步延迟了显示；单次
        #   模式已在 _setup_session 内显示，不重复）。
        if push_splash and loaded_data:
            _display_loaded_messages(session, self._chat_ui)
        _register_session_handlers(session, self._monitor, self._loop_state, self._chat_ui)
        return session, state

    def _maybe_prompt_model_setup(self, session, state) -> None:
        """首次启动未配置任何模型档案 → 显示配置引导并打开模型选择器。

        模型列表的唯一来源是模型档案（``model_profiles``）；未配置时聊天仍可
        用 RC ``model`` 兜底，但 ``Ctrl+N`` / ``/model`` 无候选可选——因此在
        启动时醒目提示「三步配置」并直接打开模型选择器，让用户当场配置；
        ``Esc`` 可稍后配置，随时 ``/models`` 重开。
        """
        try:
            from ..config.model_profiles import build_model_entries

            if build_model_entries():
                return
        except Exception:
            _logger.debug("启动模型配置检查失败", exc_info=True)
            return

        guide = (
            f"{YELLOW}  ! 尚未配置模型 —— 在模型选择器中按 a 新增："
            f"① 选提供商 ② 填模型名 ③ 填 API 密钥"
            f"（Esc 可稍后配置，随时 /models 重开）{RESET}"
        )
        for method in ("write_line", "on_notification"):
            push = getattr(self._chat_ui, method, None)
            if callable(push):
                try:
                    push(guide)
                    break
                except Exception:
                    _logger.debug("模型配置引导提示失败: %s", method, exc_info=True)

        from ..core.commands import CommandUiAdapter
        from ..core.commands._model_cmd import _open_model_view

        input_ = getattr(self._chat_ui, "input", None)
        state_dict = {"model": state.model, "retry": False, "prefill": ""}
        ctx = CommandContext(
            messages=session.messages, state=state_dict, arg="",
            build_system_prompt=session.agent.build_system_prompt,
            get_user_input=lambda prompt="": self._ui.wait_for_user_input(
                self._monitor, prefill=prompt, input_=input_),
            context_manager=session.context_manager,
            session=session,
            config_port=getattr(session, "_config_port", None),
            ui_adapter=CommandUiAdapter(),
        )
        try:
            _open_model_view(ctx)
        except Exception:
            _logger.debug("启动模型配置引导失败", exc_info=True)
            return

        # 选择器内已应用档案 → 同步会话状态（与 ``/model`` 命令路径一致）
        applied = str(state_dict.get("model") or "")
        if applied and applied != state.model:
            try:
                state.model = applied
                session.model = applied
                self._ui.bottom_bar.set_model_name(applied)
            except Exception:
                _logger.debug("同步模型配置结果失败", exc_info=True)

    async def _bootstrap_runtime(self, *, interactive: bool = True):
        """初始化 UI / 会话 / 输入监听 / 消息队列（交互与单次模式共用）。

        单次模式（``-p``）复用本方法：底部框与键盘操作走与交互模式**同一套**
        初始化（``_setup_monitor`` 启动 EscapeMonitor、绑定特殊键 / 中断 /
        echo / 补全回调），因此生成期间输入框可正常显示与操作。

        Args:
            interactive: 交互模式 True——推送欢迎卡、未配置模型档案时打开
                模型选择器引导配置；单次模式 False——保留「单次模式」标题行，
                不推送欢迎卡，模型档案由 ``run_single`` 自行检查。

        Returns:
            (session, state, queue, msg_done, consume_task)
        """
        self._force_exit.clear()
        # ★ 保存主事件循环引用：render 线程 ESC 中断经 run_coroutine_threadsafe
        #   调度杀后台任务（render 线程中 get_event_loop 必然抛错）
        self._loop = asyncio.get_running_loop()
        # ★ 命令直连状态复位 + 串行锁在运行循环内创建（Py3.9 绑定当前循环）
        self._round_active = False
        self._generation_active = False
        self._command_active_depth = 0
        self._direct_cmd_lock = asyncio.Lock()
        self._direct_tasks.clear()

        # ── 初始化 ChatUI（仅创建；渲染线程延后到终端进入 cbreak 之后启动） ──
        self._setup_chat_ui()

        # ── 创建 EscapeMonitor 实例（需在 _setup_session_and_handlers 之前，
        #    确保 _register_session_handlers 传递的 monitor 非 None） ──
        # ★ 初始化顺序确认（2026-07-31 方向F）：_create_monitor →
        #   _setup_session_and_handlers → _setup_monitor 顺序为既有约束（注释强调），
        #   Builder 模式改造改动大且当前顺序已有注释约束 → **标记 P2 遗留**，保留现状。
        self._create_monitor()

        # ★ 2026-12-30（启动期一直按回车导致渲染错乱修复）：渲染线程启动前
        #   先把终端切到 cbreak（关闭 ICANON/ECHO）——修复前渲染线程先启动、
        #   终端仍是规范+回显模式（直到 _setup_monitor 里 monitor.start() 才
        #   切），启动窗口内按键被行规程回显（Enter → "\r\n"）混入 TUI 输出
        #   流：屏幕被额外换行挤动而同期的渲染器屏幕记账并不知情 → 渲染错乱
        #   （重复 banner、行错位）。cbreak 提前进入后启动期按键不再回显；
        #   此前堆在输入队列里的按键字节由 monitor.start() 的 tty.setcbreak
        #   （TCSAFLUSH）清掉（启动期按键丢弃，用户重按即可）。
        self._monitor.apply_monitor_settings()

        # ── 启动渲染线程（此后开始上屏） ──
        self._start_chat_ui()

        # ── 初始化会话 ──
        session, state = self._setup_session_and_handlers(
            self._loaded_data, push_splash=interactive,
        )
        # 启动 30s 周期自动保存：覆盖加载后编辑 / 命令修改等非对话轮次变更。
        session.start_autosave()

        # ── 初始化 EscapeMonitor 回调并启动（输入框操作能力的唯一来源） ──
        self._setup_monitor(session, state)

        # ── 启动检查：未配置任何模型档案 → 显示配置引导并打开模型选择器 ──
        if interactive:
            self._maybe_prompt_model_setup(session, state)

        # ── 创建 MessageQueue + 消费者 ──
        queue = _create_message_queue()
        self._message_queue = queue
        msg_done = asyncio.Event()
        self._msg_done_ref = msg_done

        # ★ 用户输入优先（2026-10-19 用户需求）：注入「待处理用户输入」探测
        #   ——agent 等待后台 bash/subagent 期间，消息队列一有用户消息即停止
        #   等待、结束当前轮，由下方消费者取走并处理该条消息（后台任务继续
        #   运行，不杀不标记 managed_by_tool）。
        pending_probe = _make_pending_input_probe(queue, self._ui.input)
        try:
            agent_obj = getattr(session, "agent", None)
            set_probe = getattr(agent_obj, "set_pending_input_probe", None)
            if callable(set_probe):
                set_probe(pending_probe)
        except Exception:
            _logger.debug("注入待处理用户输入探测失败（不影响主流程）", exc_info=True)

        # ★ 插话消息（2026-12 用户需求：Ctrl+Enter 生成中插话）：注入「插话
        #   消息」提供者——Pipeline 每个模型调用步骤前取出并注入本轮上下文
        #   （不打断当前生成）。取到时按用户消息上屏；本轮结束仍未注入的由
        #   _on_round_end 兜底转排队消息。注入失败不影响主流程。
        try:
            agent_obj = getattr(session, "agent", None)
            set_provider = getattr(agent_obj, "set_interjection_provider", None)
            if callable(set_provider):
                set_provider(
                    _make_interjection_provider(self._ui.input, self._chat_ui)
                )
        except Exception:
            _logger.debug("注入插话消息提供者失败（不影响主流程）", exc_info=True)

        consume_task = asyncio.create_task(queue.async_consume(lambda msg: self._cli_msg_consumer(msg, session, state, msg_done)))
        consume_task.add_done_callback(self._check_consumer_exception)
        self._consume_task = consume_task
        return session, state, queue, msg_done, consume_task

    async def _shutdown_runtime(self, session, consume_task) -> None:
        """停止输入监听 / 消息队列消费者 / UI（交互与单次模式共用）。

        ★ 停止顺序（2026-12-07 退出挂死修复）：
          1. 先停输入监听（避免用户继续输入）；
          2. ``queue.stop()`` 置 ``_running=False`` 并投哨兵——``async_consume``
             的 while 条件据此在 callback 返回后立即结束；
          3. ``consume_task.cancel()`` 中断进行中的生成，并以**有限时长**等待
             其结束：取消可能被下层降级为「正常完成」（ESC 语义），此时靠
             第 2 步的停止标志保证循环退出；仍不退出则告警放弃，绝不永久阻塞；
          4. 最后才拆 ChatUI——修复前在取消**之前**就拆 UI，取消期间仍在
             产生的内容命令全部落在已停止的渲染线程上被丢弃。
        """
        self._msg_done_ref = None
        queue = self._message_queue
        self._message_queue = None
        self._consume_task = None
        # ★ 取消未完成的直连命令任务（避免退出后仍有命令在写 UI）
        for task in list(self._direct_tasks):
            task.cancel()
        if self._direct_tasks:
            await asyncio.gather(*self._direct_tasks, return_exceptions=True)
        self._direct_tasks.clear()
        self._direct_cmd_lock = None
        self._round_active = False
        self._generation_active = False
        self._command_active_depth = 0
        try:
            session.stop_autosave()
        except Exception:
            _logger.debug("停止定时自动保存失败（非关键）", exc_info=True)
        self._teardown_monitor()
        # ── 消费者有序停止：先置停止标志（能返回就返回），再取消，等待有上限 ──
        if queue is not None:
            stop_queue = getattr(queue, "stop", None)
            if callable(stop_queue):
                try:
                    await stop_queue()
                except Exception:
                    _logger.debug("停止消息队列异常（忽略）", exc_info=True)
        consume_task.cancel()
        try:
            await asyncio.wait_for(consume_task, timeout=_CONSUME_SHUTDOWN_TIMEOUT)
        except asyncio.TimeoutError:
            _logger.warning(
                "消息队列消费者 %.0fs 内未退出，放弃等待（避免退出挂死）",
                _CONSUME_SHUTDOWN_TIMEOUT,
            )
        except asyncio.CancelledError:
            _logger.debug("消息队列消费者已取消（正常退出路径）")
        except Exception:
            _logger.debug("消息队列消费者退出异常（忽略）", exc_info=True)
        self._teardown_chat_ui()

    async def run(self) -> None:
        """执行交互模式主循环"""
        session, state, queue, msg_done, consume_task = await self._bootstrap_runtime()

        try:
            while True:
                if self._force_exit.is_set():
                    _exit_save_and_stop(session, self._chat_ui)
                    break
                result = await self._handle_round(session, state, queue, msg_done)
                if result.should_exit:
                    _exit_save_and_stop(session, self._chat_ui)
                    break
        except BaseException as exc:
            if isinstance(exc, SystemExit):
                raise
            if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)):
                _logger.info("交互模式被用户中断")
            else:
                _logger.critical("交互模式未捕获异常", exc_info=True)
            try:
                _exit_save_and_stop(session, self._chat_ui)
            except Exception:
                _logger.exception("异常路径保存会话失败")
            _logger.info("异常路径：终端设置已恢复")
            raise
        finally:
            await self._shutdown_runtime(session, consume_task)

    async def run_single(self, prompt_text: str) -> None:
        """执行单次问答模式（``-p``）：首条消息自动发送，无排队输入即退出。

        与交互模式共用 ``_bootstrap_runtime``（完整 UI + EscapeMonitor 输入
        接线），因此底部框在生成期间与正常打开一致地显示和操作：可输入文字、
        按 Enter 排队、Esc 中断、Ctrl+G 外部编辑、Ctrl+D 退出、Tab 补全等。

        生成期间按 Enter 提交的输入由 ``_on_round_end`` 转入
        ``_loop_state['queued_input']``；本轮结束后逐条按正常输入路由处理
        （斜杠命令直连 / 普通消息进 MessageQueue），直到没有新的排队输入、
        用户提交 ``exit`` 或中断。无排队输入时立即保存并退出（保持脚本语义：
        无人值守调用不会挂起）。

        ★ 首屏顺序（2026-12-07 用户需求）：先显示「> Chat · 单次模式」标题行
        + 分隔线，**再**显示用户消息（首条 prompt 与生成期间排队的输入）。
        渲染命令按 ``(priority, seq)`` 小根堆出队，``UserMsgCmd``（NORMAL=2）
        优先于 ``WriteLineCmd``（LOW=3）——若写完标题立即投递 prompt，用户
        消息会插到标题之前；因此标题写入后先 ``flush`` 排空队列，再进入输入
        路由。
        """
        session, state, queue, msg_done, consume_task = await self._bootstrap_runtime(
            interactive=False,
        )

        try:
            from ..core.constants import CYAN, DIM, YELLOW
            from ..tui._screen import narrow_sep_width

            _sep_w = narrow_sep_width(30)
            self._ui.write_line(f"{CYAN}  > Chat{RESET} {DIM}· 单次模式{RESET}")
            self._ui.write_line(f"{DIM}  {'─' * _sep_w}{RESET}")
            # ★ 先让标题行/分隔线真正上屏（排空渲染命令队列），再投递首条
            #   prompt：否则 USER_MSG（优先级高于 WRITE_LINE）会被先渲染，
            #   用户消息出现在「单次模式」标题之上。
            await asyncio.to_thread(self._ui.flush)

            notice = missing_model_profile_notice()
            if notice:
                self._ui.write_line(f"{YELLOW}  ! {notice}{RESET}")
                _exit_save_and_stop(session, self._chat_ui)
                return

            # 首条消息与正常输入同路由：斜杠命令直连，普通消息进队列。
            round_completed = True
            if self._should_direct_command(prompt_text):
                await self._run_direct_command(prompt_text, session, state)
            else:
                # ★ 单次模式必须等到本轮**真正完成**（消费者置位 msg_done）才
                #   进入退出路径：不能按固定秒数把「等待超时」当成「本轮完成」
                #   ——历史缺陷会让超过该秒数的长回答被截断、UI 被拆掉。
                #   唯一放弃条件是消费者任务退出（已无人能处理后续消息）。
                round_completed = await _put_and_wait(
                    queue, prompt_text, msg_done, watch_task=consume_task,
                )
                if not round_completed:
                    self._notify_consumer_gone()

            # 生成期间用户按 Enter 排队的输入：逐条处理（可多条），直到没有新排队输入。
            while round_completed and not self._force_exit.is_set():
                queued_items = self._pop_queued_inputs()
                if not queued_items:
                    break
                stop = False
                for queued in queued_items:
                    if await self._dispatch_queued_input(
                        queued, session, state, queue, msg_done,
                    ):
                        stop = True
                        break
                if stop:
                    break

            # 单次模式回答完立即保存退出：等标题（最多 10s）再保存。
            await await_title_before_save(session)
            _exit_save_and_stop(session, self._chat_ui)
        except BaseException as exc:
            if isinstance(exc, SystemExit):
                raise
            if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)):
                _logger.info("单次模式被用户中断")
            else:
                _logger.critical("单次模式未捕获异常", exc_info=True)
            try:
                _exit_save_and_stop(session, self._chat_ui)
            except Exception:
                _logger.exception("单次模式异常路径保存会话失败")
            raise
        finally:
            await self._shutdown_runtime(session, consume_task)


async def run_interactive_mode_async(loaded_data: dict | None = None):
    """交互式对话模式（异步版）"""
    loop = InteractiveLoop(loaded_data)
    await loop.run()
