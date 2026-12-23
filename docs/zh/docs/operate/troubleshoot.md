---
title: 诊断与恢复
description: 诊断 PowerContext 安装、Server、数据库和宿主集成问题。
---

# 诊断与恢复

排查环境与连接异常时，首先运行诊断命令：

```bash
powercontext doctor
```

该命令默认检查已保存的 Agent 连接（无已保存连接时检查安装包与 Server）。仅当所有检查项均为 `ok` 时退出码为 `0`；`degraded` 表示可继续使用但存在降级提示。自动化脚本可传入 `--json` 获取整体状态与分项明细，也可按需指定单个或多个集成目标：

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

若指定目标缺少必需 CLI 或检查失败，命令以退出码 `1` 退出，其余目标仍正常输出各自检查结果。

## 安装时无法读取 Git 地址

确认本机 Git 可正常访问远程仓库：

```bash
git ls-remote https://github.com/oceanbase/powercontext.git refs/heads/master
```

若拉取失败，请配置 Git 的 credential helper 或 SSH key 后再运行 `uv tool install`（`uv` 直接使用 Git 凭据配置，PowerContext 不保存仓库凭据）。

## 找不到 PowerContext 或宿主 CLI

依次检查工具路径与各宿主可执行文件：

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

必要时将 `uv tool dir --bin` 输出的目录加入 `PATH`。若目标宿主 CLI 不存在，对应 `powercontext setup <host>` 会报错退出而不会代装宿主。执行 `powercontext setup codex dsh` 时仅处理指定宿主（单个宿主失败不会阻塞其他选中项）。

## 插件缺失或版本不一致

先对目标集成运行诊断，再使用与工具相同的 `ref` 重新安装插件：

- **Codex**：

  ```bash
  powercontext doctor codex
  powercontext setup codex
  codex plugin list --json
  ```

  重开 Codex 会话；若未触发提示词召回或采集，在会话中检查 `/hooks`。

- **Claude Code**：

  ```bash
  powercontext doctor claude-code
  powercontext setup claude-code
  claude plugin list --json
  ```

  重开 Claude Code 会话并检查 `/hooks` 与 `/mcp`，确认插件清单仅含一个 `UserPromptSubmit` Hook 与一个 `powercontext` MCP Server。

  若 `setup` 在新建 user scope 时失败，仅清理本次新建对象并保留原有对象，修复后重跑相同命令即可。

- **DeepSeek Harness (DSH)**：

  ```bash
  powercontext doctor dsh
  powercontext setup dsh
  dsh --profile web --dump-config
  ```

  重开 DSH 会话，确认 `dump-config` 包含 `id: powercontext-dsh` 且插件目录中存在 `lib/index.js`。

- **Pi**：

  ```bash
  powercontext doctor pi
  powercontext setup pi
  pi list
  ```

  重开 Pi 会话，确认 `pi list` 已列出 PowerContext package source。

## Server 检查失败

启动本地服务并检查就绪状态：

```bash
powercontext server run
```

若 `8000` 端口被占用，请停止冲突进程；如果 Server 使用自定义地址，检查时显式传入 `--server-url`：

```bash
powercontext doctor --server-url http://127.0.0.1:9000
powercontext --server-url http://127.0.0.1:9000 ready
```

### Liveness 与 Readiness 状态区别

随附的 Codex/Claude Code 插件与 Pi package 默认使用 `8000` 端口；达到 HTTP 并发上限时，API 可在健康检查执行前直接返回 HTTP `503`（`error.code: server_overloaded`）。

- **liveness 失败**：进程未响应健康检查，后续不再检查 readiness。
- **HTTP 503 (`not_ready`)**：排查 `checks.runtime`、`checks.database`、`checks.authentication_provider` 与 `checks.access_provider`。
- **HTTP 200 (`degraded`)**：排查已配置的 `inference.*` 与 `checks.artifact_processing_supervisor`（通过 `checks["artifact_processing.<family>"]` 定位受影响的 family；Supervisor 降级仅延迟新 Artifact 生成，不影响读取已发布 Artifact，且失去领导权进入 standby 后顶层状态可恢复 `ready`）。若 HTTP 过载、Runtime 未绑定或探测异常导致响应缺少 `checks.artifact_processing_supervisor`，应记为未观测并保留 API 的 503 告警。

