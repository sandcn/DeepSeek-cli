# TUI / Ink 框架架构

本文描述 `src/tui`（React Ink 风格自研 TUI）的分层、依赖规则与扩展点。
实现细节仍以代码 docstring 为准；本文只固定**结构约定**，供评审与新增代码对照。

## 1. 分层

```
L3  src/app_loop、src/app_init        应用主循环 / 组合根（经 ChatUIConsumer 使用 TUI）
L2  src/tui/app                        AppModel、视图（views）、视图注册表、组件树
L2  src/tui/{_assembly,_consumer,_ink_bridge,pipeline,subagent}
                                       装配、事件消费、兼容桥、消息管道
L1  src/tui/ink                        框架：element / fiber / hooks / reconciler /
                                       layout / paint / renderer / session / terminal / widgets
L0  src/_text_width、src/_ansi_text、src/_compat
    src/tui/_width、src/tui/_ansi_sequences、src/tui/_command_protocol
    src/tui/core/{style,color}         纯数据 / 纯函数 / 协议（零 UI 状态）
```

依赖只允许向下。L1 **不得** import L2 或 `src/{api,core,renderer,tools,config,kernel,plugins}`
与 `src/presentation_data`。

该规则由 `tests/tui/ink/test_layering_contract.py` 可执行地守护（含函数内惰性 import）。

## 2. 数据流

```
输入   InputIO(读字节) → InputDispatcher(解码/分发) → InkSession.update_input
       → hooks input router → 组件 use_input → AppModel 状态变更
命令   RenderCmd（_command_protocol）→ InkSession 优先队列 → APPLY 阶段
       → apply_cmd(model, cmd) → 模型/渲染缓存变更
渲染   render 线程 60Hz → _render_frame_impl（尺寸/ref low/兜底）
       → build_tree → Reconciler（fiber 复用/hooks/effects）
       → layout_tree（flexbox 测量）→ render_frame（绘制）→ InkRenderer（行级 diff 写屏）
```

单帧阶段见 `InkSession.RenderLoopPhase`：
`SIGWINCH → INPUT → FRAME_TICKS → PANELS → SYSTEM_STATS → DRAIN_COMMANDS → APPLY → RENDER`。

## 3. 依赖注入（框架不再知道应用）

`InkSession` 的构造参数即框架的**扩展点**；生产装配在
`src/tui/_assembly_steps.create_framework()` 注入，测试/独立 `render()` 会话走内置兜底。

| 注入项 | 作用 | 未注入时的兜底 |
|---|---|---|
| `width_cache` | 终端尺寸（TTL / 覆盖 / SIGWINCH 联动） | `ink.terminal.TerminalSizeCache` |
| `output_lock` | 与外部写入互斥的渲染锁 | `ink._locks.default_output_lock`（RLock） |
| `sigwinch_processor` / `sigwinch_unregister` | 信号消费 / 注销 | 无信号集成 |
| `blocking_runner` | suspend 回调里的协程桥 | `asyncio.run` |
| `frame_tick_registry` | 每帧驱动的周期任务（`run()`） | 不驱动 |
| `system_stats_probe` | CPU/MEM 采集（`start` / `get_cpu_and_mem`） | 不采集 |
| `command_coalescer` | 同帧相邻增量合并 | 逐条应用 |
| `view_refresh_provider` | 当前模态视图的定时刷新间隔 | 不做定时刷新 |
| `cursor_provider` | 输入区光标定位 | 保持光标隐藏 |
| `input_fiber_finder` | 输入区 fiber 定位 | `ink._fiber_utils.find_input_fiber`（按 `dataInputArea` 标记） |

表现层数据表（边框字符 / UI 默认值 / Spinner 预设 / Badge 度量）经
`ink._data.set_data_provider(presentation_data)` 注入；未注入时用内置兜底表
（`tests/tui/ink/test_layering_contract.py` 校验兜底表与真源同值）。

## 4. 视图约定

- 视图声明在 `src/tui/app/view_registry.py`（`ViewSpec`，点分字符串组件引用，
  可被清单禁用/覆盖）。新增视图 = 注册表加一条 + 组件实现 `use_modal_scope` /
  `use_input`。
- 列表型视图（左列表 + 右详情 + 搜索/帮助/状态行）应使用
  `_list_view.use_list_view()` 推导上下文，避免重复实现状态夹紧、分栏、视口预算与
  右栏 memo（已迁移：notify、mcp；其余视图按同一模式迁移）。
