"""AppModel — 聊天 UI 应用模型。

单一真源：RenderCmd → AppModel 状态变更（apply.py），
组件树读取 AppModel 渲染。替代 ChatRenderState + _BottomBar 状态域。

块列表：每个聊天块 = ChatBlock（kind + AnsiLine 行列表）。
推理/内容通道：AnsiStreamRenderer 流式累积，PhaseDone 关闭后固化到块。
阶段状态机：推理 INACTIVE/ACTIVE/CLOSED + content 关闭标志（多轮重开）。

卡片结构：``committed_lines`` 为「卡片文档」——每块提交为
``[角色头] + [正文] + [空行]``（无头 kind 为 ``[正文] + [空行]``，如
user/write_line/splash/parse_info；工具块为渲染期卡片
``[标题行] + [主体行]``——Claude Code 极简样式（2026-08-06 用户需求），
标题行替代 ``▎⚡ 工具 X`` 角色头，状态由标题行状态图标（●/✔/✖）表达，
无独立状态行）。角色头经 ``_role_header_line`` 截断保证单行 ≤width；空行
经 ``_append_card_trailer`` 在块关闭提交时追加恰好一次。正文-only 冻结
缓存 ``_cached_ink_lines`` 不含卡片头/空行（``len == len(block.lines)``
不变式；工具卡跳过状态行数据行，``len == len(block.lines) - 1``）。

终端 resize：``reflow_committed(width)`` 在宽度变化后按新宽度重建全部
已提交行（committed_lines 提交时按旧宽度 wrap，宽度变化后需重排）——
产出新列表对象使前缀缓存自动失效；live/开放块经 ink 布局按当前宽度换行
自动适配。

模块边界（2026-08-05 架构优化）：
  - ``_state_types.py``：纯状态 dataclass（ChatBlock/CompletionState/...）
  - ``_model_helpers.py``：模块级渲染辅助（角色头/用户前缀/修剪阈值常量）
  - ``_tool_output_mixin.py``：工具 box 生命周期（open/append/trim/close/
    已提交行替换）——AppModel 组合该 mixin
  - 本模块聚焦 AppModel 行为（块管理/通道），状态与辅助 re-export
    保持旧导入路径兼容（``from src.tui.app.model import ChatBlock`` 等）。
"""

from __future__ import annotations

import logging
from typing import Any

# ★ 状态类型与渲染辅助已拆分至同级模块（模块边界优化，2026-08-05）；
#   re-export 保持旧导入路径兼容（测试/外部调用面）。
from src.tui.app._state_types import (
    ChatBlock,
    CompletionState,
    UserSelectState,
    EditMsgSelectState,
    ConfigViewState,
    PluginViewState,
    ModelViewState,
    StatusState,
    LoopStatusState,
    HistorySearchState,
    ReasoningState,
    SessionsViewState,
    ChangesViewState,
    SandboxStatsViewState,
    SandboxHistoryViewState,
    SandboxRecordsViewState,
    ThemeViewState,
    SkillViewState,
    McpViewState,
    UsageViewState,
    SearchViewState,
    KeymapViewState,
    NotifyViewState,
    ExportViewState,
    LogsViewState,
)
from src.tui.app._model_helpers import (
    _TOOL_INCREMENTAL_THRESHOLD,
    _BASH_OUTPUT_TAIL_LINES,
    _TOOL_HEAD_TOOLS,
    _TOOL_HEAD_LINES,
    _TOOL_TAIL_TOOLS,
    _single_line_detail,
    _user_marker_styled_lines,
    _attach_url_links,
    _role_header_runs,
    _role_header_line,
)
# ★ 工具输出行为（模块边界优化，2026-08-05）：工具 box 生命周期
#   （open/append/trim/close/已提交行替换）迁至 _tool_output_mixin.py；
#   AppModel 组合该 mixin，对外 API 不变。
from src.tui.app._tool_output_mixin import _ToolOutputMixin
# ★ ToolCard React Ink 组件化：工具卡行生成收敛到 app/toolcard.py
#   （模块级零依赖，函数内惰性 import——无循环风险）。
from src.tui.app.toolcard import tool_card_lines

_logger = logging.getLogger(__name__)


def _release_open_caches(block) -> None:
    """释放开放块的行渲染缓存（块提交/冻结/重渲染后不再需要）。

    同生命周期缓存：
      - ``_open_styled_cache``：AnsiLine → StyledRun 转换结果（``_block_styled_lines``）；
      - ``_open_wrap_cache``：未提交行按宽度 ``wrap_line`` 换行后的行组
        （``_block_styled_lines`` 未提交尾，与 committed 路径同一换行真源）；
      - ``_open_children_cache``：行 TEXT Element 的行级复用缓存（
        ``chat_view._OpenChildrenCache``，流式帧零重建）。
    统一释放避免新增缓存点时漏改（大会话下三者都持有块内全部行引用）。
    """
    block._open_styled_cache = None
    block._open_wrap_cache = None
    block._open_children_cache = None


# 「前向引用」结构判据（块源文本 → 关闭时需按完整源整块重渲染）：
# ``[TOC]`` 标记 / 参考式链接定义 / 容器前缀内的同类标记。与工具卡 markdown
# 收尾重渲染共用同一真源，见 ``_forward_ref.needs_final_rerender``。


