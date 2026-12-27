from __future__ import annotations

import logging
from typing import Optional

from .internal.agent._capture_manager import CaptureManager
from .base_agent import BaseAgent, kill_all_active_background_tasks
from .internal.agent._tool_callbacks import ToolCallbackChain
from .pipeline import Pipeline, PipelineContext
from .tool_executor_async import ToolScheduler
from .ports.tools import ToolRegistryPort
from .adapters.tools import get_default_tool_registry  # noqa: F401  （re-export 兼容）
from .adapters.kernel_runtime import (
    active_tool_registry,
    active_async_model_port,
    active_config_port,
    active_prompt_builder_port,
)
from ..core.ports import ConfigPort
from ..core.adapters.prompt_builder import DefaultPromptBuilderAdapter
from ..core.ports.observability import ObservabilityPort
from ..core.adapters.interrupt import DefaultInterruptAdapter
from .middleware.observability import _AsyncObservabilityMiddleware  # noqa: F401 — re-exported
from .middleware.audit import _AuditLogMiddleware  # noqa: F401 — re-exported
from .middleware.interrupt import _InterruptCheckMiddleware  # noqa: F401 — re-exported
from .middleware.adapters import _ToolRegistryAdapter  # noqa: F401 — re-exported
_logger = logging.getLogger(__name__)

from .agent_di import _create_default_ports, _resolve_port

__all__ = [
    "Agent",
    # 兼容面（向后 re-export）
    "get_default_tool_registry",
    "_AsyncObservabilityMiddleware",
    "_AuditLogMiddleware",
    "_InterruptCheckMiddleware",
    "_ToolRegistryAdapter",
]


