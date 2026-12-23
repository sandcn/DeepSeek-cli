# DSH MCP ↔ DeepSeek-cli MCP 对照分析

> 范围：只读分析，基于本机已安装的 DeepSeek Harness Desktop `0.3.0-rc.4`（`app.asar` 内
> `@deepseek-ai/dsh-mcp-client`、`dsh-mcp-resources`、`dsh-mcp-manager`、`dsh-cua-mcp`）
> 与当前仓库 `ai-chat 2.2.0` 的 `src/mcp/`、`src/plugins/mcp*.py`、`src/core/commands/_mcp_cmd.py`。
> 未建立真实 MCP 连接，结论均来自源码/README；未修改运行行为。

## 0. 结论摘要

- **DSH 不是“一个 MCP 客户端文件”**，而是 4 个可组合包：
  1. `dsh-mcp-client`：每个服务器一个 Cordis 插件实例，**带监督的连接桥**（SDK 传输 → 工具发现/执行 → 原子注册代 → 指令注入）；
  2. `dsh-mcp-resources`：跨服务器共享的 3 个资源工具（列表/模板/读取）；
  3. `dsh-mcp-manager`：运行时服务器的增删改、启停、`probe`、`restart`、OAuth 授权与状态推送；
  4. `dsh-cua-mcp`：把进程内 CUA 能力通过 `createMcpToolDefinition` 适配成“MCP 形状”的原生工具提供方（不打开真实 MCP 传输）。
- **当前项目是一个单体 MCP 客户端子系统**（`src/mcp/`，约 86 KB 源码）：自实现 JSON-RPC 2.0、stdio / Streamable HTTP / 旧式 SSE 三种传输、配置解析、`McpManager` 全局连接编排、动态 `Func` 工具类、按 SubAgent 类型过滤的权限表、系统提示词章节。
- **覆盖度一句话**：当前项目把 DSH “连接 + 发现 + 调用 + 提示词”的 eager 主路径做通了，并且多出旧式 SSE、可插拔传输注册表、按 agent 类型的 allowlist；但在**生命周期可靠性、工具注册原子性/热同步、命名不变量、作用域隔离、按需加载、资源能力、OAuth/凭据脱敏、schema 校验与图片附件化**上，落后于 DSH 一个架构代际。
- 最大的**正确性风险**有三个：① 工具名哈希基于“清洗后的名字”，有损归一化可能让不同 MCP 身份折叠成同一个公开名；② `tools/list` 重名/超长列表只做局部处理，没有整代原子交换；③ `notifications/tools/list_changed` 只打日志，注册表不会热刷新。

## 1. DSH 的 MCP 实现（0.3.0-rc.4）

安装在 `app.asar/dsh/node_modules/@deepseek-ai/` 下，源码为 `src/*.ts`，运行入口 `lib/index.js`。

### 1.1 `@deepseek-ai/dsh-mcp-client` —— 连接与工具桥

