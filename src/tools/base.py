from __future__ import annotations

import abc
import copy
import functools
import inspect
import logging
import os
from typing import Any, Optional

from src._compat import dataclass

# ── inspect.signature 缓存 ─────────────────────────────────
# from_args() 每次调用 inspect.signature(cls.__init__) 约 0.1-0.3ms，
# 对频繁调用的工具而言是可避免的开销。使用 lru_cache 消除重复计算，
# 线程安全（GIL 下 dict 操作虽原子，但 lru_cache 语义更清晰）。

@functools.lru_cache(maxsize=256)
def _get_init_sig(cls: type) -> inspect.Signature:
    """获取类的 __init__ 签名，结果有界缓存（工具类数量远小于 256）。"""
    return inspect.signature(cls.__init__)


def from_args_by_signature(cls: type, args: dict):
    """按 ``cls.__init__`` 签名从参数字典构造实例。

    供 ``Func.from_args`` 与需要做参数名映射的子类（如 ``FileToolBase``
    把模型侧 ``file_path`` 映射到内部构造参数 ``path``）共同复用，避免
    重复实现缺参校验与多余参数日志。
    """
    sig = _get_init_sig(cls)
    _params = list(sig.parameters.values())
    # 跳过 self
    _init_params = [p for p in _params if p.name != 'self']
    # 检查必需参数是否缺失（无默认值且不在 args 中）
    _missing = [
        p.name for p in _init_params
        if p.default is inspect.Parameter.empty and p.name not in args
    ]
    if _missing:
        names = ', '.join(_missing)
        raise ValueError(
            f"工具 '{cls.name}' 缺少必需参数: {names}。"
            f"调用时必须提供所有必需参数。"
        )
    # 多余参数（非 __init__ 参数名）：记录 debug 日志，不阻塞执行——
    # 模型传错参数名时下游 execute 会给出错误，debug 日志便于排查
    _extra = set(args) - {p.name for p in _init_params}
    if _extra:
        logging.getLogger(__name__).debug(
            "工具 '%s' 收到多余参数: %s（已忽略）",
            cls.name, sorted(_extra),
        )
    kwargs = {p.name: args[p.name] for p in _init_params if p.name in args}
    return cls(**kwargs)


async def print_to_terminal(text: str, tool_id: str = "") -> None:
    """所有工具输出的唯一终端写入路径。

    通过 EventBus 发布 ToolOutputChunkEvent，由 ChatUIConsumer
    render 线程统一排队渲染，不与底部栏刷新竞态。

    实现委托给 ``Func._publish_tool_text``（二者解析逻辑完全一致：
    tool_id 为空时从 contextvar 解析归属，仍为空回退 "assistant"）。

    Args:
        text: 输出文本。
        tool_id: 可选工具调用 ID。为空时从 contextvar（当前工具上下文）
            解析归属；仍为空回退 "assistant"（兼容旧行为）。
    """
    Func._publish_tool_text(text, tool_id)


