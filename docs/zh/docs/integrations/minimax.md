---
status: community
title: MiniMax Code
description: 为 MiniMax Desktop 市场插件配置 PowerContext 连接，或使用 CLI 管理本地插件。
icon: minimax
---

# MiniMax Code

`community` · `experimental`

PowerContext 插件提供 `powercontext-project-context` Skill 和 MCP 连接。MCP 会话由 MiniMax 管理。插件不启动 Server，也不自动采集对话。

桌面用户从市场安装插件，再在应用里添加个人 MCP 连接。本地 CLI 安装在下文单独说明。

## 前提与版本

先启动 [PowerContext Server](../get-started/install-and-run.md)，并确认 MiniMax 已经能进行模型对话。下面以同一台电脑上的 `http://127.0.0.1:8000` 为例。连接远程 Server 时，改用实际的 HTTPS 地址，并在末尾加上 `/mcp`。

如果 Server 开启了认证，准备好访问令牌。个人服务的安装摘要会指出环境文件路径，令牌在其中的 `POWERCONTEXT_SERVER_AUTH_TOKEN`。详见[个人 Server 配置](../operate/deploy-server.md)。这里使用 Server 令牌，不是模型服务的 API key。不要把令牌放进聊天消息或截图。未开启认证时，请求头留空。

本次桌面验证使用 macOS、MiniMax Desktop 3.1.23、市场插件 0.2.1 和 PowerContext Server 1.6.1。插件 manifest 版本独立于 Server 版本。其他桌面版本和平台需要各自验证。下文的 Linux CLI 验收是另一组结果。

## 使用插件市场

配图使用 MiniMax 的中文界面；切换语言后，菜单名称会相应变化。

### 1. 安装并启用 PowerContext

打开 MiniMax Desktop 的插件市场，搜索 **PowerContext** 并安装。到已安装插件列表中确认它已启用。保持这个市场插件启用，才能使用它提供的 Skill。

![MiniMax Desktop 管理页中已启用的 PowerContext 插件](../../../assets/integrations/minimax/market-plugin.png)

### 2. 添加个人 MCP 连接

打开**插件·技能 → 管理 → MCP → 添加服务器**，选择**表单**。如果列表中已经有 `powercontext` 连接，打开它的省略号菜单，选择**编辑**，不要重复添加。

| 字段 | 填写内容 |
| --- | --- |
| Server 名称 | `powercontext` |
| 传输方式 | `Streamable HTTP` |
| URL | `http://127.0.0.1:8000/mcp` |
| 启用 | 开启 |

![MiniMax MCP 表单中的名称、Streamable HTTP 传输类型和 Server URL](../../../assets/integrations/minimax/mcp-connection-form.png)

如果 Server 开启了认证，在同一表单中向下滚动，展开**高级选项 → 请求头**，点击**添加请求头**：

| 字段 | 填写内容 |
| --- | --- |
| 键 | `Authorization` |
| 值 | `Bearer <PowerContext 服务访问令牌>` |

将占位文字替换为实际令牌，保留前面的 `Bearer` 和其后的空格。使用这个 Bearer 请求头时，OAuth 字段留空。值输入框可以隐藏内容，截图时请保持隐藏。点击**添加服务器**或**保存更改**保存连接。表单会保存个人 MCP 配置，不需要手工编辑 `mcp.json`。

![MCP 高级选项中的 Authorization 请求头，值已隐藏](../../../assets/integrations/minimax/mcp-auth-form.png)

图中使用的是已隐藏的示例值，实际配置时请填写自己的 Server 令牌。

### 3. 测试连接并实际调用工具

在 MCP 列表中打开 `powercontext` 条目的省略号菜单，点击**测试连接**。测试成功说明 MiniMax 能连接服务并获取工具。

![在 MiniMax Desktop 中测试个人 PowerContext MCP 连接](../../../assets/integrations/minimax/test-connection.png)

然后发起对话，必要时用 `@` 选择 PowerContext，并发送：

> 请使用已配置的 PowerContext MCP 连接调用 `list_scopes`，列出可用的 Scope。不要创建或修改任何内容；如果调用失败，请报告实际错误。