class AppModel(_ToolOutputMixin):
    """聊天 UI 应用模型。"""

    def __init__(self) -> None:
        # 未声明字段告警去重（同名只 warning 一次——getattr 探测可能高频）。
        self._unknown_attr_warned: set = set()
        # ── 聊天块 ──
        self.blocks: list[ChatBlock] = []
        # ★ 增量渲染缓存：已关闭（提交）块的渲染行。
        #   静态历史只渲染一次并缓存，每帧不重建 → 大历史下渲染 O(live+新增)。
        self.committed_lines: list = []
        self.committed_count: int = 0
        # 推理/内容通道（AnsiStreamRenderer 惰性创建）
        self.reasoning_renderer: Any = None
        self.content_renderer: Any = None
        self.reasoning_state: ReasoningState = ReasoningState.INACTIVE
        self.content_closed: bool = False
        self.reasoning_block_index: int = -1
        self.content_block_index: int = -1
        # 终端宽度（session 每帧更新；渲染器 TOC 边框用）
        self.width: int = 80
        # ★ P3（review）：status_bar 快照 TTL 缓存字段（保留声明兼容旧引用）。
        #   渲染纯净修复后缓存已迁至 ``app.status_bar._snapshot_cache``
        #   （WeakKeyDictionary 键控 model 实例）——渲染期不再写 model 属性。
        self._status_snapshot_cache = None
        # 每工具 box 跟踪（tool_id → 开放 box）
        self.tool_boxes: dict = {}
        self._tool_id_seq: int = 0
        # 状态栏
        self.status: StatusState = StatusState()
        # ── 通用浮动窗口（2026-10-21 用户需求）──
        # 浮窗规格列表（``app.floating.FloatingWindowSpec``）——渲染期由
        # App 追加到组件树根（absolute 定位，不占文档高度），布局后经
        # ``ink._floating.apply_floating_layout`` 按锚点/坐标定位；关闭时
        # 从列表移除，下一帧重建整帧 → 原内容原样还原。按 priority 排序
        # 叠加（高优先级后绘制、覆盖低优先级）。
        # **reset_display 不清空**（/loop 每轮 clear_messages 不得关闭浮窗）。
        self.floating_windows: list = []
        # ``/loop`` 循环状态（循环浮窗数据源；/loop 每轮/每次运行前更新）。
        self.loop_status: LoopStatusState = LoopStatusState()
        # 输入
        self.input_text: str = ""
        self.input_cursor: int = 0
        # 补全
        self.completion: CompletionState = CompletionState()
        # 用户选择弹窗（React Ink 化：user_select 工具 → UserSelectPopup 组件）
        self.user_select: UserSelectState = UserSelectState()
        # 用户选择弹窗**并发队列**（2026-08-19 用户需求：user_select 并发 +
        # tab 切换，参考 Claude AskUserQuestion）：多个并发 user_select 工具
        # 调用各自 append 一个 UserSelectState，UserSelectPopup 以 tab 形式
        # 全部一起显示。本列表为**真源**；``model.user_select`` 保留为兼容
        # 字段（指向最近打开/活跃的 state，旧代码/测试读取）。
        self.user_selects: list = []
        # 消息编辑选择弹窗（2026-08-18 用户需求：editmsg 与 user_select 不能
        # 用同一份代码——/editmsg 消息选择独立于 user_select 协议：
        # model.editmsg_select + EditMsgSelectPopup + bottom_view="editmsg"。
        # 每条消息只显示一行（options 为单行摘要）。）
        self.editmsg_select: EditMsgSelectState = EditMsgSelectState()
        # 配置中心视图状态（2026-08-20 用户需求：config 命令独立界面——
        # /config 打开全屏配置视图，ConfigView 组件整屏渲染配置列表并支持
        # 浏览/编辑；命令线程轮询 done 清理。状态类型见 _state_types.py
        # ConfigViewState，组件见 app/config_view.py。）
        self.config_view: ConfigViewState = ConfigViewState()
        # 已加载插件视图状态（/plugin 命令独立界面——全屏已加载插件视图：
        # 左插件列表 + 右详细信息；命令线程轮询 done 清理。状态类型见
        # _state_types.py PluginViewState，组件见 app/plugin_view.py。）
        self.plugin_view: PluginViewState = PluginViewState()
        # 模型选择器视图状态（/models 命令或 /model 无参数打开——全屏模型
        # 选择器：选择/新增/编辑模型档案（name/model/base_url/api_key/
        # provider）；命令线程轮询 done 清理。状态类型见 _state_types.py
        # ModelViewState，组件见 app/model_view.py。）
        self.model_view: ModelViewState = ModelViewState()
        # ── 2026-10 新增全屏视图状态（sessions/changes/theme/skill/mcp/
        #    usage/search/keymap/notify/export）——各视图状态类型见
        #    _state_types.py，组件见 app/<name>_view.py，命令线程经通用
        #    opener（core/commands/_view_opener.py）打开并轮询 done 清理。 ──
        self.sessions_view: SessionsViewState = SessionsViewState()
        self.changes_view: ChangesViewState = ChangesViewState()
        # 文件沙盒概览 / 消息维度历史 / 记录流水视图（2026-10——
        # 沙盒视图族；状态类型见 _state_types.py，组件见
        # app/sandbox_stats_view.py / sandbox_history_view.py /
        # sandbox_records_view.py）。
        self.sandbox_view: SandboxStatsViewState = SandboxStatsViewState()
        self.sandbox_history_view: SandboxHistoryViewState = SandboxHistoryViewState()
        self.sandbox_records_view: SandboxRecordsViewState = SandboxRecordsViewState()
        self.theme_view: ThemeViewState = ThemeViewState()
        self.skill_view: SkillViewState = SkillViewState()
        self.mcp_view: McpViewState = McpViewState()
        self.usage_view: UsageViewState = UsageViewState()
        self.search_view: SearchViewState = SearchViewState()
        self.keymap_view: KeymapViewState = KeymapViewState()
        self.notify_view: NotifyViewState = NotifyViewState()
        self.export_view: ExportViewState = ExportViewState()
        # 会话日志 / 投影浏览器视图状态（/logs 命令——全屏视图：事件流 +
        # 模型历史投影 + 投影单元状态 + 一致性校验；命令线程轮询 done 清理。
        # 状态类型见 _state_types.py LogsViewState，组件见 app/logs_view.py。）
        self.logs_view: LogsViewState = LogsViewState()
        # 会话日志**实时刷新器**（装配注入 ``core.commands._logs_cmd.
        # make_logs_refresher(session, apply)`` 产出；``() -> bool``——签名变化
        # 时重建并写回 logs_view）。F12 / /logs 打开后由视图渲染期每帧调用，
        # 支持流式输出期间打开并自动跟进；None = 未注入（测试/无会话）。
        self.logs_refresher: object | None = None
        # 命令面板执行器（装配注入 ``Input.submit_text`` / ``Input.prefill_text``，
        # 2026-10 F2 命令面板）：视图只调用这两个回调把选中的命令交给输入层，
        # 与用户真实输入 Enter 的路径一致；None = 未装配（测试/无会话）。
        self.palette_submit: object | None = None
        self.palette_prefill: object | None = None
        # 命令面板最近使用命令名（内存态；面板空查询时置顶展示）。
        self.palette_recent: list = []
        # 文件沙盒视图**实时刷新器**（装配注入 ``core.commands._sandbox_cmd.
        # make_sandbox_refresher(session, apply)`` 产出；``() -> bool``——数据
        # 签名变化时重建并写回沙盒视图状态）。F11 / /changes 打开
        # 后由视图渲染期每帧调用，支持流式输出期间打开并自动跟进；
        # None = 未注入（测试/无会话）。
        self.sandbox_refresher: object | None = None
        # 实时解析进度行（同位置刷新；ParseInfoDone 后提交并清空）
        self.parse_line: Any = None
        # subagent 面板行（控制器推送）
        self.subagent_lines: list = []
        # 反向历史搜索状态（None=未激活；input_area 渲染覆盖行）
        self.history_search: "HistorySearchState | None" = None
        # ── 模态全屏视图（2026-08-17 通用机制） ──
        # fullscreen: 当前模态全屏视图 id（""=正常界面；"trace"=轨迹视图；
        #   "config"/"plugin"/"help" 等其它全屏视图同理）。fullscreen 非空时
        #   App 按视图注册表（``app.FULLSCREEN_VIEWS``）**整屏渲染**对应组件，
        #   组件经 ``use_fullscreen(True)`` 声明模态——独占键盘输入（未消费
        #   按键不落入输入缓冲，杜绝看不见的输入）。新增全屏视图两步：注册表
        #   加条目 + 设置 model.fullscreen（整屏渲染/输入接管/光标隐藏全部
        #   自动生效）。
        # trace_open: fullscreen=="trace" 的兼容别名（property，见类底部）。
        self.fullscreen: str = ""
        # ── 模态底部视图（2026-08-17 通用机制，user_select 独立成底部视图） ──
        # bottom_view: 当前模态底部视图 id（""=正常底部区；"user_select"=
        #   用户选择弹窗独立界面）。bottom_view 非空时 App 按底部视图注册表
        #   （``app.BOTTOM_VIEWS``）**只渲染对应视图**（状态栏/输入区不显示
        #   ——「弹窗打开时底部框不显示，弹窗在原来底部框位置独立显示」），
        #   组件经 ``use_modal(True)`` 声明模态——独占键盘输入（未消费按键
        #   不落入输入缓冲）。新增底部视图两步：注册表加条目 + 设置
        #   model.bottom_view（底部区渲染/输入接管/光标隐藏全部自动生效）。
        # 与 fullscreen 的关系：互斥共存设计——fullscreen 整屏渲染优先
        # （App 先判 fullscreen 再判 bottom_view）；底部视图激活期间 fullscreen
        # 恒为空（工具/协议打开 user_select 时不会同时打开全屏视图）。
        self.bottom_view: str = ""
        # trace_selected: 选中记录索引（records 下标，0-based）；-1 表示
        #   「跟随尾部」（默认——打开时定位最新记录，流式追加自动跟进；用户
        #   导航后写回具体索引退出尾部跟随）。
        # message_source: agent 消息列表访问器 ``() -> list[dict]``（真实会话
        #   消息：system/user/assistant(+tool_calls)/tool 返回）——轨迹视图
        #   **以 agent 消息列表为数据源**（对齐 DSH：从 Session 消息组装业务
        #   记录，而非 TUI 渲染过的聊天块）；None=未注入（回退块构建路径，
        #   测试/无装配场景）。
        self.trace_selected: int = -1
        self.message_source: object | None = None
        # sandbox_source: 文件沙盒访问器 ``() -> SandboxManager | None``——轨迹
        #   检查器据此把 tool 记录关联到该工具调用产生的文件变更（按
        #   ``FileChangeRecord.message_index`` + 工具名匹配）；None=未注入
        #   （不显示关联小节，测试/无装配场景）。
        self.sandbox_source: object | None = None
        # trace_pane: 轨迹视图当前焦点面板（"ledger"=左台账 / "inspector"=
        #   右检查器）——2026-08-19（用户需求：轨迹 Trace 移动到右边查看
        #   东西 + vim 风格）：l 从台账移到检查器（右栏滚动查看详情）、h
        #   返回台账；j/k 在台账移动选中、在检查器滚动内容。默认台账。
        self.trace_pane: str = "ledger"
        # trace_inspector_scroll: 检查器内容滚动偏移（0=顶部；检查器焦点
        #   时滚动——渲染期跟随 trace_inspector_cursor 保持光标可见）。
        #   切换记录时复位 0（新记录从头查看），台账↔检查器切换间保留
        #   （浏览位置不丢）。
        self.trace_inspector_scroll: int = 0
        # trace_inspector_cursor: 检查器内容**光标行**（绝对行索引，
        #   0-based；vim cursorline 语义——2026-08-19 用户需求：右边高亮
        #   当前行背景色）。检查器焦点时 j/k/↑↓/PgUp/PgDn/g/G 移动光标，
        #   光标所在行整行背景高亮（_S_INSP_BG），视口跟随光标滚动。
        self.trace_inspector_cursor: int = 0
        # trace_subagent_label: 轨迹视图当前显示的 subagent 轨迹 label
        #   （None=显示主 agent 轨迹；非 None=主轨迹中按 Enter 选中 subagent
        #   记录后进入其轨迹——嵌套 TraceView，内容与 mainagent 轨迹同构：
        #   system/user/assistant/tool 消息 → 台账 + 检查器；Esc/Ctrl+H 返回
        #   主轨迹，再次 Esc/Ctrl+H 关闭整个轨迹视图）。
        # ★ P2（review）：显式初始化为 None——修复前仅在 ``reset_display``
        #   赋值（消费方 trace_view 全走 ``getattr(model, "trace_subagent_label",
        #   None)`` 防御读取）；显式初始化后直接属性访问不再抛 AttributeError。
        self.trace_subagent_label: str | None = None
        # trace_agent_panel: 轨迹视图「全部 agent」面板开关（2026-12-27
        #   用户需求：轨迹 Trace 按 a 在左边显示所有 agent，并且回车进入
        #   对应的 agent）。True = 左栏显示 agent 列表（主代理 + 全部子
        #   代理：活跃 / 最近完成 / 轨迹存档）、右栏显示选中 agent 详情；
        #   ``a`` / Esc / Ctrl+H 关闭面板回到当前轨迹台账。
        self.trace_agent_panel: bool = False
        # trace_agent_selected: 「全部 agent」面板当前选中的 agent 索引
        #   （``build_trace_agents()`` 下标，0-based；打开面板时定位到当前
        #   正在查看的 agent；Enter 进入该 agent 的轨迹）。
        self.trace_agent_selected: int = 0
        # trace_tools_selected: 工具列表详情视图（fullscreen=="trace_tools"，
        #   主轨迹选中 #0 工具列表记录按 Enter 进入——2026-08-17 用户需求）
        #   当前选中的工具索引（schemas 下标，0-based；进入时置 0，导航写回
        #   ——返回主轨迹再进入保持上次选择）。
        self.trace_tools_selected: int = 0
        # trace_tools_pane / trace_tools_scroll / trace_tools_cursor: 工具
        #   列表详情视图（与 trace_pane/trace_inspector_scroll/trace_
        #   inspector_cursor 同语义的独立状态，2026-08-19 vim 风格一致化）：
        #   "ledger"=左工具名列表 / "inspector"=右参数检查器；l/h 面板切换、
        #   j/k 在左列表移动选中 / 在右检查器移动光标（当前行背景高亮）。
        self.trace_tools_pane: str = "ledger"
        self.trace_tools_scroll: int = 0
        self.trace_tools_cursor: int = 0
        # trace_tree_collapsed: 轨迹 Trace 检查器**树折叠节点路径集合**
        #   （工具实参树/返回值树——2026-08-19 用户需求：树控件按空格可以
        #   展开和收缩，默认展开所有）。元素为树节点路径 key（如
        #   "args/0/old_string"——参数树 "args" 前缀、返回值树 "res" 前缀）；
        #   空集合 = 全部展开（默认）。空格在检查器焦点且光标落在可折叠
        #   节点行时切换；切换记录/进入 subagent 轨迹/关闭视图时复位
        #   （折叠状态是「当前选中记录」的临时浏览状态，与
        #   trace_inspector_scroll/cursor 同语义）。
        self.trace_tree_collapsed: set = set()
        # trace_tools_tree_collapsed: 工具列表详情视图（fullscreen==
        #   "trace_tools"）右栏参数 schema 树的折叠节点路径集合（与
        #   trace_tree_collapsed 同语义；切换工具时复位）。
        self.trace_tools_tree_collapsed: set = set()
        # ── 轨迹 Trace vim 风格搜索（2026-08-19 用户需求） ──
        # trace_search_mode: 搜索输入模式（"/" 进入——底部显示 ``/${query}``
        #   输入行 + 光标；回车执行后退出；Esc 取消）。搜索范围 = 当前焦点
        #   面板（台账搜记录 / 检查器搜内容行——用户确认 A 方案），正则
        #   匹配（re.search），所有匹配行高亮（vim hlsearch 风格，用户确认）。
        self.trace_search_mode: bool = False
        # trace_search_query: 搜索输入缓冲（"/" 时预填上次 pattern 可编辑）。
        self.trace_search_query: str = ""
        # trace_search_pattern: 已执行的正则（"" = 无搜索；n/N/p 切换与
        #   匹配高亮仅在非空时生效）。
        self.trace_search_pattern: str = ""
        # trace_search_side: 匹配所属面板（"ledger"=台账记录 / "inspector"=
        #   检查器内容行；"" = 无搜索）。
        self.trace_search_side: str = ""
        # trace_search_matches: 匹配索引列表（台账=记录索引；检查器=内容行
        #   索引；按首次出现顺序）。
        self.trace_search_matches: list = []
        # trace_search_idx: 当前匹配在 matches 中的位置（-1 = 无匹配/未定位；
        #   n/N/p 环绕切换）。
        self.trace_search_idx: int = -1
        # ── 轨迹 Trace 增强（2026-10-07：显示信息 / 操作 / 更多功能） ──
        # trace_count_buffer: 数字前缀缓冲（vim ``Ngg``/``NG`` 语义——数字键
        #   1-9/0 累积，``G``/``g`` 消费后跳转到记录号 `#N` 与缓冲清空；非数字
        #   导航键到达时缓冲清空，避免残留污染后续操作）。
        self.trace_count_buffer: str = ""
        # trace_pending_prefix: 待定多键前缀（vim 风格；目前仅 ``z``——``zR``
        #   全部展开树、``zM`` 全部折叠树。下一键非预期前缀目标时清除并按键
        #   本身处理）。
        self.trace_pending_prefix: str = ""
        # trace_help_open: 视图内帮助面板开关（``?`` 切换——快捷键速查；
        #   打开时 TraceView 整屏渲染帮助内容，``?``/``Esc``/``q`` 关闭）。
        self.trace_help_open: bool = False
        # trace_stats_open: 统计概览面板开关（``i`` 切换——右栏显示 token 汇总/
        #   工具耗时排行/成功率；左栏台账保留可继续浏览记录）。
        self.trace_stats_open: bool = False
        # trace_status_message: 轨迹视图底部状态提示（导出/复制/搜索无匹配/
        #   无更多错误等操作反馈；空串不渲染）。
        self.trace_status_message: str = ""
        # trace_search_case: 搜索大小写敏感开关（False=忽略大小写，默认；
        #   True=区分大小写）。``v`` 键切换并重跑当前搜索。
        self.trace_search_case: bool = False
        # trace_search_filter: 过滤模式开关（True=台账只显示搜索匹配的记录，
        #   ``f`` 键切换；仅在台账搜索（side=ledger）有匹配时生效——无匹配/
        #   检查器搜索时保持全量显示）。
        self.trace_search_filter: bool = False
        # ── 轨迹 Trace 增强（2026-10-07 第二批：标记 / 搜索历史 / 时间列 /
        #    种类过滤 / 行号 / 内联展开） ──
        # trace_marks: 记录标记（vim ``m{a-z}`` 语义）——{标记字符: 记录号 #N}。
        #   台账行显示标记字符（``'a``），``'{a-z}`` 跳转到该记录；标记随
        #   关闭视图/清屏清除（浏览临时态）。
        self.trace_marks: dict = {}
        # trace_search_history: 搜索历史（最近执行的 pattern 列表，新值在后；
        #   上限 _SEARCH_HISTORY_MAX）。``/`` 输入模式内 ↑↓ 回溯。
        self.trace_search_history: list = []
        # trace_search_hist_idx: 搜索历史浏览位置（len(history)=未浏览；
        #   -1=不在浏览态——↑↓ 首次进入时从末尾开始）。
        self.trace_search_hist_idx: int = -1
        # trace_kind_filter: 记录种类过滤（""=不过滤；非空=只显示该 kind 的
        #   记录）。``t`` 键按种类顺序循环切换。
        self.trace_kind_filter: str = ""
        # trace_time_mode: 台账时间显示模式（"off"=不显示时间列；"abs"=显示
        #   绝对时间 HH:MM:SS；"rel"=显示相对时间如 2m）。``T`` 键循环。
        self.trace_time_mode: str = "off"
        # trace_show_line_numbers: 检查器内容行号显示开关（``#`` 键切换，
        #   默认关闭——行号占用栏宽）。
        self.trace_show_line_numbers: bool = False
        # trace_raw_text: 检查器**原始文本显示**开关（``r`` 键切换，默认
        #   关闭=渲染显示）。开启后右栏检查器不做流式 markdown 渲染、也不做
        #   参数/返回值树解析，直接显示记录原始文本（markdown 记录 = 原始
        #   markdown 源码；工具记录 = 原始 arguments 与返回文本）——便于核对
        #   原文/复制原文（显示偏好，与行号开关同语义）。
        self.trace_raw_text: bool = False
        # trace_expanded: 台账内联展开的记录号集合（``o`` 键切换——展开的
        #   记录在其台账行下方追加详情预览行；默认全部折叠）。
        self.trace_expanded: set = set()
        # ── 轨迹 Trace 增强（2026-10-07 第三批：耗时条 / 轮次折叠 / 对比 /
        #    导出范围） ──
        # trace_show_time_bar: 台账耗时条形图开关（默认开——行尾显示迷你
        #   占比条直观对比各记录耗时；关则不占列宽）。
        self.trace_show_time_bar: bool = True
        # trace_collapsed_turns: 折叠的轮次号集合（``za``/``zc``/``zo`` 切换
        #   当前轮次、``zC``/``zO`` 全部——折叠轮次内记录行隐藏，只留折叠头
        #   分隔行；空集合 = 全部展开，默认）。
        self.trace_collapsed_turns: set = set()
        # trace_compare: 记录对比集（``C`` 键追加记录号 ``#N``；最多 2 条，
        #   满 2 条时右栏显示并排对比面板；``C`` 已满时重置、``Esc`` 关闭清除）。
        self.trace_compare: list = []
        # trace_export_scope: 导出范围（``x`` 键循环：``"all"`` 全部 /
        #   ``"view"`` 当前视图 / ``"errors"`` 仅失败 / ``"tools"`` 仅工具；
        #   ``w``/``W`` 按当前范围导出）。
        self.trace_export_scope: str = "all"
        # 顶部工具调用状态（Claude TUI parity 步骤 2.2：active_tool 为模型
        # 数据——原 ToolStatusHeader 渲染消费，组件已移除（工具状态改由工具
        # 卡片顶边框 ● 展示，双份冗余）；字段保留供测试/未来消费，None=无
        # 进行中工具）
        self.active_tool: dict | None = None

    # ── 块管理 ──────────────────────────────────────

    def append_block(self, kind: str, lines=None) -> ChatBlock:
        """追加聊天块（不自动提交，供流式累积）。"""
        block = ChatBlock(kind, list(lines) if lines else [])
        self.blocks.append(block)
        return block

    def append_committed(self, kind: str, lines) -> ChatBlock:
        """追加一个立即提交（关闭）的块：渲染缓存 + 块列表。"""
        block = self.append_block(kind, lines)
        block.closed = True
        self.commit_block(len(self.blocks) - 1)
        return block

    def commit_open_block(self, block: ChatBlock) -> None:
        """增量提交开放块的已闭合行（流式内容随段落闭合提交）。

        开放块（content/reasoning/tool）的闭段行立即进入缓存，块内只留
        未闭合尾（当前段落）→ 每帧渲染成本 O(live+当前段落)，不随响应增长。

        BUG-4（方向4 修复）：**仅允许「连续提交窗口」内的开放块增量提交**——
        若该块前面尚有未关闭/未提交的块（``committed_count != 块索引``），
        增量提交会打乱 committed_lines 的**块顺序**（content 流式期间被提前
        写入 committed_lines，其后 reasoning 关闭提交时被插到 content 之后，
        形成 content 前半 + reasoning + content 后半的内容交错）。修复后：
        块索引 == committed_count 才增量提交；否则等待前面块关闭后随
        ``commit_block`` 一并提交（行保留在块内，live 渲染正常显示）。
        """
        if block.committed_line_count >= len(block.lines):
            return
        # ★ BUG-4：块索引 == committed_count 才允许增量提交（连续窗口检查）。
        #   ★ BUG-11 修复：使用**身份查找**（``b is block``）——ChatBlock 为
        #   dataclass，默认生成的 ``__eq__`` 是**值比较**：字段完全相同的块
        #   （如两个空 content 块：连续两轮 reopen_content 均无输出）会互相
        #   相等，``list.index(block)`` 恒返回第一个匹配位置 → 第二个块增量
        #   提交时拿到错误索引，连续窗口判断失效（可能错误提交/错误阻断）。
        #   遍历 + is 比较不受值相等影响，O(n) 成本仅发生在增量提交时（低频）。
        idx = None
        for i, b in enumerate(self.blocks):
            if b is block:
                idx = i
                break
        if idx is None:
            return  # 块已不在列表（防御）
        if idx != self.committed_count:
            # 前面尚有未关闭/未提交块：不增量提交（等待 commit_block 随连续
            # 已关闭窗口一并提交；开放期间行保留在块内 live 渲染）。
            return
        # ★ 1.6：块首次提交（committed_line_count==0）记录卡片首行（角色头）
        #   在 committed_lines 中的偏移（committed_lines 只增不删，偏移稳定），
        #   供 close_tool_box 关闭时更新其后一行（正文标题）状态图标。
        #   open 块不加卡片尾空行（_append_card_trailer 仅关闭提交时追加）。
        if block.committed_line_count == 0:
            # ★ 首次提交偏移必须反映**当前** committed_lines 长度：不能用
            #   ``setdefault``——块的提交计数会在 resize 重渲染
            #   （``reflow_committed``）时归零，旧偏移对应的是旧布局/旧位置，
            #   沿用会让后续前向引用重渲染按错误偏移截断 committed_lines
            #   （删掉前序块行）。
            block.extra["_first_committed_offset"] = len(self.committed_lines)
        self.committed_lines.extend(
            self._card_lines(block, block.committed_line_count)
        )
        block.committed_line_count = len(block.lines)

    def commit_block(self, index: int) -> None:
        """提交 blocks[committed_count..index] 到增量渲染缓存。

        仅提交**连续的已关闭**块——前面若有未关闭块（如流式内容块）则停止，
        避免跳过开放块导致其后续行丢失。已增量提交的行（committed_line_count）
        不再重复渲染。卡片结构：本次有新增内容提交时经 ``_card_lines`` 发射
        （首次提交带头行）并追加卡片尾空行 ``_append_card_trailer``。

        ★ 方向5（append_committed 冻结）：全块提交完成（closed 且
        committed_line_count == len(lines)）且尚未冻结时建立 ``_cached_ink_lines``
        ——append_committed 创建的立即关闭块自动冻结（免每帧重渲染）；
        被开放块夹住的已关闭块提交后同样冻结。仅 ``is None`` 时冻结：
        close_reasoning/close_content/close_tool_box 已在关闭时冻结（内容
        可能不同——如 close_tool_box 冻结未提交尾），不覆盖。

        方向3（流式块关闭后缺尾空行修复）：open 块（content/reasoning）在
        流式期间经 ``commit_open_block`` 全量提交（``committed_line_count ==
        len(lines)`` 恒成立），关闭时若 ``renderer.close()`` 无残差（``take_lines``
        返回空）→ 本循环走「无新增内容」分支。修复前该分支不补 trailer → 同一
        会话内部分回答后有空白分隔、部分没有（取决于流式块边界）。现记录
        ``_trailer_appended`` 标志，无新增内容但已全量提交过且未加过 trailer 的
        关闭块补一次尾空行（``_append_card_trailer`` 内部对末行空 / 空块幂等）。
        """
        while self.committed_count <= index and self.committed_count < len(self.blocks):
            block = self.blocks[self.committed_count]
            if not block.closed:
                break
            if block.committed_line_count < len(block.lines):
                # ★ 1.6：块首次提交（committed_line_count==0）记录卡片首行偏移
                #   （与 commit_open_block 一致——增量提交路径也须记录）。
                if block.committed_line_count == 0:
                    # ★ 同 ``commit_open_block``：首次提交偏移按当前位置赋值
                    #   （``setdefault`` 会保留 resize 重渲染后的陈旧偏移）。
                    block.extra["_first_committed_offset"] = len(self.committed_lines)
                self.committed_lines.extend(
                    self._card_lines(block, block.committed_line_count)
                )
                block.committed_line_count = len(block.lines)
                # ★ 卡片尾空行：块关闭提交（本次有新增内容）时追加一个空行
                #   分隔卡片——幂等重入（committed_line_count >= len(lines)
                #   提前返回）时不再追加，空行恰好一次。
                self._append_card_trailer(block)
                block.extra["_trailer_appended"] = True
            elif block.committed_line_count > 0 and not block.extra.get("_trailer_appended"):
                # 无新增内容但块已在 open 期间全量提交过（流式块关闭无残差）——
                # 关闭时补齐卡片尾空行（方向3 修复；_append_card_trailer 幂等）。
                self._append_card_trailer(block)
                block.extra["_trailer_appended"] = True
            if block._cached_ink_lines is None and block.kind != "reasoning":
                # ★ 2026-08-20（review P2）：冻结仅**未提交部分**（从
                #   ``committed_line_count`` 起）——修复前全量 ``_block_to_ink_lines
                #   (block, 0)``：到本分支时块已全量提交（上方 if 分支已把
                #   committed_line_count 更新到 len(lines)）→ 冻结缓存与
                #   committed_lines 各存一份全部行（大响应内存约翻倍），与
                #   BUG-21（close_*/close_tool_box 只冻结未提交尾）修复精神
                #   相悖——该修复只覆盖了 close_* 路径，漏了 commit_block
                #   （append_committed 立即关闭块等未走 close_* 冻结的路径）。
                #   冻结缓存消费方（``_block_styled_lines`` 的 ``cache[offset:]``
                #   切片）对已提交块无渲染需求（committed_count 已推进，ChatView
                #   只渲染 committed_count 之后的块）——空冻结零正确性影响。
                block._cached_ink_lines = self._block_to_ink_lines(
                    block, block.committed_line_count,
                )
                # ★ 方向1（内存回收）：冻结后开放 styled 缓存不再被
                #   ``_block_styled_lines`` 使用（改走冻结缓存）——释放引用防
                #   大会话累积（dict 持有全部已转换行引用）。
                _release_open_caches(block)
                block._tool_card_body_cache = None  # PERF-6：冻结后释放
                block._tool_card_frame_cache = None  # PERF-6：冻结后释放
                block._tool_card_body_lines_cache = None  # PERF-6b：冻结后释放
            elif block.kind == "reasoning":
                # ★ BUG-62：reasoning 不冻结（冻结缓存无消费方）——仅释放
                #   open 缓存防大会话内存累积（_block_styled_lines 对
                #   reasoning 保持即时 fg=242 路径）。
                _release_open_caches(block)
            self.committed_count += 1

    def _block_to_ink_lines(self, block, start: int = 0, stop=None):
        """将块内 AnsiLine（从 start 起到 stop）转为 ink Line（块级样式叠加）。

        ★ 方向1 P0-1（超宽行 wrap）：committed 发射前按 ``self.width`` wrap——
        任一 AnsiLine 显示宽度超过终端宽度时，经 ``renderer.ansi.helpers.wrap_line``
        拆为多行（保持 run 样式），避免超宽行破坏行级 diff 模型（committed_lines
        每行 ink Line 宽度须 <= width）。仅超宽行走 wrap（普通行零额外成本）；
        ``self.width <= 0`` 时跳过 wrap 保持原样（防御）。

        分支（先于通用 wrap）：
          - tool：卡片化行（标题行 + 内容行 + 状态行，**无边框**——2026-08-06
            去边框）——渲染期变换，不改动 ``block.lines`` 原文；builder 统一
            管理宽度约束，不走通用 wrap。
          - user：每行 ``> `` 标记（顶格列 0，对齐 Claude Code）——即使不超宽
            也要重前缀。

        stop: 可选结束下标（不含）——``reflow_committed`` 重建块**已提交部分**
        （``lines[:committed_line_count]``）时限定范围，避免未提交尾混入。
        """
        from src.tui.ink import Line, StyledRun
        from src.renderer.ansi.style import Style as _AnsiStyle
        from src.renderer.ansi.helpers import wrap_line
        slice_lines = block.lines[start:stop]
        if not slice_lines:
            return []
        # 工具卡片（渲染期边框行）：builder 统一管理宽度约束；不走通用 wrap
        if block.kind == "tool":
            return [
                Line(runs) for runs in tool_card_lines(
                    block, getattr(self, "width", 0), start, stop,
                )
            ]
        # 用户消息（每行 `> ` 标记）：即使不超宽也要重前缀 → 先于通用 wrap
        if block.kind == "user":
            return _user_marker_styled_lines(
                block, start, stop, getattr(self, "width", 0),
            )
        reasoning_style = (
            _AnsiStyle(dim=True) if block.kind == "reasoning" else None
        )
        width = getattr(self, "width", 0)
        out: list = []
        for ansi_line in slice_lines:
            # ★ 方向1 P0-1：超宽行按 width wrap（wrap 与测量使用一致的宽度工具；
            #   仅超宽行走 wrap，普通行零额外成本；width<=0 跳过 wrap 防御）
            src_lines = (
                wrap_line(ansi_line, width)
                if (width > 0 and ansi_line.width > width)
                else [ansi_line]
            )
            for wrapped in src_lines:
                runs = []
                for r in wrapped.runs:
                    if not r.text:
                        continue
                    st = r.style
                    if reasoning_style is not None:
                        st = reasoning_style if st is None else st.merge(reasoning_style)
                    runs.append(StyledRun(r.text, st, getattr(r, "link", None)))
                out.append(Line(_attach_url_links(runs)))
        return out

    def _card_lines(self, block, start: int = 0):
        """块卡片行：正文 + （首次提交时）角色头。

        committed_lines 为「卡片文档」（角色头 + 正文 + 空行；tool 无角色头
        ——由卡片顶边框替代；content/reasoning 等有角色头——content
        ``▍💬 回答``、reasoning ``▍💭 思考``）。
        角色头仅在 start==0（块首次提交，committed_line_count==0）时前置一次；
        增量提交（start>0）不再重复。冻结行 ``_cached_ink_lines`` 保持正文-only
        （不改，测试锁定 ``len(_cached_ink_lines) == len(block.lines)``）。
        """
        out = self._block_to_ink_lines(block, start)
        if start == 0:
            header = _role_header_line(block, getattr(self, "width", 0))
            if header is not None:
                out = [header] + out
        return out

    def _append_card_trailer(self, block) -> None:
        """块完全提交后追加卡片尾空行（卡片与下一条目分隔）。

        仅当正文末行非空时追加（正文已以空行结尾则跳过，防双空行）。
        committed_lines 原地增长（引用不变），前缀缓存兼容。
        """
        if not block.lines:
            return
        if getattr(block.lines[-1], "plain", "") == "":
            return
        from src.tui.ink import Line
        self.committed_lines.append(Line())

    def _card_lines_committed(self, block, width: int) -> list:
        """重建块**已提交部分**（``block.lines[:committed_line_count]``）的卡片行。

        供 ``reflow_committed``（终端宽度变化重排）使用：按新宽度重新 wrap
        已提交行 + 角色头（首行）+ 关闭块（已完全提交）尾空行——与提交路径
        （``_card_lines`` + ``_append_card_trailer``）产出一致，保证头/空行
        重建后恰好一次。``stop`` 限定只取已提交 AnsiLine（open 块未提交尾
        不混入）。
        """
        count = block.committed_line_count
        if count <= 0:
            return []
        out = self._block_to_ink_lines(block, 0, stop=count)
        header = _role_header_line(block, width)
        if header is not None:
            out = [header] + out
        if block.closed and count >= len(block.lines) and block.lines:
            if getattr(block.lines[-1], "plain", "") != "":
                from src.tui.ink import Line
                out.append(Line())
        return out

    def reflow_committed(self, width: int) -> None:
        """终端宽度变化后按新宽度重建 committed_lines（重排已提交行）。

        committed_lines 在提交时按旧宽度 wrap；宽度变化后旧行可能超宽（破坏
        「行级 diff 宽度不变量」：committed 每行 ink Line 宽度须 <= width）或
        未利用新宽度。重建全部已提交行：逐块按已提交行数重新 wrap + 卡片头 +
        关闭块尾空行，产出**新列表对象** → ChatView use_memo / committed-chat
        前缀缓存（键含 ``id(lines)``）自动失效，无需额外通知。open 块未提交
        尾留在块内（live 渲染按新宽度 wrap）；关闭块未提交尾
        （``_cached_ink_lines``）同步按新宽度重冻结。

        幂等：``width <= 0`` 或与当前宽度相同 → 直接返回（零成本）。
        """
        if width <= 0 or width == self.width:
            return
        self.width = width
        committed: list = []
        commit_cutoff = self.committed_count
        for idx, block in enumerate(self.blocks):
            # 该块是否处于「已提交前缀」内：``idx < committed_count`` 的块已
            # 完全提交；``idx == committed_count`` 的开放块可持有增量提交前缀
            # （tool/content 开放块），其后（``idx > committed_count``）的块
            # 尚未进入 committed_lines。
            can_commit = idx < commit_cutoff
            # ★ 未关闭块（content/reasoning）：保留源时按新宽度整块重渲染
            #   （表格/代码块等定宽内容随宽度重排），并清空已提交计数——其行
            #   改由 live 渲染路径发射，避免与重建后的 committed_lines 重复。
            #   重渲染失败时保留原状（不清计数，走下方常规重排路径）。
            if (not block.closed and bool(getattr(block, "source_text", ""))):
                if self._rerender_open_block(block, width):
                    block.committed_line_count = 0
                    # ★ 偏移一并失效：重置计数后重新提交时必须按**新位置**记录
                    #   首次提交偏移，旧偏移（resize 前的 committed_lines）会
                    #   令关闭时前向引用重渲染按错误偏移截断 committed_lines。
                    block.extra.pop("_first_committed_offset", None)
                    continue
            # ★ 已关闭块（content/reasoning）：同样按源文本整块重渲染——修复前
            #   关闭块只按新宽度 wrap 旧行，表格框线被拦腰拆断/单元格跨行，
            #   终端 resize 变窄后历史回答里的表格彻底错乱（走下方常规 wrap
            #   路径时无法重画框线）。重渲染后整块行按新宽度产出并全量提交。
            elif block.closed and bool(getattr(block, "source_text", "")):
                # ★ 未处于提交前缀内的关闭块（前面仍有未关闭/未提交块）不得
                #   把重渲染行标记为已提交——否则 reflow 会把它提前写入
                #   committed_lines（越过前序开放块，且其仍会被 live 循环再次
                #   渲染 → 内容重复/顺序错乱）。
                self._rerender_closed_block(
                    block, width, mark_committed=can_commit,
                )
                if not can_commit:
                    block.extra.pop("_first_committed_offset", None)
            count = block.committed_line_count
            if count <= 0:
                continue
            # 未提交区的块（超出 committed_count，且不是边界处的开放块增量
            # 前缀）一律不得进入 committed_lines（防御陈旧计数）。
            in_boundary_open = (
                idx == commit_cutoff and not block.closed and count > 0
            )
            if not can_commit and not in_boundary_open:
                block.committed_line_count = 0
                block.extra.pop("_first_committed_offset", None)
                continue
            block.extra["_first_committed_offset"] = len(committed)
            committed.extend(self._card_lines_committed(block, width))
            # 方向3：reflow 重建含尾空行（_card_lines_committed 对 closed 块
            # 无条件补 trailer）→ 重置 trailer 标志，防后续 commit_block 重复
            # 追加（已重建的 committed_lines 含 trailer）。
            if block.closed:
                block.extra["_trailer_appended"] = True
            # 关闭块未提交尾（增量提交后仍留尾 / 被夹住）：按新宽度重冻结
            if block._cached_ink_lines is not None and count < len(block.lines):
                block._cached_ink_lines = self._block_to_ink_lines(block, count)
        self.committed_lines = committed

    @staticmethod
    def _block_source_for_reflow(block):
        """块用于 resize 重渲染的源文本（无源 / 已截断 → None）。"""
        from src.tui.app._source_buffer import join_source

        source = join_source(block)
        if not source:
            return None
        # 源文本达上限（超长回答）：截断源重渲染会丢内容，保留现有行走
        # ``wrap`` 重排（不重排该块，但已渲染内容不丢）。
        if getattr(block, "extra", None) and block.extra.get("source_truncated"):
            _logger.debug("块源文本超限，跳过 resize 重渲染")
            return None
        return source

    @staticmethod
    def _render_source_at_width(source: str, width: int, closed: bool):
        """用源文本按宽度渲染 → ``(lines, preview)``；异常返回 None。

        与流式渲染同一管线（``AnsiStreamRenderer``）。``closed`` 决定是否
        ``close()``（关闭块完整渲染含文末附录与 ``[TOC]``/参考链接等前向
        引用；未关闭块只产出已确定行 + 预览行）。
        """
        try:
            from src.renderer.ansi import AnsiStreamRenderer
            r = AnsiStreamRenderer(width=max(width, 20))
            r.write(source)
            if closed:
                r.close()
                return list(r.take_lines()), []
            return list(r.take_lines()), list(r.take_preview_lines())
        except Exception:
            _logger.debug("块 resize 重渲染异常", exc_info=True)
            return None

    def _rerender_open_block(self, block, width: int) -> bool:
        """按新宽度整块重渲染未关闭块（源文本重渲染，重排表格/代码块）。

        终端 resize 时，未关闭块已渲染行是按旧宽度产出（表格框线/代码块
        定宽）——重渲染用块源文本按新宽度重建 ``block.lines`` + 预览行。
        返回是否成功（失败时调用方保留原状）。
        """
        source = self._block_source_for_reflow(block)
        if source is None:
            return False
        rendered = self._render_source_at_width(source, width, closed=False)
        if rendered is None:
            return False
        block.lines, block.preview_lines = rendered
        _release_open_caches(block)
        block._cached_ink_lines = None
        return True

    def _rerender_closed_block(self, block, width: int,
                               mark_committed: bool = True) -> bool:
        """按新宽度用块源文本整块重渲染**已关闭**块（重排表格/代码块）。

        与 ``_rerender_open_block``（未关闭块：不 close、保留预览行）对称：
        关闭块用 ``close()`` 完整渲染（含文末脚注/引用链接与 ``[TOC]`` 等
        前向引用）。已处于提交前缀内的块（``mark_committed=True``）把
        ``committed_line_count`` 同步为全量行数（整块已提交，无未提交尾）；
        位于未提交区（前面仍有开放块）的关闭块保持 0，避免提前进入
        ``committed_lines``（与 live 渲染重复）。

        修复背景：终端 resize 时关闭块只按新宽度 ``wrap`` 旧行——表格框线
        被逐行拆断、单元格跨行（定宽结构无法靠 wrap 重画），历史回答中的
        表格在新宽度下完全错乱。保留源文本的关闭块改用源重渲染，表格/代码
        块随宽度正确重排。

        返回是否成功（源缺失/超限/重渲染异常时 False，调用方保留原状走常规
        ``wrap`` 重排路径）。
        """
        source = self._block_source_for_reflow(block)
        if source is None:
            return False
        rendered = self._render_source_at_width(source, width, closed=True)
        if rendered is None:
            return False
        block.lines, block.preview_lines = rendered
        block.committed_line_count = len(block.lines) if mark_committed else 0
        _release_open_caches(block)
        block._cached_ink_lines = None
        return True

    # ── 前向引用结构的关闭重渲染 ──────────────────────

    def _needs_final_rerender(self, block) -> bool:
        """块源文本是否含「只能在文档末尾才渲染正确」的前向引用结构。

        流式增量渲染在**标记出现时**就已产出该处行（并随增量提交进入
        ``committed_lines``），而这些结构的内容取决于其**之后**的文本：

          - ``[TOC]`` 目录标记：目录内容 = 其之后的全部标题（流式时尚未解析，
            目录恒为空/不完整）；
          - 参考式链接定义 ``[id]: url``：定义通常位于引用之后（引用渲染为
            ``[?id]`` / ``[ref:id]`` 占位）。

        命中时由 ``_rerender_block_from_source`` 用完整源文本整块重渲染，
        使最终渲染与一次性渲染一致（预览/流式期间的中间态不追改）。

        脚注 ``[^id]`` 不需要此机制：编号按首次出现顺序（定义经预扫描先入序）
        在流式期间即正确，文末附录在 ``close()`` 由 ``fn_map`` 生成。

        ``source_truncated``（源文本超上限）时无法重渲染——返回 False 保留
        现状（重渲染会用截断源产出错误内容）。
        """
        from src.tui.app._source_buffer import join_source
        from src.tui.app._forward_ref import needs_final_rerender

        source = join_source(block)
        if not source or block.extra.get("source_truncated"):
            return False
        return needs_final_rerender(source)

    def _rerender_block_from_source(self, block) -> bool:
        """用块的完整源文本整块重渲染并回填（前向引用结构的一致性修复）。

        重渲染产出新行列表 → 回退该块及其后所有块的提交状态
        （``committed_lines`` 从该块偏移截断、各块 ``committed_line_count``
        归零）——调用方随后经 ``commit_block(len(blocks)-1)`` 统一重建，
        保证 ``committed_lines`` 与各块计数一致（新列表对象亦使静态行前缀
        缓存失效，终端重绘该块）。

        Returns:
            是否成功重渲染并回填（失败保留原状，调用方走常规路径）。
        """
        from src.tui.app._source_buffer import join_source

        source = join_source(block)
        if not source:
            return False
        try:
            from src.renderer.ansi import AnsiStreamRenderer
            r = AnsiStreamRenderer(width=max(self.width, 20))
            r.write(source)
            r.close()
            new_lines = list(r.take_lines())
        except Exception:
            _logger.debug("关闭块整块重渲染异常", exc_info=True)
            return False
        if not new_lines:
            return False
        idx = None
        for i, b in enumerate(self.blocks):
            if b is block:
                idx = i
                break
        if idx is None:
            return False
        offset = block.extra.get("_first_committed_offset")
        if isinstance(offset, int) and 0 <= offset <= len(self.committed_lines):
            # 该块已（增量）提交过：从块首偏移截断，其后所有块的提交状态一并
            # 归零重建（否则其 committed_line_count 与实际已提交行不一致 →
            # commit_block 跳过 → 内容丢失）。
            # ★ 生成**新列表对象**（而非原地 del）：StaticLines 的帧前缀缓存以
            #   「committed_lines 列表身份 + 长度」为键——原地删改后重新 append
            #   到相同长度时缓存会误命中旧内容，屏幕保留前向引用重渲染前的行。
            self.committed_lines = self.committed_lines[:offset]
            for later in self.blocks[idx:]:
                later.committed_line_count = 0
                later._cached_ink_lines = None
                _release_open_caches(later)
                later._tool_card_body_cache = None
                later._tool_card_frame_cache = None
                later._tool_card_body_lines_cache = None
                later.extra.pop("_first_committed_offset", None)
                later.extra.pop("_trailer_appended", None)
            self.committed_count = idx
        block.lines = new_lines
        block.committed_line_count = 0
        block._cached_ink_lines = None
        _release_open_caches(block)
        return True

    def _rerender_if_needed(self, block) -> bool:
        """命中前向引用结构时用完整源文本整块重渲染（返回是否已重渲染）。"""
        if not self._needs_final_rerender(block):
            return False
        return self._rerender_block_from_source(block)

    def _finalize_closed_stream_block(self, block) -> None:
        """流式块关闭后的统一收尾：前向引用重渲染 + 未提交尾冻结。

        常规路径仅冻结未提交尾（BUG-21：避免与 committed_lines 各存一份全量
        行）。命中前向引用结构时改为整块重渲染（此时 ``committed_line_count``
        归零，未提交尾 = 全块 → 不预先冻结，由 ``commit_block`` 在提交完成后
        冻结空尾，内存不翻倍）。
        """
        if not self._rerender_if_needed(block):
            block._cached_ink_lines = self._block_to_ink_lines(
                block, block.committed_line_count,
            )
        _release_open_caches(block)

    # ── 流式角色头（已提交头行的 spinner 刷新） ─────────

    def _committed_role_header_offset(self, block):
        """未关闭流式块已提交角色头行在 ``committed_lines`` 的偏移（无则 None）。"""
        if block.kind not in ("content", "reasoning"):
            return None
        if block.committed_line_count <= 0:
            return None
        offset = block.extra.get("_first_committed_offset")
        if not isinstance(offset, int):
            return None
        if not (0 <= offset < len(self.committed_lines)):
            return None
        return offset

    def refresh_streaming_role_headers(self) -> None:
        """刷新流式块已提交角色头的 spinner / 呼吸色（每帧宿主钩子）。

        流式块首次增量提交时角色头行进入 ``committed_lines``（静态 ``▍💬 回答``
        / ``▍💭 思考``），此后 ``ChatView`` 不再走 live 头路径 → 头行冻结，
        流式指示（spinner / 呼吸色）消失。此处按 ``live=True`` 重建头行并与
        已提交行比较，变化时经 ``_replace_committed_line`` 替换（新建 Line +
        列表身份变化，前缀缓存失效重绘）；时间基动效 0.1s 粒度去重。
        """
        if not self.committed_lines:
            return
        width = getattr(self, "width", 0)
        for block in self.blocks:
            if block.closed:
                continue
            offset = self._committed_role_header_offset(block)
            if offset is None:
                continue
            header = _role_header_line(block, width, live=True)
            if header is None:
                continue
            if self.committed_lines[offset] == header:
                continue
            self._replace_committed_line(offset, header)

    def _restore_static_role_header(self, block) -> None:
        """块关闭时把已提交角色头恢复为静态样式（关闭后不再动画）。"""
        offset = self._committed_role_header_offset(block)
        if offset is None:
            return
        header = _role_header_line(block, getattr(self, "width", 0))
        if header is None:
            return
        if self.committed_lines[offset] == header:
            return
        self._replace_committed_line(offset, header)

    # ── 推理/内容通道 ───────────────────────────────

    def ensure_reasoning(self):
        """确保推理通道开启（返回渲染器，None 表示已关闭）。"""
        if self.reasoning_state == ReasoningState.CLOSED:
            return None
        if self.reasoning_renderer is None:
            from src.renderer.ansi import AnsiStreamRenderer
            self.reasoning_renderer = AnsiStreamRenderer(width=self.width)
            self.reasoning_state = ReasoningState.ACTIVE
            self.reasoning_block_index = len(self.blocks)
            self.append_block("reasoning")
        return self.reasoning_renderer

    def flush_reasoning_live(self) -> None:
        """兜底固化开放推理通道已渲染行（思考内容先于进度行上屏）。

        需求背景（2026-08-16 用户需求）：工具参数接收进度行（如
        ``~ Edit 2608t 8.44s``）与思考内容（reasoning 块）在渲染线程中
        同批入队处理时，确保思考内容先固化到块——避免进度行先于思考内容
        上屏。仅当推理通道处于 ACTIVE（开放且有渲染器）且块未关闭时生效；
        无思考内容（渲染器不存在/已关闭）零成本跳过。

        与 ``_do_reasoning`` 每次 flush 语义一致（AnsiStreamRenderer 实时
        渲染、``take_lines`` 消费缓冲）——此处为 ``ParseInfoCmd``（接收
        参数进度行）路径的防御性保障：即使 ReasoningCmd 与 ParseInfoCmd
        同批到达，思考内容也已固化显示。
        """
        rr = self.reasoning_renderer
        if rr is None or self.reasoning_state != ReasoningState.ACTIVE:
            return
        lines = rr.take_lines()
        take_preview = getattr(rr, "take_preview_lines", None)
        preview = take_preview() if callable(take_preview) else []
        idx = self.reasoning_block_index
        if 0 <= idx < len(self.blocks):
            block = self.blocks[idx]
            if lines:
                block.lines.extend(lines)
                self.commit_open_block(block)
            if block.preview_lines is not preview:
                block.preview_lines = preview

    def close_reasoning(self) -> None:
        """关闭推理通道：固化渲染器输出（无分隔线——对齐 Claude Code 消息间仅空行）。"""
        if self.reasoning_state == ReasoningState.CLOSED:
            return
        rr = self.reasoning_renderer
        if rr is not None:
            rr.close()
            lines = rr.take_lines()
            if 0 <= self.reasoning_block_index < len(self.blocks):
                block = self.blocks[self.reasoning_block_index]
                block.lines.extend(lines)
            self.reasoning_renderer = None
        self.reasoning_state = ReasoningState.CLOSED
        # 提交到增量渲染缓存（方向D 步骤15：关闭块冻结行缓存）
        if 0 <= self.reasoning_block_index < len(self.blocks):
            block = self.blocks[self.reasoning_block_index]
            block.closed = True
            block.preview_lines = []  # 闭合：预览由确定行替换，清空
            # ★ 前向引用结构（[TOC] / 参考式链接 / 脚注）：流式增量渲染在标记
            #   出现时即产出且已增量提交，内容取决于其后的文本 → 关闭时用完整
            #   源文本整块重渲染回填（见 ``_finalize_closed_stream_block``）。
            # ★ BUG-21（review 方向）：常规路径仅冻结**未提交尾**
            #   （``committed_line_count`` 起）——修复前全量冻结
            #   ``_block_to_ink_lines(block, 0)``：已增量提交过的行（已在
            #   committed_lines）被重复存为 ink Line → 大响应关闭后内存约
            #   翻倍且不回收。与 ``close_tool_box`` 的未提交尾冻结一致；
            #   ``_block_styled_lines`` 冻结缓存分支已按 ``cache[0:]``
            #   （冻结缓存即未提交部分）返回。
            # ★ BUG-62（review 方向）：reasoning 块**不创建冻结缓存**——
            #   ``_block_styled_lines`` 显式排除 reasoning（冻结 dim 样式与
            #   即时渲染 fg=242 语义不同）→ 创建即死内存；仅释放 open 缓存。
            if block.kind != "reasoning":
                self._finalize_closed_stream_block(block)
            else:
                self._rerender_if_needed(block)
                _release_open_caches(block)  # 冻结后开放缓存不再需要
            # ★ BUG-77（commit 范围）：提交到**块列表末尾**（而非仅本块索引）
            #   ——reasoning 关闭时其后可能存在**已关闭但未提交**的块（如
            #   上一轮遗留的工具卡 / content 流式期间先关闭的工具卡）。修复前
            #   ``commit_block(self.reasoning_block_index)`` 只提交到本块，
            #   其后的已关闭块（tool）被遗留为「未提交」状态：工具卡永远走
            #   live 渲染（ToolCard 每帧重建，无冻结缓存消费）、后续 open 块
            #   增量提交被 BUG-4 连续窗口守卫阻断。``commit_block(len-1)``
            #   从 committed_count 起连续提交**全部已关闭块**，遇未关闭块
            #   （如仍流式的 content）自然停止——语义安全。
            self.commit_block(len(self.blocks) - 1)
            # 关闭后角色头恢复静态（流式期间由 refresh_streaming_role_headers
            # 刷成 spinner/呼吸态；关闭后不得残留动画帧）
            self._restore_static_role_header(block)

    def reopen_reasoning(self) -> None:
        """重新打开推理通道（CLOSED → INACTIVE）。"""
        if self.reasoning_state != ReasoningState.CLOSED:
            return
        self.reasoning_renderer = None
        # ★ 复位块索引：重开后若本轮无推理输出，``close_reasoning`` 不得
        #   回头处理上一轮的已关闭块（旧索引会触发重复冻结/前向引用重渲染）。
        self.reasoning_block_index = -1
        self.reasoning_state = ReasoningState.INACTIVE

    def ensure_content(self):
        """确保内容通道开启（None 表示已关闭）。"""
        if self.content_closed:
            return None
        if self.content_renderer is None:
            from src.renderer.ansi import AnsiStreamRenderer
            self.content_renderer = AnsiStreamRenderer(width=self.width)
            self.content_block_index = len(self.blocks)
            self.append_block("content")
        return self.content_renderer

    def close_content(self) -> None:
        """关闭内容通道：固化渲染器输出。"""
        cr = self.content_renderer
        # ★ 幂等：已关闭且无渲染器（重复 PhaseDone / segment_end 收尾）——
        #   修复前无守卫：会再次进入块收尾（对上一轮已关闭块重复冻结/前向
        #   引用重渲染/提交）。与 ``close_reasoning`` 的 CLOSED 守卫对齐。
        if self.content_closed and cr is None:
            return
        if cr is not None:
            cr.close()
            lines = cr.take_lines()
            if 0 <= self.content_block_index < len(self.blocks):
                self.blocks[self.content_block_index].lines.extend(lines)
            self.content_renderer = None
        self.content_closed = True
        # 提交到增量渲染缓存（方向D 步骤15：关闭块冻结行缓存）
        idx = self.content_block_index
        if 0 <= idx < len(self.blocks):
            block = self.blocks[idx]
            # ★ reopen_content 已复位块索引（-1）；防御：无渲染器且块已关闭
            #   时不再重复收尾（只做连续提交）。
            if cr is not None or not block.closed:
                block.closed = True
                block.preview_lines = []  # 闭合：预览由确定行替换，清空
                # ★ BUG-21（review 方向）：仅冻结未提交尾（同 close_reasoning）——
                #   已增量提交的行不重复存 ink Line（大响应内存不翻倍）。
                # ★ 前向引用结构（[TOC] / 参考式链接 / 脚注）：关闭时用完整源文本
                #   整块重渲染回填（流式增量渲染只见标记处已解析的部分）。
                self._finalize_closed_stream_block(block)
            # ★ BUG-77（commit 范围，同 close_reasoning）：提交到**块列表末尾**
            #   ——content 关闭时其后可能存在**已关闭但未提交**的块（content
            #   流式期间打开并关闭的工具卡——``close_tool_box`` 的
            #   ``commit_block(len-1)`` 被未关闭的 content 挡住）。修复前
            #   ``commit_block(self.content_block_index)`` 只提交 content 自身，
            #   其后的工具卡遗留为「未提交」：永远走 ToolCard live 渲染
            #   （每帧重建，无冻结缓存）、后续 open 块增量提交被 BUG-4 连续
            #   窗口守卫阻断（大回答流式期间无法增量提交 → 全量 live 渲染）。
            #   ``commit_block(len-1)`` 连续提交全部已关闭块，遇未关闭块停止。
            self.commit_block(len(self.blocks) - 1)
            # 关闭后角色头恢复静态（同 close_reasoning）
            self._restore_static_role_header(block)

    def reopen_content(self) -> None:
        """重新打开内容通道（多轮会话新一轮内容前调用）。"""
        if self.content_renderer is not None:
            # ★ 仍有未关闭的内容渲染器（上一轮未收到关闭信号即开新一轮）：
            #   先按正常关闭固化并提交，避免直接丢弃 renderer 导致缓冲残差
            #   丢失、旧块永久停留在 open 状态。
            self.close_content()
        self.content_closed = False
        # ★ 修复（P3）：清理 content_renderer 残留——修复前仅置
        #   content_closed=False，若 close_content 异常路径残留 renderer
        #   （close/take_lines 抛异常中断），ensure_content 因 renderer
        #   非 None 复用旧渲染器（状态错乱/旧流内容混入新一轮）。重开时
        #   统一置 None，ensure_content 按需新建（与 close_content 语义
        #   一致，不破坏正常流程）。
        self.content_renderer = None
        # ★ 复位块索引：重开后若本轮无内容输出，``close_content`` 不得回头
        #   处理上一轮的已关闭块（旧索引会重复冻结/前向引用重渲染/提交）。
        #   新内容到来时 ``ensure_content`` 重新绑定新块索引。
        self.content_block_index = -1

    def finish_stream_render(self) -> None:
        """思考和回答都完成：收尾流式 markdown 渲染（渲染出所有 + 清空流式指示）。

        由主 Agent 消息区的「完成」事件驱动（``PhaseDoneEvent(phase=
        "segment_end")`` → ``PhaseDoneCmd`` → ``apply._do_phase_done``）。
        语义：

          - **渲染出所有**：关闭推理/内容两个流式通道——``renderer.close()``
            刷出解析器残差并把最后一段（无尾换行的行、未闭合块）渲染成行后
            固化到块（``take_lines`` → ``block.lines``）；
          - **清空流式指示**：块标记 ``closed`` 后，未闭合块末尾的流式指示
            spinner（``chat_view._with_stream_indicator`` 的 live content
            分支）与角色头 spinner 帧（``_model_helpers._role_header_runs``
            的 ``not block.closed and live`` 分支）自动回退静态图标。

        幂等：已关闭通道零成本跳过（``close_reasoning`` 自带 CLOSED 守卫；
        content 通道按 ``content_closed`` 守卫），可被收尾事件重复触发，
        也可在思考/回答分阶段关闭（reasoning/content PhaseDone）之后再调用。
        """
        if self.reasoning_state != ReasoningState.CLOSED:
            self.close_reasoning()
        if not self.content_closed:
            self.close_content()

    def flush_open_channels(self) -> None:
        """停止时固化所有开放通道。"""
        try:
            self.close_reasoning()
        except Exception:
            # 非关键降级：停止时通道固化失败不阻断（记录日志）
            _logger.debug("flush_open_channels 关闭推理通道异常", exc_info=True)
        try:
            self.close_content()
        except Exception:
            _logger.debug("flush_open_channels 关闭内容通道异常", exc_info=True)

    def reset_display(self) -> None:
        """清空显示状态（Claude TUI parity 步骤 2.2，供 Ctrl+L 清屏复用）。

        清空聊天块/增量缓存/推理内容通道/subagent 行/进行中工具/解析行/
        反向历史搜索，保留 ``status/input_text/input_cursor/completion``
        （用户输入与状态不丢）。调用方须保证非流式（status.status_active=False）
        时调用，避免丢未提交块。
        """
        self.blocks = []
        self.committed_lines = []
        self.committed_count = 0
        self.reasoning_renderer = None
        self.content_renderer = None
        self.reasoning_state = ReasoningState.INACTIVE
        self.content_closed = False
        self.reasoning_block_index = -1
        self.content_block_index = -1
        self.tool_boxes = {}
        self._tool_id_seq = 0
        self.parse_line = None
        self.subagent_lines = []
        self.active_tool = None
        # ★ P2-2：同步重置反向历史搜索状态——Ctrl+R 搜索激活期间执行
        #   Ctrl+L 清屏//editmsg 重渲染时输入区不再渲染 (reverse-i-search)
        #   覆盖行（修复前 reset_display 未重置 history_search，残留搜索态
        #   导致输入区仍渲染搜索覆盖行）。
        self.history_search = None
        # ★ 轨迹视图状态复位（2026-08-19）：清屏后轨迹记录清空，选中回到
        #   尾部跟随（-1）——避免残留索引指向已清空的记录列表。
        self.trace_selected = -1
        # ★ 2026-08-19（vim 面板浏览状态）：清屏同时复位焦点面板/检查器
        #   滚动与光标（残留 pane/scroll/cursor 指向已清空的记录列表）。
        self.trace_pane = "ledger"
        self.trace_inspector_scroll = 0
        self.trace_inspector_cursor = 0
        # ★ 2026-08-16：清屏同时退出 subagent 轨迹（嵌套视图）——残留 label
        #   指向的 subagent 记录可能已随面板清空（无记录可显示）。
        self.trace_subagent_label = None
        # ★ 2026-12-27（全部 agent 面板）：清屏同时复位面板开关与选中索引
        #   （浏览临时态不跨清屏保留）。
        self.trace_agent_panel = False
        self.trace_agent_selected = 0
        # ★ 2026-08-17（工具列表详情视图）：清屏同时复位工具列表选中索引
        #   （fullscreen 已复位——工具列表视图随清屏退出；选中索引回到 0，
        #   避免残留索引指向已清空的工具 schema 列表）。
        self.trace_tools_selected = 0
        # ★ 2026-08-19（vim 面板浏览状态）：清屏同时复位工具列表焦点面板/
        #   右栏滚动与光标（与 trace_pane 同语义）。
        self.trace_tools_pane = "ledger"
        self.trace_tools_scroll = 0
        self.trace_tools_cursor = 0
        # ★ 2026-08-19（用户需求：树控件空格展开/收缩）：清屏同时复位两处
        #   树折叠集合（折叠状态是「当前选中记录/工具」的临时浏览状态——
        #   与 scroll/cursor 同语义，不跨清屏保留；默认展开所有）。
        self.trace_tree_collapsed = set()
        self.trace_tools_tree_collapsed = set()
        # ★ 2026-08-19（轨迹 Trace vim 搜索）：清屏同时复位搜索状态
        #   （搜索高亮/输入模式不跨清屏保留）。
        self.trace_search_mode = False
        self.trace_search_query = ""
        self.trace_search_pattern = ""
        self.trace_search_side = ""
        self.trace_search_matches = []
        self.trace_search_idx = -1
        # ★ 2026-10-07（轨迹 Trace 增强）：清屏同时复位增强状态——数字前缀
        #   缓冲/待定前缀（浏览临时态）、帮助/统计面板（视图内浮层）、底部
        #   状态提示、搜索大小写与过滤模式（与搜索状态同生命周期）。
        self.trace_count_buffer = ""
        self.trace_pending_prefix = ""
        self.trace_help_open = False
        self.trace_stats_open = False
        self.trace_status_message = ""
        self.trace_search_case = False
        self.trace_search_filter = False
        # ★ 2026-10-07（轨迹 Trace 增强第二批）：清屏同时复位标记/搜索历史/
        #   种类过滤/时间模式/行号/内联展开（与搜索状态同生命周期——浏览
        #   临时态不跨清屏保留）。
        self.trace_marks = {}
        self.trace_search_history = []
        self.trace_search_hist_idx = -1
        self.trace_kind_filter = ""
        self.trace_time_mode = "off"
        self.trace_show_line_numbers = False
        self.trace_raw_text = False
        self.trace_expanded = set()
        # ★ 2026-10-07（轨迹 Trace 增强第三批）：清屏同时复位耗时条开关/
        #   轮次折叠/记录对比/导出范围（与浏览临时态同生命周期）。
        self.trace_show_time_bar = True
        self.trace_collapsed_turns = set()
        self.trace_compare = []
        self.trace_export_scope = "all"
        # ★ 2026-08-17（review 方向 P2）：清屏同时退出模态全屏视图——残留
        #   fullscreen 会让 App 整屏渲染全屏视图组件（如 TraceView），而
        #   blocks 已清空 → 残留渲染空数据全屏界面。与 trace_subagent_label
        #   同语义（全屏态不跨清屏保留）。
        self.fullscreen = ""
        # ★ 2026-08-17（模态底部视图通用机制）：清屏同时退出模态底部视图
        #   （bottom_view 置空）——残留 bottom_view 会让 App 底部区只渲染
        #   底部视图组件（如 UserSelectPopup）而 blocks 已清空；且 user_select
        #   工具轮询 done 期间若清屏，弹窗消失但工具仍在等待（超时兜底）。
        #   与 fullscreen 同语义（底部视图态不跨清屏保留）。
        self.bottom_view = ""
        # ★ 2026-08-19（并发 tab 弹窗）：清屏同时清空用户选择并发队列——
        #   弹窗态不跨清屏保留（与 bottom_view 同语义；user_select 工具轮询
        #   done 期间若清屏，弹窗消失但工具仍在等待，超时兜底）。
        self.user_selects = []
        # ★ 2026-08-20（review P2）：清屏同时重置 ``user_select``（单数兼容
        #   字段）——修复前仅清空并发队列：``model.user_select`` 仍指向清屏
        #   前残留 state（done/action/result 残留，旧代码/测试/命令适配器读取
        #   该字段会读到清屏前终态立即返回旧结果），与「弹窗态不跨清屏保留」
        #   注释意图不一致。**保留 seq**（与 user_select 清理协议同修复——
        #   seq 单调递增保证 App key（us-{seq}）永不重复，清屏后再次打开
        #   UserSelectPopup 强制重挂载，不残留旧选中/旧勾选）。
        prev_us_seq = getattr(self.user_select, "seq", 0)
        self.user_select = UserSelectState(seq=prev_us_seq)
        # ★ 2026-08-18（editmsg 独立协议）：清屏同时重置消息编辑选择弹窗
        #   （与 user_select 同语义——残留 editmsg_select 让 /editmsg 轮询
        #   done 期间弹窗消失，轮询等待空转到超时）。**保留 seq**（与
        #   user_select 清理同修复——seq 单调递增保证 key 唯一，清屏后再次
        #   打开 editmsg 强制重挂载，不残留旧选中）。
        prev_es_seq = getattr(self.editmsg_select, "seq", 0)
        self.editmsg_select = EditMsgSelectState(seq=prev_es_seq)
        # ★ 2026-08-20（config 独立界面）：清屏同时重置配置中心视图状态
        #   （与 fullscreen 同语义——残留 config_view 让 /config 命令轮询
        #   done 期间视图消失，轮询等待空转到超时；fullscreen 已复位使残留
        #   的 visible 状态不会再次渲染 ConfigView）。**保留 seq**（与
        #   user_select 清理同修复——seq 单调递增保证 key 唯一，清屏后再次
        #   打开 config 强制重挂载，不残留旧选中/旧编辑态）。
        prev_cv_seq = getattr(self.config_view, "seq", 0)
        self.config_view = ConfigViewState(seq=prev_cv_seq)
        # ★ 2026-10-04（plugin 独立界面）：清屏同时重置已加载插件视图状态
        #   （与 config_view 同语义——残留 plugin_view 让 /plugin 命令轮询
        #   done 期间视图消失，轮询等待空转到超时）。**保留 seq**（seq 单调
        #   递增保证 key 唯一，清屏后再次打开强制重挂载，不残留旧选中）。
        prev_pv_seq = getattr(self.plugin_view, "seq", 0)
        self.plugin_view = PluginViewState(seq=prev_pv_seq)
        # ★ 模型选择器视图（/models）：清屏同时重置模型视图状态（与
        #   config_view 同语义——残留 model_view 让 /models 命令轮询 done
        #   期间视图消失，轮询等待空转到超时）。**保留 seq**（seq 单调递增
        #   保证 key 唯一，清屏后再次打开强制重挂载，不残留旧选中/旧表单态）。
        prev_mv_seq = getattr(self.model_view, "seq", 0)
        self.model_view = ModelViewState(seq=prev_mv_seq)
        # ★ 2026-10（新增全屏视图批次）：清屏同时重置各视图状态（与
        #   config_view 同语义——残留视图状态让命令轮询 done 期间视图消失，
        #   轮询等待空转到超时）。**保留 seq**（seq 单调递增保证 App key 唯一，
        #   清屏后再次打开强制重挂载，不残留旧选中/旧输入态）。
        for _attr, _cls in (
            ("sessions_view", SessionsViewState),
            ("changes_view", ChangesViewState),
            ("sandbox_view", SandboxStatsViewState),
            ("sandbox_history_view", SandboxHistoryViewState),
            ("sandbox_records_view", SandboxRecordsViewState),
            ("theme_view", ThemeViewState),
            ("skill_view", SkillViewState),
            ("mcp_view", McpViewState),
            ("usage_view", UsageViewState),
            ("search_view", SearchViewState),
            ("keymap_view", KeymapViewState),
            ("notify_view", NotifyViewState),
            ("export_view", ExportViewState),
            ("logs_view", LogsViewState),
        ):
            _prev = getattr(self, _attr, None)
            setattr(self, _attr, _cls(seq=getattr(_prev, "seq", 0)))

    # ── 未声明字段访问告警（可维护性） ──
    # 组件树大量经 ``getattr(model, "字段", 默认)`` 读取状态——拼写错误会静默
    # 取默认值（渲染出空内容/错误布局而非报错），极难定位。AppModel 的全部
    # 状态字段都在 ``__init__`` 显式初始化（跨视图字段见 ``__init__`` 的
    # trace_* / fullscreen / bottom_view 段），因此「公开属性不存在」等价于
    # 拼写错误或忘记初始化——本方法使其在日志中可观测。
    # 语义不变：仍抛 ``AttributeError``（``getattr(..., default)`` 正常回退）。
    # 私有/协议名（``_`` 开头，如 ``hasattr(model, "_ipython_canary...")`` 探测、
    # ``copy``/``pickle`` 的 dunder 查询）不告警，避免噪音。

    def __getattr__(self, name: str):
        """未知属性访问：同名首次 warning 后抛 ``AttributeError``。

        ``getattr(model, 名称, 默认值)`` 在组件/插件中大量用于可选字段探测；
        公开名缺失可能是拼写错误，也可能是可选字段探测。告警按名称去重，
        既保留可观测性又避免同一探测每帧刷屏（修复前每次访问都 warning）。
        """
        if not name.startswith("_"):
            warned = self.__dict__.get("_unknown_attr_warned")
            if warned is None:
                warned = set()
                self.__dict__["_unknown_attr_warned"] = warned
            if name not in warned:
                warned.add(name)
                _logger.warning(
                    "AppModel 访问未声明字段 %r（拼写错误或未在 __init__ 初始化）",
                    name,
                )
        raise AttributeError(name)

    # ── trace_open 兼容别名（2026-08-17 通用化：模态全屏视图） ──
    # 轨迹视图打开 = model.fullscreen == "trace"。property 保持旧字段读写
    # 语义（旧代码/测试 ``model.trace_open = True/False`` 与
    # ``getattr(model, "trace_open", False)`` 均兼容），读写统一映射到
    # fullscreen——轨迹开关不再独立于通用全屏视图状态。

    @property
    def trace_open(self) -> bool:
        """轨迹视图是否打开（``fullscreen == "trace"`` 的兼容别名）。"""
        return self.fullscreen == "trace"

    @trace_open.setter
    def trace_open(self, value: bool) -> None:
        """设置轨迹视图开关（映射到 ``fullscreen``）。

        ★ P3（review）：置 False 时仅当当前全屏视图为 ``"trace"`` 才清空——
        修复前无条件 ``self.fullscreen = ""``，会误关闭其它全屏视图
        （``"config"``/``"trace_tools"`` 等），与通用 fullscreen 机制语义冲突。
        """
        if value:
            self.fullscreen = "trace"
        elif self.fullscreen == "trace":
            self.fullscreen = ""


__all__ = [
    "AppModel",
    "ChatBlock",
    "CompletionState",
    "StatusState",
    "LoopStatusState",
    "HistorySearchState",
    "UserSelectState",
    "EditMsgSelectState",
    "ConfigViewState",
    "PluginViewState",
    "ReasoningState",
    # 兼容面：_model_helpers 常量/辅助 re-export（旧导入路径兼容）
    "_TOOL_INCREMENTAL_THRESHOLD",
    "_BASH_OUTPUT_TAIL_LINES",
    "_TOOL_HEAD_TOOLS",
    "_TOOL_HEAD_LINES",
    "_TOOL_TAIL_TOOLS",
    "_single_line_detail",
    "_role_header_runs",
]
