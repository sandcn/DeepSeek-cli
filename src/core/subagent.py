"""
SubAgent — 独立上下文的子代理

每个 SubAgent 拥有独立的消息历史，使用非流式 API 调用，
通过 ParallelDisplay 上报状态，结果汇总后返回给父 Agent。

SubAgent 共享 MainAgent 的文件沙盒（SandboxManager），
文件变更记录关联到 MainAgent 的消息索引，确保沙盒一致性。
"""

import asyncio
import inspect
import logging
import sys
import threading
from typing import Optional, Tuple, Callable

from .base_agent import BaseAgent
from .tool_executor_async import ToolScheduler
from .compaction.errors import is_context_overflow_error
from .exceptions import is_network_error
from ..tools.tool_policy import TOOL_EXCLUSION_MAP, get_excluded_tools
# 旧私有名 re-export 兼容（既有测试/外部引用沿用）
_TOOL_EXCLUSION_MAP = TOOL_EXCLUSION_MAP  # noqa: F401
_get_excluded_tools = get_excluded_tools  # noqa: F401

_logger = logging.getLogger(__name__)

# ── 网络错误重试上限 ────────────────────────────────────
# SubAgent.run() 中每次独立模型调用最多重试 3 次（含首次）
_NETWORK_RETRY_MAX = 3

# ── 上下文溢出恢复次数上限（与 dsh compaction-basic 默认一致） ──
# 提供方确认上下文窗口超限时，压缩历史后重试该请求的次数。
_MAX_OVERFLOW_RETRIES = 1

