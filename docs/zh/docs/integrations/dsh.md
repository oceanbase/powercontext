---
title: DeepSeek Harness
description: 安装 PowerContext DeepSeek Harness 插件，配置 Scope 内的召回和提示词采集，并核对原生工具。
status: community
---

# DeepSeek Harness

`community`

## 直接安装已发布版本（推荐）

先准备好 DeepSeek Harness Web 或 Desktop。发布包已经包含编译后的插件代码，安装时不需要下载 PowerContext 源码，也不需要本地编译。

1. 打开 **Plugins → Add plugin**。
2. 输入 `powercontext-dsh`；需要固定版本时输入 `powercontext-dsh@<version>`。
3. 点击 **Install**。如果国内镜像还没有同步目标版本，在 Registry 下拉框切换到官方 npm 源。
4. 安装完成后按提示重启 DSH。

![在 DSH 中安装 powercontext-dsh](../../../assets/integrations/dsh/install-plugin-zh.gif)

上面的动图使用 Desktop 界面演示，Web 版的入口名称相同。npm 安装只负责安装插件，不会启动或配置 PowerContext Server。

同一个包还导出独立的浏览器入口 `./client`。重启后，DSH Web 和 Desktop 会在账号区域上方显示 PowerContext
状态控件。没有显示时说明宿主没有加载浏览器入口；已有工具和生命周期行为仍可用，因此这不是 Server 故障。
点击控件可查看连接诊断、检查版本更新，并选择“打开 Dashboard”；选中会话时，现有 Dashboard 会在 DSH 右侧栏打开。

npm 版本跟随 PowerContext Release：`1.6.0rc1` 对应 `1.6.0-rc.1`，alpha、beta 同样转换。
正式版本使用 `latest` 标签，预发布版本使用 `next`；安装前先确认目标 npm 版本已经发布。
P1/P2 在官方 `0.2.2-rc.1`（2026-11-04 发布的预发布版）的 Web 和 Desktop 自带 runtime 上验收；
不能据此推断其他 DSH 版本兼容。

## 启动 PowerContext Server

需要自动将 Source 提取为 Memory 时，生成并校验 Server 配置：

```bash
powercontext config init --output powercontext.env
powercontext config validate --env-file powercontext.env
powercontext server run --env-file powercontext.env
```

Server 是前台进程，保持这个终端运行。配置 generation 和定时处理；embedding 用于向量和混合检索，
显式写入 Memory 和全文检索不依赖 embedding。无模型的 Server 可以健康运行，同时关闭自动提取并返回空召回。
模型与处理配置参见[完整 Memory 闭环](../get-started/configure-models.md)。

## 连接 DSH 与 Server

Server 默认地址为 `http://127.0.0.1:8000`。在另一个终端启动 DSH，并指定同一个地址：

```bash
export POWERCONTEXT_DSH_BASE_URL=http://127.0.0.1:8000
dsh web
```

PowerShell 使用 `$env:POWERCONTEXT_DSH_BASE_URL = "http://127.0.0.1:8000"`，然后运行 `dsh web`。
如果之前运行过 `powercontext setup dsh`，插件也会读取已保存的连接设置。环境变量优先于插件 patch 配置，
并且必须存在于启动 DSH 的终端中；修改其他终端的变量不会更新已经运行的宿主。

启用鉴权时，把同一个 token 配置给 Server 和 DSH：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run

export POWERCONTEXT_DSH_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
dsh web
```

不要把 token 写进 patch 文件或 Server URL。需要覆盖 Scope 时，再设置一个已经存在的 `POWERCONTEXT_DSH_SCOPE_ID`；使用 workspace binding 或 Server 默认 Scope 时不需要设置它。

## 先做一次最小验证

在 DSH 会话中依次确认：

1. 运行 `/pc doctor`，确认 Server、Scope、prepare 和原生 MCP 工具检查通过。
2. 在工具列表中确认能看到 `mcp__powercontext__*`，然后调用一次 `remember_memory`，写入一句独特事实，例如：`aurora deployment color is violet-cedar-1457`。
3. 等待处理完成，或显式运行 `/pc flush`；再打开同一 workspace/Scope 的新会话，询问这句事实。
4. 展开实际的 PowerContext snapshot，确认召回内容和引用，而不是只看模型是否猜对。

## 高级用户：从源码安装

源码安装适合需要调试插件、验证未发布改动或固定仓库 commit 的场景。Server 和插件应来自同一个 checkout 或同一个 ref。

使用本站对应的配置向导版本：

```bash
uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"
powercontext setup dsh
```

开发版从同一个 checkout 安装两个组件，并记录 commit：

```bash
git clone --branch master https://github.com/oceanbase/powercontext.git powercontext-dsh-dev
git -C powercontext-dsh-dev rev-parse HEAD
uv tool install --force "./powercontext-dsh-dev[cli,server]"
powercontext setup dsh --source ./powercontext-dsh-dev
```

更新时执行 `git -C powercontext-dsh-dev pull --ff-only`，记录新的 commit，再重复两个安装命令。
本地目录必须包含仓库提交的已构建文件 `lib/index.js`。`setup dsh --source oceanbase/powercontext --ref master`
每次都会创建新的 checkout；Server 也应从同一 ref 更新，并在重装插件后重启 DSH。

交互终端会询问安装到 `web` 还是 `desktop`；非交互模式默认使用 `web`，也可以显式指定：

```bash
powercontext setup dsh --profile web
powercontext setup dsh --profile desktop
powercontext doctor dsh --profile desktop
```

Desktop 必须使用桌面版自带的 dsh 命令，npm/pnpm 版 dsh 无权管理 desktop profile。macOS 启动器位于
`DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh`；Windows 可以显式传入 `--dsh-command`。
安装前先完全退出 Desktop，安装后重新打开。Setup 不会替你启动 Server。

Web 和 Desktop 共用已保存的 `hosts.dsh` 连接设置及 `$DSH_HOME/powercontext/credentials.json`。
`DSH_HOME` 默认是 `~/.dsh`。使用 `powercontext setup dsh --json` 时，可从 `hosts.dsh.result.plugin_path`
取得插件路径并记录插件 commit；`hosts.dsh.setup: "complete"` 只表示注册完成，不代表运行中的 Server 已就绪。
插件检查还会分别报告 `browser_client`、`client_declaration`、`asset_export` 和 `host_bundle`。缺少浏览器入口时
属于无界面安装：工具继续可用，侧栏状态不可用，不会因此误报 Server 故障。

已有界面和模型 patch 可以保留。setup 会检查合成后的 PowerContext 连接设置；冲突处理和动态配置限制见
[远程连接配置](../operate/connect-remote-server.md)。原生 include 文件必须存在，循环引用、不支持的文件类型或无法验证的动态结构会在保存前报错。

### 其他 DSH 主目录

应用可以使用自己的 `DSH_HOME` 运行 DSH。对同一个 `DSH_HOME` 运行 setup、doctor 和移除操作，才能连接、检查或断开该主目录：

```bash
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext setup dsh --profile example-acp
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext doctor dsh
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext setup dsh --remove
```

每个主目录都有独立的 Skill、凭据、已保存 profile 和 DSH 命令，因此连接一个主目录不会替换另一个主目录的连接。
`hosts.dsh` 中的 Server URL 和 HTTP consent 由所有主目录共享，因为插件读取这些设置时不知道当前主目录。
请将管理该主目录的 DSH 命令放在 `PATH` 中，或传入 `--dsh-command`。不指定 Agent 名称运行
`powercontext doctor` 时，只有选定主目录存在记录才会检查 DSH，因此另一个主目录的连接不会被当成
`~/.dsh` 的失败检查。

Client settings 会在 `hosts.dsh` 顶层的 `profile` 和 `dsh_command` 字段中记录默认主目录 `~/.dsh`，
旧版本也会读取这些字段。其他主目录的记录位于 `hosts.dsh.homes` 下，并以解析后的绝对路径作为键：

```json
{
  "server_url": "http://127.0.0.1:8000",
  "allow_insecure_http": false,
  "profile": "web",
  "dsh_command": null,
  "homes": {
    "/Users/me/Library/Application Support/Example/dsh": {"profile": "example-acp", "dsh_command": null}
  }
}
```

## 使用自定义的 Responses API provider

插件把 Server 的 MCP 工具注册到 DSH，DSH 在每次模型请求中都会带上这些工具的定义。
自定义的 `llm-pi-ai` provider 如果声明了 `api: openai-responses`，又没有设置 `compat.supportsStrictMode`，
发出的函数工具就不带 `strict` 字段。OpenAI Responses API 会对缺少该字段的函数工具启用 strict 模式，
而带有 PowerContext 工具定义的请求在这种模式下会失败：响应流以 `server_error` 结束，DSH 报告：

```text
dsh: PI_AI_ERROR: An error occurred while processing your request.
```

请在 profile 的 `cordis.patch.yml` 中为该 provider 打开这个开关：

```yaml
- id: llm-pi-ai
  config:
    providers:
      my-openai:
        displayName: OpenAI
        api: openai-responses
        baseURL: https://api.openai.com/v1
        apiKeyEnv: OPENAI_API_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: gpt-4.1-mini
            contextWindow: 400000
            maxTokens: 8000
