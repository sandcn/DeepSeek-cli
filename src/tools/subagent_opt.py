"""
subagent_opt — 按 task_id 操作后台 subagent 任务 / 列出活跃 agent

配合 subagent 工具（直接后台执行）使用。subagent 后台启动后返回
{"task_id": "sa-xxx", "status": "running", "description": "...", "type": "..."}，
大模型可据此用 subagent_opt 工具按 task_id 操作：

- op=read     读取后台 subagent 任务当前状态与已产生的结果，立即返回（不等待完成）
- op=wait     等待任务执行完成并获取结果（JSON：task_id/description/status/output）
- op=kill     取消后台 subagent 任务（级联取消其内部 SubAgent）
- op=wait_all 等待**所有**后台 subagent 任务完成，返回每个任务结果的 JSON 数组
             （无需 task_id；timeout 秒，默认 300/0 无限）
- op=list     列出当前所有 agent 的 agent 类型与 task_id（无需 task_id，
             含主 Agent）——数据源为进程内活跃 Agent 注册表 + 调用方
             的 subagent 后台任务表（仅主 Agent 持有该表）
- op=release  释放**调用方自己持有**的文件沙盒锁（参数只有 file）；
             调用方不是锁持有者时拒绝，主 Agent 也没有特权
- op=send_msg **仅子代理（``sa-xxx``）可用**（主 Agent 调用被拒绝——主 Agent
             经 wait / wait_all 读取子代理发来的消息）：按 task_id 找到运行中的
             agent，把 content 注入其用户消息（进入该 agent 收件箱，等它当前
             思考 / 回答 / 工具调用结束后、下一次模型调用前生效；不打断进行中
             的步骤）。**content 参数是纯文本消息内容（不是 JSON）**——``{"from":
             "<发送方 agent id>", "content": "<内容>"}`` 的 JSON 由工具在投递到
             目标 agent 时才拼装（调用方不要自行包 JSON）
             ——task_id 为目标 agent 标识（``main`` / ``sa-xxx`` / ``agent-N``，
             均可由 op=list 取得）；目标不存在 / 已结束返回错误提示
- op=wait / op=wait_all 等待期间，若调用方收件箱收到其他子代理发来的消息
             （send_msg 投递），立即读取并随结果 JSON 的 ``messages`` 字段返回
             （未完成任务保留在表、继续运行，可再次 wait / wait_all）
- op=wait_msg **仅子代理（``sa-xxx``）可用**（主 Agent 调用被拒绝——主 Agent
             经 wait / wait_all 读取子代理消息）：等待收件箱收到其他 agent
             （主 Agent / 其他子代理）经 send_msg 发来的消息，收到即读取并
             返回 JSON ``{"timed_out": false, "count": N, "messages": [...]}``；
             超时返回 ``{"timed_out": true, "count": 0, "messages": []}``。
             ★ 必须显式传正数 timeout（秒）——未传 / <=0 / inf / 非数字一律
             报错拒绝、不等待（「一定要有超时」，禁止无限等待）

后台 subagent 仅主 Agent 独有（subagent 工具运行时校验 + SubAgent 工具
白名单排除）；subagent_opt 则主 Agent 与 SubAgent 均可用，但按调用方给
**两套工具提词**（实现在 ``Func`` 基类：``subagent_description`` /
``tool_description_for`` / ``to_tool_schema_for``）：

- 主 Agent（``MAIN_DESCRIPTION``，即 ``to_tool_schema()`` 的 description）：
  全部 op（read / wait / kill / wait_all / list / release / send_msg /
  wait_msg）——其中 send_msg / wait_msg 仅子代理可用（主 Agent 调用被
  拒绝），主 Agent 通过 wait / wait_all 读取子代理发来的消息；
- SubAgent（``SUBAGENT_DESCRIPTION``，``subagent_description`` 覆盖）：
  仅 list / release / send_msg / wait_msg——子代理没有后台 subagent 任务
  表（``_subagent_tasks`` 仅主 Agent 持有），read / wait / kill / wait_all
  执行时同样明确拒绝。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time

from .base import Func

logger = logging.getLogger(__name__)

#: 主 Agent 版工具提词（``to_tool_schema()`` 的 description）。
MAIN_DESCRIPTION = (
    "按 task_id 操作后台 subagent 任务；op：read（读当前状态/结果，"
    "立即返回）/ wait（等待完成；期间收到其他子代理发来的消息即读取并"
    "随结果返回）/ kill（取消，级联取消其内部子 Agent）/ "
    "wait_all（等待全部，无需 task_id；同样读取并返回收到的子代理"
    "消息）/ list（列出当前所有 agent 的类型与 task_id，无需 task_id，"
    "含主 Agent）/ release（释放文件沙盒锁：参数只有 file；调用方必须"
    "是该锁持有者，主 Agent 也无特权，不能释放其他 Agent 的锁）/ "
    "send_msg（仅子代理 sa-xxx 可用：向指定 id 的 agent 插话，task_id "
    "为目标 agent id、content 为纯文本内容（非 JSON；投递到目标 agent 时"
    "才拼成 JSON（键 from=发送方 id、content=内容）注入该 agent），"
    "等它当前步骤结束后生效；主 Agent 调用会被拒绝）/ "
    "wait_msg（仅子代理 sa-xxx 可用：等收件箱消息，"
    "必须显式传正数 timeout，超时返回 timed_out=true）。"
    "task_id 必须是 sa-xxx，timeout 默认 300 秒（0 不限），wait 超时"
    "返回 timeout=true 且任务继续运行。"
    "list 无需其它参数（op 传 list 即可列出当前所有 agent 的类型"
    "与 task_id）。"
    "例：subagent_opt({\"task_id\": \"sa-abc123\", \"op\": \"wait\", "
    "\"timeout\": 60})；subagent_opt({\"op\": \"release\", "
    "\"file\": \"src/a.py\"})"
)

#: SubAgent 版工具提词（被调方是子代理时的 description）。
#: 子代理没有后台 subagent 任务表（``_subagent_tasks`` 仅主 Agent 持有），
#: 因此只列 list / release / send_msg / wait_msg，并明确 read/wait/kill/
#: wait_all 仅主 Agent 可用——与 ``execute`` 的拒绝提示一致。
SUBAGENT_DESCRIPTION = (
    "子代理版：列出当前所有 agent 的 task_id / 向指定 id 的 agent 插话 / "
    "等收件箱消息 / 释放"
    "自己持有的文件沙盒锁；op：list（列出当前所有 agent 的类型与 task_id，"
    "无需 task_id，含主 Agent）/ send_msg（仅子代理 sa-xxx 可用，向指定 id "
    "的 agent 插话：task_id 为目标 agent id、content 为纯文本内容（非 JSON；"
    "投递到目标 agent 时才拼成 JSON（键 from=发送方 id、content=内容）"
    "注入该 agent），等它当前步骤结束后生效）/ wait_msg（仅子代理 sa-xxx "
    "可用，等待收件箱消息：必须显式传"
    "正数 timeout 秒，不能无限等待；收到返回 messages、超时 timed_out=true）"
    "/ release（释放文件"
    "沙盒锁：参数只有 file；调用方必须是该锁持有者，不能释放其他 Agent 的"
    "锁）。read/wait/kill/wait_all 仅主 Agent 可用（子代理没有后台 subagent "
    "任务表），禁止调用。"
    "例：subagent_opt({\"op\": \"list\"})；subagent_opt({\"op\": \"send_msg\", "
    "\"task_id\": \"main\", \"content\": \"请补充任务信息\"})"
)


class SubagentOptFunc(Func):
    """按 task_id 操作后台 subagent 任务（subagent 直接后台启动）。"""

    name = "subagent_opt"
    _DEFAULT_WAIT_TIMEOUT: int = 300
    #: SubAgent 调用时的工具提词（Func 基类按调用方类型二选一，见
    #: ``Func.to_tool_schema_for``）。
    subagent_description = SUBAGENT_DESCRIPTION

    @classmethod
    def to_tool_schema(cls):
        return {
            "type": "function",
            "function": {
                "name": "subagent_opt",
                "description": MAIN_DESCRIPTION,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": (
                                "任务 ID（sa-xxx；wait_all / list 可省略；release "
                                "不使用；send_msg 时为目标子代理 id）"
                            ),
                        },
                        "op": {
                            "type": "string",
                            "enum": ["read", "wait", "kill", "wait_all", "list",
                                     "release", "send_msg", "wait_msg"],
                            "description": (
                                "要执行的操作（read/wait/kill/wait_all/list/"
                                "release/send_msg/wait_msg）"
                            ),
                        },
                        "timeout": {
                            "type": "number",
                            "description": (
                                "超时秒数（wait/wait_all 默认 300，0 不限；"
                                "wait_msg 必填正数、不可为 0）"
                            ),
                        },
                        "file": {
                            "type": "string",
                            "description": (
                                "op=release 时必填：要释放锁的文件路径。只有该"
                                "路径的锁持有者（如 sa-xx）能释放；目录路径会"
                                "同时释放其子孙锁"
                            ),
                        },
                        "content": {
                            "type": "string",
                            "description": (
                                "op=send_msg 时必填：发给目标 agent 的纯文本消息"
                                "内容（非 JSON；仅子代理可用；投递时才拼成 JSON）"
                            ),
                        },
                    },
                    "required": ["op"],
                },
            },
        }

    @classmethod
    def display_params(cls, arguments: dict, max_len: int = 80) -> str:
        op = arguments.get("op", "")
        if op == "wait_all":
            return "'wait_all'"
        if op == "list":
            # list 无需任务参数
            return "'list'"
        if op == "wait_msg":
            # wait_msg 无需 task_id（等收件箱里任意消息）
            return "'wait_msg'"
        if op == "release":
            # release 的参数只有 file（不展示 / 不使用 task_id）
            return f"'release {arguments.get('file') or ''}'"
        task_id = arguments.get("task_id") or ""  # 防御 None（模型传 null）
        return f"'{op} {task_id}'"

    def __init__(self, task_id: str = "", op: str = "read", timeout=None,
                 file: str = "", content: str = ""):
        super().__init__()
        # task_id 归一化（防御 None/缺失）：模型传 {"task_id": null} 时
        # from_args 把 None 传入（默认值不生效），后续 startswith 崩溃——
        # 统一归一化为空串（wait_all / list 本就无需 task_id）。
        self.task_id = task_id or ""
        self.op = op
        # op=release 的锁路径（release 必填；仅释放调用方自己持有的锁）
        self.file = file or ""
        # op=send_msg 的纯文本消息内容（**不是 JSON**——JSON 由投递到目标 agent
        # 时拼装；模型可能传 null / 非字符串，统一归一化为 str）
        if content is None:
            self.content = ""
        elif isinstance(content, str):
            self.content = content
        else:
            self.content = str(content)
        # timeout 仅对 wait / wait_all / wait_msg 生效：省略/None → 300s；
        # <=0 → 无限等待（仅 wait / wait_all；wait_msg 要求「一定有超时」，
        # 未显式传正数时直接报错拒绝，见 timeout_explicit）。
        # 使用 float 保留小数（如 0.5 秒短超时），避免 int() 截断
        #: 是否显式传入了**有限正数** timeout（op=wait_msg 的「一定有超时」
        #: 判定：未显式传 / <=0 / inf / NaN / 非数字 → False，wait_msg 拒绝）
        self.timeout_explicit = False
        if timeout is None:
            self.timeout = self._DEFAULT_WAIT_TIMEOUT
        else:
            raw: float | None
            try:
                raw = float(timeout)
            except (TypeError, ValueError):
                raw = None
            # NaN 防御：NaN <= 0 恒为 False，会以 NaN 传入 asyncio.wait
            # 导致行为未定义——按缺省超时处理（不算「显式正数」）
            if raw is None or math.isnan(raw):
                self.timeout = self._DEFAULT_WAIT_TIMEOUT
            # inf（+∞）归一化为无限等待（None）：asyncio.wait 对 inf 超时
            # 的 deadline 计算不可预期，显式映射为「无限」语义更安全
            elif raw <= 0 or math.isinf(raw):
                self.timeout = None
            else:
                self.timeout = raw
                self.timeout_explicit = True

    # ── execute ──────────────────────────────────────────

    async def execute(self) -> str:
        """按 task_id 和 op 操作后台 subagent 任务（op=list 无需 task_id），返回结果字符串。"""
        from ..core.subagent import SubAgent  # 延迟导入避免模块加载循环

        agent = self.agent

        # ★ op=release / list / send_msg：主 Agent 与 SubAgent 均可用（不依赖
        #   后台 subagent 任务表），必须在 SubAgent 限制与 `_subagent_tasks`
        #   校验之前处理——子代理也能释放自己持有的文件沙盒锁、列出当前所有
        #   agent、向其他 agent 插话（测试桩 / 无任务上下文同样可用）。
        # op=release：释放文件沙盒锁（用户需求 2026-10），只依赖沙盒管理器。
        if self.op == "release":
            return self._op_release(agent)

        # op=list：列出当前所有 agent（无需 task_id，也不依赖任务表）。
        if self.op == "list":
            return self._op_list(agent)

        # op=send_msg：向指定 id 的 agent 插话（用户消息 JSON：from/content）。
        # ★ 仅子代理（sa-xxx）可用——主 Agent 调用在 _op_send_msg 内被拒绝。
        # 目标定位走活跃 Agent 注册表（list 给出的 main / sa-xxx / agent-N
        # 均可投递）；目标实例尚未创建时回退到任务记录的 pending_messages。
        if self.op == "send_msg":
            return self._op_send_msg(agent)

        # op=wait_msg：等待收件箱收到其他 agent（主 Agent / 其他子代理）经
        # send_msg 发来的消息（**仅子代理可用**；必须显式传正数 timeout）。
        # 必须在 SubAgent 限制分支之前处理（子代理可用本 op，主 Agent 被拒）。
        if self.op == "wait_msg":
            return await self._op_wait_msg(agent)

        # ★ SubAgent 可用 subagent_opt（用户需求：subagent 加入 subagent_opt
        #   工具）：但 read/wait/kill/wait_all 操作的是**主 Agent 独有**的
        #   后台 subagent 任务表 `_subagent_tasks`（后台 subagent 仅主 Agent
        #   可派发，子代理不持有该表）——与子代理版工具提词
        #   （``SUBAGENT_DESCRIPTION``）一致地明确拒绝，不落到下方「需要关联
        #   Agent 上下文」的误导提示。
        if isinstance(agent, SubAgent):
            if self.op in ("read", "wait", "kill", "wait_all"):
                return (f"(错误：op={self.op} 仅主 Agent 可用——子代理没有后台 "
                        f"subagent 任务表；子代理可用 op: "
                        f"list/release/send_msg/wait_msg)")
            return (f"(未知操作: {self.op}。子代理支持: "
                    f"list/release/send_msg/wait_msg)")

        if agent is None or not hasattr(agent, '_subagent_tasks'):
            return "(后台 subagent 操作需要关联 Agent 上下文，当前未关联)"

        # ★ wait_all：批量等待**所有**后台 subagent 任务完成，无需 task_id。
        #   在 task_id 前缀校验之前处理——wait_all 是批量操作，task_id 参数
        #   可选（缺省为空串），不参与单任务校验。
        if self.op == "wait_all":
            return await self._op_wait_all(agent)

        # ★ task_id 前缀校验（P2，review 2026-08-18）：subagent 后台任务 id
        #   恒为 "sa-xxx"，且注册在 subagent 专用表 _subagent_tasks 中——
        #   误传 bash 后台任务（bg-xxx）时直接提示（bash 任务在 bash 专用表
        #   _background_tasks，本工具查不到也不该操作，需用 bash_opt 管理）。
        if not self.task_id.startswith("sa-"):
            return (f"(错误：task_id 必须是 subagent 后台启动返回的 "
                    f"'sa-xxx' 格式 ID，当前: {self.task_id}。"
                    f"bash 后台任务请用 bash_opt 操作)")

        rec = agent._subagent_tasks.get(self.task_id)
        if rec is None:
            return (f"(后台 subagent 任务不存在: {self.task_id}。"
                    f"请先用 subagent 启动后台任务获取 task_id)")

        # ★ 仅对有效 op 标记 managed_by_tool（P2，review 2026-08-18）：
        #   未知 op（如 "pause"）不修改任务管理状态——否则任务被标记为
        #   "已由工具管理"但模型不知道如何继续，_process_subagent_tasks
        #   不再自动等待/插入结果，任务进入「失联」状态。
        if self.op in ("read", "wait", "kill"):
            rec["managed_by_tool"] = True

        if self.op == "read":
            return await self._op_read(rec)
        if self.op == "wait":
            return await self._op_wait(agent, rec)
        if self.op == "kill":
            return await self._op_kill(agent, rec)
        return (f"(未知操作: {self.op}。支持: read/wait/kill/wait_all/list/"
                f"release/send_msg/wait_msg)")

    # ── op=release ───────────────────────────────────────

    def _op_release(self, agent) -> str:
        """释放**调用方自己持有**的文件沙盒锁（参数只有 ``file``）。

        规则（用户需求 2026-10）：
          - 锁所有者按 Agent 标识记录（SubAgent 为其 ``sa-xx`` task_id）；
          - 调用方必须就是该 ``file`` 的锁持有者，否则拒绝——**主 Agent
            也没有特权**，不能释放其他 Agent 的锁；
          - 只接受 ``file`` 参数，不支持按 ``task_id`` 或「释放全部锁」操作。
        """
        from ..core.sandbox_manager import (
            get_sandbox_manager, resolve_agent_id,
        )

        if agent is None:
            return "(释放文件沙盒锁需要关联 Agent 上下文，当前未关联)"

        sandbox = get_sandbox_manager()
        if sandbox is None:
            return "(文件沙盒未初始化，无可释放的锁)"

        file_path = str(self.file or "").strip()
        if not file_path:
            return ("(错误：release 只接受 file 参数（要释放锁的文件路径），"
                    "且调用方必须是该锁的持有者)")

        caller_id = resolve_agent_id(agent)
        owner = sandbox.get_lock_owner(file_path)
        if owner != caller_id:
            if not owner:
                return f"(agent {caller_id} 未持有 {file_path} 的锁，不能释放)"
            return (
                f"(无法释放: 调用方 agent {caller_id} 未持有 {file_path} 的锁"
                f"（当前持有人: {owner}）；mainagent 也没有特权)"
            )

        count = sandbox.release_locks(caller_id, file_path)
        if count:
            return f"(已释放 {count} 个锁: agent {caller_id} @ {file_path})"
        # 持有者命中的是祖先目录锁（file 本身没有精确锁）：不擅自释放目录锁
        return (
            f"(agent {caller_id} 未持有 {file_path} 的精确锁"
            f"（若该路径由目录锁覆盖，请传目录路径释放）)"
        )

    # ── op=list ──────────────────────────────────────────

    def _op_list(self, agent) -> str:
        """列出当前所有 agent 的 agent 类型与 task_id（含主 Agent）。

        ``task_id`` 是**可直接喂回本工具的句柄**（SubAgent 恒为 ``sa-xxx``，
        主 Agent 为 ``main``），来自 Agent 自有标识 ``agent_id``，而不是内核
        ``ctx.agents`` 注册表的记录 id（``execute-N`` / ``main-N``）——
        后者既不能用于 read/wait/kill，又会与 ``_subagent_tasks`` 的
        ``sa-xxx`` 键对不上而把同一子代理列成两条。

        两个数据来源按 task_id 去重合并：

        1. 进程内活跃 Agent 注册表 + 最近完成快照
           （``base_agent.list_active_agents``：``_active_agents`` 的运行中
           实例 **加上** ``_finished_agents`` 里有界历史）——主 Agent + 全部
           SubAgent（后台 ``sa-xxx`` 与并行前台 ``agent-N``）。已完成的
           SubAgent 在 ``run`` 收尾时登记快照，实例被 GC 后**仍会列出**
           （status 为 completed / failed / cancelled）；
        2. 调用方的 subagent 后台任务表（``_subagent_tasks``，**仅主 Agent
           持有**；SubAgent 调用时无此项）中的记录（**含已完成**
           ``done=True`` 的记录）——覆盖「subagent 工具已返回 task_id、对应
           SubAgent 实例尚未创建」的极短窗口（以及测试桩等无实例场景），保证
           刚派发的任务能立刻列出；已完成记录的 status 取记录自身的
           completed / cancelled / failed。

        调用方主 Agent 自身也做兜底补入（注册表异常时仍能看到 main）。

        Returns:
            JSON：``{"count": N, "agents": [{task_id, agent_type,
            description, status}, ...]}``。主 Agent 条目在最前，其次为运行中
            的 Agent，最后为已完成 Agent（各自按 task_id 升序）。
        """
        from ..core.base_agent import list_active_agents
        from ..core.sandbox_manager import resolve_agent_id

        entries = list_active_agents()
        seen = {str(item.get("task_id") or "") for item in entries}

        if agent is not None:
            caller_id = resolve_agent_id(agent)
            if caller_id not in seen:
                entries.append({
                    "task_id": caller_id,
                    "agent_type": str(getattr(agent, "agent_type", "") or "main"),
                    "description": str(getattr(agent, "description", "") or ""),
                    "status": "running",
                })
                seen.add(caller_id)

        table = getattr(agent, "_subagent_tasks", None) or {}
        for task_id, rec in list(table.items()):
            if not isinstance(rec, dict):
                continue
            tid = str(task_id)
            if tid in seen:
                continue
            # ★ 已完成记录同样列出（用户需求 2026-11-04）：done=True 的记录
            #   （结果尚未被对话轮次消费 / 由工具管理）若直接跳过，模型就
            #   看不到「刚跑完但还没取结果」的任务；status 取记录自身的
            #   completed / cancelled / failed。
            done = bool(rec.get("done"))
            entries.append({
                "task_id": tid,
                "agent_type": str(rec.get("agent_type") or ""),
                "description": str(rec.get("description") or ""),
                "status": str(rec.get("status") or ("completed" if done else "running")),
            })
            seen.add(tid)

        entries.sort(
            key=lambda item: (
                item["agent_type"] != "main",
                item["status"] != "running",
                item["task_id"],
            ),
        )
        return json.dumps(
            {"count": len(entries), "agents": entries}, ensure_ascii=False,
        )

    # ── op=send_msg ──────────────────────────────────────

    def _op_send_msg(self, agent) -> str:
        """向指定 id 的 agent 插话：把纯文本消息投递进其收件箱（投递时拼 JSON）。

        ★ **仅子代理（调用方 agent id 为 sa-xxx）可用**：主 Agent 调 send_msg
        被拒绝——主 Agent 不主动向其他 agent 插话，而是在 wait / wait_all
        等待期间读取并返回子代理发来的消息（本工具 wait / wait_all 的
        ``messages`` 字段）。

        ★ **``content`` 参数是纯文本消息内容（不是 JSON）**：调用方只传要说的
        话；``{"from": "<发送方 agent id>", "content": "<内容>"}`` 的 JSON 由
        投递路径在**发送到目标 agent 时**拼装（目标收件箱入队 / pending 转入
        收件箱时），调用方不要自行包 JSON（否则目标收到双层 JSON）。

        消息进入目标 agent 的收件箱（``BaseAgent.deliver_user_message``），
        由目标 agent 在模型调用步骤边界（SubAgent 主循环每轮开始 / Pipeline
        每步前）取出并追加为 user 消息——不打断进行中的模型调用或工具执行
        （与 Ctrl+Enter 插话同一时机语义）。

        - ``task_id``：目标 agent 标识（``op=list`` 的 task_id 同一口径：
          ``main`` / 后台 ``sa-xxx`` / 并行前台 ``agent-N``）；
        - ``content``：消息内容（必填，非空；纯文本）。

        目标尚未创建实例（任务已登记、SubAgent 未 spawn——同批工具调用并发
        时的窗口）时，``{"from", "content"}`` 原始数据暂存到
        ``_subagent_tasks`` 记录的 ``pending_messages``，由 ``SubAgent.__init__``
        （``_adopt_pending_inbox``）转入其收件箱时再拼 JSON；目标已结束 /
        不存在则返回错误提示（不静默丢弃）。
        """
        from ..core.base_agent import find_active_agent
        from ..core.sandbox_manager import resolve_agent_id

        # ★ send_msg 仅子代理（sa-xxx）可用：主 Agent 不能调用（主 Agent 通过
        #   wait / wait_all 读取子代理发来的消息）。
        caller_id = resolve_agent_id(agent)
        if not caller_id.startswith("sa-"):
            return ("(错误：send_msg 仅子代理（sa-xxx）可用——主 Agent 不能调用 "
                    "send_msg，请在 wait / wait_all 等待期间读取子代理发来的消息)")

        target_id = str(self.task_id or "").strip()
        if not target_id:
            return ("(错误：send_msg 需要 task_id（目标 agent 的 id，"
                    "可用 op=list 查看当前所有 agent 的 task_id）)")
        content = self.content
        if not content.strip():
            return "(错误：send_msg 需要 content（要插话给目标 agent 的消息内容）)"

        # ① 运行中的活跃 agent 实例（主 Agent / 后台 sa-xxx / 并行 agent-N）
        target = find_active_agent(target_id)
        if target is not None:
            payload = target.deliver_user_message(caller_id, content)
            return json.dumps({
                "ok": True,
                "to": target_id,
                "from": payload["from"],
                "content": payload["content"],
            }, ensure_ascii=False)

        # ② SubAgent 实例尚未创建但任务已登记：暂存到任务记录，由 SubAgent
        #    构造时转入其收件箱（避免「已返回 task_id、尚未 spawn」窗口丢消息）
        table = getattr(agent, "_subagent_tasks", None) if agent is not None else None
        rec = table.get(target_id) if isinstance(table, dict) else None
        if isinstance(rec, dict):
            if rec.get("done"):
                status = rec.get("status") or "completed"
                return f"(无法插话: agent {target_id} 已结束（{status}）)"
            # ★ 暂存原始 {"from", "content"}（不拼 JSON）：目标 SubAgent 实例
            #   创建（真正投递到目标收件箱）时由 _adopt_pending_inbox 拼 JSON。
            outbound = {"from": caller_id, "content": content}
            pending = rec.setdefault("pending_messages", [])
            if isinstance(pending, list):
                pending.append(outbound)
            return json.dumps({
                "ok": True,
                "to": target_id,
                "from": caller_id,
                "content": content,
                "queued": True,
            }, ensure_ascii=False)

        return (f"(未找到运行中的 agent: {target_id}。"
                f"可用 subagent_opt(op=\"list\") 查看当前 agent 的 task_id)")

    # ── op=wait_msg ──────────────────────────────────────

    async def _op_wait_msg(self, agent) -> str:
        """等待收件箱收到其他 agent 经 send_msg 发来的消息（仅子代理可用）。

        子代理用它等待主 Agent / 其他子代理发来的消息（``op=send_msg`` 投递）：
        - 收件箱已有消息 → 立即读取（取出并清空）并返回；
        - 无消息 → 等待至收到消息或超时（``timeout`` 必填正数，绝不无限等待）。

        返回 JSON：
          - 收到消息：``{"timed_out": false, "count": N, "messages": [{from, content}, ...]}``
          - 超时：``{"timed_out": true, "count": 0, "messages": []}``

        ★ 仅子代理（``sa-xxx``）可用：主 Agent 调 wait_msg 被拒绝（主 Agent
        通过 wait / wait_all 读取子代理发来的消息）。
        ★ 超时「一定要有」：未显式传正数 timeout（省略 / <=0 / inf / NaN /
        非数字）→ 报错拒绝，不进入等待。
        ★ 等待事件由 ``BaseAgent._get_inbox_event()`` 驱动（deliver 入队 set、
        drain 清空 clear），不轮询。
        ★ 与子代理主循环的「收件箱自动注入」（``_inject_inbox_messages``）同源：
        消息在本 op 读取前若已到模型调用步骤边界，会被自动注入为 user 消息；
        本 op 只读取此刻收件箱中**尚未注入**的消息。
        """
        from ..core.sandbox_manager import resolve_agent_id

        if agent is None:
            return "(等待消息需要关联 Agent 上下文，当前未关联)"

        caller_id = resolve_agent_id(agent)
        if not caller_id.startswith("sa-"):
            return ("(错误：wait_msg 仅子代理（sa-xxx）可用——主 Agent 不能调用 "
                    "wait_msg（主 Agent 用 wait / wait_all 读取子代理发来的消息）)")

        if not self.timeout_explicit or self.timeout is None:
            return ("(错误：wait_msg 必须显式提供正数 timeout（秒）——"
                    "禁止无限等待，请传如 timeout=60)")

        get_event = getattr(agent, "_get_inbox_event", None)
        has_inbox = getattr(agent, "has_inbox_messages", None)
        drain_inbox = getattr(agent, "drain_inbox_messages", None)
        if not (callable(get_event) and callable(has_inbox) and callable(drain_inbox)):
            return "(当前 agent 不支持收件箱等待（缺少收件箱接口）)"

        deadline = time.monotonic() + self.timeout
        while True:
            if self._has_inbox(agent):
                messages = self._drain_inbox(agent)
                return json.dumps({
                    "timed_out": False,
                    "count": len(messages),
                    "messages": messages,
                }, ensure_ascii=False)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # 超时前最后再查一次收件箱：避免「消息刚到、尚未检查」的窗口
                if self._has_inbox(agent):
                    continue
                return json.dumps({
                    "timed_out": True,
                    "count": 0,
                    "messages": [],
                }, ensure_ascii=False)
            waiter = asyncio.ensure_future(get_event().wait())
            try:
                await asyncio.wait({waiter}, timeout=remaining)
            finally:
                # 收件箱唤醒等待者只是观察者：每轮结束取消，避免残留挂起
                if not waiter.done():
                    waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)

    # ── op=read ──────────────────────────────────────────

    async def _op_read(self, rec: dict) -> str:
        """读取后台 subagent 任务当前状态与已产生的结果，立即返回。

        返回 JSON（task_id/description/agent_type/status/output）：
          - status: 任务当前状态（running / completed）
          - output: 已产生的结果（任务未完成时为空；subagent 无中间输出流，
            最终结果由 wait 完整获取）
        """
        done = bool(rec.get("done"))
        status = rec.get("status") or ("completed" if done else "running")
        payload = {
            "task_id": self.task_id,
            "description": rec.get("description", ""),
            "agent_type": rec.get("agent_type", ""),
            "status": status,
            "output": rec.get("result", ""),
        }
        return json.dumps(payload, ensure_ascii=False)

    # ── 收件箱辅助（wait / wait_all 读取其他子代理发来的消息） ──

    @staticmethod
    def _has_inbox(agent) -> bool:
        """调用方收件箱是否有待读取的消息（无收件箱能力返回 False）。"""
        check = getattr(agent, "has_inbox_messages", None)
        if not callable(check):
            return False
        try:
            return bool(check())
        except Exception:
            logger.debug("检查调用方收件箱失败", exc_info=True)
            return False

    @staticmethod
    def _drain_inbox(agent) -> list[dict]:
        """读取（取出并清空）调用方收件箱，返回结构化消息列表。

        收件箱里的消息是 send_msg 投递的 JSON 字符串
        ``{"from": "<发送方 id>", "content": "<内容>"}``，解析为字典列表返回；
        非 JSON 内容退化为 ``{"content": 原文}``。
        """
        drain = getattr(agent, "drain_inbox_messages", None)
        if not callable(drain):
            return []
        try:
            raw_items = drain() or []
        except Exception:
            logger.debug("读取调用方收件箱失败", exc_info=True)
            return []
        messages: list[dict] = []
        for raw in raw_items:
            data = raw
            if isinstance(raw, str):
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    data = None
            if isinstance(data, dict):
                messages.append(data)
            else:
                messages.append({"content": str(raw)})
        return messages

    async def _wait_tasks_or_inbox(self, agent, tasks: list, timeout) -> str:
        """等待后台任务完成 / 调用方收件箱收到消息 / 超时。

        等待期间若调用方收件箱收到其他子代理发来的消息（``send_msg`` 投递的
        收件箱消息），立即返回 ``"inbox"``——由调用方读取并随结果返回消息
        （后台任务不被取消，继续运行）。收件箱的感知由
        ``BaseAgent._get_inbox_event()`` 事件驱动，不轮询。

        Returns:
            ``"inbox"``（收到消息）/ ``"done"``（tasks 全部完成）/
            ``"timeout"``（超时，任务仍在运行）。
        """
        pending = [task for task in tasks if task is not None]
        deadline = None if not timeout else time.monotonic() + timeout
        while True:
            # 收件箱优先：有消息立即返回（由调用方 drain 后随结果返回）
            if self._has_inbox(agent):
                return "inbox"
            pending = [task for task in pending if not task.done()]
            if not pending:
                return "done"
            waiters: list = list(pending)
            inbox_waiter = None
            get_event = getattr(agent, "_get_inbox_event", None)
            if callable(get_event):
                try:
                    inbox_waiter = asyncio.ensure_future(get_event().wait())
                    waiters.append(inbox_waiter)
                except Exception:
                    inbox_waiter = None
            try:
                if deadline is None:
                    await asyncio.wait(
                        waiters, return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return "timeout"
                    await asyncio.wait(
                        waiters, timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
            finally:
                # 收件箱唤醒等待者只是观察者：每轮结束取消，避免残留挂起
                if inbox_waiter is not None:
                    if not inbox_waiter.done():
                        inbox_waiter.cancel()
                    await asyncio.gather(inbox_waiter, return_exceptions=True)

    # ── op=wait ──────────────────────────────────────────

    async def _op_wait(self, agent, rec: dict) -> str:
        """等待任务完成并返回结果（JSON：task_id/description/status/output）。

        完成（或已完成后）把任务记录从 subagent 表移除——大模型已通过本工具
        拿到结果，避免 _process_subagent_tasks 再以用户消息重复插入。

        ★ 等待期间调用方收件箱收到其他子代理发来的消息（send_msg）时立即
        返回：读取并清空收件箱，结果 JSON 附加 ``messages`` 字段；任务未完成
        时保留任务记录（任务继续运行，可再次 op=wait）。

        ★ 使用 asyncio.wait 而非 wait_for：wait_for 超时会 cancel 后台任务
        本身（任务被误杀），wait 只观察不干预，超时后任务继续运行。
        """
        task = rec.get("task")
        messages: list[dict] = []
        if not rec.get("done") and task is not None:
            try:
                reason = await self._wait_tasks_or_inbox(
                    agent, [task], self.timeout,
                )
            except asyncio.CancelledError:
                return f"(等待后台 subagent {self.task_id} 被取消)"
            except Exception as e:
                # 等待异常（非超时）：返回错误提示并**保留任务记录**——
                # 否则任务仍在后台运行但记录被移除，结果永久丢失
                # （_process_subagent_tasks 也无法再收集）。
                logger.debug("后台 subagent wait 异常: %s", e)
                return (f"(等待后台 subagent {self.task_id} 出错: {e}。"
                        f"任务记录保留，可再次 wait 或 op=kill 取消)")
            if reason == "timeout":
                return (f"(等待后台 subagent {self.task_id} 超时（{self.timeout} 秒），"
                        f"任务仍在运行。任务已标记为工具管理，"
                        f"若不再 wait/kill 其结果不会自动插入对话，"
                        f"可再次 wait 或 op=kill 取消)")
            if reason == "inbox":
                messages = self._drain_inbox(agent)

        # 读取最新结果（等待期间任务完成后由 _run_background_subagent 写入 rec）
        done = bool(rec.get("done")) or (task is not None and task.done())
        result = rec.get("result", "")
        # status 与 done 标志保持一致：未完成恒为 running（收到消息提前返回时）
        status = (rec.get("status") or "completed") if done else "running"
        payload = {
            "task_id": self.task_id,
            "description": rec.get("description", ""),
            "agent_type": rec.get("agent_type", ""),
            "status": status,
            "output": result,
        }
        if messages:
            payload["messages"] = messages
        # 仅任务已完成时移除记录（避免 _process_subagent_tasks 重复插入用户
        # 消息）；因收到消息提前返回时任务仍在运行，保留记录可再次 wait。
        if done:
            if hasattr(agent, "_remove_subagent_task"):
                agent._remove_subagent_task(self.task_id)
            else:
                agent._subagent_tasks.pop(self.task_id, None)
        return json.dumps(payload, ensure_ascii=False)

    # ── op=kill ──────────────────────────────────────────

    async def _op_kill(self, agent, rec: dict) -> str:
        """取消后台 subagent 任务并从 tasklist 移除。

        取消后台 asyncio 任务：_run_background_subagent 的 CancelledError
        分支会把结果写为「已被取消」（_complete_subagent_task），随后
        记录被移除（后台任务已终止，无需再被对话轮次处理）。

        ★ 任务已完成（done）时不取消任何东西：直接消费结果并移除记录，
          返回结果提示（避免模型误以为结果丢失）。
        ★ 取消超时（2s 内任务未结束，卡在不可取消点）时保留记录并提示，
          避免任务成为孤儿（cancelled 结果丢失且无告警）。
        """
        task = rec.get("task")
        already_done = bool(rec.get("done")) or (task is not None and task.done())

        if already_done:
            # 已完成任务：kill 退化为「消费结果」——返回结果摘要并移除记录
            result = rec.get("result", "")
            status = rec.get("status", "completed")
            preview = result[:200] + ("..." if len(result) > 200 else "")
            if hasattr(agent, "_remove_subagent_task"):
                agent._remove_subagent_task(self.task_id)
            else:
                agent._subagent_tasks.pop(self.task_id, None)
            return (f"(后台 subagent 任务 {self.task_id} 已完成（{status}），"
                    f"记录已移除。结果：{preview})")

        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait({task}, timeout=2.0)
            except Exception:
                logger.debug("忽略异常（best-effort 路径）", exc_info=True)  # 任务取消过程异常忽略
            if not task.done():
                # 取消未完成（任务卡在不可取消点，如子进程 process.wait()）：
                # 保留记录返回提示，避免孤儿任务 + 结果永久丢失
                return (f"(取消后台 subagent 任务 {self.task_id} 未完成"
                        f"（任务卡在不可取消点），记录保留，可稍后再次 op=kill)")

        # 移除任务记录并更新 TUI 计数
        if hasattr(agent, "_remove_subagent_task"):
            agent._remove_subagent_task(self.task_id)
        else:
            agent._subagent_tasks.pop(self.task_id, None)
        return f"(已取消后台 subagent 任务 {self.task_id})"

    # ── op=wait_all ───────────────────────────────────────

    async def _op_wait_all(self, agent) -> str:
        """等待**所有**后台 subagent 任务完成，返回每个任务结果的 JSON 数组。

        返回 JSON：{"count": N, "completed": N, "running": N, "timed_out": bool,
        "tasks": [{task_id, description, agent_type, status, output}, ...]}——
        tasks 中每个元素是一个 subagent 的结果对象（与 op=wait 返回结构一致）。

        - 全部完成：所有任务结果返回，任务记录从表移除（避免 _process_subagent_tasks
          以用户消息重复插入）；
        - 超时（timeout 秒，默认 300 / 0 无限）：已完成任务消费移除，未完成任务
          保留在表并标记 managed_by_tool（可再次 wait_all / wait / kill 管理）。
        - 空表：返回 count=0 的空结果 JSON。
        - ★ 等待期间调用方收件箱收到其他子代理发来的消息（send_msg）时立即
          返回：读取并清空收件箱，结果 JSON 附加 ``messages`` 字段（未完成任务
          保留在表、继续运行；timed_out=false）。

        ★ 等待使用 asyncio.wait 而非 wait_for：wait_for 超时会 cancel 后台任务
        本身（任务被误杀），wait 只观察不干预，超时后任务继续运行（与 op=wait
        单任务超时语义一致）。
        """
        # 快照遍历：等待期间 _complete_subagent_task 仅更新 rec 字段，不改表结构；
        # 快照可防未来加入并发修改时遍历中 dict 变更（与 _process_subagent_tasks
        # 的快照遍历同思路）。
        records = list(agent._subagent_tasks.items())
        if not records:
            payload = {
                "count": 0, "completed": 0, "running": 0, "timed_out": False,
                "tasks": [],
            }
            # 空表时若收件箱已有子代理消息，同样读取并随结果返回
            messages = self._drain_inbox(agent) if self._has_inbox(agent) else []
            if messages:
                payload["messages"] = messages
            return json.dumps(payload, ensure_ascii=False)

        # 标记所有任务为工具管理（wait_all 语义与单个 wait 一致：结果由本工具
        # 主动获取，_process_subagent_tasks 不再自动等待/插入其结果）。
        for _tid, rec in records:
            rec["managed_by_tool"] = True

        # 等待所有运行中任务完成 / 收件箱收到其他子代理的消息（asyncio.wait
        # 只观察不干预，超时任务继续运行）
        pending_tasks = [
            rec.get("task") for _tid, rec in records
            if not rec.get("done")
            and rec.get("task") is not None
            and not rec["task"].done()
        ]
        timed_out = False
        messages: list[dict] = []
        if pending_tasks:
            reason = await self._wait_tasks_or_inbox(
                agent, pending_tasks, self.timeout,
            )
            if reason == "timeout":
                timed_out = True
            elif reason == "inbox":
                messages = self._drain_inbox(agent)

        # 汇总每个任务的最新结果（等待期间完成回调可能已更新 rec）
        tasks_payload: list[dict] = []
        completed_ids: list[str] = []
        for task_id, _rec in records:
            current = agent._subagent_tasks.get(task_id, _rec)
            done = bool(current.get("done"))
            # status 与 done 标志保持一致：done=False 时恒为 running
            # （防止 rec 内 status 与 done 异常不一致导致计数矛盾）
            if done:
                status = current.get("status") or "completed"
            else:
                status = "running"
            tasks_payload.append({
                "task_id": task_id,
                "description": current.get("description", ""),
                "agent_type": current.get("agent_type", ""),
                "status": status,
                "output": current.get("result", ""),
            })
            if done:
                completed_ids.append(task_id)

        # 已完成任务记录移除（结果已由本工具获取）；因收到消息提前返回时
        # 未完成任务保留在表，可再次 wait_all / wait 继续管理。
        for task_id in completed_ids:
            if hasattr(agent, "_remove_subagent_task"):
                agent._remove_subagent_task(task_id)
            else:
                agent._subagent_tasks.pop(task_id, None)

        payload = {
            "count": len(tasks_payload),
            "completed": len(completed_ids),
            "running": len(tasks_payload) - len(completed_ids),
            "timed_out": timed_out,
            "tasks": tasks_payload,
        }
        if messages:
            payload["messages"] = messages
        return json.dumps(payload, ensure_ascii=False)
