---
title: 本地 Server 运维工具
description: 使用独立 Ops 工具配置和管理已准备好的个人 Server 运行环境。
---

# 本地 Server 运维工具

Ops 为个人 Server 提供非交互式的配置与服务管理入口，复用 `powercontext service` 对应的当前用户服务控制器。调用时无需已建立的 Server HTTP 会话。

- **独立运行环境**：Ops 自带隔离的 Python 与依赖，即使受管 Server 解释器损坏或缺失，仍可正常启动并检查服务注册。
- **职责边界**：Ops 管理已准备就绪的 Server 环境，不运行 HTTP API，也不新增常驻进程。安装与修复流程见[受管本地 Server 安装](managed-local-server.md)。
- **版本匹配**：包含 `isolated_runtime=true` 的受管服务注册须使用随包 Ops 或匹配版本的服务工具管理，旧版 CLI 会拒绝接管。

## 离线发现 Agent（协议 v2）

运行 `python -m powercontext.ops --host-only` 可检查当前用户的 Codex 和 MiniMax Code 默认配置，无需 Server、目标文件、资源目录或状态目录。通过标准输入发送一行 UTF-8 JSON。

```json
{"protocol_version":2,"request_id":"discover-1","action":"agent_discover","hosts":["codex","minimax"],"refresh_host_versions":false}
```

示例包含两个可选字段。每个宿主最多出现一次。省略 `hosts` 时，macOS 和 Linux（arm64 或 x86_64）默认检查两个宿主，其他平台返回空列表。在其他平台显式指定宿主会返回 `unsupported_on_platform`。刷新时也只重新读取静态版本信息。发现操作不会启动 Agent 或连接 Server。

成功的 `result` 包含 `schema_version: 1`、`hosts` 和 `other_configurations`。请逐个查看宿主结果。

| 字段 | 含义 |
| --- | --- |
| `install_state` | `installed`、`config_only_cli_not_found`、`not_installed` 或 `unsupported_on_platform`。只搜索已知位置。 |
| `integration_status` | `not_installed`、`installed_not_configured`、`configured`、`disabled`、`needs_repair`、`unreadable_config` 或 `unsupported_on_platform`。配置状态无法证明实际使用成功。 |
| `credential_status` | `configured`、`not_configured`、`invalid`、`unsafe_permissions`、`url_mismatch` 或 `not_applicable`。对 Codex 插件，已启用的原生入口必须选用已保存的凭据，且符合辅助程序的 URL 绑定规则，包括主机名的原始拼写和显式端口。对 MiniMax 和仅配置 MCP 的入口，此字段描述认证头状态，与启用状态分开。 |
| `plugin_enabled` | 布尔值，缺失或未知时为 `null`。MiniMax 插件停用时，独立的私有 MCP 连接仍可生效。 |
| `capture_prompts` | 不支持或已停用采集时为 `false`。对已启用的 Codex 钩子，返回 Ops 可见的显式设置，未知时为 `null`。Desktop 会清理辅助进程的环境。该字段无法证明某次提示词已被采集。 |
| `supported_actions` | 空列表，或对符合条件的目标返回 `["verify"]`。执行前需复核不透明的 `instance_ref`。发现操作不授予修改配置的权限。 |

未知版本保留为 `null`。一个宿主的文件损坏不影响另一个宿主的检查。MiniMax 的 WAL 非空、状态数据库为零字节或大于 2 MiB 时，插件启用状态保持未知。若数据库已关闭、非空、不超过 2 MiB 且没有待合并的 WAL 数据，Ops 会在 SQLite 支持反序列化时仅查询私有内存副本。启用状态未知时，已启用的私有 MCP 入口仍可提供连接。否则，辅助程序会返回 `needs_repair` 和 `plugin_state_unknown`。

回退到 macOS 应用包时，Ops 从具有可用内嵌 Codex CLI 的应用包中选择数字版本最新的一个。没有可用 CLI 的应用包不会遮蔽其他安装。对于 npm 安装的 Codex 和 MiniMax 启动器，Ops 会从已知安装前缀查找 Node，不使用 shell 的 PATH。找不到 Node 时仍显示安装状态，但不提供验证操作。

### 验证单个 Agent

