---
title: "RFC 3183：Desktop 原生 Agent 发现、状态观测与一键安装管理"
description: "为 PowerContext Desktop 设计本地 Agent 自动发现、版本与健康检测、隔离式验证、自包含一键安装/升级/卸载以及独立启停开关的技术提案。"
---

- Proposal Name: `desktop_native_agent_discovery`
- Start Date: 2026-12-09
- RFC PR: [oceanbase/powercontext#3183](https://github.com/oceanbase/powercontext/pull/3183)
- Tracking Issue: [oceanbase/powercontext#3152](https://github.com/oceanbase/powercontext/issues/3152)

# Summary

本 RFC 提出在 PowerContext Desktop 的**服务与 Agent**（Services & Agents）和**首页**（Home）工作区中，建立一套具备明确安全边界的原生能力架构，用于实现**本地 Agent 自动发现、版本与健康状态观测、隔离式按需检测、自包含一键安装/升级/卸载、独立启用开关以及引导式服务与项目空间绑定**。

Desktop 不在 TypeScript 或 Rust 层重新实现各宿主的配置文件解析逻辑，而是扩展现有的固定独立 Ops 桥接层（`desktop/src-tauri/src/ops_bridge/` -> `powercontext.ops`），通过版本化、只读优先的 Agent 探测与配置契约，直接复用 PowerContext 权威的宿主集成层（`src/powercontext/cli/` 与 `integrations/capabilities.toml`）。

该设计将三类操作严格分层：快速、零子进程的只读文件系统发现与双版本检测（Phase 1，适用于页面加载、本机 Server 停止/离线场景、窗口聚焦刷新与用户手动刷新）；按需触发的单宿主隔离健康检测（避免无关第三方 MCP 超时与孤儿孙进程泄漏）；以及基于 `preflight` -> 用户审批 -> `apply`、依托随包校验插件产物与自包含运行时的零工具链前置一键安装、升级、启停 Switch、定向修复、服务切换与卸载（Phase 2）。Phase 1 与 Phase 2 共同构成本 RFC 的完整交付范围，分两阶段合入以保证评审与验收质量。任何宿主凭据均不得进入 WebView 渲染层、命令行参数、计划 JSON 或诊断导出。

本文档描述设计意图，不代表相关行为已经发布。

# Motivation

1. **Desktop 核心旅程尚未闭环**：`desktop/PRODUCT.md` 将 Desktop 定位为面向普通业务用户的桌面应用，其主管理页即**服务与 Agent**（`desktop/ui/src/app/ServiceAgentWorkspace.tsx`）。但目前 `ConnectAgentDialog`（`desktop/ui/src/app/Overview.tsx`）在发布版中直接返回空列表（`[]`），仅在 Tauri 开发模式中硬编码了 `"Codex"` 占位项。用户在发布版中无法直观获知本机安装了哪些 Agent、是否已安装和启用 PowerContext 插件、插件版本是否落后、指向哪个服务地址，以及集成是否健康。
2. **权威宿主知识已存在于 PowerContext 仓库内**：宿主的安装、传输地址解析、凭据校验、卸载与诊断均已由 `src/powercontext/cli/`（`installation.py`、`native_transport.py`、`authorization.py`、`hosts.py` 及各宿主 Installer）和 `integrations/capabilities.toml` 统一维护。在 Rust 或 TypeScript 层复制解析器必然与 `powercontext setup` / `powercontext doctor` 产生漂移。
3. **当前 CLI 安装链路对普通桌面用户存在明显摩擦**：
   - **强依赖本机 `git` 与实时访问 GitHub**：现有 `powercontext setup` 默认通过 `git clone` 从 GitHub 拉取插件源码，普通用户（尤其 Windows 或受限网络环境）往往未安装 `git` 或无法稳定直连 GitHub。
   - **向用户转嫁插件运行时工具链依赖**：当前部分宿主插件依赖本机 `PATH` 中的第三方工具或解释器（例如 Codex 插件调用 `uv run`，Claude Code 插件调用 `python3`）。面向普通业务用户的桌面端“一键安装”不应把安装 `uv`、`python3` 或 `git` 的负担转嫁给用户，而应通过自包含运行时与随包插件产物实现真正的开箱即用。
   - **安装与启用耦合**：用户日常存在“暂时关闭某个 Agent 的 PowerContext 记忆功能，但不卸载插件和配置”的高频需求，需要将**安装/卸载**与**启用/停用开关（Switch）**清晰解耦。
4. **简单探测存在真实运行风险**：
   - **Desktop 的最小化隔离环境**：打包版 Desktop 启动 Ops 时会执行 `env_clear()` 并仅注入极简系统 `PATH`（`desktop/src-tauri/src/ops_bridge/trust.rs`），且 macOS GUI 应用本身也不会继承交互式 shell 的 `PATH`。仅依赖 `which(<cli>)` 会遗漏通过 Homebrew、npm、pnpm、Cargo 或用户本地目录安装的 Agent。
   - **第三方 MCP 卡死与孤儿孙进程泄漏**：如 [#3085](https://github.com/oceanbase/powercontext/issues/3085) 所记录，未隔离的宿主 CLI 探针（例如 `codex app-server`）会等待用户全局配置中**全部**已启用的第三方 MCP 服务初始化，导致超过 15 秒的超时误报，且仅终止主进程 PID 会导致孙进程挂到 `ppid=1` 下泄漏。
   - **事实分层的诚实原则**：[RFC 1455](1455-desktop-control-center.md) 第 11 节明确要求将声明支持（`integrations/capabilities.toml`）、已安装状态/所有权、启用状态与实时观测验证区分为独立事实，禁止 Rust 层随意重写检测到的配置或通过数文件推断健康度。
   - **工作区动态绑定与全局空间绑定的差异**：绝大多数工作区感知宿主不在本地存储静态全局 `scope_id`，而是按当前工作目录在 Server 端动态解析（例如 PR [#2988](https://github.com/oceanbase/powercontext/pull/2988) 定义的跨宿主 `shared:workspace` 或旧 `<host>:workspace`，未命中时回退至 Server 默认 Scope）。Desktop 必须如实表达该语义，不能为每个 Agent 虚构单一静态空间。

# Guide-level explanation

## 用户在“服务与 Agent”中的体验

当用户打开**服务与 Agent**（或**首页**）时，Desktop 在后台自动巡检本机 Agent 状态，不会阻塞应用启动，也不要求本机 PowerContext Server 处于运行状态。用户也可以随时点击**手动刷新**，立即重新检测各 Agent 的安装状态、版本号与健康度。

### 1. 页面布局：上方精简服务区 + 下方平铺 Agent 卡片网格

为避免将 Agent 深埋在本机/远程服务折叠面板或额外 Tab 下增加点击负担，**服务与 Agent**页面采用扁平清晰的两段式布局：

- **上方精简服务区**：以紧凑卡片/状态条集中管理本机服务启停、模型配置以及已保存的远程服务列表。
- **下方平铺 Agent 卡片网格**：默认仅平铺展示本机已检测到的受支持 Agent 卡片，无需切换 Tab 即可一眼掌握全局状态。
- **底部折叠的未安装宿主区域**：本机未安装的受支持 Agent 默认折叠在页面底部的**“查看全部支持的 Agent”**展开区中，既保持主视图简洁聚焦，又方便用户了解 Desktop 的完整支持范围与官方安装指引。
- **独立的项目空间绑定入口**：将“本地项目目录 -> 记忆空间”绑定（跨所有 Agent 共享的 `shared:workspace`）作为清爽独立的轻量入口统一维护，不干扰单个 Agent 的安装与开关主路径。
- **服务离线时的诚实表达**：当本机 PowerContext Server 被停止时，**服务区**显示“已停止”，已绑定该服务的 Agent 卡片仍如实保留其已安装与启停状态（并附带当前服务已停止的温和提示），绝不将“服务未运行”误报为“Agent 插件损坏”。

### 2. Agent 卡片设计：安装/卸载与 Switch 开关分离

每张 Agent 卡片遵循 `desktop/PRODUCT.md` 的极简与渐进披露原则，将**插件生命周期（安装 / 升级 / 卸载）**与**功能启停（Switch）**严格拆分：

- **本机未安装该 Agent（`not_installed`）**：
  - 状态标示“未检测到本机安装”，不亮起安装按钮，提供简明的官方安装指引或未检测到排查说明。
- **已安装 Agent，未安装 PowerContext 插件（`installed_not_configured`）**：
  - 显示 **安装** 按钮（不显示 Switch 开关）。
  - 仅检查 Desktop 无法替用户自动完成的前置条件（宿主本体已安装、已有可用 PowerContext 服务、现有配置文件可读）；绝不要求普通用户手动去装 `git`、`uv` 或 `python3` 等底层工具链。
- **已安装 PowerContext 插件（`configured` / `disabled` / `needs_repair`）**：
  - **独立 Switch 开关**：控制“当前是否启用 PowerContext 功能”（`已启用` / `已停用`），方便用户临时关闭或重新开启记忆能力而无需卸载重装。首批 4 个 Tier A 宿主（Codex、Claude Code、DSH、MiniMax Code）在 Phase 2 全部提供统一的无损 Switch 体验（其中 DSH 在 Phase 2 补齐基于 `cordis.patch.yml` 的安全启停能力），且由协议 `supported_actions` 显式声明。
  - **独立卸载按钮**：仅撤销 PowerContext 自身写入的宿主文件与插件注册（`installation.remove`），绝不删除 Server 数据、空间、记忆或 Scope 绑定。对于底层暂不支持安全自动卸载的宿主（如 **MiniMax Code**），卡片不提供无效的自动卸载按钮，而是展示清晰文字提示引导用户在 MiniMax Code 内移除。
  - **清晰状态标识（不单靠颜色区分）**：`运行正常`、`已停用`、`需要修复`、`未安装插件`、`配置无法读取`；同时以一行极简摘要展示关联服务（仅在多服务场景突出标注）与双版本信息。
  - **双版本展示与插件一键升级**：
    - 展示 **PowerContext 插件版本**（如 `插件 v1.6.1`，直读本地清单，零子进程开销）与 **Agent 本体版本**（如 `Codex 0.174.0`，优先读取应用包元信息或带短超时内存缓存，手动刷新/健康检测时即时更新）。
    - Desktop 对比当前随包携带的最新插件版本，一旦发现已装插件版本落后，卡片自动呈现轻提示 **`有可用更新 → 更新插件`**，支持一键平滑升级。
  - **特殊宿主体验说明（MiniMax Code）**：MiniMax Code 首批即支持卡片内一键安装配置与启用/停用 Switch 切换；同时卡片内展示简明文字提示，引导用户前往 MiniMax Code 完成首次加载确认或手动移除操作。

### 3. 健康检测分层呈现与定向一键修复

卡片表面保持克制，点击**健康检测**（或异常状态标识）在弹窗内针对单个宿主执行隔离式深度检查（遵循 `docs/zh/development/desktop-interface.md` 第 8.2 节，不改写页面级状态），并逐项列出体检单：

1. 宿主程序存在性与本体版本（含最低兼容版本提醒）
2. PowerContext 插件安装完整性与插件版本
3. 插件启用状态（Switch 状态）
4. 服务地址与凭据健康度（如 `0600` 权限校验、URL 绑定匹配、Hook 与 MCP 地址一致性）
5. 隔离式原生 MCP / Hook 真实加载验证（剥离无关第三方 MCP 条目，排除慢速外部工具干扰）
6. 目标 PowerContext 服务存活与鉴权状态

遇到可自动修复的问题（例如凭据 URL 不匹配、凭据文件权限不安全、插件缓存损坏或插件版本过旧），体检弹窗直接提供**一键修复**按钮，同样先预览变更计划、经用户确认后再执行。

### 4. 极简服务绑定、变更预览与生效提醒（Phase 2）

1. **替 90% 用户省去多余选择**：
   - 若用户仅保存了 **1 个服务**（绝大多数普通用户仅安装本机服务），点击**安装**时默认直接绑定该服务，弹窗一键确认即可完成，无需用户理解“本机服务 vs 远程服务”。
   - 仅当用户同时保存了 **多个服务** 时，安装与卡片设置弹窗才展示服务选择下拉框，卡片上也明确标出当前连接的服务并支持随时切换。
   - 若尚未配置任何可用服务，点击安装前在应用内温和引导先安装本机服务或连接远程服务。
2. **安全透明的预检计划（preflight plan）**：
   - 执行安装、升级、修复、切换服务或卸载前，清晰预览目标宿主、目标服务地址、即将修改的 PowerContext 专属文件/插件（明确承诺保留用户的其他配置与第三方 MCP）、是否从 Desktop 安全存储写入凭据（绝不展示明文凭据），以及若宿主当前指向其他未保存服务（`other_service`）时的显式接管确认。
   - 安装/升级所需的插件包优先直接取自 Desktop 随包或发布清单经 SHA-256 校验分发的本地产物，无需本机安装 `git` 或访问 GitHub。
3. **操作后的重启 / 新会话生效提醒**：
   - 完成安装、升级、Switch 开关切换、修复或服务切换后，若目标宿主不会对已有对话窗口热生效（`requires_host_restart: true`），界面给出直白提示（如“已完成启用，请新开会话或重启 Codex 使配置生效”）。

### 5. Ops 不可用或宿主不在自动化列表时的降级

若 Desktop 运行在未打包 Ops bundle 的环境（例如源码本地开发态），或用户要连接的宿主不在当前已认证的自动化层级中，Desktop 会明确说明自动发现/安装不可用，并保留 `ConnectAgentDialog` 的手动提示词复制方案作为清晰兜底。

# Reference-level explanation

## 1. 整体架构与职责边界

```text
Desktop UI（desktop/ui/src/app/）
  ServiceAgentWorkspace / Overview / AgentCard / AgentHealthDialog / AgentPlanDialog
  - 方案 A 布局：上方精简服务区 + 下方平铺 Agent 卡片网格 + 独立项目空间绑定入口
  - 渲染强类型的发现结果、双版本信息、健康体检单与计划预览
  - 绝不传递 shell 命令、任意文件路径、未白名单化的 host_id 或明文凭据
        |
        v  强类型 Tauri IPC（authorize_window + ts-rs 绑定）
Desktop 原生桥接层（desktop/src-tauri/src/ops_bridge/ + commands.rs）
  - 校验编译期固定的 host_id 白名单与严格 JSON Schema
  - 将只读发现并发通道与控制/变更通道隔离
  - 将规范化后的 configured_endpoint 与 Desktop 已保存的 ProfileView 做关联
  - 独占管理原生审批表（TTL 600s、SHA-256 plan_id）及系统安全存储凭据
        |
        v  stdin/stdout 有界 JSONL（Ops protocol_version: 2）
独立 Ops 生产者（src/powercontext/ops/ -> src/powercontext/cli/）
  - 运行于 Desktop 内置且经 SHA-256 校验的 Ops bundle（resources/ops）
  - 携带/验证离线可用的插件分发包与自包含运行时，不依赖本机 git/GitHub
  - 不依赖本机 Server 已安装（纯远程连接用户开箱可用）
  - Tier 1（agent_discover）：快速、零子进程的文件系统 + 固定候选路径巡检 + 双版本读取
  - Tier 2（agent_verify）：单宿主隔离 CLI/MCP 探针 + 完整进程组回收
  - Phase 2（agent_preflight / agent_apply / status / cancel / resume）：
    直接复用 src/powercontext/cli/ 的 installation、native_transport、authorization 与 publish()
```

### 关键边界规则

1. **单一事实源**：宿主配置布局、传输地址优先级、凭据校验、插件安装/配置/启停/卸载以及 `capabilities.toml` 声明继续由 `src/powercontext/cli/` 与 `integrations/capabilities.toml` 统一维护。`desktop/src-tauri/` 不直接解析具体宿主的配置文件。
2. **与本机 Server 安装解耦**：当前 `src/powercontext/ops/__main__.py` 强制要求 `--target-file` 或 `--catalog-file`。打包版 Desktop 即便在用户尚未安装本机 Server 时，也已经随包携带 `resources/ops` 与 `resources/server/catalog.json`（`ManagedCatalog` 模式，见 `scripts/prepare_desktop_product.py`）。宿主 Agent 操作**必须**能在未安装本机 Server、无数据库准入状态下直接通过已校验的 Ops bundle 运行，同时支持在无 Server catalog 时以 `--host-only` 模式运行，从而原生覆盖仅连接远程服务的 Desktop 用户。
3. **不破坏现有 Ops v1 契约**：既有的本机 Server 操作（`protocol_version: 1` 下的 `inspect`、`config_validate`、`preflight`、`apply`、`resume`、`operation_status`、`cancel`）保持完全不变。Agent 操作在 `protocol_version: 2` 下扩展（`src/powercontext/ops/protocol.py` 同时向后兼容 `protocol_version: 1`），由随包绑定的 Ops 版本统一协商。
4. **离线插件产物与零用户侧工具链前置**：Phase 2 一键安装不得依赖用户本机安装 `git` 或实时克隆 GitHub，必须优先使用经 SHA-256 校验的随包/发布清单插件产物；同时遵循“运行时自包含”原则，不以缺少 `uv`、`python3` 等内部插件运行工具为由阻断普通用户的一键安装（详见第 3.4 节）。

## 2. 宿主认证层级与平台对齐

宿主准入由两份受版本控制的权威清单共同约束：
1. `integrations/capabilities.toml`（声明的可用性、profile 与能力矩阵）
2. Desktop 发布绑定的固定白名单（`desktop/src-tauri/src/ops_bridge/` 与 `src/powercontext/ops/agents.py`）

### Phase 1 & Phase 2 首批认证层级（Tier A）

| `host_id` | 显示名称 | 核心配置位置 | 空间绑定类型 | 启用/停用 Switch 支持 | Phase 2 自动卸载支持 |
| --- | --- | --- | --- | --- | --- |
| `codex` | Codex | `~/.codex`（`CODEX_HOME`）、插件缓存 `.mcp.json`、`credentials.json` | `workspace_dynamic` | 支持（`codex plugin` `enabled` 状态） | 支持（`CodexInstaller.remove`） |
| `claude-code` | Claude Code | `~/.claude`（`CLAUDE_CONFIG_DIR`）、`settings.json`、`credentials.json` | `workspace_dynamic` | 支持（`claude plugin enable/disable`） | 支持（`ClaudeInstaller.remove`） |
| `dsh` | DSH | DSH profile（`web`/`desktop`）配置、`cordis.patch.yml`、`credentials.json` | `workspace_dynamic` | 支持（Phase 2 在 `DshInstaller` 与 `dsh_config.mjs` 补齐基于 `cordis.patch.yml` 的安全启停） | 支持（`DshInstaller.remove`） |
| `minimax` | MiniMax Code | `~/.minimax`（`MINIMAX_DATA_DIR`）、`plugins/powercontext`、`mcp.json` | `workspace_dynamic` | 支持（`mcode plugin enable/disable powercontext@local` 与 `mcp.json` `enabled`） | 暂不支持（无 `remove()`；省略 `"uninstall"`，卡片引导在 MiniMax Code 内移除） |

### 后续渐进扩展层级（Tier B — 逐宿主认证后接入）

`opencode`、`zcode`、`kimi-code`、`pi`、`workbuddy`、`hermes`、`openclaw`。

新增 Tier B 宿主只需补齐其 Tier-1 只读检查器、平台路径规则与脱敏测试，并将 `host_id` 加入白名单，无需修改任何线协议 Schema。不支持安全自动卸载的宿主（`minimax`、`hermes`、`openclaw`，见 `src/powercontext/cli/installation.py`）必须在 `supported_actions` 中省略 `"uninstall"`；不支持无损启停的宿主必须在 `supported_actions` 中省略 `"toggle_enabled"`。

## 3. 两级探测模型、版本解析与自包含安装

### 3.1 安全解决 `PATH` 隔离问题

`desktop/src-tauri/src/ops_bridge/trust.rs` 有意使用 `env_clear()` 并仅提供极简系统 `PATH`（POSIX 为 `/usr/bin:/bin:/usr/sbin:/sbin`；Windows 为 `%SystemRoot%\System32`）。**严禁**通过执行用户交互式登录 shell（`.zshrc`、`.bashrc`、PowerShell profile）来恢复 `PATH`，因为用户 shell 脚本可能卡死、输出污染标准输出或执行不受信任代码。

取而代之，Tier-1 发现与 Tier-2 验证基于 `trust.rs` 传入的可信根目录（`HOME` / `LOCALAPPDATA` / `APPDATA` / `ProgramFiles`），按**平台固定的确定性候选路径**查找可执行文件或桌面应用包：

- **macOS**：`/opt/homebrew/bin`、`/usr/local/bin`、`$HOME/.local/bin`、`$HOME/.npm-global/bin`、`$HOME/.cargo/bin`、`$HOME/.volta/bin`、`$HOME/.bun/bin`、`/Applications/<App>.app`、`$HOME/Applications/<App>.app` 及标准系统 `PATH`。
- **Windows**：`%LOCALAPPDATA%\Programs\*`、`%APPDATA%\npm`、`%LOCALAPPDATA%\Microsoft\WinGet\Links`、`%USERPROFILE%\.local\bin`、`%USERPROFILE%\.cargo\bin`、`%ProgramFiles%\*` 及 `%SystemRoot%\System32`。
- **Linux**：`/usr/local/bin`、`$HOME/.local/bin`、`$HOME/.npm-global/bin`、`$HOME/.cargo/bin`、`$HOME/.bun/bin` 及 `/usr/bin:/bin`。

若某宿主的配置目录已存在（如 `~/.codex`、`~/.claude`）且包含有效的 PowerContext 配置，但未在候选路径找到可执行文件，Tier-1 报告 `install_state: "config_only_cli_not_found"`（而非误报 `not_installed`），同时保留其已配置的端点与状态，并提示自动 CLI 验证需要 CLI 位于标准路径。

### 3.2 Tier 1：快速只读本地发现与双版本读取（`agent_discover`）

核心不变量：
- **严格只读**：零文件写入，不在宿主目录中创建任何临时目录。
- **零第三方进程与零网络请求（常规巡检）**：常规页面加载与聚焦刷新禁止派生宿主 CLI，禁止发起任何外发 HTTP 请求。
- **双版本获取策略**：
  - **`plugin_version` 与 `update_available`**：直接读取本地已安装插件清单（如 `.codex-plugin/plugin.json`、`.claude-plugin/plugin.json`、`package.json`、`.minimax-plugin/plugin.json`），零子进程完成，并与 Desktop 随包携带的 `bundled_plugin_version` 比对计算 `update_available`。
  - **`host_version`**：优先走零子进程元信息读取（macOS 应用包的 `Info.plist`、npm/Node 宿主的邻近 `package.json`、Windows 可执行文件版本资源）；仅在无法通过静态元信息读取且用户显式点击“手动刷新”或单卡“健康检测”时，允许以独立进程组 + `<= 2 s` 短超时执行 `<cli> --version` 并在 Desktop 内存中缓存结果，绝不阻塞页面首屏渲染。
- **单宿主故障隔离**：单个宿主配置损坏、权限异常或存在符号链接风险时，仅该宿主返回 `integration_status: "unreadable_config"` 与稳定 `diagnostic_code`，不影响其他宿主结果。
- **有界文件读取**：所有 JSON/TOML/YAML 配置文件均施加体积上限（`<= 2 MiB`）与普通文件/非符号链接校验（与 `authorization.py` 保持一致）。
- **时延预算**：Tier A 宿主常规巡检总耗时目标 `< 300 ms`，`ops_bridge` 硬截止时间 `5 s`。

### 3.3 Tier 2：按需单宿主隔离健康检测（`agent_verify`）

核心不变量：
- 仅在用户主动点击**健康检测**或作为 Phase 2 `apply` 的最终校验步骤执行，每次仅针对**单个 `host_id`**。
- **进程组隔离与完整回收（直接回应 [#3085](https://github.com/oceanbase/powercontext/issues/3085)）**：
  - 每个宿主 CLI 子进程必须在独立进程组内启动（POSIX 使用 `start_new_session=True`；Windows 使用带 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的 Job Object）。
  - 子探针超时 `10 s`，`agent_verify` 整体桥接硬超时 `20 s`。
  - 无论正常退出、报错、超时还是取消，`finally` 均必须终止**整个进程组 / Job Object**（POSIX 先 SIGTERM、宽限 500 ms 后 SIGKILL；Windows 调用 `TerminateJobObject`），确保零孙进程（如 `git`、`ssh`、第三方 MCP）残留。
- **第三方 MCP 与原生状态隔离**：
  - 对于状态查询会拉起全部已启用 MCP 的宿主（如 `codex app-server`），`agent_verify` 构造 `0700` 权限的临时隔离 `CODEX_HOME`，仅保留 PowerContext 插件元数据与剥离了无关 `[mcp_servers.*]` 表的最小化 `config.toml`，确保无论用户配置了多少慢速外部 MCP，都能在约 2–3 秒内稳定完成 PowerContext 集成验证。
  - 对于 MiniMax Code，复用 `MiniMaxInstaller._native_snapshot()` 在临时快照目录验证本地插件清单与启停状态，不打开或锁住用户真实运行时 SQLite/WAL。
- **禁止泄漏原始输出**：宿主 CLI 的原始 `stdout`/`stderr` 绝不透传至 Desktop IPC，仅允许结构化白名单检查结果、版本号与规范化诊断码跨桥传输。

### 3.4 离线插件分发包与运行时自包含（Phase 2 一键安装基石）

为确保普通桌面用户在无 `git`、无 GitHub 直连、无预装 `uv`/`python3` 的机器上真正做到“点击即装好”，Phase 2 安装链路明确两项架构约束：

1. **随包/发布清单校验分发的插件产物（替代 `git clone`）**：
   - `scripts/produce_managed_resources.py` 与 `scripts/prepare_desktop_product.py` 在构建 Desktop 产品产物时，同步打包当前版本经过构建与 SHA-256 校验的各 Tier A 宿主插件静态目录/归档（例如 `resources/ops/plugins/<host_id>/` 及清单摘要，或在发布清单中声明带 SHA-256 的归档），其中 DSH 插件已包含预构建的 `lib/index.js`、`lib/client.js` 与 `lib/assets/`，MiniMax 插件已包含完整静态清单与 Skill。
   - `PluginSource` 支持直接消费该已校验本地路径（离线可用，零 `git` 依赖），仅在显式开发模式允许使用自定义本地 checkout。
2. **零用户侧运行时工具链前置（纯标准库插件 + Desktop 托管 Python）**：
   - **前置条件边界**：安装前仅检查 Desktop 无法代用户安装的前置项——宿主本体是否已安装、是否存在可用 PowerContext 服务、既有配置文件是否可读。不将缺少 `uv` 或系统 `python3` 作为“请用户自行安装后再试”的阻塞门槛。
   - **Codex 插件去第三方依赖**：将 `integrations/codex/plugins/powercontext/settings.py` 改造为与 `claude_code_settings.py` 一致的纯 Python 标准库 `@dataclass` 实现，彻底移除对 `pydantic-settings`、`typing-extensions` 与 `uv run` 的运行时依赖（既消除 `uv` 前置，又省去 Codex 10 秒 Hook 预算内的 `uv run` 冷启动开销）。
   - **统一绑定 Desktop 托管独立 Python**：打包版 Desktop 已经在 `resources/ops/runtime/` 随包携带经过签名与 SHA-256 校验的独立 Python 运行时（`scripts/prepare_desktop_product.py`）。Desktop 在安装 Codex 与 Claude Code 插件时，将 Hook、`http_headers_helper`、`headersHelper` 与 `statusLine` 的解释器命令统一绑定至 Desktop 私有托管的稳定路径独立 Python 解释器（通过稳定的托管运行时入口路径，或在 Desktop 升级时自动同步刷新指向，确保版本更新不破坏既有插件引用）。由此彻底摆脱用户环境中的 `uv` 与系统 `python3`（同步消除 Windows Store `python3.exe` 占位符与 macOS Xcode CLT 弹窗问题）。

## 4. 状态模型与事实分层

遵循 [RFC 1455](1455-desktop-control-center.md) 第 11 节，每条发现记录将五个正交维度显式拆开：

### 4.1 `install_state`（宿主存在性）

- `not_installed`
- `installed`（找到可执行文件或桌面应用包）
- `config_only_cli_not_found`（找到宿主配置目录，但候选路径未见 CLI）
- `unsupported_on_platform`

### 4.2 `integration_status`（PowerContext 集成状态）

- `not_installed`：宿主未安装且无 PowerContext 配置
- `installed_not_configured`：宿主已存在，未安装 PowerContext 插件/MCP
- `configured`：PowerContext 插件/MCP 已安装且处于**启用状态**，端点可解析（Ops 仅报告 `configured` + `configured_endpoint`；由 Rust 桥接层将其与 Desktop 已保存的 `ProfileView` 关联，映射为 `active_service`、`saved_service` 或 `other_service`，避免 Ops 反向耦合 Desktop 配置）
- `disabled`：PowerContext 插件已安装且配置完整，但当前被用户通过 Switch（或宿主插件管理）主动停用；卡片明确显示“已停用”且 Switch 为关闭态，而非误报为损坏
- `needs_repair`：部分安装、缺失必要 MCP/Hook 配置、Hook 与 MCP 端点不一致、宿主版本低于最低兼容要求，或凭据状态为 `url_mismatch` / `invalid` / `unsafe_permissions`
- `unreadable_config`：配置文件存在但解析失败，或包含不支持的动态语法（`$include`、未展开 `${VAR}`）
- `unsupported_on_platform`：当前操作系统或架构未认证该宿主

### 4.3 `credential_status`（脱敏鉴权健康度）

直接对齐 `powercontext.cli.authorization.AuthorizationStatus`：
- `configured`
- `not_configured`
- `url_mismatch`
- `invalid`
- `unsafe_permissions`
- `not_applicable`（如免鉴权本地回环或不使用持久化凭据文件的宿主）

### 4.4 `binding_scope_kind`（空间绑定模型）

- `none`
- `workspace_dynamic`：由 Server 端 `resolve_scope_binding` 按工作目录动态解析（`session -> shared:workspace -> legacy <host>:workspace -> Server 默认 Scope`，与 PR [#2988](https://github.com/oceanbase/powercontext/pull/2988) 对齐）
- `static_global`：宿主本地持久化了静态/默认 `scope_id`
- `mixed`：同时存在本地默认 `scope_id` 与工作区动态解析
- `unknown`：配置不可读或不受支持

### 4.5 版本、启停与升级元数据

每条宿主发现记录同时携带：
- `plugin_enabled: boolean | null`（未安装插件或不可读时为 `null`）
- `plugin_version: string | null`（本机已安装插件版本）
- `bundled_plugin_version: string | null`（当前 Desktop Ops bundle 携带的目标插件版本）
- `update_available: boolean`（`plugin_version` 存在且落后于 `bundled_plugin_version` 时为 `true`）
- `host_version: string | null`（Agent 本体版本，可按静态元信息或缓存填充）
- `host_guidance_code: string | null`（白名单化的宿主特别提示码，例如 MiniMax Code 的 `"minimax_manage_in_host"`）

### 4.6 Rust 层的 Profile 关联（`desktop/src-tauri/`）

Ops 有意**不读取** Desktop 的 `profiles.json`。由 Rust 原生层基于规范化 URL 源（canonical origin）将 `configured_endpoint` 与已保存的 `ProfileView` 做关联：
- 协议小写（`http`/`https`）、主机名小写、默认端口省略（`http` 省略 `:80`，`https` 省略 `:443`）、去掉末尾斜杠；Ops 输出 `configured_endpoint` 前已去除 `/mcp` 后缀。
- 精确规范源匹配后填充 `matched_profile_ids: Vec<String>` 并设置 `service_relation`：
  - `active_service`：匹配当前激活的 Desktop 服务配置
  - `saved_service`：匹配其他已保存的 Desktop 服务配置
  - `other_service`：有效端点但不匹配任何已保存服务
  - `none`：未配置端点
- **本地回环别名诚实提示**：`http://127.0.0.1:8000` 与 `http://localhost:8000` 不被静默伪装为相同字符串；当宿主与本地服务处于同一协议和端口、仅回环主机名不同时，Rust 标记 `endpoint_match_kind: "loopback_alias"`，UI 可清晰说明主机名差异而不丢失归属。

## 5. 线协议与 Tauri IPC 契约

### 5.1 Ops JSONL 请求与响应（`protocol_version: 2`）

所有消息沿用现有 `protocol.py` 不变量：UTF-8、拒绝重复 JSON 键、`MAX_LINE = 64 KiB`、`MAX_OUTPUT = 1 MiB`、严格 `deny_unknown_fields` 以及白名单错误码。

#### `agent_discover`（Phase 1 — 只读发现与双版本巡检）

请求：
```json
{
  "protocol_version": 2,
  "request_id": "req-01",
  "action": "agent_discover",
  "hosts": ["codex", "claude-code", "dsh", "minimax"],
  "refresh_host_versions": false
}
```
（`hosts` 可选，省略时巡检当前平台已认证的全部白名单宿主；`refresh_host_versions` 默认为 `false`，仅在用户手动刷新时置 `true`，允许在严格 `<= 2 s` 预算内对缺少静态元信息的宿主补齐本体版本号。）

响应：
```json
{
  "protocol_version": 2,
  "request_id": "req-01",
  "type": "result",
  "outcome": "succeeded",
  "schema_version": 1,
  "hosts": [
    {
      "host_id": "codex",
      "display_name": "Codex",
      "declared_availability": "master_only",
      "install_state": "installed",
      "integration_status": "configured",
      "plugin_enabled": true,
      "configured_endpoint": "http://127.0.0.1:8000",
      "allow_insecure_http": false,
      "credential_status": "configured",
      "binding_scope_kind": "workspace_dynamic",
      "configured_scope_id": null,
      "capture_prompts": true,
      "host_version": "0.174.0",
      "plugin_version": "1.6.1",
      "bundled_plugin_version": "1.6.2",
      "update_available": true,
      "host_guidance_code": null,
      "diagnostic_code": null,
      "supported_actions": [
        "verify",
        "toggle_enabled",
        "upgrade",
        "rebind",
        "set_capture",
        "uninstall"
      ]
    }
  ]
}
```

#### `agent_verify`（Phase 1 — 按需隔离健康检测）

请求：
```json
{
  "protocol_version": 2,
  "request_id": "req-02",
  "action": "agent_verify",
  "host_id": "codex",
  "options": {
    "probe_native_mcp": true,
    "probe_server": true
  }
}
```

响应：
```json
{
  "protocol_version": 2,
  "request_id": "req-02",
  "type": "result",
  "outcome": "succeeded",
  "host_id": "codex",
  "host_version": "0.174.0",
  "plugin_version": "1.6.2",
  "verification_status": "verified",
  "checks": [
    { "id": "host_binary", "status": "ok", "code": "host_found" },
    { "id": "plugin", "status": "ok", "code": "plugin_installed" },
    { "id": "plugin_enabled", "status": "ok", "code": "plugin_enabled" },
    { "id": "mcp_configuration", "status": "ok", "code": "mcp_configured" },
    { "id": "authorization", "status": "ok", "code": "credential_valid" },
    { "id": "mcp_tools", "status": "ok", "code": "tools_discovered", "count": 63 },
    { "id": "server_liveness", "status": "ok", "code": "server_live" }
  ],
  "repairable": false,
  "repair_codes": [],
  "diagnostic_code": null
}
```
每项检查只返回**稳定机器码（`code`）**，不透传原始异常文本或 stdout/stderr，由 Desktop 统一本地化为中英文可读文案。当存在可自动修复的异常（如 `url_mismatch`、`unsafe_permissions`、`plugin_damaged`、`plugin_outdated`）时，返回 `repairable: true` 及对应 `repair_codes`，驱动弹窗内的“一键修复”按钮。

#### `agent_preflight` / `agent_apply`（Phase 2 — 计划审批变更）

`agent_preflight` 请求：
```json
{
  "protocol_version": 2,
  "request_id": "req-03",
  "action": "agent_preflight",
  "operation": "agent_connect",
  "host_id": "codex",
  "options": {
    "server_url": "http://127.0.0.1:8000",
    "allow_insecure_http": false,
    "credential_mode": "write_from_profile",
    "capture_prompts": true,
    "enabled": true,
    "scope_id": null
  }
}
```
Phase 2 支持的 `operation` 值：
- `agent_connect`：使用经 SHA-256 校验的随包插件产物与自包含运行时一键安装/启用插件 + 配置传输地址 + 可选凭据与采集设置
- `agent_upgrade`：将已安装插件原地升级至 `bundled_plugin_version`，完整保留现有服务绑定、凭据与用户自定义设置
- `agent_set_enabled`：按 `options.enabled`（`true`/`false`）切换 PowerContext 插件启用/停用状态，不删除插件与配置（仅限 `supported_actions` 含 `"toggle_enabled"` 的宿主）
- `agent_repair`：针对可修复的 `diagnostic_code` 执行定向修复（重签/修复凭据权限、修复受损插件或端点漂移）
- `agent_rebind`：更新现有端点/凭据/采集/空间配置，除非插件损坏否则不重复重装
- `agent_set_capture`：仅更新消息采集开关（仅限声明支持 `set_capture` 的宿主）
- `agent_disconnect`：卸载 PowerContext 专属配置/插件/凭据（`installation.remove`；仅限 `supported_actions` 含 `"uninstall"` 的宿主）

`agent_preflight` 返回规范化 SHA-256 `plan_id`，绑定以下信息：
- `host_id`、`operation`、`options`
- `plugin_artifact_sha256`（涉及安装/升级/修复时绑定所选随包插件产物摘要）
- `before_digest`：目标宿主当前 PowerContext 相关配置文件的 SHA-256 指纹（防止预览到应用之间外部并发编辑导致静默覆盖）
- `effects`：`{ "preserves_unrelated_config": true, "preserves_server_data": true, "requires_host_restart": true, "replaces_existing_endpoint": false }`
- `affected_targets`：白名单化的逻辑变更目标描述（如 `["plugin_registration", "mcp_config", "host_credential_file"]`，以及仅限本机用户预览、导出时剥离的本地路径）
- `existing_endpoint`：当前已配置端点（存在差异时强制 UI 弹出接管确认）

`agent_apply` 严格对齐 `ops_apply`：
- 必须提供 `{ "approval_id", "plan_id" }`，由 `OpsHost` 校验内存审批表（`APPROVAL_TTL = 600s`、一次性消费、绑定指纹一致）。
- 通过 `ops-progress` 发送有界进度事件（`preparing` -> `installing_plugin` -> `configuring_transport` -> `verifying` -> `complete`）。
- 将持久操作状态写入 `PowerContext/Ops/state`，使 `agent_operation_status` / `agent_cancel` / `agent_resume` 完整复用 `ops_bridge` 已验证的恢复模型。

### 5.2 `ops_bridge/wire.rs` 中的 URL 校验调整

现有 `desktop/src-tauri/src/ops_bridge/wire.rs` 中的 `wire::endpoint()` 将本机 Server 端点限制为本地回环 `http://`。而宿主 Agent 合法连接远程 HTTPS 服务（或经显式同意的远程 HTTP 服务）。因此宿主 Agent 协议新增独立的 `agent_endpoint()` 校验器：
- 允许长度不超过 2048 字节的 `https://` 与 `http://` URL，禁止控制字符、`username`/`password`、`query` 与 `fragment`。
- 绝不放宽本机 Server Ops 操作既有的 `wire::endpoint()` 限制。

### 5.3 Tauri IPC 命令（`desktop/src-tauri/src/commands.rs`）

Phase 1：
- `ops_agent_discover(input: AgentDiscoverInput) -> Result<AgentDiscoveryReply, OpsBridgeError>`（支持 `refresh_host_versions: bool` 以区分常规自动巡检与用户手动刷新）
- `ops_agent_verify(input: AgentVerifyInput) -> Result<AgentVerifyReply, OpsBridgeError>`

Phase 2：
- `ops_agent_preflight(input: AgentPreflightInput) -> Result<AgentPreflightReply, OpsBridgeError>`（绑定已保存服务时传入 `host_id`、`operation`、`profile_id` 而非明文 URL/凭据，以及可选 `enabled`、`capture_prompts`、`scope_id`）
- `ops_agent_apply(input: OpsApprovalInput) -> Result<AgentOperationReply, OpsBridgeError>`
- `ops_agent_operation_status(input: OpsStatusInput) -> Result<AgentOperationReply, OpsBridgeError>`
- `ops_agent_cancel(input: OpsCancelInput) -> Result<AgentOperationReply, OpsBridgeError>`
- `ops_agent_resume(input: OpsApprovalInput) -> Result<AgentOperationReply, OpsBridgeError>`

所有命令均校验 `authorize_window(window.label())`，通过 `tauri::async_runtime::spawn_blocking` 执行，并通过 `ts-rs` 生成强类型绑定至 `desktop/ui/src/generated/ipc.ts`。

### 5.4 并发通道与刷新策略

- `OpsHost` 新增独立的**只读发现通道**（最多 2 个并发槽，对并发重复的 `agent_discover` 请求做合并），与现有普通操作通道（4 槽）和控制通道（2 槽，用于 `operation_status`/`cancel`）隔离，避免后台 Agent 巡检阻塞本机服务状态查询或取消操作。
- **轮询、聚焦刷新与手动刷新**（对齐 `docs/zh/development/desktop-interface.md` 第 8.2 节）：
  - 进入**服务与 Agent** / **首页**、窗口重新获得焦点（防抖 >= 10s）以及任意 Phase 2 变更完成后，自动触发 `ops_agent_discover({ refresh_host_versions: false })`。
  - 用户点击**手动刷新**时触发 `ops_agent_discover({ refresh_host_versions: true })`，刷新安装状态、双版本与健康摘要。
  - 严禁在后台定时器或启动阶段自动调用 `ops_agent_verify`。
  - 刷新失败不得清空上一次成功的 Agent 卡片列表；UI 保留原有条目并展示非阻塞的状态异常提示。

## 6. 安全、隐私与凭据交接

1. **渲染层零密钥暴露**：
   - `agent_discover` 与 `agent_verify` 读取 `credentials.json` 仅用于校验权限、格式与 URL 匹配，token 字节绝不离开 `authorization.py`。
   - Phase 2 中当 `credential_mode` 为 `write_from_profile` 时，渲染层只传 `profile_id`。Rust 在验证用户批准的 `plan_id` 与该 Profile 规范化端点完全一致后，从系统安全存储（`desktop/src-tauri/src/credentials.rs`）读取 Bearer token，并通过私有一次性 `0600` 临时文件描述符（或 `PowerContext/Ops` 下读取后立即 unlink 的私有文件句柄）交给 Ops 子进程——**严禁**通过 `argv`、进程可见环境变量、`plan` JSON、`bridge-operations.json` 或日志传递。
2. **随包产物与托管运行时完整性校验**：
   - 随包分发的插件静态文件/归档以及任意托管运行时二进制均纳入发布清单的 SHA-256 校验链，拒绝任何符号链接、路径逃逸或哈希漂移。
3. **原子化写入与保留用户原有配置**：
   - Phase 2 所有文件修改统一复用 `powercontext.cli.installation.publish()` 的备份-替换-回滚机制，确保中途失败自动恢复，且绝不改动用户原有的第三方 MCP、插件与其他宿主设置。
4. **禁止静默接管**：
   - 若 `preflight` 与 `apply` 之间 `before_digest` 发生变化，Ops 以 `plan_stale` 拒绝执行。
   - 若宿主当前指向其他服务（`existing_endpoint != target_endpoint`），`preflight` 置 `replaces_existing_endpoint: true`，UI 必须要求用户显式确认后再调用 `apply`。
5. **诊断导出脱敏**：
   - 会话诊断导出（`session_observations`）仅记录白名单 `host_id`、状态枚举、版本号、规范化错误码与有界耗时，绝不包含宿主机路径、用户名、提示词或凭据。

## 7. 结合指南场景的端到端走查

1. **本机 Server 已停止，Codex 已安装且处于启用态**：
   - UI 调用 `ops_agent_discover`。Ops 读取 `~/.codex/plugins/cache/.../.mcp.json`、插件清单与 `~/.codex/powercontext/credentials.json`，不启动 `codex`，不发 HTTP 请求。
   - Ops 返回 `install_state: "installed"`、`integration_status: "configured"`、`plugin_enabled: true`、`configured_endpoint: "http://127.0.0.1:8000"`、`plugin_version: "1.6.1"`、`bundled_plugin_version: "1.6.2"`、`update_available: true`。
   - Rust 将 `http://127.0.0.1:8000` 与本机服务 Profile 关联（`service_relation: "active_service"`）。
   - UI 上方服务区如实显示“已停止”；下方 Codex 卡片显示 Switch 开启、状态附带“服务已停止”温和提示，并呈现 `有可用更新 → 更新插件` 轻提示与独立的卸载按钮。
2. **Codex 全局启用了 12 个慢速第三方 MCP，用户点击“健康检测”**：
   - UI 调用 `ops_agent_verify({ host_id: "codex", probe_native_mcp: true, probe_server: true })`。
   - Ops 构建仅保留 PowerContext 插件条目的临时隔离 `CODEX_HOME`，并在独立进程组内以 10s 子超时运行 `codex app-server`。
   - 约 2–3 秒返回结构化体检单（`tools_discovered (63)`），并回收整个进程组，零孤儿进程残留。
3. **无 `git`、无 `uv` 的普通电脑一键安装 Codex / Claude Code（Phase 2）**：
   - 用户电脑上仅安装了本机 PowerContext 服务与 Codex，未安装 `git`、`uv` 或系统 `python3`。
   - 用户在 Codex 卡片点击**安装**；因仅存在 1 个本机服务，弹窗默认绑定该服务并跳过多余的服务选择步骤，直接展示 `ops_agent_preflight` 变更预览。
   - 用户确认 -> `ops_agent_apply` 直接从随包经 SHA-256 校验的离线插件产物安装并绑定自包含托管运行时 -> 安装与验证成功 -> 界面提示“已完成安装，请新开会话或重启 Codex 使配置生效”，卡片自动切换为 Switch 开启 + 卸载按钮。
4. **MiniMax Code 一键安装与日常启停（Phase 2）**：
   - 用户点击 MiniMax Code 卡片上的**安装**，Ops 通过离线插件产物完成 `MiniMaxInstaller.install` + `configure`。
   - 安装后用户可通过卡片上的 Switch 直接切换 `enabled` 状态（`agent_set_enabled`）而无需重装；因 MiniMax Code 暂不支持自动卸载，卡片不显示卸载按钮，而是展示文字提示引导用户前往 MiniMax Code 完成插件激活确认或移除。

## 8. 分阶段实现路径与验收标准

Phase 1 与 Phase 2 均属于本 RFC 的完整交付内容，分阶段交付以确保每阶段 PR 范围清晰、可独立验证并尽早为用户提供真实能力。

### Phase 1 — 只读发现、双版本与健康观测、手动刷新及隔离验证

1. **Ops 生产者（`src/powercontext/ops/`）**：
   - 新增 `agents.py`，实现 `codex`、`claude-code`、`dsh`、`minimax` 的 Tier-1 只读发现（含 `disabled` 独立状态、`plugin_version`/`bundled_plugin_version`/`update_available`、`host_version` 零子进程/缓存读取）与 Tier-2 隔离 `agent_verify`（含 [#3085](https://github.com/oceanbase/powercontext/issues/3085) 临时 `CODEX_HOME` 隔离、MiniMax 只读快照验证与进程组/Job Object 清理）。
   - 在 `protocol.py` 与 `__main__.py` 扩展 `protocol_version: 2` 的 `agent_discover`、`agent_verify`，不要求本机 Server 已安装。
2. **Desktop 原生桥接层（`desktop/src-tauri/`）**：
   - 在 `ops_bridge/` 新增 `agent_discover` / `agent_verify` 线协议解析器、`agent_endpoint()` URL 校验、独立只读发现通道与规范化 Profile 关联。
   - 在 `commands.rs` 暴露 `ops_agent_discover`、`ops_agent_verify` 并重新生成 `desktop/ui/src/generated/ipc.ts`。
3. **Desktop 前端（`desktop/ui/src/app/`）**：
   - 按方案 A 将**服务与 Agent**页面升级为“上方精简服务区 + 下方平铺 Agent 卡片网格”，接入真实发现、双版本显示、手动刷新与健康体检弹窗；移除发布版 `agents = []` 限制，在 Phase 2 合入前或 Ops 不可用时保留手动提示词兜底。
   - 补齐中英文文案、WCAG 2.1 AA 键盘/读屏可访问性与非纯色状态指示。
4. **Phase 1 验收标准**：
   - Python 单测与夹具测试：覆盖全部 `integration_status`（含 `disabled`）/ `credential_status` / `binding_scope_kind` 状态、双版本与 `update_available` 判定、损坏配置、符号链接防护、零密钥泄漏及超时后的进程组回收。
   - Rust 单测与 mock helper 测试：覆盖重复 JSON 键拒绝、未知字段拒绝、host 白名单校验、本地回环与 HTTPS 关联、并发通道隔离与超时处理。
   - 前端 Vitest 测试：覆盖方案 A 卡片布局、已启用/已停用/已停止/离线/纯远程/需修复/有可用更新/Ops 不可用状态，以及刷新失败保留旧数据的行为。
   - 真实宿主平台认证：至少在 macOS 与 Windows 上使用真实安装的 Tier A 宿主完成实测验证（并与 mock 测试结果明确区分报告）。

### Phase 2 — 离线自包含一键安装、升级、Switch 启停、定向修复、服务与项目空间绑定

1. **离线插件产物与自包含运行时（`scripts/` + `integrations/` + `src/powercontext/cli/`）**：
   - 在 Desktop 打包流水线中内置 SHA-256 校验的 Tier A 插件产物（彻底摆脱 `git` 与 GitHub 依赖）。
   - 将 Codex 插件的 `settings.py` 改造为纯 Python 标准库实现（移除 `pydantic-settings` / `uv` 依赖），并由 Desktop 在安装 Codex 与 Claude Code 插件时将 Hook / 凭据 helper / `statusLine` 绑定至 Desktop 稳定路径的托管独立 Python 解释器。
   - 在 `DshInstaller` 与 `dsh_config.mjs` 中补齐基于 `cordis.patch.yml` 的安全启用/停用能力（将 `disabled: true` 作为一等公民的停用态无损切换），使首批 4 个 Tier A 宿主全部具备统一的 Switch 开关。
2. **Ops 生产者**：新增 `agent_preflight`、`agent_apply`、`agent_operation_status`、`agent_cancel`、`agent_resume`，支持 `agent_connect`、`agent_upgrade`、`agent_set_enabled`、`agent_repair`、`agent_rebind`、`agent_set_capture`、`agent_disconnect`，复用 `installation.py` + `publish()`、`before_digest` 过期计划守卫与一次性私密凭据交接。
3. **Desktop 原生桥接层**：扩展 `OpsHost` 审批存储与系统安全存储凭据交接（`credentials.rs` -> 私有 fd/临时文件，绝不经过渲染层/argv/plan），以及持久化恢复引用。
4. **Desktop 前端**：
   - 在 Agent 卡片上接入独立的**安装 / 升级 / 卸载**按钮、**启用/停用 Switch** 与 MiniMax Code 引导文案；
   - 实现单服务一键默认绑定与多服务选择器、变更计划预览弹窗、`other_service` 显式接管警告、健康体检弹窗内**一键修复**、操作后重启/新会话生效提醒；
   - 新增清爽独立的**项目空间绑定**入口（调用现有 Server `set_scope_binding` + `shared:workspace`，跨所有 Agent 共享）。
5. **Phase 2 验收标准**：
   - 在无 `git`、无 `uv` 的干净测试环境中验证离线一键安装与升级；
   - 端到端测试验证 Switch 启停不丢失配置、中途失败原子回滚、第三方 MCP/插件保留、并发编辑宿主文件触发 `plan_stale` 拒绝、IPC/日志/状态文件零密钥泄漏，以及真实宿主“安装 -> 健康检测 -> Switch 停用/启用 -> 升级 -> 修复 -> 重绑 -> 卸载”全链路认证。

# Drawbacks

- **Ops 协议面与打包体积扩大**：在保留 `protocol_version: 1` 的同时维护 `protocol_version: 2`，会在 Python 与 Rust 两端增加 Schema 维护成本；随包携带离线插件产物会小幅增加 Desktop 安装包体积（静态插件文件合计在数 MiB 量级，但换来无 `git`/无网依赖的高成功率一键安装）。
- **依赖 Ops bundle 分发**：自动发现与安装依赖随包分发的 `resources/ops`。未配置 `ops-provision.json` 的本地开发态必须显式降级为手动指引或配置开发态 target binding。
- **候选路径启发存在边界**：将 Agent CLI 安装在非常规自定义路径的用户，在未完成配置前可能被识别为 `not_installed`（或配置后识别为 `config_only_cli_not_found`），需手动配置或加入标准路径。
- **上游宿主配置漂移**：第三方 Agent 宿主的配置文件结构、启停机制与插件路径可能随版本演进，Tier-1 只读检查器与 Phase 2 启停适配器需要与 `src/powercontext/cli/` 同步维护。

# Rationale and alternatives

1. **维持现状，仅保留手动提示词复制（`ConnectAgentDialog` 现状）**
   - *未采纳*：发布版中**服务与 Agent**页面核心能力形同虚设，迫使非技术用户手工翻查宿主配置与 CLI 命令以确认连通性，违背 `desktop/PRODUCT.md`。
2. **在 `desktop/src-tauri/` 的 Rust 层直接重写各宿主配置解析器**
   - *未采纳*：会在 Rust 中重复维护 10+ 宿主的复杂配置、插件与地址优先级规则，必然与 `src/powercontext/cli/`（`powercontext doctor` / `powercontext setup`）长期漂移，且 Phase 2 仍无法绕开 Python 安装器。
3. **保留 `git clone` GitHub 并通过前置检测要求用户自行安装 `uv` / `python3`**
   - *未采纳*：对于桌面端普通业务用户，在点击安装前弹窗报错“缺少 `uv` / `git`，请先手动安装”与“一键安装”的产品定位相悖，在 Windows 与企业内网环境下转化率极差。相比之下，Desktop 已随包自带托管 Python 与 `resources/ops`，通过随包校验插件产物与纯标准库插件 + 托管 Python 即可从根源消除这类外部工具链前置。
4. **保留 Codex 插件的 `uv run` 清单并由 Desktop 额外随包携带私有 `uv` 二进制**
   - *未采纳*：虽然可避免修改 Codex 插件的 `settings.py`，但会为 Desktop 安装包增加约 15–30 MiB 的平台二进制体积，无法消除 Codex 10 秒 Hook 超时预算内 `uv run` 的冷启动开销，且仍需单独解决 Claude Code 在干净 Windows/macOS 上缺少系统 `python3` 的问题。将 Codex 插件 `settings.py` 改为纯标准库并统一绑定 Desktop 既有托管 Python，一次解决两家宿主且零额外体积负担。
5. **将“安装/卸载”与“启用/停用”混为单个 Switch，或把 Agent 按服务拆分到不同 Tab**
   - *未采纳*：单个 Switch 无法表达“临时停用但保留插件与配置”，极易误删用户配置；拆成多个 Tab 则增加了查看全部 Agent 状态的额外点击负担。
6. **选定方案 — 固定 Ops 桥接层（`resources/ops`）+ 方案 A 平铺卡片 + 安装/Switch 分离 + 离线自包含运行时**
   - *优势*：与 `src/powercontext/cli/` 及 `integrations/capabilities.toml` 保持单一事实源；打包版 Desktop 无论是否安装本机 Server、无论用户本机是否安装 `git`/`uv`/`python3` 均开箱可用；直接继承已审计的 SHA-256 bundle 校验、计划审批表、有界 JSONL 传输与并发隔离；用户体验清晰直觉。

# Prior art

- **[RFC 1455](1455-desktop-control-center.md)** 确立了独立 Ops helper 边界、显式计划审批模型（`preflight` / `apply` / `operation_status`），以及第 11 节关于区分“声明支持、安装状态与实时观测”的核心原则。
- **PR [#3045](https://github.com/oceanbase/powercontext/pull/3045)** 与 `#2115`/`#2116` 落地了原生 Ops 桥接层（`desktop/src-tauri/src/ops_bridge/`）、SHA-256 固定的 `resources/ops` bundle 供给以及有界 JSONL 协议，本 RFC 在其基础上自然演进。
- **PR [#2988](https://github.com/oceanbase/powercontext/pull/2988)** 定义了跨宿主规范的 `shared:workspace` Scope 绑定机制，直接指导 Desktop 准确建模 `workspace_dynamic` 宿主与独立项目空间绑定入口。
- **Issue [#3085](https://github.com/oceanbase/powercontext/issues/3085)** 复现了 `codex app-server` 因第三方 MCP 超时及泄漏孙进程的真实故障，直接推动了本提案的两级探测与进程组回收不变量设计。

# Unresolved questions

1. **Windows 平台 Phase 1 的首批认证宿主清单与 DSH 多 Profile 形态**：
   - Phase 1 在 Windows 上是否允许按 `integrations/capabilities.toml` 的平台认证标记分宿主启用（未认证平台/宿主组合返回 `unsupported_on_platform`）？
   - 当 DSH 同时存在 `web` 与 `desktop` 两套 profile 时，应聚合为一条 DSH 卡片（提供 profile 切换）还是拆分为两条卡片（`dsh:web`、`dsh:desktop`）？
2. **极简“仅连接”分发包是否保留 `resources/ops`**：当前建议以 `resources/ops` 作为唯一生产者，缺失 `ops-provision.json` 时如实降级至手动提示词兜底。

# Future possibilities

- **Tier B 宿主扩展**：沿用同一 `protocol_version: 2` 契约逐步认证接入 `opencode`、`zcode`、`kimi-code`、`pi`、`workbuddy`、`hermes` 与 `openclaw`。
- **Gateway 模型路由感知**：对支持本地 PowerContext gateway 路由的宿主（如 [RFC 3003](3003-dsh-gateway-model-route.md) 中的 DSH），在卡片与体检单中区分“仅插件提示词采集”与“gateway 完整回合采集”。
- **工作区绑定浏览器**：待 Server 暴露有界 `scope_bindings` 列表接口后，在独立“项目空间绑定”入口中直接展示所有已绑定的本地项目目录列表并支持一键解绑/重绑。
