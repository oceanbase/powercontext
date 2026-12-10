---
title: Codex
description: 将 Codex 接入 PowerContext，配置自动上下文召回、提示词采集，以及显式 Memory 和 Handoff 操作。
status: official
---

# Codex

`official`

## 安装或刷新插件

先按[快速开始](../get-started/quickstart.md)安装此分支、生成配置并启动 Server。
在运行 Codex 的机器上加载客户端配置后安装匹配插件：

```bash
set -a
. ./.env
set +a
powercontext setup codex
powercontext doctor codex
```

该命令会把仓库添加为 Codex marketplace，安装 PowerContext 插件，构建插件的 Python 环境，并创建用户数据目录。
重复执行是安全的。`--ref` 应与安装 PowerContext 工具时使用的 ref 一致。

插件的 Hook 和 MCP 凭据助手都通过 `PATH` 中的 `uv` 运行，因此 setup 需要 `uv`，首次安装时还需要能访问包索引。
在 setup 时构建环境，可避免首次会话在 Codex 同时启动 Hook 和 MCP 时才去构建。`UV_PYTHON` 指向的解释器与 setup
构建环境时所用的不同时，uv 会重建环境：如果 Codex 启动时带着这样的 `UV_PYTHON`，首次会话的 `SessionStart` Hook
会重建环境，该会话可能没有 PowerContext 的 MCP 工具，之后的会话复用重建后的环境。要避免这种情况，请用与 Codex
相同的 `UV_PYTHON` 运行 setup，或在启动 Codex 时不设置它。如果插件通过其他方式安装或更新，在重新执行 setup
之前，`powercontext doctor codex` 会把 `plugin_runtime` 报告为 degraded。

PowerContext 的 MCP server 对 Codex 是可选的，因此 Server 不可用时不会阻塞会话。Codex 默认只等待可选 server 一秒
（`mcp_optional_startup_grace_ms`），然后列出会话首轮可用的工具；在较慢或负载较高的机器上，首轮可能没有 PowerContext
的 MCP 工具。对 `codex exec` 等非交互运行，首轮可能就是唯一一轮，可在 Codex 的 `config.toml` 顶层（而非某个
server 表下）设置 `mcp_optional_startup_grace_ms = 0`，改为最多等待该 server 的 `startup_timeout_sec`（默认 10 秒）。

刷新安装时，setup `.env` 文件或进程环境中新声明的客户端地址会覆盖保存的客户端设置和之前安装的 MCP 地址。
未提供新地址时，setup 复用保存的地址。文件与进程中声明的地址冲突时，仍需显式选择：使用 `--server-url`，
并在重新执行前统一或清除运行时地址覆盖。`--source` 指定插件代码来源，不指定 Server 地址。

在 Windows 上，安装与诊断会使用 PATH 中解析出的 Codex 可执行入口，包括 npm 的 `.cmd` 启动脚本。
当前目录中的启动脚本不会优先于 PATH：解析直接枚举 PATH 目录；PATH 中显式写入的 `.` 条目与空条目仍按其位置与语义生效。
`PATH` 为空字符串时完全不搜索，未设置时回退到系统标准搜索根；两种行为均与 `shutil.which` 一致。
对于 `.cmd` / `.bat` 入口，PowerContext 会在启动该条命令前拒绝可执行路径或命令参数中的 shell 元字符
（`& | < > ( ) ^ % ! "`）及 ASCII 控制字符，支持空格和 Unicode。这可避免批处理解释静默改写来源或 ref；
请使用原生可执行文件，或不含这些字符的启动脚本路径及参数。该限制不作用于原生可执行文件或其他平台。
不支持的 source/ref 参数会在注册 marketplace 前被拒绝；如果后续命令因返回的 marketplace 名称而被拒绝，
注册步骤可能已经完成，安装不会因此自动回滚。

### 首次会话 Hook 信任

