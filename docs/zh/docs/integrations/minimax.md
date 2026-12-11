---
status: community
title: MiniMax Code
description: 为 MiniMax Desktop 市场插件配置 PowerContext 连接，或使用 CLI 管理本地插件。
---

# MiniMax Code

`community` · 实验性

PowerContext 插件提供 `powercontext-project-context` Skill 和 MCP 连接。MCP 会话由 MiniMax 管理。插件不负责启动 Server，也不会自动采集全部对话。桌面用户可以从市场安装插件，再在应用中添加个人 MCP 连接；本地 CLI 安装在下文单独说明。

## 前提与版本

先启动 [PowerContext Server](../get-started/install-and-run.md)，并确认 MiniMax 已经能正常进行模型对话。下面以同一台电脑上的 `http://127.0.0.1:8000` 为例。连接远程 Server 时，改用实际的 HTTPS 地址，并在末尾加上 `/mcp`。

如果 Server 开启了认证，准备好它的访问令牌。个人服务的安装摘要会指出环境文件路径，令牌保存在其中的 `POWERCONTEXT_SERVER_AUTH_TOKEN`；详见[个人 Server 配置](../operate/deploy-server.md)。这里使用的是 Server 令牌，不是模型服务的 API key。不要把令牌放进聊天消息或截图。若未开启认证，请将请求头留空。

本次桌面验证使用 macOS、MiniMax Desktop 3.1.23、市场插件 0.2.1 和 PowerContext Server 1.6.1。插件 manifest 版本独立于 Server 版本。其他桌面版本和平台需要各自验证；下文的 Linux CLI 验收属于另一组结果。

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

市场插件 0.2.1 声明了本地 MCP 地址，但没有 Authorization 请求头。Desktop 3.1.23 会分别加载这条连接和个人 MCP 连接：添加个人条目不会覆盖官方连接。因此，官方连接访问受保护 Server 时可能返回 `401`，同时个人连接仍可用，市场插件的 Skill 也仍然可用。

请测试个人条目，并检查它的真实工具结果。如果 MiniMax 暴露了多组 PowerContext 工具，以当前工具清单中可用个人连接的命名空间为准；名称和数字后缀并不固定。如果个人连接也返回 `401`，检查它的 URL 和 Server 令牌。

不要修改市场插件的缓存，也不要把凭据写进分发包。市场插件通过 MiniMax 管理更新。下文的 `setup` 和 `config agent minimax` 同步操作管理的是 `plugins/powercontext` 下的本地安装，不会更新市场插件包。

## 安装与选择目标

本节及下文的 CLI 配置、升级和诊断章节适用于 `powercontext setup minimax` 管理的本地安装。上面的桌面市场流程不需要执行这些命令。

需要 Python 3.11+ 和 PowerContext CLI。CLI、Server 和本地插件应来自同一仓库 revision。使用发布版本时，通过 `--ref` 指定与 Server 匹配的仓库 tag。远程 ref 沿用现有分支和标签约定；安装指定 commit 时，先在本地检出，再使用 `--source`。

原生 CLI 测试覆盖官方 npm `@minimax-ai/code` 的 0.6.9 和 0.7.2，环境为 Linux x86_64、Node.js 22.23.3。这两个版本的仅插件 MCP 路径均尚未通过可靠性验收：宿主可能报告插件已连接，但模型无法获取工具，包括通过 `tool_search` 发现工具。升级至 0.7.2，或 setup、doctor 通过，都不能排除这一限制。这些 CLI 结果不能用于判定 Desktop 3.1.23 的行为。具体命令、诊断产物和证据边界见[验收记录](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md)。

已验证的官方 CLI 0.7.2 安装流程同时保留 setup 创建的已启用私有 `powercontext` MCP 条目和完整本地插件：通过私有连接提供 MCP 工具，并保留插件 Skill。在这些官方 npm 版本中删除或禁用私有条目后，会依赖尚未通过验收的仅插件路径。setup 会保留既有禁用偏好；如果选择使用这条已验证路径，请在 `mcp.json` 中显式启用该私有条目，再运行 `powercontext config agent minimax` 并重启 MiniMax。