```

打开后，DSH 发出的每个函数工具都带 `strict: false`，JSON Schema 保持不变。
如果只有部分模型需要，也可以把同样的 `compat` 写在模型条目上。
DSH 从自带模型目录提供的模型（例如内置 `openai` provider 的模型）本来就发送 `strict: false`；
使用 `api: openai-completions` 的 provider 不受影响。
[PowerContext gateway](#让-dsh-指向-gateway) 的 provider 属于自定义的 Responses provider，需要打开这个开关。

## 可选：为 dsh-pet 开启长期记忆

DSH Web 和 Desktop 的桌宠聊天可以从独立的 PowerContext Scope 查找旧偏好，原有的人设、近期窗口和本地聊天记录照常使用。
适配器与普通 DSH Agent 插件分开，默认关闭。首个组合是 DSH `0.2.2-rc.1`、dsh-pet `0.4.8`，
以及来自同一个 PowerContext checkout 或发行版本的适配器与 Server。Desktop 验收覆盖 macOS arm64 应用。
独立桌宠模式不使用此适配器。

先在 Server 上为每只宠物创建一个[独立 Scope](../workflows/scopes-and-access.md)。使用确切的宠物实例 ID
（内置默认宠物是 `main`）和 Scope ID。选定的 profile 必须已经包含一条启用的 dsh-pet 条目。
在 Server 配置生成模型和 [Memory 处理](../get-started/configure-models.md)，文字问答才有机会变成可查找的记忆。

第一次配置时，在终端运行 `powercontext setup dsh`。如果所选 profile 已启用兼容的 dsh-pet，setup 会询问是否开启长期记忆。
确认后，填写宠物实例 ID（回车使用 `main`），再按编号选择专用 Scope，或输入准确的 Scope ID。
跳过时长期记忆保持关闭，普通 DSH 安装照常完成。已经配置过的桌宠记忆，重新运行 setup 时省略桌宠选项会保留原配置。

在脚本、管道或 `--json` 模式中开启时，必须同时显式传入以下两个选项：

```bash
powercontext setup dsh --profile web --server-url http://127.0.0.1:8000 \
  --dsh-pet-memory on --dsh-pet-bind main=<PET_SCOPE_ID>
```

Desktop 请改用 `--profile desktop`。先打开已安装的 DSH Desktop 初始化 profile，再完全退出，然后用
Desktop 自带的命令运行 setup。Web 和 Desktop 分别保存桌宠绑定与待上传队列；
需要使用哪个 profile，就对哪个 profile 配置。

把 `<PET_SCOPE_ID>` 换成真实 ID，不保留尖括号。多只宠物可重复传入 `--dsh-pet-bind`，每只使用不同的 Scope。
每次 `on` 指定的是这个 profile 的完整绑定列表。远程 Server 必须使用 HTTPS 和鉴权，沿用绑定到地址的 DSH 凭据配置。
关闭鉴权的环回 Server 必须允许无凭据访问；宠物记忆不会向该 Server 发送已保存的 DSH 凭据。
启用访问控制时，凭据需要有目标 Scope 的读取和贡献权限。setup 使用所选 profile 已启用的 dsh-pet，只安装 PowerContext 记忆适配器。
桌宠缺失、禁用、配置有歧义或版本不兼容时，不影响普通 DSH 安装。查看单独的 `dsh_pet_memory` 结果可确认适配器是否已开启。

重启所选宿主后，运行 `powercontext doctor dsh --profile web` 或 `powercontext doctor dsh --profile desktop`。provider 注册、召回、待上传和 Source 接收各自有状态。
Server 接收了 Source，不代表已经提取 Memory。召回只查已绑定的 Scope；空结果、断网或超时都保留原始聊天输入。
若记忆单槽已有其它 provider，适配器不抢占。

开启后，新完成的文字问题和回复会发送到配置的 Server。Server 可能使用配置的模型服务处理这些文本；
召回的旧事会传给桌宠聊天模型。附件和旧本地历史不会上传。私有队列每个绑定最多保留 128 条，
超过七天的记录不会发送。重试已入队记录时沿用原 Source 身份和载荷。更换 Server 身份或 Scope 时，
旧队列不会发往新目标。

```bash
powercontext setup dsh --profile web --dsh-pet-memory off
powercontext setup dsh --profile web --dsh-pet-memory off --discard-dsh-pet-pending
```

第一条命令停止召回、采集和上传，第二条还会丢弃该 profile 的未发送记录。要操作 Desktop 的配置，请把命令中的 profile 改为 `desktop`。两条命令都不能撤回已被 Server 接收的请求。
清空桌宠聊天不会清空这个队列，也不会删除远端 Source 或 Memory。重启后或用完全相同的绑定重新启用时，
未过期的待上传记录可能继续重试。同一个 profile 请只运行一个 DSH Host。

## 侧栏状态与诊断

侧栏控件位于账号区域上方，颜色始终配有无障碍标签：

| 状态 | 含义 |
| --- | --- |
| 灰色 | 未配置、已禁用，或不是已验证的本机所有者宿主 |
| 黄色 | 正在连接、重试，或过期观测正在重新核对 |
| 绿色 | 已通过 liveness、readiness 和所需 PreparedContext 能力 |
| 红色 | 连接、DSH 认证或必要能力失败 |

点击后打开诊断面板，默认使用简体中文。右上角语言图标可切换 English；明确选择会保存在当前浏览器的
本地存储中，无法读取偏好时回退到中文。默认视图保留连接状态、Server 地址、工作目录和 Scope；会话 ID、
部署方式、认证配置来源（不显示认证值）、就绪依赖、context schema 和自动处理观测放在可展开的“技术详情”中。
页脚显示正在运行的 DSH 插件版本。“技术详情”从 `GET /v1/server-info` 读取连接的 Server 包版本。旧 Server 不支持该接口、
读取失败或连接观测过期时显示“未知”，不会替换为插件版本或 API 合约版本。版本读取有界且不影响就绪判断。
面板复用 `/pc` 使用的内存 `RuntimeStatus`，不从日志重建历史，也不调用模型、发送诊断 prompt 或轮询 `/pc doctor`。

桥接接口是插件自有、经 DSH 认证的 `GET /powercontext/status`。DSH 原有 `requestRejection` 始终先执行，不会被削弱；
此外还必须到达已验证的本机所有者界面：

- DSH Desktop 通过 Desktop Host 提供的受管 `desktop` profile 上下文识别；用同一个 Electron 可执行程序运行
  Web profile 不会被当作 Desktop 权限。
- DSH Web 只有在 loopback 请求且所有者明确设置 `ownerLocal: true`（或 `POWERCONTEXT_DSH_OWNER_LOCAL=true`）时接受。
  只应在自己的本机 Web 宿主上设置。
- 非 loopback、SSH 启动或未配置的 Web 宿主会被拒绝。非 loopback 显示为可处理失败；SSH 启动或未配置 Web
  显示为灰色未配置；都不会被静默标为 local。

本机 Web 可在 profile 或 home 的 `cordis.patch.yml` 中加入：

```yaml
- id: powercontext-dsh
  config:
    ownerLocal: true
```

或在启动 `dsh web` 前设置：

```bash
POWERCONTEXT_DSH_OWNER_LOCAL=true dsh web
```

不要在远程、共享、容器或 SSH 转发的宿主上设置。状态接口只报告连接；交接使用独立的本机所有者操作和预检。

页面可见时每十秒刷新；隐藏时暂停，恢复可见后立即重新核对；失败后从 2 秒退避到 30 秒；成功观测超过 30 秒
会标为过期而不是继续显示绿色。DSH 的 401/403、Server 离线、readiness 依赖失败或缺少 context schema 分别显示
不同诊断。面板只展示允许字段，不打印启动 token、Authorization 值或 Bearer header。切换会话会更新观测会话并
丢弃上一会话的迟到响应；没有会话时如实显示，不创建会话。

更新并重启插件会保留已有 profile 和连接设置。卸载会移除浏览器入口、`/powercontext/status`、
`/powercontext/dashboard`、`/powercontext/updates` 和交接路由、订阅和定时器；无界面宿主或没有浏览器入口的包继续保留工具和生命周期 hook。

### 检查 PowerContext 更新

本机 DSH Host 启动后会检查一次 PowerContext 的正式发布版本，之后每小时检查一次。面板关闭或 Server 离线时也会检查。
要立即检查，可点击页脚的刷新图标。页脚提供发布说明链接，按钮的提示文字会说明检查或安装状态。
检查不会自动安装。默认仅检查稳定版本；可在插件补丁中设置 `updateChannel: preview` 以包含预览版本，
或设置 `updateHold: true` 以锁定当前插件版本。

如果正在运行的 Server 已与目标版本匹配，且 DSH 能在符合条件的 npm 源中确认该版本可用且兼容，图标会变为 **更新**。
点击后，DSH 会在当前 profile 后台安装。请先等待正在运行的会话结束。安装期间可关闭面板，再打开查看进度。
如 DSH 提示重新加载或重启，只有加载新插件后才会显示新的运行版本。如果 registry 尚未提供该版本，请稍后重试。
本地源码链接、Git、压缩包和自定义 registry 安装沿用各自的更新流程。测试用模拟的插件管理器覆盖了
DSH `0.2.2-rc.2` 报告的 npm 更新能力，尚未验证从公共 npm registry 安装，也未在真实 rc.2 宿主上验证完整流程。

“技术详情”提供 [Server 升级指引](../get-started/install-and-run.md#更新或替换安装)。请按当前部署方式更新和重启
Server，并在需要时按现有流程迁移数据库。

## 在 DSH 中打开 Dashboard

先明确开启 [PowerContext Server Dashboard](../operate/configuration.md)。在选中的 DSH 会话里，点击账号区域上方的
**PowerContext**，再点击**打开 Dashboard**。现有 Dashboard 会进入右侧栏：DSH Web 使用自带 Browser iframe，
0.2.2-rc.1 Desktop 发行版使用隔离的 Browser webview。同一 PowerContext 控件仍可打开连接诊断；Dashboard
原有的权限和写操作确认继续生效。

当前会话的工作区绑定决定 Scope。切换会话后再次打开 Dashboard，会选择新会话的 Scope。没有选中会话时，面板提供
**在浏览器中打开**，进入 Server 的默认 Dashboard；插件不会创建空会话。Host 通过经 DSH 认证的
`GET /powercontext/dashboard` 检查可用性，返回 URL 只包含 Dashboard 路径和所选 Scope，不包含 token。Server
启用 token 认证时，用户直接在 Dashboard 浏览器容器内登录；DSH 的 Server 凭据不会注入页面。登录后返回
所选 Scope；登录失败可在原登录页更正。

在本地使用 DSH Web 时，DSH 与 Server Dashboard 应使用相同的协议和回环主机名，端口可以不同。例如，两者都用
`http://127.0.0.1`。若一边用 `localhost`、另一边用 `127.0.0.1`，内嵌页面无法保持 Dashboard 登录。
面板会提示地址不匹配，并提供**在浏览器中打开**，保留所选 Scope。