class SubAgent(BaseAgent):
    """独立子代理，在独立线程中运行"""

    def __init__(
        self,
        label: str,
        description: str,
        prompt: str,
        parent_agent,
        model: str = None,
        model_port=None,
        agent_type: str = "execute",
        dispatch_label: str = "",
    ):
        super().__init__()

        self.label = label
        # 文件沙盒锁 / 工具审计使用的唯一 Agent 标识（后台 subagent 的
        # label 即 task_id "sa-xxx"；并行场景为 "agent-N"）。
        self.agent_id = label
        self.description = description
        self.prompt = prompt
        self.parent = parent_agent
        self._event_port = getattr(parent_agent, '_event_port', None)
        self.agent_type = agent_type
        # ★ 2026-08-17（用户需求：agent 内容合并到 subagent）：所属
        #   subagent 工具的 label（tool_call_id）——运行时与面板槽位
        #   dispatch_label 同源（spec["tool_label"]）；随 _record_to_parent
        #   写入会话存档，load 恢复后主轨迹仍可把历史 subagent 合并到
        #   subagent 工具记录（不分两条）。
        self.dispatch_label = dispatch_label

        self._registry = parent_agent.get_tool_registry()
        self._model_port = model_port or getattr(parent_agent, '_async_model_port', None)

        self.model = model or parent_agent.model
        excluded = get_excluded_tools(agent_type)
        # 子代理同样按模型档案的「多模态读图」开关过滤：模型不支持图像输入
        # 时 read_image 不进入子代理的 tool schemas（与主 Agent 同源规则）。
        from ..tools.tool_policy import filter_schemas_for_model
        self.tools = filter_schemas_for_model(
            self._build_tool_schemas(agent_type, excluded),
            self.model,
        )

        # 通过 parent_agent 的 DefaultPromptBuilderAdapter 构建 system prompt，
        # 确保与 MainAgent 使用一致的 cwd 和环境信息（修复 Bug#4）。
        # 「一切皆插件」：类型 → 提示词方法的映射来自 Agent 类型注册表
        # （``src.core.agent_types``，每个类型是清单中的独立插件条目）。
        prompt_port = parent_agent.get_prompt_builder_port()
        from .agent_types import build_prompt_parts

        system_parts = build_prompt_parts(prompt_port, agent_type)
        # 「会话日志即唯一事实源」：SubAgent 拥有自己的会话日志
        from .session_log import LoggedMessageList

        self.messages = LoggedMessageList(
            initial=[
                *[{"role": "system", "content": part} for part in system_parts],
                {"role": "user", "content": prompt},
            ]
        )

        # ★ 收件箱（subagent_opt op="send_msg" 插话）：主 Agent 可能在
        #   SubAgent 实例创建前（任务已登记、尚未 spawn）就投递了消息——
        #   原始 {"from", "content"}（content 为纯文本）暂存在主 Agent
        #   ``_subagent_tasks`` 记录的 ``pending_messages`` 中，此处转入自身
        #   收件箱（转入时拼成 JSON），主循环第一次模型调用前即可作为 user
        #   消息注入（不打断进行中的步骤，与 Ctrl+Enter 插话同一时机语义）。
        try:
            self._adopt_pending_inbox(
                getattr(parent_agent, "_subagent_tasks", None), label,
            )
        except Exception:
            _logger.debug("SubAgent 转入 pending_messages 收件箱失败", exc_info=True)

        # SubAgent 不更新全局沙盒索引，避免多个并发 SubAgent
        # 在 asyncio 单线程中通过 thread local 互相覆盖 parent_idx，
        # 同时防止 SubAgent 自身消息索引污染 SandboxManager 全局索引。
        self._skip_sandbox_update = True

        # ── 上下文压缩（dsh 同款）：SubAgent 拥有独立 ContextManager ──
        # 与主 Agent 共用同一套压缩引擎（阈值/保留尾部/结构化检查点/剪枝），
        # SubAgent 因此也能在长任务中自动压缩，不再受上下文窗口限制。
        try:
            from .context_manager import ContextManager

            self.context_manager = ContextManager(
                messages=self.messages,
                model=self.model,
                config_port=self.get_config_port(),
                tools=self.tools,
                event_port=self._event_port,
                label=self.label,
                # 子代理上下文独立：不写入全局上下文使用率快照（避免覆盖
                # 主 Agent 的模式行百分比与流式增量目标实例）。
                activate_global=False,
                # ★ 压缩提词保留未结束后台任务 task_id（SubAgent 的 bash 表
                #   bg-xxx）——压缩后仍可按 id 经 bash_opt 继续管理
                pending_jobs_fn=getattr(self, "_running_background_jobs", None),
            )
        except Exception:
            self.context_manager = None
            _logger.debug("SubAgent 创建 ContextManager 失败", exc_info=True)

        self.display = None
        self._display_port = None
        self.result: str = ""
        self.error: str = ""
        self.tool_calls_count = 0
        self._tool_calls_count_lock = threading.Lock()

        # 「一切皆插件」：SubAgent 登记到活跃 Agent 注册表（kind=agent_type），
        # 与主 Agent 同处一棵注册表，拥有独立作用域（无内核时静默跳过）。
        try:
            from .adapters import kernel_runtime as _kr

            service = _kr.active_agents_service()
            parent_record = service.of(parent_agent) if service is not None else None
            _kr.register_agent(
                self, kind=agent_type, parent=parent_record, model=self.model, owned=False,
            )
        except Exception:
            _logger.debug("SubAgent 登记到活跃注册表失败", exc_info=True)

    def _build_tool_schemas(self, agent_type: str, excluded: set) -> list:
        """按调用方类型（SubAgent）构建本代理的 tool schemas（提词取子代理版）。

        工具提词按「调用方是不是 SubAgent」分两套，机制在 ``Func`` 基类
        （``Func.tool_description_for`` / ``Func.to_tool_schema_for``）——子代理
        拿到的 subagent_opt 提词是子代理专用版本（只列
        list/release/send_msg/wait_msg，见
        ``SubagentOptFunc.subagent_description``）；主 Agent 仍用
        ``ToolRegistry.get_schemas()`` 的默认（主 Agent 版）提词。

        注册表提供 ``get_tools`` 时按工具类取定制 schema；注册表桩（测试 /
        极简注册表，仅有 ``get_schemas``）时原样用 registry schemas ——兼容
        不强制测试桩实现 ``get_tools``。
        """
        get_tools = getattr(self._registry, "get_tools", None)
        try:
            tool_classes = get_tools() if callable(get_tools) else {}
        except Exception:
            _logger.debug("读取工具类映射失败（回退 registry schemas）", exc_info=True)
            tool_classes = {}
        if not isinstance(tool_classes, dict):
            tool_classes = {}
        schemas = []
        for schema in self._registry.get_schemas():
            name = schema.get("function", {}).get("name")
            if name in excluded:
                continue
            tool_cls = tool_classes.get(name)
            to_schema_for = getattr(tool_cls, "to_tool_schema_for", None)
            if callable(to_schema_for):
                schema = to_schema_for(agent_type)
            schemas.append(schema)
        return schemas

    def _unregister_from_agents(self) -> None:
        """从活跃 Agent 注册表注销本 SubAgent（完成 / 失败 / 取消均调用）。"""
        try:
            from .adapters import kernel_runtime as _kr

            service = _kr.active_agents_service()
            if service is not None:
                service.unregister(self)
        except Exception:
            _logger.debug("SubAgent 注销活跃注册表失败", exc_info=True)

    def _record_finished_snapshot(self) -> None:
        """登记本 SubAgent 的完成快照（``subagent_opt(op=list)`` 展示用）。

        用户需求 2026-11-04：已完成的 subagent 不能从 list 消失。活跃注册表
        是弱引用（实例结束后随时被 GC），因此这里把展示字段写入
        ``base_agent`` 的有界历史；实例被回收后仍能列出。

        状态判定优先级：取消（``CancelledError`` 正在传播——在 ``run`` 的
        ``finally`` 中经 ``sys.exc_info()`` 读取）> 失败（``self.error``
        非空）> 完成。
        """
        from .base_agent import record_finished_agent

        exc_type = sys.exc_info()[0]
        if exc_type is not None and issubclass(exc_type, asyncio.CancelledError):
            status = "cancelled"
        elif getattr(self, "error", ""):
            status = "failed"
        else:
            status = "completed"
        record_finished_agent(self, status=status)

    def get_config_port(self):
        """返回 ConfigPort 实例（委托给 parent Agent）"""
        return self.parent.get_config_port()

    # =================== 主循环 ===================

    async def run(self) -> str:
        """执行子代理循环，返回最终文本结果

        SubAgent 不管理 thread local/全局沙盒索引，原因：
        1. 多个 SubAgent 在 asyncio 单线程中并发执行，thread local 互相覆盖不可行
        2. SubAgent 设置了 _skip_sandbox_update=True，不会通过
           _append_assistant_message 污染 SandboxManager 全局索引
        3. SubAgent 内的文件操作通过 record_file_change_from_context fallback
           到 sandbox_manager.get_current_message_index_safe()，该值保持为
           MainAgent 最后一次设置的正确索引，不受 SubAgent 影响

        网络错误重试：
        - 模型调用异常或返回内容包含网络错误关键词时，最多重试3次
        - 每次重试前向 messages 追加"【继续】"消息通知模型
        - 非网络错误直接返回，不重试
        """
        try:
            return await self._run_impl()
        finally:
            # ★ 「当前所有 agent」快照（subagent_opt op=list）：run 进入收尾
            #   流程即视为结束——list_active_agents 不再把本实例当作运行中的
            #   agent（实例本身仍存活，直到被 GC）。
            self._agent_finished = True
            # ★ 用户需求（2026-11-04）：已完成的 subagent 仍需出现在
            #   subagent_opt(op=list) 中。实例在结束后随时可能被 GC（活跃
            #   注册表是弱引用），因此在此登记一份有界快照（只含展示字段）。
            try:
                self._record_finished_snapshot()
            except Exception:
                _logger.debug("登记已完成 agent 快照失败", exc_info=True)
            # ★ SubAgent 结束时清理未完成的后台 bash 任务（防资源泄漏）：
            #   SubAgent 内部自动转后台 / timeout 为负数的 bash 任务若未完成，
            #   父 Agent 无法访问其任务记录（挂在 SubAgent 的 _background_tasks
            #   ——bash 专用表；SubAgent 无 subagent 后台任务，_subagent_tasks 恒空），
            #   必须在此取消 asyncio task 并终止子进程，防止 task + 子进程长期
            #   残留（fd/进程资源累积 → 后续并行执行卡死）。
            #   清理异常（如再入 CancelledError）不得阻断 _record_to_parent
            #   （/export 导出完整性，P1-4 修复）。
            try:
                await self._cleanup_background_tasks()
            except BaseException:
                _logger.exception(
                    "SubAgent %s 清理后台任务异常（不影响记录导出）", self.label,
                )
            finally:
                # ★ 用户需求（2026-10）：SubAgent 结束（完成 / 失败 / 取消）
                #   即释放其持有的文件沙盒锁——「agent 删除后就释放」，
                #   其他 agent 随后可写同一路径。释放失败不影响记录导出。
                self._release_sandbox_locks()
                # 无论成功/失败/取消，均将完整对话记录到父 Agent（供 /export 导出）
                self._record_to_parent()
                self._unregister_from_agents()

    async def _cleanup_background_tasks(self) -> None:
        """清理 SubAgent 内部未完成的后台 bash 任务。

        取消仍在运行的 asyncio task（_run_pty 的 CancelledError 分支会杀进程树），
        对已记录 pid 且进程尚未退出的任务兜底杀进程树（经公共助手
        ``_cancel_tasks_and_kill_pids``，与 ESC kill 路径共用同一 pid 存活
        判定与取消等待语义），最后清空任务记录。
        """
        from .base_agent import _cancel_tasks_and_kill_pids, _should_kill_process

        tasks_to_cancel: list = []
        pids_to_kill: list = []
        bg = getattr(self, "_background_tasks", {})
        if bg is None:
            bg = {}
        elif not isinstance(bg, dict):
            _logger.warning(
                "SubAgent %s 的 _background_tasks 类型异常: %s（回退为空 dict）",
                getattr(self, "label", "?"), type(bg).__name__,
            )
            bg = {}
        for _task_id, rec in bg.items():
            # record 级防御（P2-2）：异常 record 跳过，避免中断整个清理
            if not isinstance(rec, dict):
                _logger.warning(
                    "SubAgent %s 后台任务记录类型异常: %s（跳过）",
                    getattr(self, "label", "?"), type(rec).__name__,
                )
                continue
            task = rec.get("task")
            if task is not None and not task.done():
                tasks_to_cancel.append(task)
            # 兜底杀进程树（P1-2）：仅当持有 process 对象且进程仍可能存活时
            # 执行（_should_kill_process——process.returncode 非 None 表示
            # 进程已退出、进程组已解散，pid 可能已被 OS 复用，killpg(pid)
            # 会误杀无关进程组——安全红线；process 为 None 无法确认进程
            # 状态，跳过进程树杀——子进程由 task.cancel() 的 CancelledError
            # 分支兜底清理，属有意权衡）。
            pid = rec.get("pid")
            if pid is not None and _should_kill_process(rec.get("process")):
                # 带上根进程创建时间（Windows）、Job 句柄（孤儿后代兜底）：
                # PID 被系统复用时拒绝杀；Job 覆盖 PPID 链断裂的孙进程
                pids_to_kill.append((
                    pid, rec.get("pid_create_time"), rec.get("job_handle"),
                    rec.get("descendant_pids"),
                    rec.get("descendant_create_times"),
                ))
            # ★ P2-2：不再单独 process.kill()——kill_process_tree 已覆盖
            #   进程组 + /proc 后代补杀；此处若再用同一 pid 调用 process.kill()，
            #   killpg 之后 returncode 更新有延迟，pid 可能已被 OS 复用，
            #   存在误杀无关进程的风险（安全红线）。
        await _cancel_tasks_and_kill_pids(tasks_to_cancel, pids_to_kill)
        # ★ 时序说明（P3-3）：此处的 task 完成回调（_complete_background_task
        #   → 写 record）在上面的 await gather 等待期间于事件循环中执行，
        #   先更新 record 再 clear，无数据丢失。
        # ★ P3：全 done 场景（tasks_to_cancel 为空，无 await 点）时，让出一次
        #   事件循环，使已排队（call_soon）的 _on_done 完成回调先执行并写入
        #   done/result，再 clear——避免窗口记录（task 已完成但回调未执行）
        #   的结果静默丢失。
        await asyncio.sleep(0)
        if getattr(self, "_background_tasks", None):
            from .base_agent import _close_background_job

            # 关闭记录持有的 Job 句柄（进程已杀 / 已取消；重复关闭安全）
            for rec in self._background_tasks.values():
                _close_background_job(rec)
            self._background_tasks.clear()
            self._publish_background_task_event()

    async def _run_impl(self) -> str:
        """SubAgent 主循环实现（由 run() 包裹，确保 finally 记录完整对话）。"""
        content = ""

        while True:
            # ── 收件箱插话注入（subagent_opt op="send_msg"） ──
            # 时机：上一轮模型调用与工具执行均已结束、本次模型调用尚未发起
            # （与 Ctrl+Enter 插话同语义——不打断任何正在进行中的步骤）；
            # 消息原文为 JSON：{"from": "<发送方 id>", "content": "<内容>"}。
            self._inject_inbox_messages()

            # ── 自动压缩（dsh agent/pre-step 等价物）：模型调用前检查 ──
            await self._compact_if_needed()

            # ── 模型调用（含网络错误重试 + 上下文溢出恢复） ──
            retry_count = 0
            overflow_retries = 0
            while retry_count < _NETWORK_RETRY_MAX:
                try:
                    reasoning, content, usage, tool_calls = await self._call_model_impl(
                        self.messages,
                        model=self.model,
                        tools=self.tools,
                        display=self.display,
                        label=self.label,
                        silent=True,
                    )
                except asyncio.CancelledError:
                    raise  # 透传取消信号到外层统一处理
                except Exception as e:
                    # 上下文窗口溢出：压缩历史后重试（不计入网络重试预算）
                    if (overflow_retries < _MAX_OVERFLOW_RETRIES
                            and is_context_overflow_error(None, e)
                            and await self._recover_context_overflow()):
                        overflow_retries += 1
                        _logger.warning(
                            "SubAgent %s 上下文溢出，压缩后重试 (第%d次)",
                            self.label, overflow_retries,
                        )
                        continue  # 重新调用模型
                    if retry_count < _NETWORK_RETRY_MAX - 1 and is_network_error("", e):
                        retry_count += 1
                        _logger.warning(
                            "SubAgent %s 模型调用网络错误 (第%d次重试): %s",
                            self.label, retry_count, e,
                        )
                        self.messages.append({
                            "role": "user",
                            "content": "【继续】网络错误已恢复，请重试",
                        })
                        continue  # 重新调用模型
                    return self._handle_model_error(e)

                # ── 模型返回错误文本（不抛异常）时的溢出恢复 ──
                if (not tool_calls and overflow_retries < _MAX_OVERFLOW_RETRIES
                        and is_context_overflow_error(content)
                        and await self._recover_context_overflow()):
                    overflow_retries += 1
                    _logger.warning(
                        "SubAgent %s 上下文溢出（错误文本），压缩后重试 (第%d次)",
                        self.label, overflow_retries,
                    )
                    continue  # 重新调用模型

                # ── 模型调用成功，检查返回内容是否含网络错误 ──
                # API 层重试用尽后返回错误字符串（不抛异常），需在此检测
                if not tool_calls and is_network_error(content, None):
                    if retry_count < _NETWORK_RETRY_MAX - 1:
                        retry_count += 1
                        _logger.warning(
                            "SubAgent %s 返回内容含网络错误 (第%d次重试): %s",
                            self.label, retry_count, content[:100],
                        )
                        self.messages.append({
                            "role": "user",
                            "content": "【继续】网络错误已恢复，请重试",
                        })
                        continue  # 重新调用模型
                    # 重试用尽，返回错误
                    err_msg = content or "网络错误重试失败"
                    _logger.error(
                        "SubAgent %s 网络错误重试 %d 次仍失败: %s",
                        self.label, _NETWORK_RETRY_MAX, err_msg[:200],
                    )
                    self.error = err_msg
                    return f"错误: {err_msg}"

                # 模型调用正常，跳出重试循环
                break

            self._update_display(usage)

            if not tool_calls:
                # ── 后台任务处理：模型完成对话但后台任务可能有结果 ──
                # bash 后台任务（timeout 为负数 / 自动转后台）注册在本 SubAgent 的
                # _background_tasks 成员中；有完成/等待完成的后台任务时，
                # 把结果 JSON 作为用户消息插入，继续让模型处理一轮。
                if await self._process_background_tasks():
                    continue
                # ── 收件箱插话（subagent_opt op="send_msg"） ──
                # 本轮原本要返回结果，但期间收到其他 agent 的插话消息：
                # 注入为 user 消息后继续下一轮模型调用（不提前结束任务）。
                if self._inject_inbox_messages():
                    continue
                self.result = content
                return content

            try:
                await self._handle_tool_calls(content, tool_calls, reasoning)
            except asyncio.CancelledError:
                raise  # 透传取消信号到外层统一处理
            except Exception as e:
                _logger.error("SubAgent %s tool call handling failed: %s", self.label, e)
                self.error = str(e)
                return f"工具调用处理失败: {e}"

    # =================== 内部方法 ===================

    async def _compact_if_needed(self) -> None:
        """模型调用前的自动压缩检查（dsh ``agent/pre-step`` 等价物）。"""
        if getattr(self, "context_manager", None) is None:
            return
        try:
            await asyncio.to_thread(self.maybe_compact)
        except Exception:
            _logger.debug("SubAgent 自动压缩检查异常", exc_info=True)

    async def _recover_context_overflow(self) -> bool:
        """上下文窗口溢出恢复：压缩历史并返回是否发生了缩减。"""
        if getattr(self, "context_manager", None) is None:
            return False
        try:
            return await asyncio.to_thread(self.recover_context_overflow)
        except Exception:
            _logger.debug("SubAgent 上下文溢出恢复异常", exc_info=True)
            return False

    def _handle_model_error(self, error: BaseException) -> str:
        """模型调用异常处理"""
        self.error = str(error)
        _logger.error("SubAgent %s model call failed: %s", self.label, error)
        if self.display:
            self.display.update_model_phase(self.label, "error", str(error))
        return f"错误: {error}"

    def _record_to_parent(self) -> None:
        """将 SubAgent 完整对话记录到父 Agent（供 /export 导出到 markdown）。

        子代理在 run() 结束时（无论成功/失败/取消）把自身完整消息列表
        （system/user/assistant/tool 全部往返）挂到 parent_agent 的
        ``_subagent_records`` 列表上，/export 命令据此渲染 subagent 聊天信息。

        去重策略：以 label 为键，同 label（重试场景重新派发）覆盖旧记录。
        """
        parent = getattr(self, "parent", None)
        if parent is None:
            return
        records = getattr(parent, "_subagent_records", None)
        if records is None:
            records = []
            setattr(parent, "_subagent_records", records)
        record = {
            "label": self.label,
            "description": self.description,
            "agent_type": self.agent_type,
            "prompt": self.prompt,
            "status": "error" if self.error else "done",
            "result": self.result,
            "error": self.error,
            # ★ 2026-08-17（用户需求：load 命令后也要合并）：所属 subagent
            #   tool_call_id 随会话存档持久化——/load/--load 恢复后
            #   restore_trace_archive 凭此把历史 subagent 合并到主轨迹对应
            #   subagent 工具记录（旧会话无该字段 → 空串，独立记录兼容）。
            "dispatch_label": self.dispatch_label,
            "tool_calls_count": self.tool_calls_count,
            "messages": [dict(m) for m in self.messages],
        }
        for i, r in enumerate(records):
            if r.get("label") == self.label:
                records[i] = record
                return
        records.append(record)

    async def _call_model_impl(self, messages, model=None, tools=None, display=None, label=None, silent=False):
        """调用模型，包装 ModelResult 为 (reasoning, content, usage, tool_calls) 元组

        无超时限制，等待到底（与工具执行策略一致）。
        CancelledError 透传不消化，由上层
        asyncio.gather(return_exceptions=True) 统一兜底收集。

        优先使用异步 ModelPort（async_model_port.call），
        降级到同步 call_model（兼容旧路径）。

        重试策略：SubAgent 传 ``override_max_retries=1`` + ``fixed_delay_sec=0``，
        禁用 API 层全局长重试（默认 MAX_RETRIES=10 × RETRY_BASE_SEC=30 ≈ 5 分钟）。
        原因：
        - SubAgent 是并行临时任务，API 报错时应快速失败返回结果，而非长时间
          重试拖住父 Agent（用户侧现象：子代理"调用一两个工具后卡住 5 分钟"）。
        - API 层不再长重试后，由 SubAgent 主循环的 ``_NETWORK_RETRY_MAX=3``
          提供有限次快速重试（每次请求秒级失败，不叠加长等待）。
        """
        if self._model_port is not None:
            # 兼容不支持重试参数的自定义端口（旧 Mock 等）：按签名探测决定是否
            # 传重试参数。此前用 except TypeError 兜底——若 ModelPort.call 内部
            # 因真实 bug 抛 TypeError 会被误判成「旧签名」并二次调用，掩盖根因。
            accepts_retry = True
            try:
                params = inspect.signature(self._model_port.call).parameters
                accepts_retry = (
                    "override_max_retries" in params
                    or "fixed_delay_sec" in params
                    or any(
                        p.kind is inspect.Parameter.VAR_KEYWORD
                        for p in params.values()
                    )
                )
            except (TypeError, ValueError):
                accepts_retry = True
            if accepts_retry:
                result = await self._model_port.call(
                    messages, model, tools, display, label, silent,
                    override_max_retries=1, fixed_delay_sec=0,
                )
            else:
                result = await self._model_port.call(
                    messages, model, tools, display, label, silent,
                )
            return result.reasoning, result.content, result.usage, result.tool_calls
        from .adapters.model import get_sync_call_model
        _sync_call_model = get_sync_call_model()
        result = await asyncio.to_thread(_sync_call_model, messages, model, tools, display, label, silent)
        return result

    def _update_display(self, usage):
        """更新显示状态（仅显示层）。

        注意：token 统计由模型调用层统一累计（_call_model_impl → api 层
        stream_call_async/_call_sync_async 内部已 accumulate_usage），
        此处不再重复累计，否则 SubAgent 每次模型调用的 input/output/calls
        会被统计两次，导致 /usage 输入 tok 翻倍（Bug 修复）。
        """
        from .events.display_types import UsageUpdatedEvent, ModelPhaseEvent

        if self.display:
            if usage is not None:
                self.display.update_usage(self.label, usage, replace=False)
            self.display.update_model_phase(self.label, "")
        else:
            # display 为 None 时回退到 EventPort 路径
            if usage is not None:
                self._event_port.publish_event(UsageUpdatedEvent(
                    label=self.label, usage=usage, replace=False, source=self.label,
                ))
            self._event_port.publish_event(ModelPhaseEvent(
                label=self.label, phase="", info="", source=self.label,
            ))

    async def _handle_tool_calls(self, content: str, tool_calls: list, reasoning_content: str = None):
        """处理工具调用（委托给全局 ToolScheduler 单例统一调度）

        ToolScheduler 自动根据工具数量和依赖关系选择执行策略：
        - 空列表 → 直接返回
        - 全部工具 → 通过全局 DAG 拓扑分层调度（单工具/多工具统一）

        ★ subagent 直接后台执行：SubAgent 工具白名单本就排除 subagent
        （_TOOL_EXCLUSION_MAP 全类型排除），本层无需也不应创建共享
        ParallelExecutor barrier（旧共享批量并行模式已随 background 参数
        移除——subagent 工具在内部自启独立 asyncio 后台任务）。
        """
        self._append_assistant_message(content, tool_calls, reasoning_content)

        on_before, on_after, run_method = self._build_tool_callbacks()

        # UNIQUE_PATH: SubAgent 工具执行入口，项目唯二 schedule() 调用方之一
        results = await ToolScheduler.default().schedule(
            tool_calls,
            agent_ref=self,
            on_before=on_before,
            on_after=on_after,
            run_method=run_method,
        )

        # 收集所有工具结果，确保 messages 序列完整
        # ★ 防御性修复：ToolScheduler 调度结果可能因极端时序/异常而缺失
        #   某个 tool_call 的结果。若不补发，下一轮模型调用会携带
        #   「assistant 带 tool_calls 但无对应 tool 消息」的不完整历史，
        #   触发 API 400（An assistant message with 'tool_calls' must be
        #   followed by tool messages responding to each 'tool_call_id'）。
        #   此处对缺失结果的 tool_call 补发失败结果，保证消息序列自洽。
        executed_ids: set = set()
        for tool_call_id, output, _ in results:
            self._append_tool_result(tool_call_id, output)
            executed_ids.add(tool_call_id)
        for tc in tool_calls:
            tc_id = tc.get("id")
            if tc_id and tc_id not in executed_ids:
                _logger.warning(
                    "SubAgent %s 工具调用结果缺失 (tool_call_id=%s)，补发失败结果以保持消息序列完整",
                    self.label, tc_id,
                )
                self._append_tool_result(
                    tc_id,
                    f"工具执行失败: 调度器未返回该工具调用的结果 (tool_call_id={tc_id})",
                )

    def _build_tool_callbacks(
        self,
    ) -> Tuple[Optional[Callable], Optional[Callable], Optional[Callable]]:
        """构建工具执行回调三元组 (on_before, on_after, run_method)"""
        from .internal.agent._tool_callbacks import _run_file_display

        display = self.display

        def on_before(tc, detail):
            tool_name = tc["name"]
            if display:
                # ★ BUG（2026-08-16，显示多一行修复）：透传 tool_call_id——
                #   流式 parsing（api/stream/handlers/tool_calls.py）已带
                #   tool_id（_stream_label）发布 ToolParsingEvent，此处不传
                #   tool_id 会与流式 parsing 记录分裂（start 无 id 无法认领
                #   带 id 的 parsing 记录 → 同一次调用两条记录 → 面板同一
                #   工具显示两行）。SubAgent.display 为 EventBusDisplayProxy
                #   （ParallelExecutor 装配），tool_parsing/tool_start 均支持
                #   tool_id 参数。
                tool_id = tc.get("id", "")
                display.tool_parsing(self.label, tool_name, detail, tool_id=tool_id)
                display.tool_start(self.label, tool_name, detail, tool_id=tool_id)

        def on_after(tc, output, success):
            tool_name = tc["name"]
            if success:
                # ToolScheduler 同步调用 on_after，在线程锁保护下自增计数器
                with self._tool_calls_count_lock:
                    self.tool_calls_count += 1
            if display:
                display.tool_done(self.label, tool_name, success=success,
                                  tool_id=tc.get("id", ""))

        async def run_method(func, tc):
            from .internal.agent._tool_context import run_with_tool_context
            # SubAgent 事件 label 为 agent-1 等（与 start_capture 语义一致），
            # 工具输出经 contextvar 定向路由到对应 label。
            if tc["name"] in ("write", "edit"):
                coro = _run_file_display(func, display)
            else:
                coro = func.execute()
            return await run_with_tool_context(self.label, coro)

        return on_before, on_after, run_method


# ── 端口依赖边界说明 ─────────────────────────────────
# SubAgent 通过 self._event_port（EventPort）发送事件到前端：
# 1. _event_port 从父 Agent 继承，父 Agent 在 __init__ 中注入 EventPort 实现
# 2. 事件发布路径：SubAgent → self._event_port.publish_event() → EventPort 适配器 → DisplayEventBus
# 3. extract_key_params 是工具参数格式化函数，无 UI 副作用，作为纯工具函数延迟导入