| 关注点 | 实现 |
|---|---|
| 插件形态 | 每个 MCP 服务器一条插件配置（`serverName` 唯一）；effect-scoped 生命周期，卸载时注销工具、释放服务器名保留 |
| 传输 | 官方 `@modelcontextprotocol/client` SDK；`stdio` 与 `streamable-http`；SDK 优先协商 `2026-07-28` 并回退旧版（README.zh.md:28） |
| 配置 | `transport`、`serverName`（`[A-Za-z0-9_-]{1,32}`）、`command/args/env/cwd`、`url/headers`、`toolCallTimeoutMs`(60s)、`startupTimeoutMs`、`closeTimeoutMs`(5s)、`expandTemplates`、`failOnStartupError`、`maxInstructionBytes`(32 KiB)、`reconnect{enabled=true,initialDelayMs=500,maxDelayMs=30000,maxAttempts=10}`、`toolLoading(eager|on-demand)`、`catalogDescriptionMaxLength`(160)、`oauth` |
| 生命周期监督 | `connection.ts`：`startConnection` 维护 client/transport 世代、重连定时器、尝试预算；`generation.ts`：传输归属/取消/待处理工作/关闭确认；`status.ts`：Fiber 键控状态单元；`deadline.ts`：启动/探测/操作/清理预算 |
| 重连 | 断线或 HTTP 会话被拒后，从 500 ms 起指数退避、上限 30 s、连续失败上限 10 次；稳定在线超过 `maxDelayMs` 重置预算；耗尽后**移除工具**并停止；可由 manager `restart` 或重载配置重启 |
| 会话过期 | 服务器以“会话不存在”拒绝的调用没有执行，重连后**重发一次**；重连开始时仍在等待应答的调用直接失败；其它请求按错误码失败 |
| 工具发现 | SDK 聚合分页；服务器未声明 `tools` 能力时按空列表处理而不发请求；**同一 raw name 列出两次 → 整个列表无效，保留旧代**；可先编译 `outputSchema` 校验器 |
| 注册交换 | `syncTools` 两阶段：**Fetch** 构建下一代定义（失败不动旧注册表）→ **Swap** 注销旧代、注册新代；注册冲突则回滚整个尝试、关闭连接并按重连策略处理 |
| 热同步 | 订阅 SDK 的工具列表变化通知（及现代协议订阅），每次重同步走同一条串行队列；失败保留上一代 |
| 命名 | `publicToolName(serverName, rawName)` 纯函数：无损失时原样 `mcp__<server>__<raw>`；只要发生字符替换或 64 字符截断，就追加 `serverName\0rawName` 的 SHA-256 前 12 位 hex；`tools/call` 永远发 raw name |
| 调用 | 每调用 `toolCallTimeoutMs`、可取消（与工具执行的 AbortSignal 组合）；`tools/call` 校验整批结果（MCP schema + 声明的 `outputSchema`，SDK 自校验会被单独区分） |
| 结果规范值 | 成功为 `{ content: JsonValue[], structuredContent? }`；`isError` 抛出 `McpToolError(MCP_TOOL_ERROR)`；其它错误码 `MCP_CONNECTION_CLOSED`、`MCP_TIMEOUT`、`MCP_SERVER_UNAVAILABLE`、`MCP_INVALID_RESULT`、`MCP_UNSUPPORTED_TASK_EXECUTION`、`MCP_REQUEST_FAILED`；本地失败码 `MCP_CREDENTIALS_UNAVAILABLE`、`MCP_CREDENTIAL_NOT_FOUND`、`MCP_INSTRUCTIONS_TOO_LARGE`、`MCP_TOOL_REGISTRATION_FAILED` 等（`diagnostic.ts`） |
| 图片/附件 | 仅接受 png/jpeg/webp/gif 且 canonical base64；整批先校验，存入 attachment store，模型上下文只保留附件引用；模型不支持图片或附件未启用时投影为诊断文本；音频、嵌入资源、资源链接、未知块同样有界诊断文本；`isError` 在图片持久化前抛出 |
| 按需加载 | `toolLoading:on-demand`：不注册该服务器真实工具，只注册 `mcp__<server>__load_tools`，系统提示词给出每个工具的 raw 名 + 描述首行（截断到 `catalogDescriptionMaxLength`）；加载状态**按 agent** 各自持有，子 agent/fork/恢复会话从零开始；重同步时仍提供的已加载工具自动重新注册，其余移除；与加载器同名的服务器工具被忽略并警告 |
| 服务器指令 | 以带服务器归属的字面文本进入系统提示词；UTF-8 字节上限 `maxInstructionBytes`；指令变化/撤回追加 retirement 通知（旧文本保留到压缩）；花括号按字面值 |
| 服务器名/作用域 | `activeServerNames` 按注册作用域（Agent/Preset）隔离；同作用域重名加载失败；独立 agent 作用域可复用同名 |
| 探针/宿主 | `host.ts` 的 `McpClientHost` 校验/挂载/探测/授权；`probe.ts` 一次性连接取身份、列工具、关闭，不注册任何东西 |
| 安全 | stdio 继承 `scrubbedParentEnv()`：删除名称匹配 `/KEY|PASSWORD|SECRET|TOKEN/i` 的变量及所有 `DSH_*`，再合并配置的 `env`（README.zh.md:187、transport.ts:21-23）；`expandTemplates` 支持 `${credential:REF}` 运行时解析；诊断和失败信息把已解析值替换为 `[redacted]`；OAuth access token 同样脱敏 |
| OAuth | Streamable HTTP 专属 `oauth`：稳定凭据键 `mcp-client/<id>`、被动刷新、`waiting-authorization`（missing/expired/binding/rejected/scope）、不自动开浏览器（授权在 manager 显式发起）、除回环外要求 HTTPS/拒绝重定向；`oauth` 与 `Authorization` header 互斥 |
| 输出适配器 | 导出 `createMcpToolDefinition(ctx, options)`：原生提供方（如 `dsh-cua-mcp`）复用同一条规范值/错误/图片投影管线，无需真实 MCP 传输 |