- 模态视图统一用 `_modal_view.use_modal_scope` / `is_modal_close_key` /
  `empty_modal_frame`；不可见时返回零高度占位（保持 fiber 结构稳定）。
- 视图组件的「未打开态」与「打开态」都必须可渲染：
  `tests/tui/app/test_view_registry_render.py` 遍历注册表断言。

## 5. 兼容层

以下模块是**纯 re-export**（迁移调用点后可删）：`src/tui/input.py`、
`src/tui/core/singleton.py`、`src/tui/events/{event_bus,event_types,publish}.py`、
`src/tui/_ink_bridge_compat.py`，以及 `src/tui/_const.py` 的命令协议部分
（真源 `src/tui/_command_protocol.py`）。

新增代码请直接 import 真源；不得在兼容层里加逻辑。

## 6. 变更约束

- 框架内新增 import 必须通过分层契约测试；
- `InkOptions` 默认值须与 `TuiConfig` 一致（同为测试守护）；
- 视图注册表的点分引用只允许指向可 import 的模块属性（元测试守护）；
- 覆盖率门槛随测试补齐分阶段上调（见 `pyproject.toml` 注释）。

## 7. 多会话契约（2026-11-30 更新）

**当前状态：单会话强制。** 表现层数据表、应用侧活跃 consumer、终端写入
仍为进程级单例，两个 InkSession 并存会互相清屏、光标/输入路由串台。因此
`InkSession.start()` 在检测到另一个活跃会话时**显式抛出 `RuntimeError`**
（构造但未 start 的会话、独立 `render()` 会话不受影响）；修复前只记录
warning，静默并存会破坏界面。

- 已隔离：`HookContext`（每个 `Reconciler` 一个）——hooks 状态、focus、
  animation、window size、输入 router 回调；
- 已隔离（2026-10-24）：`ink._data` 表现层数据表——`InkSession(data_provider=...)`
  写入 `HookContext.data_provider`，`_data` 读取时**会话级优先**；
- 未隔离（契约限制）：`src/tui/state/consumer_registry` 的「当前活跃
  consumer」、`TuiConfig`——因此禁止并存。

新增会话级状态时：**必须挂到 `HookContext` 或 `InkSession`**，不得新增模块级
可变全局。测试：`tests/tui/ink/test_hooks_fastpath.py`（上下文切换）、
`tests/tui/ink/test_private_import_baseline.py`（跨层导入）、
`tests/tui/ink/test_session_guards.py`（单会话强制）。

## 7.1 渲染正确性与终端契约（2026-11-30）

- **整屏滚动为默认**：增长/缩短走整屏滚动，滚出屏幕的历史进入终端
  scrollback（可回滚查看）。固定底栏局部滚动（DECSTBM）是可选优化
  （RC `tui_fixed_bottom_rows=true`）——部分终端下滚动区内滚出的行不进入
  scrollback，历史不可回看（`InkRenderer._scroll_grow_reserved` /
  `_insert_shrink_reserved`）。
- **尺寸变化重绘策略**：**宽度变化**走 `reset(full=True)` **整篇全量重写**
  （2026-12-01 用户需求「终端宽度改变全量刷新所有历史消息」）——清屏后按
  新宽度重写全部文档行，历史消息全部重新上屏（超出屏幕高度的行滚入
  scrollback；代价是 scrollback 出现旧/新宽度两份副本）；**高度单独变化**
  （宽度不变）走 `reset(viewport_only=True)`——只写文档末 `height` 行，
  不把整篇历史重复写进 scrollback；CLEAR_MSGS（`/editmsg` 重放）同样走
  `reset(full=True)` 整篇重写（见 `test_clear_msgs_full_repaint.py`、
  `test_width_change_full_repaint.py`、`test_height_only_resize_viewport.py`）。
- **空帧后首帧全量底部锚定**：`full_clear` / `reset(full=False)` 后首帧走
  全量写入（底部对齐），不再走增量平移快路径（修复 Ctrl+L 后底栏悬空）。
- **字符宽度策略**：`tui_ambiguous_width`（`auto`/`1`/`2`）——East Asian
  Ambiguous 字符在部分终端按 2 列渲染；`auto` 按 libc `wcwidth` 探测，
  探测不到时保持 1 列（既有行为）。`tui_vs16_wide`（默认 `false`）——
  `❤️`/`⚠️` 等「基字符 + VS16」在部分终端按 2 列渲染；默认保持 1 列
  （与 jquast/wcwidth / Termux 口径一致）。