仅当用户明确发起健康检查时，才在仅宿主模式下使用 `agent_verify`。传入所选的 `host_id`、发现时返回的
`instance_ref`、以准确服务基址的 UTF-8 字节计算的 SHA-256 摘要 `endpoint_digest`，以及将
`probe_native_mcp` 和 `probe_server` 均设为 `true` 的 `options`。使用 `protocol_version: 2` 和新的
`request_id`。验证会重新核对目标、运行隔离的原生探针并检查 Server 存活状态。遇到 `instance_changed`
时先刷新发现结果再重试。即使调用成功，仍需读取 `verification_status`（`verified` 或 `failed`）及各项 `checks`。

`authorization` 检查报告本地配置状态（`credential_configured` 或 `no_credential`）或本地校验错误。收到 `server_live` 后，Ops 重新核对实例，向同一服务发送一次 MCP `initialize` 请求，保留路径前缀并使用宿主选定的凭据。请求不使用代理，不跟随重定向，也不调用工具。存活检查失败时，省略 `mcp_access` 检查。

| `mcp_access` 代码 | 含义 |
| --- | --- |
| `mcp_authorized` | 服务接受了携带已配置凭据的初始化请求。 |
| `mcp_anonymous` | 服务接受了未携带凭据的初始化请求。 |
| `mcp_unauthorized` | 身份验证失败（401）。 |
| `mcp_forbidden` | 拒绝访问（403）。 |
| `mcp_unverified` | 无法确认初始化成功，例如遇到重定向或无效响应。 |

仅前两种结果通过此项检查。初始化成功无法证明该宿主有权访问特定范围（Scope）或使用某个工具。

在 POSIX 系统上，即使启动进程忽略或屏蔽了 SIGINT，验证进程仍会处理该信号。取消检查会退出探针并清理其进程组。
Server 生命周期命令沿用各自的取消协议。检查成功无法证明发生了记忆保存或查找。

## 绑定目标与启动方式

可信调用方在启动时通过 `--target-file` 与 `--state-dir` 指定目标文件和状态目录（JSON 请求体不可替换可执行文件、配置文件或状态目录路径）。目标文件显式绑定 Server 解释器与包版本，不从 Ops 自身环境推断目标身份。

目标文件示例（实际使用时请替换为绝对路径）：

```json
{
  "format_version": 1,
  "target_id": "personal-server",
  "python_executable": "/absolute/server/bin/python3",
  "package_version": "1.2.3",
  "env_file": "/absolute/config/server.env",
  "configuration_owned": false
}
```

- `package_version` 必须与已准备好的 Server 资源实际版本一致；目标文件、配置文件及状态目录需限制其他用户写入权限。
- 仅当可信安装器全权管理配置文件时才可设置 `configuration_owned: true`，不可用来强行接管独立管理的配置文件。
- 同一 `--state-dir` 对应的绑定需保持稳定；Ops 不支持跨绑定迁移已有操作记录，手动修改目标文件也无法跳过未解决的历史记录。

在已安装 `ops` 可选依赖的源码环境中启动：

```bash
python -m powercontext.ops --target-file /absolute/target.json --state-dir /absolute/ops-state
```

使用独立分发包随附的解释器启动：

```powershell
& 'C:\absolute\ops\runtime\python.exe' -I -S -B 'C:\absolute\ops\entry.py' --target-file 'C:\absolute\target.json' --state-dir 'C:\absolute\ops-state'
```

```bash
/absolute/ops/runtime/bin/python3 -I -S -B /absolute/ops/entry.py --target-file /absolute/target.json --state-dir /absolute/ops-state
```

- **输入格式**：每次向 `stdin` 写入一条 UTF-8 JSON 请求。
- **输出格式**：`stdout` 按 JSON Lines 输出响应，每条均包含 `protocol_version`、`request_id` 与 `type`（`accepted`、`progress` 或 `result`）。
- **结果判定**：调用方应持续读取 `stdout` 与 `stderr`，以返回结果而非单纯进程退出码判断执行状态。

## 请求协议与操作确认

每条 Server 运维请求均需包含 `protocol_version: 1`、`request_id` 与 `action`：

