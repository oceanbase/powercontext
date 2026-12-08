---
title: "RFC 3003: 在 DSH 中以模型路由接入 PowerContext gateway"
description: 让 DSH 用户只安装一个插件，就能通过可选择的模型路由使用 gateway 的完整回合采集与召回的设计提案。
---

- Proposal Name: `dsh_gateway_model_route`
- Start Date: 2026-12-03
- Status: 提案
- RFC PR: [oceanbase/powercontext#3003](https://github.com/oceanbase/powercontext/pull/3003)
- Tracking Issue: 待创建
- Related RFCs: [RFC 2199](2199-powercontext-gateway.md)、[RFC 2086](2086-core-inference-gates-and-optional-gateway.md)、[RFC 2528](2528-dsh-plugin-ui-and-agent-handoff.md) 和 [RFC 1892](1892-script-installation.md)
- Related Issues: [#2040](https://github.com/oceanbase/powercontext/issues/2040)

# Summary

PowerContext DSH 插件在 DSH 的模型选择器中登记一条名为 `powercontext-gateway` 的模型路由。用户选中它，模型请求就经过本机的 PowerContext gateway：gateway 负责召回和注入，并把完整回合（用户输入、工具调用、助手回复）采集为 Source。用户选回其他模型，插件恢复现有行为。

用户按 DSH 的标准方式安装插件：在 **Plugins → Add plugin** 中输入 `powercontext-dsh`。gateway 可执行文件随 npm 平台包分发；Core 的运行环境在首次使用时下载。Core 和 gateway 作为当前用户的常驻服务由 `powercontext service` 统一管理，DSH 插件只确保它们在运行，不启动第二份。上游模型的地址和密钥在插件面板中填写。

本文是设计提案，不代表相关行为已经发布。

# Motivation

DSH 用户今天有两条接入路径，各有明显缺口。

**插件路径只记得住用户说过的话。** 插件在每轮开始时采集用户提示词，助手回复和工具结果不进入 Source。实测中，用户陈述的事实能在新会话召回，助手在工具调用后做出的决定没有入库，新会话回答“不知道”。所有基于 hook 的宿主插件都是这个设计；要采集完整回合只能经过 gateway。

**插件路径的固定开销大。** 插件向模型暴露 Server 的全部 63 个 MCP 工具。同一任务的首个请求，不装插件是 4,389 输入 token，装了是 34,432（[#2040](https://github.com/oceanbase/powercontext/issues/2040) 在其他宿主上量到同类开销）。

**gateway 路径效果好，但装不起来。** 现有文档要求用户分别安装 Core、下载 gateway、手写 `cordis.patch.yml` 声明 provider、配置 Core 的上游目标、设置多组环境变量，并在三个终端中分别启动。DSH 自己的插件安装只需要输入一个名字。

**文档推荐的安装方式目前不可用。** `powercontext-dsh` 尚未发布到 npm，按文档在 DSH 中输入包名会得到 404。

目标是把 gateway 路径的效果装进插件路径的安装体验里。

# Guide-level explanation

## 安装

1. 在 DSH 中打开 **Plugins → Add plugin**，输入 `powercontext-dsh`，安装后重启。
2. 打开侧栏的 PowerContext 面板。首次打开时面板显示“尚未准备运行环境”，点击 **准备** 后下载并校验 Core 运行环境，注册并启动本机服务。
3. 在面板的 **模型** 页选择供应商预设（DeepSeek、OpenAI 或自定义），填写模型名和密钥，**测试连接** 通过后保存。上游密钥保存在本机服务的受保护配置中（模式 0600），不进入 DSH 的 profile 或凭据存储。

以上步骤以 DSH Desktop 为主路径。在 `dsh web` 上，面板的写操作只在确认了本机所有者之后开放，见第 6 节。

完成后，DSH 的模型选择器中出现 **PowerContext gateway** 及所填的模型。

## 使用

- 在会话中选择 **PowerContext gateway** 下的模型：这一会话的召回、注入和采集由 gateway 完成。插件不再向模型注册 PowerContext 的 MCP 工具，也不发送自己的召回和采集请求。
- 选择其他模型：插件按现有方式工作（提示词采集、每轮一次召回、MCP 工具）。
- gateway 路由上，Core 不可达时对话照常进行，但这一回合不使用记忆；面板和状态栏显示“本回合未使用记忆”及原因。
- 两种会话可以同时存在。`/pc`、`/pc doctor`、面板和 Dashboard 在两种会话中都可用。

## 服务的生命周期

Core 和 gateway 是当前用户的常驻服务，不随 DSH 启停：

- DSH 启动时，插件探测服务；未在运行且不是用户手动停止的，插件请求启动。
- 已在运行时插件什么都不做。多个 DSH 进程（Web、Desktop、headless）共用同一份服务。
- 用户用 `powercontext service stop` 手动停止后，插件不会重新拉起，面板显示“已手动停止”和恢复命令。
- 同一份服务也可供其他 Agent 的 PowerContext 集成使用。

## 示例

用户在一个会话中让助手运行脚本并据此选定发布代号。助手的回复和工具调用随这一回合被采集。第二天在新会话中询问“上次定的发布代号是什么”，gateway 在请求到达模型前注入相关记忆，助手直接回答。整个过程中用户没有调用任何记忆工具。

# Reference-level explanation

## 1. 职责划分

| 组件 | 职责 |
| --- | --- |
| DSH 插件 | 登记模型路由；按会话所选模型切换自身行为；面板配置；引导安装运行环境；确保服务在运行 |
| `powercontext service` | Core 与 gateway 的注册、启动、停止、崩溃重启；保留用户的显式停止 |
| gateway | 召回与注入、完整回合采集、前缀抽取所需的会话前缀 |
| Core | 存储、抽取、检索；对 gateway 转发请求的准入检查 |

插件不拥有 Core 或 gateway 进程，不引入独立的 Ops 工具包，也不修改 DSH 源码。

## 2. 登记模型路由

插件通过 DSH 的设置服务向内置适配器 `llm-pi-ai` 的 `providers` 写入一条路由：

```yaml
- id: llm-pi-ai
  config:
    providers:
      powercontext-gateway:
        displayName: PowerContext gateway
        api: openai-responses
        baseURL: http://127.0.0.1:8000/gateway/v1
        apiKeyEnv: POWERCONTEXT_DSH_GATEWAY_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: <模型名>
```

- 写入使用设置服务的合并更新，保留用户已有的其他 provider。
- 路由声明 `compat.supportsStrictMode`，与集成文档中的 gateway provider 片段一致，使函数工具带着显式的 `strict: false` 发送。
- 路由写在用户的 profile 层。DSH 的插件管理没有提供卸载钩子，因此路由由插件的 `/pc route remove` 命令移除；只通过 DSH 界面卸载插件会在模型选择器中留下这条路由，文档说明卸载前先执行移除命令。`powercontext setup dsh --remove` 沿用不改写用户 patch 的规则：patch 中仍声明这条路由时，它在结果中给出提示。
- 没有设置服务的 profile（例如 headless）不会自动登记，文档提供等价的 patch 片段。
- 不再挂载第二个 `llm-pi-ai` 实例：它会因重复声明内置 provider 目录而加载失败。
- `baseURL` 指向本机服务对外的唯一端口，见第 6 节。
- gateway 的访问密钥不由插件生成。它由 `powercontext service` 分配并保存在 PowerContext 数据目录中，由共用这份服务的所有宿主读取；插件只把读到的值通过 DSH 的凭据服务以 `POWERCONTEXT_DSH_GATEWAY_KEY` 提供给 `llm-pi-ai`，不改写它。服务在回环上未启用访问密钥时，这个凭据不承担鉴权作用。运行时修改进程环境变量对 DSH 无效，因为 DSH 读取的是启动时的环境快照。

## 3. 按会话切换

插件以每一步固定的模型选择为准：

| 行为 | 选中 gateway 路由 | 选中其他路由 |
| --- | --- | --- |
| 插件的提示词时召回与注入 | 关闭 | 现有行为 |
| 插件的提示词采集 | 关闭 | 现有行为 |
| PowerContext MCP 工具 | 对该 Agent 隐藏 | 现有行为 |
| 使用指引 | 从该步的系统提示中省略 | 现有行为 |
| Skill | 保持登记 | 现有行为 |
| `powercontextCompanionMemory` 服务 | 对该会话返回不可用 | 现有行为 |
| `X-PowerContext-Scope-ID` / `X-PowerContext-Conversation-ID` / `X-PowerContext-Turn` 请求头 | 发送 | 不发送 |
| `/pc` 命令、面板、Dashboard | 可用 | 可用 |

实现约束：

- DSH 在 `agent/pre-step` 之前就解析好这一步的工具集。因此工具的隐藏在 `agent/created` 时按 Agent 当前的模型选择执行，并在每个 pre-step 重新同步，供之后的步骤使用。
- 会话中途切换模型后的第一步可能仍带着切换前的工具可见性；这是已知边界，见未决问题。
- 插件曾注入过快照的会话切换到 gateway 路由时，历史中的 prepared-context 块会被 Core 拒绝。插件在切换时提示用户新建会话。
- DSH 按步组装系统提示，并带有该步的模型选择，因此使用指引可以按步省略。Skill 在 DSH 中是全局登记的，没有按会话隐藏的接口；它在 gateway 路由上保持可见，其内容描述的 MCP 工具在该路由上不可用。
- `powercontextCompanionMemory` 返回的内容带有 prepared-context 块，gateway 会拒绝不是它自己注入的块，因此该服务对 gateway 路由上的会话返回不可用。`powercontext-dsh-pet` 适配器不使用这个服务，它直接访问 Core 并使用宠物自己绑定的 Scope，不受按会话切换影响。
- 这条路由上不属于会话回合的模型请求标记为 `X-PowerContext-Turn: internal`：DSH 以 `purpose` 标记的请求（压缩、会话标题、自动审查），以及没有经过会话前置步骤的请求，例如同一宿主中其他插件发起的请求。gateway 对这些请求只转发。
- 现有的全局开关 `promptRecall` 和 `capturePrompts` 保留，用于用户自行部署 gateway 的场景。

## 4. Scope

插件把为当前工作目录解析出的 Scope 通过 `X-PowerContext-Scope-ID` 发送给 gateway，使 gateway 的召回与采集和 `/pc` 命令落在同一个 Scope。Scope 的解析沿用插件现有的解析器：由 Core 按工作区绑定解析，并允许回退到 Server 的默认 Scope。解析成功时，无论结果是绑定的 Scope 还是 Server 的默认 Scope，插件都显式发送该 Scope。

解析请求失败、超时或没有返回可用的 Scope 时，插件不会让 gateway 改用其他 Scope：它为该请求发送 `X-PowerContext-Turn: internal`，gateway 只转发请求，不召回、不注入、不采集。这与插件路径现有的行为一致，即解析不出 Scope 时跳过召回与采集。因此在这条路由上，插件发出的每个请求要么带有解析出的 Scope，要么被标记为不参与记忆；gateway 实例的默认 Scope 不会被这些请求使用。

## 5. 分发

| 制品 | 渠道 | 说明 |
| --- | --- | --- |
| `powercontext-dsh` | npm | 现有发布作业；需要完成首次发布 |
| `powercontext-gateway-<platform>-<arch>` | npm，作为插件的可选依赖 | 每个包只含一个可执行文件，约 10 MB；由包管理器按平台选择；只作为下载渠道 |
| Core 运行环境归档 | GitHub Release，首次使用时下载 | 自带解释器和依赖，用户不需要 Python、uv 或 Git |

Core 运行环境复用托管资源生产器（`prepare_managed_resources.py` 与 `produce_managed_resources.py`）的产物。插件按固定清单中的地址和 SHA-256 下载并校验，解包到 PowerContext 数据目录下的按版本命名的子目录。渲染层不能提供下载地址、命令或安装路径。

gateway 的 npm 平台包只是下载渠道。准备阶段把其中的可执行文件复制到 PowerContext 数据目录，与 Core 运行环境一起按版本托管；服务定义引用的是这份拷贝，不引用 DSH 的 `node_modules`。卸载或升级 `powercontext-dsh` 因此不会移动或删除其他 Agent 共用的服务所依赖的文件。

运行环境归档目前约 205 MB，解包后约 745 MB，其中解释器的共享库和可执行文件各有完整的重复拷贝（约 250 MB）。去除这些重复，并提供在中国大陆可达的下载镜像，是第 5 项交付的前置条件。

## 6. 服务管理

**部署形态。** `powercontext service` 的服务定义扩展为同时覆盖 gateway：gateway 与 Core 一起注册、启动和停止，采用组合部署，两者之间使用 UDS，对外只监听一个回环端口。端口沿用 8000，现有的 `/pc`、Dashboard、CLI 和 Desktop 客户端不需要改地址。这要求放开 `service/launcher.py` 目前对个人服务使用 UDS 的限制。组合部署下召回注入默认开启，采集通过 `PC_GATEWAY_SEDIMENT=on` 显式开启。gateway 停止时 Core 也不可达；这种情况下应当恢复 gateway，而不是绕过它。

**确保运行。**

- 插件启动时先探测服务的健康端点。正常时不调用任何命令；`service status` 的启动开销约 4 秒，不放在快速路径上。
- 探测失败时，插件读取 `service status --json`：未安装则在用户确认后 `install`；已安装、未运行且不是手动停止则 `start`；手动停止则只显示状态。
- 服务定义绑定运行环境和 gateway 可执行文件在 PowerContext 数据目录中的绝对路径。升级后重新执行 `install`；需要数据库迁移时先完成迁移，再启动。

**密钥。** 涉及两个不同的密钥：

| 密钥 | 用途 | 归属与存放 |
| --- | --- | --- |
| gateway 访问密钥 | 宿主访问本机 gateway | 由 `powercontext service` 分配，保存在 PowerContext 数据目录；各宿主只读取 |
| 上游 API 密钥 | gateway 与 Core 访问上游模型 | 保存在服务的受保护配置中（模式 0600）；面板不回显 |

**配置的归属。** 多个客户端（Desktop、CLI、DSH 插件）共用同一份服务。谁可以修改服务的配置、修改如何合并、环境文件身份绑定失效后如何重新登记，由一份独立的配置管理设计规定。本提案不定义这些规则；第 6 项交付（面板的模型配置页）在该设计确定后与它对齐。本机已有服务（例如由 Desktop 注册）时，插件复用它，不重新注册，也不改变它绑定的运行环境。

**Core 不可达时的行为。** 受管服务以 `PC_GATEWAY_DEGRADE=passthrough` 运行：gateway 在运行但无法使用 Core 时，请求照常转发，不召回、不采集。这只在用户能看到“记忆未生效”时才可接受，因此插件必须显示它：这条路由上每一步开始前插件都要向 Core 解析 Scope，解析失败时该请求按第 4 节标记为不参与记忆，面板和状态栏同时显示“本回合未使用记忆”及原因。服务整体停止时请求无法转发，插件的错误提示给出两个恢复方式：启动服务，或切换到直连模型。

**面板的写操作。** 面板从只读的状态展示扩展为会下载并解包运行环境、注册登录时启动的服务、保存上游密钥、修改 DSH 的模型配置。这些操作沿用状态接口现有的本机所有者判定，不放宽：

| 宿主 | 面板的写操作 |
| --- | --- |
| DSH Desktop | 开放，每项操作前逐项确认 |
| `dsh web`，已配置 `ownerLocal` | 同 Desktop |
| `dsh web`，未确认本机所有者 | 不开放；面板显示当前状态和等价的终端命令 |

## 7. 供应商、模型与保护模式

- 一个 gateway 实例为每种协议配置一个上游地址（Chat Completions 一个，Responses 一个），或者配置一个订阅通道；订阅通道一次只能选一种，并取代上游的 API 密钥。首期面板只配置一个使用 API 密钥的供应商，并提供 DeepSeek、OpenAI 和自定义三种预设；预设决定协议和地址，用户不需要自己判断使用 Responses 还是 Chat Completions。保存前的 **测试连接** 用所填的模型发送一次最小请求。
- 路由优先使用 Responses 协议。DeepSeek 的 API 提供与 Responses 兼容的无状态接口（`base_url` 为 `https://api.deepseek.com`，支持流式输出和函数工具，不支持 `store` 与 `previous_response_id`），因此 DSH 的默认模型也走 Responses 路由；只提供 Chat Completions 的供应商使用 Chat 路由。
- 同一供应商下可以登记多个模型。Core 保护模式为 `disabled` 时，gateway 按请求中的模型名转发，不限于某一个模型。
- 本提案面向个人用户，只在 Core 默认的 `disabled` 保护模式下设计和验收。`enforcing` 模式要求为每个目标声明模型、窗口和缓存策略，属于团队部署的范畴，面板不生成这类配置，也不在该模式下提供这条路由。
- 同时使用多个供应商需要多个 gateway 实例或 gateway 自身的改动，不在本提案范围内。
- 记忆抽取使用的模型在模型页中配置，默认值为“自动”。自动模式下，抽取沿用该回合保留的请求前缀，因此使用该回合对话所用的模型并复用它的前缀缓存；前缀不可用或不比普通抽取便宜时，回落到 Core 的生成模型，默认取模型页中的第一个模型。用户显式指定抽取模型时使用所指定的模型。抽取的费用计入用户的上游账户，模型页说明这一点。

## 8. 与现有路径的关系

- `powercontext setup dsh` 的源码安装路径保留，面向开发和调试。
- 用户自行部署 gateway 的方式保留；插件检测到路由已由用户声明时不覆盖。
- 默认注册的 MCP 工具集改为 `recommended` 档（[#2040](https://github.com/oceanbase/powercontext/issues/2040)），与本提案相互独立，可单独交付。

## 9. 实施与验收

建议按以下顺序交付，每一项独立可用：

1. 完成 `powercontext-dsh` 的 npm 首次发布；文档在发布前以源码安装为推荐路径。
2. 插件登记模型路由并按会话切换，提供移除路由的命令（依赖用户自行运行的 gateway）。
3. 插件发送 Scope 请求头，与第 2 项在同一个改动中交付，使 gateway 路由从一开始就不使用 gateway 实例的默认 Scope。
4. gateway 的 npm 平台包；`powercontext service` 以组合部署覆盖 gateway，并分配 gateway 访问密钥。
5. Core 运行环境归档的发布，以及插件的引导安装。前置条件：归档去重，以及中国大陆可达的下载镜像。
6. 面板的模型配置页，与独立的配置管理设计对齐。
7. gateway 在 `disabled` 保护模式下向客户端实时转发流式输出。Core 在 `before_send` 的准许结果里按请求许可提前交付；gateway 在转发的同时缓冲回复，放行记录与采集在流结束后完成。客户端在回复结束之前断开时调用取消；回复已经完整之后断开不取消收尾工作，它们在限定时间内完成，期间保持并发许可。先交付 Chat Completions 路由，再交付 Responses 路由。在它交付之前，文档不把这条路由作为默认推荐。

验收需要在真实 DSH 宿主上执行，并区分实际执行与夹具：

- 选中 gateway 路由的新会话中，助手自己做出的决定能在另一个新会话中被召回，且召回来自 gateway 注入而非模型猜测。
- 同一安装下，选中其他路由的会话保持现有行为，gateway 不收到请求。
- 重复启动 DSH、同时运行多个 DSH 进程，服务的主进程不变。
- 用户手动停止服务后，启动 DSH 不会恢复服务。
- 执行移除命令后，用户的 profile 中没有残留的路由和凭据。
- Scope 解析失败或 Core 不可达时，gateway 路由上的对话继续，gateway 的默认 Scope 中没有新增 Source，面板显示本回合未使用记忆。
- 第 7 项交付后，gateway 路由上的回复逐步显示，首个输出的延迟与直连同一模型时相当。
- 以 DeepSeek 官方端点为上游，经 Responses 路由完成带工具调用的多步回合，回合被采集并能在新会话中召回。

## 10. 已有的验证证据

以下结果来自一台 Linux x86_64 主机上的实际执行：DSH `0.2.2-rc.5`（headless 与 web profile）、PowerContext master `9e40f8996`、模型 `gpt-4.1-mini`（api.openai.com）。

| 验证项 | 结果 |
| --- | --- |
| 插件路径下新会话召回助手的决定 | 未召回；Source 只有用户提示词 |
| 经 gateway 的新会话召回助手的决定 | 召回正确；Source 为完整回合 |
| 首个请求输入 token | 无插件 4,389；插件路径 34,432；gateway 路由 6,000–7,400 |
| 通过设置服务登记路由 | 写入 profile 层，并与已有 provider 合并 |
| 同一安装下按所选模型切换 | gateway 路由上插件不发召回与采集请求；其他路由上保持现有行为 |
| 运行环境归档在 Linux 上的生产与冒烟 | 通过；Core 可在无系统 Python 的环境中启动 |
| `powercontext service` 在 Linux 上的注册 | 重复 `start`/`install` 主进程不变；崩溃后自动恢复；手动停止被保留 |
| 一个 gateway 实例转发多个模型（保护模式 `disabled`） | `gpt-4.1-mini` 与 `gpt-4o-mini` 均转发成功 |
| gateway 路由上插件发送 Scope 请求头 | Source 落在插件解析出的 Scope，gateway 的默认 Scope 中没有新增 |
| gateway 路由上 Scope 解析失败 | 回合正常完成；gateway 把请求记录为 internal；任何 Scope 中都没有新增 Source |
| 经 gateway 的流式请求首个增量到达的时间（保护模式 `disabled`） | Chat Completions 与 Responses 路由各两次，首个增量都在整轮结束时到达（整轮 11–17 秒） |
| Chat Completions 路由实时转发（[#3035](https://github.com/oceanbase/powercontext/pull/3035) 的构建，保护模式 `disabled`） | 首个正文字节在 0.41–1.62 秒到达（整轮 9.4–11.5 秒）；读到结束和在 `[DONE]` 处断开各 3 次，全部完成采集；回复中途断开 2 次，调用取消，没有新增 Source；`shadow` 模式 2 次，仍在整轮结束时一次到达 |

未验证：Windows（含 WSL2）与 macOS；DSH Desktop；会话中途切换模型；真实的 npm 可选依赖安装；服务定义覆盖 gateway；DeepSeek 的模型经 gateway（其 Responses API 为无状态接口，支持流式和函数工具）；OpenAI 以外的供应商；同一宿主中其他插件（例如 dsh-pet）经 gateway 路由发起的模型请求。

# Drawbacks

- **需要上游模型的 API 密钥。** DSH 默认使用 DeepSeek 账号登录的官方模型。账号登录与 API 密钥使用同一个推理服务，区别只在凭据：前者发送登录 token，后者发送密钥。gateway 不读取 DSH 的登录 token，因此这类用户需要先在 DeepSeek 平台创建 API 密钥并填入面板。
- **gateway 路由上没有实时的流式输出。** gateway 在释放检查通过后才向客户端返回内容：它先完整接收上游的回复，再一次性重放为流式事件。用户在整轮回复生成完之前看不到任何输出，对推理模型和较长的代码回复尤其明显，回复超过响应缓冲上限（1 MiB）时请求失败。这在 Chat Completions 和 Responses 两条路由上都是如此。`disabled` 保护模式下，Core 的释放检查不检查回复内容，这段等待没有对应的保护作用；第 7 项交付用于消除它。
- **服务停止时 gateway 路由不可用。** 插件路径在 Core 不可达时只是失去记忆；gateway 路由的模型请求本身要经过本机服务，服务停止后必须启动服务或切换模型。
- **选中 gateway 路由时模型不能主动调用记忆工具。** 模型发起的搜索、显式记忆、交接和候选审查在该路由上不可用，用户通过 `/pc` 命令完成这些操作。
- **Windows 上需要 WSL2。** gateway 依赖 Unix socket 和 Unix 信号，没有原生 Windows 可执行文件；按现有文档，gateway 和 Core 需要一起运行在 WSL2 中。首期不在 Windows 上自动安装和启动服务，文档提供 WSL2 中的手动步骤。
- **Skill 与卸载的清理不完整。** Skill 在 gateway 路由上仍然可见；只通过 DSH 界面卸载插件会留下模型路由。两者都受限于 DSH 目前提供的接口。
- **`dsh web` 上需要额外一步。** 未确认本机所有者时，面板不执行写操作，用户需要在终端中完成准备和配置。
- **首次准备需要下载较大的运行环境。**
- **常驻服务。** 插件会在用户机器上注册一个登录时启动的用户服务，需要在面板中明确说明并取得确认。

# Rationale and alternatives

**为什么让模型请求经过 gateway，而不是在插件里补采集助手回复。** DSH 提供 `agent/assistant-stream` 事件，插件可以在本进程内读到助手输出。但这会在每个宿主的 hook 插件里各实现一遍回合采集，并且用不上 gateway 会话前缀上的抽取成本优化。该方案保留为账号登录用户的后备，见未来可能性。

**为什么用模型路由而不是全局开关。** 路由让“是否使用 gateway”成为用户在模型选择器里的一次选择，可逐会话切换，也不要求重启 DSH。

**为什么复用 `llm-pi-ai` 而不是自己注册适配器。** DSH 允许插件通过 `ctx.llm.registerAdapter` 注册适配器，但那要求插件自己实现协议转换、流式分片和回放状态。`llm-pi-ai` 已经支持手工声明的 OpenAI 兼容网关。

**为什么统一由 `powercontext service` 管理，而不是由插件拉起子进程。** 插件拉起的子进程在多个 DSH 进程并存时没有明确的拥有者；Core 随 DSH 退出会让后台抽取没有机会完成；其他 Agent 的集成在 DSH 关闭时会失去 Core。常驻服务加“只确保运行”避免了这三个问题，并复用已有的崩溃恢复和显式停止语义。

**为什么不使用独立的 Ops 工具包。** Ops 的价值在于 Server 解释器损坏时仍能修复，代价是再分发一份约 205 MB 的运行环境。本提案中插件承担下载、校验和解包，其余生命周期交给运行环境内的 `powercontext service`。

# Prior art

- Codex 与 OpenCode 的 gateway 接入：通过宿主配置把模型端点指向 gateway，gateway 路径不安装插件。
- Desktop 的受管本地 Server：固定资源、摘要校验和用户服务注册。
- DSH 自身的原生模块以 `node-addon-system-<platform>-<arch>` 形式按平台分发。

# Unresolved questions

- 会话中途切换模型后的第一步是否需要额外处理工具可见性，以及历史中带插件快照的会话切换到 gateway 路由时的提示方式。
- 是否为 DeepSeek 账号登录单独提供支持（gateway 增加 Messages 入口或专用通道），使这类用户不必创建 API 密钥。这项工作独立于本提案。
- Windows 上由插件在 WSL2 中自动安装和启动服务的做法，以及 WSL2 与 Windows 上的 DSH 之间的回环访问是否可靠。
- Responses 路由的实时转发：gateway 目前对上游发送非流式请求。要实时转发，就要在渲染上游请求时（即 `before_send` 之前）决定请求流式，而许可在 `before_send` 的结果里才给出；gateway 在检查之前如何得知可以提前交付（例如 Core 能力发现中的一项提示）尚未确定。
- DSH 是否提供在会话内显示“本回合未使用记忆”的接口；没有时提示只出现在面板和状态栏。
- 是否需要同时配置多个供应商，以及由多个 gateway 实例还是由 gateway 的路由能力来支持。
- 运行环境归档去重后的体积，以及下载镜像由谁提供和维护。
- 小模型作为 Core 生成模型时的抽取质量：验证中同一回合陈述的三条事实只有两条被抽取为记忆。

# Future possibilities

- 为账号登录用户提供不经过 gateway 的完整回合采集：插件通过 `agent/assistant-stream` 读取助手输出并采集。
- 在 gateway 路由上恢复一小组只读工具（例如搜索记忆），与 gateway 使用同一个 Scope。
- 把同样的“模型路由 + 统一服务”模式推广到其他支持插件登记模型提供方的宿主。