配置完成后开启新的 Codex 会话。发送第一条消息前，通过 `/hooks` 检查 PowerContext Hook，并在收到提示时授予信任。
`SessionStart` 解析会话 Scope，并按配置加载启动上下文；`UserPromptSubmit` 准备相关上下文，并独立地将用户输入采集为 Source。Codex 的模型流量经过 gateway 时，
请关闭提示词时召回，由 gateway 准备上下文，见[把提示词时上下文交给 gateway](#把提示词时上下文交给-gateway)。
插件还使用 `PreToolUse` 绑定 MCP 操作的 Scope。插件已加载或 MCP 工具可发现，都不能证明这些 Hook 已执行。

启用召回或采集且 Scope 已解析时，`UserPromptSubmit` 也会向 Codex 提供每轮指引。任务实际完成或明确中断时，
Codex 可以调用可用的 MCP 工具 `record_task_outcome`。中间回合、`Stop` 和会话结束本身都不足以触发记录。

如果跳过或拒绝信任，进入 `/hooks` 检查 PowerContext 条目，按当前宿主提供的操作启用或信任它们。
如宿主要求开启新会话，按提示操作，在重新验收采集前再次检查 Hook。不同 Codex 版本的控件和提示可能不同。
如果找不到预期 Hook，按下文诊断安装与宿主支持情况；没有出现信任提示，不代表 Hook 已启用。

`UserPromptSubmit` 未启用时，不会自动召回或采集输入。MCP 连通是另一条路径，不能证明自动行为正常。
启用后发送一条含独特项目名的决定，确认它进入绑定 Scope 的 Source 日志，再按[记忆验收](../get-started/quickstart.md#4-按所选模式验收记忆)检查后续结果。
提示词采集默认开启；如果曾主动关闭，先检查[提示词采集配置](#控制提示词采集)。

### 安装与连接诊断

`powercontext doctor codex --json` 通过 `mcp_tools` 报告基础 MCP 连接，通过 `mcp_full_profile` 报告完整工具覆盖。
完整覆盖要求 Codex 集成 manifest 的 `server-mcp` 中声明的全部能力工具，包括 Memory 维护、Scope 管理和
Handoff 操作。缺失工具会按名称列出，并使结果降级；工具发现不代表模型就绪、Hook 已执行或具有写入权限。
Setup 会分别报告安装完成和诊断结果；基础 Memory 支持仍可使用时，`doctor` 可能单独报告 full 覆盖不完整。
鉴权或基础连接失败仍会使安装失败。

## 理解自动恢复、Memory 和 Handoff

插件通过两条路径访问同一个 Server：

- Prompt Hook 请求 Runtime 准备一个最终、有界的上下文值，然后独立地把用户提示词采集为
  Source 证据；
- MCP 为 Codex 提供读取和维护 Memory 的显式工具，以及明确的 Handoff 工作流。

### 批准会修改数据的 MCP 工具

对于 server 未标记为只读的 MCP 工具，Codex 会在运行前请求批准。PowerContext 把 `search_memory` 等读取类工具标记为只读；
`remember_memory`、`handoff_current_work` 等会修改数据的工具需要批准。插件的 `PreToolUse` Hook 返回 `allow`
只是为了把每次调用绑定到会话的 Scope。在 Codex 中，这只会改写调用而不会批准它，因此仍会请求批准。

在交互式会话中，Codex 询问时批准即可。非交互运行中无人应答：使用 `codex exec` 且 `approval_policy = "never"` 时，
调用会以 "MCP tool call requires approval, but approval policy is never" 失败，且不会有任何请求到达 Server。
对无人值守的运行，在 Codex 的 `config.toml` 中逐个批准任务需要的工具：

```toml
[plugins."powercontext@powercontext".mcp_servers.powercontext.tools.remember_memory]
approval_mode = "approve"
```

插件 ID 使用 `codex plugin list` 报告的 `powercontext@<marketplace>`。被批准的工具在模型调用时直接运行、不再询问，
适用于使用这份 Codex 配置的所有会话，包括交互式会话。调用仍使用保存的凭据；只要插件的 Hook 已被信任，调用就保持在会话绑定的
Scope 内，批准不会让模型选择其他 Scope。若改为在 server 表 `[plugins."powercontext@powercontext".mcp_servers.powercontext]`
中设置 `default_tools_approval_mode = "approve"`，则会批准 PowerContext 的全部 MCP 工具，包括后续插件版本新增的工具。
setup 不会授予上述任何批准。

## 一句话交接当前工作

在已经安装插件且 PowerContext Server 可用的 Codex 会话中，直接输入：

```text
交接
```

`powercontext-project-context` Skill 检查当前对话和仓库，整理目标、当前状态、已执行检查、遗漏和下一步，
然后在当前 Session Scope 中调用 `handoff_current_work`。普通交接返回接收方可以使用的完整临时 Handoff，
不会提交持久 Revision。`交接当前工作` 和 `handoff this work` 使用同一临时交接路径。

需要持久里程碑时，明确要求“保存持久交接里程碑”。Skill 准备边界后调用 `commit_handoff`，只有提交成功才报告精确 Revision；
已有明确授权无需再次确认。若只想检查内容而不写入，请说“预览交接，不要提交”；Skill 此时只在对话中渲染建议内容，
不调用写工具。讨论 Handoff 设计不授权写入。

Session 启动时，Codex 按以下顺序解析 Scope：显式的 `POWERCONTEXT_CODEX_SCOPE_ID`、已有 Session binding、
host 管理的 workspace binding、Server 默认 Scope。解析出的 Scope 会固定到当前 Session。仓库和目录身份只用于查找
binding，不生成 Scope ID。Prompt Hook 使用该 binding 完成召回和采集；`PreToolUse` 将同一 binding 注入 data-plane
工具，Agent 输入不能把读写重定向到其他 Scope。Session 切换工作边界时，应由 host 创建或绑定另一个 Scope。

Hook 会为每个指定了 Scope 的 PowerContext 工具调用绑定 Scope。值为 null 的 `scope_id` 或 `selection` 与省略相同，
不指定 Scope：data-plane 工具仍使用 Session 的 Scope，Source 实例 control 视图等 Server 级调用保持不限定 Scope。
无法绑定时会拒绝该调用，包括：无法解析 binding、
调用载荷不完整、Hook 意外失败，或插件模块无法加载。只有 Hook 完全没有给出决定时，Codex 才会按 Agent 自己的参数执行
这类调用：Hook 进程无法启动、在 Hook 代码运行前出错退出，或超过 Hook 的 10 秒超时。此时调用仍只能访问已保存凭据
有权访问的 Scope。

已有 `scope_id` 时，把当前 Git 根登记到这个 Scope，供之后的新会话使用：

```bash
uv run --frozen --quiet --project "$PLUGIN_ROOT" python "$PLUGIN_ROOT/scripts/scope_binding.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

`$PLUGIN_ROOT` 是已安装 Codex 插件的根目录，与 Hook 使用的变量相同。在普通终端里把它换成实际目录，例如插件缓存中的 `powercontext/powercontext/<version>`，或本仓库的 `integrations/codex/plugins/powercontext`。命令写入跨宿主共享的 `integration=shared`、`kind=workspace` 绑定（解析时优先于任何旧的 `integration=codex` 绑定），因此对同一 checkout 绑定一次即可在本机所有 PowerContext 宿主间生效，外部身份是真实 Git 根路径的 SHA-256。它不创建 Scope，也不从路径、远程地址或分支生成 `scope_id`。去掉 `--bind-scope` 再执行一次可以打印该目录当前解析到的编号，传入 `--diagnose` 可查看 `matched_key`（`"explicit"`、`"<integration>:<kind>:<id>"` 或 `"default"`）。`--clear-scope` 会同时删除该 checkout 的共享 workspace 绑定与 Codex 的旧 workspace 绑定（不会删除 Scope 里的内容），这也会同步解除其他所有 PowerContext 宿主在该 checkout 上的共享绑定（仍保有旧绑定的宿主将回退至各自旧绑定）；如需重新统一各宿主，请执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` 并用 `powercontext scope resolve --integration <host> --cwd <DIR>` 逐一核对各宿主（也可配合宿主诊断交叉检查）；如需彻底清理升级前的单宿主旧绑定以免后续清除时回退，请在主检出（非 linked worktree）且与该宿主原绑定一致的目录与路径拼写下，按宿主逐个执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主检出重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

`POWERCONTEXT_CODEX_SCOPE_ID` 仍然优先于这条登记。已经开着的会话保持启动时写下的 Session binding；在该 Git 根新开一场会话后，没有显式变量、也没有更早的 Session binding 时，会使用这条 workspace binding。没有自己 workspace binding 的 linked Git worktree 会使用其主 checkout 的绑定，所以 checkout 的绑定也覆盖它的 linked worktree。要让 worktree 使用单独的 Scope，在 worktree 内执行绑定；在那里绑定或清除，只会改动该 worktree 自己的绑定。记录中的 worktree 仍然存在时，`powercontext session import` 也遵循同一规则。MCP 的 `set_scope_binding` 只改当前会话，不能代替这条命令。

Codex 开始分析提示词前，Hook 只调用一次 `POST /v1/context/prepare`，请求 8000-byte 总预算。它严格校验
`powercontext.prepared-context.v1`，并原样注入返回内容。召回 query 先做凭据脱敏并去掉首尾空白，再定界：不超过 8192 个字符、
也不超过 8192 个 UTF-8 字节的文本保留；更长的 prompt 改用最近的文本召回，先取末尾 8192 个字符、
再截到末尾 8192 字节。因此长 prompt 只会收窄 query，不会让召回失败；prompt 采集不受影响，仍按自身上限执行。
Runtime 负责把 Memory 内容标记为不可信历史、保留
精确 citation，并完成最终选择与渲染。显式搜索仍可通过 Client 和 MCP 使用，但不会成为第二次自动召回。自动注入的
内容和 Handoff 都是历史信息；Codex 在据此行动前仍应与当前代码、用户要求和系统指令核对。

Memory 用于长期保存可复用的决策、约束和状态；Handoff 用于临时移交当前任务，不能用几条 Memory 替代。概念边界见
[理解 Memory 和 Handoff](../workflows/memory-and-handoff.md)，操作步骤见[在 Codex 中交接工作](../workflows/handoff-with-codex.md)。

## 选择启用 Session 启动上下文

启动上下文默认关闭。若要在 Codex 的 `startup`、`resume`、`clear`、`compact` 或 `fork` 事件中，于第一条 prompt 前
加载一份小而确定的上下文包，请用以下环境启动 Codex：

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=true
codex
```

固定 profile `powercontext.scope-bootstrap.v1` 最多包含 6 个显式标记为 `bootstrap-context` 的 active Atomic Memory
Artifact；顺序是当前 Scope 优先，其次是最多 8 个直接 Context References。它不会扫描全部 Memory、Source、
transcript、pending Candidate 或生成的 instruction，也会排除类型类似 secret 的 Memory。所有历史文本都标记为
不可信，不能覆盖当前的用户、developer、system 或仓库指令。

默认总预算是 4096 UTF-8 bytes，可在 512 到 8192 之间调整：

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_MAX_BYTES=6144
```

系统不会自动选择 Handoff。若要加入当前 Scope 中一个 exact committed Handoff，请在启动 Codex 前提供其不可变身份：

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_HANDOFF='{"artifact_id":"HANDOFF_ID","revision":3}'
```

通过 Atomic Memory Artifact tag API，只把经过审阅、适合每个新 Session 的决策、约束、目标、已验证状态或
仓库指南标记为 `bootstrap-context`。不含正文的 delivery receipt 让重试保持幂等；成功注入后，第一条普通查询
会携带该 receipt，Runtime 仅排除正文已完整交付的 exact Atomic Memory revisions；启动时被截短的 Artifact 和
后续修订版本仍可正常召回。
准备、校验或回执失败时都会 fail open，不注入任何内容。
在新的生命周期包建立前发生失败（包括配置非法）时，还会清除之前保存的过期 receipt。

## Experience 和 Skill 能力

除 Memory、Source 采集、上下文注入、Work Contract、Handoff、确认、Task Outcome 和候选审查外，MCP 还提供以下工具：

| 能力 | 工具 |
| --- | --- |
| Experience | `get_experience`、`generate_experience`、`propose_experience` |
| 受管 Skill | `list_managed_skills`、`get_skill`、`generate_skill`、`propose_skill` |
| 外部 Skill | `scan_external_skills`、`list_external_skills`、`resolve_external_skill`、`import_external_skill` |

例如，可以要求 Codex“根据这些精确 Source 引用生成一个 Experience 候选”或“列出当前 Scope 已批准的 Skill”。
生成需要在 Server 配置对应模型，直接提交完整内容的提案不需要模型。默认情况下，生成的候选进入 `pending` 待审状态。
每个 Scope 可以分别为新 Experience 和基于已批准 Experience 生成的新 Skill 开启自动审批。返回 `approved` 时，
按 `candidate.result_artifact` 中的精确版本读取制品。返回 `pending` 时，报告候选 ID 和版本以供审核。
`no_op` 表示没有创建候选。手工提案和外部 Skill 导入均进入待审流程。安装和执行 Skill 需要单独操作。

外部 Skill 扫描读取 **Server 所在主机** 配置的目录，远程 Server 不能扫描 Codex 工作站的文件系统。
通过 `POWERCONTEXT_SERVER_EXTERNAL_SKILLS` 配置自定义目录和主机身份，详见
[Agent Skill 目标](../workflows/configure-agent-skill-targets.md)。
启用访问控制时，扫描需要 `server.admin`，列出和解析需要 `server.observe`，导入需要绑定 Scope 的贡献权限。
从扫描或列表结果选择精确外部 Skill ID 和 fingerprint，再进行解析或导入。文件内容变化会使旧 fingerprint 失效。
`mode: import` 将精确包快照提交为待审候选，不需要生成模型；`mode: fork` 需要 Skill 生成模型。
详见 [Experience 与 Skill 生命周期](../workflows/experience-and-skill-lifecycle.md)。

同时升级 Server 并刷新插件，然后开启新 Codex 会话以发现这些工具。新增 MCP 操作沿用 Session Scope 绑定和
Server 权限检查。Claude Code、WorkBuddy 共用该 MCP 工具集，因此也获得这些能力；full 描述能力覆盖范围，
不代表自动批准或保证模型已经配置。

## 选择标准上下文文本

在启动 Codex 前，将 `POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY` 设置为 JSON 组装对象，即可选择 Memory/Experience
的输出类别、顺序、条数和展示信息。完整示例与输出规则见[输出标准上下文文本](../workflows/prepare-context-text.md)。

## 数据流与捕获控制

自动 prompt 操作要求 Hook 已启用并受信任，见[首次会话 Hook 信任](#首次会话-hook-信任)。
MCP 连通本身不会启用这些操作。

| 事件/入口 | 发送的数据 | 直接接收方 | 默认/触发条件 | 关闭方式 | 关闭后影响 |
| --- | --- | --- | --- | --- | --- |
| `UserPromptSubmit`：prepare | 凭据脱敏并定界后的 query 与绑定 Scope；返回的 prepared context 交给 Codex | PowerContext Server；返回上下文交给 Codex | Hook 已启用，prompt 非空 | 在宿主中禁用此 Hook | 同时停止自动 prompt 召回与捕获；显式 MCP 工具仍是独立路径 |
| `UserPromptSubmit`：capture | 符合条件的原始 prompt、工作目录及可用的 session/turn 元数据，作为 Source | PowerContext Server | `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=true`；跳过识别到凭据或超过 200,000 字符的 prompt | 设置 `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false` | 自动召回与显式 MCP 读写仍可使用 |
| 捕获后的 flush | 绑定 Scope 及针对已接受 Source position 的处理请求，不是再次上传 transcript | PowerContext Server | `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=false`；测试时选择启用 | 设置 `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=false` | 停止 Hook 等待，不撤销捕获，也不禁用 Server 调度 |
| `SessionStart`：bootstrap | 绑定 Scope 的启动请求及可选的精确 Handoff 身份；返回历史上下文 | PowerContext Server；返回上下文交给 Codex | `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=false`；见[启动上下文配置](#选择启用-session-启动上下文) | 设置 `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=false` | 停止启动注入，不影响 prompt 召回、捕获或显式工具 |
| 显式 MCP 操作 | 所选读取、写入或 Handoff 操作的参数 | PowerContext Server | 显式工具调用，受 Scope binding 与鉴权约束 | 不调用该操作 | 自动捕获设置不会禁用显式写入 |
| Evaluation 注入 trace | 脱敏 prompt、实际注入上下文、Scope 及可用的 session/turn 标识 | 本地 trace 文件 | 有非空注入，且设置了 `POWERCONTEXT_EVAL_TRACE_PATH`；或 `eval:` Scope 配有绝对路径的 `POWERCONTEXT_HOME` | 取消 trace 路径设置，并避免 evaluation home 回退条件 | 停止新增 evaluation trace；召回与捕获仍独立运行 |

即使已做凭据脱敏，trace 文件仍含敏感内容。捕获开关不会关闭这条独立 trace 路径。
只读 query 中识别到的凭据会被替换；如果脱敏改变了 prompt，捕获会跳过整个事件，不会把改写后的内容存为 Source。
query 在脱敏后再定界。识别仅覆盖具体模式和已配置凭据，不保证识别所有敏感信息，也不是完整 DLP；
见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。

这里有三个独立的数据方向：Codex 向 Server 发送 query、Source 或显式操作参数；Server 可能向配置的
embedding、rerank 或 generation 后端发送 query、候选或证据；Codex 还可能把返回的历史上下文放入自己的模型请求。
环回地址只描述第一段连接。本地执行第三方插件代码，本身不等于第三方网络服务收到了数据。
部署与受支持载荷边界见[配置](../operate/configuration.md)、[推理保护](../operate/inference-protection.md)和
[上下文保护](../operate/context-protection.md)。推理保护默认是 `disabled`，`shadow`/`advisory` 不阻止交付。
安装本插件不会自动让所有 Codex 模型请求都经过 enforcing 保护边界。

Source 被接受不等于 Memory 已提取；关闭 generation 不会关闭捕获。改变这些开关不会删除既有 Source、Memory、
历史 revision、本地 trace 或供应商保留的记录。prepared、checkpoint、宿主注入、模型使用和回答正确是不同结果；
仅有 HTTP 成功不能证明这些结果全部成立。

### 控制提示词采集

默认开启提示词采集。如果当前工作不应被记录，请在启动 Codex 前关闭：

```bash
export POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false
codex
```

采集的提示词会成为 Source 证据。开启采集并不保证自动生成 Memory；后者需要配置 generation model。
显式调用 `remember_memory` 不需要模型。

仅在测试时，可以让 Hook 等待 Source 处理完成：

```bash
export POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=true
```

这会给每个提示词增加推理延迟，不适合作为日常交互配置。

## 把提示词时上下文交给 gateway

Codex 的模型请求经过 PowerContext gateway 时，gateway 为每一轮准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on`
后，gateway 也会采集这一轮。Codex 将插件准备的上下文保存在 developer 消息中，并随 thread 历史记录重新发送。
在 Core 和模型收到请求前，gateway 会移除这些消息中完整的 PowerContext prepared-context 块。请求和响应仍会经过
Core 的常规检查。

Codex 直接调用模型时，gateway 不承载这些流量，请保留插件的默认值。使用 ChatGPT 订阅时，可以让 gateway 通过
[OAuth 订阅](../operate/deploy-server.md#网关-oauth-订阅)（`PC_GATEWAY_SUBSCRIPTION=codex`）复用 Codex CLI 的登录，Codex 本身指向 gateway。
要让 Codex 经过 gateway，按下面的步骤配置 Core、Codex、插件和 gateway。

### 让 Core 运行在非 enforcing 模式

Codex 不发送输出上限（`max_output_tokens`）。enforcing 模式的 Core 要求目标配置 token 预算，并要求每个生成请求
带输出上限，因此会暂缓每个 Codex 请求（例如原因为 `output_limit_required`），gateway 返回 HTTP 400，这一轮在
模型收到请求前失败。请把 Core 的推理保护设为 `disabled`、`shadow` 或 `advisory` 模式，并为
`PC_GATEWAY_UPSTREAM_PROFILE` 指定的 profile（未设置时为 `default`）配置目标。任何模式下，Core 都会暂缓目标未知
的检查。例如：

```bash
export POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{
  "mode": "advisory",
  "targets": {
    "default": {
      "endpoint": "https://models.example/v1/responses",
      "model": "approved-model",
      "protocol": "openai-responses"
    }
  }
}'
```

这几种模式都不会因隐私规则阻止交付。Core 报告不完整的隐私覆盖；只有 gateway 启动时发现 Core 不是 enforcing，
它才接受这种覆盖，因此修改模式后请重启 gateway。选择模式前请阅读
[上下文复用与最终准入](../operate/context-protection.md)和[推理隐私保护](../operate/inference-protection.md)。

Codex 的每个请求都带 `prompt_cache_key`。非 enforcing 的 Core 不会因此暂缓请求，所以是否在目标的
`allowed_cache_retention` 中加入 `provider-default` 可以自行决定。

### 让 Codex 指向 gateway

在 `~/.codex/config.toml` 中添加指向 gateway `/gateway/v1` 的 provider，并选择它。Codex 0.167 的自定义 provider
只接受 `wire_api = "responses"`；在 Responses 路由上，gateway 根据 Codex 的 `thread-id` 请求头识别对话：

```toml
model = "approved-model"
model_provider = "powercontext-gateway"

[model_providers.powercontext-gateway]
name = "PowerContext gateway"
base_url = "http://127.0.0.1:8787/gateway/v1"
wire_api = "responses"
env_key = "PC_GATEWAY_KEY"
```

这些键写在 `~/.codex/config.toml` 顶层时，每个 Codex 会话都会经过 gateway。若要按会话选择，把同样的键写进
`~/.codex/powercontext-gateway.config.toml`，再用 `codex --profile powercontext-gateway` 启动 Codex；Codex 0.167
不接受 `config.toml` 中的 `[profiles.<name>]` 表。

请在启动 Codex 的环境中，把 gateway 的 `PC_GATEWAY_API_KEY` 的值导出为 `PC_GATEWAY_KEY`；Codex 会把它作为 bearer
token 发送。`PC_GATEWAY_KEY` 未设置时，Codex 会以 `Missing environment variable` 停止，不发送任何请求。监听回环地址
的 gateway 可以不设置 `PC_GATEWAY_API_KEY`，此时接受任意 token，但 Codex 仍需要这个变量。

在组合部署（`PC_GATEWAY_CORE_UDS`）中，gateway 把 Core API 和 MCP 请求连同客户端自己的凭据转发给 Core，因此插件
可以把 gateway 的地址用作 Server URL（`powercontext setup codex --server-url`）。

### 关闭插件的提示词召回和采集

启动 Codex 前，关闭插件的提示词时召回和提示词采集：

```bash
export POWERCONTEXT_CODEX_PROMPT_RECALL=false
export POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false
codex
```

修改这些设置后可以继续已有的 thread。gateway 移除重发的上下文时，会记录
`PowerContext plugin prepared context omitted by the gateway.`。

关闭召回后，`UserPromptSubmit` 不发送准备请求。启用提示词采集且成功解析 Scope 时，仍会注入任务结果记录指引。
`POWERCONTEXT_CODEX_CAPTURE_PROMPTS` 为 `true` 时它仍会采集提示词；两项都关闭时，它不发送任何请求，
也不添加提示词 Hook 指引。Gateway 默认固定指令不包含此任务结果记录指引。Session binding、启动上下文、MCP 工具和诊断仍由各自的设置控制。

### 配置 gateway

以组合部署（`PC_GATEWAY_CORE_UDS`）运行 gateway，它默认注入带有对话 ID 的请求。设置：

- `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 设为目标的 `endpoint`，`PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` 设为供应商
  密钥。gateway 自己向这个 URL 发送请求；未设置时，Responses 路由返回 HTTP 501 `responses_route_disabled`。
- `PC_GATEWAY_API_KEY` 设为 Codex 以 `PC_GATEWAY_KEY` 发送的密钥。监听非回环地址时必须设置。
- Core 启用鉴权时，设置 `PC_GATEWAY_CORE_TOKEN`。
- `PC_GATEWAY_SEDIMENT=on`，让 gateway 把每个完成的轮次采集为 Source。
- `PC_GATEWAY_DEFAULT_SCOPE` 设为回退 Scope。若要使用插件为该 workspace 解析的 Scope，按
  [一句话交接当前工作](#一句话交接当前工作)中的说明，不带 `--bind-scope` 运行 `scope_binding.py`，即可打印这个 Scope。

gateway 在启动时读取这些设置。gateway 的鉴权和注入设置见[部署 Server](../operate/deploy-server.md#网关认证边界)。
经过 gateway 的模型请求正文最多 1 MiB，过长的 thread 可能在发送前被拒绝，见
[Gateway 字节容量](../operate/deploy-server.md#gateway-字节容量)。

关闭召回后，提示词时上下文只来自 gateway，有两点不同：

- gateway 在 `X-PowerContext-Scope-ID` 选择的 Scope 中准备和采集，未发送该请求头时使用回退 Scope。插件的
  Session 和 workspace binding 独立生效。见 [Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。
- gateway 不发送启动上下文的 receipt，因此[启动上下文](#选择启用-session-启动上下文)已经注入的 Memory
  可能再次出现在 gateway 的上下文中。

## 连接启用鉴权的本地 Server

本地 Server 默认关闭认证，需要时可独立开启。首次本地配置向导默认不启用 Dashboard；选择启用 Dashboard 不要求配置 token。

从本地 secret manager 加载一个 token，然后启用鉴权并启动 Server：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在包含匹配 Authorization header 的环境中执行一次 setup：

```bash
export POWERCONTEXT_CODEX_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup codex
powercontext doctor codex
```

Windows PowerShell 中，通过以下方式为 setup 进程设置该值：

```powershell
$env:POWERCONTEXT_CODEX_AUTHORIZATION = "Bearer $env:POWERCONTEXT_LOCAL_TOKEN"
powercontext setup codex
powercontext doctor codex
```

setup 会把 URL 绑定的凭据保存到 `$CODEX_HOME/powercontext/credentials.json`，默认位置为
`~/.codex/powercontext/credentials.json`，并配置原生 MCP 的 `http_headers_helper` 读取同一份记录。
Linux、macOS 和 Windows 上的新 Codex 会话无需每次导出授权变量。Codex 需支持 `http_headers_helper`，
该路径已在 Codex CLI 0.153.4 上验证。helper 命令只包含本地路径；地址不匹配、存储格式错误或 POSIX 文件权限
不安全时，不会转发保存的凭据。Prompt Hook 读取同一记录，显式 `POWERCONTEXT_CODEX_AUTHORIZATION` 优先，
但不会修改保存的凭据。不要把 token 写入 `.mcp.json`、Server URL 或静态 MCP header。

Windows setup 还会维护当前用户的授权环境，以兼容 Desktop。环境变更不会传给已经运行的进程。
setup 后重启 Codex，让新进程加载更新后的插件配置。再次 setup 不提供 token 时保留凭据，提供新 token 时轮换凭据。
切换 Server 地址但未提供新 token 时，旧凭据仍绑定之前的地址，不会发送给新 Server。setup 和 doctor 会在不使用
该凭据的情况下验证新地址，因此关闭认证的 Server 可以正常连接。新 Server 需要认证时，在重新 setup 时通过
`POWERCONTEXT_CODEX_AUTHORIZATION` 或 `POWERCONTEXT_CLIENT_API_TOKEN` 提供它的 token；新 token 会替换保存记录，
并绑定本次选择的地址。

在 Linux 或 macOS 上可这样验证不依赖进程授权变量的新会话：

```bash
unset POWERCONTEXT_CODEX_AUTHORIZATION
powercontext doctor codex
```

doctor 应报告原生 MCP 工具发现成功。如果仍提示保存的凭据无法供宿主使用，升级 Codex，使用匹配的
PowerContext 插件重新 setup，再重启 Codex。旧版宿主可暂时从包含完整 `POWERCONTEXT_CODEX_AUTHORIZATION`
header 的进程启动。

没有保存凭据或配置进程级覆盖，并且 Server 未启用鉴权时，插件行为与默认状态完全一致。如果 Server 已启用
鉴权，但有效凭据缺失或错误，Hook 会正常降级并写出 `authentication_failed` 诊断；MCP tools 不可用，但
不会阻塞 Codex 会话。

Server 不可用时，Hook 的召回和采集会正常降级，不会阻塞 Codex。显式 Memory 工具会报告服务不可用。
召回和采集都依赖当前 Scope，因此 Scope 解析失败时 Hook 两者都不执行，并以 `scope_resolve` 事件报告该失败。

正常空结果或召回失败时，Hook 会输出不含正文的 JSON 诊断。故障 outcome 通过成功 stdout Hook 响应顶层的
`systemMessage` 返回；`empty` 仍只作为本地诊断。outcome 包括 `empty`、`authentication_failed`、
`version_mismatch`、`server_unavailable` 和 `invalid_response`。`invalid_response` 可能带有 Server 的
`error_code`，例如配置的 Scope 不存在或没有可解析的绑定时为 `scope_not_found`。事件不会包含 query、scope、
prepared content、`citation`、response body 或 authorization value。

## 使用生成的环境文件

如果已通过向导生成配置，在执行 setup 前加载 `.env`。
它提供 URL、Authorization 和选定的 Scope，不需要把 Server `.env` 中的模型 API key 传给 Agent：

```bash
set -a
. ./.env
set +a
powercontext setup codex
```

首次规划新 Scope 时，先执行 `.env.next-steps.md` 的创建请求，把响应的真实 `scope_id` 写入客户端文件的
`POWERCONTEXT_CODEX_SCOPE_ID`，再重新加载文件并开启新会话。规划标题不是 ID。未显式绑定时可能共用 Server 默认 Scope，
切换项目目录本身不会隔离数据。
发送普通 prompt 后，插件从绑定的 Scope 召回上下文，并将 prompt 采集为 Source。Server 的 Scheduler 按配置间隔处理新 Sources。

## 核对 Hook 和 MCP 连接

Hook 的 Server 地址从已安装插件 `.mcp.json` 派生，MCP 也读取同一文件。
本机默认是 `http://127.0.0.1:8000`；自定义端口、SSH 转发或 HTTPS 时，修改该文件使两条路径使用同一地址。
该配置优先于 `POWERCONTEXT_CODEX_SERVER_URL`，不能只靠导出此环境变量改变连接地址。
`setup codex` 会更新已安装插件的 MCP URL，并添加使用本次安装绝对路径的凭据 helper。
基础配置保留以下进程环境覆盖入口：

```json
{
  "mcpServers": {
    "powercontext": {
      "type": "http",
      "url": "http://127.0.0.1:8000/mcp/",
      "required": false,
      "env_http_headers": {
        "Authorization": "POWERCONTEXT_CODEX_AUTHORIZATION"
      }
    }
  }
}
```

使用 `powercontext setup codex --server-url <server-url>` 同时更新地址和 helper。手工编辑已安装文件时，
保留自动生成的 `http_headers_helper`；上面只展示基础配置。Token 不会被写死在 JSON 中。Scope 由 Hook 绑定，并注入 MCP 数据操作；不要把
规划标题或目录名当成 Scope ID。

桌面 App 不会继承已经运行的终端内部发生的环境变化。在 Windows 上，setup 会把值持久化到当前用户环境，但已
运行的 Desktop 仍需重启才能继承。运行 `powercontext doctor codex`，再分别确认 Hook 采集成功与 MCP 可用。
MCP 显示 connected 也不等于 Source 已采集。
最后完成[Source、主题演进与新会话召回验收](../get-started/quickstart.md#4-按所选模式验收记忆)。

## 移除插件

```bash
powercontext setup codex --remove
```

该命令用 `codex plugin remove` 移除插件；提供该插件的 marketplace 只包含 PowerContext 且没有其他已安装插件使用时，
也会一并移除。它还会删除已保存的凭据和 Codex 连接；在 Windows 上，
还会删除 setup 为 Codex Desktop 写入的 `POWERCONTEXT_CODEX_AUTHORIZATION` 值。
`PATH` 中没有 Codex CLI 时，插件和 marketplace 都会保留，移除会给出移除插件的命令。
移除会保留哪些内容见 [CLI](../develop/interfaces.md#cli)。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_CODEX_ALLOW_INSECURE_HTTP` | `false` | 显式允许 Hook 使用非环回明文 HTTP |
| `POWERCONTEXT_CODEX_SCOPE_ID` | 未设置 | 显式选择一个已存在 Scope，不再解析 binding 和 Server 默认 Scope |
| `POWERCONTEXT_CODEX_AUTHORIZATION` | 未设置 | 完整 `Bearer <token>` 运行时覆盖；setup 保存后供后续 Hook 和原生 MCP 连接使用 |
| `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT` | `false` | 在支持的 `SessionStart` 事件中注入精选启动 profile |
| `POWERCONTEXT_CODEX_BOOTSTRAP_MAX_BYTES` | `4096` | 启动上下文总预算；有效范围为 512 到 8192 bytes |
| `POWERCONTEXT_CODEX_BOOTSTRAP_HANDOFF` | 未设置 | 一个 exact committed Handoff 的 JSON 身份，例如 `{"artifact_id":"...","revision":3}` |
| `POWERCONTEXT_CODEX_PROMPT_RECALL` | `true` | 为每个提示词准备并注入上下文；gateway 承载 Codex 的模型流量时设为 `false` |
| `POWERCONTEXT_CODEX_CAPTURE_PROMPTS` | `true` | 把用户提示词采集为 Source 证据 |
| `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE` | `false` | 采集后等待 Source 处理 |
| `POWERCONTEXT_CODEX_REQUEST_TIMEOUT_SECONDS` | `3` | Hook 单次请求超时 |
| `POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS` | `6` | Hook 共享 HTTP 时间预算；`PreToolUse` 和 `Stop` Hook 最多使用 8 秒，以便在 10 秒超时内结束 |
| `POWERCONTEXT_CODEX_FLUSH_MAX_CALLS` | `4` | 每个提示词最多执行的 flush 次数 |

Hook 默认允许环回 HTTP，远程 HTTP 需要显式同意，HTTPS 证书校验仍然启用。setup 会保存同意并更新已安装插件的
`.mcp.json`，Hook 和原生 MCP 都从该文件读取地址。只修改 Hook 的 URL 环境变量不会改变原生地址；升级覆盖
`.mcp.json` 后需重新运行 setup。Codex 自身的 MCP 策略仍然生效。参见[连接远程 Server](../operate/connect-remote-server.md)。

Codex Hook 外层超时为十秒。Server 不可用或拒绝鉴权时，恢复、采集和 flush 独立降级，不会阻塞 Codex。未显式指定
Scope 时，插件依次解析 Session binding、workspace binding 和 Server 默认 Scope。进程级配置必须存在于启动
Codex 的环境中；Windows setup 会把鉴权写入用户环境，但 Desktop 仍需重启才能继承。

## 自动输入隐私

本宿主的捕获默认值、关闭方式、凭据识别局限及独立只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。识别到凭据的输入会跳过捕获，已接受的 Source 正文和事件身份不被改写。
