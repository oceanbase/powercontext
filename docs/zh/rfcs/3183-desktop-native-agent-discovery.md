---
title: "RFC 3183：Desktop 原生 Agent 发现、状态观测与一键安装管理"
description: "为 PowerContext Desktop 设计本地 Agent 自动发现、版本与健康检测、隔离式验证、自包含一键安装/升级/卸载以及独立启停开关的技术提案。"
---

- Proposal Name: `desktop_native_agent_discovery`
- Start Date: 2026-12-09
- RFC PR: [oceanbase/powercontext#3183](https://github.com/oceanbase/powercontext/pull/3183)
- Tracking Issue: [oceanbase/powercontext#3152](https://github.com/oceanbase/powercontext/issues/3152)

# Summary

Desktop 管理 Agent 与 PowerContext 的接入关系。本地发现回答“这台电脑上可以配置什么”，Server 的可信记录回答“哪些接入实际用过记忆”。首期常驻 Codex 和 MiniMax Code 两张卡片，自动管理仅限通过验证的默认配置。其他宿主通过“接入其他 Agent”选择后生成对应的提示词。后续按宿主和平台验收结果逐步增加卡片。

CLI 和 Desktop Ops 按需共享目标解析、所有权判断和变更规则。`instance_ref` 只定位本机操作目标，`installation_id` 标识一次接入。只有服务验证了绑定关系，才能把操作结果归属到该接入。

Phase 1 提供离线只读发现、版本信息和按需隔离验证。Phase 2 通过 `preflight` → 用户批准 → `apply` 提供自包含安装、升级、启停、修复、服务切换和受支持的卸载。默认目录的一键安装无需用户安装额外工具链。宿主凭据不得进入 WebView、命令行参数、计划或诊断导出。两阶段均可独立验收，无需新增常驻服务。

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

打开**服务与 Agent**或**首页**时，Desktop 独立加载本机配置和当前服务可提供的接入记录。先展示可用结果。即使 Server 离线，也能查看本机默认配置。**刷新**分别更新两个来源。只在用户请求或变更后进行隔离验证。

### 1. 页面布局：上方精简服务区 + 下方平铺 Agent 卡片网格

为避免将 Agent 深埋在本机/远程服务折叠面板或额外 Tab 下增加点击负担，**服务与 Agent**页面采用扁平清晰的两段式布局：

- **上方精简服务区**：以紧凑卡片/状态条集中管理本机服务启停、模型配置以及已保存的远程服务列表。
- **Agent 接入**：从 Phase 1 起，**服务与 Agent** 按固定顺序展示 Codex 和 MiniMax Code 各一张卡片。卡片来自 Desktop 随包支持清单，发现结果只更新对应卡片的状态和操作。两者均未检测到、加载中、服务离线或检测失败时仍保留两张卡片。常驻展示不代表已安装、已接入或已通过当前平台验收。
- **服务中的其他接入**：当前服务已验证、但未关联到本机默认配置的接入仅展示可确认的结果、时间和服务名称。没有本机安装或启停操作。接入记录不能证明客户端在本机运行。
- **独立的项目空间绑定入口**：将“本地项目目录 -> 记忆空间”绑定（跨所有 Agent 共享的 `shared:workspace`）作为清爽独立的轻量入口统一维护，不干扰单个 Agent 的安装与开关主路径。
- **服务离线时的诚实表达**：当本机 PowerContext Server 被停止时，**服务区**显示“已停止”，已绑定该服务的 Agent 卡片仍如实保留其已安装与启停状态（并附带当前服务已停止的温和提示），绝不将“服务未运行”误报为“Agent 插件损坏”。

**其他配置**。例如本机安装记录指向 `~/…/work-profile`，显示“发现另一份 MiniMax Code 配置。默认配置的操作不会应用到这里。”同时标明依据，如“来自本机安装记录”。只有经核实的来源元数据才能用于显示客户端名称。仅知道目录时显示“管理客户端未知”。记录未经当前宿主确认时注明“上次记录”，不可声称仍在运行或已安装。

- 默认配置和其他配置并存时，安装确认页明确列出默认目录、服务和影响范围。多个客户端共用默认配置时，说明它们都会受到影响。涉及共享设置且无法隔离写入时，阻止变更并说明原因。
- 只有其他位置线索时，在对应卡片显示“未检测到默认配置”，单列来源提示。没有任何线索时也保留该卡片。已有宿主的用户可直接点“获取接入提示词”，无需再次选择宿主。尚未安装宿主的用户可点“前往官方安装”，打开 [Codex](https://github.com/openai/codex) 或 [MiniMax Code](https://github.com/MiniMax-AI/minimax-code) 的官方安装说明。两种操作都不新建默认目录，也不执行本机插件安装。

#### 从卡片或“接入其他 Agent”获取提示词

1. **从卡片进入**时直接预览该宿主的提示词，保留 [Codex 接入指南](../docs/integrations/codex.md) 或 [MiniMax Code 接入指南](../docs/integrations/minimax.md)。使用其他配置的用户也能从该宿主的详情或位置提示进入。**接入其他 Agent** 则先列出尚无常驻卡片、已有接入指南和已审核模板的宿主，例如 [Claude Code](../docs/integrations/claude-code.md)、[OpenClaw](../docs/integrations/openclaw.md) 和 [OpenCode](../docs/integrations/opencode.md)。选择后才生成提示词，允许返回更换宿主。只有用户明确选择“其他支持 MCP 的 Agent”时才生成通用提示词。
   - 每个模板都包含所选宿主的名称、对应官方接入指南和需要核对的宿主配置。例如 Claude Code 需要核对生效的插件设置与 Hook，OpenCode 需要区分项目配置和全局插件注册。通用模板先检查 MCP 支持情况。选择不同宿主后重建预览、重置地址授权及复制状态，不沿用上一个宿主的内容。
2. 预览并复制完整提示词，粘贴到实际使用的客户端。只使用可信模板和受支持的宿主名称。服务地址默认不复制。仅在用户明确选择后才包含预览中显示的规范化服务基址，并提醒回环地址仅指向执行客户端所在的机器。不要复制任何凭据、本地路径、空间标识或诊断原文。授权在受信任的凭据界面完成。
3. 目标 Agent 先只读核对宿主实际使用的配置、已有插件、目标服务和共享写入影响。`CODEX_HOME`、`--minimax-data-dir`、Shell 环境和当前工作目录只是线索。缺少宿主依据、权限不足、目标不唯一或无法隔离变更时，停止并说明需要确认的内容。只有用户看过计划并批准后，才由支持该目标的安装工具复核并执行。提示词本身不能保证目标正确。
4. 用户在新会话中验证保存和查找。复制提示词只显示“已复制”，不会触发 Ops、自动安装或标记成功。即使 Agent 回复“安装成功”，Desktop 仍按实际证据显示结果。

通用提示词示例

> 请帮当前会话使用的 Agent 接入 PowerContext。先确认当前客户端是否支持 MCP，再只读核对实际配置目录、已有接入和目标服务。不要猜测默认目录。若不支持、目标不明或可能改动其他配置，请停止并说明原因。按官方指南列出变更和影响范围，等我确认后再用受支持的工具执行。不要索要或输出密钥。完成后说明如何在新会话中验证记忆保存与查找。

### 2. Agent 卡片先说明记忆使用情况

首批支持 **Codex 和 MiniMax Code**。每张卡片先回答两个问题：这个 Agent 用过记忆吗？我接下来需要做什么？有多个服务时，同时标出所连接的服务。

| 已知事实 | 卡片摘要与下一步 |
| --- | --- |
| 正在检测、检测失败或平台未验收 | 分别显示“正在检测”“检测失败，请重试”或“此平台暂不支持自动管理”。不推断未安装，不提供未经验证的管理操作。 |
| 成功检查后未检测到默认配置 | 显示“未检测到默认配置”，提供该宿主的“获取接入提示词”和“前往官方安装”。不提供插件安装、开关、修复或卸载。 |
| 已确认受支持的默认配置，尚未配置插件 | 显示“尚未接入”。Phase 2 可安装时提供“安装插件”。 |
| 配置已启用，尚无可归属的使用记录 | 显示“已启用，尚未确认使用”。建议新开会话，尝试保存或查找一条记忆。 |
| 有可归属的成功记录 | 按实际操作显示“2 分钟前保存了记忆”或“2 分钟前查到了记忆”。只展示操作和时间，隐藏记忆内容。 |
| 用户停用或服务停止 | 优先显示“已停用”或“本机服务已停止”，给出相应的启用或启动入口。历史成功记录不能覆盖当前故障。 |
| 需要修复 | 用一句话说明影响，提供“查看问题”。 |

只有能确认属于该 Agent 和目标服务的成功操作，才能作为使用记录。查找无结果、配置存在、开关开启、探针通过或服务可达都不能证明找到了记忆，也不能证明模型采纳了结果。缺少证据时不推断从未使用。只读发现不为填充卡片额外发起网络请求。

Phase 1 只读。Phase 2 通过独立开关启停默认目录中已配置的插件，保留现有配置。只展示 `supported_actions` 允许的操作。**查看详情**提供宿主与插件版本、可用更新、服务设置和健康检测。Codex 的卸载操作只移除 PowerContext 管理的文件和注册，保留服务数据、记忆、空间和绑定。MiniMax Code 在宿主内确认首次加载和移除插件，Desktop 不提供自动卸载按钮。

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

### 5. 管理功能不可用时

缺少或无法验证 Ops 时，停止本地发现与变更，提示“Agent 管理暂不可用”，提供检查安装与重试入口。当前服务的记录独立可用。“接入其他 Agent”是用户主动选择的入口。默认安装失败、Ops 出错或平台不支持时，不自动转到提示词流程，也不绕过原有审批。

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
独立 Ops 生产者（src/powercontext/ops/）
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

`powercontext setup`、`powercontext doctor` 和 Desktop Ops 对相同输入应得出一致的配置位置、所有权和写入影响判断。优先复用 `cli/system.py`、`cli/minimax.py`、`cli/transport.py` 中已有的纯业务逻辑。只有多个入口需要相同规则或终端交互妨碍复用时，才抽出对应职责。例如，共享逻辑判断变更是否需要确认，CLI 在终端询问，Desktop 展示审批弹窗。保留 CLI 的显式目标、批处理、输出与退出码。无需预先迁移所有宿主或规定新的包结构。Agent 启动、进程托管与服务编排超出本 RFC 范围。

**识别配置和授权变更分开处理**。`host_id` 标识宿主类型。Desktop 只允许对当前用户可信主目录下的 `~/.codex` 和 `~/.minimax` 自动操作，Windows 使用对应的用户主目录。按平台文件系统身份去重。共享默认目录的两个客户端只展示一张卡片。默认目录名称不能证明所有权。遇到目录重定向、符号链接、重解析点、外部管理或所有权不明时，禁止自动变更。

1. 只读发现检查默认位置和已知的本机 PowerContext 安装、连接记录。已知的覆盖项（如 `CODEX_HOME`、`MINIMAX_DATA_DIR`、`MAVIS_DATA_DIR`）只提供线索，不改变 Desktop 目标。受限环境中不可见的变量不作推断。禁止扫描第三方客户端目录、执行 shell 或主动读取其他位置的插件、凭据和数据库。只有其他配置的证据时，不因找到同名程序而推断应创建默认配置。
2. 只读发现仅为确认可管理的默认目标返回 `instance_ref`，由适配器对带版本、长度前缀的宿主类型、规范配置根目录和目录的文件系统身份计算本地 SHA-256 摘要。目录尚未创建时，仅允许已确认采用默认位置且没有其他配置歧义的首次安装，绑定其已验证的父目录和预期缺失状态。创建后重新发现。该引用仅用于本机选址，不代表所有权，不作为凭据或跨设备身份，不上报给 Server 或 Gateway。重命名或搬迁后重新发现，不能按名称继承历史。只读发现不写入 ID。
3. 在验证、预检、执行和恢复时重新确认默认目录、文件系统身份、所有权和全部写入范围。把确定的目录显式传给安装器，不得重新从环境变量或上次保存的位置选址。`cli/transport.py` 中的 `hosts[host_id]` 是按类型共享的设置。即使 MiniMax 有分目录安装记录，也不得覆盖另一份配置的连接或凭据。冲突操作从 `supported_actions` 移除，在执行端再次拒绝。保留 CLI 原有的显式目录选择能力。

### 1.2 使用证据与 Gateway 的边界

本地检测回答“配置是否可用”。记忆使用记录回答“这份配置在这个服务上成功做过什么”。两者独立更新。无需 Gateway 即可使用 MCP 或 Hook，也无需运行 Server 即可检查本机配置。

| 来源 | 能证明的事实 | 不能单独证明的事实 |
| --- | --- | --- |
| 本机配置和隔离验证 | 已安装、已启用或探针通过 | 真实会话调用了记忆 |
| 插件、MCP 或 Hook | 由可信绑定关联的操作结果 | 其他客户端共用同一服务时的来源 |
| Gateway | 有标识的会话或模型请求经过网关 | 本机配置身份、记忆命中或模型采纳结果 |

仅当来源、接入身份、目标服务和当前绑定有效期均可验证时，展示成功保存或非空查找的操作种类与时间。配置存在、插件加载、心跳、工具列表、空结果、网关流量和用户打开说明均不能证明记忆命中或模型采纳。缺少可信来源时显示“尚未确认使用”。

### 1.3 接入身份与实际使用归属

| 标识 | 作用 | 生命周期 |
| --- | --- | --- |
| `host_id` | 区分 Codex、MiniMax Code | 宿主类型 |
| `instance_ref` | 让 Ops 在本机重新定位默认配置 | 目录身份改变后失效，仅在本机使用 |
| `installation_id` | 标识一份 PowerContext 接入 | 成功接入时生成，卸载后失效 |
| 会话 ID | 关联一次对话 | 同一接入可产生多个会话 |

1. **创建与保存**。只读发现不生成持久 ID。用户批准接入时，安装端用安全随机数生成不含路径、设备或用户信息的 UUIDv4，和接入记录一起原子提交。失败回滚，重试同一操作复用同一值。已有无 ID 的接入仍可用，直到显式批准绑定。通过提示词接入时，由支持该契约的安装工具生成 ID，Desktop 不修改其目录。此 ID 与远程 Skill 分发的 `installation_id` 属于不同用途，不能混用。
2. **服务验证**。支持该能力时，由经过授权的用户把接入与目标服务绑定。服务核对安装专属的可撤销凭据或等效的可信通道，将接入关联到当前主体、服务和绑定代次。ID 只用于关联，不能认证、授予空间权限或替代现有鉴权。多个客户端共用同一接入时只能归属到该接入，不能推断具体客户端。
3. **记录结果**。优先从已有认证请求的执行结果取得事实，无需定时心跳。支持关联的插件、MCP 或 Hook 通过已验证的绑定发起操作。Gateway 仅在有可信来源绑定时关联请求，不从会话、模型名或请求正文推断安装身份。由服务确认保存成功或查找有结果，向有权限的 Desktop 提供该绑定最近一次成功操作的类型与时间。无需传输提示词、记忆正文、文件路径或密钥。其他接入的活动不能计入默认卡片，也不授予本机写权限。
4. **变更与撤销**。升级和临时停用保留 ID，停用状态优先于历史记录。切换服务时终止旧关联并建立新的绑定代次。卸载后撤销绑定，重装生成新 ID。若旧服务离线，立即在本地停止归属并标明远端撤销未确认。拒绝过期、乱序覆盖、重复和旧代次事件。出现复制冲突或无法区分来源时停止归属，要求重新绑定。

这是接入身份的设计契约。Phase 1 和 Phase 2 的本机能力均不依赖新增网络接口。服务或宿主不支持经验证的绑定时，保留配置状态并显示使用未确认。新增注册、撤销、查询接口、存储迁移及 Gateway 传输变更需在相应实现前评审。

### 1.4 本地发现与服务记录的合并

`agent_discover` 只读取本机默认配置和已知的其他位置线索，不发网络请求。Desktop 通过独立的已授权 Server 客户端读取当前服务支持的接入记录，限制返回范围并按需分页。结果仅限当前用户有权查看的绑定。两条路径分别维护加载、错误与刷新状态。

| 观察结果 | Desktop 行为 |
| --- | --- |
| 仅发现本机默认配置 | 展示本机事实和允许的操作，无可信记录时使用情况未确认。 |
| 本机接入与服务记录匹配 | 在同一张卡片上展示最近一次成功保存或非空查找，保留停用、服务停止等当前状态。 |
| 仅有服务记录 | 在“服务中的其他接入”只读展示，不推断本机目录或授予操作权限。 |
| 仅有其他位置线索 | 展示来源提示和接入提示词，不把线索当作已连接记录。 |
| 两个来源都没有记录 | 保留两张常驻卡片及“接入其他 Agent”。仅在本地检查成功后显示未检测到默认配置。 |

只有目标服务、当前授权主体、`installation_id` 和绑定代次都匹配并通过服务验证，才把结果合并到本机卡片。不能按 `host_id`、名称、目录提示、地址或会话 ID 猜测。切换服务、账户或绑定时清除旧关联，丢弃过期响应。服务不可用时保留本机操作能力范围，历史数据必须标明时间和未刷新状态。服务不支持查询时，显示“使用情况未确认”。不要求任何插件持续上报在线状态。

## 2. 宿主认证层级与平台对齐

常驻卡片、提示词列表和自动操作分别决定。自动操作受以下两份清单约束。
1. `integrations/capabilities.toml`（声明的可用性、profile 与能力矩阵）
2. Desktop 发布绑定的固定白名单（`desktop/src-tauri/src/ops_bridge/` 与 `src/powercontext/ops/agents.py`）

### Phase 1 和 Phase 2 的首批验收目标（Tier A）

仅纳入 Codex 和 MiniMax Code。Codex 支持 MCP 与 Hook，MiniMax Code 使用 MCP，仍处于实验阶段。两者分别验收，MiniMax 的快照检查不能证明真实会话已使用记忆。

下表的自动操作仅适用于受支持且所有权明确的默认配置。环境变量和 CLI 参数可以指向其他位置，不能扩展 Desktop 自动管理范围。

| `host_id` | 显示名称 | 核心配置位置 | 空间绑定类型 | 启用/停用 Switch 支持 | Phase 2 自动卸载支持 |
| --- | --- | --- | --- | --- | --- |
| `codex` | Codex | `~/.codex`（`CODEX_HOME`）、插件缓存 `.mcp.json`、`credentials.json` | `workspace_dynamic` | 支持（`codex plugin` `enabled` 状态） | 支持（`CodexInstaller.remove`） |
| `minimax` | MiniMax Code | `~/.minimax`（`MINIMAX_DATA_DIR`）、`plugins/powercontext`、`mcp.json` | `workspace_dynamic` | 支持（`mcode plugin enable/disable powercontext@local` 与 `mcp.json` `enabled`） | 暂不支持（无 `remove()`；省略 `"uninstall"`，卡片引导在 MiniMax Code 内移除） |

### 后续渐进扩展层级（Tier B — 逐宿主认证后接入）

`claude-code`、`dsh`、`opencode`、`zcode`、`kimi-code`、`pi`、`workbuddy`、`hermes`、`openclaw`。

Desktop 按稳定的 `host_id` 维护卡片顺序、提示词模板和指南映射。提示词选择器排除已有卡片的宿主。选择器中的条目不得扩大 Ops 白名单、触发本机探测或赋予写权限。后续宿主完成相应平台的发现、所有权、操作隔离及真实环境验收后，可在发布清单中提升为常驻卡片，同时从选择器移除，保留该卡片的专属提示词和已有接入身份。无需改变现有卡片的顺序或将数量硬编码为两个。

宿主仅开放经过认证的操作。没有安全自动卸载能力的宿主（`minimax`、`hermes`、`openclaw`，见 `src/powercontext/cli/installation.py`）必须在 `supported_actions` 中省略 `"uninstall"`。不支持无损启停时省略 `"toggle_enabled"`。

## 3. 两级探测模型、版本解析与自包含安装

### 3.1 配置发现和可执行文件定位

`desktop/src-tauri/src/ops_bridge/trust.rs` 有意使用 `env_clear()` 并仅提供极简系统 `PATH`（POSIX 为 `/usr/bin:/bin:/usr/sbin:/sbin`；Windows 为 `%SystemRoot%\System32`）。**严禁**通过执行用户交互式登录 shell（`.zshrc`、`.bashrc`、PowerShell profile）来恢复 `PATH`，因为用户 shell 脚本可能卡死、输出污染标准输出或执行不受信任代码。

按第 1.1 节确定目标。仅在可信系统路径、平台应用目录和适配器支持的位置查找程序。可执行文件位置不能证明当前配置来源。未找到程序时，仅对已确认的默认配置保留端点与状态，返回 `config_only_cli_not_found`，禁用依赖该程序的操作。其他位置仅提供提示词和指南。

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

`hosts` 每种宿主最多返回一条默认目录状态。`instance_ref` 是 64 位小写十六进制字符串。目标不明或仅有其他位置时返回 `null`，`supported_actions` 为空。Phase 1 只允许只读操作。`other_configurations` 单独返回有界的提示列表，允许同一宿主出现多次，不携带操作、引用或凭据。`source` 为 `installation_record`、`connection_record` 或 `known_override`，`location_hint` 只显示隐藏用户目录和中间路径的安全短标签，不能安全展示时为 `null`。不将提示写入日志或诊断导出。说明链接按 `host_id` 映射到受信任的集成指南。下例展示默认配置和一条其他位置记录。

卡片按 `host_id` 关联发现结果。未请求的宿主、缺失或不完整的响应不等于 `not_installed`。成功检查未发现默认配置时，使用明确的未检测到状态。常驻卡片和提示词列表都不向 Ops 传入未经授权的目标。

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
  ],
  "other_configurations": [
    {
      "host_id": "minimax",
      "source": "installation_record",
      "location_hint": "~/…/work-profile"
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
  "endpoint_digest": "63767aa5615dabadd32b93fdf0db0c7190c850062ba568114ea4f28b6cdc9e71",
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
    { "id": "authorization", "status": "ok", "code": "credential_configured" },
    { "id": "mcp_tools", "status": "ok", "code": "tools_discovered", "count": 63 },
    { "id": "server_liveness", "status": "ok", "code": "server_live" },
    { "id": "mcp_access", "status": "ok", "code": "mcp_authorized" }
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
  - 进入页面、用户手动刷新或完成接入后，若当前服务支持且已授权，独立刷新接入记录。合并重复的在途请求，切换上下文时取消或忽略旧请求。复制提示词不触发刷新。

## 6. 安全、隐私与凭据交接

1. **渲染层零密钥暴露**：
   - `agent_discover` 仅在本地检查权限、格式与 URL 绑定，不联系服务。存活检查通过后，`agent_verify` 重新核对实例，使用宿主选定的凭据，在同一端点探测 MCP 初始化。该请求直连服务，不跟随重定向。只有 `authorization.py` 读取并使用 `credentials.json` 内的 Codex 助手令牌。凭据和响应正文不会进入 Desktop IPC。
   - Phase 2 中当 `credential_mode` 为 `write_from_profile` 时，渲染层只传 `profile_id`。Rust 在验证用户批准的 `plan_id` 与该 Profile 规范化端点完全一致后，从系统安全存储（`desktop/src-tauri/src/credentials.rs`）读取 Bearer token，并通过私有一次性 `0600` 临时文件描述符（或 `PowerContext/Ops` 下读取后立即 unlink 的私有文件句柄）交给 Ops 子进程——**严禁**通过 `argv`、进程可见环境变量、`plan` JSON、`bridge-operations.json` 或日志传递。
2. **随包产物与托管运行时完整性校验**：
   - 随包分发的插件静态文件/归档以及任意托管运行时二进制均纳入发布清单的 SHA-256 校验链，拒绝任何符号链接、路径逃逸或哈希漂移。
3. **原子化写入与保留用户原有配置**：
   - Phase 2 所有文件修改统一复用 `powercontext.cli.installation.publish()` 的备份-替换-回滚机制，确保中途失败自动恢复，且绝不改动用户原有的第三方 MCP、插件与其他宿主设置。
4. **禁止静默接管**：
   - 验证、预检、执行和恢复仅接受第 1.1 节的默认目标。拒绝伪造引用及任何带原始路径的输入。在同一写入锁内重新核对目标、所有权、写入范围和 `before_digest`，变更时返回 `plan_stale`。预检时记录目录尚不存在的首次安装，仅允许按计划在该默认位置创建目录，后续验证与恢复核对新目录身份。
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
5. **发现其他位置的 MiniMax Code 配置**：
   - 安装记录指向非默认目录。Desktop 展示脱敏位置和来源，用户预览并复制接入提示词，在对应客户端核实配置并批准安装。如果目标不明确，停止安装。
   - 用户在该客户端查到了记忆。若服务验证了该接入，结果出现在“服务中的其他接入”，不影响本机默认配置卡片。只有宿主名称时仍不能确认归属。
6. **没有发现本机默认配置**。Codex 和 MiniMax Code 都显示“未检测到默认配置”。用户可从 Codex 卡片直接获取 Codex 提示词，或在“接入其他 Agent”中选择 Claude Code 后预览 Claude Code 提示词。复制操作不新增卡片，也不修改接入状态。

## 8. 分阶段实现路径与验收标准

Phase 1 交付常驻卡片、只读本地发现、按能力展示的服务记录及提示词选择与预览复制。Phase 2 增加经审批的默认配置变更。第 1.3 节的跨组件身份关联独立验收。服务尚不支持时不得模拟结果，也不阻塞本机功能。

### Phase 1 — 只读发现、双版本与健康观测、手动刷新及隔离验证

1. **Ops 生产者（`src/powercontext/ops/`）**：
   - 按第 1.1 节复用目标与所有权规则。`ops/agents.py` 负责协议转换。为 Codex 和 MiniMax Code 提供 Tier 1 只读发现、版本与停用状态和 Tier 2 隔离验证，覆盖 [#3085](https://github.com/oceanbase/powercontext/issues/3085) 的进程回收、临时 `CODEX_HOME` 与 MiniMax 快照。
   - 在 `protocol.py` 与 `__main__.py` 扩展 `protocol_version: 2` 的 `agent_discover`、`agent_verify`，不要求本机 Server 已安装。
2. **Desktop 原生桥接层（`desktop/src-tauri/`）**：
   - 在 `ops_bridge/` 新增 `agent_discover` / `agent_verify` 线协议解析器、`agent_endpoint()` URL 校验、独立只读发现通道与规范化 Profile 关联。
   - 在 `commands.rs` 暴露 `ops_agent_discover`、`ops_agent_verify` 并重新生成 `desktop/ui/src/generated/ipc.ts`。
3. **Desktop 前端（`desktop/ui/src/app/`）**：
   - 从支持清单渲染两张首期卡片，按发现结果更新状态，移除发布版 `agents = []` 限制。提供卡片专属提示词和其他宿主选择器。Ops 不可用时保留卡片并禁用管理操作。
   - 通过原生 Server 客户端按能力查询接入记录。按第 1.4 节合并已验证结果，单独展示无法关联到本机的服务记录。
   - 补齐中英文文案、WCAG 2.1 AA 键盘/读屏可访问性与非纯色状态指示。
4. **Phase 1 验收标准**：
   - Python 单测与夹具测试：覆盖全部 `integration_status`（含 `disabled`）/ `credential_status` / `binding_scope_kind` 状态、双版本与 `update_available` 判定、损坏配置、符号链接防护、零密钥泄漏及超时后的进程组回收。
   - Rust 单测与 mock helper 测试：覆盖重复 JSON 键拒绝、未知字段拒绝、host 白名单校验、本地回环与 HTTPS 关联、并发通道隔离与超时处理。
   - 验证默认配置、共用默认目录、仅有其他位置、两者并存、过期记录和来源不明的情况。CLI 能保留显式目标，Desktop 不采纳自定义目录。确保其他目录不触发探针、配置读取或写入，未知引用不能操作。覆盖相同域名下不同路径前缀与回环别名。
   - 前端 Vitest 测试：覆盖方案 A 卡片布局、已启用/已停用/已停止/离线/纯远程/需修复/有可用更新/Ops 不可用状态，以及刷新失败保留旧数据的行为。
   - 覆盖零条、一条、两条发现结果，部分响应、加载、失败、平台未验收和仅有服务记录时卡片仍在。验证卡片直接生成对应提示词，选择器不重复列出卡片宿主。切换宿主时检查模板、指南、地址授权和复制状态。用新增宿主验证扩展为第三张卡片后不重复展示、不扩大其他宿主权限。
   - 验证仅配置、空查找、探针通过和来源不明均不会生成使用记录。验证可归属的保存与查找结果分别展示，服务停止优先显示，Ops 缺失时无备用安装入口。
   - 覆盖两条路径各自失败、服务不支持查询、相同宿主的不同接入、切换账户后旧响应到达及记录分页。仅服务可见的接入没有本机操作。
   - 验证预览与剪贴板逐字一致、地址仅经主动选择后复制、无凭据与私有路径。复制不写配置、不生成 ID、不标记成功。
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
   - 验证环境覆盖、共享连接冲突、目录替换与恢复不会使操作转向其他位置。只发现其他目录时禁止创建默认配置。逐字节核对其他配置及凭据保持不变。
   - 分别验证目标不明时停止、用户拒绝时不写入以及批准后对正确配置的实际接入。界面测试不能代替真实宿主验收。

### 接入身份验收

验证接入失败回滚、重试幂等、升级和停用保留身份、换绑及卸载后旧事件失效、重装产生新身份。覆盖共享令牌、自报 ID、复制冲突、重复或乱序事件、离线撤销和不同服务间的隔离。分别报告真实插件、MCP 和 Gateway 的证据。没有可信绑定的组合只展示未确认状态。

# Drawbacks

- **Ops 协议面与打包体积扩大**：在保留 `protocol_version: 1` 的同时维护 `protocol_version: 2`，会在 Python 与 Rust 两端增加 Schema 维护成本；随包携带离线插件产物会小幅增加 Desktop 安装包体积（静态插件文件合计在数 MiB 量级，但换来无 `git`/无网依赖的高成功率一键安装）。
- **Ops 分发依赖**：提供 Agent 管理的发行包必须包含可验证的 `resources/ops`。开发环境也需要有效的 Ops 绑定。
- **发现范围有限**：第三方配置可能没有本机记录。提示词能引导核对，不能保证宿主拥有所需权限或暴露真实配置位置。无法确认时停止，用户仍可查看指南。
- **宿主差异**：配置与插件机制会变化。对两条路径共用的规则进行一致性测试，逐宿主和平台验收后再开放相应操作。

# Rationale and alternatives

1. **维持现状，仅保留手动提示词复制（`ConnectAgentDialog` 现状）**
   - *未采纳*：单靠复制无法判断是否接入成功。保留提示词用于非默认环境，同时通过本地发现和可信服务记录分别展示配置和使用结果。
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

哪些宿主能在现有认证操作中可靠携带接入绑定，哪些只能展示配置状态？对仅经 Gateway 接入的请求，哪些可信来源可以支持归属？

# Future possibilities

- **扩展常驻卡片**：按照第 2 节的验收标准逐步增加宿主。首期的两张卡片不构成长期数量限制。
- **Gateway 模型路由感知**：对支持本地 PowerContext gateway 路由的宿主（如 [RFC 3003](3003-dsh-gateway-model-route.md) 中的 DSH），在卡片与体检单中区分“仅插件提示词采集”与“gateway 完整回合采集”。
- **工作区绑定浏览器**：待 Server 暴露有界 `scope_bindings` 列表接口后，在独立“项目空间绑定”入口中直接展示所有已绑定的本地项目目录列表并支持一键解绑/重绑。