### 1.2 `@deepseek-ai/dsh-mcp-resources`

- 共享工具 `list_mcp_resources`、`list_mcp_resource_templates`、`read_mcp_resource`，**所有已配置服务器共用**，调用参数显式带 `server`。
- 仅在调用方作用域存在 provider 时注册工具；第一个 provider 出现注册 3 个工具，最后一个移除时注销；工具定义与连接状态解耦（连接失败不撤工具）。
- 系统提示词列出可见服务器名（`MCP resource servers` 段落），排序后 JSON 数组。
- MCP SDK 聚合分页；显式 `cursor` 只返回一页；`resources/list`、`resources/templates/list`、`resources/read`；二进制 `blob` 不内联到文本，显示长度；完整 JSON 保留给程序化调用方。
- 没有 MCP prompts 模板支持（mcp-client README 明确不支持）；资源能力是独立子系统，不是每个服务器动态生成工具。

### 1.3 `@deepseek-ai/dsh-mcp-manager`

- 面向 UI/部署的运行时管理器：`config.servers`（可按服务器独立成行）的增删改、`enabled` 启停、`restart`（恢复重连预算耗尽者）、`probe`（不碰活动实例测试配置）、`watch` 状态推送、`ctx.mcpManager` 聚合状态。
- 为每个启用条目挂载一个 `dsh-mcp-client` 实例；其 `startupTimeoutMs` 默认 30 s（manager 层覆盖）。
- 负责显式 OAuth 授权流程（浏览器回调只存在于授权尝试期间、回调页不回显参数）；连接与探测只用已提交授权。

### 1.4 `@deepseek-ai/dsh-cua-mcp`

- 不是客户端，而是**进程内 MCP 形状的工具提供方**：用 `createMcpToolDefinition` 把 CUA 能力注册成与外部 MCP 工具同构的定义，复用规范结果/错误/图片投影。
- 对应当前项目的 `src/tools/bash_opt.py`（截图/窗口输入等内置工具）——当前没有这一“原生工具与 MCP 工具共用规范输出管线”的抽象。

## 2. 当前项目 `src/mcp/` 现状

| 文件 | 职责 | 规模 |
|---|---|---|
| `protocol.py` | JSON-RPC 报文纯函数、常量；客户端协议版本 `2025-06-18`，支持 `2025-03-26`、`2024-11-05` 回退 | 162 行 |
| `config.py` | `mcp_servers` 列表解析/校验/去重；`McpServerConfig`：`name/transport/command/args/env/cwd/url/headers/enabled/agents/timeout(s, 默认30, 上限600)/parallel_safe/description/inherit_env` | 257 行 |
| `transport.py` | `StdioTransport` / `HttpTransport`(Streamable HTTP) / `SseTransport`；自实现读写循环、pending future、HTTP 会话头 `Mcp-Session-Id`、`MCP-Protocol-Version`；`_log_notification` 仅记录（明确注释“当前不热刷新”） | 756 行 |
| `client.py` | 单服务器 `McpClient`：`initialize`、`list_tools`（游标分页，安全上限 100 页）、`call_tool`；`McpToolResult.from_result` 归一化文本/图片/音频/资源链接/嵌入资源/未知块；`structuredContent` 仅在无文本时回退为文本 | 248 行 |
| `tool.py` | `mcp_tool_name`（清洗 `[^0-9a-zA-Z_-]`→`_`、上限 64、SHA-1 前 8 位、`disambiguate` 参数）、`build_mcp_tool_class` 动态生成 `Func` 子类；`execute` 只返回文本（图片作为 `result_blocks` 附加）；描述加 `[MCP:server]` 前缀 | 219 行 |
| `manager.py` | `McpManager` 进程服务单例：`initialize` 顺序连接、失败跳过记 `_errors`；注册工具 / 注销 / `register_tool_policy` 修改 `TOOL_EXCLUSION_MAP`；`call_tool` 路由；`status()`；`build_prompt_section(agent_type)`（工具名 + 服务器 instructions 截断 500 字符）；`/mcp` 视图的“重连全部”调用 `close()+initialize()` | 368 行 |
| `errors.py` | `McpError` / `McpConfigError` / `McpTransportError` / `McpProtocolError(code,data)` | 46 行 |
| `transport_registry.py` | 内置/自定义传输注册表（可经插件 patch/disable/override） | — |
| `src/plugins/mcp.py` | `McpService` 提供 `ctx.mcp`，管理 manager 与 `setup_mcp`/`shutdown_mcp` | — |
| `src/plugins/mcp_transports.py` | 每条内置传输一个插件条目，可被禁用/替换 | — |
| `src/core/commands/_mcp_cmd.py`、`src/tui/app/mcp_view.py` | `/mcp` 全屏视图（状态展示、刷新、`c` 重连全部） | — |

