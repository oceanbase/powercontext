---
title: 诊断与恢复
description: 诊断 PowerContext 安装、Server、数据库和宿主集成问题。
---

# 诊断与恢复

先执行：

```bash
powercontext doctor
```

该命令检查已保存的 Agent 及其 Server；未保存连接时检查安装包和 Server。只有所有检查均为 `ok` 时才以状态码 0 退出。
`degraded` 表示仍可使用，但不算完整诊断成功。自动化场景可添加 `--json`，查看整体 `ok` 结果
和各项诊断状态。可显式选择要检查的宿主集成：

```bash
powercontext doctor codex dsh
powercontext doctor codex
powercontext doctor claude-code
powercontext doctor dsh
powercontext doctor openclaw
powercontext doctor opencode
powercontext doctor pi
powercontext doctor hermes
```

`doctor` 默认检查已保存的 Agent 连接，没有已保存连接时检查安装包和 Server。显式名称用于选择检查对象。
选中的 Agent 缺少必需 CLI 或检查异常时，命令以状态码 1 退出，其余选中 Agent 仍会得到各自结果。

## 安装时无法读取 Git 地址

确认 Git 能够读取仓库：

```bash
git ls-remote https://github.com/oceanbase/powercontext.git refs/heads/master
```

如果失败，请配置 Git 使用的 credential helper 或 SSH key，再重新运行 `uv tool install`。`uv` 使用 Git
凭据配置；PowerContext 不接收或保存仓库凭据。

## 找不到 PowerContext 或宿主 CLI

执行：

```bash
uv tool dir --bin
command -v powercontext
command -v codex
command -v claude
command -v dsh
command -v openclaw
command -v opencode
command -v pi
command -v hermes
```

必要时把 uv tool bin 目录加入 `PATH`。宿主 CLI 不可用时，`powercontext setup codex`、
`powercontext setup claude-code`、`powercontext setup dsh`、`powercontext setup openclaw`、
`powercontext setup opencode`、`powercontext setup pi` 和 `powercontext setup hermes` 都会报告错误，而不会尝试安装。
`powercontext setup codex dsh` 只安装你选中的宿主。某个选中宿主未安装时，该行失败，但不会阻塞其余选中项；
未选中的宿主即使已在 `PATH` 上也不会安装。

## 插件缺失或版本不一致

检查选中的集成及其 Server 连接：

```bash
powercontext doctor codex
powercontext doctor dsh
powercontext doctor pi
```

使用与工具一致的 ref 重新安装：

```bash
powercontext setup codex
codex plugin list --json
```

然后开启新的 Codex 会话。如果提示词恢复和采集没有运行，请检查 `/hooks`。

对于 Claude Code，执行：

```bash
powercontext doctor claude-code
powercontext setup claude-code
claude plugin list --json
```

然后开启新的 Claude Code 会话并检查 `/hooks` 与 `/mcp`。插件清单应只包含一个
`UserPromptSubmit` Hook 和一个 `powercontext` MCP Server。

如果 setup 在创建新的 user scope 对象时失败，它会尝试只删除本次调用创建的插件与 Marketplace 项，
setup 前已有的对象会保留。修正命令报告的 Claude CLI 或仓库错误后，重新执行同一个 setup 命令。

对于 DeepSeek Harness，执行：

```bash
powercontext doctor dsh
powercontext setup dsh
dsh --profile web --dump-config
```

然后开启新的 DeepSeek Harness 会话，并确认 dump-config 含有 `id: powercontext-dsh`。DSH 插件目录必须包含
`lib/index.js`。

对于 Pi，执行：

```bash
powercontext doctor pi
powercontext setup pi
pi list
```

然后开启新的 Pi 会话，并确认 `pi list` 列出了 PowerContext package source。

## Server 检查失败

启动服务：

```bash
powercontext server run
```

如果 8000 端口已被占用，请停止冲突进程。若 Server 有意使用其他地址，可在检查时传入 base URL：

```bash
powercontext doctor --server-url http://127.0.0.1:9000
powercontext --server-url http://127.0.0.1:9000 ready
```

随附的 Codex 和 Claude Code 插件以及 Pi package 默认使用 8000 端口。liveness 探测失败时，诊断会跳过 readiness。
请求到达 `/health/live` 处理函数时返回 HTTP 200 和 `status: ok`。达到 HTTP 并发上限时，
API 可以在任一健康检查处理函数执行前直接返回 HTTP 503 和 `error.code: server_overloaded`。