检查 MiniMax 是否展示了真实的工具调用及返回结果。新 Server 返回空的 Scope 列表也可以是成功响应；模型仅口头表示“已连接”不能代替工具结果。确认可用后，可以按 [MiniMax 使用示例](https://powercontext.oceanbase.io/zh/blog/building-durable-project-context/)保存和检索项目决定。

在上述版本组合中，个人连接获取了 63 个工具，通过了界面的**测试连接**，也完成了真实的 `list_scopes` 和 `continue_handoff` 调用。具体验证范围和未验证项见[验收记录](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md#desktop-marketplace-acceptance)。

### 官方插件仍然报告 401 时

市场插件 0.2.1 声明了本地 MCP 地址，但没有 Authorization 请求头。Desktop 3.1.23 会分别加载这条连接和个人 MCP 连接。添加个人条目不会覆盖官方连接。

- **两条连接并存**：官方连接访问受保护 Server 时可能返回 `401`。个人连接仍可用，市场插件的 Skill 也仍然可用。
- **核对个人连接**：测试个人条目，并检查真实工具结果。如果 MiniMax 提供了多组 PowerContext 工具，以当前工具清单里可用的个人连接命名空间为准。名称和数字后缀并不固定。个人连接也返回 `401` 时，检查 URL 和 Server 令牌。
- **不要改市场包**：不要修改市场插件的缓存，也不要把凭据写进分发包。市场插件通过 MiniMax 更新。下文的 `setup` 和 `config agent minimax` 管理的是 `plugins/powercontext` 下的本地安装，不会更新市场插件包。

## 安装与选择目标

本节及下文的 CLI 配置、升级和诊断章节适用于 `powercontext setup minimax` 管理的本地安装。上面的桌面市场流程不需要执行这些命令。

需要 Python 3.11+ 和 PowerContext CLI。CLI、Server 和本地插件应来自同一仓库 revision。使用发布版本时，通过 `--ref` 指定与 Server 匹配的仓库 tag。远程 ref 沿用现有分支和标签约定；安装指定 commit 时，先在本地检出，再使用 `--source`。

> [!WARNING]
> 官方 npm CLI `@minimax-ai/code` 0.6.9 与 0.7.2（Linux x86_64、Node.js 22.23.3）的仅插件 MCP 路径尚未通过可靠性验收：宿主可能报告插件已连接，但模型无法获取工具，包括通过 `tool_search`。升级到 0.7.2，或 setup、doctor 通过，都不能排除这一限制。这组 CLI 结果不能用来判断 Desktop 3.1.23。命令、诊断产物和证据边界见[验收记录](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md)。

已验证的官方 CLI 0.7.2 安装流程同时保留 setup 创建的已启用私有 `powercontext` MCP 条目和完整本地插件：通过私有连接提供 MCP 工具，并保留插件 Skill。在这些官方 npm 版本中删除或禁用私有条目后，会依赖尚未通过验收的仅插件路径。setup 会保留既有禁用偏好；如果选择使用这条已验证路径，请在 `mcp.json` 中显式启用该私有条目，再运行 `powercontext config agent minimax` 并重启 MiniMax。

```bash
powercontext setup minimax

# 使用本地仓库根目录或原生插件目录
powercontext setup minimax --source /path/to/powercontext

# 使用与 Server 匹配的分支或标签
powercontext setup minimax --source oceanbase/powercontext --ref <matching-tag>

# 显式指定 MiniMax 数据根目录与可执行启动程序
powercontext setup minimax --source /path/to/powercontext \
  --minimax-data-dir "/path/to/MiniMax data" \
  --minimax-command /path/to/mcode
```

交互式 `powercontext setup` 与多宿主安装同样支持 MiniMax：

```bash
powercontext setup codex minimax --source /path/to/powercontext --json
powercontext doctor minimax --json
```

### 目标目录与启动程序解析

- **数据根目录**：安装目标为 `<数据根目录>/plugins/powercontext`（包含隐藏文件、Skill 引用、图标和许可证）。解析优先级为 `--minimax-data-dir`、非空 `MINIMAX_DATA_DIR`、非空 `MAVIS_DATA_DIR`、已保存的安装目标；若均未提供，安装器会通过所选 CLI 的 `plugin marketplace list --json` 查询本地目录，缺少 CLI 时默认使用 `~/.minimax`（若设置了 `MAVIS_PROFILE` 或使用自定义/旧版 build，请显式传入 `--minimax-data-dir`）。
- **启动程序**：按 `--minimax-command`、相同数据根目录已保存的启动程序、`PATH` 中的 `mcode` 依次解析；显式或已保存路径无效时将在安装前报错。`setup` 会保存解析结果供后续 `doctor minimax` 与 `config agent minimax` 使用（目录环境变量优先级仍高于已保存目标）。

## 使用仅插件路径的源码修复

[MiniMax 就绪性修复](https://github.com/hidb4ai/minimax-code/commit/0ea69bd04c90cc151cae2eff9d5b7b4465d3c7dc)会在本轮工具采集前等待插件 MCP 发现及工具清单发布完成。该补丁基于 MiniMax 0.7.2 分支构建，上游进度见[问题单 #570](https://github.com/MiniMax-AI/minimax-code/issues/570)。

如需构建带该补丁的启动器（使用 Node.js 22.23.3 与仓库固定的 pnpm 版本）：

```bash
git clone --branch fix/plugin-mcp-turn-readiness-0.7.2 https://github.com/hidb4ai/minimax-code.git
cd minimax-code
git checkout 0ea69bd04c90cc151cae2eff9d5b7b4465d3c7dc
pnpm install --frozen-lockfile
pnpm build
powercontext setup minimax --source /path/to/powercontext \
  --minimax-data-dir "/path/to/MiniMax data" \
  --minimax-command "$PWD/dist/cli.js"
```

启动同一 `dist/cli.js` 时需将 `MINIMAX_DATA_DIR` 设为对应的数据目录。`setup` 会记录该启动器供后续配置与诊断使用；切回官方未修复启动器并禁用私有条目时，仍会受限于仅插件 MCP 问题。详见[验收记录](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md)。

## 配置受保护或远程 Server

本地 `setup` 默认连接本地 Server，或保留原生 MCP 配置里的现有 endpoint。切换连接时传入 `--server-url`：

```bash
powercontext setup minimax --source /path/to/powercontext \
  --server-url https://memory.example
```

- **凭据提供与权限保护**：可通过进程环境或 `--env-file` 传入 `POWERCONTEXT_MINIMAX_AUTHORIZATION`（或共享变量 `POWERCONTEXT_CLIENT_API_TOKEN`）。安装器会在 `<数据根目录>/mcp.json` 中写入字面量 Bearer header，并同步至已启用私有连接的 `plugins/powercontext/powercontext.mcp.json`（源码包与安装记录均不含凭据；Linux/macOS 上新建或更新的连接文件仅限所有者读写，Windows 请配置对应 ACL）。配置须使用字面量 URL 与 header，不支持 `${TOKEN}` 占位符。
- **合并与保留策略**：`setup` 仅更新 PowerContext 服务条目，完整保留其他 MCP 服务、自定义 header 与既有禁用偏好。当私有条目缺失或已禁用时，升级会保留插件当前配置；私有条目禁用时，只有通过 `--server-url` 或环境变量显式指定新端点才会改写其 URL，仅传入新凭据则只轮换该条目的凭据而不自动启用。结果中的 `private_mcp_state` 字段标明私有条目当前状态。向带鉴权的新端点迁移时须显式提供新凭据。
- **双连接同步**：MiniMax 会分别加载私有连接与插件内连接（工具名可能分别带有 `powercontext` 与 `powercontext_2`）。私有条目启用时，`setup`/`config` 会同步两边连接的 URL 与 header；私有条目禁用且未显式指定端点时，插件内连接保持不变。`doctor` 检测到已启用连接两端不一致时会报错，此时重新运行 `setup` 或 `powercontext config agent minimax` 即可同步。`setup` 的远程 HTTP 同意仅作用于 PowerContext 自身请求，不影响 MiniMax 的原生 TLS 策略，远程连接建议使用 HTTPS。

## 重复安装、升级与恢复

重复执行 `setup` 可升级指定 source/ref 的插件：

- 安装器在 PowerContext 数据根目录维护受管理文件摘要，并按 MiniMax 数据目录区分目标。升级会更新受管理文件、移除未修改的旧版文件，并保留用户新增文件及其他插件。
- 若受管理文件被本地修改、新路径与用户文件冲突或已有非托管同目录插件存在差异，安装器会在替换前终止。请先将自定义修改备份到 MiniMax 的 `plugins` 目录之外（保留私有连接配置），清理冲突后重试（请勿在 `plugins` 的另一个子目录保留重复的 PowerContext 插件）。与安装包内容完全一致的手工安装会被自动接管并保留额外用户文件。
- 发布包失败时会还原原包与归属记录；配置连接失败时会还原原私有与共享配置。若中断后留有恢复备份，请按提示完成恢复后重试。

## 理解验证结果

- **`package`**：原生 manifest 及其引用的本地资源完整。
- **`native`**：在临时快照中由 MiniMax 加载本地 `powercontext` 插件及其启用状态，校验版本匹配以及 Skill、MCP 数量达到预期（若命令成功但列表遗漏插件，检查仍判为失败）。
- **`server_liveness` / `server_readiness`**：目标 Server 可达并报告就绪状态。
- **`server_access`**：CLI 使用当前生效的原生请求头访问 Server info，确认网络与鉴权配置可用。

- **检查范围**：这些检查面向本地安装。原生验证需要 `mcode`，或通过 `--minimax-command` 提供可执行启动程序。
- **缺少 CLI**：文件会报告为已安装，原生验证降级，整体退出码非零。桌面市场安装是否可用，以界面里的连接测试和真实工具调用为准。缺少 CLI 或本地 `plugins/powercontext` 目录，只说明本地安装未完成。
- **只读诊断**：`doctor` 不安装包、不改写配置、不启用插件，也不初始化真实数据目录。原生 CLI 只在私有临时快照里读写运行记录，完成后删除快照。验证需要临时空间保存插件，以及用于读取启用状态的原生数据库和 WAL 副本。无关会话和 provider 状态不会进入这次诊断。不支持的原生状态格式会明确报错。
- **首次诊断**：首次 `setup` 之前，使用原生启动程序时请提供 `--minimax-data-dir` 或目录环境变量。`doctor` 不会启动真实家目录里的宿主来探测目标。

安装或升级后，在 MiniMax `/plugins` 界面按 `Ctrl+R` 刷新 Local 列表或重启 MiniMax。如需通过 CLI 启用，为所选启动程序设置 `MINIMAX_DATA_DIR` 后执行 `plugin enable powercontext@local --json`，再运行 `doctor` 确认并在宿主会话内核对工具。

## 移除插件

由于 MiniMax 自身维护插件的启用状态记录，`powercontext setup minimax --remove` 暂不支持直接卸载。如需移除，请在 MiniMax 客户端内禁用并卸载该插件。