Dashboard 未开启时，面板提示在 Server 配置中开启。Host 凭据被拒绝或 Server 不可用会分别提示；Dashboard
可用性不会改变 API 连接状态。DSH Browser 容器不可用时，面板保留诊断入口、提示无法打开侧栏，并提供
**在浏览器中打开**。Browser 导航失败由 DSH Browser 标签页显示，恢复 Server 后可刷新。PowerContext Server 不支持 Dashboard 与自定义认证
Provider 同时启动；应将该 Server 启动错误与 Browser 加载失败分开排查。插件不会自行开启 Dashboard 或降低认证要求。
此浏览器入口已在官方 DSH 0.2.2-rc.1 Web 和 Desktop 发行版中实测；其他宿主版本需要分别验收容器。

## 将当前工作交给其他 Agent

在最新一条已完成的助手回复下选择**交接给其他 Agent**，再从右侧菜单中选择目标。插件会检查已安装版本，
并显示可以使用的交接方式。自动预填需要预检通过，手动交接需要你明确确认。两种方式都保留原会话，
由你在接收端检查并发送提示词。点击菜单外或按 Escape 可关闭菜单。

打开 **安装检查** 后，菜单会自动检查列出的 Agent，并逐项显示安装版本或无法检测的原因。
已安装但尚未通过交接验证的版本会单独标明。交接选项加载失败时，关闭菜单后重新打开即可重试。

### 支持范围与当前状态

在 macOS 上，**Codex Desktop** `26.1106.51428 (26605)`（内嵌 CLI `0.167.0-alpha.4.1`）和
**Claude Code CLI** `2.1.323` 支持自动预填。插件每次都会检查接收端配置、Server、Scope 和读包权限。
其他可识别的已安装版本，以及 **Claude Desktop (Code)**，可使用手动交接。安装检查失败时，
请先安装目标或修复检测问题。重新检测版本不会安装插件或发送消息。

Codex Desktop 使用 macOS 账户默认的 `~/.codex` 配置目录。如果 DSH 通过 `HOME` 或 `CODEX_HOME` 指向其他目录，
只能检查安装状态。请在 Desktop 中配置接收端插件。探针不会继承 DSH 的凭据或 Scope 覆盖。

Claude Code CLI 使用默认本机 Claude 配置，在 Terminal.app 中使用普通本地权限。如果系统还没注册链接，
或没有记录支持的终端，请在支持的终端里到已信任的目录交互打开 Claude Code，运行 `/help` 后再检查。
目标缺少 PowerContext 时，自动安装需要本机有 `powercontext` 命令；没有该命令时，可手动安装接收端集成。
接收端插件和 Server 需要提供交接接收钩子和连接身份工具。

原生交接目前仅支持 macOS：使用经过验证的**本人本机** DSH Desktop，或明确配置为本人使用、仅监听回环地址的
本机 DSH Web。共享或远程宿主、SSH、代理转发及无法确认位置的宿主不可使用。连接状态与交接资格分别判断。
无法使用原生交接时，可参阅 [Codex 手动交接指南](../workflows/handoff-with-codex.md)，并按所用 Agent 的实际能力接续。

### 手动交接

1. 核对检测到的目标和版本。选择**准备手动交接**后，DSH 才会为所选回复准备并保存交接包。
   这一步不会安装集成、打开应用或发送消息。接收端的连接和权限仍需核对。
2. 在目标应用中新建本地会话，使用面板显示的来源目录。确认接收端已启用 PowerContext 接收钩子，
   且 Server 和 Scope 与来源一致。若无法确认，请先完成配置。
3. 选择**复制提示词**，粘贴到目标会话，检查后发送。若剪贴板不可用，可手动选中提示词复制。
   请原样保留带引号的路径并让它单独占一行。导出文件仅供查看，接收钩子会校验原始包和本机交付记录。
4. 发送后在交接记录中刷新接收确认。保存或复制成功只表示包已准备好。即使目标随后升级到支持自动预填的版本，
   已保存的手动交接仍需手动发送。

### 自动预填

1. 在要交接的回复下方点击交接小图标，从右侧菜单选择可用目标。预检核对当前回复、工作目录、目标
   应用及其 PowerContext 集成，以及 Server 和 Scope。目标应用未安装时需自行安装。
2. 如果面板提示安装或修复目标中的 PowerContext，先检查提示，再明确选择是否同意。完成后按提示重新检查；取消
   不会撤销已经完成的安装。如果期间开始了新一轮对话，按提示重新选择，或明确继续使用原回复。
   确认使用原回复后，仍需单独决定是否安装或修复集成。
3. 预检通过后，PowerContext 从所选回复及其有限上下文自动整理交接。包含 `--user`、`-u` 等已识别凭据选项的
   Shell 命令及其输出会被省略。未开启模型生成时，可以把当前目标、回复和
   已有观察打包交给接收方核对。如果后续消息使任务目标不明确、上下文不足或已有材料无法安全使用，菜单会请你补充。
4. 到目标应用后，预填草稿只有接续说明和交接包路径。检查工作目录，按需删改说明或追加需求，保留单独一行的
   包路径，再亲自发送。例如可以加一句「先跑测试，暂时不要改代码」。接收端需要支持此流程的 PowerContext 插件，
   它会在发送后校验对应交付和工作区。接收 Agent 通过其已配置的 PowerContext 连接继续工作并写回回执。
   目标应用使用自己的登录和模型设置。可在**交付详情**中导出已保存的包。

`~/.powercontext-dsh-handoff/` 是 DSH 插件的本机投递目录。包里保留 PowerContext 原生准备的完整 Handoff
（或精确版本引用），另存投递和恢复所需的信息。接续和回执仍由 PowerContext 处理，普通交接不会额外提交里程碑。

### 理解状态与恢复

- **已打开（opened）**只表示操作系统接受了打开请求，不表示草稿已显示、提示已发送或对方已接收。
- **等待接收确认**表示尚未读到匹配本次交接的回执。接收方检查交接后可能确认、要求澄清或拒绝；回执读取失败、
  无权限或服务不可用不会变成拒绝。已确认也不代表任务已完成。显示“接收方自行报告”时，没有认证身份归属；
  已认证身份也不证明具体哪个应用窗口接收了内容。
- 等待五分钟后可手动刷新。已确认的历史回执若没有重新查询，会标明是历史状态。
- 可以随时选择**更换目标**。更换时会停止尚在进行的请求；已经生成的包和已经打开的目标会话会保留。
- **交接记录**显示本会话已保存的交接，可查看接收确认、导出、固定或删除。不需要删除记录才能改选 Agent。固定的包和
  尚未确认的包不会按确认后的期限自动清理；已确认且未固定的包默认在七天后过期。
- 如果准备或打开的结果未知，先查看交接历史和目标应用，确认是否已有结果。系统不会在重启后自动重新准备或打开；
  确需再次打开时，请明确选择重试。同一次打开重试沿用原交接包，不重新生成内容。如果只是改变接收方接下来要做什么，
  直接编辑草稿即可。需要更新包中记录的历史事实时，创建新交接。

如果草稿或工作目录疑似包含凭据，启动会以 `secret_rejected` 停止。

新交接的预填提示和自动生成的交接说明遵循插件当前的语言设置。原始回复、证据和已有交接包保留原样。

预检记录达到容量上限时，可回收不再被交付引用的失败或已取消记录，以及超过 30 天未使用的就绪记录和手动交接选项。
待安装确认、结果未知或仍被交付引用的记录会保留。被回收后需要重新检查目标。交接的技术设计见
[RFC 2528](../../rfcs/2528-dsh-plugin-ui-and-agent-handoff.md)。

## 诊断运行中的配置

在出现问题的 DSH 会话内运行 `/pc doctor`。报告显示配置来源，分别检查 liveness、readiness、运行能力、
路由声明、当前 Scope 和只读 prepare 操作。Scope 失败不会遮蔽健康检查。
端点摘要仅显示 origin、配置来源和是否存在路径前缀，不打印凭据、前缀正文、查询参数或 fragment。

Doctor 会单独报告当前宿主的原生 MCP 工具目录及实际可见的工具名称。`native_mcp_unconfigured` 表示当前
没有可见的原生 MCP 工具，初始化可能仍在等待或已经失败。若已发现其他原生 MCP 工具但没有
`mcp__powercontext__*`，Doctor 会报告 `native_mcp_powercontext_missing`。这些结果不会使原本健康的
生命周期 HTTP 检查失败，但 HTTP 健康不代表面向模型的 MCP 操作已经可用。

失败项提供操作名、稳定 code、可用的 HTTP status/request ID 和具体恢复操作。
协议错误还提供 `protocol_issue`，指出 JSON、状态码或 PreparedContext 字段违反的具体规则。
Readiness 保留已识别的依赖状态，包括 HTTP 503 的检查结果，不透传 Server 原始错误文字和召回内容。
`ok: true` 表示这些只读检查通过，并不代表已经采集或处理了数据。