就绪检查返回 `503 / not_ready` 时，检查 `checks.runtime`、`checks.database`、`checks.authentication_provider`
和 `checks.access_provider`，定位失败的必选检查。

遇到 `200 / degraded` 时，检查已配置的 `inference.*` 和 `checks.artifact_processing_supervisor`。本地 Supervisor
降级可能使新 Artifact 生成延迟，API 仍可提供已发布的 Artifact。通过 `checks["artifact_processing.<family>"]`
可定位受影响的 family。这些条目用于诊断。实例失去领导权进入 standby 后，某个 family 可能保留 `degraded`，同时顶层状态为
`ready`。监控脚本收到 200 或 503 时，若存在 `checks.artifact_processing_supervisor`，可根据其值判断 Supervisor 是否降级。
HTTP 过载、Runtime 未绑定或 Runtime 探测异常时，响应可能缺少此项。此时将 Supervisor 记为未观测，并保留 API 的 503 告警。

自动化部署不能只检查 `powercontext ready` 的进程退出码：Server 返回 HTTP 200 的 `degraded` 时，`ready` 命令仍可能以
状态码 0 退出。请使用 JSON 输出检查顶层 `status` 是否为 `ready`：

```bash
powercontext --json ready | jq -e '.status == "ready"' >/dev/null
```

上面的命令在 `status` 为 `degraded` 时会以非零状态退出。若希望由 PowerContext 直接把降级状态判为失败，可以使用
`powercontext doctor --json`；该命令会在检查结果不是完整 `ok` 时以非零状态退出。

### 指标和能力检查的权限

在 `enforced` 模式下，Principal 是 Authentication Provider 根据请求凭据建立的访问身份。
有效的 Bearer token 只能完成认证，不代表该身份自动拥有所有操作权限。

`/metrics` 和 `capabilities` 都需要 Server 级别的 `server.observe` 权限。因此，请求返回：

- HTTP 401：未提供有效的认证凭据；
- HTTP 403：Principal 已认证，但没有 `server.observe` 权限。

使用内置静态 Bearer token 时，可以这样检查指标：

```bash
export POWERCONTEXT_DEPLOYMENT_TOKEN="your-token"

curl --fail \
  --header "Authorization: Bearer ${POWERCONTEXT_DEPLOYMENT_TOKEN}" \
  http://127.0.0.1:8000/metrics
```

也可以检查 Server 当前提供的能力：

```bash
curl --fail \
  --header "Authorization: Bearer ${POWERCONTEXT_DEPLOYMENT_TOKEN}" \
  http://127.0.0.1:8000/v1/capabilities
```