调用链：`src/plugins/app.py:191-195` 启动时 `ctx.consume("mcp").setup_mcp()` → `load_mcp_servers()` → 逐个 `_connect_one`（`connect` + `list_tools`）→ 动态 `Func` 注册进 `ctx.tools.registry` → 模型调用 `_McpToolBase.execute()` → `_runtime.call_tool` → `McpManager.call_tool` → `McpClient.call_tool` → transport。系统提示词由 `src/prompt_builder/builder.py:264-265` 调 `get_mcp_prompt_section(agent_type)`。

## 3. 能力对照矩阵

图例：✅ 已有且语义接近；⚠️ 部分有/实现方式不同；❌ DSH 有、当前没有；➕ 当前有、DSH 没有或形态不同。

| # | 维度 | DSH | 当前项目 | 判定 |
|---|---|---|---|---|
| 1 | 配置形态 | 每服务器一条插件配置；`serverName` 正则约束 + 作用域内唯一 | `mcp_servers` 列表；`name` 只要求非空，同名后者丢弃（`parse_mcp_servers`） | ⚠️ |
| 2 | 配置字段 | `toolCallTimeoutMs/startupTimeoutMs/closeTimeoutMs/reconnect/toolLoading/catalogDescriptionMaxLength/expandTemplates/failOnStartupError/maxInstructionBytes/oauth` | `timeout`（秒，所有请求共享）/`parallel_safe`/`inherit_env`/`agents`/`description`/`enabled` | ⚠️ 命名与语义均需映射 |
| 3 | 传输 | 官方 SDK，`stdio` + `streamable-http`；协商优先 `2026-07-28` | 自实现，`stdio` + `http`(streamable) + `sse`(旧式)；固定 `2025-06-18` 首选、旧版回退 | ⚠️ 当前多 SSE；协议实现自维护风险高 |
| 4 | 可插拔传输 | 无（配置 union 固定）；靠 Cordis patch | `transport_registry` 插件化，可禁用/替换/注册自定义传输 | ➕ |
| 5 | stdio 环境 | 始终以“清洗后的父环境”为底：删 `/KEY\|PASSWORD\|SECRET\|TOKEN/i` 与 `DSH_*`，再叠加 `env` | 默认白名单基础变量；`inherit_env:true` 可继承全部 `os.environ`；`env` 覆盖 | ⚠️ 默认更严；`inherit_env` 是逃生门，若打开等于全量泄露面 |
| 6 | 工具名 | 纯函数、恒稳定；有损归一化时追加 `serverName\0rawName` 的 SHA-256 12 hex；原始名永远上 wire | 清洗后在 64 内直接用；否则/显式 disambiguate 时追加**清洗后全名**的 SHA-1 8 hex，截断时 server/tool 各分一半预算 | ❌ 有碰撞风险（`a.b` 与 `a_b` 清洗后同名→同一哈希），且冲突时才改名的结果依赖注册表状态 |
| 7 | 发现分页 | SDK 负责聚合/上限；capabilities 判断；重复 raw 名整单拒绝 | 手动 cursor 循环，100 页上限；**不检查 capabilities**；不检查重复；`outputSchema` 被忽略 | ⚠️/❌ |
| 8 | 注册同步 | 两阶段 Fetch→Swap 原子交换；失败保留旧代；冲突整体回滚并关连接 | 逐个 `build_mcp_tool_class` + `register`；冲突只对该工具尝试加哈希；中途失败会留下部分已注册工具 | ❌ |
| 9 | 列表变更通知 | 订阅并在串行队列中重同步 | `_log_notification` 只 info 日志（注释明说不热刷新） | ❌ |
| 10 | 重连 | 默认开启，指数退避 500ms→30s、10 次，稳定运行 `maxDelayMs` 重置预算；耗尽注销工具；HTTP 会话被拒重发一次 | 无自动重连；启动失败的 server 被跳过且 `_errors` 记录；`/mcp` 可手动“重连全部”（close+initialize 全部） | ❌（手动重连 ✅） |
| 11 | 超时与关闭 | 调用超时 60s、启动预算可选、关闭预算 5s、有截止器与关闭确认/清理结果 | 一个 `timeout` 默认 30s 覆盖所有请求（最大 600s）；无启动/关闭预算、无清理确认 | ⚠️/❌ |
| 12 | 取消 | 每次调用联合 AbortSignal；可中断在途请求 | 无显式取消参数或协议级 `notifications/cancelled`；仅依赖 asyncio 任务取消传播（stdio 的 `wait_for`/future、HTTP 的 httpx 流）；无每调用独立取消信号 | ⚠️ |
| 13 | 错误模型 | 细分 error code + 原因链 + 本地错误类；`isError` 抛出错误 | 4 个异常类；`isError` 只是文本前缀 `(MCP 工具执行失败: ...)`；`McpProtocolError.code` 保留 JSON-RPC code | ⚠️ |
| 14 | 结构化结果 | `structuredContent` 与完整 `content` 保留为规范值；按声明的 `outputSchema` 校验（Ajv），违反 → `MCP_INVALID_RESULT` | `McpToolResult.structured` 保存但 `execute()` 返回纯文本；不校验 `outputSchema`；`structuredContent` 仅在 `content` 为空时才拼成文本 | ⚠️/❌ |
| 15 | 图片 | 仅 png/jpeg/webp/gif + canonical base64；整批校验 → attachment store → 上下文只存引用；`isError` 先报错再持久化；**按内容块原顺序**与文本一起投影；不支持时给诊断文本 | 任意 `mimeType`、任意 base64，32 MiB base64 上限内直接变 `image_url` data URI 返回；仅当模型多模态判定通过才附 blocks；**所有图片统一追加在一个文本块之后**（丢失图文交错顺序）；先收集图片后判 `isError` | ⚠️ |
| 16 | 其它内容块 | 音频/嵌入资源 → 有界诊断文本；资源链接显示名称与 URI；未知块诊断 | 类似占位；嵌入资源**有 text 会内联文本**；未知块 `json.dumps(...)[:500]` | ⚠️ |
| 17 | 服务器指令 | 归属化系统提示词段落；32 KiB UTF-8 字节上限；变化/撤回产生 retirement 通知 | 拼进 `## MCP 外部工具` 章节的 `- 服务器说明:` 行，截断到 500 **字符**；无上限校验、无变更通知 | ⚠️ |
| 18 | 按需加载 | `toolLoading:on-demand` + `load_tools` + 每 agent 已加载集 + 描述首行目录 | 无，全部 eager 注册 | ❌ |
| 19 | 作用域/可见性 | 注册作用域（Agent/Preset）隔离；agent 作用域可复用同名；按 agent 的加载状态 | 全局 `ToolRegistry` + 通过 `TOOL_EXCLUSION_MAP` 按 agent 类型增删排除项；默认允许子 agent 类型仅 `execute`（主 Agent 全部可见） | ⚠️ 机制不同，全局可变集合有共享状态风险 |
| 20 | 资源能力 | `dsh-mcp-resources` 三个共享工具 + provider 作用域 + server 名提示词 | 无（`capabilities` 仅声明 `tools`） | ❌ |
| 21 | MCP prompts | 不支持 | 不支持 | ✅（一致） |
| 22 | 凭据模板 | `expandTemplates` + `${credential:REF}`；模板保留原始值；解析值出现在诊断/失败/`isError` 文本时脱敏（含轮换前旧值及 URL 编码形式），成功结果不脱敏 | 无模板展开；`headers` 示例只是普通字符串；README 明确提醒明文 | ❌ |
| 23 | OAuth | 完整被动令牌/刷新/等待授权状态/显式浏览器授权/HTTPS 与重定向约束 | 无；用户自己往 headers 塞明文 token | ❌ |
| 24 | 运行时管理 | manager：增删改/启停/probe/restart/watch、HMR 原位重载、就地替换连接（旧连接关闭确认后才替换） | 启动时一次性加载；`/mcp` 只读状态 + 全量手动重连；配置改动需重启/手动重连；无 probe/restart 单服务器 | ⚠️/❌ |
| 25 | 状态可观测 | 状态单元保留最终清理结果、重连进度日志、授权原因、probe 结果、`closeConfirmed` | `status()`：connected/tools/error/agents；`/mcp` 视图；日志 | ⚠️ |
| 26 | 原生工具适配 | `createMcpToolDefinition` 导出，CUA 原生提供方与 MCP 工具共用规范结果/错误/图片管线 | `Func` 动态子类专供 MCP；内置工具另有自己的输出约定（如 `(` 前缀表示失败） | ⚠️ 可复用性差 |
| 27 | 测试 | 各包独立测试（安装包未随附） | `tests/` 下**没有任何 MCP 测试文件**，无 `mcp_servers` 引用 | ❌ |