class Agent(BaseAgent):
    """对话代理，封装模型调用和工具执行逻辑

    Agent 的核心对话循环使用 Pipeline 中间件管道驱动，
    可通过 pipeline.use() 注册自定义中间件扩展行为。
    """

    def __init__(self, model=None, registry=None, sandbox=None,
                 display_port=None, event_port=None, output_port=None,
                 config_port=None, async_model_port=None,
                 prompt_builder_port=None,
                 observability_port: Optional[ObservabilityPort] = None):
        """初始化 Agent。

        Args:
            model: 模型名称
            registry: 工具注册表
            sandbox: 沙盒管理器
            display_port: 显示端口
            event_port: 事件端口
            output_port: 输出端口
            config_port: 配置端口
            async_model_port: 异步 AsyncModelPort
                              默认 DefaultAsyncModelAdapter()（异步优先）
                              传入 None 禁用异步路径
            prompt_builder_port: DefaultPromptBuilderAdapter 实例
            observability_port: ObservabilityPort 实例（可观测性）
                                默认 DefaultObservabilityAdapter()
        """
        super().__init__()
        # ── subagent 后台任务表（仅主 Agent 独有） ──
        # 后台 subagent 仅主 Agent 可派发（SubAgent 工具白名单全类型排除 +
        # 运行时 isinstance 校验双保险），因此 _subagent_tasks 表只在主
        # Agent（本类）显式初始化；SubAgent 继承 BaseAgent 不持有该表——
        # subagent_opt 的 read/wait/kill/wait_all 只操作本表（SubAgent 可用
        # 其余 op：list/release/send_msg/wait_msg——send_msg / wait_msg 仅
        # 子代理（sa-xxx）可用，主 Agent 调用被拒绝，主 Agent 经
        # wait/wait_all 读取子代理消息；任务表类 op 由执行层明确拒绝）。
        self._subagent_tasks: dict[str, dict] = {}
        # CaptureManager — 统一的 stdout 捕获管理器
        self._capture_mgr = CaptureManager()
        # ToolCallbackChain — 工具回调链独立封装
        self._tool_callbacks = ToolCallbackChain(self)

        self._registry = registry or active_tool_registry()

        # ── 默认端口工厂（延迟导入） ────────────────────
        _defaults = _create_default_ports()

        # ── 内核服务优先（一切皆插件）：无内核时回退默认适配器 ──
        if prompt_builder_port is None:
            prompt_builder_port = active_prompt_builder_port()
        if async_model_port is None:
            async_model_port = active_async_model_port()
        if config_port is None:
            config_port = active_config_port()

        # ── PromptBuilderPort ────────────────────────────
        self._prompt_builder_port = _resolve_port(prompt_builder_port, _defaults, "prompt_builder")

        # ── 异步 ModelPort（默认启用） ────────────────────
        self._async_model_port = _resolve_port(async_model_port, _defaults, "async_model")
        self._call_model_async = self._wrap_async_model_port(self._async_model_port)

        # 「会话日志即唯一事实源」：消息视图由 SessionLog 驱动
        # （LoggedMessageList 完整兼容 list 语义，读写都落到日志）。
        from .session_log import LoggedMessageList

        self.messages = LoggedMessageList(
            initial=[
                {"role": "system", "content": part}
                for part in self._registry.build_system_prompt()
            ]
        )

        # ── ConfigPort 注入 ───────────────────────────────
        self._config_port = _resolve_port(config_port, _defaults, "config")
        self.model = model or self._config_port.get_model()
        # 工具集保留注册表全集（preset 等上层可再过滤）；read_image 等模型
        # 能力相关工具在每次请求前由 ``_get_active_tools`` 按当前模型档案的
        # 「多模态读图」开关动态过滤——这样运行期切换模型/修改开关都能即时
        # 生效（既不会在 false 时加载，也不会在改成 true 后无法恢复）。
        self.tools = self._registry.get_schemas()

        # ── ObservabilityPort（可观测性） ────────────────
        self._observability_port = _resolve_port(observability_port, _defaults, "observability")

        # ── ToolRegistry 包装 ─────────────────────────
        self._tool_registry_port: ToolRegistryPort = _ToolRegistryAdapter(self._registry)

        # _async_tool_executor: [DEPRECATED] 向后兼容别名，实际指向 ToolScheduler 全局单例。
        # 新代码请直接使用 ToolScheduler.default()。无 `.` 调用方，仅作为属性引用存在。
        self._async_tool_executor_val = ToolScheduler.default()

        # ── UI Ports（display/events/output） ────────────
        if display_port is not None and event_port is not None and output_port is not None:
            self._display_port = display_port
            self._event_port = event_port
            self._output_port = output_port
        else:
            self._display_port = _defaults["display"]
            self._event_port = _defaults["events"]
            self._output_port = _defaults["output"]
        self.display = self._display_port
        self.context_manager = None
        # ── InterruptPort（中断检查） ────────────────────
        self._interrupt_port = DefaultInterruptAdapter()

        # ── 工具完成回调列表（TUI 刷新等外部监听） ────────
        self._on_tool_completed_callbacks: list = []

        if sandbox is not None:
            self.sandbox = sandbox
        else:
            from .sandbox_manager import get_sandbox_manager
            self.sandbox = get_sandbox_manager()

        # ── Pipeline（中间件管道）：从中间件注册表装配 ─────
        self._pipeline = Pipeline()
        from .middleware.registry import (
            builtin_middleware_factories,
            middleware_factories,
        )

        for factory in builtin_middleware_factories():
            try:
                self._pipeline.use_async(factory())
            except Exception:
                _logger.warning("内置中间件装配失败: %r", factory, exc_info=True)
        for factory in middleware_factories():
            try:
                self._pipeline.use_async(factory())
            except Exception:
                _logger.warning("扩展中间件装配失败: %r", factory, exc_info=True)

    # ── _async_tool_executor 废弃属性（property + setter） ──

    @property
    def _async_tool_executor(self):
        import warnings
        warnings.warn("_async_tool_executor is deprecated, use ToolScheduler.default()", DeprecationWarning, stacklevel=2)
        return self._async_tool_executor_val

    @_async_tool_executor.setter
    def _async_tool_executor(self, value):
        self._async_tool_executor_val = value

    # ── stdout 捕获（CaptureManager） ─────────────────
    # 调用方通过 agent._capture_mgr.xxx() 直接访问：
    #   _tool_callbacks.py: agent._capture_mgr.start_capture(label) / stop_capture(label)
    #   pipeline.py:       agent._capture_mgr.cleanup()

    @property
    def _capture_state(self) -> dict | None:
        """保持对 diagnose_stdout_leak.py 的向后兼容。"""
        return getattr(self._capture_mgr, '_state', None)

    # ── 工具完成回调 ──────────────────────────────────────

    def add_on_tool_completed(self, callback) -> None:
        """注册工具完成回调，在每次工具执行完成后调用。

        callback 签名: callback(tc: dict, output: str, success: bool) -> None
        在 display.tool_done() 之后调用，可用于 TUI 刷新等场景。
        """
        self._on_tool_completed_callbacks.append(callback)

    # ── Pipeline 访问 ─────────────────────────────────────

    @property
    def pipeline(self) -> Pipeline:
        """获取 Agent 的 Pipeline 实例，用于注册自定义中间件"""
        return self._pipeline

    def build_system_prompt(self) -> list[str]:
        """构建系统提示词。"""
        from ..prompt_builder.builder import build_system_prompt as _build
        return _build()

    def rebuild_system_prompt(self) -> None:
        """按当前运行模式重建系统提示词消息（保留非 system 消息）。

        供 Ctrl+B 循环切换主 agent 运行模式（空/简单/标准）时调用——替换
        system 消息为最新 ``build_system_prompt()`` 结果，保留用户/助手历史。
        """
        parts = self.build_system_prompt()
        system_msgs = [{"role": "system", "content": part} for part in parts]
        old_system_count = sum(1 for m in self.messages if m.get("role") == "system")
        non_system = [m for m in self.messages if m.get("role") != "system"]
        # ★ 就地更新（``[:]``）保持 messages 列表**引用不变**——ContextManager
        #   持有同一引用（session 初始化时 ``messages=self._agent.messages`` 传入），
        #   若重新绑定 self.messages 会与 ContextManager 脱节（百分比统计旧列表）。
        self.messages[:] = system_msgs + non_system
        # ★ 沙盒索引同步（修复）：system 消息条数变化会使后续非 system 消息
        #   整体平移（旧索引 = old_system_count + i，新索引 = new_count + i）。
        #   沙盒记录索引须同步平移，否则 Ctrl+B 模式切换后回滚定位错位。
        delta = len(system_msgs) - old_system_count
        if delta:
            try:
                from .sandbox_manager import get_sandbox_manager

                sm = get_sandbox_manager()
                if sm is not None:
                    sm.shift_indices_by(old_system_count, delta)
            except Exception:
                _logger.debug("系统提词重建后同步沙盒索引失败", exc_info=True)
        # ★ 系统提词变化后刷新上下文使用率（TUI 模式行行首动态刷新）。
        #   force=True：Ctrl+B 模式切换时 system 消息**条数**可能不变、
        #   仅内容替换——懒同步（len 判断）会命中旧缓存，百分比不更新；
        #   强制 resync 重算（低频，O(n) 可接受）。
        cm = getattr(self, "context_manager", None)
        if cm is not None:
            try:
                cm.refresh_usage(force=True)
            except Exception:
                _logger.debug("系统提词重建后刷新上下文使用率失败", exc_info=True)

    def _get_active_tools(self) -> list[dict]:
        """返回当前工具 schemas（按**当前模型**与**当前运行模式**动态过滤）。

        模型可在运行期经 ``/model`` / ``/models`` / Ctrl+N 切换；这里每次
        请求都按 ``self.model`` 对应的模型档案重新判定，``multimodal=false``
        时 read_image 不会出现在请求的 tool schemas 中。

        ``subagent`` / ``subagent_opt`` 在主 Agent 的**所有运行模式**
        （空/简单/标准）下都必须可用（用户需求 2026-10-25 方案 A + 2026-11-04）：
        空模式提词允许「用户明确点名要求时派发子代理」，且
        ``subagent_opt(op="release")`` 是主 Agent 文件沙盒锁的唯一主动释放通道，
        移除会让持锁方无法主动释放。过滤仍经
        ``filter_schemas_for_empty_mode``，该函数对
        ``src.core.agent_types.DELEGATION_TOOLS`` **永不剔除**（即使排除集合
        被填回也强制保留）；Ctrl+B 切换模式后下一次请求即生效（只做移除，
        不会恢复被 preset 排除的工具）。preset 侧由
        ``src.plugins.presets.apply_to_agent`` 对主 Agent 同样豁免这两项。
        """
        from ..prompt_builder.builder import is_empty_mode
        from ..tools.tool_policy import filter_schemas_for_empty_mode, filter_schemas_for_model

        items = filter_schemas_for_model(self.tools, self.model)
        if is_empty_mode():
            items = filter_schemas_for_empty_mode(items)
        return items

    def get_tool_registry(self):
        """返回工具注册表实例"""
        return self._registry

    @staticmethod
    def _wrap_async_model_port(async_model_port):
        """将 AsyncModelPort 的 ModelResult 返回值包装为旧版 (reasoning, content, usage, tool_calls) 元组。

        返回 async 函数，可直接用于 Pipeline 的异步路径。
        """
        async def wrapped(messages, model=None, tools=None, display=None, label=None, silent=False):
            result = await async_model_port.call(messages, model, tools, display, label, silent)
            return result.reasoning, result.content, result.usage, result.tool_calls

        return wrapped

    def get_async_model_port(self):
        """返回当前 AsyncModelPort 实例（供 AsyncSubAgent 等使用）"""
        return self._async_model_port

    def get_tool_registry_port(self) -> ToolRegistryPort:
        """返回 ToolRegistry 实例"""
        return self._tool_registry_port

    def get_prompt_builder_port(self) -> DefaultPromptBuilderAdapter:
        """返回 DefaultPromptBuilderAdapter 实例"""
        return self._prompt_builder_port

    def get_config_port(self) -> ConfigPort:
        """返回 ConfigPort 实例"""
        return self._config_port

    def get_observability_port(self) -> ObservabilityPort:
        """返回 ObservabilityPort 实例"""
        return self._observability_port

    def _append_assistant_msg(self, content, reasoning=None):
        """追加普通 assistant 消息（不含 tool_calls），委托给 _append_assistant_message。"""
        self._append_assistant_message(content, reasoning_content=reasoning)

    # =================== 对话循环（默认异步） ===================

    # =================== 对话循环（纯异步） ===================

    async def run(self):
        """纯异步执行对话（用于已有事件循环的上下文）

        循环处理后台任务：一轮对话完成后，若存在后台任务（bash timeout 为负数 / 自动转后台），
        - 有已完成的后台任务 → 把结果（JSON：task_id + 命令输出按
          stdout/stderr/returncode 三元展开）合并为**一条**用户消息插入，
          继续一轮对话让模型处理；
        - 无已完成但仍有运行中的后台任务 → 等待全部完成后合并插入结果，
          再来一轮对话。
        """
        await self._interrupt_port.reset()

        interrupted = False
        while True:
            ctx = PipelineContext(self)
            # 将会话状态机引用从 agent 临时属性转移到 PipelineContext
            sm = getattr(self, '_session_state_machine', None)
            if sm is not None:
                ctx.session_state_machine = sm
            # 将 interrupt_port 传递给 PipelineContext，供 pipeline 直接使用
            ctx.interrupt_port = self._interrupt_port
            interrupted = await self._pipeline.run_round_async(ctx)
            if interrupted:
                # ★ 用户按 ESC（kill_background 标志置位）：杀掉所有后台
                #   bash 和 subagent（含 managed_by_tool 的；遍历全局活跃
                #   Agent 注册表，覆盖主 Agent 与所有 SubAgent 的后台任务表）。
                #   普通中断（Ctrl+C/双 Esc/clawbot /stop/网络错误/中间件或
                #   工具异常置位 interrupted）不杀后台任务——只终止当前生成，
                #   后台任务继续运行（既有语义，P0 修复）。
                try:
                    from .interrupt_state import is_kill_background_requested
                    if is_kill_background_requested():
                        # 若 render 线程实时调度已先行杀任务，此处经
                        # _kill_in_progress 去重返回 0（幂等兜底，无副作用）
                        await kill_all_active_background_tasks()
                except Exception:
                    _logger.debug(
                        "ESC 中断后杀后台任务异常", exc_info=True,
                    )
                break
            # ── /loop 续跑提词：pipeline 一轮完成之后、等待后台 bash/subagent
            #    **之前**同步生成（不能异步——下一轮 run 处要取用结果）。
            #    未处于 /loop 模式时服务未 arm，钩子内部直接返回。
            await self._maybe_generate_loop_prompt()
            # ── 后台任务处理：一轮对话完成后检查后台任务结果 ──
            # bash 后台任务（_background_tasks）与 subagent 后台任务
            # （_subagent_tasks）分表独立收集；两类结果（含多个任务）统一
            # 合并为**一条**用户消息插入（`_append_background_result_messages`
            # 负责合并），再继续一轮对话让模型处理。
            bg_msgs = await self._collect_background_task_messages()
            sa_msgs = await self._collect_subagent_task_messages()
            if bg_msgs or sa_msgs:
                self._append_background_result_messages(bg_msgs + sa_msgs)
            else:
                # ★ ESC 在等待后台任务期间杀任务（_wait_background_tasks 的
                #   kill 分支）后，会话层保持中断语义：返回 interrupted=True
                #   ——_finalize_round 据此发射中断事件 / 保存 checkpoint /
                #   走 interrupted 状态转换，与用户按 ESC 中断生成一致
                #   （P1-2 修复：修复前 kill 后返回 False，中断"无痕消失"）。
                try:
                    from .interrupt_state import is_kill_background_requested
                    if is_kill_background_requested():
                        interrupted = True
                except Exception:
                    _logger.debug("检查 kill_background 标志异常", exc_info=True)
                break
        # ★ 主 Agent 的文件沙盒锁**不在轮次结束自动释放**（用户需求 2026-10）：
        #   锁必须持续到「持锁 Agent 主动释放」或「Agent 删除 / 沙盒清空」。
        #   修复前此处释放会让主 Agent 先写 a.txt、下一轮再派发 SubAgent 写
        #   a.txt 时直接成功（无「写入被锁定」报错），与独占语义矛盾；该释放
        #   点还会与仍在运行的后台 subagent 形成竞态。主 Agent 的锁改由
        #   `subagent_opt(op="release")` 主动释放，进程退出时随内存 map 消失。
        return interrupted

    # ── 兼容旧版直接调用（某些测试可能直接使用） ──────────

    async def run_async(self):
        """兼容旧版调用，委托给 run()

        某些测试/使用方直接调用 run_async，保留此别名确保兼容。
        """
        return await self.run()

    # =================== 工具调用处理 ===================

    async def _handle_tool_calls(self, content, tool_calls, reasoning_content=None, usage=None):
        """处理工具调用（委托给 ToolCallbackChain）。"""
        return await self._tool_callbacks.handle_tool_calls(content, tool_calls, reasoning_content, usage)

    # ── 工具回调已移入 ToolCallbackChain ──────────────
    # _sanitize_args_for_log / _on_before_tool /
    # _on_after_tool / _run_tool_method / _show_tool_execution_summary
    # 均通过 self._tool_callbacks 直接访问，Agent 不再提供薄委托。


# 以下类已提取到 middleware/ 包，在此 re-export：
# _AsyncObservabilityMiddleware → middleware/observability.py
# _AuditLogMiddleware          → middleware/audit.py
# _InterruptCheckMiddleware    → middleware/interrupt.py
# _ToolRegistryAdapter         → middleware/adapters.py