# 基类
class Func(abc.ABC):
    name: str | None = None  # 工具名称（类属性，子类覆盖）
    #: 工具输出是否为 markdown（类属性，子类覆盖）。为 True 时 TUI 将
    #: ``display()`` 发布的结果经流式 markdown 渲染管线渲染为工具卡正文
    #: （工具经 ``_publish_tool_markdown`` 发布；历史回放亦按此渲染）。
    markdown_output: bool = False
    #: SubAgent 调用时的工具提词（模型可见 ``function.description`` 的覆盖）。
    #: None 表示主 Agent 与 SubAgent 共用 ``to_tool_schema()`` 中的 description；
    #: 需要按「调用方是不是 SubAgent」给两套不同提词的工具覆盖本属性（如
    #: subagent_opt：主 Agent 可管理后台 subagent 任务，SubAgent 只有
    #: list / release / send_msg），由 :meth:`tool_description_for` /
    #: :meth:`to_tool_schema_for` 统一选取。
    subagent_description: Optional[str] = None

    def __init__(self):
        self.agent = None  # 调用工具的Agent实例
        #: 调用方 Agent 类型：子代理类型（map/review/plan/execute）或主 Agent
        #: 标识 ``"main"``（``BaseAgent.agent_type``）；None 表示未知（旧调用
        #: 约定，按主 Agent 处理）。工具白名单校验见 :meth:`can_use`。
        self.agent_type: str | None = None
        self.execution_time: float = 0.0
        self.execution_count: int = 0
        self.execution_success: int = 0
        self.execution_failed: int = 0
        # 多模态结构化结果（OpenAI 兼容 content blocks，如 image_url）。
        # 工具在 execute() 中设置后，执行链路自动将返回包装为 ToolResult，
        # tool 消息 content 变为 blocks list（多模态模型可见图片）。
        self.result_blocks: list[dict] | None = None

    def set_agent(self, agent):
        self.agent = agent

    @classmethod
    def can_use(cls, tool_name: str, agent_type: str = "execute", path: str | None = None) -> "tuple[bool, str | None]":
        """检查指定类型的 agent 能否使用某工具。

        Args:
            tool_name: 工具名称
            agent_type: Agent 类型（map/review/plan/execute），默认 execute。
                ``None`` / 空 / ``"main"`` 表示主 Agent（无子代理类型）——排除表
                不适用，直接放行排除项校验（主 Agent 工具集含
                user_select/web_search/subagent/subagent_opt）。
            path: 目标文件路径（可选），用于 plan agent 写入文件时的路径白名单校验

        Returns:
            (is_allowed: bool, error_message: str | None)
            - True + None：可以使用
            - False + 错误信息：不可使用，附带原因
        """
        # 工具可用性策略：内核策略插件优先（「一切皆插件」），缺失时回退静态真源。
        # 经 kernel.runtime（零业务依赖）解析，避免 tools → core.adapters 循环。
        try:
            from ..kernel.runtime import active_service

            policy = active_service("policy")
        except Exception:
            policy = None
        if policy is not None:
            return policy.check(tool_name, agent_type, path)

        from .tool_policy import get_excluded_tools
        excluded = get_excluded_tools(agent_type)
        if tool_name in excluded:
            return (False, f"工具 '{tool_name}' 不可用于 '{agent_type}' 类型 agent，"
                    f"该 agent 类型的工具白名单已排除此工具")
        # 路径白名单校验：plan agent 使用 write / edit / mkdir 时限制写入目录
        # （与 file_base._validate_path_and_size / mkdir.execute 共用
        #  get_plan_allowed_dir + is_path_within_dir，realpath 解析符号链接防绕过）。
        # 白名单标识来自 Agent 类型注册表（类型是清单中的独立插件条目）。
        from ..core.agent_types import path_whitelist as _path_whitelist
        if path is not None and _path_whitelist(agent_type) == "plan" and tool_name in ('write', 'edit', 'mkdir'):
            from .file_ops import get_plan_allowed_dir, is_path_within_dir
            allowed_dir = get_plan_allowed_dir()
            agent_label = "plan agent"
            if not is_path_within_dir(path, allowed_dir):
                return (False, f"{agent_label} 只能在 {allowed_dir} 目录下写入文件。"
                        f"当前路径: {path}（解析后: {os.path.realpath(os.path.expanduser(path))}），"
                        f"不在允许的目录: {allowed_dir}")
        return (True, None)

    @classmethod
    def get_metadata(cls) -> Optional["ToolMetadata"]:
        """获取此工具的元数据（ToolMetadata），未设置时返回 None"""
        return get_tool_metadata(cls)

    @classmethod
    @abc.abstractmethod
    def to_tool_schema(cls):
        """返回 OpenAI function schema。"""
        ...

    @classmethod
    def tool_description_for(cls, agent_type: Optional[str] = None) -> Optional[str]:
        """返回指定调用方类型下的工具提词覆盖（None = 沿用 ``to_tool_schema``）。

        「调用方是不是 SubAgent」由 ``agent_type`` 判定（单一真源
        ``src.core.agent_types.is_main_agent_type``）：``None`` / 空串 /
        ``"main"`` 是主 Agent → 返回 None（用 ``to_tool_schema()`` 的
        description，即主 Agent 提词）；其余（map / review / plan / execute
        等 SubAgent 类型）→ 返回 ``subagent_description``（未覆盖时为 None，
        同样沿用 ``to_tool_schema()`` 的 description）。
        """
        # 延迟导入：模块加载期导入 core 会触发 core/__init__ → 与 tools 形成
        # 循环（同 can_use 的延迟导入理由）。
        from ..core.agent_types import is_main_agent_type

        if is_main_agent_type(agent_type):
            return None
        return cls.subagent_description

    @classmethod
    def to_tool_schema_for(cls, agent_type: Optional[str] = None) -> dict:
        """返回按调用方类型定制的 tool schema（主 Agent / SubAgent 两套提词）。

        主 Agent（None / 空串 / ``"main"``）或未声明 ``subagent_description``
        的工具直接返回 ``to_tool_schema()``；SubAgent 调用且子类声明了
        ``subagent_description`` 时返回**深拷贝**并把 ``function.description``
        替换为 SubAgent 提词——不改动 ``to_tool_schema()`` 的返回对象与注册表
        缓存（schema 跨 Agent 共享，SubAgent 不能就地改写）。
        """
        schema = cls.to_tool_schema()
        description = cls.tool_description_for(agent_type)
        if description is None:
            return schema
        customized = copy.deepcopy(schema)
        function = customized.get("function")
        if isinstance(function, dict):
            function["description"] = description
        return customized

    @classmethod
    def from_args(cls, args: dict):
        """从 JSON 参数创建实例。默认按 __init__ 参数名从 args 取值，子类可覆盖以做特殊处理。"""
        return from_args_by_signature(cls, args)

    @classmethod
    def display_params(cls, arguments: dict, max_len: int = 80) -> str:
        """返回用于终端显示的关键参数摘要。子类可覆盖以提供更有意义的展示。"""
        return ""

    # ── 公共辅助方法 ──

    @staticmethod
    def _sanitize_display(text: str) -> str:
        """转义 \\r \\n 等不可见字符，适合终端显示"""
        return text.replace('\r', '/r').replace('\n', '/n')

    # ── 通用显示辅助 ──

    @staticmethod
    def _publish_tool_text(text: str, tool_id: str = "", chat_hidden: bool = False) -> None:
        """将工具显示文本发布到 EventBus，统一走 ChatUIConsumer cmd 队列渲染。

        Args:
            text: 显示文本。
            tool_id: 可选工具调用 ID。为空时从 contextvar 解析归属；
                仍为空回退 "assistant"（兼容旧行为）。
            chat_hidden: 聊天区工具卡是否隐藏该输出行（默认 False）。
                read 成功读取的整文件内容置 True——聊天卡只显示标题行，
                内容仍保留在工具块数据中（轨迹 Trace 照常可见）。
        """
        from ..core.events.display_types import ToolOutputChunkEvent
        from ..core.events.publish import emit
        from ..core.internal.agent._tool_context import get_current_tool_id
        try:
            resolved = tool_id or get_current_tool_id() or "assistant"
            emit(ToolOutputChunkEvent(
                label=resolved, tool_id=resolved, text=text, source="agent",
                chat_hidden=chat_hidden,
            ))
        except Exception:
            # 事件发布失败 → warning（用户侧工具输出静默丢失需可感知）
            _logger = logging.getLogger(__name__)
            _logger.warning("_publish_tool_text 失败", exc_info=True)

    @staticmethod
    def _publish_tool_markdown(text: str, tool_id: str = "") -> None:
        """将工具 **markdown** 输出发布到 EventBus（工具卡内流式 markdown 渲染）。

        与 ``_publish_tool_text``（纯文本行）并列的输出通道：事件携带
        ``markdown=True``，TUI 侧经 ``ToolMarkdownCmd`` → ``AppModel`` 用
        流式 markdown 渲染管线（``AnsiStreamRenderer``）渲染为工具卡正文
        ——链接/列表/标题/代码块等格式化，而非原样纯文本。

        可多次调用（逐块流式发布，渲染器增量累积）。

        Args:
            text: markdown 文本块。
            tool_id: 可选工具调用 ID。为空时从 contextvar（当前工具上下文）
                解析归属；仍为空回退 "assistant"（无归属，dispatcher 过滤）。
        """
        if not text:
            return
        from ..core.events.display_types import ToolOutputChunkEvent
        from ..core.events.publish import emit
        from ..core.internal.agent._tool_context import get_current_tool_id
        try:
            resolved = tool_id or get_current_tool_id() or "assistant"
            emit(ToolOutputChunkEvent(
                label=resolved, tool_id=resolved, text=text, source="agent",
                markdown=True,
            ))
        except Exception:
            _logger = logging.getLogger(__name__)
            _logger.warning("_publish_tool_markdown 失败", exc_info=True)

    @staticmethod
    def _publish_tool_notice(text: str, tool_id: str = "") -> None:
        """将工具通知（警告/提示）以「▎通知」块发布（所有工具通用）。

        与 ``_publish_tool_text``（工具卡内输出）互补——通知类文本经
        ``ToolNoticeEvent`` → ``NotificationCmd`` 上屏为通知块：
        ``▎通知`` 角色头 + ``  │ + 文本`` 行，与 Ctrl+B 空模式切换通知
        （``+ 主 Agent 已进入空模式``）同款显示。

        Args:
            text: 通知文本（纯文本；空文本跳过。``+ `` 前缀由本方法
                统一添加，调用方无需拼接）。
            tool_id: 可选工具调用 ID。为空时从 contextvar（当前工具上下文）
                解析归属；仍为空回退 "assistant"（无归属，dispatcher 过滤）。
        """
        text = str(text or "").rstrip("\n")
        if not text:
            return
        if not text.startswith("+ "):
            text = f"+ {text}"
        from ..core.events.display_types import ToolNoticeEvent
        from ..core.events.publish import emit
        from ..core.internal.agent._tool_context import get_current_tool_id
        try:
            resolved = tool_id or get_current_tool_id() or "assistant"
            emit(ToolNoticeEvent(
                label=resolved, tool_id=resolved, text=text, source="agent",
            ))
        except Exception:
            _logger = logging.getLogger(__name__)
            _logger.warning("_publish_tool_notice 失败", exc_info=True)

    @staticmethod
    def _print_operation(description: str) -> None:
        """打印操作描述到终端（通用格式）"""
        from ..core.constants import DIM, RESET
        Func._publish_tool_text(f"\n  {DIM}{description}{RESET}")

    @staticmethod
    def _print_result(result: str, success_prefix: str = "+", fail_prefix: str = "x") -> None:
        """根据结果前缀打印成功/失败信息到终端。以 `(` 开头的错误结果视为失败。"""
        from ..core.constants import GREEN, RED, RESET
        if result.startswith("("):
            Func._publish_tool_text(f"  {RED}{fail_prefix} {result}{RESET}")
        else:
            Func._publish_tool_text(f"  {GREEN}{success_prefix} {result}{RESET}")

    # ── 显示模板方法 ──

    async def _display_result_template(
        self, header: str, extra_info: str = "",
        error_prefixes: tuple[str, ...] = ("(",),
    ) -> str:
        """display() 通用模板 — ls/glob/grep 统一使用。

        1. 用 publish_output 输出 header（及可选的 extra_info）
        2. await self.execute()
        3. 检查结果首行是否为错误（匹配 error_prefixes）→ 分色打印
        4. 返回 result
        """
        from ..core.constants import GREEN, YELLOW, DIM, RESET

        lines = [f"\n  {DIM}{header}{RESET}"]
        if extra_info:
            lines.append(f"  {DIM}  {extra_info}{RESET}")
        for line in lines:
            self._publish_tool_text(line)

        result = await self.execute()
        lines_result = result.split("\n", 1)
        first = lines_result[0]

        is_error = any(first.startswith(p) for p in error_prefixes)
        color = YELLOW if is_error else GREEN
        self._publish_tool_text(f"  {color}{first}{RESET}")
        if len(lines_result) > 1 and lines_result[1]:
            self._publish_tool_text(f"  {DIM}{lines_result[1]}{RESET}")
        return result

    # ── 抽象方法 ──

    @abc.abstractmethod
    async def execute(self) -> str:
        """异步执行工具逻辑，返回结果字符串（默认无 UI 副作用，子类覆盖时须在 docstring 中注明）。"""
        ...

    async def display(self) -> str:
        """显示工具执行过程并返回结果。默认直接 await execute()，子类可覆盖以添加 UI 输出。"""
        return await self.execute()

    # ── 执行指标 ──

    @classmethod
    def get_execution_stats(cls) -> dict:
        """获取所有实例的汇总执行统计（类方法，供展示用）"""
        return {
            "name": cls.name,
            "category": getattr(get_tool_metadata(cls), "category", "general"),
            "parallel_safe": getattr(get_tool_metadata(cls), "parallel_safe", False),
        }

    def record_execution(self, success: bool, elapsed: float) -> None:
        """记录一次工具执行的结果"""
        self.execution_time += elapsed
        self.execution_count += 1
        if success:
            self.execution_success += 1
        else:
            self.execution_failed += 1