## 4. 文件 / 函数级落点映射

| DSH 源文件 / 关键符号 | 当前项目对应 | 说明 |
|---|---|---|
| `dsh-mcp-client/src/index.ts`：`Config` union、`apply`、`activeServerNames` | `src/mcp/config.py`：`McpServerConfig/parse_server/parse_mcp_servers`；`src/plugins/mcp.py`：`McpService.setup_mcp` | DSH 每服务器一实例；当前单 manager 持有全部配置 |
| `config.ts`：`StdioSchema`/`StreamableHttpSchema`/`ReconnectSchema` | `McpServerConfig` 字段 + `_as_timeout`/`parse_server` | 需要新增配置字段与校验（毫秒 vs 秒，注意兼容） |
| `transport.ts`：`createTransport`、`buildChildEnv` | `transport.py`：`create_transport`、`_child_env`；`transport_registry.py`；`plugins/mcp_transports.py` | 可保留自研传输，但需在 `_BaseTransport` 上补取消/关闭确认/超时预算 |
| `tools.ts`：`publicToolName` | `tool.py`：`sanitize_identifier`/`mcp_tool_name` | 改成纯函数 + SHA-256(server\0raw) 12 hex；校验 `serverName` 模式 |
| `tools.ts`：`syncTools`、`McpToolRegistrationError`、`McpSessionRefused`、`McpCallRecovery` | `manager.py`：`_connect_one` 的注册循环 | 抽出“发现→构建→原子 swap→回滚”；`tool.py` 只负责定义 |
| `tools.ts`：`send` / 结果校验 / 图片投影（第 226 行起） | `client.py`：`McpClient.call_tool`/`McpToolResult.from_result`；`tool.py`：`_McpToolBase.execute` | 规范结果应与模型可见文本分离 |
| `connection.ts`：`startConnection`、`resolveReconnectPolicy`、`RECONNECT_DEFAULTS`、`DEFAULT_MAX_INSTRUCTION_BYTES` | `manager.py`：`initialize/_teardown_locked/_connect_one/close` | 需要新增 supervisor 层（新文件如 `src/mcp/supervisor.py`）或扩展 manager |
| `generation.ts`：`McpGeneration` | 无 | 传输代际归属、取消、关闭确认 |
| `tool-loading.ts`：`McpToolLoader`、`LOADER_RAW_NAME`、`catalog()` | 无（`manager.build_prompt_section` 需扩展或替换） | 新文件 `src/mcp/tool_loading.py`；需要 agent 级作用域概念 |
| `server-context.ts`：`registerServerContext` | `manager.build_prompt_section`（instructions 行） | 指令本应归属连接代，进入系统提示词并支持 retirement |
| `status.ts`、`deadline.ts`、`probe.ts`、`host.ts` | `manager.status()`；`_mcp_cmd.py` 视图 | 新状态模型与 probe；manager 包对应 `src/mcp/manager.py` + `/mcp` 视图 |
| `diagnostic.ts`：`McpLocalError/McpToolError` 及各 code | `errors.py`：4 个异常类 | 扩展错误码/原因链/脱敏输出 |
| `templates.ts`、`credentials.ts`、`oauth.ts`、`oauth-credentials.ts`、`oauth-options.ts` | 无 | 凭据模板、OAuth 属于新增子系统，不依赖 MCP 核心传输 |
| `dsh-mcp-resources/src/index.ts`：`McpResourceRuntime`；`tools.ts`：`registerResourceTools`；`render.ts` | 无 | 新增 `src/mcp/resources.py`（3 工具）与 provider 注册；`protocol.py` 增加 `resources/*` 方法 |
| `dsh-mcp-manager/src/*` | `manager.py` + `tui/app/mcp_view.py` + `_mcp_cmd.py` + `plugins/mcp.py` | 运行时可管理性（单服务器 restart/probe） |
| `dsh-cua-mcp/src/*` | `src/tools/bash_opt.py`、`src/tools/_screenshot/*`、`src/tools/_window_input/*`、`tools/base.py::Func/ToolMetadata` | 抽象原生工具可复用的“MCP 形状定义/结果管线” |