| action | 其他输入 | 行为 |
| --- | --- | --- |
| `inspect` | 无 | 观察绑定的服务，不修改状态、不主动探测 readiness。 |
| `config_validate` | 无 | 校验绑定的配置，不应用修改。 |
| `preflight` | `operation`、`options`、可选 `setup` | 返回含 `plan_id` 的计划。托管设置可对 `install` 指定 `setup: true`，准备对应操作。指定 `operation_id` 时，先检查该操作的上一次尝试，再准备新操作。 |
| `apply` | `operation_id`、完整 `plan`、`authorization` | 复核并执行准确批准的计划；重复请求返回已有操作。 |
| `operation_status` | `operation_id`、可选 `observe` | 读取持久尝试及结果，不自动恢复执行。`observe: false` 跳过实时服务检查，返回空的 `observation`。 |
| `cancel` | `operation_id`、`attempt` | 请求指定尝试在安全边界取消。 |
| `resume` | `operation_id`、`expected_attempt`、完整恢复 `plan`、`authorization` | 核对先前尝试与当前事实后继续剩余受支持步骤。 |

支持的 `operation` 包括 `register`、`start`、`stop`、`restart`、`remove_registration` 与 `config_apply`：

- **`register`**：包含启动步骤，批准前应向用户展示完整启动影响。
- **`remove_registration`**：仅移除服务注册，保留配置文件与用户数据，不卸载 Desktop 也不删除 Server 环境。

移除注册时会记录上次注册所用配置文件的身份指纹。移除后再次执行 `service uninstall` 会保留该指纹。若初始配置文件与该指纹不匹配，或移除记录中没有指纹，检查结果会将配置标记为 `unknown`，重新注册会返回 `configuration_conflict`。Ops 保留已保存的配置版本，不会自动选择版本或将模型设置恢复为初始配置。

例如，请求生成停止服务的预检计划：

```json
{"protocol_version":1,"request_id":"plan-stop","action":"preflight","operation":"stop","options":{}}
```

展示返回的计划并确认后，将完整 `plan` 原样传给 `apply`，同时传入 `authorization: {"plan_id":"<返回的 plan_id>","approved":true}`：

- 调用前请生成并持久化 `operation_id`，在通信丢失时可通过 `operation_status` 查回结果。`authorization` 仅表明调用方已确认本次计划，不可作为通用认证凭据开放给受限前端。
- 完整计划包含可安全展示的 `target_summary`（目标解释器、包版本、配置路径、端点、数据目录与登录自启设置），请直接展示该摘要供核对。未指定 `start_on_login` 时保留既有注册设置（Windows 新注册默认 `false`）。
- `config_apply` 接受 `http_port`、`dashboard_enabled`、`start_on_login` 与 `restart`（默认 `false`），要求已有受工具管理的有效配置文件（首次建配置由受管安装器负责），并原样保留其他配置项。配置切换期间会确保配置与服务定义同步更新；若切换可能停止运行中服务，仅在计划明确允许且满足条件时重启（原本已停止的服务保持停止，恢复操作亦不隐含启动）。当状态提示 `config_apply` 中断时，应通过原 Ops 调用方依次调用 `operation_status`、获取新 `preflight` 计划并执行 `resume`（传统 CLI `service install`/`service start` 无法恢复 Ops 配置切换）。Windows 登录自启为独立开关，与 macOS 行为相互独立。

## 失败处理、取消与恢复

- **状态隔离**：服务注册、进程存活与服务就绪（readiness）是相互独立的状态，判断服务就绪需以实际 readiness 探测为准。启动失败时的清理仅作用于本次启动且归属已知的目标；若无法确认进程已停，状态将保持为不确定，不会报告为已停止。自动连接要求系统服务管理器加载的定义与注册定义一致，仅确认注册地址有服务响应还不够。
- **设置恢复**：若设置预检针对已保存的操作 ID 返回 `operation_missing`，请检查同一目标的上一条操作引用。应先恢复中断的停止操作，再单独批准新的启动操作。完成停止操作不代表已授权启动。
- 若 `restart` 在 `executing` 阶段中断，Ops 无法确认服务是否已停止或启动。确认原生命令已结束后，先查看并批准独立的 `stop` 计划，再查看新的 `start` 计划。若配置无法读取，Desktop 仍允许停止已通过原生归属检查且正在运行的服务。
- **取消语义**：`cancel` 请求在安全边界生效，不会强杀关键区间中的原生服务命令，也不自动回滚；迟到的取消请求不会覆盖已落盘的成功或失败结果。其他操作持有修改锁期间，只读查询与取消请求仍可正常调用。
- **中断恢复与执行者 PID**：
  - 若操作在启动原生服务命令与保存进程身份之间中断，状态将标记为不确定，只读查询与取消仍可用，新的修改（含停止和移除注册）会被阻止，直到确认记录中的原生命令进程已退出。状态查询分别返回已保存结果与当前观察，后续观察失败不会抹除持久结果。
  - 每次尝试都会记录执行者 PID，状态查询同时返回执行者观察与 `execution_state`（`finished`、`interrupted` 或 `unknown`）。由于 PID 可能复用且旧版记录缺少执行者字段，执行修改前仍以服务锁与原生命令实际状态为准。
