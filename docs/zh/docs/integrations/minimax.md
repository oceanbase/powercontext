---
status: community
title: MiniMax Code
description: 安装 MiniMax 原生插件，区分包发现、Server 访问与宿主实际连接。
icon: minimax
---

# MiniMax Code

`community` · `experimental`

PowerContext 为 MiniMax Code 提供原生插件与 MCP 连接配置，包含 `powercontext-project-context` Skill 和 Streamable HTTP MCP 接入。MCP 会话由 MiniMax 管理，插件连接独立运行的 PowerContext Server，仅在模型显式调用时提供工具能力。

## 前提与版本

需要 Python 3.11+、PowerContext CLI 与运行中的 PowerContext Server。CLI、Server 和插件应来自同一仓库 revision（发布版本通过 `--ref` 指定匹配 tag；安装特定 commit 时请先本地检出再传入 `--source`）。

> [!WARNING]
> 在官方 npm CLI `@minimax-ai/code`（0.6.9 与 0.7.2）中，仅依靠插件声明的 MCP 路径可能出现宿主显示已连接但模型无法获取工具（含 `tool_search`）的情况。

官方 0.7.2 版本的推荐安装流程会同时保留 `setup` 创建的私有 `powercontext` MCP 条目与完整插件：私有连接稳定提供 MCP 工具，插件保留 Skill。若在 `mcp.json` 中启用了该私有条目，执行 `powercontext config agent minimax` 并重启 MiniMax 即可生效；详见[验收记录](https://github.com/oceanbase/powercontext/blob/master/integrations/minimax/acceptance.md)。

## 使用插件市场

PowerContext 也可从 MiniMax 插件市场获取。先启动兼容版本的 PowerContext Server，在市场中启用 PowerContext，再在 MiniMax Code 消息中用 `@` 选择它。让它保存一条项目决定并返回保存的引用，然后在新会话中搜索这条决定。插件默认连接 `http://127.0.0.1:8000/mcp`，不会启动 Server。[MiniMax 使用示例](https://powercontext.oceanbase.io/zh/blog/building-durable-project-context/)展示了这些步骤。

市场上架不扩大上面记录的版本和平台验收范围。尤其是官方 CLI 0.7.2 已验收的路径，会在插件之外保留已启用的私有 MCP 连接。连接受保护或远程 Server 时，按下文的连接配置步骤操作，并核对实际工具结果。已有市场安装与受管理的本地安装应分别处理；替换已有本地包前，先按升级与恢复章节操作。

## 安装与选择目标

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

`setup` 默认连接本地 Server 或保留原生 MCP 配置中的既有端点；切换端点时传入 `--server-url`：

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

- **缺少 CLI 时**：仅完成文件复制，原生校验会降级并以非零状态退出。如需桌面端完整校验，请安装受支持的 CLI 或通过 `--minimax-command` 指定可执行启动程序。
- **只读诊断边界**：`doctor` 只执行只读检查（原生 CLI 在私有临时快照内读取状态后立即清理），不修改配置、不启用插件，也不探测未指定的数据目录；首次 `setup` 前执行 `doctor` 请传入 `--minimax-data-dir` 或设置环境变量。

安装或升级后，在 MiniMax `/plugins` 界面按 `Ctrl+R` 刷新 Local 列表或重启 MiniMax。如需通过 CLI 启用，为所选启动程序设置 `MINIMAX_DATA_DIR` 后执行 `plugin enable powercontext@local --json`，再运行 `doctor` 确认并在宿主会话内核对工具。

## 移除插件

由于 MiniMax 自身维护插件的启用状态记录，`powercontext setup minimax --remove` 暂不支持直接卸载。如需移除，请在 MiniMax 客户端内禁用并卸载该插件。