## 5. 差距分级（按建议处理顺序）

### P0 —— 正确性 / 可预期性（改动小、收益大）

1. **命名不变量**：`publicToolName` 改为对 `(serverName, rawName)` 的纯函数；有损归一化时用 `sha256(serverName + "\0" + rawName)` 前 12 hex；校验 `serverName`；去掉“发现冲突才加哈希”的路径依赖。
2. **发现校验 + 原子代交换**：`tools/list` 出现重复 raw 名即整单拒绝并保留旧注册；先构建全部新工具定义再切换注册；任何注册失败回滚整代（当前逐条注册可能留下半套）。
3. **`notifications/tools/list_changed` 真正触发重同步**（即使底层 transport 暂不支持订阅，也应在 `_log_notification` 处把事件交给 manager 的串行同步队列）。
4. **错误码化结果**：`isError` 不再仅靠中文文本前缀；引入稳定 error code（至少 `MCP_TOOL_ERROR`、`MCP_TIMEOUT`、`MCP_SERVER_UNAVAILABLE`、`MCP_INVALID_RESULT`、`MCP_REQUEST_FAILED`、`MCP_CONNECTION_CLOSED`），便于上层策略/审计。
5. **为 `src/mcp/` 建立测试**（目前零覆盖）：命名、重复列表、原子回滚、notifications、超时、环境清洗、结果归一化。