- **配置恢复与归属保护**：若配置切换已完成但停止保护仍未解除且进程仍在运行，恢复流程将返回不确定状态，需先通过显式 `stop` 操作确认服务停止；对无保护记录且运行中的目标执行允许启动的恢复计划时，会补做 readiness 检查而不重复拉起进程（收窄为不允许启动的计划不会静默探测 readiness）。Server 环境缺失或变化不会授权覆盖外部配置、接管未知注册或删除数据。

如果安装在准备配置前以 `cancelled` 结束，设置流程可携带原 `operation_id` 请求不同的 `http_port`。
确认新计划后，使用新的操作 ID 调用 `apply`。端口不变或已准备好配置时，沿用原操作的恢复流程。
仅发出取消请求不足以启动新尝试。

## 构建独立分发包

`scripts/build_ops_bundle.py` 供资源发布方在目标操作系统和架构本地构建分发包（不支持交叉编译）。构建机需安装 Python 与 `uv`，构建产物运行时无需系统预装它们：

```powershell
uv run python scripts/build_ops_bundle.py --runtime C:\inputs\python --python-relative python.exe --wheelhouse C:\inputs\wheels --requirements C:\inputs\ops-requirements.txt --output C:\artifacts\ops
```

macOS 请传入对应运行环境目录并设置 `--python-relative bin/python3`。构建过程遵循以下约束：

- **输入校验**：拒绝虚拟环境及越出运行环境的符号链接，复制完整解释器后离线安装带 SHA-256 摘要的 wheel。
- **隔离验证**：以空 `PATH` 验证入口，确保运行时仅导入隔离标准库与包内 `packages/`，不加载受管 Server 环境或源码目录。
- **输出保护**：输出目录若已存在不会被覆盖；构建失败时需检查后清理或更换目录。

构建完成后运行只读冒烟检查：

```powershell
uv run python scripts/ci_ops_bundle_smoke.py --bundle C:\artifacts\ops
```

该检查在源码目录外启动子进程（设置干扰环境变量并绑定不存在的 Server 解释器），验证模块均从分发包内加载，不注册或启停真实服务。检查还会分别发送携带和不携带上次操作 ID 的 Desktop 设置预检请求，并使用 `observe: false` 查询操作状态。若辅助程序拒绝这些字段，候选包验证会失败。

输出目录包含 `runtime/`、`packages/`、`entry.py` 与 `bundle.json`（记录运行时身份、启动参数与文件摘要，用于校验产物一致性）。

### 平台打包与发布

- **独立安装路径**：Windows 与 macOS 打包须将 Ops 发布到受用户权限保护且独立于 Desktop 和受管 Server 的目录，确保卸载 Desktop 时保留维护工具与用户数据。
- **固定清单与签发**：[候选资源生产器](../../development/managed-resource-production.md)为目标平台固定版本、摘要与许可说明；代码签名、macOS notarization 与干净机器验收属于独立发布步骤。
- **原有服务行为**：详见[部署 Server](deploy-server.md)。

## Desktop 原生桥接

Desktop 仅向主窗口开放类型化的 Ops 命令，前端通过 `desktop/ui/src/shared/ops.ts` 调用，并用 `subscribeOpsProgress` 订阅实时进度（Linux 返回 `unsupported_platform`）。

- **开放命令**：`ops_inspect`、`ops_config_validate`、`ops_preflight`、`ops_apply`、`ops_operation_status`、`ops_cancel`、`ops_resume`、`ops_references`。
- **进度订阅**：建议先订阅进度再执行批准的计划。合法的 `accepted` 与 `progress` JSONL 事件会携带请求 ID、操作 ID、尝试编号、阶段与序号实时到达。