由于 `degraded` 状态下 `powercontext ready` 仍可能返回退出码 `0`，自动化部署脚本应解析 JSON 输出中的顶层 `status` 字段（或直接使用 `powercontext doctor --json`，非完整 `ok` 时退出码非零）：

```bash
powercontext --json ready | jq -e '.status == "ready"' >/dev/null
```

### 指标与能力接口权限

在 `enforced` 认证模式下，Bearer token 仅用于完成身份认证，访问 `/metrics` 与 `/v1/capabilities` 还要求 Principal 拥有 Server 级 `server.observe` 权限：

- **HTTP 401**：缺少或无效的认证凭据；
- **HTTP 403**：凭据有效，但缺乏 `server.observe` 权限。

使用内置静态 Bearer token 验证示例（Principal、Access Control 与 Bearer token 配置见[Server 鉴权与权限配置](configuration.md#server)）：

```bash
export POWERCONTEXT_DEPLOYMENT_TOKEN="your-token"

curl --fail \
  --header "Authorization: Bearer ${POWERCONTEXT_DEPLOYMENT_TOKEN}" \
  http://127.0.0.1:8000/metrics

curl --fail \
  --header "Authorization: Bearer ${POWERCONTEXT_DEPLOYMENT_TOKEN}" \
  http://127.0.0.1:8000/v1/capabilities
```

## 本地 tracing 示例与已有 Server 配置冲突

Phoenix 与 Langfuse 指南面向独立本机测试实例（默认环回无鉴权）。若接入已启用静态 Bearer 鉴权的 Server，请保留其原有的 `POWERCONTEXT_SERVER_ACCESS_MODE=enforced` 与 `POWERCONTEXT_SERVER_AUTH_TOKEN`，不要通过删除鉴权变量绕过报错：

```dotenv
POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true
POWERCONTEXT_SERVER_ACCESS_MODE=enforced
POWERCONTEXT_SERVER_AUTH_TOKEN=<valid-token>
```

如需临时运行无鉴权测试实例，请使用独立的环境文件并绑定环回地址：

```dotenv
POWERCONTEXT_SERVER_DASHBOARD_ENABLED=false
POWERCONTEXT_SERVER_ACCESS_MODE=disabled
POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1
```

无鉴权模式仅适合环回地址的本机测试，远程与生产环境请按[部署 Server](deploy-server.md)启用完整鉴权。

## Server 无法打开数据库

数据库在 Server 启动时创建（工具安装阶段不创建）。请先查看 Server 启动报错再运行 `powercontext doctor`。如需指定数据目录，在启动与诊断时保持一致的 `POWERCONTEXT_HOME`（文件型 SQLite 会自动创建缺失父目录）：

```bash
export POWERCONTEXT_HOME=/path/with/write/access
powercontext server run
```

## 后台处理状态需要维护迁移

若启动报错提示 processing schema 尚未就绪，请按[迁移 Artifact 后台处理状态](artifact-processing-migration.md)执行显式迁移，切勿直接删除旧处理表。

## OceanBase 因 schema 不兼容而拒绝启动

当前版本使用 `utf8mb4_bin` 逐字节比较不透明 identity 列。若旧库仍使用 `utf8mb4_general_ci` 等不区分大小写的 collation，Server 会在建新表前拦截启动，并列出受影响的 `table.column` 及差异（日志不含数据库 URL 或凭据）。

请勿直接 `ALTER` 修改这些主外键或索引列（旧库可能已因大小写折叠合并过不同 identity）。应通过导出/重建空库/按层导入完成迁移：

1. 停止 Server 及所有写入该数据库的进程。
2. 按 OceanBase 标准备份流程创建并验证完整物理备份。
3. 使用 `obdumper` 以 CSV 或 SQL 数据模式导出 PowerContext 表数据（**不要加 `--ddl`**），迁移确认前保留原库与导出文件。
4. 创建新的空 OceanBase MySQL-mode 数据库并将 `POWERCONTEXT_SERVER_DATABASE_URL` 指向它；启动一次当前 PowerContext 生成使用 `utf8mb4_bin` 的全新表结构，然后再次停止 Server。
5. 使用 `obloader` 关闭 `--ddl`、保持外键检查开启，按以下**四层顺序**分步导入数据（若导出格式为 SQL，将 `--csv` 替换为 `--sql`）。运行前先比对导出文件与新库 `SHOW TABLES`：目标表须全部存在；仅当源导出不包含某张表时才可从对应层命令中剔除。由于 `pc_scopes.parent_scope_id` 自引用自身，导出的 `pc_scopes` 须确保父 Scope 记录排在子记录之前；若同时存在 `pc_topic_memory_work_budgets` 与 `pc_topic_memory_work_blocks`，须与 Cursor 表一同恢复以保留失败配额与阻塞记录。

   第 1 层包含父表和无外键的表：

   ```bash
   obloader <connection-options> -D <new-database> --csv \
     --table 'pc_scopes,pc_source_journal_heads,pc_sources,pc_context_prepare_diagnostics,pc_artifacts,pc_portable_restore_receipts,pc_source_cursors,pc_memory_source_windows,pc_artifact_processing_leases,pc_artifact_processing_binding_states,pc_artifact_processing_pending,pc_artifact_processing_auto_wave_targets,pc_artifact_processing_sequences,pc_artifact_processing_intents,pc_artifact_processing_queue,pc_artifact_processing_recovery_states,pc_topic_memory_processing_targets,pc_artifact_processing_schema,pc_artifact_processing_migration_receipts,pc_topic_memory_work_budgets,pc_topic_memory_work_blocks,pc_topic_memory_retrieval_shape,pc_connector_checkpoints,pc_source_definition_manifests,pc_source_runners,pc_source_collect_targets,pc_external_skill_registrations,pc_skill_packages,pc_agent_skill_targets,pc_skill_publications,pc_model_usage_daily,pc_recall_token_daily,pc_recall_effort_daily,pc_receipt_migration_review,pc_decision_observations,pc_lexical_projection_versions' \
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

   每层执行必须完全成功（无 bad record 或 conflict record）再进入下一层。
6. 若部署中存在未列入上述四层的自定义表，请根据外键依赖单独放在父表之后导入。
7. 逐表核对源库与新库行数及 identity collation，测试仅大小写或重音差异的 identity 后再切换流量；回滚窗口内保留旧库与备份。若旧库曾因 collation 合并过冲突记录，需从权威数据源手工修复。

## 推理服务 readiness 检查失败

配置 generation 或 embedding 模型后，Server readiness 会向 provider 发送最小化探针请求，提前发现凭据或 Base URL 前缀等路径问题（响应不回显凭据、正文或 URL）。

| 探针状态 | 缓存时长 | 说明 |
| --- | --- | --- |
| `ready` | 300 秒 | 推理服务正常。 |
| `misconfigured` | 300 秒 | 配置缺失或格式无效。 |
| `timeout` | 30 秒 | 探针请求超时。 |
| `unavailable` | 30 秒 | 上游服务不可达或返回错误。 |

推理检查失败时，Server 整体返回 HTTP 200 `degraded` 而不摘除流量。并发健康检查共享同一次刷新；修改配置后需重启 Server 立即生效。

## Memory 可显式写入但采集无自动提取

- **显式写入**：直接调用写入接口，不依赖推理模型。
- **自动提取**：需要可用的 generation model 及凭据，并启用调度或手动执行 flush。运行 `powercontext capabilities`，若显示 `Memory extraction: disabled`，请检查 generation model 配置。

## 制品处理被暂缓

1. 在共享数据库的所有 Server 的[日志](observability.md)中搜索 `artifact_processing.model.paused`，查看 `stage` 和 `reason`。遇到 `configuration` 时核对服务地址、凭据和配额，遇到 `invalid_output` 时检查对应阶段的提示词和预期输出。
2. 遇到 `artifact_processing.recovery.failed` 时查看日志消息。若提示配置与集群当前策略不一致，请核对共享数据库的所有实例的 [8 项制品处理配置](configuration.md#制品处理的集群恢复)，按当前策略重启配置冲突的实例。若提示数据库故障，请检查连接和[迁移状态](database-migrations.md)。无法确认准入时，系统会暂缓受管调用。
3. [冷却](configuration.md#制品处理的集群恢复)结束后，由一个符合条件的任务试用该依赖。Server 的 readiness 探针和重启都不会清除暂停状态。试跑成功时输出 `artifact_processing.model.resumed`，开始逐步恢复。
4. 检查对应 Scope 的游标和审核状态。可恢复错误达到窗口上限后会进入长退避。确认后台处理器仍在运行，等待下次自动试跑。单条必需证据超限时需先修复限制。主题记忆的确定性阻塞或旧版额度耗尽仍需管理员修复原因并对当前阻塞显式重试。

## 宿主可见的集成诊断与降级行为

Codex、Claude Code、DSH、OpenClaw、Pi 与 Hermes 集成均采用自动降级放行：当 PowerContext 服务异常时，不阻塞宿主自身任务，并通过各自渠道输出有界、无正文的诊断信息：

| 宿主 | 诊断通道 | component |
| --- | --- | --- |
| Codex | Hook stdout `systemMessage` | `powercontext.codex.recall` |
| Claude Code | Hook stdout `systemMessage` | `powercontext.claude_code.recall` |
| DSH | 宿主 logger warning | `powercontext.dsh` |
| OpenClaw | 插件 logger warning | `powercontext.openclaw` |
| Pi | 宿主终端 warning | `powercontext.pi` |
| Hermes | Python 宿主 logger warning | `powercontext.hermes` |

例如，Hook 顶层 `systemMessage` 输出如下单行 JSON：

```json
{"systemMessage":"{\"component\":\"powercontext.codex.recall\",\"event\":\"context_prepare\",\"outcome\":\"server_unavailable\",\"recovery\":\"powercontext doctor\"}"}
```

- **常见 `outcome`**：`authentication_failed`、`version_mismatch`、`server_unavailable`、`invalid_response`。
- **隐私与限流**：输出不含 prompt、召回正文、Scope、URL、凭据或异常栈；单次调用去重，跨 Hook 进程限流 60 秒。
- **SessionStart 诊断**：Codex 与 Claude Code 的 `SessionStart` Hook 失败仅输出至 stderr 供本地调试。

Server 停止期间编程 Agent 仍可正常工作属于预期行为；重启 Server 后即可自动恢复上下文召回与采集。

## 各宿主未注入召回上下文排查

### Codex

查看 Hook `systemMessage` 中的事件详情：
- `empty`：本轮无匹配上下文（正常现象）。
- `version_mismatch`：Server 缺少 `POST /v1/context/prepare`（`context_prepare`）或 `POST /v1/scope-bindings/resolve`（`scope_resolve`），请从同一 `ref` 重装工具与插件并重启 Server。
- `scope_not_found`（位于 `scope_resolve`）：配置的 Scope 不存在或缺少绑定。
- 运行 `powercontext capabilities` 确认 Context versions 包含 `powercontext.prepared-context.v1`。

### Claude Code

先分别检查插件状态与 Server 状态：

```bash
powercontext doctor claude-code
powercontext doctor
```

查看 `systemMessage`（`component: powercontext.claude_code.recall`）：

| Outcome | 处理方式 |
| --- | --- |
| `empty` | 无匹配 Memory，无需处理 |
| `authentication_failed` | 导出完整 `POWERCONTEXT_CLAUDE_AUTHORIZATION` header 后重跑 setup，或在启动 Claude Code 前导出 |
| `version_mismatch` | 从同一 `ref` 重装工具与插件并重启两侧进程 |
| `server_unavailable` | 启动 Server 或修正 `POWERCONTEXT_CLAUDE_SERVER_URL` |
| `invalid_response` | 检查代理、重定向、schema 兼容性或响应体积；`error_code: scope_not_found` 表示 Scope 不存在或未绑定 |

注意采集与召回互相独立（单侧失败不影响另一侧），但均依赖 Scope 解析。

### Claude Code MCP 认证失败

Hook 与 MCP `headersHelper` 读取认证头的优先级不同：

- **Hook**：优先读取启动进程环境变量中的 `POWERCONTEXT_CLAUDE_AUTHORIZATION`。
- **MCP**：优先读取 `setup` 为当前 `server_url` 保存的凭据，仅在无已保存凭据时读取环境变量。

仅修改环境变量而不重跑 `setup` 会导致 MCP 继续发送旧 Token。请重新保存并重启 Claude Code：

```bash
export POWERCONTEXT_CLAUDE_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup claude-code
```

如果插件 `server_url` 与保存时不一致、文件损坏、POSIX 权限允许同组/其他用户读写或使用了非环回 HTTP，系统会拒绝使用已保存凭据。请勿把 Token 写入 `.mcp.json`、URL 或插件选项，重启后在会话内运行 `/mcp` 确认连接。

### Pi

运行以下命令分别检查 package 与 Server，并在修改 `POWERCONTEXT_PI_*` 或重装后重启 Pi：

```bash
powercontext doctor pi
powercontext doctor
```

在新的 Pi 会话中运行 `/pc doctor` 直连验证，再确认 `powercontext capabilities` 包含 `powercontext.prepared-context.v1`。

## MySQL 驱动兼容性与 Source 二进制写入

配合 `aiomysql 0.3.2` 使用时（覆盖 OceanBase 与内嵌 seekdb），内置依赖将 PyMySQL 版本约束在 `>=1.2,<1.2.1`：

- **不兼容版本**：PyMySQL `1.2.1` 与 `1.2.2` 会导致 `aiomysql` 导入失败；`1.2.3` 在编码 `bytes`（含 Source 持久化载荷）时报错。
- **安装建议**：始终同步安装完整 PowerContext 依赖集，勿单独升级 PyMySQL。`database: ready` 探针仅执行 `SELECT 1`，不覆盖二进制写入检查。
- **字符集说明**：[PyMySQL 1.2.1](https://github.com/PyMySQL/PyMySQL/blob/main/CHANGELOG.md) 修复的是 `big5`、`gbk`、`sjis`、`cp932`、`gb18030` 字符集分支。PowerContext 对 OceanBase 要求 `charset=utf8mb4` 并固定以 `utf8mb4` 连接 seekdb，在隔离环境中保持 `utf8mb4` 即可规避这些分支。

## Memory 提取持续超时

生成超时发生时不会推进 Source 游标，Memory 处理器会自动按 Scope 持久化缩窗保护：

- **自动缩窗**：将失败窗口上限减半（最小降至 `1` 个日志位置），跨 Worker 切换与 Server 重启保留，且不超过 `POWERCONTEXT_SERVER_RUNTIME_SOURCE_WINDOW_LIMIT` 或显式 `limit`。
- **自动恢复**：当前积压窗口消费完毕后，缩窗上限随提交原子清除。
- **排查方向**：单条 Source 仍可能因体积或模型延迟超时；服务不可用、Embedding 失败或 Worker 被强杀不触发缩窗。出现持续超时时，检查 `memory.window_reduced` 日志及模型报错，确保 Worker 超时大于模型请求超时与启动提交开销之和，或调大模型请求超时后重试。