Principal、Access Control 和 Bearer token 的配置方式见[Server 鉴权与权限配置](configuration.md#server)。

## 本地 tracing 示例与已有 Server 配置冲突

Phoenix 和 Langfuse 文档中的本地 tracing 示例按独立测试实例编写，默认使用 loopback 地址。
Dashboard 遵循 Server 的访问模式：本地使用 `ACCESS_MODE=disabled` 时无需 token，也不设置 `AUTH_TOKEN`；
`ACCESS_MODE=enforced` 时需要有效的静态 token。

已有 Server 启用了静态 Bearer 鉴权时，应保留对应配置。下面是同时启用 Dashboard 的示例：

```dotenv
POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true
POWERCONTEXT_SERVER_ACCESS_MODE=enforced
POWERCONTEXT_SERVER_AUTH_TOKEN=<valid-token>
```

已有 Server 接入 Phoenix 或 Langfuse 时，应继续使用该 Server 原有的鉴权配置，不要通过清除鉴权环境变量来绕过
启动错误。

如果需要运行独立的无鉴权测试实例，应使用单独的环境配置，并确保：

```dotenv
POWERCONTEXT_SERVER_DASHBOARD_ENABLED=false
POWERCONTEXT_SERVER_ACCESS_MODE=disabled
POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1
```

无鉴权模式只适合绑定 loopback 的本机测试环境。远程或已有 Server 应按照[部署 Server](deploy-server.md)中的鉴权要求配置。

## Server 无法打开数据库

数据库在 Server 启动时创建，而不是在工具安装时创建。先检查 Server 的启动错误，再运行
`powercontext doctor`。

如需指定位置：

```bash
export POWERCONTEXT_HOME=/path/with/write/access
powercontext server run
```

每次启动或诊断该实例时都应使用同一个环境变量。对于文件型 SQLite 数据库，PowerContext 会创建缺失的父
目录。

## 后台处理状态需要维护迁移

如果启动错误提示 processing schema 尚未就绪，请按
[迁移 Artifact 后台处理状态](artifact-processing-migration.md) 完成维护。已有 Topic Pending、Cursor
和已接受调用必须迁移后才能启动新 Supervisor。不要通过删除旧处理表绕过检查。

## OceanBase 因 schema 不兼容而拒绝启动

当前 PowerContext 使用 `utf8mb4_bin` 对不透明 identity column 进行逐字节比较。旧版本创建的数据库可能仍然
使用 `utf8mb4_general_ci` 等不区分大小写的 collation。Server 会在创建任何缺失表之前检查已有 identity
column；发现不兼容时拒绝启动。启动错误会列出每个受影响的 `table.column`、实际 collation 和要求的
collation，但不会包含数据库 URL 或凭据。

不要直接修改这些 column。它们参与主键、外键和索引，而且旧部署可能已经把本应不同的 identity 当作同一个值。
请使用新的空数据库，使旧数据库可以继续用于恢复：

1. 停止 Server 以及所有会写入该数据库的进程。
2. 按现有 OceanBase 备份流程创建并验证一份可恢复的完整备份。
3. 使用 OceanBase `obdumper` 的 CSV 或 SQL 数据模式导出 PowerContext 表数据，且**不要使用 `--ddl`**。
   在迁移验证完成之前，保持导出文件和原数据库不变。请通过获批的 secret 管理流程提供凭据，不要把凭据写入日志
   或文档。
4. 新建一个空的 OceanBase MySQL-mode 数据库，将 `POWERCONTEXT_SERVER_DATABASE_URL` 指向它。启动一次当前
   PowerContext，使其创建使用 `utf8mb4_bin` 的表；恢复数据前再次停止 Server。
5. 使用 OceanBase `obloader` 只把导出的数据导入已经存在的新表，同样**不要使用 `--ddl`**。保持外键检查开启，
   并分别运行下面四层命令。示例使用 CSV；如果导出的是 SQL 数据，请把四个命令中的 `--csv` 全部替换为
   `--sql`。通过获批的 secret 管理流程填写 `<connection-options>`，并让 `<new-database>` 指向第 4 步创建的
   数据库。

   运行命令前，对照导出的表文件和目标数据库中的 `SHOW TABLES`。下面列出的每张已导出表都必须存在于目标数据库；
   如果目标表缺失，请停止恢复，并先使用当前 PowerContext 配置创建该表。只有源导出不包含某张表时，才能从命令中
   删除它。由于 `pc_scopes.parent_scope_id` 自引用 `pc_scopes`，导出的 `pc_scopes` 数据必须让祖先 Scope 记录排在
   后代记录之前。
   源数据库早于三张 Skill 生命周期表（`pc_skill_packages`、`pc_agent_skill_targets` 和
   `pc_skill_publications`）、Profile 表、`pc_memory_work_blocks`、`pc_topic_memory_work_budgets`、`pc_topic_memory_work_blocks`、
   `pc_recall_effort_daily`、`pc_receipt_migration_review`、`pc_context_bootstrap_receipts` 或
   `pc_decision_observations` 或 `pc_artifact_source_locators` 时，应从对应层删除缺失的表。
   如果存在 work-budget 表，必须与 Cursor 一起恢复，保留已消耗的失败额度，避免迁移后重置累计成本。
   work-attempt 表也应一起恢复，保留阻塞身份、诊断信息与已接受的重试回执。

   将 `pc_memory_work_blocks` 与 Source Cursor 一起恢复，以保留 Atomic Memory 预算阻塞及精确重试回执。

   第 1 层包含父表和无外键的表：

   ```bash
   obloader <connection-options> -D <new-database> --csv \
     --table 'pc_scopes,pc_source_journal_heads,pc_sources,pc_context_prepare_diagnostics,pc_artifacts,pc_portable_restore_receipts,pc_source_cursors,pc_memory_source_windows,pc_memory_work_blocks,pc_artifact_processing_leases,pc_artifact_processing_binding_states,pc_artifact_processing_pending,pc_artifact_processing_auto_wave_targets,pc_artifact_processing_sequences,pc_artifact_processing_intents,pc_topic_memory_processing_targets,pc_artifact_processing_schema,pc_artifact_processing_migration_receipts,pc_topic_memory_work_budgets,pc_topic_memory_work_blocks,pc_topic_memory_retrieval_shape,pc_connector_checkpoints,pc_source_definition_manifests,pc_source_runners,pc_source_collect_targets,pc_external_skill_registrations,pc_skill_packages,pc_agent_skill_targets,pc_skill_publications,pc_model_usage_daily,pc_recall_token_daily,pc_recall_effort_daily,pc_receipt_migration_review,pc_decision_observations,pc_lexical_projection_versions' \
     -f <export-directory>
   ```

   第 1 层成功完成后，导入第 2 层中的子表：

   ```bash
   obloader <connection-options> -D <new-database> --csv \
     --table 'pc_dream_runs,pc_context_bootstrap_receipts,pc_scope_context_references,pc_scope_external_references,pc_scope_creation_requests,pc_scope_settings,pc_scope_bindings,pc_artifact_handles,pc_artifact_heads,pc_artifact_lineage_sources,pc_artifact_lineage_artifacts,pc_artifact_publications,pc_candidate_versions,pc_topic_memory_revision_publications,pc_memory_entry_versions' \
     -f <export-directory>
   ```

   第 2 层成功完成后，导入第 3 层中剩余的子表：

   ```bash
   obloader <connection-options> -D <new-database> --csv \
      --table 'pc_artifact_source_locators,pc_candidate_heads,pc_topic_memory_active_topics,pc_topic_memory_active_chunks,pc_memory_entry_heads,pc_artifact_tags,pc_recurrence_match,pc_recurrence_observation' \
     -f <export-directory>
   ```

   第 3 层成功完成后，导入第 4 层中的 Profile Policy 和 Artifact 检索投影：

   ```bash
   obloader <connection-options> -D <new-database> --csv \
     --table 'pc_profile_policies' \
     -f <export-directory>
   ```

   每个命令成功完成后才能开始下一层。OBLoader 出现任何错误、bad record 或 conflict record 时，都应判定恢复
   失败。同一层内的表互不引用，因此层内顺序无关。
6. 如果安装中还存在上面未列出的 PowerContext 管理表，则这些已测试的层并未对它们分类。检查其外键约束，将每张
   表放在其所有父表之后；不要把它们加入全表导入命令。
7. 逐表比较源数据库和目标数据库的记录数，检查 identity column collation，并测试仅大小写或重音不同的
   identity。所有检查通过后才能恢复正常流量。在整个回滚窗口内，保留源数据库、已验证的备份和导出文件。

如果旧 collation 曾因 identity 相等而合并记录，重建 schema 无法恢复这些记录。接受新的写入之前，请从权威数据源
修复它们。

## 推理服务 readiness 检查失败

配置 generation 或 embedding 后，Server readiness 会向 provider 发起一次最小化真实请求。这样可以发现只有
实际请求时才能确认的凭据或 endpoint 问题，包括 base URL 遗漏 provider API 前缀。稳定状态包括 `ready`、
`unavailable`、`timeout` 和 `misconfigured`；响应不会包含凭据、provider 响应正文或已配置 URL。

必选检查通过时，推理检查失败会返回 HTTP 200 和 `status: degraded`。`ready` 和
`misconfigured` 会缓存 300 秒；临时的 `timeout` 和 `unavailable` 会在 30 秒后重试。并发健康请求共用同一次
刷新。修改静态配置后如需立即检查，请重启 Server；否则等待缓存过期。

## Memory 可以显式写入，但采集的提示词没有生成 Memory

显式 Memory 操作不需要模型；把采集的 Source 证据转换为 Memory 则需要。请配置 generation model 及其
provider 凭据，然后启用 scheduler 或显式 flush 对应 scope。查看 Server 当前提供的能力：

```bash
powercontext capabilities
```

`Memory extraction: disabled` 表示 Server 没有 generation model。

## 宿主可见的集成诊断

Codex、Claude Code、DSH、OpenClaw、Pi 和 Hermes 集成都遵循 fail-open：PowerContext 故障不会阻塞宿主任务。
同时，它们会通过宿主支持的通道输出有界、无内容的诊断：

| 宿主 | 诊断通道 | component |
| --- | --- | --- |
| Codex | Hook stdout `systemMessage` | `powercontext.codex.recall` |
| Claude Code | Hook stdout `systemMessage` | `powercontext.claude_code.recall` |
| DSH | 宿主 logger warning | `powercontext.dsh` |
| OpenClaw | 插件 logger warning | `powercontext.openclaw` |
| Pi | 宿主终端 warning | `powercontext.pi` |
| Hermes | Python 宿主 logger warning | `powercontext.hermes` |

例如，传输失败会通过 Hook 顶层的 `systemMessage` 返回；它的值是类似下面的单行、无内容 JSON 事件：

```json
{"systemMessage":"{\"component\":\"powercontext.codex.recall\",\"event\":\"context_prepare\",\"outcome\":\"server_unavailable\",\"recovery\":\"powercontext doctor\"}"}
```

稳定的 outcome 仍然彼此区分：`authentication_failed`、`version_mismatch`、`server_unavailable` 和
`invalid_response`。诊断不会包含 prompt、召回内容、scope、URL、凭据、响应正文或异常文本。同一次调用内的
相同 outcome 会去重，跨 Hook 进程会使用本地状态限流 60 秒；诊断失败不会改变宿主任务结果。Codex 和 Claude Code
的 `SessionStart` Hook 只把失败写到 stderr 供本地调试，因此这些失败不计入限流。

Bub 不包含在本次第一阶段的宿主诊断切片中。待其宿主诊断通道和原生生命周期行为单独明确并完成支持验证后再纳入。

## Server 停止后编程 Agent 仍继续工作

这是预期行为。已支持的集成都遵循 fail-open，Memory 故障不能阻塞普通工作。请查看宿主可见的诊断并运行
`powercontext doctor`；重启 Server 后即可恢复召回和采集，现有数据库会被自动重新打开。

## Codex 没有注入召回上下文

对于故障，查看 Hook 顶层 `systemMessage` 中的单行 JSON 事件。`empty` 表示 Runtime 没有为本轮准备上下文，
它仍是本地诊断，不作为宿主 warning。`version_mismatch`
表示 Server 没有提供已安装插件需要的接口：`context_prepare` 事件对应 `POST /v1/context/prepare`，`scope_resolve`
事件对应 `POST /v1/scope-bindings/resolve`。请从同一个 ref 重新安装插件和工具并重启 Server。
`server_unavailable` 和 `invalid_response` 分别表示传输与 contract 问题；`scope_resolve` 事件带有
`error_code: scope_not_found` 时，表示配置的 Scope 不存在或没有可解析的绑定。诊断事件会刻意省略 query 与准备好的
上下文正文。

执行 `powercontext capabilities`，确认 Context versions 中包含
`powercontext.prepared-context.v1`。

## Claude Code 没有注入召回上下文

先区分安装问题和 Server 健康问题：

```bash
powercontext doctor claude-code
powercontext doctor
```

第一个命令只检查 Claude CLI 和已启用插件，不连接 Server；第二个命令检查 Server liveness 和 readiness。
然后查看 Hook 顶层 `systemMessage` 中的单行事件。Claude Code 使用与 Codex 相同的 Prepared Context contract，
component 为 `powercontext.claude_code.recall`：

| Outcome | 处理方式 |
| --- | --- |
| `empty` | 没有准备出相关 Memory，无需处理 |
| `authentication_failed` | 用完整的 `POWERCONTEXT_CLAUDE_AUTHORIZATION` header 重新运行 setup，或在启动 Claude Code 前导出它 |
| `version_mismatch` | 从同一个 ref 安装 package 和插件，再重启两个进程 |
| `server_unavailable` | 启动 Server，或修正 `POWERCONTEXT_CLAUDE_SERVER_URL` |
| `invalid_response` | 检查 proxy、redirect、不兼容 schema、错误 JSON 或超大响应；`error_code: scope_not_found` 表示配置的 Scope 不存在或没有可解析的绑定 |

诊断不会记录 token、query、scope、Prepared Context 正文或响应正文。Prompt 采集与召回彼此独立：采集失败
不会抑制有效上下文，召回失败也不会抑制采集。两者都依赖当前 Scope，因此 `scope_resolve` 事件表示该 prompt
既没有召回也没有采集。

## Claude Code MCP 认证失败

Hook 与 MCP `headersHelper` 读取 setup 为已配置 `server_url` 保存的凭据。Hook 优先使用启动 Claude Code 的进程
环境中显式的 `POWERCONTEXT_CLAUDE_AUTHORIZATION`；MCP 只在其 endpoint 没有已保存凭据时使用该值，因此只在环境中
修改 token 时，MCP 仍会使用旧的已保存 token。重新保存完整 header，再重启 Claude Code：

```bash
export POWERCONTEXT_CLAUDE_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup claude-code
```

插件的 `server_url` 与保存时的 URL 不同、文件格式错误、POSIX 权限允许 group 或 other 访问，或 Server 使用非环回
HTTP 时，不会发送已保存的凭据；此时 MCP 只发送导出的值。helper 使用 `PATH` 中的 `python3` 运行。

不要把 token 加入 `.mcp.json`、Server URL 或插件选项。重启后使用 `/mcp` 确认 `powercontext` Server 已连接。

## Pi 没有注入召回上下文

先分别检查 package 和 Server：

```bash
powercontext doctor pi
powercontext doctor
```

安装 package 或修改 `POWERCONTEXT_PI_*` 变量后，请重启 Pi。在新的 Pi 会话中运行 `/pc doctor`，直接检查已配置的
Server。召回会正常降级，并在 Server 不可用、重定向、超时或返回无效 PreparedContext 时通过宿主终端输出无内容
warning；Pi 会继续运行且不添加上下文。恢复 Server 后，运行 `powercontext capabilities`，确认 Context versions 中包含
`powercontext.prepared-context.v1`。

## MySQL 驱动兼容性与 Source 二进制写入

在使用 aiomysql 0.3.2 时，内置依赖将 PyMySQL 限制为 `>=1.2,<1.2.1`，同时覆盖 OceanBase 和内嵌 seekdb。
PyMySQL 1.2.1、1.2.2 会导致 aiomysql 导入失败；1.2.3 虽然能够导入，但编码 bytes 时仍会失败，
包括 Source 持久化载荷。请重新安装或同步完整的 PowerContext 依赖集，不要单独升级 PyMySQL。
`database: ready` 探针执行的是 `SELECT 1`，不验证二进制写入或写权限。

这是一项临时兼容约束，不是通用的 PyMySQL 降级建议。
[PyMySQL 1.2.1](https://github.com/PyMySQL/PyMySQL/blob/main/CHANGELOG.md) 修复了 bytes 和使用 surrogateescape
解码的字符串在 big5、gbk、sjis、cp932、gb18030 字符集下的 SQL 注入问题。PowerContext 要求 OceanBase
使用 `charset=utf8mb4`，并固定以 `utf8mb4` 创建 seekdb 连接，因此这两种受支持的配置不会选择上述旧字符集。
此评估不覆盖自定义连接、会话字符集变更或共用环境中的其他应用，也不代表旧驱动不存在其他漏洞。
请使用隔离环境并保留要求的字符集。解除版本限制前，需要异步驱动适配新的二进制编码，并在两种后端上通过
Source 写入、读取和幂等重放测试。

## Memory 提取持续超时

生成超时不会推进 Memory 的 Source 游标。Memory 处理器会将失败的日志窗口减半，供下一次尝试使用，
最小为一个日志位置。缩小后的上限按 Scope 持久化，跨 Worker 更换和 Server 重启保留，且不会超过
`SOURCE_WINDOW_LIMIT` 或显式 flush 的 limit。每次调用只尝试一次提取，仍受 Supervisor 退避和 Worker
截止时间约束。缩窗上限在处理超时时已可见的积压期间保留，并在积压消费完成时随业务提交原子清除。

处理器不会跳过失败的 Source，也不会确认失败调用。单条 Source 仍可能超时；服务不可用、Embedding 失败
或 Worker 被强制终止不会触发这一生成超时恢复策略。其他 Scope 可以独立继续。请检查
`memory.window_reduced` 日志事件及模型错误；如果单条仍失败，可调整模型或生成超时后重试。
Worker 超时应大于模型请求超时与启动、提交开销之和，让处理器能在 Worker 被终止前记录缩窗结果。