| 结果 | 含义和处理方式 |
| --- | --- |
| `invalid_endpoint` | 修正实际使用的 HTTP(S) base URL，移除 userinfo、query 和 fragment，凭据改用 Authorization。 |
| `connection_refused` / `dns_lookup_failed` | 分别检查监听地址是否启动、配置的主机名能否解析。 |
| `request_timeout` | 检查指定操作的 Server 延迟、依赖和实际请求超时设置。 |
| `connection_failed` | 传输失败且未提供更具体原因；检查端点、代理、网络和 Server 日志。 |
| `authentication_failed` / `authorization_failed` | 分别检查宿主凭据、当前主体对该操作和 Scope 的权限。 |
| `not_ready` / `degraded` | 检查报告指出的依赖，例如 `database` 或 `inference.generation`，按该项恢复提示处理。 |
| `required_route_missing` | 指定操作返回无业务码的 404；检查代理路由、base path 和版本匹配，404 本身不能确定是版本问题。 |
| `required_route_undeclared` | Server 的 OpenAPI 文档缺少列出的操作声明。 |
| `memory_protocol_mismatch` / `legacy_memory_operation_unsupported` | 对齐 Server/CLI/插件协议，为实际 profile 重新 setup、重启，再搜索取得 Atomic 引用；不得移除集合 CAS。 |
| `contract_unavailable` | 无法核对路由声明；通过同一 base path 提供 `/openapi.json`，或单独核对部署的契约。 |
| `scope_not_found` / `unscoped` | 检查显式 Scope 覆盖、workspace binding 和 Server 默认 Scope；Doctor 不修改它们。 |
| `invalid_response` | 响应未通过协议校验，即使 HTTP status 是 200。 |
| `extraction_disabled` / prepare `empty` | 正常的受限能力或空结果，不能据此判断 hook 或 Server 故障。 |

路由检查读取 Server 已有的 `/openapi.json`，区分“声明支持”和“实际探测通过”。
Doctor 不执行 capture、remember、flush、binding 修改或注入。契约不可读时标为未检查；
Scope 不可用时跳过 prepare 并说明原因。实际写入与处理由下方显式验收负责。

独立 CLI 的 `powercontext doctor dsh` 检查所选 profile 的注册状态和已安装插件 Memory 协议声明，并检查 CLI
解析到的端点上的 Server。这些检查不能观察已运行 DSH 进程的环境覆盖或工具缓存；请重启受影响的 profile，
再在会话里运行 `/pc doctor`。已安装包未声明协议或 Server 契约不可读时，整体结果不会显示成功；注册通过本身
不足以证明兼容。不指定 Host 的 `powercontext doctor` 使用其选定的客户端端点。

## 查看最近一次自动执行

在出现问题的会话中运行 `/pc`。除了 Scope 和 Server origin，输出中的 `automatic` 对象还会显示该会话和
工作目录最近一次 pre-step 的实际观测。各阶段独立记录，不受 debug 日志是否可见或诊断限流影响。
这个视图回答“刚才做了什么”；`/pc doctor` 回答“当前服务和配置是否可用”。

| 阶段 | 含义 |
| --- | --- |
| `scope` | `resolved` 表示解析成功；失败或跳过时给出具体原因。 |
| `prepare` | `ready` 表示取得通过校验的上下文，附字节数；`empty` 是正常空结果，也可能显示失败或跳过。 |
| `capture` | `accepted` 仅表示 Server 接收了 Source 请求，不代表已经生成 Memory。 |
| `flush` | `completed` / `cursor_reached` 表示处理游标已到达该 Source 位置；`incomplete` / `flush_budget_exhausted` 表示有界调用结束后仍未观察到游标到达。二者均不能证明产生了 Memory entry。 |
| `injection` | `appended` 表示插件将 snapshot 加入了返回的 pre-step 消息，不代表模型已经读取或采纳。后续步骤拒绝进入请求、消息包装失败等情况单独说明。 |

每个阶段初始为 `not_yet_observed`（尚未观察），执行中为 `running`。`skipped` 会明确说明
`capture_disabled`、`no_user_text`、`sensitive_content`、`source_too_long`、`scope_unresolved`、
`cancelled` 或 `deadline_exceeded` 等原因。`unavailable` 提供操作名、安全的 code/message，以及实际取得的
HTTP status、协议校验项或通过格式检查的 request ID。传输失败只在证据明确时区分超时、取消、连接被拒绝、
DNS 或 TLS 原因，无法细分时不会猜测。

例如，`prepare: empty` 和 `capture: accepted` 可以同时成立。捕获或处理失败不会抹掉成功的读取结果。
超时等未确认写入会带有 `confirmation: unconfirmed`：请求可能已经生效，不能据此断言没有写入，也不能盲目重试。
这包括成功响应未完整读取，以及无法确定写入结果的 HTTP 错误。

已收到 HTTP 401/403 时则显示 `confirmation: rejected`，表示该请求被认证或授权检查拒绝，不代表先前的捕获
或同一轮中更早的 flush 请求被撤销。capture 已被拒绝时，flush 的跳过原因是 `capture_rejected`；捕获结果未知时
仍使用 `capture_not_confirmed`。明确在请求发送前发生的失败不会带上未确认写入标记。

响应头已收到、响应体未能完整读取时，会保留 `http_status` 和通过校验的 `request_id`，并提供
`failure_phase: response_body` 及 `response_body_error`，后者区分 `request_timeout`、`cancelled`、
`connection_failed` 和 `response_too_large`。例如 401 响应体超时仍显示 `authentication_failed`、`rejected`
和响应体超时信息，应先检查凭据，再用请求 ID 定位日志。202 响应体超时仍为未确认，不会启动 flush。
404 的错误响应体没有读到时，不能据此判断缺少路由。

`attempt`、`turn`、`started_at`、各阶段的 `observed_at` 和 `age_ms` 标识记录属于哪次尝试、发生了多久。
`freshness: current` 表示尝试发生在五分钟内，并且记录中的 Scope 与当前解析结果一致。
`stale` 会说明 `age_limit`、`scope_unverified`、`scope_not_observed` 或 `scope_changed`。
这里的新鲜度仅指本地观测的年龄和适用性，不保证服务端 Memory 是最新的。当前 Scope 检查失败时仍可看到旧记录，
但会明确标为过期或未核实，不能把旧成功当作当前成功。

插件只在内存中保留最多 64 个会话与工作目录组合，每个组合保留最近一次尝试。新尝试会替换旧记录，旧请求晚完成
也不能覆盖新结果；达到上限时淘汰旧会话。重启或淘汰后恢复为 `not_yet_observed`。
状态不保存输入正文、准备的上下文、凭据或原始异常文本。查看状态可以只读解析 Scope，但不会执行 prepare、capture、
flush 或修改绑定。Doctor 探测和手动操作也不会覆盖自动执行记录。

## 验证采集、处理和新会话召回

这是会写入测试证据的显式验收。完成上述匹配安装和提取配置后：

1. 运行 `/pc doctor`，确认健康、Scope 和 prepare 检查通过，自动提取已启用。
2. 发送一个独特的项目事实，例如：“The aurora deployment color is violet-cedar-1457.”
3. 分别核实 Source 接收和处理。等待已配置的 Scheduler，或显式运行 `/pc flush`。
   按[Memory 闭环 API 检查](../get-started/configure-models.md)确认处理游标达到 Source position，
   并找到引用该 Source 的 Memory entry。flush 完成但没有生成 entry，不能证明提取成功。
4. 在同一 workspace/Scope 下打开新会话，询问 aurora 的部署颜色，展开实际召回的 snapshot 检查事实。
   仅凭模型回答正确，不能证明发生了召回。