```bash
powercontext setup minimax

# 仓库根目录或原生插件目录
powercontext setup minimax --source /path/to/powercontext

# 使用包含插件、且与 Server 匹配的分支或标签
powercontext setup minimax --source oceanbase/powercontext --ref <matching-tag>

# 显式指定 MiniMax 数据根目录和可执行启动程序
powercontext setup minimax --source /path/to/powercontext \
  --minimax-data-dir "/path/to/MiniMax data" \
  --minimax-command /path/to/mcode
```

插件安装到 `<数据根目录>/plugins/powercontext`，包含隐藏文件、Skill 引用、图标和许可证。目录优先级为 `--minimax-data-dir`、非空 `MINIMAX_DATA_DIR`、非空 `MAVIS_DATA_DIR`、已保存的安装目标。均未提供时，安装器通过所选 CLI 的 `plugin marketplace list --json` 查询本地目录，遵循宿主的 profile/build 选择。缺少 CLI 时默认使用 `~/.minimax`；此时若设置了 `MAVIS_PROFILE`，必须显式提供数据根目录。旧版或自定义 build 的 marketplace 输出无法识别时，也需要 `--minimax-data-dir`。

启动程序依次来自 `--minimax-command`、相同数据根目录保存的启动程序、PATH 中的 `mcode`。显式或已保存的启动程序无效时，在安装前失败。启动 MiniMax 时应使用所选数据目录。原生发现检查在该安装的临时快照中执行，并带入本地插件的启用状态。setup 保存目标，供后续 `doctor minimax` 和 `config agent minimax` 使用；目录环境变量仍优先于保存的目标。

交互式 `powercontext setup` 包含 MiniMax，多宿主安装复用相同行为：

```bash
powercontext setup codex minimax --source /path/to/powercontext --json
powercontext doctor minimax --json
```

## 使用仅插件路径的源码修复