# ═══════════════════════════════════════════════════════════════
# 工具元数据系统 (P2-2)
# ═══════════════════════════════════════════════════════════════

@dataclass(slots=True)
class ToolMetadata:
    """工具元数据 — 声明工具的运行时属性

    附加到 Func 子类的 _tool_metadata 属性上，
    供 ToolRegistry、Agent 和 UI 层读取以优化调度和显示。

    Attributes:
        parallel_safe: 是否可与其他工具并行执行
        requires_network: 是否需要网络访问
        requires_terminal: 是否需要用户交互终端
        timeout_estimate: 预计最大执行时间（秒），0 表示不确定
        category: 工具分类标签（"io", "code", "search", "interactive", "general"）
        priority: 执行优先级（越小越优先），默认 100
        tool_category: 调度约束分类（"read"/"write"/"bash"/"interactive"/"general"），默认 "general"
        description: 工具描述
    """
    parallel_safe: bool = False
    requires_network: bool = False
    requires_terminal: bool = False
    timeout_estimate: float = 0
    category: str = "general"
    priority: int = 100
    tool_category: str = "general"
    description: str = ""


# ── 元数据注册辅助 ──────────────────────────────────────

_METADATA_ATTR = "_tool_metadata"


def tool_metadata(
    parallel_safe: bool = False,
    requires_network: bool = False,
    requires_terminal: bool = False,
    timeout_estimate: float = 0,
    category: str = "general",
    priority: int = 100,
    tool_category: str = "general",
    description: str = "",
):
    """装饰器：为工具类附加元数据

    使用方式:
        @tool_metadata(parallel_safe=True, requires_network=True, category="io")
        class Read(Func):
            name = "read"
            ...
    """
    def decorator(cls):
        meta = ToolMetadata(
            parallel_safe=parallel_safe,
            requires_network=requires_network,
            requires_terminal=requires_terminal,
            timeout_estimate=timeout_estimate,
            category=category,
            priority=priority,
            tool_category=tool_category,
            description=description,
        )
        setattr(cls, _METADATA_ATTR, meta)
        return cls
    return decorator