在同一 checkout 执行 `make dsh-runtime-test`，可运行不依赖外部模型服务的确定性验收。
固定版本的真实宿主 fixture 分别检查 Source 接收、处理、新会话召回和 snapshot 持久化。
模型响应是测试 fixture，不能证明外部推理服务的行为。
详见[运行时验收说明](https://github.com/oceanbase/powercontext/blob/master/integrations/dsh/plugins/powercontext/tests/runtime/README.md)。

## 理解插件行为

插件通过三条有明确边界的路径访问同一个 Server：

- 每轮模型开口前，先请求 Runtime 准备一个最终、有界的上下文值（[关闭提示词召回](#把提示词时上下文交给-gateway)时除外），
  再把用户输入采集为 Source 证据；
- DSH 原生 MCP client 连接 `/mcp/`，并将 Server 工具以 `mcp__powercontext__<operation>` 暴露给模型；
- `/pc` 命令和自动生命周期阶段使用有界 HTTP client 执行宿主控制与诊断。

自动路径遵循[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。上下文准备前，召回查询中识别出的凭据会替换为 `[REDACTED]`，
包括 `api_key=…`、`password: …` 等凭据赋值，`Authorization` 和 `Cookie` 头，bearer 与服务商 token，私钥，
以及插件配置的 Server token。含有其中任一项的提示词不会被采集。只是包含标记字样的普通词语，例如 `task-runner`
或 `token budgets`，会原样采集。该规则识别常见形态，不能覆盖所有 secret。

MCP 面覆盖完整 PowerContext profile：Memory 读写、Source 采集、Work Contract、Handoff 与确认、任务结果、
Experience、托管和外部 Skill、候选审查、Scope 管理、持久 Scope binding 以及 Artifact 发布；同时还暴露
profile 契约之外的 Server MCP 工具。插件不会注册 Pi/Hermes 风格的直接 HTTP 操作工具。

依赖 Scope 的 MCP 操作（包括路径参数中的 `scope_id`）必须使用路由元数据中暴露的宿主解析结果；
路由元数据位于本轮消息中，关闭提示词召回时则位于会话的运行时上下文中。
不要通过 `mcp__powercontext__resolve_scope_binding` 和 `allow_default: true` 另选 Server 默认 Scope。
插件会拒绝其他 Scope，而不会重写 MCP 参数；自动生命周期 hook 与模型操作使用相同的项目上下文。

插件启动时，对可选的原生 MCP 初始化最多等待五秒。握手停滞不会阻止普通 DSH 对话，同一个 client 可以在后台
完成连接。工具注册完成前不可用；选择 MCP 操作前应检查当前工具目录。

原生 MCP 消息经过本进程内的流式转发边界，只能发往配置的固定端点；初始化和工具调用中的所有重定向都会被拒绝。
工具发现和 session 仍由原生 client 管理。HTTP 失败仅返回受控的状态码和错误码，不转发上游响应正文或诊断头。
显式写入（包括嵌套的 Handoff 状态、Draft 和准备载体）的内容含有[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)
识别的凭据（包括配置的 Server token）时，会在审批和发送前以 `secret_rejected` 拒绝。显式写入是拒绝而不是脱敏，
所以 `password: rotate it monthly` 这样的正文也会被拒绝；`task-runner`、`risk-based` 这类普通词语可以写入。
插件的 MCP 目录和写操作审批分类由 Server 公开的 `tools/list` 生成，不使用 HTTP 工具表冒充 MCP 目录。

`mcp__powercontext__handoff_current_work` 自行采集边界并返回 `{boundary, handoff}`，不需要预先采集 Source。
只传递完整的 `handoff` 成员，再以 `selection: "prepared"` 将该原值交给 `mcp__powercontext__continue_handoff`。
独立的底层 capture/activate/finalize 流程则把 activation 顶层的 `draft` 交给 finalization，完整保留并传递原生
finalization 结果，不额外包装或只提取其中的内容。

插件按 `POWERCONTEXT_DSH_SCOPE_ID`、session workspace 持久 binding、Server 默认 Scope 的顺序解析一个由
Server 管理的 Scope。workspace 路径只会哈希为外部 binding key。缺少 workspace 时使用 Server 默认 Scope，
不会把 Harness 进程目录作为 Scope。在没有自己 workspace binding 的 linked Git worktree 中，
解析会使用主 checkout 中同一目录的绑定，所以 checkout 的绑定也覆盖它的 linked worktree。这个回退来自 Git 报告的真实路径，
因此只有 checkout 的绑定建立时所用路径不含符号链接，才能匹配。

插件在模型分析提示词前只调用一次 `POST /v1/context/prepare`，关闭提示词召回时不调用。显式 `remember_memory` 不需要模型。

## 排查 MCP 和命令的直接调用失败

宿主 Scope 解析失败或未返回 Scope 时，依赖 Scope 的原生 MCP 工具和 `/pc` 命令会在发送操作前返回受控失败。
刷新失败会清除该会话缓存的 Scope，MCP 调用不能通过上一轮的值绕过失败。普通对话继续，不会因此创建 binding
或切换其他 Scope。取消信号和现有的单请求超时也适用于生命周期 Scope 解析。

在 DeepSeek Harness 内：

- `/pc doctor` 独立检查健康、能力、路由和 Scope；Scope 解析失败时保留其他层的结果，并跳过 prepare。
- `/pc capabilities` 直接查询 Server 能力，无需解析 Scope。
- 未知子命令或缺少参数时，在本地返回用法说明，不访问 Server。
- 裸 `/pc` 显示已解析的 Scope 和 Server origin。解析失败时返回错误，但仍显示 `scope=unresolved`、受控错误信息
  和 `/pc doctor` 恢复提示。配置中的 Scope ID 不会被当作已解析成功；显示的 origin 不包含凭据、路径、查询参数和 fragment。
- `search`、`remember`、`flush`、`review`、`skills scan` 和 `stats` 必须成功解析 Scope；`stats` 仅查询当前 Scope。

| 结果 code | 含义 |
| --- | --- |
| `not_found` | 业务 404。可选的 `error_code` 保留已识别的公开原因，例如 `scope_not_found` 或 `memory_not_found`。 |
| `version_mismatch` | 必需端点返回了没有业务码的 404。应检查 Server 端点和插件、Server 的兼容性；该结果不能证明具体的部署原因。 |
| `authentication_failed` | Server 返回 401，应检查 Authorization 配置。 |
| `unavailable` | 连接失败、超时、取消或 HTTP 503。原生诊断使用 `server_unavailable`。 |
| `unscoped` | resolver 执行完成，但没有返回 Scope。 |
| `invalid_response` | 客户端识别到无效的 Server 响应。 |
| `precondition_failed` | tag 或 revision 前置条件已不匹配当前状态，Server 拒绝了本次写入。应重新读取当前引用，用最新的值重试；若 412 响应体带有已公开的业务码，则报告该业务码。 |
| `precondition_required` | 该变更操作要求携带当前 ETag 的 `If-Match`。应读取资源，再用其 ETag 重试。 |
| `invalid_cursor` | Server 拒绝了不合法或与本次请求不匹配的分页 cursor。应从列表开头重新请求。它是 cursor 这一对的 400 一半，过期的那一半是 `cursor_expired`。 |
| `cursor_expired` | Server 拒绝了分页 cursor。应从列表开头重新请求。 |
| `handoff_report_too_large` | 结果超出响应大小上限；Server 唯一的 413 来源是 Handoff Report 体积限制。应收窄筛选范围后重试。 |
| `capacity_exceeded` | Server 达到容量上限。应稍后重试。 |

已有冲突和校验错误码（如 `revision_conflict`、`invalid_request`）保持原有含义。业务状态码各自保留结果 code 与恢复
动作，只有传输失败和 HTTP 5xx 才使用 `unavailable` 的措辞，因此可恢复的拒绝不会被报告为服务中断。响应体带有
`error.details` 时，该对象会保留在工具结果上。失败结果保留可用的 HTTP status 和 request ID，提示文字使用固定内容，
不透传 Server message。未知错误码不会出现在 `error_code` 或诊断中，也不会仅因无法识别就被判为版本不匹配。

## 排查自动召回和采集

普通消息也会触发 Scope 解析、上下文准备、提示词采集和可选 flush。这些自动阶段失败时，Harness 对话继续。
Scope 解析失败会停止本轮后续的 PowerContext 操作，不会换用其他 Scope 或创建 binding。

`powercontext.dsh` 日志通过 `scope_resolve`、`context_prepare`、`capture_content_source`、`flush_memory`
或 `context_inject` 标识失败阶段。诊断使用固定结果和已识别的公开错误码，不包含 Server message、
提示词内容、凭据或请求路径。同类重复警告在 60 秒内降噪。logger 自身失败也不会丢弃已准备的上下文或打断对话。

能否看到日志取决于 DSH profile 的原生 exporter 配置。本次测试的 DSH 0.1.2-rc.1 Web profile 默认不向终端
导出这些警告。如果 profile 使用 Cordis 的 console exporter（`@deepseek-ai/cordis-plugin-logger-console`），
需要将其 `config.levels.default` 设为 `2` 以包含警告；设为 `3` 可同时查看 debug 事件。
在启动 `dsh web` 的终端中查看 `powercontext.dsh` 记录。这里使用宿主 logger，不增加模型消息或独立日志面板。

必需路由的 404 只有在没有业务错误码时才记录为 `version_mismatch`。Scope 的业务 404 则记录
`invalid_response` 和 `error_code: scope_not_found`。resolver 正常结束但未返回 Scope 时记录
`skipped` 和 `reason: scope_unresolved`。有效的空召回属于正常结果，只写 debug 日志。
Scope 解析失败时，仍可使用 `/pc doctor` 和 `/pc capabilities` 检查 Server。

上下文准备和采集相互独立：prepare 失败后仍可采集输入；capture 或 flush 失败不会丢弃已经准备好的上下文。
Source 被接收不代表已经生成 Memory，后者需要 Server 成功处理。取消会停止后续操作；单个请求超时仍沿用
现有的单请求行为。

## 查看召回的上下文

非空 PreparedContext 只追加一次，消息带有 `source.form=snapshot` 和名为 `PowerContext` 的 section。
在 DSH 0.1.2-rc.1 Web 中，展开已完成轮次的“已思考”过程内容，再展开“上下文注入 — powercontext-dsh”。
其他宿主版本也可能将它展示在上下文浏览器中。section 与发给模型、
保存到会话日志的文字一致：先是插件关于当前请求替换此前快照的说明，然后是 Server 准备的上下文，
其中 Server 的信任策略（trust policy）位于召回条目之前。
重新打开会话历史时，这些元数据仍然保留。

空结果和自动失败不会生成 snapshot，也不会向模型注入错误通知。展示使用宿主已有的 snapshot 能力，
不新增 PowerContext 面板，也不声称存在 Server 尚未返回的 receipt 或来源信息。

## 控制提示词采集

默认开启提示词采集。如果当前工作不应被记录，请在启动 DeepSeek Harness 前关闭：

```bash
export POWERCONTEXT_DSH_CAPTURE_PROMPTS=false
dsh web
```

仅在测试时让插件等待 Source 处理完成：

```bash
export POWERCONTEXT_DSH_FLUSH_ON_CAPTURE=true
```

这会给每个提示词增加推理延迟，不是日常交互设置。`timeoutMs`、`requestTimeoutMs`、`maxBytes` 和 `flushMaxCalls` 是插件 patch 配置，不是环境变量。

## 把提示词时上下文交给 gateway

DeepSeek Harness 的模型请求经过 PowerContext gateway 时，gateway 为每一轮准备并注入上下文；
设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 也会采集这一轮。Core 检查 gateway 转发的每个请求，
拒绝不是 gateway 注入的 prepared-context 块，即使 Core 处于非 enforcing 模式也是如此。
插件的召回会把这样的块作为快照消息加入会话，DSH 之后的每个请求都会带上会话历史。
因此 Core 以 HTTP 422 拒绝这个请求，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`，这一轮在模型收到请求前失败。

DSH 直接调用模型时，gateway 不承载这些流量，请保留插件的默认值。要让 DSH 经过 gateway，
按下面的步骤配置 Core、DSH、插件和 gateway。这些步骤适用于 DSH `0.2.2-rc.1` 及之后的 0.2.2 预发布版本，
它们通过自定义 `llm-pi-ai` provider 访问 gateway。DSH 0.2.1 及更早的版本不允许插件发送下文所述的 gateway 请求头。

### 选择 Core 目标

Core 需要为 `PC_GATEWAY_UPSTREAM_PROFILE` 指定的 profile（未设置时为 `default`）配置目标，
包括 `disabled` 在内的每种隐私模式都需要。没有目标时，Core 以 `target_unsupported` 扣留每个请求，
gateway 对每一轮都返回 HTTP 400。见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。

DSH 发送输出上限（`max_output_tokens`，取自模型的 `maxTokens`）、`store: false`，
并且除非 provider 设置了 `cacheRetention: "none"`，还会把会话 ID 作为 `prompt_cache_key` 发送。
因此目标满足以下条件时，enforcing 模式的 Core 会放行它的请求：

- 声明 `context_window_tokens`、不小于 DSH 模型 `maxTokens` 的 `max_output_tokens`，以及 `validated_utf8_token_bound`；
- 在 `allowed_cache_retention` 中列出 `provider-default`；provider 设置 `cacheRetention: "long"` 时还要列出 `24h`。
  否则 Core 以 `cache_retention_unapproved` 扣留每个请求；
- provider 返回的模型名与 `model` 不同时，在 `response_models` 中列出这些名称。
  否则 Core 以 `response_model_mismatch` 扣留每个响应。

窗口检查把请求的每个 UTF-8 字节计为一个 token。DSH 的工具定义和 system prompt 让会话的第一个请求就已经很大，
因此 `context_window_tokens` 过小时，每一轮都会以 `context_window_exceeded` 被扣留。例如：

```bash
export POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{
  "mode": "enforcing",
  "targets": {
    "default": {
      "endpoint": "https://models.example/v1/responses",
      "model": "approved-model",
      "protocol": "openai-responses",
      "context_window_tokens": 400000,
      "max_output_tokens": 32000,
      "validated_utf8_token_bound": true,
      "allowed_cache_retention": ["provider-default"]
    }
  }
}'
```

其中的 endpoint、模型和上限只是示例。请先为你的模型核实这个上界，再设置 `validated_utf8_token_bound`；
gateway 在启动时发现 Core 的模式，因此修改模式后请重启 gateway。
选择模式前请阅读[上下文复用与最终准入](../operate/context-protection.md)和[推理隐私保护](../operate/inference-protection.md)。

### 让 DSH 指向 gateway

在 profile 的 `cordis.patch.yml`（例如 `$DSH_HOME/profiles/web/cordis.patch.yml`）中，
为 `llm-pi-ai` 添加指向 gateway `/gateway/v1` 的 provider，设置 `api: openai-responses`，
并通过 `agent-default-model` 选择它的模型。`apiKeyEnv` 是保存 gateway 密钥的环境变量名；
DSH 会把密钥作为 bearer token 发送：

```yaml
- id: llm-pi-ai
  config:
    providers:
      powercontext-gateway:
        displayName: PowerContext gateway
        api: openai-responses
        baseURL: http://127.0.0.1:8787/gateway/v1
        apiKeyEnv: PC_GATEWAY_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: approved-model
            contextWindow: 400000
            maxTokens: 32000
- id: agent-default-model
  config:
    provider: powercontext-gateway
    model: approved-model
```

如果 profile 已经配置了 `llm-pi-ai` 的 provider，请把 `powercontext-gateway` 加到已有的 `providers` 中，
不要再添加一个条目。在启动 DSH 的环境中，把 gateway 的 `PC_GATEWAY_API_KEY` 的值导出为 `PC_GATEWAY_KEY`。

`compat.supportsStrictMode` 让 DSH 发出的工具定义（包括 PowerContext 的 MCP 工具）带上 `strict: false`。
gateway 按 DSH 发来的内容转发工具定义，缺少这个开关时，上游会像
[使用自定义的 Responses API provider](#使用自定义的-responses-api-provider)所述那样失败。

请使用 Responses API。DSH 总是流式请求。在 Responses 路由上，gateway 以非流式方式调用模型，
再把检查通过的响应以流的形式重放给 DSH，因此这一轮能够完成并被采集。
在 Chat Completions 路由（`api: openai-completions`）上，gateway 转发 DSH 的流式请求。
enforcing 模式的 Core 会扣留流式响应，gateway 返回 HTTP 400。
非 enforcing 模式的 Core（包括默认的 `disabled` 模式）下，gateway 会原样放行流式响应。
设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 还会拼接终止流式响应中的助手文本，并采集已完成的回合。

### 关闭插件的提示词召回和采集

启动 DSH 前，关闭插件的提示词时召回和提示词采集，并指定 gateway provider：

```bash
export POWERCONTEXT_DSH_PROMPT_RECALL=false
export POWERCONTEXT_DSH_CAPTURE_PROMPTS=false
export POWERCONTEXT_DSH_GATEWAY_PROVIDER=powercontext-gateway
dsh web
```

插件 patch 配置 `promptRecall`、`capturePrompts` 和 `gatewayProvider` 的作用相同。关闭召回后，插件不发送准备请求，
也不向这一步添加任何消息。gateway 把最近一条不是独立宿主提醒的用户消息当作这一轮的消息，
因此加在提示词之后的其他消息，都会取代提示词成为 gateway 的召回查询和采集的用户文本。
所以插件把 Scope 路由加到 DSH 的运行时上下文中，DSH 会把它作为 `<system-reminder>` 用户消息，
放在这一步的消息之后发送。DSH 在会话的第一个请求上发送运行时上下文，
之后只在其中任何部分变化时再次发送，例如 Scope、审批策略改变，或压缩替换了它，
因此运行时上下文不变时，之后的提示词仍是最后一条用户消息。插件也不再提供[只读桌宠记忆服务](#只读桌宠记忆服务)，
因为这个服务返回 prepared-context 块。

插件仍会为每个提示词解析 Scope；`POWERCONTEXT_DSH_CAPTURE_PROMPTS` 为 `true` 时仍会采集提示词；
两项都关闭时，它只为提示词解析 Scope。MCP 工具、`/pc` 命令、侧栏状态和 `/pc doctor` 照常工作，
MCP 操作仍须使用宿主 Scope，模型从运行时上下文中的路由读取这个 Scope。
Scope 尚未解析时，运行时上下文中没有路由。在 `/pc` 中，`injection` 阶段报告 `skipped`，原因为 `recall_disabled`；
Scope 解析成功后，`prepare` 阶段也是如此。

关闭召回后，插件还会在会话 agent 循环的每个模型请求上，把 DSH 会话 ID 作为 `X-PowerContext-Conversation-ID` 发送。
组合部署（`PC_GATEWAY_CORE_UDS`）在一个会话中每条用户消息准备一次，并把结果重放给这条消息的工具循环步骤。
没有这个请求头时，它根据请求的开头推导会话，DSH 发送完整历史的请求也能推导。
请求头仍能区分开头相同的会话，并为采集和前缀提取提供在 gateway 重启后保持不变的会话标识；
推导出的 ID 仅在当前 gateway 进程内用于重放准备结果。独立运行的 gateway（`PC_GATEWAY_CORE_BASE`）
只有设置 `PC_GATEWAY_INJECTION=on` 才会注入。见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。

DSH 的压缩、会话标题和 auto review 请求不是该会话的轮次。
插件不给它们发送会话请求头，而是用 `X-PowerContext-Turn: internal` 标记它们。
gateway 仍会让 Core 检查这类请求，但不为它准备或注入上下文，不加入成本指导指令，也不把它采集为一轮。

DSH 会把这些请求头发给处理该请求的任何 provider，包括它直接调用的 provider；gateway 不会把它们转发给上游。
除非 provider 设置了 `cacheRetention: "none"`，DSH 的 Responses 请求本来就以 `prompt_cache_key` 携带会话 ID。

`POWERCONTEXT_DSH_GATEWAY_PROVIDER` 以 `providers` 下的键指定指向 gateway 的 `llm-pi-ai` provider。
关闭召回后，插件会把它为会话 workspace 解析的 Scope（即 `/pc` 打印的 Scope）作为 `X-PowerContext-Scope-ID`，
发送到这个 provider 的每个请求上，压缩、会话标题和 auto review 请求也包括在内。
gateway 随后在这个 Scope 而不是 `PC_GATEWAY_DEFAULT_SCOPE` 中准备和采集各轮，Core 也在这个 Scope 中检查每个请求。
发给其他 provider 的请求不带 Scope 请求头，[模型路由](#按会话选择-gateway模型路由)上的请求除外。
插件在每条提示词的第一个模型请求之前解析一次 Scope，
因此 binding 改变后，从下一条提示词起生效。
这条提示词的每个请求都使用这次的结果，即使 MCP 工具调用在这条提示词中再次解析了 Scope。
未设置这个变量、也没有配置模型路由时，请求不带 Scope 请求头，gateway 使用 `PC_GATEWAY_DEFAULT_SCOPE`。

会话最近一条提示词没有解析出 Scope、解析出的 Scope 的 ID 无法由请求头携带（早期版本的 Scope 可能如此），
或请求无法与已解析的提示词对应（请求没有会话 ID，或它所在会话还没有提示词解析过 Scope）时，
插件发给 gateway provider 的请求带 `X-PowerContext-Turn: internal`，不带 Scope 请求头和会话请求头。
gateway 不为 internal 请求准备或注入上下文，也不采集它。
这样的一轮因此既没有召回，也不会被采集；gateway 不会改在 `PC_GATEWAY_DEFAULT_SCOPE` 中准备和采集它。
gateway 发送请求之前和放行响应之前，Core 仍会在 `PC_GATEWAY_DEFAULT_SCOPE` 中检查这个请求。
插件为这样的提示词记录一条 `gateway_scope` 诊断，`reason` 为 `scope_unresolved` 或 `scope_id_unsupported`。
对于请求头无法携带其 ID 的 Scope，插件自己的提示词采集和 MCP 工具仍使用该 Scope。
请求头能携带哪些 ID，见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。

修改这些设置后请重启 DSH，然后新建会话。插件召回过上下文的会话会在历史中保留这些上下文，
DSH 之后的请求会再次发送它们，因此 Core 会拒绝这些请求。gateway 只从工具结果中移除插件块，
在 Responses 路由上还会从 developer 消息中移除；插件的快照是用户消息。

### 按会话选择 gateway：模型路由

上面的做法对 DSH 的所有模型生效。如果只想让一部分会话经过 gateway，可以让插件把 gateway 登记为一条模型路由，
并保留插件的默认设置。启动 DSH 前设置 gateway 的地址和可选的模型：

```bash
export POWERCONTEXT_DSH_GATEWAY_URL=http://127.0.0.1:8787/gateway/v1
export POWERCONTEXT_DSH_GATEWAY_MODELS=approved-model
export POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV=PC_GATEWAY_KEY
dsh web
```

插件 patch 配置 `gateway`（`baseUrl`、`api`、`apiKeyEnv`、`models`）的作用相同，环境变量优先。
`api` 默认是 `openai-responses`，也可以设为 `openai-completions`。
gateway 本身仍按[配置 gateway](#配置-gateway)运行，`PC_GATEWAY_KEY` 的导出方式与上文相同。

gateway 没有设置 `PC_GATEWAY_API_KEY` 时，不要设置 `POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV`。
DSH 的适配器要求每个 provider 都有密钥，插件会让路由引用占位凭据 `POWERCONTEXT_DSH_GATEWAY_UNAUTHENTICATED`，
并把它存入 DSH 的凭据存储。没有凭据服务的 profile（例如 headless）需要在启动 DSH 的环境中导出这个变量，值为任意非空字符串。

请为已知上限的模型给出 `maxTokens` 和 `contextWindow`。这条路由是自定义 provider，不继承 DSH 模型目录中同名模型的上限；
没有给出上限的模型使用 DSH 的通用默认值（输出 128,000 token），可能超过模型实际接受的上限。
上限可以写在 patch 配置的 `gateway.models` 中，也可以让 `POWERCONTEXT_DSH_GATEWAY_MODELS` 取 JSON 数组：

```bash
export POWERCONTEXT_DSH_GATEWAY_MODELS='[{"id":"approved-model","contextWindow":400000,"maxTokens":32000}]'
```

用逗号分隔的模型名时，同名模型沿用 `gateway.models` 中配置的上限。
profile 中这条路由已有的模型上限会保留，除非上述配置为同一个模型给出了新的值。

插件通过 DSH 的设置服务把 `powercontext-gateway` 写入该 profile 的 `llm-pi-ai` provider，并保留已有的 provider，
模型选择器中随后出现 **PowerContext gateway**。没有设置服务的 profile（例如 headless）不会自动登记，
请按[让 DSH 指向 gateway](#让-dsh-指向-gateway)手工声明同名的 provider。

插件按每一步所选的模型决定自己的行为：

| 行为 | 模型在 `powercontext-gateway` 路由上 | 其他模型 |
| --- | --- | --- |
| 插件的提示词时召回和提示词采集 | 关闭，由 gateway 完成 | 不变 |
| PowerContext 的 MCP 工具 | 对该 Agent 隐藏 | 不变 |
| 系统提示中的 PowerContext 使用指引 | 省略 | 不变 |
| [只读桌宠记忆服务](#只读桌宠记忆服务) | 对该会话返回 `unavailable` | 不变 |
| gateway 请求头 | 发送 | 不发送 |

这条路由上的请求遵循与 `POWERCONTEXT_DSH_GATEWAY_PROVIDER` 所指 provider 相同的 Scope 规则，
见[关闭插件的提示词召回和采集](#关闭插件的提示词召回和采集)。
每个请求（压缩、会话标题和 auto review 请求也包括在内）都以 `X-PowerContext-Scope-ID` 携带会话最近一条提示词解析出的 Scope，
即 `/pc` 打印的 Scope，gateway 因此在与 `/pc` 命令相同的 Scope 中准备和采集，而不是使用 `PC_GATEWAY_DEFAULT_SCOPE`。
插件在这条路由上仍会在每条提示词的前置步骤中解析 Scope，只是关闭了自己的召回和采集。
解析失败、超时、没有结果，或解析出的 Scope 的 ID 无法由请求头携带时，
请求带 `X-PowerContext-Turn: internal`，不带 Scope 请求头和会话请求头：
gateway 只转发请求，这一轮不使用记忆，也不会被采集，Core 在 `PC_GATEWAY_DEFAULT_SCOPE` 中检查它。

已知限制：

- `powercontext-project-context` Skill 在这条路由上仍然可见，DSH 没有按会话隐藏 Skill 的接口。
  它描述的 MCP 工具在这条路由上不可用，请改用 `/pc` 命令。
- DSH 在一步的前置钩子之前就确定了这一步的工具集。会话中途切换模型后，第一步可能仍沿用切换前的工具可见性。
- 插件召回过上下文的会话不能切换到这条路由，原因同上文；请新建会话。
- DSH 没有插件卸载钩子。移除插件前先在会话中运行 `/pc route remove`，
  否则 `powercontext-gateway` 会留在模型选择器中。只要插件仍然安装并配置了 gateway 地址，下次启动时会重新登记这条路由。

### 配置 gateway

以组合部署（`PC_GATEWAY_CORE_UDS`）运行 gateway，它默认注入带有会话标识的请求。设置：

- `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 设为目标的 `endpoint`，`PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` 设为供应商密钥。
  未设置 URL 时，Responses 路由返回 HTTP 501 `responses_route_disabled`。
- `PC_GATEWAY_API_KEY` 设为 DSH 通过 `apiKeyEnv` 发送的密钥。监听非回环地址时必须设置。
- Core 启用鉴权时，把 `PC_GATEWAY_CORE_TOKEN` 设为经过认证的服务身份。
  请在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应的 Server 资源上授予它 `server.observer`，
  并在 `PC_GATEWAY_DEFAULT_SCOPE` 以及每个通过 `X-PowerContext-Scope-ID` 选择的 Scope 上授予 `scope.contributor`（包含 `scope.read`）。
  使用模型路由或设置 `POWERCONTEXT_DSH_GATEWAY_PROVIDER` 时，这些 Scope 就是插件发送的各个 workspace Scope。
  gateway 会采集各轮，因此请使用 `scope.contributor` 而不是 `scope.viewer`。
  见[网关认证边界](../operate/deploy-server.md#网关认证边界)。
- `PC_GATEWAY_SEDIMENT=on`，让 gateway 把每个完成的轮次采集为 Source。
- `PC_GATEWAY_DEFAULT_SCOPE` 设为不带 Scope 请求头的请求所用的 Scope。
  没有模型路由、也未设置 `POWERCONTEXT_DSH_GATEWAY_PROVIDER` 时，把它设为插件为该 workspace 解析的 Scope，
  `/pc` 会打印这个 Scope。

模型路由上的请求，以及发给 `POWERCONTEXT_DSH_GATEWAY_PROVIDER` 所指 provider 的请求，携带其提示词解析出的 Scope。
提示词没有可用的 Scope 时，这些请求改带 `X-PowerContext-Turn: internal`：
gateway 既不为它们准备上下文，也不采集它们，Core 在 `PC_GATEWAY_DEFAULT_SCOPE` 中检查它们。
两者都没有配置时，请求都不带 Scope 请求头，
gateway 因此在 `PC_GATEWAY_DEFAULT_SCOPE` 中准备和采集所有会话，而不是在插件为各个 workspace 解析的 Scope 中。

gateway 密钥不限制请求选择哪个 Scope：任何能调用 gateway 的客户端，
都能选择 gateway 的 Core 凭据可访问的任何 Scope。见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。
Core 启用鉴权时，DSH 在新的 workspace 中工作之前，请先在它的 Scope 上授予这些角色。
gateway 的鉴权设置和请求大小上限，见[部署 Server](../operate/deploy-server.md#网关认证边界)。

## 连接启用鉴权的本地 Server

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在包含匹配 Authorization header 的环境中启动 DeepSeek Harness：

```bash
export POWERCONTEXT_DSH_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
dsh web
```

不要把 token 写进 patch 文件或 Server URL。Server 不可用时，召回和采集会正常降级。插件加载仍然需要 DeepSeek Harness 的 peer 模块。

## 验证安装

```bash
powercontext doctor
powercontext doctor dsh
```

`doctor` 检查已安装的包和 Server。`doctor dsh` 检查 DeepSeek Harness CLI，以及 dump-config 是否包含插件 id `powercontext-dsh`。

## 移除插件

```bash
powercontext setup dsh --remove
powercontext setup dsh --remove --profile desktop
```

移除作用于已保存的 profile，或 `--profile` 指定的 profile。
它用 `dsh plugin --profile <profile> remove` 注销 `powercontext-dsh`；如果注册了 `powercontext-dsh-pet`，也会一并注销。
随后删除 package 链接，以及 setup 克隆的源码 checkout。
其他链接仍指向的 checkout 会保留：任一 DSH profile（包括当前 profile）中的其他 package、OpenCode TUI 配置中的条目，
或用 `--source` 指向它的 Codex、Claude Code marketplace。
无法读取其他 Agent 的配置时，checkout 也会保留，结果会说明保留的原因。
该 profile 的 `cordis.patch.yml` 和 dsh-pet 记忆状态会保留，其中包括插件登记的 `powercontext-gateway` [模型路由](#按会话选择-gateway模型路由)；移除前先运行 `/pc route remove`。patch 中仍留有这条路由时，移除结果会给出提示，setup 不改写这个文件。
从 Desktop profile 移除插件前，请完全退出 DSH Desktop。

只要还有其他 profile 注册了插件，共享的 Skill、已保存的凭据和连接就会保留，结果会列出这些 profile 和移除它们的命令。
其他 profile 的 manifest 无法读取时，这些内容也会保留；
结果会列出该 manifest，修复或删除该 profile 后再次移除即可。
该 profile 的 DSH 命令不可用时，移除仍会删除 PowerContext 的文件和共享状态，并给出之后要运行的 `dsh plugin` 命令。
对于 Desktop profile，请用 Desktop 安装的 dsh 运行这些命令，
或带上 `--dsh-command /path/to/Desktop/resources/runtime/cli/bin/dsh`（Windows 上为 `dsh.cmd`）再次移除。
移除会保留哪些内容见 [CLI](../develop/interfaces.md#cli)。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_DSH_BASE_URL` | `http://127.0.0.1:8000` | 插件使用的 Server 地址 |
| `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP` | `false` | 显式允许非环回明文 HTTP |
| `POWERCONTEXT_DSH_SCOPE_ID` | 未设置 | 在 workspace binding 和 Server 默认值之前显式选择已有 Scope |
| `POWERCONTEXT_DSH_AUTHORIZATION` | 未设置 | MCP 与生命周期 HTTP 请求使用的完整 `Bearer <token>` header |
| `POWERCONTEXT_DSH_PROMPT_RECALL` | `true` | 每次模型调用前准备并添加上下文，并提供桌宠记忆服务；`false` 把提示词时上下文交给 gateway，并发送 gateway 会话请求头和 internal 轮次请求头 |
| `POWERCONTEXT_DSH_GATEWAY_PROVIDER` | 未设置 | 经由 gateway 的 `llm-pi-ai` provider；关闭提示词召回时，它的请求与模型路由上的请求一样，以 `X-PowerContext-Scope-ID` 携带提示词的 Scope，提示词没有可用的 Scope 时带 `X-PowerContext-Turn: internal`；发给其他 provider 的请求不带 Scope 请求头 |
| `POWERCONTEXT_DSH_CAPTURE_PROMPTS` | `true` | 把用户提示词采集为 Source 证据 |
| `POWERCONTEXT_DSH_GATEWAY_URL` | 未设置 | gateway 的 API 根地址；设置后插件登记 `powercontext-gateway` [模型路由](#按会话选择-gateway模型路由) |
| `POWERCONTEXT_DSH_GATEWAY_MODELS` | 未设置 | 路由提供的模型：用逗号分隔的模型名，或带 `contextWindow`、`maxTokens` 的 JSON 数组 |
| `POWERCONTEXT_DSH_GATEWAY_API` | `openai-responses` | 路由使用的协议，也可以是 `openai-completions` |
| `POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV` | 未设置 | DSH 用作 gateway 访问密钥的凭据名，不是密钥本身；gateway 不要求密钥时不设置 |
| `POWERCONTEXT_DSH_FLUSH_ON_CAPTURE` | `false` | 采集后等待 Source 处理 |
| `POWERCONTEXT_DSH_OWNER_LOCAL` | 未设置 | `true` 声明 loopback 上的 DSH Web 宿主属于你自己，[侧栏状态](#侧栏状态与诊断)因此接受它；与 patch 配置 `ownerLocal` 相同 |

### 配置取值与校验

- **patch 数值**：`timeoutMs` 与 `requestTimeoutMs` 取 1 到 2147483647 ms 之间的整数，`maxBytes` 取 512 到 32768 之间的整数，`flushMaxCalls` 取 1 到 16 之间的整数。值留空（如 YAML 中只写 `timeoutMs:`）时使用默认值。
- **patch 开关**：`promptRecall`、`capturePrompts`、`flushOnCapture` 与 `ownerLocal` 取不带引号的 `true` 或 `false`；带引号的 `"false"` 是文本，会被拒绝。值留空时视为未设置，使用默认值。
- **布尔环境变量**：表中的布尔变量接受 `true`、`false`、`1`、`0`、`yes`、`no`、`on` 或 `off`，不区分大小写；空值视为未设置，但 `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP` 会拒绝空值。
- **无效值**：上述 patch 配置或布尔环境变量的值无效时，DSH 在 `invalid config` 日志中写明原因（例如 `POWERCONTEXT_DSH_CAPTURE_PROMPTS must be a boolean`），并且不启动 PowerContext 插件；改正之前不会添加工具、Hook 或 `/pc` 命令。

`timeoutMs`、`requestTimeoutMs`、`maxBytes` 和 `flushMaxCalls` 是插件 patch 配置。Server 不可用时，召回和采集会降级；修改这些变量后需要重启 `dsh web`。

每次模型调用前，自动 Scope 解析、上下文准备和采集共用 `timeoutMs`（默认 4000 毫秒），单个请求受
`requestTimeoutMs`（默认 3000 毫秒）限制。模型调用会等待这段预算，所以 Server 响应慢时，每次调用最多延迟
`timeoutMs`。上下文准备超时后，剩余预算仍可用于采集；预算内已准备好的上下文，即使采集或 flush 用完剩余预算，
也照常注入。只有宿主取消会撤回已准备的上下文。

`get_readiness`（包括 `/pc doctor` 中的检查）使用 `max(requestTimeoutMs, 40000)` 毫秒的请求预算，
以容纳冷缓存下默认 30 秒的推理探测、后续最多 5 秒的访问控制检查，并留出网络传输余量。
Doctor 在 `configuration.readiness_request_timeout_ms` 中报告该预算，同时保留普通请求的
`request_timeout_ms`（默认 3000 毫秒）。如果 Server 配置了更长的探测预算，需要相应增加
`requestTimeoutMs`。其他请求沿用配置的期限，调用方取消仍会立即终止 readiness 请求。

环回地址默认允许明文 HTTP；远程 HTTP 需要显式设置 `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP=true`，
HTTPS 证书校验仍然启用。主机地址变量依次读取 `BASE_URL`、`SERVER_URL`、`ENDPOINT`，然后才读取
`POWERCONTEXT_CLIENT_SERVER_URL`。安装与持久化同意见[连接远程 Server](../operate/connect-remote-server.md)。


### Memory 协议升级检查

独立的 `powercontext doctor dsh` 会检查所选 Web/Desktop profile 的注册状态与已安装插件协议声明。缺少声明的旧包
显示为未验证/degraded，并提示更新；不能仅凭包版本号或健康检查判定兼容。会话内的 `/pc doctor` 还会核对 Server 的
Memory 协议声明、Atomic 路由及过期的原生 MCP 修改工具。恢复时保留 `legacy_memory_operation_unsupported`，不移除
CAS、不自动重放写入。具体步骤见 [协议升级](../operate/atomic-memory-migration.md#客户端与-agent-host-的协议兼容)。


## 只读桌宠记忆服务

宿主插件提供可选 Cordis 服务 `powercontextCompanionMemory`，协议为
`powercontext.companion-memory.v1`。同一宿主内受信任的插件可以通过 `ctx.get()` 软查询，
不增加 Server HTTP 路由，也不暴露凭据或原始客户端。[关闭提示词召回](#把提示词时上下文交给-gateway)时，插件不提供这个服务；会话的模型在 [`powercontext-gateway` 路由](#按会话选择-gateway模型路由)上时，它对该会话返回 `unavailable`。

`prepare({ sessionId, query?, maxBytes?, signal?, traceContext? })` 从真实宿主会话读取工作目录，复用运行中插件的
客户端、认证、传输策略和 Scope 覆盖设置。必须有持久的 DSH 工作区绑定或显式 Scope，
解析时使用 `allow_default: false`。省略 query 时返回 `connected`；给定 query 时仅准备 Memory
类型，返回 `ready` 或 `empty`。成功结果包含 `bindingId`、`scopeId`、`workspace` 以及可选的
`content`。消费方应以 `bindingId` 隔离本地历史；连接凭据、工作区或 Scope 变化时，绑定身份也会变化。
不同连接上相同的 Scope ID 不代表同一份记忆。

服务拒绝缺失会话、请求期间工作目录变化、无法解析 Scope、格式错误的召回结果、取消和超时。
脱敏失败原因为 `session-required`、`workspace-unavailable`、`scope-unavailable` 和
`connection-unavailable`。插件卸载时取消请求并注销服务。调用方应校验协议、自设等待上限，
在服务不存在或失败时继续正常工作。

该接口只读取项目 Memory，不采集桌宠对话、不启动另一个 Server、不将桌宠私有记忆合并进代码项目，
也不隐式跨父级或用户 Scope 召回。它服务于同一 DSH 进程内受信任的插件，不是浏览器凭据代理，
也不是互不信任插件之间新增的授权边界。

可选追踪字段 `traceContext: { traceparent }` 接受有效的 W3C version-00 父级，trace ID 和 span ID
不能全为零。客户端只在本次 `prepare_context` HTTP 请求上转发它；无效元数据会被忽略，并发调用
各自保留父级。本扩展不关联工作区绑定请求、不配置全局 tracer／exporter、不转发任意请求头或
baggage、不改变授权，也不将追踪元数据放入查询。Server 需要单独启用并配置 OTLP 导出器，才能
看到下游阶段。旧调用方可以省略该字段，旧服务实现也可忽略它，不影响召回。