- **终端尺寸兜底可观测**：无 TTY / ioctl 不可用时按 80×24 布局，并在首帧
  向 stderr 输出一次性警告（此前完全静默）。
- **写终端互斥**：渲染器所有写终端段与 `OutputConsumer` 直写共用
  `render_lock`（`write_lock` 注入），防外来行插入帧序列中间。

## 8. 帧指标与性能回归（2026-10-24）

- `FrameMetrics`（`ink/_metrics.py`）环形采样 build / reconcile / frame /
  write / total 分段耗时，`render(debug=True)` 输出 P50/P95/max；
- 空闲复用帧把同一 `Frame` 对象再次交给 `InkRenderer.render` 时 **O(1) 短路**
  （不再做整篇 `first_diff_line` 扫描）；测试
  `tests/tui/ink/test_renderer_idle_short_circuit.py` 锁定；
- 性能型测试（`test_frame_budget.py` 等）在 `--cov` 下由
  `tests/conftest.py` 跳过，CI 分两步跑（先无插桩全量，再覆盖率门槛）。

## 9. 布局语义支持矩阵（React Ink / Yoga 子集）

| 能力 | 状态 | 备注 |
|---|---|---|
| `flexDirection` / `justifyContent` / `alignItems` / `alignSelf` | 支持 | `_layout_flex.py` |
| `flexGrow` / `flexShrink` | 支持 | row 超宽收缩 `_shrink_row_children` |
| `width` / `height` / `min*` / `max*` / 百分比 | 支持 | `_layout_sizing.py` |
| `padding` / `margin` / `gap` / `columnGap` / `rowGap` | 支持 | `_container_geometry` |
| `border` / `borderStyle` | 支持 | `_paint_border.py` |
| `position="absolute"` | 支持 | 第二遍布局 `_layout_absolute.py` |
| `aspectRatio` | 支持 | `_apply_aspect_ratio` |
| `flexWrap` | 支持 | row（`_measure_wrap_row_gen`）/ column（`_measure_wrap_column_gen`）；`wrap-reverse` 支持 |
| `alignContent` | 支持 | wrap 行/列分布（flex-start/end/center/space-*/stretch） |
| `flexBasis` | 支持 | 主轴初始尺寸（row 宽 / column 高） |
| `order` | 支持 | 普通流子节点稳定排序（2026-11-30 补齐） |

已知简化（终端文本布局，不影响正确性）：row wrap 行内 `alignItems` 顶对齐
（不做逐行交叉轴偏移）；column wrap 默认 `alignItems="stretch"` 不拉伸
（按内容自然宽）——需要填满列宽时显式 `width`；row wrap 行内
`justifyContent` 不适用（每行独立）。

新增布局特性时：在 `_layout_measure` 的测量契约（`_measure_cache` 键）与
paint 契约（`Line` 宽度）之间必须同时对齐，并补 golden-frame 测试。

## 10. 缓存失效与私有导入

- `Fiber.invalidate_layout_caches()` 是 props 内容变化时的**唯一布局缓存失效
  入口**（由 `Reconciler._set_props` 调用）；新增 fiber 级缓存必须登记到该
  方法或说明为何自带快照校验；
- `src/tui/app`、`src/tui/pipeline` **不得**导入 `src/tui/ink/_*` 私有模块
  （`tests/tui/ink/test_private_import_baseline.py` 断言为 0）；需要的能力
  经 `src.tui.ink` 门面（如 `cmd_name`）或公开模块（`markers`）暴露。

## 11. 兼容层删除里程碑

`src/tui/input.py`、`src/tui/core/singleton.py`、`src/tui/events/*`、
`src/tui/_ink_bridge_compat.py`、`src/tui/_const.py` 的命令协议部分按以下
顺序删除（每步先 `grep` 调用点迁移、再删模块、最后跑分层契约）：

1. `_ink_bridge_compat`（调用点最少）；
2. `events/*`（迁移到 `src/core/events` 真源）；
3. `core/singleton` → 显式实例注入；
4. `input.py` → `_input.Input`；
5. `_const` 命令协议 → `_command_protocol`（保留常量别名一周期后删除）。

兼容层内**不得新增逻辑**；新增代码直接 import 真源。
