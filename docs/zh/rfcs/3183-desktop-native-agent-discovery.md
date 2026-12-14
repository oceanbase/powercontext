---
title: "RFC 3183：Desktop 原生 Agent 发现、状态观测与一键安装管理"
description: "为 PowerContext Desktop 设计本地 Agent 自动发现、版本与健康检测、隔离式验证、自包含一键安装/升级/卸载以及独立启停开关的技术提案。"
---

- Proposal Name: `desktop_native_agent_discovery`
- Start Date: 2026-12-09
- RFC PR: [oceanbase/powercontext#3183](https://github.com/oceanbase/powercontext/pull/3183)
- Tracking Issue: [oceanbase/powercontext#3152](https://github.com/oceanbase/powercontext/issues/3152)

# Summary

用户在 **服务与 Agent** 或 **首页** 可以看到哪些 Agent 已接入 PowerContext、哪些有可确认的记忆使用记录，以及下一步可以做什么。首批覆盖 Codex 和 MiniMax Code。

Desktop 通过现有的固定版本 Ops 桥接层调用 Python。CLI 和 Ops 共享一个内部模块，负责定位宿主配置、核对所有权并判断哪些操作可以安全执行。同一份配置即使由多个客户端使用，也只管理一次。

Phase 1 提供离线只读发现、版本信息和按需隔离验证。Phase 2 通过 `preflight` → 用户批准 → `apply` 提供自包含安装、升级、启停、修复、服务切换和受支持的卸载。用户无需安装额外工具链。宿主凭据不得进入 WebView、命令行参数、计划或诊断导出。两阶段均可独立验收，无需新增常驻服务。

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

打开**服务与 Agent**或**首页**时，Desktop 在后台只读检查本机配置，无需启动本机 Server。**刷新**重新读取配置与版本。只有用户主动发起健康检测或完成变更时，Desktop 才执行隔离验证。

### 1. 页面布局：上方精简服务区 + 下方平铺 Agent 卡片网格

为避免将 Agent 深埋在本机/远程服务折叠面板或额外 Tab 下增加点击负担，**服务与 Agent**页面采用扁平清晰的两段式布局：

- **上方精简服务区**：以紧凑卡片/状态条集中管理本机服务启停、模型配置以及已保存的远程服务列表。
- **下方平铺 Agent 卡片网格**：默认仅平铺展示本机已检测到的受支持 Agent 卡片，无需切换 Tab 即可一眼掌握全局状态。
- **底部折叠的未安装宿主区域**：本机未安装的受支持 Agent 默认折叠在页面底部的**“查看全部支持的 Agent”**展开区中，既保持主视图简洁聚焦，又方便用户了解 Desktop 的完整支持范围与官方安装指引。
- **独立的项目空间绑定入口**：将“本地项目目录 -> 记忆空间”绑定（跨所有 Agent 共享的 `shared:workspace`）作为清爽独立的轻量入口统一维护，不干扰单个 Agent 的安装与开关主路径。
- **服务离线时的诚实表达**：当本机 PowerContext Server 被停止时，**服务区**显示“已停止”，已绑定该服务的 Agent 卡片仍如实保留其已安装与启停状态（并附带当前服务已停止的温和提示），绝不将“服务未运行”误报为“Agent 插件损坏”。

同一 Agent 有多份独立配置时，用本地可区分的名称列出，例如“Codex · 默认配置”和“Codex · 工作配置”。操作前明确显示所选配置。若无法区分目标，提示用户确认配置位置，禁止猜测或批量变更。

以下原型使用示例数据。图中展示 Phase 2 控件，使用时间仅用于说明有可靠证据时的呈现方式。

![服务与 Agent 页面，Codex 有记忆查找记录，MiniMax Code 尚未接入](../../assets/rfc-3183/agents.png)

### 2. Agent 卡片先说明记忆使用情况

首批支持 **Codex 和 MiniMax Code**。每张卡片先回答两个问题：这个 Agent 用过记忆吗？我接下来需要做什么？有多个服务时，同时标出所连接的服务。

| 已知事实 | 卡片摘要与下一步 |
| --- | --- |
| 已发现宿主，尚未配置插件 | 显示“尚未接入”。Phase 2 可安装时提供“安装插件”。 |
| 配置已启用，尚无可归属的使用记录 | 显示“已启用，尚未确认使用”。建议新开会话，尝试保存或查找一条记忆。 |
| 有可归属的成功记录 | 按实际操作显示“2 分钟前保存了记忆”或“2 分钟前查到了记忆”。只展示操作和时间，隐藏记忆内容。 |
| 用户停用或服务停止 | 优先显示“已停用”或“本机服务已停止”，给出相应的启用或启动入口。历史成功记录不能覆盖当前故障。 |
| 需要修复 | 用一句话说明影响，提供“查看问题”。 |

只有能确认属于该 Agent 和目标服务的成功操作，才能作为使用记录。查找无结果、配置存在、开关开启、探针通过或服务可达都不能证明找到了记忆，也不能证明模型采纳了结果。缺少证据时不推断从未使用。只读发现不为填充卡片额外发起网络请求。

Phase 1 只读。Phase 2 通过独立开关启停已配置的插件，保留现有配置。只展示 `supported_actions` 允许的操作。**查看详情**提供宿主与插件版本、可用更新、服务设置和健康检测。Codex 的卸载操作只移除 PowerContext 管理的文件和注册，保留服务数据、记忆、空间和绑定。MiniMax Code 在宿主内确认首次加载和移除插件，Desktop 不提供自动卸载按钮。

![插件已启用时，区分已有查找记录与尚未确认使用](../../assets/rfc-3183/waiting.png)

### 3. 健康检测分层呈现与定向一键修复

用户从详情或“查看问题”进入**健康检测**。弹窗保留页面状态，针对单个宿主隔离检查，先说明结果和下一步，再按需展开以下诊断详情（见 `docs/zh/development/desktop-interface.md` 第 8.2 节）。

1. 宿主程序存在性与本体版本（含最低兼容版本提醒）
2. PowerContext 插件安装完整性与插件版本
3. 插件启用状态（Switch 状态）
4. 服务地址与凭据健康度（如 `0600` 权限校验、URL 绑定匹配、Hook 与 MCP 地址一致性）
5. 隔离式原生 MCP / Hook 真实加载验证（剥离无关第三方 MCP 条目，排除慢速外部工具干扰）
6. 目标 PowerContext 服务存活与鉴权状态

遇到可自动修复的问题（例如凭据 URL 不匹配、凭据文件权限不安全、插件缓存损坏或插件版本过旧），体检弹窗直接提供**一键修复**按钮，同样先预览变更计划、经用户确认后再执行。

### 4. 极简服务绑定、变更预览与生效提醒（Phase 2）

1. **按可用服务数量简化选择**
   - 若用户仅保存了 **1 个服务**（绝大多数普通用户仅安装本机服务），点击**安装**时默认直接绑定该服务，弹窗一键确认即可完成，无需用户理解“本机服务 vs 远程服务”。
   - 仅当用户同时保存了 **多个服务** 时，安装与卡片设置弹窗才展示服务选择下拉框，卡片上也明确标出当前连接的服务并支持随时切换。
   - 若尚未配置任何可用服务，点击安装前在应用内温和引导先安装本机服务或连接远程服务。
2. **安全透明的预检计划（preflight plan）**：
   - 确认页直接说明目标 Agent、服务、操作影响、是否写入凭据及生效步骤。切换服务时明确展示原地址与目标地址。接管未保存服务（`other_service`）必须单独确认。可展开查看将修改的 PowerContext 文件和插件，保留其他配置与第三方 MCP，始终隐藏凭据值。
   - 安装/升级所需的插件包优先直接取自 Desktop 随包或发布清单经 SHA-256 校验分发的本地产物，无需本机安装 `git` 或访问 GitHub。
3. **操作后的重启 / 新会话生效提醒**：
   - 完成安装、升级、Switch 开关切换、修复或服务切换后，若目标宿主不会对已有对话窗口热生效（`requires_host_restart: true`），界面给出直白提示（如“已完成启用，请新开会话或重启 Codex 使配置生效”）。

![MiniMax Code 安装确认，列出目标服务并可展开查看变更详情](../../assets/rfc-3183/install.png)

### 5. 管理功能不可用时

缺少或无法验证 Ops 时，明确提示“Agent 管理暂不可用”，停止发现和变更，提供检查安装与重试入口。未支持的宿主或平台明确标注为暂不支持。Phase 1、开发环境和正式发行版均不切换到复制提示词或其他安装流程。

# Reference-level explanation

## 1. 整体架构与职责边界

```text
Desktop UI（desktop/ui/src/app/）
  ServiceAgentWorkspace / Overview / AgentCard / AgentHealthDialog / AgentPlanDialog
  - 方案 A 布局：上方精简服务区 + 下方平铺 Agent 卡片网格 + 独立项目空间绑定入口
  - 默认展示使用结果与下一步，在详情中展示版本、体检单与变更清单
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
独立 Ops 生产者（src/powercontext/ops/ -> src/powercontext/agents/）
  - 运行于 Desktop 内置且经 SHA-256 校验的 Ops bundle（resources/ops）
  - 携带/验证离线可用的插件分发包与自包含运行时，不依赖本机 git/GitHub
  - 不依赖本机 Server 已安装（纯远程连接用户开箱可用）
  - Tier 1（agent_discover）：按配置环境只读发现，返回本地实例引用与版本
  - Tier 2（agent_verify）：单宿主隔离 CLI/MCP 探针 + 完整进程组回收
  - Phase 2（agent_preflight / agent_apply / status / cancel / resume）：
    与 CLI 共享实例定位、所有权和插件变更规则，复用现有发布与回滚机制
```

### 关键边界规则

1. **共享宿主规则**。`integrations/capabilities.toml` 声明宿主能力。CLI 处理参数和交互，Ops 处理协议与审批，二者调用同一套 Python 规则。Rust 和 TypeScript 不解析宿主配置。
2. **与本机 Server 安装解耦**：当前 `src/powercontext/ops/__main__.py` 强制要求 `--target-file` 或 `--catalog-file`。打包版 Desktop 即便在用户尚未安装本机 Server 时，也已经随包携带 `resources/ops` 与 `resources/server/catalog.json`（`ManagedCatalog` 模式，见 `scripts/prepare_desktop_product.py`）。宿主 Agent 操作**必须**能在未安装本机 Server、无数据库准入状态下直接通过已校验的 Ops bundle 运行，同时支持在无 Server catalog 时以 `--host-only` 模式运行，从而原生覆盖仅连接远程服务的 Desktop 用户。
3. **不破坏现有 Ops v1 契约**：既有的本机 Server 操作（`protocol_version: 1` 下的 `inspect`、`config_validate`、`preflight`、`apply`、`resume`、`operation_status`、`cancel`）保持完全不变。Agent 操作在 `protocol_version: 2` 下扩展（`src/powercontext/ops/protocol.py` 同时向后兼容 `protocol_version: 1`），由随包绑定的 Ops 版本统一协商。
4. **离线插件产物与零用户侧工具链前置**：Phase 2 一键安装不得依赖用户本机安装 `git` 或实时克隆 GitHub，必须优先使用经 SHA-256 校验的随包/发布清单插件产物；同时遵循“运行时自包含”原则，不以缺少 `uv`、`python3` 等内部插件运行工具为由阻断普通用户的一键安装（详见第 3.4 节）。

### 1.1 共享本机实例识别

`src/powercontext/agents/` 是包内实现。先从 `cli/system.py`、`cli/minimax.py` 和 `cli/transport.py` 中抽出两条接入路径共同需要的目标解析与所有权判断。`powercontext setup`、`powercontext doctor` 和 `powercontext.ops` 使用同一解析结果，保留现有 CLI 参数、输出和其他宿主行为。原有安装器逐步接收明确的目标，避免再从进程环境推断。无需新增公开 Python API、全局实例注册表、数据库或启动器。Agent 启动、进程托管和统一服务编排超出本 RFC 范围。

**管理单位是一份可以独立修改插件状态的配置。** `host_id` 指宿主类型。适配器用宿主类型、经校验的规范配置根目录和共享写入范围确定目标。两个客户端使用同一 `CODEX_HOME` 时只展示一份配置。同一可执行文件使用两个独立的 `MINIMAX_DATA_DIR` 时展示两份。若仅部分文件共享，分别展示，并禁止会影响另一份配置的操作。进程、会话、项目空间和服务地址都不能单独标识实例。

1. 先读取受支持的默认目录、已知安装记录和调用方明确选择的配置目录。Desktop 可通过原生目录选择器确认第三方客户端使用的非标准目录。原生层保留路径并校验所选目录，Ops 按宿主格式复核。WebView 仅接收本地显示名称和不透明引用。仅选择目录不写文件、不授权执行其中的程序。
2. 只读发现为可定位的目标返回 `instance_ref`，由适配器对带版本、长度前缀的宿主类型、规范配置根目录和目录的文件系统身份计算本地 SHA-256 摘要。目录尚未创建时，仅允许受支持的默认位置，绑定其已验证的父目录和预期缺失状态。创建后重新发现。该引用仅用于本机选址，不代表所有权，不作为凭据或跨设备身份，不上报给 Server 或 Gateway。重命名或搬迁后重新发现，不能按名称继承历史。只读发现不写入 ID。
3. 验证、预检和执行均从可信候选集中重新定位所选目标。校验目录身份、写入范围和配置摘要。缺失或歧义时停止操作，绝不自动改用默认目录。变更前检查所有受影响的文件与凭据。`cli/transport.py` 的 `hosts[host_id]` 是按类型保存的共享设置。MiniMax 的分目录安装记录无法使这条设置自动隔离。保留已有单配置行为，对不能独立写入的配置，仅允许读取既有连接。无法隔离的写入不进入 `supported_actions`，执行时也必须拒绝。不得覆盖或删除其他实例的连接。

### 1.2 使用证据与 Gateway 的边界

本地检测回答“配置是否可用”。记忆使用记录回答“这份配置在这个服务上成功做过什么”。两者独立更新。无需 Gateway 即可使用 MCP 或 Hook，也无需运行 Server 即可检查本机配置。

| 来源 | 能证明的事实 | 不能单独证明的事实 |
| --- | --- | --- |
| 本机配置和隔离验证 | 已安装、已启用或探针通过 | 真实会话调用了记忆 |
| 插件、MCP 或 Hook | 由可信绑定关联的操作结果 | 其他客户端共用同一服务时的来源 |
| Gateway | 有标识的会话或模型请求经过网关 | 本机配置身份、记忆命中或模型采纳结果 |

仅接受能核实来源、实例、服务与当前绑定有效期的成功保存或非空查找结果。仅展示操作种类和时间，不复制内容。共享令牌、相同 URL、会话 ID 或自报的实例标识都不足以完成关联。换绑、卸载、配置替换或证据过期后清除旧关联。缺少可信来源时显示“尚未确认使用”。本 RFC 不引入新的 Server 上报接口或 Gateway 协议，也不要求为填充卡片而轮询它们。跨设备注册、持久身份和跨服务证据传输需要另行评审。

## 2. 宿主认证层级与平台对齐

宿主准入由两份受版本控制的权威清单共同约束：
1. `integrations/capabilities.toml`（声明的可用性、profile 与能力矩阵）
2. Desktop 发布绑定的固定白名单（`desktop/src-tauri/src/ops_bridge/` 与 `src/powercontext/ops/agents.py`）

### Phase 1 和 Phase 2 的首批验收目标（Tier A）

仅纳入 Codex 和 MiniMax Code。Codex 支持 MCP 与 Hook，MiniMax Code 使用 MCP，仍处于实验阶段。两者分别验收，MiniMax 的快照检查不能证明真实会话已使用记忆。

| `host_id` | 显示名称 | 核心配置位置 | 空间绑定类型 | 启用/停用 Switch 支持 | Phase 2 自动卸载支持 |
| --- | --- | --- | --- | --- | --- |
| `codex` | Codex | `~/.codex`（`CODEX_HOME`）、插件缓存 `.mcp.json`、`credentials.json` | `workspace_dynamic` | 支持（`codex plugin` `enabled` 状态） | 支持（`CodexInstaller.remove`） |
| `minimax` | MiniMax Code | `~/.minimax`（`MINIMAX_DATA_DIR`）、`plugins/powercontext`、`mcp.json` | `workspace_dynamic` | 支持（`mcode plugin enable/disable powercontext@local` 与 `mcp.json` `enabled`） | 暂不支持（无 `remove()`；省略 `"uninstall"`，卡片引导在 MiniMax Code 内移除） |

### 后续渐进扩展层级（Tier B — 逐宿主认证后接入）

`claude-code`、`dsh`、`opencode`、`zcode`、`kimi-code`、`pi`、`workbuddy`、`hermes`、`openclaw`。

新增 Tier B 宿主只需补齐其 Tier-1 只读检查器、平台路径规则与脱敏测试，并将 `host_id` 加入白名单，无需修改任何线协议 Schema。不支持安全自动卸载的宿主（`minimax`、`hermes`、`openclaw`，见 `src/powercontext/cli/installation.py`）必须在 `supported_actions` 中省略 `"uninstall"`；不支持无损启停的宿主必须在 `supported_actions` 中省略 `"toggle_enabled"`。

## 3. 两级探测模型、版本解析与自包含安装

### 3.1 配置发现和可执行文件定位

`desktop/src-tauri/src/ops_bridge/trust.rs` 有意使用 `env_clear()` 并仅提供极简系统 `PATH`（POSIX 为 `/usr/bin:/bin:/usr/sbin:/sbin`；Windows 为 `%SystemRoot%\System32`）。**严禁**通过执行用户交互式登录 shell（`.zshrc`、`.bashrc`、PowerShell profile）来恢复 `PATH`，因为用户 shell 脚本可能卡死、输出污染标准输出或执行不受信任代码。

按第 1.1 节确定配置目标。仅在可信系统路径、平台应用目录和适配器明确支持的位置查找可执行文件，不递归扫描用户目录。发现程序只能证明它存在，不能确定第三方客户端使用哪份配置。若已找到有效配置但未找到可执行文件，保留端点与状态，返回 `config_only_cli_not_found` 并禁用需要该程序的操作。

### 3.2 Tier 1：快速只读本地发现与双版本读取（`agent_discover`）

核心不变量：
- **严格只读**：零文件写入，不在宿主目录中创建任何临时目录。
- **零第三方进程与零网络请求（常规巡检）**：常规页面加载与聚焦刷新禁止派生宿主 CLI，禁止发起任何外发 HTTP 请求。
- **双版本获取策略**：
  - **`plugin_version` 与 `update_available`**：直接读取本地已安装插件清单（如 `.codex-plugin/plugin.json`、`.minimax-plugin/plugin.json`），零子进程完成，并与 Desktop 随包携带的 `bundled_plugin_version` 比对计算 `update_available`。
  - **`host_version`**：优先走零子进程元信息读取（macOS 应用包的 `Info.plist`、npm/Node 宿主的邻近 `package.json`、Windows 可执行文件版本资源）；仅在无法通过静态元信息读取且用户显式点击“手动刷新”或单卡“健康检测”时，允许以独立进程组 + `<= 2 s` 短超时执行 `<cli> --version` 并在 Desktop 内存中缓存结果，绝不阻塞页面首屏渲染。
- **单宿主故障隔离**：单个宿主配置损坏、权限异常或存在符号链接风险时，仅该宿主返回 `integration_status: "unreadable_config"` 与稳定 `diagnostic_code`，不影响其他宿主结果。
- **有界文件读取**：所有 JSON/TOML/YAML 配置文件均施加体积上限（`<= 2 MiB`）与普通文件/非符号链接校验（与 `authorization.py` 保持一致）。
- **时延预算**：Tier A 宿主常规巡检总耗时目标 `< 300 ms`，`ops_bridge` 硬截止时间 `5 s`。

### 3.3 Tier 2：按需单宿主隔离健康检测（`agent_verify`）

核心不变量：
- 仅在用户主动请求健康检测或 Phase 2 变更后执行。每次验证一个 `(host_id, instance_ref)`，包括隔离快照的来源。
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
   - `scripts/produce_managed_resources.py` 与 `scripts/prepare_desktop_product.py` 打包经 SHA-256 校验的 Codex 与 MiniMax Code 插件（如 `resources/ops/plugins/<host_id>/` 或发布清单中的归档），包括 MiniMax 的静态清单与 Skill。
   - `PluginSource` 支持直接消费该已校验本地路径（离线可用，零 `git` 依赖），仅在显式开发模式允许使用自定义本地 checkout。
2. **零用户侧运行时工具链前置（纯标准库插件 + Desktop 托管 Python）**：
   - **前置条件边界**：安装前仅检查 Desktop 无法代用户安装的前置项——宿主本体是否已安装、是否存在可用 PowerContext 服务、既有配置文件是否可读。不将缺少 `uv` 或系统 `python3` 作为“请用户自行安装后再试”的阻塞门槛。
   - **Codex 插件去第三方依赖**：将 `integrations/codex/plugins/powercontext/settings.py` 改造为与 `claude_code_settings.py` 一致的纯 Python 标准库 `@dataclass` 实现，彻底移除对 `pydantic-settings`、`typing-extensions` 与 `uv run` 的运行时依赖（既消除 `uv` 前置，又省去 Codex 10 秒 Hook 预算内的 `uv run` 冷启动开销）。
   - **托管 Python**：将 Codex Hook 与 `http_headers_helper` 绑定至 Desktop 随包校验的独立 Python（`resources/ops/runtime/`），保证升级后入口仍然有效。MiniMax Code 使用自身的 MCP 配置，不依赖 Codex Hook。

## 4. 状态模型与事实分层

遵循 [RFC 1455](1455-desktop-control-center.md) 第 11 节，每条发现记录将五个正交维度显式拆开：

### 4.1 `install_state`（宿主存在性）

- `not_installed`
- `installed`（找到可执行文件或桌面应用包）
- `config_only_cli_not_found`（找到宿主配置目录，但候选路径未见 CLI）
- `unsupported_on_platform`

### 4.2 `integration_status`（PowerContext 集成状态）

- `not_installed`：在已检查的位置没有发现宿主或配置。界面显示“未检测到”，不推断其他目录的情况。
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

Ops 不读取 `profiles.json`。Rust 使用规范化的完整服务基址关联 `configured_endpoint` 和已保存的 `ProfileView`。
- 协议和主机名小写，省略默认端口，去除末尾斜杠。仅当从 MCP 地址提取基址时移除最后一个 `/mcp` 路由段。保留其余路径前缀及大小写。`https://service.example/team-a/mcp` 属于 `/team-a`，不能匹配同源的 `/team-b`。
- 按完整基址填充 `matched_profile_ids: Vec<String>` 和 `service_relation`。多个匹配项不能自动决定使用哪份凭据。
  - `active_service`：匹配当前激活的 Desktop 服务配置
  - `saved_service`：匹配其他已保存的 Desktop 服务配置
  - `other_service`：有效端点但不匹配任何已保存服务
  - `none`：未配置端点
- 仅当协议、端口和路径前缀相同，且只有回环主机名不同（`127.0.0.1` 与 `localhost`）时，显示 `endpoint_match_kind: "loopback_alias"` 提示。该提示不授权凭据复用或自动接管。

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
  "hosts": ["codex", "minimax"],
  "refresh_host_versions": false
}
```
（`hosts` 可选，省略时巡检当前平台已认证的全部白名单宿主；`refresh_host_versions` 默认为 `false`，仅在用户手动刷新时置 `true`，允许在严格 `<= 2 s` 预算内对缺少静态元信息的宿主补齐本体版本号。）

`hosts` 响应按配置返回条目，允许 `host_id` 重复。`instance_ref` 为 64 位小写十六进制字符串。无法定位配置时返回 `null`，此时不提供验证或写入操作。`display_name` 使用可区分的本地名称。下例节选一条记录。Phase 1 只返回实际可用的只读操作。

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
      "instance_ref": "f76c7b5fe70fd4ab9dae528b1f506f72fbd9c6262875b88bd9347c92600cfd81",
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
      "supported_actions": ["verify"]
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
  "instance_ref": "f76c7b5fe70fd4ab9dae528b1f506f72fbd9c6262875b88bd9347c92600cfd81",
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
  "instance_ref": "f76c7b5fe70fd4ab9dae528b1f506f72fbd9c6262875b88bd9347c92600cfd81",
  "host_version": "0.174.0",
  "plugin_version": "1.6.1",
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
  "instance_ref": "f76c7b5fe70fd4ab9dae528b1f506f72fbd9c6262875b88bd9347c92600cfd81",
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
- `host_id`、`instance_ref`、目录身份、写入范围、`operation`、`options`
- `plugin_artifact_sha256`（涉及安装/升级/修复时绑定所选随包插件产物摘要）
- `before_digest`：目标宿主当前 PowerContext 相关配置文件的 SHA-256 指纹（防止预览到应用之间外部并发编辑导致静默覆盖）
- `effects`：`{ "preserves_unrelated_config": true, "preserves_server_data": true, "requires_host_restart": true, "replaces_existing_endpoint": false }`
- `affected_targets`：只返回白名单逻辑目标（如 `["plugin_registration", "mcp_config", "host_credential_file"]`），原始路径留在本机原生层。
- `existing_endpoint`：当前已配置端点（存在差异时强制 UI 弹出接管确认）

`agent_apply` 严格对齐 `ops_apply`：
- 必须提供 `{ "approval_id", "plan_id" }`，由 `OpsHost` 校验内存审批表（`APPROVAL_TTL = 600s`、一次性消费、绑定指纹一致）。
- 通过 `ops-progress` 发送有界进度事件（`preparing` -> `installing_plugin` -> `configuring_transport` -> `verifying` -> `complete`）。
- 将持久操作状态写入 `PowerContext/Ops/state`，使 `agent_operation_status` / `agent_cancel` / `agent_resume` 完整复用 `ops_bridge` 已验证的恢复模型。
- 恢复时复核原操作的目标和阶段对应的文件状态。目标已替换、无法重新定位或出现冲突时，返回 `plan_stale`，要求重新发现和审批。不得按宿主类型重新选择目标。

### 5.2 `ops_bridge/wire.rs` 中的 URL 校验调整

现有 `desktop/src-tauri/src/ops_bridge/wire.rs` 中的 `wire::endpoint()` 将本机 Server 端点限制为本地回环 `http://`。而宿主 Agent 合法连接远程 HTTPS 服务（或经显式同意的远程 HTTP 服务）。因此宿主 Agent 协议新增独立的 `agent_endpoint()` 校验器：
- 允许长度不超过 2048 字节的 `https://` 与 `http://` URL，禁止控制字符、`username`/`password`、`query` 与 `fragment`。
- 绝不放宽本机 Server Ops 操作既有的 `wire::endpoint()` 限制。

### 5.3 Tauri IPC 命令（`desktop/src-tauri/src/commands.rs`）

Phase 1：
- `ops_agent_discover(input: AgentDiscoverInput) -> Result<AgentDiscoveryReply, OpsBridgeError>`（支持 `refresh_host_versions: bool` 以区分常规自动巡检与用户手动刷新）
- `ops_agent_verify(input: AgentVerifyInput) -> Result<AgentVerifyReply, OpsBridgeError>`
- `ops_agent_select_root(host_id)` 调用原生目录选择器。原生层在本次会话中保留选定目录，通过私有通道仅向已校验的 Ops 提供候选位置，返回刷新后的发现结果。取消选择不改变现有目标。

Phase 2：
- `ops_agent_preflight(input: AgentPreflightInput) -> Result<AgentPreflightReply, OpsBridgeError>`（绑定已保存服务时传入 `host_id`、`instance_ref`、`operation`、`profile_id` 而非明文 URL/凭据，以及可选 `enabled`、`capture_prompts`、`scope_id`）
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
   - 在同一写入锁内重新核对目标、写入范围和 `before_digest`，再执行变更。任何不匹配均以 `plan_stale` 拒绝，不能写入其他配置。
   - 若宿主当前指向其他服务（`existing_endpoint != target_endpoint`），`preflight` 置 `replaces_existing_endpoint: true`，UI 必须要求用户显式确认后再调用 `apply`。
5. **诊断导出脱敏**：
   - 会话诊断导出（`session_observations`）仅记录白名单 `host_id`、状态枚举、版本号、规范化错误码与有界耗时，绝不包含宿主机路径、用户名、提示词或凭据。

## 7. 结合指南场景的端到端走查

1. **本机 Server 已停止，Codex 已安装且处于启用态**：
   - UI 调用 `ops_agent_discover`。Ops 读取 `~/.codex/plugins/cache/.../.mcp.json`、插件清单与 `~/.codex/powercontext/credentials.json`，不启动 `codex`，不发 HTTP 请求。
   - Ops 返回 `install_state: "installed"`、`integration_status: "configured"`、`plugin_enabled: true`、`configured_endpoint: "http://127.0.0.1:8000"`、`plugin_version: "1.6.1"`、`bundled_plugin_version: "1.6.2"`、`update_available: true`。
   - Rust 将 `http://127.0.0.1:8000` 与本机服务 Profile 关联（`service_relation: "active_service"`）。
   - 服务区和 Codex 卡片都提示“本机服务已停止”。保留启用状态，优先提示启动服务。更新和卸载入口放在 Phase 2 详情中。
2. **Codex 全局启用了 12 个慢速第三方 MCP，用户点击“健康检测”**：
   - UI 调用 `ops_agent_verify({ host_id: "codex", instance_ref: selected.instance_ref, probe_native_mcp: true, probe_server: true })`。
   - Ops 构建仅保留 PowerContext 插件条目的临时隔离 `CODEX_HOME`，并在独立进程组内以 10s 子超时运行 `codex app-server`。
   - 约 2–3 秒返回结构化体检单（`tools_discovered (63)`），并回收整个进程组，零孤儿进程残留。
3. **无 `git`、无 `uv` 的普通电脑一键安装 Codex（Phase 2）**：
   - 用户电脑上仅安装了本机 PowerContext 服务与 Codex，未安装 `git`、`uv` 或系统 `python3`。
   - 用户在 Codex 卡片点击**安装**；因仅存在 1 个本机服务，弹窗默认绑定该服务并跳过多余的服务选择步骤，直接展示 `ops_agent_preflight` 变更预览。
   - 用户确认后，`ops_agent_apply` 安装随包校验的插件并绑定托管运行时。验证成功后提示新开会话或重启 Codex。尚无使用证据时，卡片显示“已启用，尚未确认使用”。
4. **MiniMax Code 一键安装与日常启停（Phase 2）**：
   - 用户点击 MiniMax Code 卡片上的**安装**，Ops 通过离线插件产物完成 `MiniMaxInstaller.install` + `configure`。
   - 安装后用户可通过卡片上的 Switch 直接切换 `enabled` 状态（`agent_set_enabled`）而无需重装；因 MiniMax Code 暂不支持自动卸载，卡片不显示卸载按钮，而是展示文字提示引导用户前往 MiniMax Code 完成插件激活确认或移除。

## 8. 分阶段实现路径与验收标准

Phase 1 与 Phase 2 均属于本 RFC 的完整交付内容，分阶段交付以确保每阶段 PR 范围清晰、可独立验证并尽早为用户提供真实能力。

### Phase 1 — 只读发现、双版本与健康观测、手动刷新及隔离验证

1. **Ops 生产者（`src/powercontext/ops/`）**：
   - 首先让 CLI 与 Ops 共用第 1.1 节的解析逻辑。`ops/agents.py` 负责协议转换。为 Codex 和 MiniMax Code 提供 Tier 1 只读发现、版本与停用状态和 Tier 2 隔离验证，覆盖 [#3085](https://github.com/oceanbase/powercontext/issues/3085) 的进程回收、临时 `CODEX_HOME` 与 MiniMax 快照。
   - 在 `protocol.py` 与 `__main__.py` 扩展 `protocol_version: 2` 的 `agent_discover`、`agent_verify`，不要求本机 Server 已安装。
2. **Desktop 原生桥接层（`desktop/src-tauri/`）**：
   - 在 `ops_bridge/` 新增 `agent_discover` / `agent_verify` 线协议解析器、`agent_endpoint()` URL 校验、独立只读发现通道与规范化 Profile 关联。
   - 在 `commands.rs` 暴露 `ops_agent_discover`、`ops_agent_verify` 并重新生成 `desktop/ui/src/generated/ipc.ts`。
3. **Desktop 前端（`desktop/ui/src/app/`）**：
   - 接入只读发现与手动刷新，移除发布版 `agents = []` 限制。卡片优先展示使用情况与下一步，版本和逐项诊断放入详情。Ops 不可用时显示明确错误，禁用管理操作。
   - 补齐中英文文案、WCAG 2.1 AA 键盘/读屏可访问性与非纯色状态指示。
4. **Phase 1 验收标准**：
   - Python 单测与夹具测试：覆盖全部 `integration_status`（含 `disabled`）/ `credential_status` / `binding_scope_kind` 状态、双版本与 `update_available` 判定、损坏配置、符号链接防护、零密钥泄漏及超时后的进程组回收。
   - Rust 单测与 mock helper 测试：覆盖重复 JSON 键拒绝、未知字段拒绝、host 白名单校验、本地回环与 HTTPS 关联、并发通道隔离与超时处理。
   - 同一配置经两个客户端发现时只展示一次。两个独立目录分别验证。确认 CLI 和 Ops 对同一目标的判断一致，未知引用、已替换目录和歧义目标不能触发探针。覆盖相同域名下不同路径前缀与回环别名。
   - 前端 Vitest 测试：覆盖方案 A 卡片布局、已启用/已停用/已停止/离线/纯远程/需修复/有可用更新/Ops 不可用状态，以及刷新失败保留旧数据的行为。
   - 验证仅配置、空查找、探针通过和来源不明均不会生成使用记录。验证可归属的保存与查找结果分别展示，服务停止优先显示，Ops 缺失时无备用安装入口。
   - 真实宿主平台认证：至少在 macOS 与 Windows 上使用真实安装的 Tier A 宿主完成实测验证（并与 mock 测试结果明确区分报告）。

### Phase 2 — 离线自包含一键安装、升级、Switch 启停、定向修复、服务与项目空间绑定

1. **离线插件产物与自包含运行时（`scripts/` + `integrations/` + `src/powercontext/cli/`）**：
   - 在 Desktop 打包流水线中内置 SHA-256 校验的 Tier A 插件产物（彻底摆脱 `git` 与 GitHub 依赖）。
   - 将 Codex 的 `settings.py` 迁移到标准库，Hook 和凭据助手使用 Desktop 托管的 Python。分别验证 Codex 和 MiniMax Code 启停时保留用户配置。
2. **Ops 生产者**：新增 `agent_preflight`、`agent_apply`、`agent_operation_status`、`agent_cancel`、`agent_resume`，支持 `agent_connect`、`agent_upgrade`、`agent_set_enabled`、`agent_repair`、`agent_rebind`、`agent_set_capture`、`agent_disconnect`，复用 `installation.py` + `publish()`、`before_digest` 过期计划守卫与一次性私密凭据交接。
3. **Desktop 原生桥接层**：扩展 `OpsHost` 审批存储与系统安全存储凭据交接（`credentials.rs` -> 私有 fd/临时文件，绝不经过渲染层/argv/plan），以及持久化恢复引用。
4. **Desktop 前端**：
   - 卡片提供安装和启停，详情提供升级、Codex 卸载和 MiniMax Code 宿主内移除指引。
   - 实现单服务一键默认绑定与多服务选择器、变更计划预览弹窗、`other_service` 显式接管警告、健康体检弹窗内**一键修复**、操作后重启/新会话生效提醒；
   - 新增清爽独立的**项目空间绑定**入口（调用现有 Server `set_scope_binding` + `shared:workspace`，跨所有 Agent 共享）。
5. **Phase 2 验收标准**：
   - 在无 `git`、无 `uv` 的干净测试环境中验证离线一键安装与升级；
   - 端到端验证启停保留配置、失败原子回滚、第三方 MCP 与插件保留、并发修改时拒绝过期计划（`plan_stale`），并检查 IPC、日志与状态文件无密钥泄漏。在两个真实宿主上分别验收安装、验证、启停、升级、修复和重新绑定。Codex 验收自动卸载，MiniMax Code 验收宿主内移除指引和移除后刷新。
   - 为两个独立目录配置不同服务，验证更改其中一个不会改动另一个。存在共享连接写入冲突时拒绝执行。审批后替换目录或恢复时缺失目标均不得改写默认配置。

# Drawbacks

- **Ops 协议面与打包体积扩大**：在保留 `protocol_version: 1` 的同时维护 `protocol_version: 2`，会在 Python 与 Rust 两端增加 Schema 维护成本；随包携带离线插件产物会小幅增加 Desktop 安装包体积（静态插件文件合计在数 MiB 量级，但换来无 `git`/无网依赖的高成功率一键安装）。
- **Ops 分发依赖**：提供 Agent 管理的发行包必须包含可验证的 `resources/ops`。开发环境也需要有效的 Ops 绑定。
- **路径探测存在边界**：非标准目录中的宿主可能无法识别。仅发现配置时返回 `config_only_cli_not_found`，避免把探测范围外的情况显示为确定未安装。
- **宿主差异**：配置布局和插件机制会变化。两个入口共用适配器和兼容性测试，按宿主与平台确认能力后再开放操作。

# Rationale and alternatives

1. **维持现状，仅保留手动提示词复制（`ConnectAgentDialog` 现状）**
   - *未采纳*：发布版中**服务与 Agent**页面核心能力形同虚设，迫使非技术用户手工翻查宿主配置与 CLI 命令以确认连通性，违背 `desktop/PRODUCT.md`。
2. **在 `desktop/src-tauri/` 的 Rust 层直接重写各宿主配置解析器**
   - *未采纳*：会在 Rust 中重复维护 10+ 宿主的复杂配置、插件与地址优先级规则，必然与 `src/powercontext/cli/`（`powercontext doctor` / `powercontext setup`）长期漂移，且 Phase 2 仍无法绕开 Python 安装器。
3. **保留 `git clone` GitHub 并通过前置检测要求用户自行安装 `uv` / `python3`**
   - *未采纳*：对于桌面端普通业务用户，在点击安装前弹窗报错“缺少 `uv` / `git`，请先手动安装”与“一键安装”的产品定位相悖，在 Windows 与企业内网环境下转化率极差。相比之下，Desktop 已随包自带托管 Python 与 `resources/ops`，通过随包校验插件产物与纯标准库插件 + 托管 Python 即可从根源消除这类外部工具链前置。
4. **保留 Codex 插件的 `uv run` 清单并由 Desktop 额外随包携带私有 `uv` 二进制**
   - *未采纳*：随包增加一套工具链仍保留 Codex Hook 的 `uv run` 冷启动成本。使用标准库和已托管的 Python 即可满足需求。
5. **将“安装/卸载”与“启用/停用”混为单个 Switch，或把 Agent 按服务拆分到不同 Tab**
   - *未采纳*：单个 Switch 无法表达“临时停用但保留插件与配置”，极易误删用户配置；拆成多个 Tab 则增加了查看全部 Agent 状态的额外点击负担。
6. **选定方案 — 固定 Ops 桥接层（`resources/ops`）+ 方案 A 平铺卡片 + 安装/Switch 分离 + 离线自包含运行时**
   - *理由*：CLI 与 Desktop 复用同一套目标判断和写入规则。固定的 Ops 通道保留包校验、计划审批和离线检查能力。只读发现无需新增常驻进程或外部注册服务。

# Prior art

- **[RFC 1455](1455-desktop-control-center.md)** 确立了独立 Ops helper 边界、显式计划审批模型（`preflight` / `apply` / `operation_status`），以及第 11 节关于区分“声明支持、安装状态与实时观测”的核心原则。
- **PR [#3045](https://github.com/oceanbase/powercontext/pull/3045)** 与 `#2115`/`#2116` 落地了原生 Ops 桥接层（`desktop/src-tauri/src/ops_bridge/`）、SHA-256 固定的 `resources/ops` bundle 供给以及有界 JSONL 协议，本 RFC 在其基础上自然演进。
- **PR [#2988](https://github.com/oceanbase/powercontext/pull/2988)** 定义了跨宿主规范的 `shared:workspace` Scope 绑定机制，直接指导 Desktop 准确建模 `workspace_dynamic` 宿主与独立项目空间绑定入口。
- **Issue [#3085](https://github.com/oceanbase/powercontext/issues/3085)** 复现了 `codex app-server` 因第三方 MCP 超时及泄漏孙进程的真实故障，直接推动了本提案的两级探测与进程组回收不变量设计。

# Unresolved questions

哪些 Windows 宿主版本可以通过第 8 节的真实环境验收？在完成验收前，每个未通过的宿主与平台组合返回 `unsupported_on_platform`。

# Future possibilities

- **Tier B 宿主扩展**：沿用同一 `protocol_version: 2` 契约逐步认证接入 `claude-code`、`dsh`、`opencode`、`zcode`、`kimi-code`、`pi`、`workbuddy`、`hermes` 与 `openclaw`。
- **Gateway 模型路由感知**：对支持本地 PowerContext gateway 路由的宿主（如 [RFC 3003](3003-dsh-gateway-model-route.md) 中的 DSH），在卡片与体检单中区分“仅插件提示词采集”与“gateway 完整回合采集”。
- **工作区绑定浏览器**：待 Server 暴露有界 `scope_bindings` 列表接口后，在独立“项目空间绑定”入口中直接展示所有已绑定的本地项目目录列表并支持一键解绑/重绑。