#: ToolMetadata 可声明字段（过滤注册表覆盖 dict 的多余键）。
_METADATA_FIELDS = (
    "parallel_safe", "requires_network", "requires_terminal", "timeout_estimate",
    "category", "priority", "tool_category", "description",
)

#: 元数据对象缓存（工具名 → (注册表代际, ToolMetadata|None)）——热路径 O(1)。
_METADATA_CACHE: dict = {}


def _metadata_from_declaration(tool_name: str) -> Optional[ToolMetadata]:
    """按工具名从注册表解析元数据对象（未登记返回 None）。"""
    try:
        from . import metadata_registry as registry
    except Exception:  # pragma: no cover - 导入失败回退类装饰器
        return None
    cache_key = str(tool_name)
    generation = registry.generation()
    cached = _METADATA_CACHE.get(cache_key)
    if cached is not None and cached[0] == generation:
        return cached[1]
    data = registry.metadata_for(cache_key)
    result = None
    if data is not None:
        kwargs = {key: data[key] for key in _METADATA_FIELDS if key in data}
        result = ToolMetadata(**kwargs)
    _METADATA_CACHE[cache_key] = (generation, result)
    return result


def get_tool_metadata(tool_class) -> Optional[ToolMetadata]:
    """获取工具类的元数据：注册表声明优先，未登记回退类装饰器属性。"""
    name = getattr(tool_class, "name", None)
    if name:
        declared = _metadata_from_declaration(str(name))
        if declared is not None:
            return declared
    return getattr(tool_class, _METADATA_ATTR, None)