[MiniMax 就绪性修复](https://github.com/hidb4ai/minimax-code/commit/0ea69bd04c90cc151cae2eff9d5b7b4465d3c7dc)会在捕获本轮工具前，等待插件 MCP 发现及工具清单发布完成。该 Linux 源码构建已在原失败环境通过仅插件路径调用，包括工具清单延迟 6 秒和 11 秒的场景。这是基于 MiniMax 公开 0.7.2 同步分支的固定社区源码构建；官方 npm 包尚未包含此补丁。上游接纳进度见[问题单 #570](https://github.com/MiniMax-AI/minimax-code/issues/570)。

使用 Node.js 22.23.3 和仓库固定的 pnpm 版本构建启动器：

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

启动同一个 `dist/cli.js`，并将 `MINIMAX_DATA_DIR` 设为所选数据目录。setup 会保存该启动器，供后续配置和诊断使用。选择禁用私有条目以运行仅插件路径前，应保持插件启用，并同步好 URL 和凭据。切回未修复的启动器后，仍受官方版本的验收限制。源码 revision 和验证范围见[验收记录](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md)。

## 配置受保护或远程 Server

本地 setup 默认连接本地 Server，或保留原生 MCP 配置中的现有 endpoint。切换连接时使用：

```bash
powercontext setup minimax --source /path/to/powercontext \
  --server-url https://memory.example
```

通过进程环境或 setup 的 `--env-file` 提供 `POWERCONTEXT_MINIMAX_AUTHORIZATION`，也可使用共享的 `POWERCONTEXT_CLIENT_API_TOKEN`。安装器在 `<数据根目录>/mcp.json` 中保存字面量 Bearer header，并把已启用私有连接的设置同步到安装后的 `plugins/powercontext/powercontext.mcp.json`。源码分发包和安装记录不包含凭据。输入凭据时避免泄露到 shell 历史。在 Linux/macOS 上，新建或更新的这两个连接文件仅向所有者开放；未改变的禁用私有配置保留已有权限。Windows 上应使用适当的 ACL 保护这两个安装后的连接文件。

setup 只合并 PowerContext server 条目，保留其他 MCP server、未知字段、自定义 header 和已有禁用偏好。已有凭据会被保留。私有条目缺失或禁用时，升级也会保留插件当前的连接设置。私有条目已禁用时，只有通过 `--server-url` 或受支持的 setup URL 环境变量、环境文件显式指定端点，才会修改其 URL。条目无变化时，整个私有配置文件逐字节保留。只提供新凭据时，在原 URL 上轮换该条目的凭据，不自动启用它。setup/config 结果通过 `private_mcp_state` 标明私有条目状态；禁用条目需要用户启用后才生效，doctor 继续检查实际生效的插件内连接。把带认证条目迁移到另一 endpoint 时，必须显式提供替换凭据，避免自动转发旧凭据。私有配置无法解析时，在插件安装前失败。

MiniMax 独立暴露私有连接和插件内连接，工具名可能分别包含 `powercontext` 和 `powercontext_2`。私有条目启用时，setup/config 同步两套连接的 URL 和 header，让工具统一访问所选 Server。私有条目禁用且未显式指定端点时，保留插件内连接；仅轮换禁用条目的凭据不会把该凭据复制到活动插件连接。显式指定端点时，也会配置活动插件连接。doctor 对不一致的已启用连接报告失败，需要重新执行 setup 或 `config agent minimax` 进行同步。配置应使用字面量 URL 和 header；受支持的私有配置不展开 `${TOKEN}` 占位符。setup 的远程 HTTP 同意只控制 PowerContext 自身的配置和诊断请求，不会绕过 MiniMax 的原生 HTTP/TLS 限制，建议使用 HTTPS。doctor 从原生配置读取 endpoint 和 header，不把全局 PowerContext token 当成宿主已有凭据。

## 重复安装、升级与恢复

使用目标 source/ref 重复执行 setup。安装器在 PowerContext 数据根目录保存受管理文件的摘要，并按 MiniMax 数据目录区分安装目标。升级更新这些文件、删除未被修改的旧版受管理文件，并保留用户新增文件和其他插件。受管理文件被修改，或新版路径与用户文件、目录、作为父路径的文件冲突时，在替换前报告冲突。发布前检查暂存包；用户自建文件不会被加入受管清单。

与待安装包完全一致的手工安装可被接管，额外用户文件会保留。内容不同的未管理安装会被拒绝。请先备份到 MiniMax 的 `plugins` 目录之外，保留私有连接配置，并处理自定义修改后重试。不要在另一个直接子目录中保留重复的 PowerContext 插件。

包发布失败时恢复原包和归属记录；连接发布失败时恢复原私有配置和共享配置。若后续连接配置失败，setup 会单独说明插件安装是否已完成。中断后若出现恢复备份，应按提示恢复后再重试。

## 理解验证结果

- `package`：原生 manifest 及其本地引用资源完整。
- `native`：MiniMax 加载本地 `powercontext` 插件及其启用状态的临时快照，检查版本匹配，并具有至少所需的 Skill/MCP 数量。数量不证明具体资源名称或 MCP 会话已经建立。命令成功但列表遗漏插件时，该检查仍失败。
- `server_liveness` / `server_readiness`：所选 Server 可访问并报告就绪状态。
- `server_access`：CLI 使用生效的原生 header 访问 Server info，不代表 MiniMax 已连接或调用工具。

这些检查面向本地安装，原生验证需要 `mcode`，或通过 `--minimax-command` 提供可执行启动程序。缺少 CLI 时，复制的文件会报告为已安装，原生验证为降级，整体退出码非零。缺少 CLI 或本地 `plugins/powercontext` 目录，不代表桌面市场安装失败；请使用桌面界面的连接测试和真实工具调用验证。

doctor 不安装包、不改写配置、不启用插件，也不初始化真实数据目录。原生 CLI 只在私有临时快照内维护运行记录，完成后删除快照。验证需要临时空间保存插件及用于读取启用状态的原生数据库/WAL 副本；不会把无关会话和 provider 状态导入诊断运行时。不支持的原生状态格式会明确报错。首次 setup 之前，使用原生启动程序进行诊断时应提供 `--minimax-data-dir` 或目录环境变量；doctor 不会通过启动真实家目录中的宿主来探测目标。

在 `/plugins` 中按 `Ctrl+R` 刷新 Local 列表，或使用同一数据目录重启 MiniMax。升级保留用户禁用状态。需要启用时，为所选启动程序设置目标 `MINIMAX_DATA_DIR`，执行 `plugin enable powercontext@local --json`，然后重新运行 doctor。修改已经使用过的连接后，应重启 MiniMax。宿主中的实际 MCP 工具结果需要与 CLI 检查分开验证。

## 移除插件

`powercontext setup minimax --remove` 不支持 MiniMax：MiniMax 在自己的状态中保存插件启用状态，setup 既不修改也不记录它，直接删除文件可能留下一个已启用却已不存在的插件。请在 MiniMax 中禁用并移除插件。
