---
title: 配置选项
description: 通过 Dashboard 或 CLI 管理 Server 参数，了解配置的作用域、生效方式和部署环境变量。
---

# 配置选项

数据库连接、监听地址、端口和凭据等部署设置由环境文件或进程环境提供。Server 将受管参数保存在主库中，初始化后通过 Dashboard 或 CLI 修改。

`server run` 自动加载当前目录的 `.env`。传入 `--env-file <path>` 可指定文件，传入 `--no-env-file` 可跳过文件。部署设置和受管参数初值的优先级为 **CLI 参数 > 进程环境变量 > 所选环境文件 > 默认值**。正常启动时，已初始化的受管参数以主库中的值为准。已有部署如需[首次添加生成模型](../get-started/configure-models.md#向已初始化的部署添加生成模型)，请使用离线维护命令。

> [!NOTE]
> Windows 支持当前为 `experimental`。环境文件包含敏感凭据，完整生成与校验流程见[配置 Server 环境](../get-started/configure-server-environment.md)。`service install` 要求环境文件归当前用户所有、非符号链接且无 group/other 权限；文件内容、权限或属主变化后须重新执行 `service install`。

## 管理 Server 配置

使用持久化 SQLite、嵌入式 seekDB 或 OceanBase 的 Server 支持统一配置管理。内存 SQLite 不提供此功能。

### 首次启动和多副本部署

共享同一主库的 Server 有两种配置作用域。每个可写参数只属于其中一种。

| 作用域 | 哪些进程共用 | 示例 |
| --- | --- | --- |
| `global` | 所有 Server | 生成模型 `generation_model`、全文召回权重 `recall_fts_weight` |
| `server` | 使用同一 `config_id` 的 Server | Memory Worker 并发上限 `memory_max_workers`、日志级别 `logging_level` |

单机部署可省略 `POWERCONTEXT_SERVER_CONFIG_ID`，默认使用 `default`。多个副本需要不同的实例参数时，在首次启动前分别设置稳定的标识，例如 `worker-a` 和 `worker-b`。重启时沿用原标识。改用新标识会初始化另一套实例参数，不会复制原来的值。

首次启动时，Server 分别初始化共享配置和当前标识的实例配置。每个作用域由最先成功写入的进程确定初值，后启动的副本沿用已保存的值。若各副本的共享设置不同，请先启动具备所需共享设置的副本，确认配置后再启动其余副本。旧部署升级前请参阅[数据库迁移](database-migrations.md#服务停止启动与升级)。

### 查询和修改

在 Dashboard 打开「运行状态」，展开「配置管理」，按作用域和参数名找到目标行。按 JSON 格式填写配置值，例如并发上限填 `4`，日志级别填 `"INFO"`，然后选择「保存」。每次保存只修改这一行。

CLI 使用[客户端连接设置](#cli-server-连接)访问 Server。以下示例先查看已保存的参数，再把 `default` 的 Memory Worker 并发上限调到 4 并核对结果。

```bash
powercontext config show --live
powercontext config show --live --name memory_max_workers --config-id default
powercontext config set memory_max_workers 4 --config-id default
powercontext config show --live --name memory_max_workers --config-id default
```

查询时省略 `--config-id` 可查看所有已初始化实例的匹配记录。修改 `server` 参数时省略该选项会写入 `default`，即使连接的是其他实例。目标标识须已初始化，否则修改失败。修改 `global` 参数时不要传 `--config-id`。

如需同时调整两项召回权重，可用 `--batch` 一次提交。Server 校验修改后的组合，两项权重不能同时为零。任一项校验失败，整批都不保存。

```bash
powercontext config set --batch '[{"name":"recall_fts_weight","value":2},{"name":"recall_vector_weight","value":1}]'
```

Dashboard 和 CLI 共用 `GET /v1/config` 和 `PUT /v1/config`。启用访问控制时，查询需要 `server.observe` 或 `server.admin`，修改需要 `server.admin`。Experience 和 Skill 的自动审批 Scope 列表仅对管理员可见。关闭认证时，仅允许通过受信任的本机连接管理配置。

### 何时生效

Dashboard 和 `config show --live` 显示已保存的参数值。各进程可能在不同时间采用新值。可根据参数的 `edit_level` 判断生效方式。

| 生效方式 | 保存后的行为 |
| --- | --- |
| `dynamic` | 无需重启。各 Server 进程默认每 5 秒检查一次版本。刷新后，新请求和新派发的任务使用新值，进行中的请求和任务沿用原值。 |
| `static` | 每个使用该参数的进程重启后才会采用新值。共享参数变更后，需重启所有使用它的副本。 |
| `readonly` | 仅供查看，例如数据库类型和 Embedding Profile。 |

例如，将 `memory_max_workers` 从 4 调到 2 后，已经运行的 4 个 Worker 可以继续执行。运行数降到 2 以下时，调度器才会派发新的 Memory 任务。该上限按进程计算。

按名称查询静态参数时，可查看响应请求的进程是否需要重启。查询实例参数时，`--config-id` 须与该进程的标识一致。启用访问控制时，查看重启状态还需 `server.observe` 权限。

```bash
powercontext config show --live --name logging_level --config-id default
```

`pending_restart` 为 `true` 表示该进程仍需重启，为 `false` 表示无需为这项变更重启。字段缺失或为 `null` 时，无法据此判断。其他副本的状态需分别确认。

## 部署方系统提示词

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_SYSTEM_PROMPTS` | `{}` | JSON 对象，键为绑定标识符，每个条目包含正整数 `version` 和 `keys`。后者按支持的 Prompt key 提供替换用的默认指导 |

JSON 示例与 Scope 绑定步骤见[部署方系统提示词](../workflows/manage-prompts.md#部署方系统提示词)。

## Atomic Memory

创建、搜索、四态与恢复示例见[使用 Atomic Memory](../workflows/atomic-memory.md)；已有库升级步骤见[停服迁移](atomic-memory-migration.md)。

恢复预览采用显式共享签名密钥，所有生成或校验 token 的进程须配置相同的 secret 与 key ID：

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PREVIEW_SIGNING_SECRET` | 未设置 | 至少 32 字符的机密；未设置时预览与 token 校验返回 `422 invalid_preview`，直接恢复仍可用 |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PREVIEW_SIGNING_KEY_ID` | `atomic-memory-v1` | 当前密钥标识（1–128 字符）；部署仅加载此单把密钥 |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PREVIEW_TTL_SECONDS` | `300` | 预览有效期（1–3600 秒） |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_RESTORE_RETRY_BUDGET` | `3` | 无 token 恢复遇 `atomic_memory_changed` 后的重读重试次数（0–10） |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_RELATED_MODE` | `auto` | Source 抽取的相关记忆召回模式：`auto`、`fts`、`vector` 或 `hybrid`（`auto` 无 profile 时选 `fts`，有 profile 时选 `hybrid`） |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_RELATED_MAX_DISTANCE` | `1.0` | 相关记忆向量枚举与同窗口先前候选的最大精确 L2 距离（非负） |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_RELATED_FTS_FALLBACK` | `false` | 查询向量不可用、profile 不匹配或向量索引不完整时，显式允许相关召回改用全文枚举 |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_COMPARISON_BATCH_SIZE` | `20` | 每次相关记忆判断最多比较的对象数（正整数，不截断总候选） |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_INPUT_TOKENS_LIMIT` | `64000` | 单次抽取或判断输入的估算 token 上限（含指令与完整输入，正整数） |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE` | `per_candidate` | Source 窗口处理方式：`per_candidate` 先抽取再逐条比较；`one_pass` 在单段对话内先列记忆再一次性给出操作（超预算窗口自动改用 `per_candidate`） |

- **签名与并发恢复**：未配置 secret 时不会生成随机密钥；更换 secret 或 key ID 后旧 token 失效，须重新预览。带 token 恢复遇变更返回 `preview_stale`，重试预算不覆盖提交结果未知的连接故障。
- **相关记忆召回与分批**：Source 处理枚举满足权限、标签与检索条件的全部相关 active 记忆（词法相关性同时衡量候选覆盖与记忆自身覆盖，便于长候选命中短记忆）。比较输入过大时自动缩小单批直至全部处理完；单对象或完整抽取输入仍超预算时窗口失败，不推进 cursor。
- **MemoryWriteGate 隐私边界**：采用自动降级放行（fail-open）策略，仅裁决写入而不修改权威历史。决策请求发往托管后端时，必须同时配置 `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_PRIVACY_BOUNDARY=hosted_redacted` 与 `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_SANITIZER=known_secrets`（默认 `none`，未选 sanitizer 配置 `hosted_redacted` 会在校验阶段报错）。内置 sanitizer 覆盖已知环境变量、Codex 凭据与有限供应商前缀。
- 单个 Artifact 的**标签数量上限** `tag_max_per_artifact` 默认为 32，最高 256。读写超 32 个标签需使用当前契约客户端。查询标签上限 `tag_max_query_labels` 默认为 16，最高 64。两项均为共享静态参数，修改后需重启相关进程。超上限时按确定性顺序截断并正常提交（顺序见[标签规则与存储](../workflows/manage-artifact-tags.md#标签规则与存储)）。旧 `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_ACTIVE_ENTRIES`、`POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_MANIFEST_*` 与 `POWERCONTEXT_SERVER_RUNTIME_MEMORY_COMPACTION_*` 仍可解析，但不约束 Atomic Memory。

## 用户数据

通过 `POWERCONTEXT_HOME` 可覆盖 Server 默认数据目录：

```bash
export POWERCONTEXT_HOME=/srv/powercontext
```

未设置时各平台默认目录如下：

- **Linux**：`$XDG_DATA_HOME/powercontext`（未设置时为 `~/.local/share/powercontext`）
- **macOS**：`~/Library/Application Support/powercontext`
- **Windows**：`%LOCALAPPDATA%\powercontext`

默认 SQLite 数据库为该目录下的 `powercontext.db`，后台处理器的意图与调度检查点存于同一库中（已有部署须先完成[停机迁移](artifact-processing-migration.md)）。

- **SQLite 版本下限**：要求 `sqlite3.sqlite_version` ≥ **3.38.0**，并启用 FTS5、JSON 函数与 `sqlite-vec`（见[Memory 设计](../../rfcs/0014_memory_layer_design.md#sqlite-adapter)），旧版本将在初始化或写入前被拒绝。

## Server

Server 环境变量统一使用 `POWERCONTEXT_SERVER_` 前缀。

### 环境变量参考表

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_CONFIG_ID` | `default` | 选择当前进程使用的[实例配置](#首次启动和多副本部署) |
| `POWERCONTEXT_SERVER_HTTP_HOST` | `127.0.0.1` | TCP 监听地址；设置 `POWERCONTEXT_SERVER_HTTP_UDS` 时忽略 |
| `POWERCONTEXT_SERVER_HTTP_PORT` | `8000` | TCP 监听端口；设置 `POWERCONTEXT_SERVER_HTTP_UDS` 时忽略；向导首次配置建议使用 `17429` |
| `POWERCONTEXT_SERVER_HTTP_UDS` | 未设置 | Linux/macOS 的 HTTP Unix socket 绝对路径（不含 `..` 或 NUL，按文件系统编码不超过 103 字节）；启用后不创建 TCP 监听器 |
| `POWERCONTEXT_SERVER_HTTP_UDS_EXTERNAL_SCHEME` | 未设置 | 私有 UDS 上可信代理的外部协议（`http` 或 `https`），须与 `POWERCONTEXT_SERVER_HTTP_UDS` 同配 |
| `POWERCONTEXT_SERVER_HTTP_MAX_REQUEST_BODY_BYTES` | `16777216` | 解析前允许的外部 HTTP 请求体字节上限（含分块上传），正整数 |
| `POWERCONTEXT_SERVER_HTTP_MAX_CONCURRENT_REQUESTS` | `64` | 每进程并发外部 HTTP 请求上限（含流式响应），正整数 |
| `POWERCONTEXT_SERVER_PLUGINS_DIR` | 未设置 | 插件目录，每个子目录为一个插件；见[编写插件](../develop/plugins.md) |
| `POWERCONTEXT_SERVER_PLUGINS_RESCAN_SECONDS` | `60` | 插件目录扫描间隔秒数；`0` 表示仅启动时加载 |
| `POWERCONTEXT_SERVER_PLUGIN_API_MAX_BODY_BYTES` | `33554432` | 插件转发接口（`/v1/plugins/{name}/api/...` 及 Dashboard 插件页）的请求体与响应体上限 |
| `POWERCONTEXT_SERVER_PLUGIN_HOST_PROCESSES` | `{}` | 按插件名覆盖宿主进程上限的 JSON 对象，例如 `{"knowledge-base": 4}` |
| `POWERCONTEXT_SERVER_PLUGIN_TOTAL_HOST_PROCESSES` | 未设置 | 每 Server 进程内所有插件宿主进程总数上限（每插件首个常驻进程不计入） |
| `POWERCONTEXT_SERVER_SOURCE_CONTENT_MAX_CHARS` | `200000` | 单条 Content Source 写入字符上限（`1`–`1000000`），通过 `GET /v1/source-limits` 返回；调低后不影响已存读取，但可能拒绝按 20 万准备的内置集成写入 |
| `POWERCONTEXT_SERVER_WORKSPACE` | Server 启动目录 | 本机项目级 Agent Skill 目录的解析根目录 |
| `POWERCONTEXT_SERVER_MCP_ENABLED` | `true` | 启用 Streamable HTTP MCP |
| `POWERCONTEXT_SERVER_MCP_PATH` | `/mcp` | MCP 挂载路径 |
| `POWERCONTEXT_SERVER_DASHBOARD_ENABLED` | `false` | 个人与演示 Dashboard；`disabled` 模式免 token，`enforced` 模式需静态 Bearer token |
| `POWERCONTEXT_SERVER_AUTH_ENABLED` | `false` | 旧静态 Bearer 兼容开关；`true` 映射为 `POWERCONTEXT_SERVER_ACCESS_MODE=enforced` 并要求 `POWERCONTEXT_SERVER_AUTH_TOKEN` |
| `POWERCONTEXT_SERVER_AUTH_TOKEN` | 未设置 | 静态 Bearer token；未注入认证 Provider 时映射为内置管理员 |
| `POWERCONTEXT_SERVER_ACCESS_MODE` | `disabled` | 正式 Access 开关：`disabled` 或 `enforced` |
| `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID` | `powercontext` | `server` Access Resource 使用的稳定部署标识 |
| `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID` | 未设置 | 多用户 `enforced` 部署中供定时任务使用的 service Principal |
| `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_DESCRIPTION` | 未设置 | 定时 service Principal 的展示描述 |
| `POWERCONTEXT_SERVER_PUBLIC_URL` | 未设置 | 远端技能注册引导的可达基础地址，默认要求 HTTPS |
| `POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP` | `false` | 显式允许远端技能接收端接口与注册引导使用明文 HTTP |
| `POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK` | `false` | 鉴权关闭时显式允许绑定非回环地址 |
| `POWERCONTEXT_SERVER_HANDOFF_REPORT_ENABLED` | `true` | 启用 Handoff Report 及对应 API 路由 |
| `POWERCONTEXT_SERVER_LOGGING_LEVEL` | `INFO` | 运行日志级别 |
| `POWERCONTEXT_SERVER_LOGGING_FORMAT` | `console` | 日志格式：`console` 或 `json` |
| `POWERCONTEXT_SERVER_LOGGING_ACCESS` | `true` | 记录外部 HTTP 与逻辑 MCP 请求完成事件 |
| `POWERCONTEXT_SERVER_LOGGING_FILE` | `false` | 写入托管文件替代 stdout；macOS/Windows 个人服务默认开启 |
| `POWERCONTEXT_SERVER_LOGGING_DIRECTORY` | 用户数据目录下的 `logs/` | 托管日志目录；显式指定且 `POWERCONTEXT_SERVER_LOGGING_FILE=false` 时额外写出进程 JSON 日志 |
| `POWERCONTEXT_SERVER_LOGGING_MAX_BYTES` | `20971520` | 日志轮替大小阈值（正数） |
| `POWERCONTEXT_SERVER_LOGGING_BACKUP_COUNT` | `10` | 每活动文件最多保留归档数（至少为 1） |
| `POWERCONTEXT_SERVER_LOGGING_COMPRESSION` | `gzip` | 归档压缩方式：`gzip` 或 `none` |
| `POWERCONTEXT_SERVER_METRICS_ENABLED` | `true` | 在 `/metrics` 输出 Prometheus 指标 |
| `POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT` | `8001` | `background` 角色基础设施监听端口（随 metrics 开关启停） |
| `POWERCONTEXT_SERVER_TRACING_ENABLED` | `false` | 启用 Span 录制与 OTLP 导出 |
| `POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET` | 本地持久化密钥 | 签名 REST 分页 cursor 的共享密钥（至少 32 字节） |
| `POWERCONTEXT_SERVER_DATABASE_KIND` | `sqlite` | 存储后端：`sqlite`、`seekdb` 或 `oceanbase` |
| `POWERCONTEXT_SERVER_DATABASE_URL` | 用户数据目录下的 SQLite 文件 | SQLite 或 OceanBase 的 SQLAlchemy 异步 URL（seekdb 不设） |
| `POWERCONTEXT_SERVER_DATABASE_PATH` | 用户数据目录下的 `seekdb` 目录 | 嵌入式 seekdb 目录路径（仅 `POWERCONTEXT_SERVER_DATABASE_KIND=seekdb`） |
| `POWERCONTEXT_SERVER_DATABASE_DATABASE` | `powercontext` | seekDB 数据库名；已有旧数据显式设为 `test` |
| `POWERCONTEXT_SERVER_DATABASE_POOL_SIZE` | `32` | 每个 OceanBase 或 seekDB 引擎可保留并复用的最大连接数（正整数） |
| `POWERCONTEXT_SERVER_DATABASE_MAX_OVERFLOW` | `0` | 连接池满时，每个引擎可额外创建的最大连接数（非负整数） |
| `POWERCONTEXT_SERVER_DATABASE_POOL_TIMEOUT` | `30` | OceanBase 或 seekDB 的所有连接都被占用时，等待空闲连接的秒数（有限正数，可用小数） |
| `POWERCONTEXT_SERVER_DATABASE_BUSY_TIMEOUT_MS` | `5000` | 业务连接等待 SQLite 写锁的毫秒数（与用量记账预算独立） |
| `POWERCONTEXT_SERVER_RUNTIME_SCOPE_CACHE_SIZE` | `128` | 非活动 scope composition 缓存上限 |
| `POWERCONTEXT_SERVER_RUNTIME_SOURCE_WINDOW_LIMIT` | `100` | 单次处理的 Source 位置上限（Memory 超时自动缩窗） |
| `POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_PER_ARTIFACT` | `32` | 单 Artifact 标签上限（`1`–`256`） |
| `POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_QUERY_LABELS` | `16` | 单次标签查询/过滤上限（`1`–`64`） |
| `POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES` | `8` | 显式 `assembly.sections[].limit` 之和上限（正整数） |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_EXTRACTION_PROFILE` | `coding` | Memory 抽取策略：`coding` 或 `conversation` |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_ENABLED` | `false` | 粗召回后启用 listwise LLM rerank |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_CANDIDATE_LIMIT` | `30` | 传给 reranker 的粗排候选池大小 |
| `POWERCONTEXT_SERVER_RUNTIME_DECISION_ASSISTANCE_ENABLED` | `false` | 启用决策模型辅助（需配置决策模型或 generation 模型） |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_ENABLED` | `false` | 启用自动降级放行的 Memory 写入决策门控 |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_HOLD_ON` | `yes` | 表示证据不足的决策结果：`yes` 或 `no` |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_THRESHOLD` | 未设置 | 可选 `0`–`1` 置信度阈值 |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_PRIVACY_BOUNDARY` | `no_external_call` | 决策出口边界：`no_external_call` 或 `hosted_redacted` |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_SANITIZER` | `none` | `hosted_redacted` 必配；设为 `known_secrets` 启用内置脱敏器 |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_ACTIVE_ENTRIES` | `5000` | 旧集合配置（保留解析，不限制 Atomic Memory） |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_MANIFEST_ENTRIES` | `10000` | 旧集合配置（保留解析） |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_MANIFEST_BYTES` | `4194304` | 旧集合配置（保留解析） |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_COMPACTION_ENABLED` | `false` | 旧集合配置（Atomic Runtime 无 compact） |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_COMPACTION_MIN_TOMBSTONE_REVISIONS` | `10` | 旧集合配置（Atomic Runtime 无 compact） |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_HISTORY_REVISIONS` | `100` | Runtime 读取的 Memory 历史 Revision 上限 |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ENABLED` | `false` | 启用可选召回充分性门控 |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MAX_ROUNDS` | `2` | 首轮召回后最多追加搜索轮数（`0`–`2`，`0` 仅评估） |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MIN_CANDIDATES` | `2` | 判定充分的最少候选数 |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MIN_TOP_SCORE` | `0.35` | 判定充分的最优候选分数下限 |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MIN_TOP_GAP` | `0.02` | 各评分家族内“最优分减均值”的最小差值 |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MIN_LEXICAL_OVERLAP` | `0.5` | 判定充分的词法覆盖率下限 |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ROUND1_MIN_SEMANTIC_SIMILARITY` | `0.15` | 第 1 轮追加搜索语义相似度下限（不高于首轮 `0.3`） |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ROUND2_MIN_SEMANTIC_SIMILARITY` | `0.10` | 第 2 轮追加搜索语义相似度下限（不高于第 1 轮） |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ALLOW_WITH_RERANK` | `false` | 启用 rerank 后是否仍允许追加搜索 |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_FTS_WEIGHT` | `1.0` | hybrid Atomic/Topic RRF 中 FTS 权重（`0` 排除仅 FTS 命中） |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_VECTOR_WEIGHT` | `1.0` | hybrid Atomic/Topic RRF 中 vector 权重（`0` 排除仅 vector 命中） |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_EMBEDDING_TIMEOUT_SECONDS` | `0.5` | 单次上下文准备等待查询 embedding 的共享总预算（上限 `60` 秒）；超时记 `embedding_fallback` 并改用词法匹配，应小于宿主 prepare 超时 |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_SCHEDULE_SECONDS` | 未设置 | Memory 自动准入间隔（兼容别名 `POWERCONTEXT_SERVER_RUNTIME_SCHEDULE_SECONDS`） |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SCHEDULE_SECONDS` | 未设置 | Topic Memory 自动准入间隔 |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SOURCE_WINDOW_LIMIT` | `10` | 单 Topic Window 的 Source 数量上限（硬上限 `100`） |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_MAX_CANDIDATES` | `20` | 历史 Topic 候选上限 |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_RRF_THRESHOLD` | `70` | 归一化到 `0..100` 的 RRF 接受阈值 |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_MIN_CANDIDATES` | `5` | 历史召回保底数量 |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_MAX_WORKERS` | `10` | Topic 独立 Worker 额度（兼容别名 `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_MAX_WORKERS`） |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_GENERATION_CONCURRENCY` | `1` | 单个 Topic Worker 内并发生成请求上限（`1..64`）。默认为 `1`，确保 `TOPIC_MEMORY_MAX_WORKERS` 直接限定后台模型请求并发；调高后最多同时发起 `TOPIC_MEMORY_MAX_WORKERS × TOPIC_MEMORY_GENERATION_CONCURRENCY` 个 Topic 生成请求 |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_WORKER_TIMEOUT_SECONDS` | `600` | Topic Scope 调用总超时（兼容别名 `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_WORKER_TIMEOUT_SECONDS`） |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_ROLE` | `all` | 进程角色：`all`、`api` 或 `background`（见[部署形态](#部署形态)） |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE` | `global` | `global` 共用一条 Lease；`dedicated` 每 Family 独立 Lease |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES` | 根据模型推导 | JSON Family 列表；API 端可无模型凭据声明能力 |
| `POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE` | `false` | 仅在 Linux 上生效。启用后，符合条件的内置 Worker 进程在绑定、制品类型和 Supervisor 组均相同时最多处理 128 个任务。其他平台仍为每个任务启动新进程。Worker 并发上限不变。开启 Server 链路追踪后仍可复用进程，每个任务单独采集追踪上下文。 |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS` | `1` | Memory 独立 Worker 额度 |
| `POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_MAX_WORKERS` | `1` | Experience 独立 Worker 额度 |
| `POWERCONTEXT_SERVER_RUNTIME_SKILL_MAX_WORKERS` | `1` | Skill Worker 并发额度（用于 Dream 派生） |
| `POWERCONTEXT_SERVER_RUNTIME_SKILL_WORKER_TIMEOUT_SECONDS` | `600` | Skill Scope 调用总超时 |
| `POWERCONTEXT_SERVER_RUNTIME_DREAM_ENABLED` | `true` | 接受已声明 Experience/Skill Family 的显式 Dream 请求 |
| `POWERCONTEXT_SERVER_RUNTIME_DREAM_MAX_PENDING_PER_SCOPE` | `32` | 同 Scope 排队与执行中的 DreamRun 总上限 |
| `POWERCONTEXT_SERVER_RUNTIME_DREAM_BUDGET` | `{}` | JSON 预算（收紧证据上限、最多 2 次模型调用与 120 秒总时长） |
| `POWERCONTEXT_SERVER_RUNTIME_GENERATION_CONCURRENCY` | `4` | Runtime 前台同步生成并发上限 |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_WORKERS` | `4` | Profile 独立 Worker 额度（别名 `POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_CONCURRENCY`） |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WORKER_TIMEOUT_SECONDS` | `600` | Memory Scope 总超时 |
| `POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_WORKER_TIMEOUT_SECONDS` | `600` | Experience Scope 总超时 |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_WORKER_TIMEOUT_SECONDS` | `600` | Profile Scope 总超时 |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE` | `memory` | 处理队列的实现。`memory`：队列在持有 Lease 的进程内，只有该进程运行 Worker；`database`：队列是数据库表，每个后台进程都从中取出并运行 Worker；`redis`：同上，队列放在 Redis 中（见[多进程处理](#多进程处理)） |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL` | 未设置 | `redis` 队列的 Redis 地址，例如 `redis://:<password>@redis.internal:6379/0`，TLS 连接用 `rediss://`。队列为 `redis` 时必填 |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SCAN_INTERVAL_SECONDS` | `1` | Leader 两次扫描待处理 Scope 之间的秒数 |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_POP_INTERVAL_SECONDS` | `1` | 节点两次从处理队列取出之间的秒数；本地有 Worker 结束时立即取出 |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_LIMIT` | `100` | 每个制品的处理队列长度上限；达到上限时暂停放入，下次扫描继续 |
| `POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_SCHEDULE_SECONDS` | 未设置 | Experience 自动准入间隔 |
| `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_QUEUE_CAPACITY` | `256` | 每 Runtime 排队用量记录上限（不含在写批次） |
| `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_WRITE_TIMEOUT_SECONDS` | `1` | 单批次用量写入总预算秒数 |
| `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_FLUSH_TIMEOUT_SECONDS` | `0.5` | 统计读取与显式 flush 等待本进程用量的上限秒数 |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_TOKEN_QUEUE_CAPACITY` | `256` | 每 Runtime 排队召回 token 任务上限（不含处理中的一批，每批最多 128 个；超限丢弃并记诊断日志） |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_TOKEN_WRITE_TIMEOUT_SECONDS` | `1` | 每批召回 token 任务的写入预算（证据读取有同长独立预算；预算用尽时最多丢弃一个任务，其余任务重新计时；提交可能已生效的写入不再重试） |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_TOKEN_FLUSH_TIMEOUT_SECONDS` | `0.5` | 统计读取等待本进程已收召回 token 任务的有界时长（普通请求不等待） |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL` | 未设置 | 抽取、生成、Handoff 与 rerank 共用的 Pydantic AI 模型 |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL` | provider 默认值 | 自定义 generation provider base URL |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS` | `{}` | generation 静态 header JSON 对象（值按 secret 处理） |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS` | `{}` | Pydantic AI generation model settings JSON 对象 |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_TIMEOUT_SECONDS` | `30` | 单次结构化 generation 超时秒数 |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MAX_REQUESTS` | `2` | 单次结构化 generation 最大 provider 请求数（含重试） |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_STREAMING` | `disabled` | `auto` 时对 `anthropic`/`openai`/`openai-chat`/`openai-responses` 前缀启用流式本地聚合；`disabled` 全走非流式 |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_STREAM_IDLE_TIMEOUT_SECONDS` | `60` | 流式聚合最大空闲秒数（含首事件与事件间隔，心跳不重置） |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_CONTEXT_WINDOW_TOKENS` | `125000` | Topic 处理预算使用的 generation 模型上下文窗口 |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_REQUEST_BUDGET` | `{}` | 部署级生成请求预算 JSON 对象（`context_semantics`、`input_tokens_limit`、`output_tokens_limit`、`output_reserve_tokens`、`safety_margin_ratio`、`safety_margin_tokens`、`estimator_id`、`estimator_version`；未设时按窗口 125000、输出预留 4096、安全余量 5% 推导，窗口由 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_CONTEXT_WINDOW_TOKENS` 声明） |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_OPERATION_BUDGETS` | `{}` | 逐 operation 生成预算 JSON 对象（键须为已注册 operation，可设 `input_tokens_limit`、`output_tokens_limit`、`max_requests`、`timeout_seconds`，仅可收窄部署上限） |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_CONTEXT_WINDOW_TOKENS` | 未设置 | 独立 decision 端点上下文窗口（正整数；须与 `POWERCONTEXT_SERVER_INFERENCE_DECISION_REQUEST_BUDGET` 同配并配置 `POWERCONTEXT_SERVER_INFERENCE_DECISION_MODEL`） |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_REQUEST_BUDGET` | 未设置 | 独立 decision 端点容量 JSON 对象（字段同 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_REQUEST_BUDGET`；设置后 `memory.write-gate` 按该容量准入） |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_CONTEXT_WINDOW_TOKENS` | 未设置 | 独立 rerank 端点上下文窗口（正整数；须与 `POWERCONTEXT_SERVER_INFERENCE_RERANK_REQUEST_BUDGET` 同配并配置 `POWERCONTEXT_SERVER_INFERENCE_RERANK_MODEL`） |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_REQUEST_BUDGET` | 未设置 | 独立 rerank 端点容量 JSON 对象（设置后 `memory.rerank` 的 demonstration 生成按该容量准入） |
| `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL` | 未设置 | 同主机网关 base URL；复用网关缓存前缀抽取 Atomic Memory，失败时改用普通抽取（需 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL`）。见[复用缓存前缀抽取记忆](deploy-server.md#复用缓存前缀抽取记忆) |
| `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_CACHED_INPUT_RATIO` | `0.1` | 命中缓存输入 token 相对未命中的价格比（`0 < r <= 1`），仅更便宜时复用 |
| `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS` | `{}` | 发往网关的静态 header JSON 对象（如 `Authorization`，值为 secret） |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL` | 未设置 | Pydantic AI embedding 模型（须同时设置 profile ID 与 dimension） |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL` | provider 默认值 | 自定义 OpenAI 兼容 embeddings base URL |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_HEADERS` | `{}` | embedding 静态 header JSON 对象（值为 secret） |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL_SETTINGS` | `{}` | Pydantic AI embedding settings JSON 对象 |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID` | 未设置 | 向量索引的模型、维度与归一化稳定标识 |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION` | 未设置 | 持久化校验的正整数输出维度（默认作为 `dimensions` 参数发送） |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_SEND_DIMENSIONS` | `true` | 请求是否携带 `dimensions`；固定维度模型（如硅基流动 `BAAI/bge-m3`）设为 `false` |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_NORMALIZATION` | `unit` | 向量归一化：`unit` 或 `none` |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_TIMEOUT_SECONDS` | `30` | 单次 embedding 请求超时秒数 |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BATCH_SIZE` | `10` | 单次 embedding 最多发送文本条数 |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_INPUT_TOKENS_PER_TEXT_LIMIT` | 未设置 | 单条文本的估算 token 上限（超限在发出任何请求前拒绝）。查询超限时，上下文准备和默认检索改用文本检索 |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_INPUT_TOKENS_PER_BATCH_LIMIT` | 未设置 | 单次 embedding 请求整批文本的估算 token 上限（adapter 按该上限切分连续输入，单条超限在发出任何请求前拒绝） |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_ESTIMATOR` | `character:weighted` | embedding 预算使用的估算器身份（未知身份在启动期拒绝） |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_MODEL` | generation model | LLM rerank 可选独立模型 |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_BASE_URL` | 继承或默认 | 自定义 reranker base URL |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_HEADERS` | `{}` | reranker 静态 header JSON 对象（值为 secret） |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_MODEL_SETTINGS` | `{}` | reranker settings JSON 对象 |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_TIMEOUT_SECONDS` | generation 超时 | LLM reranker 超时秒数 |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_MAX_REQUESTS` | generation 上限 | 单次 rerank 最大模型请求数 |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_MODEL` | generation model | 决策辅助与 Memory 写入门控可选独立模型 |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_BASE_URL` | 继承或默认 | 自定义决策模型 base URL（须同配 `POWERCONTEXT_SERVER_INFERENCE_DECISION_MODEL`） |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_HEADERS` | `{}` | 决策模型静态 header JSON 对象（未设独立模型时继承 generation） |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_MODEL_SETTINGS` | `{}` | 决策模型 settings JSON 对象（未设独立模型时与 generation 合并） |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_TIMEOUT_SECONDS` | generation 超时 | 单次决策操作超时秒数 |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_MAX_REQUESTS` | generation 上限 | 单次决策最大请求数（含校验重试，不含 SDK HTTP 重试） |
| `POWERCONTEXT_SERVER_EXTERNAL_SKILLS` | 自动生成本机项目 target | 覆盖默认的 host identity 与显式 Agent Skill targets JSON 对象 |

### HTTP 并发、请求体上限与 MCP

- **并发准入**：每进程默认接纳 64 个并发外部 HTTP 请求（含 REST、MCP、Dashboard、健康检查与流式响应），满载立即返回 `503`（`server_overloaded`）与 `Retry-After: 1`，不排队也不读请求体；进程内可信 MCP 转发不重复计数。
- **请求体上限**：解析前按实际接收字节限流（默认 16 MiB，含分块上传），超限返回 `413`（`request_too_large`）并立即停止读取。默认值可容纳 5 MiB Skill archive 的 base64 编码及 JSON 封装；按内存评估配额（64 × 16 MiB 仅缓冲即占 1 GiB）。Dashboard 登录取配置值与 32 KiB 较小者；远端 Skill 注册仅允许 `POST`、要求 HTTPS 或回环地址（除非开启 `POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP`），请求体上限取配置值与 8 KiB 较小者；远端 Skill reconciliation、Receipt 与包下载在读请求体前校验 Receiver 凭据。来源速率配额与跨进程总额度由反向代理控制。
- **无状态 MCP**：MCP 采用 stateless Streamable HTTP，每次工具调用沿用当前请求认证身份，不发放传输 Session ID，也不保留跨请求 SSE 会话；从旧 stateful Server 升级后重新连接客户端即可。

### 召回权重、充分性门控与 Embedding 超时

- **召回通道权重**：仅作用于 hybrid 融合（单通道搜索不变，请求显式传入 `fusion` 时覆盖部署权重）。同比例缩放不改结果，设为 `0` 从融合中排除该通道（不关闭底层检索与 embedding 计算）；非零归一化权重不得低于 IEEE 754 binary64 最小正规数（`2.2250738585072014e-308`）。调高 FTS 权重可能影响 `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_RRF_THRESHOLD`（默认 `70`）选出的历史 Topic 集合。
- **召回充分性门控**：默认关闭。开启后在 `prepare_context` 评估首轮候选数、来源覆盖、最优分与词法覆盖，不足时最多追加两轮并放宽语义相似度下限（第 1、2 轮须严格递减，复用已生成查询向量）。关系型 Runtime 将观测累计至内部表 `pc_recall_effort_daily`（主键 `(scope_id, usage_date, policy_id, assessment)`，UTC 日期，不含查询或正文），在 `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_WRITE_TIMEOUT_SECONDS` 内尝试写入一次，失败不影响返回结果。
- **查询 Embedding 共享预算**：`POWERCONTEXT_SERVER_RUNTIME_RECALL_EMBEDDING_TIMEOUT_SECONDS`（默认 `0.5` 秒）由同一上下文准备内所有 Scope/reference 的 Atomic 与 Topic 检索共享，仅计算等待 embedding 的耗时；预算耗尽时记 `memory.search.embedding_fallback` 或 `topic_memory.search.embedding_fallback`，后续检索复用已有向量或改用词法匹配。请将其设为小于宿主超时（Cindy hook 1.3s / OpenClaw 2.5s / Kimi Code·ZCode·DSH 单次 3s、总预算 4s）。

### 模型用量记账与锁超时

- **异步有界记账**：每 Runtime 持有有界队列（默认 256 条），接收无 I/O，后台消费者每批最多合并 32 条在独立事务写入（按 Scope、日期、purpose、operation 累加）；队满或写库失败仅记诊断日志，不阻断业务请求。OceanBase 首次事务使用完整写入预算，SQLite 确认回滚后可在剩余预算内重试。
- **读取与关闭排空**：普通请求不等待落库；统计查询按 `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_FLUSH_TIMEOUT_SECONDS` 等待本进程已收记录（不排空其他 Server 副本）；关闭时先停生产者，留出一个写入加一个 flush 预算排空。SQLite 业务写入若遇锁竞争报 `database is locked`，请调大 `POWERCONTEXT_SERVER_DATABASE_BUSY_TIMEOUT_MS`。

### Topic 处理额度与模型参数白名单

- **持久化 Window 额度**：Topic Worker 对未推进 Cursor 强制执行跨重试总预算：最多 **3 次尝试**、**512 次预留 provider 请求**、**64,000,000 估算 token 容量单位**；单 Window 规范证据上限 4,194,304 字符。并发 replace/Dream 导致的 `head_conflict` 不计入尝试次数，但仍计入请求与 token 预算（最终停在 `window_provider_budget_exceeded`）。耗尽后保留现场，flush 与重启不重置，运维可查 `pc_topic_memory_work_budgets` 排查。
- **允许的模型参数与 Provider**：Topic 禁用 SDK transport 重试与自动 continuation。支持的前缀为 `openai`、`openai-chat`、`openai-responses`、`anthropic`、`azure`、`azure-responses`、`deepseek`、`openrouter` 与本地 `test`。
  - **Generation 允许标量**：`max_tokens`、`temperature`、`top_p`、`top_k`、`seed`、`presence_penalty`、`frequency_penalty`、`timeout`、`openai_reasoning_effort`、`openai_text_verbosity`、`service_tier`、`openai_service_tier`、`anthropic_service_tier`、`anthropic_effort`。
  - **`openai-chat` 例外**：`extra_body` 仅允许 `{"chat_template_kwargs":{"enable_thinking":false}}`（严格布尔值，无额外字段）；其余 `extra_body`、background、隐藏历史与 native tools 会使 Topic 不可用（配置自动调度时启动失败）。
  - **Embedding 允许参数**：`dimensions`、`truncate`。

### Unix Domain Socket 与 Cursor 签名

- **UDS 监听**：可通过 `HttpConfig.uds`、`POWERCONTEXT_SERVER_HTTP_UDS`、`server run --uds` 或 `POWERCONTEXT_SERVER_HTTP='{"uds":"..."}'` 启用（扁平变量优先于 JSON，CLI 优先于环境文件，已选 UDS 时传入 `--host`/`--port` 会报错）。仅支持 `all` 与 `api` 角色（后者需 OceanBase），不支持 `background` 或个人服务/Desktop 管理。目录权限与客户端示例见[监听 Unix domain socket](deploy-server.md#监听-unix-domain-socket)。
- **Cursor 签名密钥**：未配置 `POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET` 时，文件 SQLite 在库旁生成受限密钥文件，其他持久后端存于用户数据目录，内存 SQLite 使用进程内密钥。多副本部署须为全部副本配置相同的密钥。

### 鉴权、Access Control 与安全传输

- **统一开关与 Provider**：`POWERCONTEXT_SERVER_ACCESS_MODE` 为唯一正式开关（`disabled` 或 `enforced`，远程与多用户部署必选 `enforced`）。Authentication 通过 `create_server_app(authentication_provider=...)` 注入，Authorization 默认内置并可通过 `access_control=...` 替换；未注入认证 Provider 时仅接受 `POWERCONTEXT_SERVER_AUTH_TOKEN` 作为静态 Bearer 兼容认证（映射至单一 `server-token` 管理员 Principal）。`/v1/access/me` 返回资源类型与能力配置；Managed Skill 导出/安装复用逻辑 Skill 的 `artifact.read`。
- **内置外部 Authorization 适配器**：
  - `CasbinAuthorizationProvider`：基于嵌入式 Casbin 与 canonical Binding Store，同时作为 decision provider 与 `relationships`，支持 point/batch check、安全资源过滤、过期与 CAS。
  - `AuthZenAuthorizationProvider`：对接 OpenID AuthZEN 1.0 `evaluation`/`evaluations` 的只读决策适配器，配置 `multi_requirement_check=true`、`relationship_management=false`、`safe_resource_filtering=false`（仅接受 HTTPS 或回环 HTTP，拒绝 URL 内嵌凭据）。
- **后台与 Dream 权限**：后台处理优先使用 `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID`（缺省回退静态 Principal），须对目标 Scope 具备 `scope.contribute` 及现有 Artifact 写权限；`enforced` 启用后台时要求认证/授权 Provider 可在子进程重建。Dream 在 Worker 内重建原请求者权限，Candidate 归属仍为原请求者。自定义 Source Registry 须为启用 Family 提供自定义 binding 或设 `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES=[]`。
- **明文 HTTP 与远端 Skill 例外**：TCP 明文 HTTP 仅在回环地址（`localhost`、`::1`、`127.0.0.0/8`）受信任；绑定非回环且未开鉴权时须显式设置 `POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK=true`。Python Client/CLI 遵循相同规则（UDS/ASGI 等安全传输标签须显式传入 `http_client` 并设 `trust_transport_security=True`）。受保护内网测试远端 Skill 时须双端开启明文例外（切勿用于公网）：

```bash
export POWERCONTEXT_SERVER_HTTP_HOST=0.0.0.0
export POWERCONTEXT_SERVER_PUBLIC_URL=http://powercontext.internal.example:8765
export POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP=true
export POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK=true
powercontext server run

# 在远端项目中：
powercontext --server-url http://powercontext.internal.example:8765 \
  skill remote-enroll --workspace "$PWD" --install-service --allow-insecure-http
```

安全的 Docker 与 TLS 部署见[部署 Server](deploy-server.md)。Handoff Report API 默认启用，用法见[使用 Handoff Report](../workflows/use-handoff-report.md)。

### 进程角色、Supervisor 与能力诊断

- **角色拆分与存储约束**：默认 `all` 启动统一 Artifact Processing Supervisor（覆盖 Memory、Topic Memory、Experience、Profile）。仅 OceanBase 支持拆分 `api` 与 `background` 进程并通过数据库 Lease 自动选主；SQLite 与嵌入式 seekDB 仅支持单进程 `all`，且 Topic Worker 必须使用文件 SQLite（不可用内存 SQLite）。API 与后台须保持 `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE` 与已注册 Family 一致，切换模式须执行[协调停机迁移](artifact-processing-migration.md)；同时配置的新旧别名值不同时启动失败。
- **失败重试与重启**：处理失败的 Scope 按退避重试，30 秒起，连续失败每次翻倍，30 分钟封顶；领域检查报告阻塞的 Scope 每 5 分钟重新检查一次，新请求不会缩短等待，只有人工处置（例如 Topic Memory 的管理员重试）和接受该 Scope 的 Dream 请求能提前解除阻塞。阻塞之前记录的失败在解除阻塞后保留失败次数和退避。失败次数和失败时间保存在该 Scope 的处理 intent 上，重启或更换 Leader 后退避继续有效，不会立即重试。Leader 按扫描间隔（默认每秒）扫描待处理的 Scope，没有待处理工作时也扫描；空闲时的扫描只有读取。
- **后台指标端口**：`background` 角色在 `POWERCONTEXT_SERVER_HTTP_HOST` 与 `POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT`（默认 `8001`）仅开放 `/metrics` 与公开 `/health/live`（指标语义见[日志、指标与 Tracing](observability.md)）。
- **`GET /v1/capabilities` 的 `extraction` 快照**：只读返回本地配置与观测（不查库、不调模型），`powercontext capabilities` 打印相同字段：
  - `configuration`：本地已装配模型/管道/Worker 时为 `configured`，否则 `unconfigured`（外部执行为 `unknown`）。
  - `background.location`：`local`、`external` 或 `none`；本地 Supervisor 的 `role`（`leader`/`standby`）与 `state`（`running`/`degraded`/`stopped`）独立。
  - `observation.since`：本次 Runtime 观察起点；`status` 为 `unverified` 或 `observed`，按 Scope 独立记录 `last_success_at` 与 `last_failure`（重启清空）。
  - `last_failure.stage`：`inference`、`flush`、`worker` 等观测边界；Worker 授权失败与未持久确认的 Worker 结果也报告为 `worker`，具体类别见 `code`（如 `access_denied`、`missing_durable_acknowledgement`）。

以下示例在首次启动时指定文件 SQLite 并启用定时提取。

```bash
export POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:////srv/powercontext/runtime.db
export POWERCONTEXT_SERVER_RUNTIME_SCHEDULE_SECONDS=30
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
powercontext server run
```

`OPENAI_API_KEY` 等凭据由对应推理 provider 从环境变量读取，请勿放入命令行参数、文档或 Memory。定时提取需同时配置 generation 模型与间隔；显式 Memory 写入不依赖这两项。

### 部署形态

同一部署的所有进程使用同一个数据库，每个进程有一个角色：`all`（默认）既提供 API 又运行后台处理，`api` 只提供 API，`background` 只运行后台处理。SQLite 和嵌入式 seekDB 只支持一个 `all` 进程；`oceanbase` 数据库类型（也用于连接独立 seekdb 服务器）支持任意数量、任意角色的进程。哪些进程运行 Worker 由处理队列决定：

| 形态 | 数据库类型 | 队列 | 运行 Worker 的进程 |
| --- | --- | --- | --- |
| 单进程 | 任意 | `memory`（默认） | 这个 `all` 进程 |
| 一主多备 | `oceanbase` | `memory`（默认） | 持有 Lease 的那个 `all` 或 `background` 进程；其余进程待命，它停止后由其中一个接手 |
| 共享队列：数据库表 | `oceanbase` | `database` | 每个 `all` 和 `background` 进程 |
| 共享队列：Redis | `oceanbase`，另需 Redis 服务 | `redis` | 每个 `all` 和 `background` 进程 |

上表按默认的 `global` Supervisor 模式说明。`dedicated` 模式下每个 Family 有自己的 Lease，使用 `memory` 队列时，每个 Family 的 Worker 运行在持有该 Family Lease 的进程中。

多个进程可以共用同一份环境文件，也可以各用一份。以下设置需要保持一致。

- **数据库**：`DATABASE_KIND=oceanbase` 和相同的 `DATABASE_URL`。首次启动前先准备数据库，并用这个文件运行 `server db-migrate`，见[使用 OceanBase](../get-started/install-and-run.md#使用-oceanbase)。
- 各进程的 **Supervisor 模式和处理 Family** 必须与数据库中登记的声明一致，否则启动失败。初始化后，各副本使用主库中保存的共享模型推导处理能力。若显式设置 `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES`，请为各副本指定相同的列表。修改模式或 Family 需要执行 [Processing 配置维护](database-migrations.md#processing-配置维护)。
- **Cursor 签名密钥**：设置 `CURSOR_SIGNING_SECRET`。不设置时每台主机各自生成密钥，一台主机上的进程签发的分页 cursor 会被其他主机上的进程拒绝。
- **队列**：`ARTIFACT_PROCESSING_QUEUE` 及其 Redis 地址只由 `all` 和 `background` 进程读取，这些进程必须使用相同的取值。

以下设置可以按进程指定。

- 使用 `POWERCONTEXT_SERVER_CONFIG_ID` 选择[实例配置](#首次启动和多副本部署)。不同标识可分别设置 Worker 并发上限等参数。
- **角色**：`server run --role all|api|background`，或 `ARTIFACT_PROCESSING_ROLE`。
- **端口（多个进程在同一主机上时）**：每个 `all` 或 `api` 进程监听各自的 `--port`（`HTTP_PORT`，默认 `8000`）。开启指标时，每个 `background` 进程在各自的 `METRICS_BACKGROUND_PORT`（默认 `8001`）上提供 `/metrics` 和 `/health/live`。

**单进程**：`powercontext server run` 以 `memory` 队列启动一个 `all` 进程，数据库是用户数据目录下的 SQLite。配置生成模型后才会运行后台处理。`oceanbase` 数据库也可以只运行一个进程。

**一主多备**：共用的环境文件：

```dotenv
POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase
POWERCONTEXT_SERVER_DATABASE_URL='mysql+aoceanbase://user%40tenant:encoded-password@host:2881/powercontext?charset=utf8mb4'
POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET='<至少 32 字节的随机密钥>'
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
# 另加 provider 的凭据，例如 OPENAI_API_KEY
```

在一台主机上启动一个 API 进程和两个后台进程：

```bash
powercontext server run --env-file deployment.env --role api --port 8000
POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT=8001 powercontext server run --env-file deployment.env --role background
POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT=8002 powercontext server run --env-file deployment.env --role background
```

进程环境变量优先于环境文件，所以两个后台进程各用一个端口。在负载均衡后面增加 `api` 进程可以提高请求处理能力；增加 `background` 进程只增加待命进程，不增加 Worker。

**共享队列：数据库表**：在环境文件中加一行，用同样的命令启动：

```dotenv
POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE=database
```

这时每个后台进程按各自的 `*_MAX_WORKERS` 运行 Worker，每增加一个后台进程，部署的 Worker 总数就相应增加。

**共享队列：Redis**：把 `database` 换成：

```dotenv
POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE=redis
POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL='redis://:<password>@redis.internal:6379/0'
```

运行 `all` 和 `background` 进程的环境都要安装 `redis` 可选依赖，Docker 镜像已包含。

在后三种形态之间切换时，停止全部 `all` 和 `background` 进程，再以新的队列启动，不需要数据库维护。共享队列的行为和调优见[多进程处理](#多进程处理)。在 Kubernetes 上，Helm Chart 在 OceanBase 上运行 `api` 和 `background` 两类 Pod，并用 `background.queue` 选择队列，见[在 Kubernetes 上部署](kubernetes.md)。

### 多进程处理

`POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE=database` 或 `redis` 让同一部署的每个 `all` 或 `background` 进程都运行 Worker。Leader 仍然只有一个，由它扫描待处理的 Scope 并放入队列，即数据库表 `pc_artifact_processing_queue`，或每个 binding 一个的 Redis 有序集合；每个后台进程按取出间隔从队列取出，在该 Scope 的处理 intent 上登记后启动 Worker。一个 Scope 同一时间只由一个进程处理。

- **所有后台进程使用相同的取值**：切换队列实现时先停止全部 `all` 和 `background` 进程，再以新配置启动。队列内容不需要迁移，Leader 会从处理 intent 重新放入。
- **Kubernetes**：Helm Chart 用 `background.queue` 设置后台 Pod 的队列，见[在 Kubernetes 上部署](kubernetes.md)。
- **Worker 额度按进程计算**：`*_MAX_WORKERS` 是每个进程的上限，部署的总并发是各进程之和。模型服务有限流时按后台进程数下调。
- **进程崩溃后的接手**：崩溃进程留下的登记在 Worker 超时加 60 秒后到期，之后由其他进程接手。正常停止的进程会立即释放登记。
- **单进程部署**：SQLite 和嵌入式 seekDB 也可以选择 `database`，但只有一个进程，没有收益；进程崩溃重启后要等登记到期才恢复被中断的 Scope，而 `memory` 在重启后立即恢复。
- **数据库还是 Redis**：数据库表不需要额外服务。取出时先读最早的若干行再逐行删除，同一时刻取出的进程会争抢同一批行，其中一个可能空手而归，等下一个取出间隔再取。Redis 把队列的读写从数据库移走，取出是一条原子命令，进程之间不会争抢同一条消息。在 Redis 中，排队期间处理状态发生变化的 Scope 可能排上两条消息，旧的那条在进程登记时被丢弃。

Redis 队列：

- **安装**：安装 `redis` 可选依赖，例如 `uv tool install "powercontext[cli,server,redis]"`。Docker 镜像已包含。未安装时，以 `redis` 运行后台处理的进程启动失败，并在错误中指出缺少的可选依赖。
- **键**：每个 binding 一个有序集合，键名为 `powercontext:processing-queue:<binding>`。多个部署共用一个 Redis 服务时，在地址中使用不同的数据库编号。
- **不需要持久化**：Redis 重启、清空或淘汰导致丢失的消息，Leader 会根据处理 intent 重新放入，因此 Redis 不开启 AOF 或 RDB 也可以。
- **Redis 不可用时**：正在运行的 Worker 继续执行，新任务等 Redis 恢复后再开始。建立连接和等待每次回复分别计算超时，默认各 2 秒（`socket_connect_timeout` 和 `socket_timeout`）。这两个超时针对每一步，不是整次调用的上限：在新连接上，一次调用还要先等连接初始化完成才发送命令，因此失败前可能超过 2 秒。失败的调用在下一个间隔重试。这两个参数都可以写在地址的查询字符串中，例如 `?socket_timeout=1`。

调优：

| 现象 | 调整 |
| --- | --- |
| 有空闲 Worker 时新任务开始得慢 | 减小 `ARTIFACT_PROCESSING_SCAN_INTERVAL_SECONDS` 或 `ARTIFACT_PROCESSING_POP_INTERVAL_SECONDS`。有空闲 Worker 时，间隔越短，被接受的任务等待扫描和取出的时间越短。队列有积压，或多个进程争抢同一批队列消息时，还可能多等一些时间。Worker 全忙时，排队的任务要等有 Worker 结束才开始，减小这两个间隔不会让它更早开始 |
| Leader 的扫描查询在数据库上占用明显 | 增大 `ARTIFACT_PROCESSING_SCAN_INTERVAL_SECONDS`，取出间隔不必跟着调整 |
| 后台进程很多，对队列表的访问过于频繁 | 增大 `ARTIFACT_PROCESSING_POP_INTERVAL_SECONDS`，或把队列换成 Redis |
| 模型服务被限流 | 按后台进程数下调对应的 `*_MAX_WORKERS` |
| 进程崩溃后任务很久才被接手 | 下调对应的 `*_WORKER_TIMEOUT_SECONDS`；接手等待约为该超时加 60 秒 |

需要观察的指标见[后台处理指标](observability.md#后台处理指标)：`discovery_seconds`、`unacknowledged_requests`、`ready`，以及各进程的 `used_workers`。

### 抽取 Profile、Rerank 与 Experience 孵化

- **抽取 Profile**：默认 `coding` 保留跨任务偏好、决策、约束与未完成进度；如需从对话中保留人物事实、关系、精确日期与事件，可设为 `conversation`（仅影响后续 Source 处理）：

```bash
export POWERCONTEXT_SERVER_RUNTIME_MEMORY_EXTRACTION_PROFILE=conversation
```

- **LLM Listwise Rerank**：默认关闭。开启后对粗排候选池使用 `temperature=0` 的 generation 模型（或独立 `POWERCONTEXT_SERVER_INFERENCE_RERANK_MODEL`）重排，详见 [RFC 0080](/zh/rfcs/0080_memory_search_reranking/)：

```bash
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
export POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_ENABLED=true
export POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_CANDIDATE_LIMIT=30
```

- **自定义 `JevMemoryReranker`**：Python 部署可通过 `open_builtin_runtime(memory_reranker=...)` 传入 `JevRerankConfig`（如 `jev-1.13.0`）与自定义 HTTPX client，默认关闭召回扩展（除非显式开启 `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ALLOW_WITH_RERANK`）。
- **Experience 孵化与 Skill 生成**：同一 generation 模型也驱动显式 Experience/Skill 生成与语义演进（External Skill 精确导入与完整包上传不调用模型）。Experience 定时孵化仅向模型发送 `metadata` 含 `"kind": "task-outcome"` 的 Content Source，每次最多检查 `100` 条 Source；待处理的 Task Outcome 一次请求放不下时，先处理放得下的前几条，其余留到下一次。孵化默认在 Review Inbox 创建待审核 Candidate，可按 Scope 开启[自动审批](#按-scope-自动审批)。Memory 和 Experience 各自使用独立的调度周期、Worker 额度和 Cursor；关闭调度间隔会停止新任务准入，已接受的任务继续处理。详见[创建并审核 Experience](../workflows/create-and-review-experience.md)。

### 按 Scope 自动审批

下面两个配置项分别列出允许自动审批的 Scope ID，均默认为空列表。开启自动审批前，先更新会读候选或生成结果的客户端，使其支持审批身份字段和生成结果的 `approved` 状态。将示例 ID 替换为实际 Scope ID。列表会整体替换，请保留仍需自动审批的 ID。保存后重启所有相关 API 和后台进程。

```bash
powercontext config set experience_auto_approve_scopes '["SCOPE_ID"]'
powercontext config set skill_auto_approve_scopes '["SCOPE_ID"]'
```

Experience 开关覆盖显式生成和定时孵化的新经验。Skill 开关覆盖由已批准 Experience 生成的新 Skill。服务复用原有审批检查，在创建候选的事务中发布版本并记录 `auto_approved_by`。开启开关即接受生成内容可以未经人工复核和独立效果验证而发布。Skill 导出、安装和执行仍需显式操作。

启用访问控制时，审批使用已有后台身份（本地静态管理员部署可复用静态身份）。该身份需要 Scope 审核权限和证据读取权限。缺少权限或无法在同一事务内确认归属时，候选保留待审。现有待审候选、替换、手工提案、Dream、导入和直接基于 Source 生成的 Skill 继续显式审批。

### Agent Skill 目标

零配置时 Server 以启动目录为 workspace，自动提供 `<workspace>/.agents/skills`（Codex）与 `<workspace>/.claude/skills`（Claude Code）。容器或 systemd 启动建议显式设置 `POWERCONTEXT_SERVER_WORKSPACE`。

如需自定义路径、用户级 target、环境事实或关闭本机发现（`{"host_id": null, "targets": []}`），可用 `POWERCONTEXT_SERVER_EXTERNAL_SKILLS` 覆盖（见[配置 Agent Skill target](../workflows/configure-agent-skill-targets.md)）：

```bash
export POWERCONTEXT_SERVER_EXTERNAL_SKILLS='{
  "host_id": "workstation-1",
  "targets": [
    {
      "target_id": "codex-project",
      "agent_kind": "codex",
      "installation_scope": "project",
      "path": "/srv/project/.agents/skills",
      "allow_managed_publish": true,
      "environment": {
        "operating_system": "linux",
        "architecture": "x86_64",
        "commands": {"python": "3.13.2", "bash": "5.2"},
        "network_policy": "restricted",
        "writable_roots": ["workspace"],
        "dependency_install_policy": "denied",
        "environment_names": ["CI"]
      }
    },
    {
      "target_id": "claude-project",
      "agent_kind": "claude_code",
      "installation_scope": "project",
      "path": "/srv/project/.claude/skills",
      "allow_managed_publish": true
    }
  ]
}'
```

- **Target 与发布边界**：`agent_kind` 支持 `codex`/`claude_code`，`installation_scope` 支持 `user`/`project`/`plugin`（旧 `codex_roots` 保持兼容）。自定义 target 的 `allow_managed_publish` 默认 `false`；设为 `true` 后显式发布才写出完整已审核包，不覆盖外部修改且不注入 sidecar。`environment` 仅声明无密钥的已观测兼容性事实（`environment_names` 只记变量名），用于 Skills Library 评估脚本解释器兼容性。

### Tracing 与数据库后端配置

- **OpenTelemetry Tracing**：Server 始终维护请求上下文并派生 `X-PowerContext-Request-ID`。如需录制与导出 Span（不含 prompt、响应或向量），请安装 `powercontext[cli,server,tracing-otlp]`、开启 `POWERCONTEXT_SERVER_TRACING_ENABLED=true`，并配置 `OTEL_EXPORTER_OTLP_ENDPOINT`、`OTEL_EXPORTER_OTLP_HEADERS` 与 `OTEL_SERVICE_NAME`。示例见 [Phoenix](trace-with-phoenix.md) 与 [Langfuse](trace-with-langfuse.md)。
- **OceanBase 连接**：须使用 MySQL 兼容租户、`mysql+aoceanbase` 驱动、显式端口与 `charset=utf8mb4`（省略库名默认 `powercontext`，库名禁止含反引号）：

```bash
export POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase
export POWERCONTEXT_SERVER_DATABASE_URL="$OCEANBASE_URL"
```

- **自动建库边界**：seekDB 启动与 OceanBase Python SDK 会创建缺失目标库；完整 OceanBase Server 须先准备数据库并执行显式迁移后再启动。seekDB 未配库名且旧 `test` 库含 PowerContext 表时会要求显式指定库名。详见[安装与运行](../get-started/install-and-run.md)。

<details>
<summary>展开查看 OceanBase / seekDB 原生全文过滤与 SPACE 分词器兼容规则</summary>

- **原生 `minimum_should_match`**：引擎支持时自动启用，旧引擎继续使用完整词 `LOCATE` 覆盖检查，沿用现有 `SPACE` 全文索引无需迁移。
- **长查询与停用词保护**：超过 256 个不同词的查询仅在 OceanBase 4.6+ 使用原生过滤（规避 CE 4.4.2.1 超词数忽略阈值的问题）；包含被 `SPACE` 分词器省略的词（如 `com`）时，检索、关联枚举与恢复探测均保留完整词覆盖检查。

</details>

### OceanBase 与 seekDB 连接池

并行检索时，一次请求可能同时使用多个连接。PowerContext 创建的每个 OceanBase 或 seekDB 引擎都按需建立连接，上限为 `pool_size + max_overflow`（默认 32）。规划部署容量时，请将所有进程中各引擎的连接上限相加，包括后台工作进程。SQLite 和外部传入的引擎沿用各自的连接池设置。

可以根据目标每秒请求数（QPS）和平均请求耗时（秒）估算连接池容量。

1. **估算每个工作进程的并发请求数。** 假设 600 QPS 均匀分配到 3 个副本，每个副本有 2 个工作进程，每个进程承担 `600 ÷ (3 × 2) = 100` QPS。平均请求耗时为 0.08 秒时，平均在途请求数为 `100 × 0.08 = 8`。
2. **考虑并行读取。** 假设每个请求有两路读取重叠，按 16 个连接估算，再给共用此连接池的后台任务留 2 个。起步可设置 20 个可复用连接，禁止额外连接，还剩 2 个空位。
3. **核对整个部署的连接总数。** 每个工作进程使用一个引擎，连接上限为 `20 × 2 × 3 = 120`。另有 2 个独立的后台引擎，各自上限为 10，总计就是 140。若数据库允许 160 个连接，还能留 20 个给其他客户端和管理操作。

平均值无法预测突发流量。调整上限前，请用有代表性的高峰负载压测，观察连接池等待时间、每秒新建连接数和请求的 P95 延迟。

请求时限较短时，需为查询和响应传输预留时间。例如，启动 Server 前可按下例将连接池等待时间设为 250 毫秒。使用 Python SDK 时，在 `OceanBaseConfig` 或 `SeekDBConfig` 中设置 `pool_size=20`、`max_overflow=0` 和 `pool_timeout=0.25`。该超时只限制每次等待空闲连接的时间。建连、SQL 执行和整个请求的时限需单独控制。

```bash
export POWERCONTEXT_SERVER_DATABASE_POOL_SIZE=20
export POWERCONTEXT_SERVER_DATABASE_MAX_OVERFLOW=0
export POWERCONTEXT_SERVER_DATABASE_POOL_TIMEOUT=0.25
```

如需采用 SQLAlchemy 的默认连接池设置，设置 `pool_size=5`、`max_overflow=10` 和 `pool_timeout=30`。

### Embedding 与 SQLite 向量检索

向量检索须同时配置三个 embedding identity 变量：`POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL`、`POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID` 与正整数 `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION`（`POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_NORMALIZATION` 默认 `unit`）。

SQLite 向量与混合检索依赖内置 `sqlite-vec` 扩展，启动时自动探测兼容性；未配置 embedding profile 时全文检索仍正常工作。详见[配置向量检索](../workflows/configure-vector-search.md)。

## CLI Server 连接

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_CLIENT_SERVER_URL` | `http://127.0.0.1:8000` | Server base URL |
| `POWERCONTEXT_CLIENT_API_TOKEN` | 未设置 | 发往启用鉴权 Server 的 Bearer token |
| `POWERCONTEXT_CLIENT_TIMEOUT` | `10` | HTTP 超时秒数 |

`powercontext` 为 Server URL 与 timeout 提供单次命令参数；Token 仅通过环境变量传入，避免暴露在命令行参数中。

## Agent 集成

各 Agent 的安装、连接、认证与环境变量见[集成文档总览](../integrations/index.md)。