# ═══════════════════════════════════════════════════════════════
# 工具结构化结果（多模态支持）
# ═══════════════════════════════════════════════════════════════
# 使用标准库 dataclass（非 slots）定义：_compat.dataclass 的 slots 兼容
# 包装在 mypy 下无法识别为 dataclass（无自动生成的 __init__），
# 而 ToolResult 对 slots 无性能诉求，标准 dataclass 可同时满足
# 运行（Python 3.9）与类型检查。

# ToolResult 已下沉核心层端口（core.ports.tools），此处以**惰性导出**兼容：
# 模块级 ``__getattr__``（PEP 562）按需导入，避免 ``from ..core.ports.tools
# import ToolResult`` 在 tools.base 模块加载期触发 ``src.core.__init__``
# （→ agent_builder → internal/agent → tools.base）形成导入环——单独导入
# ``src.tools.base``（部分单测）不再崩溃。``from ...tools.base import ToolResult``
# 与运行时 ``isinstance(value, ToolResult)`` 均照常工作。
_LAZY_EXPORTS = {"ToolResult": ("..core.ports.tools", "ToolResult")}


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr = target
    import importlib

    module = importlib.import_module(module_name, __package__)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def to_tool_text(value: Any) -> str:
    """将工具输出值（str 或 ToolResult）归一化为纯文本。

    供展示/统计链路（on_after 回调、token 估算等）复用，
    避免各消费方重复 ``isinstance(value, ToolResult)`` 判断。
    """
    from ..core.ports.tools import ToolResult

    if isinstance(value, ToolResult):
        return value.text
    if value is None:
        return ""
    return str(value)