### P1 —— 生命周期可靠性与安全

6. **连接监督器**：自动重连（指数退避/预算/稳定期重置）、断线期间保留最后已知工具但调用失败、预算耗尽注销工具、`/mcp` 单服务器 `restart`、`closeTimeoutMs`、`startupTimeoutMs`、`failOnStartupError`（或等价配置项）。
7. **HTTP 会话恢复**：识别“会话过期”拒绝 → 重连后重发一次；在途调用按错误码失败；不可把已执行但响应丢失的情况当作“未执行”。
8. **取消传播**：工具执行接收取消信号并传给 transport pending future；关闭时取消/结算在途请求。
9. **凭据模板 + 脱敏**：`${credential:REF}` 运行时解析（至少从进程环境读取），诊断/失败文本/`isError` 文本脱敏；`Authorization` 与 OAuth 互斥。
10. **OAuth**（如需要公网 Streamable HTTP）：可先做“静态 token + 401 → waiting-authorization 状态 + 脱敏”，再评估浏览器授权。

### P2 —— 能力补齐

11. **按需加载**：`toolLoading: on-demand` + `mcp__<server>__load_tools` + 每 agent 已加载集 + 目录段落（可用现有 `TOOL_EXCLUSION_MAP`/agent 结构做过渡，但目标是作用域化）。
12. **MCP 资源**：3 个共享工具 + `resources/*` 协议方法 + 服务器名单提示词 + 分页/cursor。
13. **输出完整性**：`outputSchema` 校验（可先做 JSON Shape 基本校验）、`structuredContent` 在模型可见结果/程序化结果的保留、原生提供方适配器共用结果管线。
14. **图片/附件**：白名单 mime、canonical base64 校验、整批先校验后持久化、`isError` 优先、附件引用而非内联 base64、取消/不支持模型的诊断文本。
15. **指令与提示词生命周期**：按连接代发布 instructions（字节上限 32 KiB），变化/撤回 retirement 提示；区分“连接可用”与“工具注册可用”。