### 安全与进程隔离

- **权限隔离**：Renderer 仅可选择支持的操作与选项，无法传入任意命令、解释器路径、服务名、配置路径、下载 URL、catalog 或修改完整计划。原生 `preflight` 保留完整计划，仅向界面返回摘要、`planId` 与一次性 `approvalId`（10 分钟有效期，与绑定强绑定）。`resume` 需先携带 `resume: { operationId, expectedAttempt }` 重新执行 `preflight` 获取新批准。
- **操作引用账本**：派发修改前，原生端将操作 ID 与绑定摘要原子写入私有 `PowerContext/Ops/bridge-operations.json`（上限 4096 条，损坏时拒绝新修改），重启 Desktop 后可通过 `ops_references` 与 `ops_operation_status` 查回原操作记录。
- **有界执行与输出脱敏**：查询与取消独占 2 个并发名额，其他操作最多并发 4 个进程；超时进程在退出前继续占用名额，原生端不向 Ops、Server 或服务管理器发送终止信号。超时、格式错误或响应丢失时返回未知状态并保留操作 ID，不可自行推断回滚或盲目重放。单个进程接收隔离环境与 `-I -S -B <绝对 entry.py>` 参数，时限为：被动查询 30 秒、`preflight` 180 秒、修改操作 30 分钟；每条 JSONL 上限 64 KiB，输出合计上限 1 MiB（最多 128 条消息），原始 stderr、异常栈、配置正文与凭据均不会传回 renderer。正常退出 Desktop 时最多等待 2 秒完成清理。

### 配置桥接资源

产品构建通过[桌面端产品资源](../../development/desktop-product-resources.md)将随包携带的 helper 部署到 `PowerContext/Ops/bundles/<清单 SHA-256>`。Windows 在 NSIS 安装时部署，macOS 在首次使用时部署。外部部署的构建使用下述固定 `bundle` 目录。两种布局均在卸载 Desktop 时保留独立 Ops。

不含 `ops/` 的旧包使用以下固定目录（随包资源损坏不会降级，两种布局均在卸载 Desktop 时保留独立 Ops）：

- **Windows**：`%LOCALAPPDATA%\PowerContext\Ops\bundle`
- **macOS**：`~/Library/Application Support/PowerContext/Ops/bundle`

桥接沿用 `scripts/build_ops_bundle.py` 生成的 `runtime/`、`packages/`、`entry.py` 与 `bundle.json` 格式，每次启动均核验完整清单摘要、平台/架构、文件列表与内容：

- 仅允许指向 `runtime` 内已列出普通文件且摘要一致的相对文件别名。
- 拒绝外部链接、目录别名、reparse point 与额外文件。

随包资源需提供 `ops-provision.json`：

```json
{
  "format_version": 1,
  "bundle_manifest_sha256": "<已批准 bundle.json 原始字节的 SHA-256>",
  "binding_mode": "managed_catalog",
  "catalog_sha256": "<已批准 server/catalog.json 原始字节的 SHA-256>"
}
```

- **摘要校验**：占位符须替换为 64 位小写十六进制 SHA-256 摘要，由可信打包流程写入。`catalog.json` 校验通过后原子写入私有 `PowerContext/Ops/catalog-<digest>.json`。
- **缺失与损坏处理**：默认桌面构建不含该可选资源（返回 `unavailable`，不启动系统 Python）；固定摘要无效或文件变化时返回 `integrity_failure`，不会退回目标 Server 环境。

使用可选合并配置 `desktop/src-tauri/tauri.ops.conf.json` 打包时，将 `ops-provision.json` 与 `server/catalog.json` 放入 `desktop/.artifacts/ops-resource/` 后在 `desktop/` 执行：

```sh
pnpm tauri build --config src-tauri/tauri.ops.conf.json --ci -- --locked
```

#### 使用自备 Server（`target_file` 模式）

操作者自行准备 Server 时，可在 `ops-provision.json` 中设置 `binding_mode: "target_file"`（省略 `catalog_sha256`），并将绑定配置写入私有 `PowerContext/Ops/target.json`。

打包时仅需将 `ops-provision.json` 加入 Tauri 资源映射。原生端以当前用户主目录与私有 `PowerContext/Ops/state` 目录隔离启动 Ops，不继承环境中的 Python 或 Server 变量。
