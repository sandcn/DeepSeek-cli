"""Agent 基类 — 纯消息管理

提供公共的消息追加和沙盒同步方法。
保持核心逻辑简单，工具调用等复杂行为由 Agent 子类实现。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import weakref
from collections import deque
from typing import Any, Callable

from .sandbox_manager import get_sandbox_manager, set_current_message_index
from .._unicode_text import sanitize_surrogates_deep

_logger = logging.getLogger(__name__)

# ── 全局活跃 Agent 注册表（ESC 中断杀后台任务用） ──────────
# weakref.WeakSet：Agent/SubAgent 实例被 GC 后自动移除，无需显式注销，
# 避免生命周期管理遗漏导致的内存泄漏或悬挂引用。主 Agent 与所有
# SubAgent 实例在 BaseAgent.__init__ 中注册；ESC 中断时
# kill_all_active_background_tasks() 遍历本表统一杀掉全部后台任务
# （bash + subagent，含 managed_by_tool 的）。
_active_agents: "weakref.WeakSet[BaseAgent]" = weakref.WeakSet()
_active_agents_lock = threading.Lock()

# ── 已完成 Agent 快照（subagent_opt op=list 展示用） ──────
# _active_agents 是弱引用：SubAgent 结束后实例随时可能被 GC，仅靠它无法让
# 「已完成的 agent」继续出现在 subagent_opt(op=list) 里（用户需求 2026-11-04：
# 完成的 subagent 也必须能列出）。SubAgent.run() 收尾时调用
# record_finished_agent() 写入本有界历史（强引用快照，只含展示字段，不含
# 消息与结果，避免上下文/内存膨胀）；超过上限的最旧快照自动淘汰。
_FINISHED_AGENTS_LIMIT: int = 50
_finished_agents: "deque[dict]" = deque(maxlen=_FINISHED_AGENTS_LIMIT)
_finished_agents_lock = threading.Lock()

# ── 后台 bash 任务自动等待超时（防无限卡死） ──────────────
# 前台 bash 超过 timeout 秒 + 2 秒宽限（默认 60 秒，bash 工具 timeout 参数可调）会自动转后台（命令不终止），
# 转后台后任务可能长期运行（长时/交互式命令）。_process_background_tasks
# 在等待这类任务时必须有一个有界上限，否则任一长时 bash 任务会让
# Agent/SubAgent 无限阻塞——用户侧现象：多个 SubAgent 并发执行时，
# 只要一个 SubAgent 的 bash 命令长时间不退出，整个并行执行永久卡死。
# 超时后未完成任务被标记为 bash_opt 管理（模型已拿到 task_id），
# 由模型经 bash_opt 工具主动 wait_all/kill 管理，不再自动阻塞对话。
_BACKGROUND_WAIT_TIMEOUT: float = 120.0


def _parse_bash_result_fields(result: str) -> tuple[str, str, "int | None"]:
    """解析 bash 工具的三元 JSON 结果为 (stdout, stderr, returncode) 三元组。

    bash 工具返回给大模型的结构为 ``{"stdout", "stderr", "returncode"}``；
    后台任务完成时该 JSON 字符串存入任务记录 ``result`` 字段。本函数供
    ``_complete_background_task``（写入时展开为独立字段）与消费侧
    （bash_opt wait_all / _collect_done_background_messages）解析复用。

    回退语义：result 不是合法三元 JSON（旧格式纯文本、空串、异常路径
    文本）时返回 ``(result, "", None)``——原文进 stdout、无退出码。

    Args:
        result: bash 工具结果字符串（三元 JSON 或任意文本）。

    Returns:
        (stdout, stderr, returncode) 三元组；returncode 解析失败时为 None。
    """
    if not result:
        return ("", "", None)
    try:
        data = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return (result, "", None)
    if isinstance(data, dict) and "returncode" in data:
        rc = data.get("returncode")
        # 校验 returncode 为 int（bash 返回字符串 "0" 等异常形态时置 None，
        # 保持下游 json.dumps 输出的 returncode 类型与 int 约定一致）
        if not isinstance(rc, int):
            rc = None
        return (
            str(data.get("stdout", "") or ""),
            str(data.get("stderr", "") or ""),
            rc,
        )
    return (result, "", None)


def _parse_bash_result_duration_ms(result: str) -> "int | None":
    """解析 bash 工具结果 JSON 中的 ``duration_ms``（命令运行时长，毫秒）。

    bash 工具返回给大模型的 JSON 为 ``{"stdout", "stderr", "returncode",
    "duration_ms"}``；本函数从同一字符串取出 ``duration_ms``，供后台任务
    记录、``_collect_done_background_messages`` 结果消息与 ``bash_opt``
    ``op=wait_all`` 复用。

    回退语义：空串 / 非 JSON / 非对象 / 无 ``duration_ms`` / 非数值时返回
    ``None``（旧格式结果没有运行时长）；负数按 0 处理。

    Args:
        result: bash 工具结果字符串（三元 JSON + ``duration_ms``）。

    Returns:
        非负整数毫秒；无法解析时为 None。
    """
    if not result:
        return None
    try:
        data = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("duration_ms")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return max(0, int(round(value)))


def _serialize_tool_arguments(arguments: Any) -> str:
    """安全序列化 tool_call arguments 为 JSON 字符串。

    处理 None/str/dict 三种输入类型，异常时回退为错误描述 JSON。
    """
    if arguments is None:
        return ""
    if isinstance(arguments, str):
        return arguments
    try:
        return json.dumps(arguments, ensure_ascii=False)
    except (TypeError, ValueError) as e:
        _logger.warning("工具参数序列化失败: %s", e)
        return json.dumps({"error": "序列化失败", "raw": str(arguments)[:500]}, ensure_ascii=False)


def _build_tool_calls_payload(tool_calls: list[dict]) -> list[dict]:
    """将原始 tool_calls 转换为 API 兼容格式。

    为每个 tool_call 添加 type="function" 和嵌套的 function 结构。
    """
    processed = []
    for tc in tool_calls:
        processed.append({
            "id": tc.get("id", ""),
            "type": "function",
            "function": {
                "name": tc.get("name", ""),
                "arguments": _serialize_tool_arguments(tc.get("arguments")),
            },
        })
    return processed


def _merge_background_result_messages(messages: list[str]) -> str:
    """把多条后台任务结果合并为一条用户消息内容。

    合并规则：
      - 空列表 → 空串（调用方不插入消息）；
      - 单条 → 原样返回（保持既有单个 JSON 对象格式，单任务场景零变化）；
      - 多条 → JSON 数组（每项与单条 JSON 对象格式一致）；任一条不是合法
        JSON 时回退为换行拼接，保证结果不丢。

    Args:
        messages: 后台任务结果消息列表（JSON 字符串）

    Returns:
        合并后的用户消息文本；空列表时为空串。
    """
    if not messages:
        return ""
    if len(messages) == 1:
        return messages[0]
    parsed: list[Any] = []
    for content in messages:
        try:
            parsed.append(json.loads(content))
        except (TypeError, ValueError):
            return "\n".join(messages)
    return json.dumps(parsed, ensure_ascii=False)


# 非ABC：为 Agent/SubAgent 提供共享消息操作
class BaseAgent:
    """消息管理基类（非ABC）——为 Agent/SubAgent 提供 add_user_message/_append_tool_result 等共享的消息操作。注意：这不是抽象基类，不含抽象方法。"""

    def __init__(self):
        self.messages: list[dict] = []
        self.model: str | None = None
        self.tools: list[dict] = []
        # ── Agent 标识（文件沙盒锁 / 工具审计）──────────────────
        # 主 Agent 恒为 "main"；SubAgent 在 __init__ 中覆盖为唯一 label
        # （后台 subagent 为 task_id "sa-xxx"）。resolve_agent_id 优先读取
        # 本属性，缺失时才回退 label。
        self.agent_id: str = "main"
        # ── Agent 类型（subagent_opt op=list 对外展示）────────────
        # 主 Agent 恒为 "main"；SubAgent 在 __init__ 中覆盖为派发类型
        # （map/review/plan/execute）。注意与工具层 ``Func.agent_type``
        # （调用方类型）无关，语义是「本 Agent 实例自身是什么类型」。
        self.agent_type: str = "main"
        # ── 实例是否已结束 ──────────────────────────────────────
        # SubAgent.run() 的 finally 置位（收尾即视为结束）；list_active_agents
        # 据此不把「已结束但尚未被 GC」的 SubAgent 当作当前 agent 列出。
        self._agent_finished: bool = False
        # ── 后台任务列表（task_id → 任务记录） ──
        # ★ 两类后台任务使用**独立**列表（2026-08-18）：
        #   - _background_tasks：bash 后台任务（bash timeout 为负数 / 自动转后台），
        #     task_id 恒为 "bg-xxx"，主 Agent 与 SubAgent
        #     都持有（SubAgent 内可跑 bash 后台任务）
        #   - _subagent_tasks：subagent 后台任务（subagent 直接后台执行），
        #     task_id 恒为 "sa-xxx"，**仅主 Agent（Agent 类）独有**——
        #     后台 subagent 仅主 Agent 可派发（白名单排除 + 运行时校验），
        #     SubAgent 不持有该表，在 Agent.__init__ 中显式初始化
        # 两列表互不共享：bash_opt 只操作 _background_tasks，subagent_opt
        # 只操作 _subagent_tasks——误传对方 task_id 时天然查不到记录，从
        # 结构上杜绝跨类型误操作（工具内部另有 task_id 前缀校验双保险）。
        self._background_tasks: dict[str, dict] = {}
        # ── 待处理用户输入探测（等待后台任务时优先消费用户消息） ──
        # 上层（app_loop / clawbot）在创建消息队列后注入：回调返回 True
        # 表示消息队列中已有待处理的用户消息。_wait_background_tasks 在
        # 等待后台 bash/subagent 期间轮询它——有用户消息即提前结束等待
        # （后台任务继续运行、不杀不标记 managed_by_tool），让当前轮尽快
        # 结束、由消息队列消费者取走并处理该条用户消息。
        # SubAgent 不注入（用户消息只属于主 Agent），默认 None 行为不变。
        self._pending_input_probe: Callable[[], bool] | None = None
        # 上层（app_loop）注入：返回并清空「插话消息」列表（生成中用户按
        # Ctrl+Enter 提交、尚未注入本轮上下文的文本）。Pipeline 在每个模型
        # 调用步骤前经 ``drain_interjections`` 取出并追加为 user 消息——
        # 不打断当前模型请求、轮内注入（工具循环下一步模型即可看到）。
        # SubAgent 不注入，默认 None（无插话来源）。
        self._interjection_provider: Callable[[], list[str]] | None = None
        # ── Agent 收件箱（subagent_opt op="send_msg" 插话） ─────────
        # 其他 agent 经 ``subagent_opt(op="send_msg", task_id=..., content=...)``
        # 投递给本 agent 的用户消息，格式为 JSON：
        #   {"from": "<发送方 agent id>", "content": "<内容>"}
        # 消息先入本队列，由 agent 在**模型调用步骤边界**（SubAgent 主循环
        # 每轮开始 / Pipeline 每步前 ``_inject_interjections``）经
        # ``_inject_inbox_messages`` 取出并追加为 user 消息——不打断进行中
        # 的模型调用或工具执行（与 Ctrl+Enter 插话同一时机语义）。
        # 主 Agent 与 SubAgent 均持有（SubAgent 构造时还会转入主 Agent 后台
        # 任务记录里 pending_messages 的早到消息）。
        self._inbox_messages: deque[str] = deque()
        # 收件箱唤醒事件（惰性创建，见 ``_get_inbox_event``）：deliver_user_message
        # 入队时 set、drain_inbox_messages 清空时 clear——供 subagent_opt 的
        # wait / wait_all 在等待后台任务期间即时感知收件箱新消息。
        self._inbox_event: asyncio.Event | None = None
        # 最近一次 _wait_background_tasks 是否因「有待处理用户输入」提前退出
        # （_process_background_tasks / _process_subagent_tasks 据此跳过超时
        #  降级分支，不把未完成任务误标记为 managed_by_tool）。
        self._background_wait_preempted: bool = False
        # ── /loop 续跑提词钩子（仅主 Agent 的 run() 末尾调用） ──
        # 由 ChatSession 注入（LoopPromptService.on_agent_round_end）：在
        # pipeline 一轮完成之后、等待后台 bash/subagent **之前**同步生成
        # 下一轮提词。未处于 /loop 模式时服务未 arm，钩子内部直接返回。
        self._loop_prompt_hook: Callable[[], Any] | None = None
        # ★ 注册到全局活跃 Agent 注册表（ESC 中断时统一杀掉所有后台任务）
        with _active_agents_lock:
            _active_agents.add(self)

    # ── 待处理用户输入探测 ────────────────────────────

    def set_pending_input_probe(self, probe: Callable[[], bool] | None) -> None:
        """注入/清除「待处理用户输入」探测回调。

        探测回调在**事件循环线程**中同步调用，须快速返回且不得阻塞；
        返回 True 表示消息队列已有待处理用户消息。

        Args:
            probe: 无参可调用对象；None 表示清除探测（恢复默认等待语义）。
        """
        self._pending_input_probe = probe

    def set_loop_prompt_hook(self, hook: Callable[[], Any] | None) -> None:
        """注入/清除 ``/loop`` 续跑提词钩子（由 ChatSession 接线）。

        钩子在主 Agent 的 ``run()`` 中、pipeline 一轮完成之后、等待后台
        bash/subagent **之前**被 ``await``；未处于 ``/loop`` 模式时钩子内部
        直接返回（服务未 arm），普通对话不产生额外模型请求。

        Args:
            hook: 无参可等待对象（返回 None 亦可）；None 表示清除。
        """
        self._loop_prompt_hook = hook

    async def _maybe_generate_loop_prompt(self) -> None:
        """在后台任务等待前调用 ``/loop`` 续跑提词钩子（异常不阻断主链路）。"""
        hook = getattr(self, "_loop_prompt_hook", None)
        if hook is None:
            return
        try:
            result = hook()
            if hasattr(result, "__await__"):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.warning(
                "/loop 续跑提词钩子异常（不阻断主对话）", exc_info=True,
            )

    def _has_pending_user_input(self) -> bool:
        """返回消息队列中是否有待处理的用户消息（探测失败视为无）。"""
        probe = getattr(self, "_pending_input_probe", None)
        if probe is None:
            return False
        try:
            return bool(probe())
        except Exception:
            _logger.debug("待处理用户输入探测失败", exc_info=True)
            return False

    # ── 插话消息（Ctrl+Enter 生成中插话，轮内注入） ───────────────

    def set_interjection_provider(self, provider: Callable[[], list[str]] | None) -> None:
        """注入/清除「插话消息」提供者回调。

        生成中用户按 Ctrl+Enter 提交的插话文本由本提供者在**事件循环线程**
        中取出（取出即清空），须快速返回、不得阻塞；返回文本列表。
        Pipeline 在每个模型调用步骤前经 ``drain_interjections`` 调用，取到的
        文本追加为当前轮 user 消息（不打断当前模型请求）。
        None 表示无插话来源（SubAgent / 单测默认）。

        Args:
            provider: 无参可调用对象，返回 ``list[str]``；None 表示清除。
        """
        self._interjection_provider = provider

    def drain_interjections(self) -> list[str]:
        """取出并清空待注入的插话消息（provider 缺失/异常返回空列表）。

        Returns:
            插话文本列表（FIFO 顺序；过滤非 str 与空串）。
        """
        provider = getattr(self, "_interjection_provider", None)
        if provider is None:
            return []
        try:
            items = provider()
        except Exception:
            _logger.debug("插话消息提供者异常", exc_info=True)
            return []
        if not items:
            return []
        if isinstance(items, str):
            items = [items]
        try:
            return [item for item in items if isinstance(item, str) and item]
        except TypeError:
            return []

    # ── Agent 收件箱（subagent_opt op="send_msg" 插话；send_msg 仅子代理可用） ──

    @staticmethod
    def build_user_message(sender_id: str, content: str) -> str:
        """拼装收件箱消息的 JSON 文本：``{"from": 发送方 id, "content": 内容}``。

        唯一拼装点：``content`` 是**纯文本**消息内容（caller 传的 send_msg
        content 参数不是 JSON），``from`` 取发送方 agent id；JSON 在**投递到
        目标 agent 时**（收件箱入队 / pending 转入收件箱）才由本方法拼装，
        调用方不要自行包 JSON。
        """
        payload = {"from": str(sender_id), "content": str(content)}
        return json.dumps(payload, ensure_ascii=False)

    def deliver_user_message(self, sender_id: str, content: str) -> dict:
        """把一条来自 ``sender_id`` 的消息放入本 agent 收件箱。

        供 ``subagent_opt(op="send_msg")`` 使用（send_msg 仅子代理调用，主
        Agent 收件箱里的消息来自子代理）：``content`` 为**纯文本**消息内容，
        本方法（投递到本 agent 时）才把它拼成 JSON
        ``{"from": "<发送方 agent id>", "content": "<内容>"}`` 入队，由本
        agent 在下一个模型调用步骤边界经 ``_inject_inbox_messages`` 追加为
        user 消息（不打断进行中的模型调用 / 工具执行）；主 Agent 在
        ``subagent_opt`` 的 wait / wait_all 等待期间会经事件被唤醒并读取。

        Args:
            sender_id: 发送方 Agent 标识（``resolve_agent_id``，子代理为
                ``"sa-xxx"``）。
            content: 纯文本消息内容（不是 JSON）。

        Returns:
            已入队的 payload 字典 ``{"from": sender_id, "content": content}``。
        """
        payload = {"from": str(sender_id), "content": str(content)}
        self._inbox_messages.append(self.build_user_message(sender_id, content))
        # 唤醒正在等待收件箱消息的 subagent_opt wait / wait_all
        event = getattr(self, "_inbox_event", None)
        if event is not None and not event.is_set():
            event.set()
        return payload

    def has_inbox_messages(self) -> bool:
        """收件箱是否有待注入的消息。"""
        return bool(self._inbox_messages)

    def drain_inbox_messages(self) -> list[str]:
        """取出并清空收件箱全部消息（FIFO 顺序，JSON 字符串列表）。"""
        items = list(self._inbox_messages)
        self._inbox_messages.clear()
        # 收件箱已清空：清掉唤醒事件，等待方重新检查收件箱后会重新挂起
        event = getattr(self, "_inbox_event", None)
        if event is not None:
            event.clear()
        return items

    def _get_inbox_event(self) -> asyncio.Event:
        """返回收件箱唤醒事件（惰性创建）。

        ``deliver_user_message`` 入队时 set、``drain_inbox_messages`` 清空时
        clear；供 ``subagent_opt`` 的 wait / wait_all 在等待后台任务期间用
        ``asyncio.wait`` 同时监听「任务完成」与「收件箱新消息」，收到消息即
        提前返回；子代理的 ``subagent_opt(op="wait_msg")`` 也经本事件等待
        收件箱消息（必须带正数超时）。

        须在运行中的事件循环内首次调用（Python 3.9 的 ``asyncio.Event()``
        在构造时绑定当前事件循环），因此不在 ``__init__`` 内创建。
        """
        event = getattr(self, "_inbox_event", None)
        if event is None:
            event = asyncio.Event()
            self._inbox_event = event
        return event

    def _adopt_pending_inbox(self, tasks, task_id: str) -> int:
        """转入主 Agent 任务记录里暂存的待投递收件箱消息（send_msg 早到消息）。

        ``subagent_opt(op="send_msg")`` 在 SubAgent 实例创建前投递时把
        ``{"from", "content"}`` 原始数据（content 为纯文本，**尚未拼 JSON**）
        暂存在主 Agent ``_subagent_tasks[task_id]["pending_messages"]``；
        SubAgent 构造（即真正投递到本目标 agent）时调用本方法把这些消息
        **拼成 JSON** 后转入自身收件箱。

        兼容旧格式：pending 项为 JSON 字符串时原样转入（不再二次拼装）。

        Args:
            tasks: 主 Agent 的 ``_subagent_tasks`` 表（非 dict / None 直接返回 0）。
            task_id: 本 SubAgent 的 task_id（任务记录键，即 label）。

        Returns:
            转入的条数。
        """
        rec = tasks.get(task_id) if isinstance(tasks, dict) else None
        if not isinstance(rec, dict):
            return 0
        pending = rec.pop("pending_messages", None)
        if not pending:
            return 0
        count = 0
        for item in pending:
            if isinstance(item, dict) and "content" in item:
                # 新格式：原始 {"from", "content"}（纯文本）→ 投递时拼 JSON
                self._inbox_messages.append(
                    self.build_user_message(item.get("from", ""), item.get("content", "")),
                )
                count += 1
            elif isinstance(item, str) and item:
                # 旧格式（已是 JSON 字符串）：原样转入，不再二次拼装
                self._inbox_messages.append(item)
                count += 1
        return count

    def _inject_inbox_messages(self) -> bool:
        """把收件箱消息逐条追加为 user 消息，返回是否有注入。

        由 SubAgent 主循环（每轮模型调用前 / 无工具调用返回前）与
        ``pipeline._inject_interjections``（每步模型调用前）调用——插入时机
        与 Ctrl+Enter 插话一致：等当前思考 / 回答 / 工具调用结束后生效。
        """
        items = self.drain_inbox_messages()
        for text in items:
            self.add_user_message(text)
        return bool(items)

    # ── 沙盒索引同步 ──────────────────────────────────

    def _sync_sandbox_index(self, msg_index: int | None = None) -> None:
        """同步沙盒管理器的消息索引到指定消息位置。

        SubAgent 设置 _skip_sandbox_update=True 阻止此更新，
        避免多个并发 SubAgent 的 thread local 互相覆盖。

        Args:
            msg_index: 目标消息索引。为 None 时取当前消息列表末尾。
        """
        if getattr(self, '_skip_sandbox_update', False):
            return
        sandbox_manager = get_sandbox_manager()
        if not sandbox_manager:
            return
        idx = msg_index if msg_index is not None else (len(self.messages) - 1 if self.messages else 0)
        sandbox_manager.update_message_index(idx)
        set_current_message_index(idx)

    # ── 消息管理 ──────────────────────────────────────

    # ── 上下文压缩（dsh 同款，所有 Agent 通用） ──────────

    def _context_manager(self):
        """返回本 Agent 的 ContextManager（不存在时为 None）。"""
        return getattr(self, "context_manager", None)

    def maybe_compact(self) -> bool:
        """自动压缩检查（dsh ``agent/pre-step`` 等价物）。

        自动执行条件：
          - ``compaction.enabled`` 为真且 ``auto`` 为真 → 走 dsh 同款引擎；
          - ``compaction.enabled`` 为假（引擎禁用）→ 仍调用
            ``check_and_compress``，由其回退到内置策略链（该链同样尊重
            自动全量压缩阈值 ``auto_force_compress_threshold`` 与窗口上限）
            ——与手动 ``/compact`` 语义一致，避免「引擎禁用时自动压缩完全
            失效、手动却能压」的矛盾；
          - ``compaction.enabled`` 为真但 ``auto`` 为假 → 不自动压缩
            （用户显式关闭自动压缩）。

        未达阈值 / 配置关闭时静默返回。主 Agent 与 SubAgent 共用本方法，
        SubAgent 在每次模型调用前调用。

        Returns:
            True 表示执行了一次压缩检查（不代表一定发生压缩）。
        """
        cm = self._context_manager()
        if cm is None:
            return False
        engine = cm._get_engine() if hasattr(cm, "_get_engine") else None
        if engine is not None:
            try:
                # ★ 仅「引擎启用且自动关闭」时跳过；引擎禁用交给
                #   check_and_compress 回退策略链（仍尊重 auto_force 阈值）。
                if engine.is_enabled() and not engine.is_auto():
                    return False
            except Exception:
                _logger.debug("读取压缩开关失败", exc_info=True)
                return False
        try:
            cm.check_and_compress(force=False)
            return True
        except Exception:
            _logger.debug("自动压缩检查失败", exc_info=True)
            return False

    def compact_context(self, force: bool = True):
        """手动执行一次上下文压缩（``/compact`` 使用）。

        Args:
            force: 是否强制压缩（跳过阈值判定）。

        Returns:
            ContextManager.check_and_compress 的返回值；无上下文管理器时 None。
        """
        cm = self._context_manager()
        if cm is None:
            return None
        return cm.check_and_compress(force=force)

    def recover_context_overflow(self) -> bool:
        """上下文窗口溢出恢复：强制压缩并返回是否发生了缩减。

        供模型调用失败（提供方确认溢出）后的重试路径调用；未启用压缩 /
        无可安全范围时返回 False。
        """
        cm = self._context_manager()
        if cm is None or not hasattr(cm, "compact_for_overflow"):
            return False
        try:
            result = cm.compact_for_overflow()
        except Exception:
            _logger.debug("上下文溢出恢复失败", exc_info=True)
            return False
        return bool(result is not None and getattr(result, "success", False))

    def _refresh_context_usage(self) -> None:
        """消息变更后刷新上下文使用率全局快照（TUI 模式行行首动态刷新）。

        ContextManager.refresh_usage() 为 O(len(messages)) 懒同步（长度变化
        才全量 resync，否则复用缓存）——消息追加属低频路径，TUI 渲染线程
        读取侧仍每帧 O(1)。SubAgent 无 context_manager（getattr 防御跳过）。
        """
        cm = getattr(self, "context_manager", None)
        if cm is None:
            return
        try:
            cm.refresh_usage()
        except Exception:
            _logger.debug("消息变更后刷新上下文使用率失败", exc_info=True)

    def add_user_message(self, content: str | None) -> None:
        """添加用户消息到消息列表。

        多模态模型（如 deepseek-flash）下，用户输入中携带的
        图片引用（Markdown ``![alt](path)``、本地图片路径、http(s) 图片
        URL）会被转换为 OpenAI 兼容 content blocks（text + image_url），
        模型可直接看到图片；非多模态模型保持纯文本原样传入。
        """
        if content is None:
            content = ""
        elif not isinstance(content, str):
            content = str(content)
        # 多模态图片输入：当前模型支持视觉且文本含图片引用 → content blocks
        try:
            from .multimodal import build_user_content_blocks
            content = build_user_content_blocks(content, self.model)
        except Exception:
            _logger.debug("多模态图片输入转换失败，按纯文本处理", exc_info=True)
        # ★ 修复（2026-10）：用户输入（TUI 粘贴/命令注入等）可能携带孤立
        #   UTF-16 代理项——它无法以 UTF-8 编码，会让会话自动保存与下一次
        #   请求序列化抛 UnicodeEncodeError。进入消息列表前统一清洗。
        content = sanitize_surrogates_deep(content)
        self.messages.append({"role": "user", "content": content})
        self._refresh_context_usage()

    def _append_assistant_message(
        self,
        content: str | None,
        tool_calls: list[dict] | None = None,
        reasoning_content: str | None = None,
    ) -> None:
        """追加 assistant 消息。

        处理 DeepSeek thinking mode 的强制约束：
        - tool_calls 存在时 content 必须为 None
        - reasoning_content key 始终存在（即使为空字符串）
        """
        msg: dict[str, Any] = {"role": "assistant"}

        # content: tool_calls 时置 None，否则保底空字符串
        msg["content"] = None if tool_calls else (content or "")

        # reasoning_content: DeepSeek 要求 key 始终存在
        if isinstance(reasoning_content, str):
            msg["reasoning_content"] = reasoning_content
        else:
            # 非 str（None/异常类型）：记录日志并回退空字符串（保持 key 存在）
            if reasoning_content is not None:
                _logger.debug(
                    "reasoning_content 类型异常 (%s)，回退为空",
                    type(reasoning_content).__name__,
                )
            msg["reasoning_content"] = ""

        if tool_calls:
            msg["tool_calls"] = _build_tool_calls_payload(tool_calls)

        # ★ 修复（2026-10）：模型流把 emoji 的 UTF-16 代理对拆到两个 delta 帧
        #   时，content / reasoning_content / 工具参数里会出现孤立代理项——
        #   它无法以 UTF-8 编码：会话自动保存（json.dumps + write_text）与下
        #   一次请求序列化都会抛 UnicodeEncodeError。进入消息列表前统一清洗
        #   （相邻代理对还原为完整 emoji，其余替换 U+FFFD）。
        msg = sanitize_surrogates_deep(msg)

        self.messages.append(msg)
        self._sync_sandbox_index(len(self.messages) - 1)
        self._refresh_context_usage()

    def _append_tool_result(self, tool_call_id: str, content) -> None:
        """追加 tool 角色消息。

        content 支持三种类型：
        - str：纯文本结果（原有行为）。
        - ToolResult：结构化结果（工具设置了 result_blocks 时由执行链路
          包装）——有 blocks 时 content 为 OpenAI 兼容 content blocks list
          （多模态模型可见图片），无 blocks 时退化为 text。
        - list[dict]：直接作为 content blocks（多模态，OpenAI 兼容格式，
          如 [{"type": "image_url", "image_url": {...}}]；read_image 的
          durable attachment 块为 [{"type": "image", "attachment": {...}}]，
          发送前由 core.attachments.resolve_attachment_blocks 展开）。
        """
        from ..tools.base import ToolResult
        if isinstance(content, ToolResult):
            content = content.to_content()
        # ★ 修复（2026-10）：工具输出（子进程 stdout/stderr、文件内容等）同
        #   样可能含孤立代理项——进入消息列表前清洗，避免会话自动保存与请求
        #   序列化因无法以 UTF-8 编码而失败。
        content = sanitize_surrogates_deep(content)
        self.messages.append({
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": content,
        })
        self._sync_sandbox_index(len(self.messages) - 1)
        self._refresh_context_usage()

    # ═══════════════════════════════════════════════════════════
    # 后台任务管理（bash / subagent 各自独立）
    # ═══════════════════════════════════════════════════════════
    # 设计：
    # - bash 后台任务注册到 self._background_tasks（bash_opt 专用表）
    # - subagent 后台任务注册到 self._subagent_tasks（subagent_opt 专用表）
    # - 两表完全独立，各配一套 *_background_task / *_subagent_task 方法；
    #   一轮对话完成后由 _collect_background_task_messages()（bash 表）与
    #   _collect_subagent_task_messages()（subagent 表）分别收集结果，
    #   由 _append_background_result_messages() 合并为**一条**用户消息插入：
    #   ① 有已完成的后台任务 → 收集结果（JSON：task_id + 命令输出按
    #      stdout/stderr/returncode 三元展开）合并为一条用户消息插入对话，
    #      调用方继续一轮对话让模型处理
    #   ② 无已完成但仍有运行中 → 等待全部完成 → 合并插入结果消息 → 继续
    #   ③ 无任何后台任务 → 无结果（对话可正常结束）
    #   _process_background_tasks() / _process_subagent_tasks() 保留为
    #   「收集 + 插入一条用户消息」的薄包装（SubAgent / 兼容调用方使用）；
    #   主 Agent 在 Agent.run 中同时收集两表后一次插入，避免同轮多条 user 消息。

    def _release_sandbox_locks(self) -> int:
        """释放本 Agent 持有的全部文件沙盒锁（Agent 结束 / 被删除时调用）。

        返回释放数量；无沙盒 / 无锁时返回 0（幂等）。异常不外抛——
        清理路径不应影响主流程收尾。
        """
        try:
            from .sandbox_manager import get_sandbox_manager, resolve_agent_id

            sandbox = get_sandbox_manager()
            if sandbox is None:
                return 0
            return sandbox.release_agent_locks(resolve_agent_id(self))
        except Exception:
            _logger.debug("释放文件沙盒锁失败", exc_info=True)
            return 0

    def _register_background_task(self, task_id: str, record: dict) -> None:
        """注册 bash 后台任务记录到 bash 任务表（_background_tasks）。

        Args:
            task_id: 后台 bash 任务 ID（如 bg-xxxx）
            record: 任务记录 dict，至少包含 task/done 等键
        """
        if not hasattr(self, "_background_tasks"):
            self._background_tasks = {}
        self._background_tasks[task_id] = record
        # TUI 模式行行首统计（bash · N · subagent · N；bash/subagent 分列）
        self._publish_background_task_event()

    def _register_subagent_task(self, task_id: str, record: dict) -> None:
        """注册 subagent 后台任务记录到 subagent 任务表（_subagent_tasks）。

        subagent 后台任务与 bash 后台任务分表独立管理：subagent_opt 只操作
        本表，与 bash_opt 的 _background_tasks 互不干扰。

        Args:
            task_id: 后台 subagent 任务 ID（如 sa-xxxx）
            record: 任务记录 dict，至少包含 task/description/done 等键
        """
        if not hasattr(self, "_subagent_tasks"):
            self._subagent_tasks = {}
        self._subagent_tasks[task_id] = record
        # TUI 模式行行首统计（bash · N · subagent · N；bash/subagent 分列）
        self._publish_background_task_event()

    def _complete_background_task(self, task_id: str, result: str,
                                  status: str = "completed") -> None:
        """标记 bash 后台任务完成并写入命令输出（三元 JSON 结果）。

        result 为 bash 工具的三元 JSON 字符串（{"stdout", "stderr",
        "returncode", "duration_ms"}）；写入时同步解析展开为任务记录的独立
        字段 stdout / stderr / returncode / duration_ms，供 bash_opt
        wait_all 与 _collect_done_background_messages 直接读取（无需二次
        解析）。解析失败（旧格式纯文本）时 stdout 取原文、returncode 与
        duration_ms 为 None。

        Args:
            task_id: 后台 bash 任务 ID
            result: 命令结果（三元 JSON 字符串）
            status: 完成状态（默认 completed）
        """
        if not hasattr(self, "_background_tasks"):
            return
        record = self._background_tasks.get(task_id)
        if record is not None:
            record["result"] = result
            record["stdout"], record["stderr"], record["returncode"] = (
                _parse_bash_result_fields(result)
            )
            # 命令运行时长（毫秒；旧格式结果无该字段 → None），供
            # _collect_done_background_messages / bash_opt wait_all 带上
            record["duration_ms"] = _parse_bash_result_duration_ms(result)
            record["status"] = status
            record["done"] = True
        # TUI 模式行行首统计（bash · N · subagent · N；bash/subagent 分列）
        self._publish_background_task_event()

    def _complete_subagent_task(self, task_id: str, result: str,
                                status: str = "completed") -> None:
        """标记 subagent 后台任务完成并写入结果。

        Args:
            task_id: 后台 subagent 任务 ID
            result: 任务结果文本
            status: 完成状态（默认 completed）
        """
        if not hasattr(self, "_subagent_tasks"):
            return
        record = self._subagent_tasks.get(task_id)
        if record is not None:
            record["result"] = result
            record["status"] = status
            record["done"] = True
        # TUI 模式行行首统计（bash · N · subagent · N；bash/subagent 分列）
        self._publish_background_task_event()

    def _pending_background_tasks(self) -> list[dict]:
        """返回所有未完成的 bash 后台任务记录列表。

        ★ 被 bash_opt 工具管理的任务（managed_by_tool=True）不在此列：
        其生命周期由大模型通过 bash_opt 工具主动控制
        （read/wait_all/kill/stdin/keys/screenshot 与窗口输入
        move/click/drag/scroll/key/type），
        不需要对话轮次自动等待其完成（交互式任务可能长期运行）。
        """
        if not hasattr(self, "_background_tasks"):
            return []
        return [
            r for r in self._background_tasks.values()
            if not r.get("done") and not r.get("managed_by_tool")
        ]

    def _pending_subagent_tasks(self) -> list[dict]:
        """返回所有未完成的 subagent 后台任务记录列表。

        ★ 被 subagent_opt 工具管理的任务（managed_by_tool=True）不在此列：
        其生命周期由大模型通过 subagent_opt 工具主动控制（read/wait/kill），
        不需要对话轮次自动等待其完成。
        """
        if not hasattr(self, "_subagent_tasks"):
            return []
        return [
            r for r in self._subagent_tasks.values()
            if not r.get("done") and not r.get("managed_by_tool")
        ]

    def _get_background_task(self, task_id: str) -> dict | None:
        """按 task_id 获取 bash 后台任务记录（bash_opt 工具使用）。"""
        if not hasattr(self, "_background_tasks"):
            return None
        return self._background_tasks.get(task_id)

    def _get_subagent_task(self, task_id: str) -> dict | None:
        """按 task_id 获取 subagent 后台任务记录（subagent_opt 工具使用）。"""
        if not hasattr(self, "_subagent_tasks"):
            return None
        return self._subagent_tasks.get(task_id)

    def _remove_background_task(self, task_id: str) -> dict | None:
        """移除并返回指定 bash 后台任务记录（bash_opt 工具使用）。

        任务被 bash_opt 工具主动消费（wait_all 拿到输出 / kill 终止）时，
        从 bash 任务表移除，避免 _process_background_tasks 再次把结果
        作为用户消息重复插入对话。记录持有的 Windows Job 句柄同时关闭
        （仅关句柄、不杀成员；kill 已在移除前完成 TerminateJobObject）。
        """
        if not hasattr(self, "_background_tasks"):
            return None
        rec = self._background_tasks.pop(task_id, None)
        if rec is not None:
            _close_background_job(rec)
            self._publish_background_task_event()
        return rec

    def _remove_subagent_task(self, task_id: str) -> dict | None:
        """移除并返回指定 subagent 后台任务记录（subagent_opt 工具使用）。

        任务被 subagent_opt 工具主动消费（wait 拿到结果 / kill 取消）时，
        从 subagent 任务表移除，避免 _process_subagent_tasks 再次把结果
        作为用户消息重复插入对话。
        """
        if not hasattr(self, "_subagent_tasks"):
            return None
        rec = self._subagent_tasks.pop(task_id, None)
        if rec is not None:
            # ★ 用户需求（2026-10）：agent 删除后释放其文件沙盒锁——
            #   后台 subagent 的 label 即 task_id（sa-xxx），任务记录被
            #   subagent_opt wait/kill/wait_all 移除时释放该 agent 的锁，
            #   其他 agent 随后可写同一路径（幂等；run() finally 已释放时
            #   此处返回 0，无副作用）。
            try:
                from .sandbox_manager import get_sandbox_manager

                sandbox = get_sandbox_manager()
                if sandbox is not None:
                    sandbox.release_agent_locks(str(task_id))
            except Exception:
                _logger.debug("移除 subagent 任务时释放沙盒锁失败", exc_info=True)
            self._publish_background_task_event()
        return rec

    def _count_running_bash_tasks(self) -> int:
        """返回当前仍活跃的后台 bash 任务总数。

        TUI 模式行行首显示用（bash · N）：仅统计 bash 任务表
        （_background_tasks，task_id 恒为 "bg-xxx"，主 Agent 与 SubAgent
        各自独立持有）。

        「活跃」判据见 ``_bash_task_alive``：未完成，**或** 已完成但原生
        Windows 进程仍存活（后台 bash 启动的 GUI 程序：根进程退出后 GUI
        仍在运行、bash_opt 仍可操作它）——与 bash_opt 的「任务已结束」
        判定同一口径，这类 GUI 后台任务同样显示在 ``bash · N`` 中。
        """
        table = getattr(self, "_background_tasks", None)
        if not table:
            return 0
        return sum(1 for r in table.values() if _bash_task_alive(r))

    def _count_running_subagent_tasks(self) -> int:
        """返回当前运行中（未完成）的后台 subagent 任务总数。

        TUI 模式行行首显示用（subagent · N）：仅统计 subagent 任务表
        （_subagent_tasks，task_id 恒为 "sa-xxx"，仅主 Agent 独有）。
        """
        table = getattr(self, "_subagent_tasks", None)
        if not table:
            return 0
        return sum(1 for r in table.values() if not r.get("done"))

    def _running_background_jobs(self) -> list:
        """返回当前仍未结束的后台任务清单（供上下文压缩提词保留 task_id）。

        压缩会折叠历史消息——「启动后台任务」那一轮消息一旦被折叠，模型就
        只剩摘要里的线索。本清单由压缩引擎注入摘要指令，让未结束任务的
        task_id（及用途/状态）一定出现在检查点中，压缩后仍能经 ``bash_opt``
        / ``subagent_opt`` 按 id 继续管理。

        Returns:
            list[dict]，每项 ``{"task_id", "kind", "detail", "status"}``：
            kind 为 ``"bash"``（_background_tasks，task_id 恒为 ``bg-xxx``）或
            ``"subagent"``（_subagent_tasks，task_id 恒为 ``sa-xxx``，仅主
            Agent 独有）；detail 为可得描述（bash 记录无描述时为空串，
            subagent 为任务描述）。已结束（``done``）任务不列入——但「done
            但原生进程仍存活」的 GUI 后台任务（``_bash_task_alive``）仍
            列入（它仍是运行中的任务，压缩后要能按 task_id 继续管理）。
        """
        jobs: list = []
        bash_table = getattr(self, "_background_tasks", None) or {}
        for task_id, record in list(bash_table.items()):
            if not isinstance(record, dict) or not _bash_task_alive(record):
                continue
            jobs.append({
                "task_id": str(task_id),
                "kind": "bash",
                "detail": "",
                "status": str(record.get("status") or "running"),
            })
        subagent_table = getattr(self, "_subagent_tasks", None) or {}
        for task_id, record in list(subagent_table.items()):
            if not isinstance(record, dict) or record.get("done"):
                continue
            detail = record.get("description") or record.get("command") or ""
            jobs.append({
                "task_id": str(task_id),
                "kind": "subagent",
                "detail": str(detail),
                "status": str(record.get("status") or "running"),
            })
        return jobs

    def _publish_background_task_event(self) -> None:
        """发布后台任务数量变更事件（TUI 模式行行首统计用）。

        主 Agent 发布 label="main"，SubAgent 发布自身 label（agent-N）；
        事件携带该 agent 当前运行中的后台 bash 与 subagent 任务数，TUI
        分别聚合所有 label 显示（bash · N · subagent · N）。
        """
        try:
            from .events.display_types import BackgroundTaskChangedEvent
            port = getattr(self, "_event_port", None)
            if port is None or not hasattr(port, "publish_event"):
                return
            label = getattr(self, "label", None) or "main"
            bash_count = self._count_running_bash_tasks()
            subagent_count = self._count_running_subagent_tasks()
            port.publish_event(BackgroundTaskChangedEvent(
                label=label, count=bash_count,
                subagent_count=subagent_count, source="agent",
            ))
        except Exception:
            _logger.debug("发布后台任务数量事件失败", exc_info=True)

    def _collect_done_background_messages(self) -> list[str]:
        """收集所有已完成 **bash** 后台任务的结果为 JSON 用户消息，并从 bash 表移除。

        每条消息格式：{"task_id": "...", "status": "...",
        "stdout": "...", "stderr": "...", "returncode": N,
        "duration_ms": 毫秒}——命令输出按 bash 三元 JSON 结构展开
        （stdout/stderr/returncode 分离）并带上命令运行时长 duration_ms。
        _complete_background_task 已把三字段与 duration_ms 写入任务记录，
        这里直接读取；记录缺失字段（异常路径）时回退解析 result 原文。

        ★ 被 bash_opt 工具管理的任务（managed_by_tool=True）只清理、不生成消息：
        其结果已由大模型通过 bash_opt wait_all 主动获取（或由 stdin/keys 交互管理），
        不再重复插入用户消息。

        ★ 「已完成但原生 Windows 进程仍存活」（后台 bash 启动的 GUI 程序：
        根进程退出后 GUI 仍在跑，bash_opt 仍可操作它）**不收集、不移除**——
        与 `_bash_task_alive` / bash_opt 的「任务已结束」判定同一口径：进程
        还活着就不算结束。记录留在表里 → 模式行继续显示 ``bash · N``、
        bash_opt 可继续操作；进程真正退出后的下一轮再正常收集 / 移除。

        仅操作 self._background_tasks（bash 表）；subagent 表由
        _collect_done_subagent_messages 独立处理。
        """
        if not hasattr(self, "_background_tasks"):
            return []
        messages: list[str] = []
        done_ids: list[str] = []
        for task_id, record in self._background_tasks.items():
            if record.get("done") and not _bash_task_alive(record):
                if not record.get("managed_by_tool"):
                    if "stdout" in record or "returncode" in record:
                        stdout = record.get("stdout", "")
                        stderr = record.get("stderr", "")
                        returncode = record.get("returncode")
                        duration_ms = record.get("duration_ms")
                        if (isinstance(duration_ms, bool)
                                or not isinstance(duration_ms, int)):
                            duration_ms = _parse_bash_result_duration_ms(
                                record.get("result", ""))
                    else:
                        stdout, stderr, returncode = _parse_bash_result_fields(
                            record.get("result", ""))
                        duration_ms = _parse_bash_result_duration_ms(
                            record.get("result", ""))
                    payload = {
                        "task_id": task_id,
                        "status": record.get("status", "completed"),
                        "stdout": stdout,
                        "stderr": stderr,
                        "returncode": returncode,
                        "duration_ms": duration_ms,
                    }
                    messages.append(json.dumps(payload, ensure_ascii=False))
                done_ids.append(task_id)
        for task_id in done_ids:
            record = self._background_tasks.pop(task_id, None)
            # ★ 修复（review）：对话轮次自动消费（本方法）与 bash_opt 主动消费
            #   （_remove_background_task）是两条移除路径，后者会关闭任务持有
            #   的 Windows Job 句柄，前者原先直接 pop → 每次自动消费泄漏一个
            #   内核句柄（bash.py 在任务记录里写入 job_handle 并约定「记录移除
            #   时关闭」）。
            if record is not None:
                _close_background_job(record)
        if done_ids:
            # 任务移除后发布最新计数（含 subagent 聚合）
            self._publish_background_task_event()
        return messages

    def _collect_done_subagent_messages(self) -> list[str]:
        """收集所有已完成 **subagent** 后台任务的结果为 JSON 用户消息，并从 subagent 表移除。

        每条消息格式：{"task_id": "...", "command": "...", "status": "...", "output": "..."}
        command 为 subagent 任务描述（"subagent(描述)"；bash 后台记录不含该
        字段），插入的用户消息同样为 JSON 格式（含 taskid 与结果）。

        ★ 被 subagent_opt 工具管理的任务（managed_by_tool=True）只清理、不生成消息：
        其结果已由大模型通过 subagent_opt wait 主动获取，不再重复插入用户消息。

        仅操作 self._subagent_tasks（subagent 表）；bash 表由
        _collect_done_background_messages 独立处理。
        """
        if not hasattr(self, "_subagent_tasks"):
            return []
        messages: list[str] = []
        done_ids: list[str] = []
        for task_id, record in self._subagent_tasks.items():
            if record.get("done"):
                if not record.get("managed_by_tool"):
                    payload = {
                        "task_id": task_id,
                        "command": record.get("command", ""),
                        "status": record.get("status", "completed"),
                        "output": record.get("result", ""),
                    }
                    messages.append(json.dumps(payload, ensure_ascii=False))
                done_ids.append(task_id)
        for task_id in done_ids:
            self._subagent_tasks.pop(task_id, None)
        if done_ids:
            # 任务移除后发布最新计数（含 bash 聚合）
            self._publish_background_task_event()
        return messages

    def _append_background_result_messages(self, messages: list[str]) -> None:
        """将后台任务结果合并为**一条**用户消息插入对话，并同步沙盒/上下文缓存。

        多条结果（多个 bash 任务 / 多个 subagent 任务 / 两类混合）合并为
        单条 user 消息（JSON 数组，每项与原单条 JSON 对象格式一致）；
        仅一条时保持原有单个 JSON 对象格式不变。空列表不插入消息。

        Args:
            messages: 后台任务结果 JSON 消息列表
        """
        if not messages:
            return
        self.add_user_message(_merge_background_result_messages(messages))

        self._sync_sandbox_index()
        # 主 Agent 有 context_manager，插入消息后使缓存失效保持一致
        cm = getattr(self, "context_manager", None)
        if cm is not None:
            try:
                cm.invalidate_cache()
            except Exception:
                _logger.debug("后台任务消息插入后 invalidate_cache 失败", exc_info=True)

    async def _wait_background_tasks(self, tasks: list, timeout: float | None = None) -> set:
        """等待所有后台任务完成，带超时上限（防无限卡死）。

        返回仍未完成的任务集合。空集合表示：
          - 全部任务已完成；或
          - 中断退出等待——用户按 ESC（kill_background 标志置位）时已杀掉
            所有后台任务（含 managed_by_tool）；普通中断（Ctrl+C/双 Esc/
            clawbot /stop/网络错误，kill 标志未置位）仅退出等待、任务继续
            运行（由 bash_opt/subagent_opt 或下一轮对话继续管理）。
        超时后未完成的任务由调用方处理（标记 managed_by_tool 交 bash_opt
        工具管理），避免长时/挂起的 bash 后台任务（如自动转后台后命令
        永不退出）让 Agent/SubAgent 无限阻塞。

        ★ 用户输入优先（2026-10-19 用户需求）：等待期间轮询
        ``_pending_input_probe``——消息队列一有用户消息就立即结束等待并
        返回当前未完成任务集合（置 ``_background_wait_preempted=True``），
        让当前轮尽快结束、由消息队列消费者取走并处理该条用户消息；后台
        任务继续运行，不杀、不标记 managed_by_tool。调用方应据该标志跳过
        「超时」降级分支（见 ``_process_background_tasks`` /
        ``_process_subagent_tasks``）。

        Args:
            tasks: asyncio.Task 列表
            timeout: 最长等待秒数。None 使用 _BACKGROUND_WAIT_TIMEOUT。

        Returns:
            仍未完成（超时/用户输入抢占）的任务集合；全部完成或中断退出
            等待时返回空集合。
        """
        # ★ 每次进入等待先复位抢占标志（调用方在读取后同样会复位，
        #   此处保证直接调用本方法的场景不残留上一轮状态）。
        self._background_wait_preempted = False
        if not tasks:
            return set()
        if timeout is None:
            timeout = _BACKGROUND_WAIT_TIMEOUT
        pending = set(tasks)
        deadline = time.monotonic() + timeout
        while pending:
            # 等待期间检查中断信号：用户按 ESC（kill_background 标志置位）
            # 时杀掉所有后台任务（含 managed_by_tool 的 bash/subagent，
            # 跨所有活跃 Agent——由 kill_all_active_background_tasks 遍历
            # 全局注册表统一处理）；普通中断（Ctrl+C/双 Esc/网络错误等，
            # kill 标志未置位）仅退出等待、不杀后台任务（新语义，见
            # docstring——区别于旧实现无条件取消 pending 任务）。
            # ★ 检查置于循环开头（用户输入探测之前）：ESC kill 与消息队列
            #   有消息同时发生时，中断（杀任务）优先，不因抢占而漏杀。
            try:
                port = getattr(self, "_interrupt_port", None)
                interrupted = False
                if port is not None:
                    interrupted = await port.is_interrupted()
                if not interrupted:
                    # 全局中断信号兜底：SubAgent 无 _interrupt_port 时仍可
                    # 响应中断（ESC kill 经 kill_all_active_background_tasks
                    # 遍历注册表兜底达成）
                    from .interrupt_state import is_interrupted
                    interrupted = is_interrupted()
                if interrupted:
                    from .interrupt_state import is_kill_background_requested
                    if is_kill_background_requested():
                        await kill_all_active_background_tasks()
                    return set()
            except Exception:
                _logger.debug("后台任务等待中断检查失败", exc_info=True)
            # ★ 用户输入优先：消息队列有消息时立即结束等待（含进入等待前
            #   已有消息的情况——不必白等一次 0.2s 轮询）。
            if self._has_pending_user_input():
                self._background_wait_preempted = True
                _logger.debug(
                    "等待后台任务期间检测到待处理用户消息，提前结束等待（%d 个任务继续运行）",
                    len(pending),
                )
                return pending
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break  # 超时：返回仍未完成的任务集合
            _, pending = await asyncio.wait(pending, timeout=min(0.2, remaining))
            if not pending:
                break
        return pending

    async def _process_background_tasks(self) -> bool:
        """一轮对话完成后处理 **bash** 后台任务（主 Agent 与 SubAgent 共用）。

        仅处理 self._background_tasks（bash 表）；返回 True 表示已把收集到的
        bash 后台任务结果作为**一条**用户消息插入，需要继续一轮对话；返回
        False 表示本次没有需要插入的结果（无后台任务 / 无结果 / 用户输入
        抢占 / 中断）。

        实际收集逻辑见 ``_collect_background_task_messages``；本方法是
        「收集 + 合并插入一条用户消息」的包装（SubAgent 使用；主 Agent 在
        ``Agent.run`` 中同时收集 bash 与 subagent 两表结果后统一插入一条消息）。
        """
        messages = await self._collect_background_task_messages()
        if not messages:
            return False
        self._append_background_result_messages(messages)
        return True

    async def _collect_background_task_messages(self) -> list[str]:
        """收集 **bash** 后台任务本轮要插入对话的结果消息（不插入消息）。

        仅操作 self._background_tasks（bash 表）；返回结果消息列表（每条为
        JSON 字符串）；空列表表示本轮没有结果需要插入。

        防卡死：等待运行中后台任务完成带 _BACKGROUND_WAIT_TIMEOUT 超时。
        超时后仍在运行的任务被标记为 ``managed_by_tool=True``（不再自动等待），
        并返回「仍在运行」结果消息——模型已在前台 bash 工具返回中拿到
        task_id，可经 bash_opt 工具继续 wait_all/kill 管理。

        ★ 用户输入优先：等待期间消息队列一有用户消息即停止等待并返回空列表
        （不标记 managed_by_tool、不生成「仍在运行」消息、不清表），让当前轮
        尽快结束、由消息队列消费者处理该条用户消息。

        注（review P3）：与 _collect_subagent_task_messages 高度同构（同一处理
        模板，仅表名/字段不同）——刻意保留两份以独立演进两表语义（bash 三元
        结果展开 vs subagent 输出），重构提取公共模板收益低且引入回归风险。
        """
        if not hasattr(self, "_background_tasks") or not self._background_tasks:
            return []

        # ① 有已完成的后台任务 → 收集结果（由调用方合并插入用户消息）
        done_msgs = self._collect_done_background_messages()
        if done_msgs:
            return done_msgs

        # ② 无已完成，但有运行中的后台任务 → 等待全部完成后处理（带超时）
        pending = self._pending_background_tasks()
        if pending:
            tasks = [
                r.get("task") for r in pending
                if r.get("task") is not None and not r["task"].done()
            ]
            unfinished: set = set()
            wait_preempted = False
            if tasks:
                # 注意：_wait_background_tasks 中断退出等待时也返回空集
                # （ESC kill 已清表 / 普通中断运行中任务保留）——与"全部
                # 完成"语义区分见其 docstring；运行中任务由下方 stale 清理
                # 分支保留（非 managed），下一轮对话继续处理
                unfinished = await self._wait_background_tasks(tasks)
                wait_preempted = self._background_wait_preempted
            if wait_preempted:
                # ★ 用户输入优先（2026-10-19 用户需求）：等待期间消息队列
                #   出现用户消息 → 本轮不处理后台任务（不标记
                #   managed_by_tool、不插入「仍在运行」消息、不清表），
                #   立即返回空列表结束本轮，让消息队列消费者尽快取走并
                #   处理该条用户消息。后台任务保留在表中，由后续轮次继续
                #   自动等待/收集。
                self._background_wait_preempted = False
                return []
            done_msgs = self._collect_done_background_messages()
            if done_msgs:
                return done_msgs
            if unfinished:
                # ★ 超时未完成（长时/挂起后台任务）：
                #   1. 标记 managed_by_tool——后续不再自动等待其完成
                #      （模型已拿到 task_id，可经 bash_opt 继续管理）；
                #   2. 返回「仍在运行」结果消息，让模型知道任务未结束，
                #      可选择继续管理或结束对话（不再无限阻塞）。
                running_msgs: list[str] = []
                for task in unfinished:
                    # 快照遍历（P3 防御）：当前循环内无 await 不会结构性修改，
                    # 但快照可防未来加入 await 时 bash_opt/完成回调并发 pop。
                    # 注（review P3）：unfinished × 任务表双重遍历为 O(N²)——
                    # 未完成任务数量极小（≤ 少数后台 bash），开销可忽略，
                    # 换取与任务表强一致的精确匹配。
                    for task_id, rec in list(self._background_tasks.items()):
                        if rec.get("task") is task:
                            if not rec.get("managed_by_tool"):
                                rec["managed_by_tool"] = True
                            # 任务仍在运行：result 尚无最终输出（空串），
                            # 三元字段占位（duration_ms 未完成 → None），
                            # 完整结果由 bash_opt wait_all 获取
                            running_msgs.append(json.dumps({
                                "task_id": task_id,
                                "status": "running",
                                "stdout": rec.get("stdout", ""),
                                "stderr": rec.get("stderr", ""),
                                "returncode": rec.get("returncode"),
                                "duration_ms": None,
                            }, ensure_ascii=False))
                            break
                if running_msgs:
                    self._publish_background_task_event()
                    return running_msgs
                # 防御：running_msgs 为空（极端时序下 unfinished 任务已被
                # bash_opt 移除或刚完成）→ 仅移除这些任务的残留记录，
                # 不清空全表（避免误删其他仍在管理的任务记录）。
                removed_any = False
                for task in unfinished:
                    for task_id, rec in list(self._background_tasks.items()):
                        if rec.get("task") is task:
                            del self._background_tasks[task_id]
                            removed_any = True
                            break
                if removed_any:
                    self._publish_background_task_event()
            else:
                # unfinished 为空（tasks 全为 None/done、或中断取消后已收集）：
                # 仅清理「非 managed 且 task 缺失或已结束」的残留记录，
                # 保留 managed_by_tool 任务（模型可经 bash_opt 继续管理，
                # 全表 clear 会使其失联——P2 修复）。
                #
                # ★ P1 修复（2026-08-08）：stale 判定必须同时满足
                #   ``task.done()`` 与 ``rec.get("done")``——自动转后台任务
                #   （_promote_to_background）的 done 标志由 exec_task 的
                #   _on_done 完成回调写入（call_soon 排队），存在「task 已完成
                #   但回调未执行」的极窄窗口；若此时仅凭 task.done() 判 stale
                #   删除记录，回调随后 _complete_background_task 时 record 为
                #   None → 结果静默丢弃。保留该记录一个循环，待回调写入后由
                #   分支 ① _collect_done_background_messages 正常消费。
                stale_ids: list[str] = []
                for tid, rec in self._background_tasks.items():
                    if rec.get("managed_by_tool"):
                        continue
                    task = rec.get("task")
                    # ★ GUI 后台任务（根进程退出但原生进程仍存活）仍算运行中
                    #   （``_bash_task_alive``）——不得当 stale 残留删除：删了
                    #   模式行就不再显示 ``bash · N``、bash_opt 也找不到任务。
                    if task is None or (
                        task.done()
                        and rec.get("done")
                        and not _bash_task_alive(rec)
                    ):
                        stale_ids.append(tid)
                for tid in stale_ids:
                    del self._background_tasks[tid]
                if stale_ids:
                    self._publish_background_task_event()

        return []

    async def _process_subagent_tasks(self) -> bool:
        """一轮对话完成后处理 **subagent** 后台任务（仅主 Agent 需要）。

        仅处理 self._subagent_tasks（subagent 表）；返回 True 表示已把收集到
        的 subagent 后台任务结果作为**一条**用户消息插入，需要继续一轮对话；
        返回 False 表示本次没有需要插入的结果（无后台任务 / 无结果 / 用户
        输入抢占 / 中断）。

        实际收集逻辑见 ``_collect_subagent_task_messages``；本方法是
        「收集 + 合并插入一条用户消息」的包装。

        与 _process_background_tasks（bash 表）完全独立：本方法不触碰
        _background_tasks，只消费 subagent 后台任务（task_id 恒为 "sa-xxx"，
        由 subagent 工具直接后台派发注册）。
        """
        messages = await self._collect_subagent_task_messages()
        if not messages:
            return False
        self._append_background_result_messages(messages)
        return True

    async def _collect_subagent_task_messages(self) -> list[str]:
        """收集 **subagent** 后台任务本轮要插入对话的结果消息（不插入消息）。

        与 _collect_background_task_messages（bash 表）完全独立：本方法不触碰
        _background_tasks，只消费 subagent 后台任务（task_id 恒为 "sa-xxx"，
        由 subagent 工具直接后台派发注册）；返回结果消息列表（每条为 JSON
        字符串），空列表表示本轮没有结果需要插入。

        防卡死：等待运行中后台任务完成带 _BACKGROUND_WAIT_TIMEOUT 超时。
        超时后仍在运行的任务被标记为 ``managed_by_tool=True``（不再自动等待），
        并返回「仍在运行」结果消息——模型已在 subagent 工具返回中拿到
        task_id，可经 subagent_opt 工具继续 read/wait/kill 管理。

        ★ 用户输入优先：等待期间消息队列一有用户消息即停止等待并返回空列表
        （不标记 managed_by_tool、不生成「仍在运行」消息、不清表），让当前轮
        尽快结束、由消息队列消费者处理该条用户消息。
        """
        if not hasattr(self, "_subagent_tasks") or not self._subagent_tasks:
            return []

        # ① 有已完成的后台任务 → 收集结果（由调用方合并插入用户消息）
        done_msgs = self._collect_done_subagent_messages()
        if done_msgs:
            return done_msgs

        # ② 无已完成，但有运行中的后台任务 → 等待全部完成后处理（带超时）
        pending = self._pending_subagent_tasks()
        if pending:
            tasks = [
                r.get("task") for r in pending
                if r.get("task") is not None and not r["task"].done()
            ]
            unfinished: set = set()
            wait_preempted = False
            if tasks:
                # 注意：_wait_background_tasks 中断退出等待时也返回空集
                # （ESC kill 已清表 / 普通中断运行中任务保留）——与"全部
                # 完成"语义区分见其 docstring；运行中任务由下方 stale 清理
                # 分支保留（非 managed），下一轮对话继续处理
                unfinished = await self._wait_background_tasks(tasks)
                wait_preempted = self._background_wait_preempted
            if wait_preempted:
                # ★ 用户输入优先（2026-10-19 用户需求）：等待期间消息队列
                #   出现用户消息 → 本轮不处理后台任务（不标记
                #   managed_by_tool、不插入「仍在运行」消息、不清表），
                #   立即返回空列表结束本轮，让消息队列消费者尽快取走并
                #   处理该条用户消息。后台任务保留在表中，由后续轮次继续
                #   自动等待/收集。
                self._background_wait_preempted = False
                return []
            done_msgs = self._collect_done_subagent_messages()
            if done_msgs:
                return done_msgs
            if unfinished:
                # ★ 超时未完成（长时/挂起后台 subagent）：
                #   1. 标记 managed_by_tool——后续不再自动等待其完成
                #      （模型已拿到 task_id，可经 subagent_opt 继续管理）；
                #   2. 返回「仍在运行」结果消息，让模型知道任务未结束，
                #      可选择继续管理或结束对话（不再无限阻塞）。
                running_msgs: list[str] = []
                for task in unfinished:
                    # 快照遍历（P3 防御）：当前循环内无 await 不会结构性修改，
                    # 但快照可防未来加入 await 时 subagent_opt/完成回调并发 pop。
                    for task_id, rec in list(self._subagent_tasks.items()):
                        if rec.get("task") is task:
                            if not rec.get("managed_by_tool"):
                                rec["managed_by_tool"] = True
                            running_msgs.append(json.dumps({
                                "task_id": task_id,
                                "command": rec.get("command", ""),
                                "status": "running",
                                "output": rec.get("result", ""),
                            }, ensure_ascii=False))
                            break
                if running_msgs:
                    self._publish_background_task_event()
                    return running_msgs
                # 防御：running_msgs 为空（极端时序下 unfinished 任务已被
                # subagent_opt 移除或刚完成）→ 仅移除这些任务的残留记录，
                # 不清空全表（避免误删其他仍在管理的任务记录）。
                removed_any = False
                for task in unfinished:
                    for task_id, rec in list(self._subagent_tasks.items()):
                        if rec.get("task") is task:
                            del self._subagent_tasks[task_id]
                            removed_any = True
                            break
                if removed_any:
                    self._publish_background_task_event()
            else:
                # unfinished 为空（tasks 全为 None/done、或中断取消后已收集）：
                # 仅清理「非 managed 且 task 缺失或已结束」的残留记录，
                # 保留 managed_by_tool 任务（模型可经 subagent_opt 继续管理，
                # 全表 clear 会使其失联——P2 修复）。
                stale_ids: list[str] = []
                for tid, rec in self._subagent_tasks.items():
                    if rec.get("managed_by_tool"):
                        continue
                    task = rec.get("task")
                    if task is None or (task.done() and rec.get("done")):
                        stale_ids.append(tid)
                for tid in stale_ids:
                    del self._subagent_tasks[tid]
                if stale_ids:
                    self._publish_background_task_event()

        return []

    # ═══════════════════════════════════════════════════════════
    # ESC 中断：杀掉全部后台任务（bash + subagent）
    # ═══════════════════════════════════════════════════════════

    async def _kill_all_background_tasks(self) -> int:
        """杀掉本 Agent 的全部后台任务（bash + subagent，含 managed_by_tool）。

        用户按 ESC 中断时调用（Agent.run interrupted 分支 /
        _wait_background_tasks 中断检查，均在事件循环线程中执行，
        task.cancel() 线程安全）：
          1. bash 表（_background_tasks）：取消运行中的 asyncio task
             （_run_pty 的 CancelledError 分支会杀进程树），
             对已记录 pid 且进程仍存活的记录兜底杀进程树（pid 复用
             安全红线：仅当进程仍可能存活时执行）；
          2. subagent 表（_subagent_tasks）：取消运行中的 asyncio task
             （SubAgent.run() 的 finally 会清理其内部 bash 任务）；
          3. 取消**之前**先保全「已完成但尚未被对话消费」的后台结果（收集
             为对话消息），随后取消运行中任务并清空两张任务表——本次被
             取消的任务不生成"已取消"结果消息（保持中断语义干净）；已
             完成任务的产出不丢。

        Returns:
            被取消的 asyncio 任务数量。
        """
        tasks_to_cancel: list = []
        pids_to_kill: list = []

        # ── bash 后台任务表 ──
        bg = getattr(self, "_background_tasks", None)
        if isinstance(bg, dict):
            for rec in list(bg.values()):
                if not isinstance(rec, dict):
                    continue
                task = rec.get("task")
                # 非 Task 防御（异常记录）：仅当 task 具备 done() 才调用
                if task is not None and getattr(task, "done", None) is not None and not task.done():
                    tasks_to_cancel.append(task)
                # 收集待杀进程树 pid（pid 复用安全红线见 _should_kill_process）。
                # 同时带上根进程创建时间（Windows；pid 被系统复用时拒绝杀）
                # 与 Job 句柄（TerminateJobObject 覆盖 PPID 链断裂的孤儿后代）
                pid = rec.get("pid")
                if pid is not None and _should_kill_process(rec.get("process")):
                    pids_to_kill.append((
                        pid, rec.get("pid_create_time"), rec.get("job_handle"),
                        rec.get("descendant_pids"),
                        rec.get("descendant_create_times"),
                    ))

        # ── subagent 后台任务表（仅主 Agent 持有，SubAgent 无此表） ──
        sa = getattr(self, "_subagent_tasks", None)
        if isinstance(sa, dict):
            for rec in list(sa.values()):
                if not isinstance(rec, dict):
                    continue
                task = rec.get("task")
                if task is not None and getattr(task, "done", None) is not None and not task.done():
                    tasks_to_cancel.append(task)

        # ── 保全「已完成但尚未被对话消费」的后台结果（**在取消之前**） ──
        # ESC 的中断语义是「停掉正在跑的」，但**已完成**（done=True，结果
        # 已就绪）的任务不属于「正在跑」——其结果（bash 三元输出 / subagent
        # 输出）若随 clear() 一并丢弃，模型将永远看不到该任务已产出结果
        # （修复前行为）。此处先把这类结果收集为对话消息，再取消运行中任务
        # 并清空任务表。
        # ★ 顺序要求：必须在 ``_cancel_tasks_and_kill_pids`` **之前**收集——
        #   取消会让运行中任务的完成回调（``_on_done``）把记录标记 done 并
        #   写入「(后台命令已被取消)」结果；若在其后收集，这些「被本次中断
        #   取消」的任务会被误当「已完成结果」插入对话，污染中断语义。
        try:
            preserved = self._collect_done_background_messages()
            preserved += self._collect_done_subagent_messages()
            if preserved:
                # bash + subagent 的已完成结果统一合并为一条用户消息插入
                self._append_background_result_messages(preserved)
        except Exception:
            _logger.debug("ESC 杀后台任务时保全已完成结果失败", exc_info=True)

        # 取消任务 + 移出事件循环线程杀进程树 + 超时等待（公共助手，与
        # SubAgent._cleanup_background_tasks 共用，避免两处漂移）
        await _cancel_tasks_and_kill_pids(tasks_to_cancel, pids_to_kill)
        cancelled = len(tasks_to_cancel)

        # ── 清空任务表并发布计数更新（TUI 行首统计） ──
        cleared = False
        if isinstance(bg, dict) and bg:
            # 关闭记录持有的 Job 句柄（进程已杀 / 已取消，句柄不再需要）
            for rec in bg.values():
                _close_background_job(rec)
            bg.clear()
            cleared = True
        if isinstance(sa, dict) and sa:
            sa.clear()
            cleared = True
        if cleared:
            self._publish_background_task_event()
        return cancelled


# ── 后台任务杀公共助手（ESC kill 与 SubAgent 清理共用） ──

def _bash_task_alive(record) -> bool:
    """后台 bash 任务是否仍算「运行中」（任务计数与结果收集共用口径）。

    - 未完成（``done`` 为假）→ 运行中；
    - 已完成但原生 Windows 进程仍存活 → **仍算运行中**：后台 bash 启动
      GUI 程序时根进程（shell）很快退出（如 notepad / 启动器 / Store 应用），
      但 GUI 进程仍在运行、``bash_opt`` 仍可操作它——与
      ``bash_opt.BashOptFunc._ended_task_note`` 的「任务已结束」判定同一
      判据（真源 ``src.tools._bash_support.task_windows_alive``）；否则这类
      任务会被当成「已完成」而不显示在模式行 ``bash · N`` 中。

    Args:
        record: 后台 bash 任务记录（dict）。

    Returns:
        True 表示该任务仍应计入运行中任务数。
    """
    if not isinstance(record, dict):
        return False
    if not record.get("done"):
        return True
    try:
        from ..tools._bash_support import task_windows_alive

        return bool(task_windows_alive(record))
    except Exception:
        _logger.debug("后台任务进程存活判定失败", exc_info=True)
        return False


def _close_background_job(rec) -> None:
    """关闭后台任务记录持有的 Windows Job 句柄（幂等，关闭后置空）。

    只关句柄、不终止成员：kill 语义由 ``kill_process_tree`` 内的
    ``TerminateJobObject`` 完成，这里负责记录移除时释放内核句柄，避免
    进程内生句柄泄漏。重复调用安全（先置空再关闭）。

    同时注销 ``_task_winpid`` 里的任务登记（POSIX pid → Windows pid /
    Job / exe 提示），避免 POSIX PID 被系统复用后窗口枚举命中旧任务。
    """
    if not isinstance(rec, dict):
        return
    pid = rec.get("pid")
    try:
        from ..tools._task_winpid import unregister
        unregister(pid)
    except Exception:  # pragma: no cover - 依赖导入链
        _logger.debug("注销任务 Windows PID 登记失败: %s", pid, exc_info=True)
    handle = rec.get("job_handle")
    writer = rec.get("stdin_writer")
    if writer is not None:
        try:
            writer.close()
        except Exception:  # pragma: no cover - 依赖底层句柄
            _logger.debug("关闭后台任务 stdin 写端失败", exc_info=True)
        rec["stdin_writer"] = None
    if not handle:
        return
    rec["job_handle"] = None
    try:
        from ..tools._bash_support import close_process_job
        close_process_job(handle)
    except Exception:  # pragma: no cover - 依赖导入链
        _logger.debug("关闭后台任务 Job 句柄失败: %s", handle, exc_info=True)


def _should_kill_process(process) -> bool:
    """pid 复用安全红线：仅当持有 process 对象且进程仍可能存活时才杀进程树。

    - process 为 None（记录不完整/异常数据）时无法确认进程是否已退出，pid
      可能已被 OS 复用——此时 killpg(pid) 会误杀无关进程组，跳过进程树杀
      （仅依赖 task.cancel() 的 CancelledError 分支清理）；
    - process.returncode 非 None 表示进程已退出、进程组已解散，同样跳过。

    ⚠ 已知窗口（有意的权衡）：asyncio 的 ``Process.returncode`` 仅在
    ``process.wait()`` 完成后才更新——后台 bash 进程被外部杀死后、读取循环
    尚未 break 到 ``finally: await process.wait()`` 之前，returncode 仍为
    None → 判定「存活」→ 对已解散的进程组执行 killpg。实际窗口极窄
    （pid 复用需大量进程创建，毫秒级内几乎不可能），且进程树杀是尽力而为
    的兜底（正常路径 task.cancel() 的 CancelledError 分支已杀进程树）。
    """
    return process is not None and process.returncode is None


async def _cancel_tasks_and_kill_pids(tasks_to_cancel: list, pids_to_kill: list) -> None:
    """取消 asyncio 任务 + 移出事件循环线程杀进程树 + 取消等待带超时。

    被 ``_kill_all_background_tasks`` 与 ``SubAgent._cleanup_background_tasks``
    共用，统一 pid 存活判定（``_should_kill_process``）与取消等待语义，防止
    两处逻辑漂移（尤其 pid 复用安全红线判定）。

    - kill_process_tree 内部同步遍历进程表（/proc、ps 或 Windows
      Toolhelp32）、并在杀后做校验与未死补杀（最多 3 轮尝试，每轮校验轮询
      上限 50ms），可能阻塞数百 ms——移出事件循环线程执行
      （asyncio.to_thread），避免中断瞬间阻塞事件循环；
    - ``pids_to_kill`` 每项为 ``pid`` 或 ``(pid, create_time)``：后者带上
      根进程创建时间（Windows FILETIME），供 kill_process_tree 做 pid 复用
      防护（PID 已被系统复用时拒绝杀，避免误杀无关进程树）；
    - 取消等待带超时（5s）：被取消的后台 bash 任务可能卡在 process.wait()
      （子进程不可杀），无界等待会阻塞中断路径；进程树已杀，超时后放弃，
      残余 task 由取消流程最终完成（wait_for 超时不撤销 cancel 请求）。
    """
    if pids_to_kill:
        try:
            from ..tools.bash import kill_process_tree
        except Exception:
            # 导入失败（依赖链异常）：杀进程树整体失效——显式 warning 便于
            # 排查，并清空 pids 避免 _kill_pids 内冗余 TypeError（任务取消
            # 仍执行，子进程由 CancelledError 分支尽力清理）
            _logger.warning(
                "导入 kill_process_tree 失败，杀后台任务进程树不可用",
                exc_info=True,
            )
            pids_to_kill.clear()
            kill_process_tree = None

        def _kill_pids() -> list[int]:
            # kill_process_tree 内部会「杀后校验、未死补杀」，返回 KillResult；
            # 收集校验时仍存活的残留 PID 统一 warning，便于排查（如权限不足）。
            residual: list[int] = []
            for item in pids_to_kill:
                if isinstance(item, tuple):
                    pid = item[0]
                    create_time = item[1] if len(item) > 1 else None
                    job_handle = item[2] if len(item) > 2 else None
                    extra_pids = item[3] if len(item) > 3 else None
                    extra_times = item[4] if len(item) > 4 else None
                else:
                    pid, create_time, job_handle = item, None, None
                    extra_pids, extra_times = None, None
                try:
                    result = kill_process_tree(
                        pid, create_time=create_time, job_handle=job_handle,
                        extra_pids=extra_pids, extra_create_times=extra_times,
                    )
                except Exception:
                    _logger.debug(
                        "杀后台任务进程树失败: %s", pid, exc_info=True,
                    )
                    continue
                leftovers = tuple(getattr(result, "remaining_pids", ()) or ())
                if leftovers:
                    residual.extend(leftovers)
            return residual

        try:
            residual = await asyncio.to_thread(_kill_pids)
        except Exception:
            _logger.debug("杀后台任务进程树批量执行异常", exc_info=True)
            residual = []
        if residual:
            _logger.warning(
                "ESC 杀后台任务后仍有进程存活（可能权限不足或不可中断状态）: %s",
                sorted(set(residual)),
            )

    for t in tasks_to_cancel:
        t.cancel()
    if tasks_to_cancel:
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks_to_cancel, return_exceptions=True),
                timeout=5.0,
            )
        except asyncio.TimeoutError:
            _logger.warning(
                "后台任务取消等待超时（%d 个任务），放弃等待"
                "（进程树已杀，取消请求仍生效）",
                len(tasks_to_cancel),
            )
        except Exception:
            _logger.debug("后台任务取消等待异常", exc_info=True)


def record_finished_agent(agent: "BaseAgent", status: str = "completed") -> None:
    """记录一个已结束 Agent 的快照，供 ``subagent_opt(op=list)`` 展示。

    快照只含展示字段（task_id / agent_type / description / status），
    不持有 Agent 实例、消息或结果——已完成 agent 因此不会因实例被 GC 而
    从 ``list_active_agents`` 消失，也不会随历史增长占用大量内存。

    同一 task_id 重复登记（同一 label 重新派发）时覆盖旧快照并移到末尾；
    历史超过 ``_FINISHED_AGENTS_LIMIT`` 条时淘汰最旧记录。

    Args:
        agent: 已结束的 Agent 实例（``SubAgent.run`` 收尾时调用）。
        status: 结束状态：``completed`` / ``failed`` / ``cancelled``。
    """
    from .sandbox_manager import resolve_agent_id

    entry = {
        "task_id": resolve_agent_id(agent),
        "agent_type": str(getattr(agent, "agent_type", "") or "main"),
        "description": str(getattr(agent, "description", "") or ""),
        "status": str(status or "completed"),
    }
    with _finished_agents_lock:
        # 同 id 旧快照先移除：保留最新状态并让它排到末尾（最近结束优先）
        for index in range(len(_finished_agents) - 1, -1, -1):
            if _finished_agents[index].get("task_id") == entry["task_id"]:
                del _finished_agents[index]
        _finished_agents.append(entry)


def list_active_agents() -> list[dict]:
    """列出进程内运行中的 Agent + 最近完成的 Agent 快照（主 Agent 在前）。

    供 ``subagent_opt(op="list")`` 使用，两个数据源合并后按 task_id 去重：

    1. 全局活跃注册表 ``_active_agents``（``BaseAgent.__init__`` 登记、弱引用
       自动清理）——主 Agent 与全部运行中的 SubAgent 实例；``_agent_finished``
       为 True 的实例（``SubAgent.run`` 已进入收尾流程）不在此列；
    2. 已完成历史 ``_finished_agents``（``record_finished_agent`` 写入的
       有界快照）——``SubAgent.run`` 收尾即登记，因此**已完成的 subagent
       仍会列出**（``status`` 为 completed / failed / cancelled），即使其实例
       已被 GC。

    Returns:
        list[dict]：每项 ``{"task_id", "agent_type", "description", "status"}``。
        ``task_id`` 为 Agent **自有标识**（``agent_id``，缺失时回退 ``label``）：
        主 Agent 恒为 ``"main"``，SubAgent 为其 label（后台 ``"sa-xxx"`` /
        并行前台 ``"agent-N"``）——即 ``subagent_opt`` 的 read/wait/kill 可用
        句柄，不是内核 ``ctx.agents`` 注册表的记录 id（``"main-1"`` /
        ``"execute-2"``，见 ``AgentsService.register`` 的 ``agent_kernel_id``）；
        ``agent_type`` 为主 Agent ``"main"`` 或 SubAgent 的派发类型。
        主 Agent 条目排在最前，其次为运行中的 Agent（按 task_id 升序），
        最后为已完成 Agent（按 task_id 升序）。
    """
    from .sandbox_manager import resolve_agent_id

    with _active_agents_lock:
        agents = list(_active_agents)
    with _finished_agents_lock:
        finished = [dict(item) for item in _finished_agents]

    entries: list[dict] = []
    seen: set[str] = set()
    for agent in agents:
        if not isinstance(agent, BaseAgent):
            continue
        if getattr(agent, "_agent_finished", False):
            continue
        task_id = resolve_agent_id(agent)
        if task_id in seen:
            # 同 id 多个实例（测试桩 / 重新创建的 main）只保留第一个
            continue
        entries.append({
            "task_id": task_id,
            "agent_type": str(getattr(agent, "agent_type", "") or "main"),
            "description": str(getattr(agent, "description", "") or ""),
            "status": "running",
        })
        seen.add(task_id)
    for item in finished:
        if item.get("task_id") in seen:
            continue
        entries.append(item)
        seen.add(item.get("task_id"))
    entries.sort(
        key=lambda item: (
            item["agent_type"] != "main",
            item["status"] != "running",
            item["task_id"],
        ),
    )
    return entries


def find_active_agent(agent_id: str) -> "BaseAgent | None":
    """按 Agent 自有标识查找**运行中**的 Agent 实例（找不到返回 None）。

    供 ``subagent_opt(op="send_msg")`` 定位插话目标（send_msg 仅子代理可用，
    目标可为主 Agent / 其他子代理）：遍历全局活跃注册表
    ``_active_agents``（弱引用，GC 自动清理），按 ``resolve_agent_id`` 匹配，
    跳过 ``_agent_finished`` 已置位的实例（``SubAgent.run`` 收尾中 / 已结束）。

    Args:
        agent_id: Agent 自有标识（主 Agent ``"main"`` / 后台 subagent
            ``"sa-xxx"`` / 并行前台 ``"agent-N"``，与 ``subagent_opt(op="list")``
            的 task_id 同一口径）。

    Returns:
        匹配的运行中 Agent 实例；空标识 / 未找到返回 None。
    """
    target = str(agent_id or "").strip()
    if not target:
        return None
    from .sandbox_manager import resolve_agent_id

    with _active_agents_lock:
        agents = list(_active_agents)
    for agent in agents:
        if not isinstance(agent, BaseAgent):
            continue
        if getattr(agent, "_agent_finished", False):
            continue
        if resolve_agent_id(agent) == target:
            return agent
    return None


# ── 全局杀后台任务去重标志 ─────────────────────────────
# ESC 时 render 线程经 run_coroutine_threadsafe 调度杀任务（实时），同时
# 事件循环处理点（Agent.run interrupted 分支 / _wait_background_tasks 中断
# 检查）也会触发——两次调用间 task.cancel()/dict.clear() 幂等无害，但
# kill_process_tree 会重复执行。用标志去重：正在执行时后续调用直接返回 0。
_kill_in_progress = False
_kill_in_progress_lock = threading.Lock()


async def kill_all_active_background_tasks() -> int:
    """ESC 中断时杀掉所有活跃 Agent 的后台任务（bash + subagent）。

    ★ 全局语义：遍历**进程内所有**活跃 Agent（主 Agent + 各 SubAgent，
    WeakSet 自动清理已 GC 实例）的后台任务，不区分归属——ESC 是全局中断
    语义（假定单主 Agent 产品形态；若未来支持多主 Agent 独立运行，需按
    agent 实例维度去重/隔离）。逐个调用 ``_kill_all_background_tasks``：
      - 主 Agent 的 bash 后台任务（_background_tasks，含 managed_by_tool）
      - 主 Agent 的 subagent 后台任务（_subagent_tasks，含 managed_by_tool）
      - 各 SubAgent 内部的 bash 后台任务（SubAgent 的 _background_tasks）

    由中断路径（Agent.run() interrupted 分支 / _wait_background_tasks
    中断检查 / render 线程跨线程调度）在事件循环线程中调用，task.cancel()
    线程安全。带去重标志（_kill_in_progress）：正在执行时并发调用直接返回
    0（ESC 实时调度与事件循环兜底可能同时触发，避免 kill_process_tree
    重复执行；多 Agent 场景下 A 的 kill 进行中时 B 的调用会被去重吞掉，
    符合全局 ESC 语义）。

    Returns:
        被取消的 asyncio 任务总数（去重命中时为 0）。
    """
    global _kill_in_progress
    with _kill_in_progress_lock:
        if _kill_in_progress:
            return 0
        _kill_in_progress = True
    try:
        with _active_agents_lock:
            agents = list(_active_agents)
        total = 0
        for agent in agents:
            try:
                total += await agent._kill_all_background_tasks()
            except Exception:
                _logger.debug(
                    "ESC 杀后台任务失败（agent=%r）", agent, exc_info=True,
                )
        return total
    finally:
        with _kill_in_progress_lock:
            _kill_in_progress = False


def schedule_kill_all_background_tasks(loop=None) -> None:
    """render 线程 ESC 中断时调度杀掉所有后台任务（事件循环线程执行）。

    ESC 中断发生在 render 线程（``_do_interrupt`` → kill_background 回调），
    而 ``asyncio.Task.cancel()`` 须在事件循环线程执行；本函数经
    ``asyncio.run_coroutine_threadsafe`` 把 ``kill_all_active_background_tasks()``
    调度到主事件循环立即执行（事件循环运行中即杀；排队中的后台任务被杀）。

    Args:
        loop: 主事件循环（UI 层在 async 上下文经 ``asyncio.get_running_loop()``
              传入——render 线程中 ``asyncio.get_event_loop()`` 必然抛
              RuntimeError，不可达实时调度）。None 时直接返回（Python 3.9
              的 ``get_event_loop()`` 可能隐式创建并设置临时循环且永不关闭，
              悬空泄漏——调用方应总是传入运行中的主事件循环）。

    事件循环不可用/未运行时仅记日志降级——中断信号已由调用方置位，
    杀任务由下一个事件循环处理点兜底（Agent.run() interrupted 分支 /
    _wait_background_tasks 中断检查），保证最终一致性。
    """
    if loop is None:
        return
    coro = None
    try:
        if not loop.is_running():
            # 事件循环未运行：run_coroutine_threadsafe 排队后永不执行
            # （协程泄漏），跳过——由事件循环处理点兜底
            return
        coro = kill_all_active_background_tasks()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        # 消费 Future 异常：协程内部异常（如未来新增的发布路径）不 retrieve
        # 会在 GC 时打印 "Task exception was never retrieved"——done 回调
        # 取出异常（仅触发 retrieve，异常已被协程内部 try/except 消化）
        fut.add_done_callback(
            lambda f: f.exception() if not f.cancelled() else None,
        )
    except Exception:
        # 调度失败（loop 不可用/不匹配）：关闭已创建的协程避免资源泄漏
        # （真实场景中 run_coroutine_threadsafe 会消费协程；异常路径下
        #   协程对象悬空，显式 close 消除 "coroutine was never awaited"）
        if coro is not None:
            try:
                coro.close()
            except Exception:
                _logger.debug("忽略异常（best-effort 路径）", exc_info=True)
        _logger.debug(
            "ESC 中断调度杀后台任务失败（将由事件循环处理点兜底）",
            exc_info=True,
        )