### P3 —— 架构演进（与上面的改造交织）

16. **作用域化**：从全局 `ToolRegistry + TOOL_EXCLUSION_MAP` 改为 per-server/per-agent 注册作用域；`agents` 配置若要保留，作为兼容层映射到作用域可见性。
17. **运行时管理器**：单服务器 `probe`/`restart`/启停/原位重载；`/mcp` 视图从“全量重连”升级为逐服务器操作；配置变更无需重启进程。
18. **原生工具 MCP 化抽象**：参考 `createMcpToolDefinition`，统一内置工具的规范结果/错误/图片投影，减少 `(` 文本约定与 MCP 占位文本两套体系。

## 6. 如果要做“对齐改造”，建议拆成 3 个 PR

| PR | 内容 | 验收 |
|---|---|---|
| PR-1 命名/发现/同步/错误码 | P0 的 1–4 + 对应单测；配置新增 `reconnect`、`startupTimeoutMs`、`closeTimeoutMs`、`toolLoading` 等**先解析不启用** | 新测试覆盖：身份哈希稳定且不同身份不折叠；重复工具列表整单拒绝保留旧代；list_changed 触发重同步；注册冲突回滚 |
| PR-2 连接监督 | P1 的 6–8：监督器/重连/会话恢复/取消/超时预算 | 假 MCP server 子进程崩溃→自动重连；连续失败达上限→注销并停止；初始化/关闭预算生效；取消在途调用返回稳定错误 |
| PR-3 凭据 + 资源 + 按需加载 | P1 的 9–10（最小脱敏+模板）、P2 的 11–15 | `${credential:...}` 解析且失败信息不含明文；on-demand 只注册 loader；资源三工具在作用域内可见/不可见正确；图片校验与附件化 |

兼容性注意：当前公开配置是 `mcp_servers` 列表 + `name` + `timeout`（秒）+ `agents`/`inherit_env`，且 README 与用户配置依赖它。DSH 的字段名（`serverName`、`toolCallTimeoutMs` 等）不宜直接替换为破坏性改名；建议采用别名/新字段 + 迁移期同时支持，默认值保持当前行为，除非明确选择“对齐 DSH 默认”。

## 7. DSH 也没有 / 当前项目反而多出的点

- DSH `dsh-mcp-client` 只声明两种传输；旧式 HTTP+SSE 在当前项目有，DSH 没有 → 保留为兼容优势。
- 当前项目的 `transport_registry` + 插件化传输条目，DSH 没有等价物（DSH 用 Cordis patch/HMR 替换插件）。
- 当前项目 `agents` allowlist、`parallel_safe`、`inherit_env` 是 DSH 没有的配置字段（DSH 通过注册作用域与工具 `isConcurrencySafe` 表达）。
- DSH 不支持 MCP prompts 模板与 tasks 执行（明确错误码 `MCP_UNSUPPORTED_TASK_EXECUTION`），当前项目也没有 → 两者一致，不必补。

## 8. 未验证与边界

- 以上 DSH 行为来自 `0.3.0-rc.4` 安装包的 README.zh.md 与 `src/*.ts`，未读 `lib` 编译产物，也未对真实服务器实测重连/OAuth/图片持久化。
- 行号引用以安装时版本为准（`dsh-mcp-client/README.zh.md`、`src/index.ts`、`src/config.ts`、`src/transport.ts`、`src/tools.ts`、`src/connection.ts`、`src/tool-loading.ts`；`dsh-mcp-resources/src/index.ts`、`tools.ts`；`dsh-mcp-manager/README.zh.md`）。
- 当前项目侧只读了 `src/mcp/`、相关插件/命令/视图与测试清单，未运行现有测试。
