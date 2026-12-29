---
title: 日志、指标与 Tracing
description: 通过日志定位请求，并查看 Server 指标与 Trace。
---

# 日志、指标与 Tracing

本指南面向 PowerContext 运维与值班工程师，介绍日志字段、Prometheus 指标、告警基线、Provider 观测与分布式追踪配置。

使用日志定位单次操作，用指标观察服务整体状态，用 Trace 跟踪请求跨阶段耗时；排查具体记忆原文时请直接查询数据库记录与 Source 证据。如需一键部署本地监控栈，参见[参考监控环境](reference-observability-stack.md)。

> [!NOTE]
> Rust Gateway 的调用证据使用独立的 `gateway.model_call` 操作（单位为 `call`、`attempt`、`delivery`），托管 Server OTLP 管线默认不采集该 JSONL 流。详情见[Gateway 证据契约](gateway-evidence.md)。

## 日志

前台 Server 默认将运行日志输出到标准流，可通过以下方式配置输出格式与采集通道：

- **基础开关**：`POWERCONTEXT_SERVER_LOGGING_LEVEL`（默认 `INFO`）、`POWERCONTEXT_SERVER_LOGGING_FORMAT`（`console` 或 `json`）和 `POWERCONTEXT_SERVER_LOGGING_ACCESS`（默认 `true`）。
- **OTLP 推送**：设置 `POWERCONTEXT_SERVER_LOGGING_OTLP_ENABLED=true` 后，Server 通过 OTLP/HTTP 将同一白名单字段发送至 Loki 或 OpenTelemetry Collector；导出队列满或 Collector 不可达时不影响业务结果。
- **部署查看入口**：原生个人服务通过 `powercontext service status` 查看日志目录或 journal 查询条件；Docker 部署直接查看容器日志。
- **请求关联**：使用响应头 `X-PowerContext-Request-ID` 关联失败请求与诊断日志。

### 文件输出、轮替与压缩

设置 `POWERCONTEXT_SERVER_LOGGING_FILE=true` 后，Server 自动创建日志目录并将运行日志写入托管文件以替代 stdout。底层使用标准库 `RotatingFileHandler`，默认接近 20 MiB 时轮替并最多保留 10 个 gzip 归档，重启后自动追加。

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_LOGGING_FILE` | `false` | 写入托管文件以替代 stdout |
| `POWERCONTEXT_SERVER_LOGGING_DIRECTORY` | 用户数据目录下的 `logs/` | 日志目录，遵循 `POWERCONTEXT_HOME` |
| `POWERCONTEXT_SERVER_LOGGING_MAX_BYTES` | `20971520` | 按大小轮替阈值（近似值），必须为正数 |
| `POWERCONTEXT_SERVER_LOGGING_BACKUP_COUNT` | `10` | 每个活动文件最多保留的归档数，至少为 1 |
| `POWERCONTEXT_SERVER_LOGGING_COMPRESSION` | `gzip` | 归档压缩方式：`gzip` 或 `none` |

```bash
export POWERCONTEXT_SERVER_LOGGING_FILE=true
export POWERCONTEXT_SERVER_LOGGING_DIRECTORY=/var/lib/powercontext/logs
powercontext server run
```

- **命名与归档**：按进程角色命名为 `all.log`、`api.log` 或 `background.log`（未指定角色时用 `server.log`）；Worker 共用父 Server 文件并保留各自执行身份。归档依次为 `.1.gz`、`.2.gz`（关闭压缩时为 `.1`、`.2`），活动文件保持未压缩，gzip 归档发布完成后再删除原文件。
- **平台默认值**：macOS 与 Windows 个人服务默认开启文件输出（显式设为 `false` 可恢复标准流）；Linux 个人服务默认继续使用 journal。
- **独占锁与嵌入边界**：每个活动文件持有独占写入锁，同目录同角色的第二个 Server 会启动失败；独立副本需使用不同目录。通过 SDK 导入 Runtime 时不接管全局 logger；运行期日志写入失败会向 stderr 输出无内容的 `observability.log_failed`。

<details>
<summary>展开查看 Worker 日志通道与进程关闭排空机制</summary>

- **专用 socketpair 通道**：Worker 在发送端完成格式化与白名单过滤，通过 spawn 前建立的专用 socketpair 发送至父 Server；接收器不监听网络端口、不反序列化 Python 对象，最多复用 256 条并发通道，单条 UTF-8 JSON 行上限 256 KiB。
- **关闭与降级行为**：关闭时先停止 Worker，最多等待 1 秒排空通道并通过 `QueueListener.stop()` 刷写队列。超大记录、队列满、传输故障或强杀进程时可能丢弃日志，残缺记录直接丢弃且单个通道故障不影响其他通道。

</details>

### Operational fields 与关联

JSON 与 console 日志共用相同的字段白名单，未登记的 extras 不会输出；两种格式均保留结果、错误诊断与 Worker 关联字段。事件示例与扩展规范见[可观测性开发规范](../../development/observability.md)。

| 字段 | 含义 |
| --- | --- |
| `service_name`、`service_version`、`service_role`、`service_instance_id` | 服务名（遵循 `OTEL_SERVICE_NAME`）、包版本、进程角色与进程实例 ID |
| `service_target` | 可选的 Prometheus `instance` 端点（`host:port`，IPv6 带方括号），父服务与 Worker 共用 |
| `service_owner_role` | 所属 Server 角色（`all`、`api`、`background`、`server`）；Worker 继承父角色，自身 `service_role` 为 `worker` |
| `event`、`operation`、`unit`、`outcome` | 事件名、应用操作或阶段、工作单元与执行结果 |
| `request_id`、`trace_id`、`span_id` | 已绑定的入站请求与当前 Trace 上下文；无上下文时省略 |
| `receipt_id` | 单次可选 PreparedContext Receipt 的不透明 UUID，通过 `request_id` 关联 |
| `worker_id`、`family`、`binding`、`request_generation`、`supervisor_group` | 单次 Worker attempt 及其工作，用于关联子进程与 Supervisor 日志。`worker_id` 同时是该 attempt 在 Scope 的处理 intent 上持有的登记 |
| `duration_ms`、`error_code`、`error_category` | 毫秒耗时、诊断码与有限取值的错误分类 |
| `read_started_monotonic`、`read_finished_monotonic` | Dashboard 处理状态读取 await 的起止时间（日志进程时钟的单调秒），用于对应同一时钟域暂停，不可当作日历时间或跨主机直接比较 |
| `stage`、`processing_stage`、`failure_reason`、`input_item_count`、`estimated_input_tokens`、`token_estimator_id`、`effective_budget`、`provider_request_id`、`finish_reason`、`failure_location`、`cause_exception_type` | 处理失败阶段、原因与安全计数字段，详见[处理失败诊断](../../development/processing-failures.md) |
| `queue_wait_ms` | Processing 排队时长（从 Scope 放入处理队列到被登记的非负毫秒数，按数据库时钟计算，不含放入之前的策略等待与退避） |
| `last_error_code`、`last_error_stage`、`last_error_at` | 进入规则阻止前最近一次失败 attempt 的诊断码、阶段与 ISO-8601 UTC 时间 |
| `last_error_worker_id`、`last_error_trace_id` | 最近失败 attempt 的 Worker 与 Trace ID，可用于跨日志/链路定位 |
| `transport`、`status_code` | 访问事件的传输类型与观测到的 HTTP 状态码 |
| `provider`、`model_capability` | Provider 的有限 SDK 系统名（OpenAI 兼容路由统一记为 `openai`）及 `generation`/`embedding` 能力 |
| `provider_retry`、`provider_error_code` | SDK HTTP 重试标记（`initial`、`retry`、`unknown`）与 MiniMax 数字业务码（不含响应文本） |

#### 身份、角色与关联约定

- **角色与 Trace 属性**：`service_role` 取 `all`、`api`、`background`、`worker` 或 `server`；JSON 身份字段映射到 `service.name`、`service.version`、`service.instance.id`、`powercontext.service.role`。源码 checkout 未安装元数据时会省略 `service_version`。执行身份（`service_instance_id`、`worker_id`）从不作为指标标签。
- **目标与归属角色**：`service_target`（对应 `powercontext.service.target`）与 Prometheus `instance` 端点拼写一致，托管 profile 通过 `powercontext.service.api_target` / `powercontext.service.background_target` 自动下发给子进程；`service_owner_role`（对应 `powercontext.service.owner_role`）用于在筛选 API 日志时隔离后台 Worker。
- **请求与 Scope 关联**：嵌套请求自动继承 `request_id`，定时任务不继承偶然存在的入站 `request_id`。`scope` 标记 Runtime/Worker 与 `application.scope.completed`（单位 `application`）的所属 Scope；多 Scope 请求会为每个 Scope 分别记一次参与。Span 属性 `powercontext.scope.id` 表示单一归属，`powercontext.scope.ids` 表示应用选择集。
- **Dashboard 状态读取告警**：`dashboard.processing.failed` 警告记录处理状态片段读取失败（不含请求/响应正文），`reason` 区分 `deadline_expired`（3 秒读取期限到期）、`api_error`（内部 API 返回失败）与 `unexpected_timeout`（未到期限发生 `TimeoutError`），并保留 `duration_ms`、`status_code`、`error_code`、`error_category`（片段仍返回空正文、不可缓存错误响应；仅凭该事件不能确定期限到期原因）。
- **容错降级**：日志初始化失败不阻断处理；格式化或写入失败时，每个 handler 最多向 stderr 输出一次无内容的 `observability.log_failed`。

#### Outcome、Error Category 与 Supervisor 事件

- **通用 Outcome**：常用值为 `success`、`failure`、`cancelled`、`noop` 与 `blocked`（准入阻塞）。Worker 控制结果还包括 `deferred`、`cursor_conflict`、`head_conflict`、`leadership_lost`。`deferred` 表示保留待办，不增加 Scope 失败次数，也不消耗业务尝试次数。发生延期时，`artifact_processing.worker.returned` 和 `artifact_processing.attempt.completed` 对数据库连接中断使用 `storage_connection_unavailable`，对模型依赖故障使用 `model_unavailable`。仅因已有暂停而未发出的请求不产生新的错误码。
- **有限 Error Category**：不适用时省略，取值为 `authentication`、`authorization`、`configuration`、`rate_limit`、`dependency`、`unavailable`、`timeout`、`not_found`、`conflict`、`invalid_request`、`internal`、`cancelled`、`blocked`。数据库连接失败且错误码为 `storage_connection_unavailable` 时，类别为 `unavailable`。Server Span 在 `powercontext.error.category` 中使用同一词表；`blocked` 与 `cancelled` 不标记为错误 Span 状态。
- **Supervisor 生命周期事件**：把 Scope 放入处理队列时输出 `artifact_processing.queued`，登记该 Scope 并启动 attempt 时输出 `artifact_processing.dispatched`，结束输出 `artifact_processing.attempt.completed`（控制冲突时 `outcome=conflict`）；`outcome=leadership_lost` 表示 attempt 提交时已不再持有该 Scope 的登记，Scope 属于另一次 attempt，本次没有改动任何内容；数据库暂时断连时，Supervisor 保留原执行结果，重连后凭原认领令牌补结算。其他释放失败以 `WARNING` 输出 `artifact_processing.claim_release_failed`，认领可能保留到期；子进程返回输出 `artifact_processing.worker.returned`，Supervisor 校验持久化确认后输出 `artifact_processing.worker.acknowledged`（业务完成以此为准）。持久阻塞以 `WARNING` 输出 `artifact_processing.worker.blocked`（含 `source_after` 与已知 `source_through`）；子进程取消时 Supervisor 以 `INFO` 输出 `artifact_processing.failed`（`error_code=worker_cancelled`）。

#### 领域专用事件

| 事件名 | 级别 / 单位 | 关键字段与含义 |
| --- | --- | --- |
| `atomic_memory.evidence.neutral` | `WARNING` / `INFO` / `DEBUG` | 保留证据无法佐证并解析为 `untrusted`/`unknown`。`unit` 为 `source`/`declaration`/`manifest`/`revision`，`outcome=neutral`，`reason` 取 `schema_mismatch`、`digest_mismatch`、`no_manifest`、`decode_failed`、`legacy_unverifiable`、`invalid_declaration`、`manifest_conflict`、`definition_missing`、`evidence_mismatch` |
| `inference.generation.usage_missing` | `WARNING` / `inference` | 开启 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_STREAMING=auto` 时，流式生成成功但 Provider 未返回 usage |
| `inference.generation.streaming_not_applied` | `WARNING` / `inference` | 开启 `auto` 但模型前缀不属于 `anthropic`/`openai`/`openai-chat`/`openai-responses`，改走非流式 |
| `atomic_memory.prefixed_extraction` | `INFO` / `inference` | 配置前缀抽取且窗口含网关前缀句柄时输出。`operation` 为 `atomic_memory.extract`（或 `one_pass` 模式下的 `atomic_memory.one_pass`）；`outcome` 为 `success` 或 `fallback`。`fallback_reason` 取 `not_cheaper`、`prefix_size_unknown`、`prefix_unavailable`、`target_mismatch`、`disabled`、`invalid_instruction`、`output_limit_unsupported`、`credentials_unavailable`、`check_rejected`、`gateway_unavailable`、`provider_error`、`gateway_error`、`invalid_output` |
| `atomic_memory.one_pass` | `INFO` / `inference` | `one_pass` 模式下每窗口输出。`outcome=success` 表示单次对话生成操作；超出预算改用逐候选流程时 `outcome=fallback`，`fallback_reason` 为 `entries_input_over_budget`（第 1 步）或 `operations_input_over_budget`（第 2 步），附带 `estimated_input_tokens`、`effective_budget` 与 `token_estimator_id` |
| `code.<stage>` | `DEBUG` | 保留 `seconds` 并新增 `duration_ms`，查询类型放在 `code_operation`；可含 `selected_count`、`hit_count`、`hit_count_is_lower_bound`、`cache_bytes`、`status`、`limitations`、`reason` 及进程 RSS 高水位 `process_lifetime_max_rss_bytes`、`children_lifetime_max_rss_bytes`（进程生命周期高水位，不可相加） |
| `plugin.changed` / `plugin.scanned` | `INFO` / `DEBUG` | 插件目录变更记录 `plugin_name`、`plugin_event`（`loaded`/`updated`/`removed`/`check_failed`/`upgrade_failed`）、`version_digest` 与 `declaration_digest`；热加载扫描在 `DEBUG` 记录 `scan_ms` |

## 指标与就绪状态

Server 默认通过 `/metrics` 输出 Prometheus 指标（带 `Accept: application/openmetrics-text` 时协商为 OpenMetrics）：

- **访问权限**：`enforced` 模式下，`/metrics` 与 `capabilities` 需要具备 `server.observe` 权限的 Principal（见[诊断与恢复](troubleshoot.md)）；API 宿主的 `/health/live` 与 `/health/ready` 保持公开。
- **后台角色端口**：`background` 角色在 `POWERCONTEXT_SERVER_HTTP_HOST` 与 `POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT`（默认 `8001`）仅提供 `/metrics` 与公开 `/health/live`（同机部署需与 API 端口错开）。设为 `POWERCONTEXT_SERVER_METRICS_ENABLED=false` 时关闭 `/metrics` 并阻止后台启动监听器。
- **Exemplar**：仅在启用 Server tracing 且当前 Trace 被采样时，请求与应用延迟直方图附带 Trace ID exemplar。

### 被动观察与新鲜度

指标抓取只复制 Runtime/Supervisor 进程内的有界快照，不查询业务库、不调用模型也不等待 Worker（端点鉴权仍可能执行有界读库）。

下表指标均以 `powercontext_server_` 开头。时间戳为 UNIX 秒，耗时为秒；状态指标采用 one-hot（当前状态为 `1`，其余为 `0`）。计数器与直方图在进程生命周期内累计，重启时重置，请使用 `rate`/`increase` 并保留 `instance` 等目标标签。

| 指标后缀 | 标签与含义 |
| --- | --- |
| `transport_requests_total`、`transport_request_duration_seconds` | `transport`、`operation`、`outcome`：外部请求计数与耗时 |
| `application_operations_total`、`application_operation_duration_seconds` | `operation`、`outcome`：应用操作计数与耗时 |
| `gateway_epoch_reclaim_sweeps_total` | 按 `outcome` 统计 Epoch 定期清理次数：`success`（含空批次）或 `failure` |
| `gateway_epoch_reclaimed_total` | 定期清理删除的 Epoch 记录数，不含网关启动时的清理 |
| `service_role_info` | `role`：`all`、`api`、`background` 或 `server`，值为 `1` |
| `runtime_ready` | 兼容性指标：Runtime 是否可接收操作（`degraded` 时仍可能为 `1`） |
| `runtime_readiness_state` | `state`：`unobserved`、`ready`、`degraded`、`not_ready` |
| `runtime_readiness_observed_timestamp_seconds` | 最近完成的就绪评估时间；首次评估前不存在 |
| `dependency_state` | `dependency`、`state`：`unobserved`、`disabled`、`ready`、`unavailable`、`timeout`、`misconfigured`、`not_ready`、`degraded`、`leader`、`standby` |
| `dependency_blocking` | `dependency`：该依赖阻断就绪时为 `1` |
| `dependency_observed_timestamp_seconds` | `dependency`：最近一次实际探测完成时间；首次完成前不存在 |
| `dependency_last_success_timestamp_seconds` | `dependency`：最近一次探测成功时间；首次成功前不存在 |
| `dependency_probe_duration_seconds` | `dependency`、`outcome`：实际探测耗时（含 Provider 内部重试，不含缓存命中） |
| `telemetry_collection_timestamp_seconds` | 最近成功复制被动快照的时间；首次采集前为 `0` |
| `telemetry_collection_failures_total` | 被动采集失败次数；失败保留先前快照 |
| `telemetry_log_records_dropped_total` | 本进程 handler 或 Worker 接收端确认未能交付的日志数 |
| `http_responses_total{operation,status_code}` | 成功发给 ASGI Server 的最终 REST 响应头计数 |
| `http_response_observation_enabled` | 启用 REST 响应观测时为 `1`；仅后台监听器为 `0` |

- **依赖探测与缓存**：详细探测覆盖 `database`、`inference.generation`、`inference.rerank`、`inference.decision` 与 `inference.embedding`；`dependency_state` 还合并 `runtime`、`artifact_processing_supervisor`、`artifact_processing.<family>`、`access_provider` 与 `authentication_provider`。内置缓存默认保留正常结果 300 秒、`timeout`/`unavailable` 30 秒，仅缓存到期不会触发探测。后台进程在启动及每 30 秒评估就绪状态。
- **REST 状态码观测**：`http_responses_total` 排除健康检查、`/metrics`、MCP 路径与内部 bridge；未声明路由归入 `unmatched`。仅在 ASGI send 成功后计数，响应头发送前断连不编造 `499`/`500`；流式发送 `200` 后失败仍保留 `200`，执行失败由 transport 指标单独记录。`http_response_observation_enabled` 用于区分“新进程无流量”与“旧进程缺指标”。
- **就绪判断**：结合 `runtime_readiness_state`、依赖状态、`powercontext ready` 与 `powercontext capabilities` 区分数据库故障与可选模型降级（仅认证或访问控制提供方故障时 `runtime_ready` 仍可为 `1`，需以 `powercontext_server_readiness_state` 为准）。

### 后台处理指标

针对本地 Artifact Processing Supervisor 降级（涵盖 family 发现失败、主循环异常或无法确认 worker 已退出），可在 `all` 或 `background` 实例上配置告警（独立 `background` 进程在 `/metrics` 默认端口 `8001` 暴露状态，降级时使 `readiness_state{state="not_ready"}` 变为 `1`、`runtime_ready` 变为 `0`）：

```text
powercontext_server_dependency_state{dependency="artifact_processing_supervisor",state="degraded"} == 1
```

同时为已启用的加工 family 配置 `powercontext_server_artifact_processing_supervisor_alive == 0` 告警（调度任务意外退出时 Supervisor 仍可能显示 standby）。下表指标均以 `powercontext_server_artifact_processing_` 开头。逐 Family 指标使用有界 `family` 标签，从不将 Scope、Worker、请求、Trace、内容、Provider 错误文本或数据库 URL 作为标签。

| 指标后缀 | 含义 |
| --- | --- |
| `supervisor_present` | 进程级 `0`/`1`（纯 API 实例为 `0` 属正常） |
| `supervisor_running`、`automatic_processing_enabled` | 逐 Family 的 `0`/`1` 运行与配置状态 |
| `supervisor_role` | 额外 `state`：`leader`、`standby` |
| `status` | 额外 `state`：`disabled`、`leader`、`standby`、`degraded` |
| `max_workers`、`available_workers`、`used_workers` | 配置并发上限与当前 Worker 槽位 |
| `ready`、`retry_wait`、`blocked_wait` | 处理队列长度、等待退避到期的失败 Scope 数、等待重查的被阻塞 Scope 数，均为 Leader 最近一轮扫描待处理 Scope 时的观察值；Standby 上为 `0` |
| `unacknowledged_requests` | 最近持久 pending 快照中的待处理 Scope 数（非实时查询） |
| `requested_snapshot_timestamp_seconds` | 上述 pending 快照的数据库 UTC 时间（UNIX 秒），首次前为 `0` |
| `pending_observation_failures_total` | 后台 pending 观察失败次数（含超时）；失败保留旧快照 |
| `observed_pending_scopes` | 本地保留的首次观察 pending key 数，上限 1000 |
| `oldest_observed_pending_age_seconds` | 保留 pending generation 的近似本地年龄下界（秒），无 key 时为 `0` |
| `last_acknowledgement_timestamp_seconds` | 最近验证的持久确认时间，尚未确认前为 `0` |
| `discovery_seconds`、`last_invocation_seconds` | 最近发现与调用耗时 gauge |
| `completed_total`、`failed_total`、`timeouts_total` | 已确认、失败与超时调用计数器（`completed_total` 包含已确认的 `hold`/`noop`） |
| `attempt_duration_seconds` | 额外 `outcome`：每次 Worker attempt 耗时（含重试） |
| `discovery_duration_seconds` | 额外 `outcome`：每次发现流程耗时 |
| `errors_total` | 额外 `category`：上文有限错误分类 |
| `retries_total` | 额外 `reason`：`failure`、`conflict`、`blocked`；重试调度决策数 |
| `admission_blocks_total` | 准入阻塞决策次数 |

- **Pending 快照机制**：后台每 30 秒独立于 Worker 槽位查询一次 processing intents（超时 2 秒），内存中仅保留 `O(Families)` 聚合快照；重启或 Leader 切换会重置本地观察历史。
- **本地年龄下界**：`oldest_observed_pending_age_seconds` 仅基于本地最多 1000 个保留 key 计算，用于辅助分析停滞，需结合快照新鲜度、确认进展与启动宽限期综合判断。
- **Outcome 与直方图桶**：Attempt outcome 为 `success`、`hold`、`noop`、`failure`、`cancelled`、`blocked`、`deferred`、`cursor_conflict`、`head_conflict`、`leadership_lost`；Discovery outcome 为 `success`、`failure`、`cancelled`、`leadership_lost`。耗时桶边界为 `0.005`、`0.01`、`0.025`、`0.05`、`0.1`、`0.25`、`0.5`、`1`、`2.5`、`5`、`10`、`30`、`60`、`+Inf` 秒。

### Dashboard 与告警规则

运维方应按抓取频率、调度间隔与 Worker 耗时确定阈值（例如采集新鲜度 120 秒、探测新鲜度 600 秒、有 pending work 时 900 秒无确认），并遵循以下原则：

- **先验抓取与采集新鲜度**：先检查 Prometheus `up`、快照采集时间与采集失败计数；时间戳为 `0` 或缺失时应走单独的未观察分支。
- **分级依赖告警**：仅对已观察且新鲜的依赖状态告警，分别处理 `disabled`、`unobserved`、`degraded` 与 `unavailable`，避免可选模型故障触发数据库级告警。
- **区分停止处理与运行停滞**：采集新鲜且 `supervisor_present=1`、`supervisor_running=0` 并存在 pending 证据时，触发停止处理告警；若仅存陈旧快照则报告积压未知并排查。
- **运行中 Leader 停滞判断**：需同时满足采集新鲜、存在 pending 证据（`observed_pending_scopes>0`、`used_workers>0` 或新鲜快照下 `unacknowledged_requests>0`），且在启动宽限期后持续窗口内 `last_acknowledgement_timestamp_seconds` 与 `completed_total` 无增长。确认为 `0` 时用宽限期与持续窗口判断，勿用当前时间减零。
- **避免误报空闲实例**：禁用自动处理、Standby 角色与纯 API 无 Supervisor 均属正常状态。
- **保持目标与部署边界**：分别抓取 API 与后台目标，切勿将同部署的 API/后台积压快照或 Leader/Standby 计数相加。同时监控 `pending_observation_failures_total`、`telemetry_collection_failures_total` 与 `telemetry_log_records_dropped_total`；Trace 交付排查请查看 Collector/backend 自身指标。
- **多进程处理**：`POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE=database` 或 `redis` 时 Standby 进程同样运行 Worker。`used_workers`、`available_workers`、`completed_total`、`failed_total`、`timeouts_total`、attempt 耗时直方图和 `last_acknowledgement_timestamp_seconds` 描述的是被抓取的那个进程：数量需要把同一部署的所有后台目标相加，确认时间取其中最新的，确认进展要在所有后台目标上判断，不能只看 Leader。`ready`、`retry_wait`、`blocked`、`blocked_wait`、`unacknowledged_requests` 和发现耗时仍然只由 Leader 产生，从报告 `leader` 的目标读取。

端点配置见[配置选项](configuration.md)，故障恢复见[诊断与恢复](troubleshoot.md)。

## Provider 调用观测

启用 Server metrics 后，Runtime 自有推理适配器分别记录 Provider HTTP exchange 与最终模型操作（排除 readiness 探针，不自动接管自定义推理客户端）。

启用推理隐私检查时，HTTP 观测位于隐私检查内部的实际发送边界：发送前拦截不产生 HTTP exchange；响应在释放前拦截则保留实际 HTTP 状态码，并将最终模型操作记为失败。

| 指标（前缀 `powercontext_server_provider_`） | 含义 |
| --- | --- |
| `http_attempts_total{provider,capability,execution,outcome,retry}` | 单次到达响应头或头部前失败的 HTTP exchange；`execution` 为 `parent` 或 `worker` |
| `http_responses_total{provider,capability,execution,status_code}` | 实际收到的响应头（含重定向）；头部前超时、断连、取消不编造状态码 |
| `http_header_duration_seconds{provider,capability,execution,outcome}` | 到响应头或头部前失败的秒数（不含读响应体） |
| `operations_total`、`operation_duration_seconds` | 最终 generation/embedding 适配器结果与完整耗时（含重试、读响应体与输出校验） |
| `business_errors_total{provider,capability,execution}` | 显式业务拒绝（如 MiniMax 原生 embedding 非零 `base_resp.status_code`） |
| `http_observation_supported{provider,capability,execution}` | 可观测自有 HTTPX transport 时为 `1`，不可用为 `0` |
| `worker_reports_total{outcome}`、`worker_report_timestamp_seconds` | `received`/`missing` 报告数及最近接收时间（UNIX 秒，首次前为 `0`） |
| `observations_dropped_total{execution}` | 有界 collector 省略的观测数，大于 `0` 表示数据不完整 |

- **标签与重试语义**：`provider` 取 SDK 声明的有限词表或 `other`；`capability` 区分 `generation`（含走生成协议的 rerank/decision）与 `embedding`。重试标记仅来自 `x-stainless-retry-count`（缺失记为 `unknown`），例如 `429 → 429 → 200` 记为 3 次 HTTP 尝试、2 次 `retry` 与 1 次模型成功。
- **结构化事件与脱敏**：`provider.http.completed`、`provider.operation.completed` 与 `provider.business.completed` 使用 `unit=dependency` 与同一套错误词表，不包含 Provider 响应文本、凭据或 URL；HTTP 200 后解析失败或 MiniMax 业务拒绝仍保留 HTTP 200。
- **依赖中断**。消费 Source 遇到模型依赖故障时，`processing.dependency.interrupted` 记录 `model_capability`、`stage`、`reason`（`transport`、`429`、`5xx` 或 `shared`）和本机剩余等待秒数 `retry_delay_seconds`。`processing.recovery.failed` 用异常类型标识协调失败。两个事件均不含模型内容、地址、凭据或依赖键。中断后保留 Scope 待办及已提交的请求和 Token 开销。
- **Worker 聚合上报**：原生 Worker 每次执行最多保留 128 个聚合键并随结果回报父进程（每份报告仅归并一次）；Worker 崩溃或强杀记为 `missing`。后台指标时间反映父进程收到报告的时间，累计计数随父进程重启归零。
- **Providers 看板与日志下钻**：看板顶部展示窗口增量、进程累计值、成功/失败/取消比例、P50/P95 与 Worker 报告覆盖率（`received / (received + missing)`）。点击趋势点可打开前后 5 分钟的同 `service_target` 调用日志并下钻至调用链。

## 网关遥测 [#gateway-telemetry]

Rust 网关在 `/gateway/metrics` 导出进程级 OpenMetrics，独立运行时也可使用 `/metrics`。
通过 UDS 转发到 Core 时，`/metrics` 继续沿用 Server 的认证和指标处理逻辑。
[参考栈](reference-observability-stack.md)可使用 `job="powercontext-gateway"` 抓取网关指标。

Server 在定期清理失败或删除了记录时写入 `gateway_epoch.reclaim.completed` 日志
（`operation=gateway_epoch.reclaim`、`unit=background`）。成功时用 `result_count` 记录删除条数；
失败时发出不含数据库错误原文的警告，下一次清理仍按常规间隔执行。

以下网关指标名称以 `powercontext_gateway_` 开头。`route` 标签取值为 `chat_completions` 或 `responses`。

- 启用 Epoch 后，`epoch_cleanup_attempts_total{outcome}` 统计释放执行权的尝试次数，包含重试。
  结果为 `success`、`unavailable`（暂时失败）或 `rejected`（不再重试）。失败警告记录尝试的步骤和错误类别，
  不记录会话或执行者身份。启动时清理失败会单独发出警告。
- `calls_total` 按路由、回合类型、执行终态和发送结果统计受管理的模型调用。回合类型包括
  `user_turn`、`tool_continuation`、`assistant_only` 和 `empty`。`outcome` 标签包括 `no_send`（未尝试发送）、
  `definitely_not_sent`（确认未发送）、`possibly_sent`（可能已发送但未收到完整响应）、
  `upstream_error`（收到 HTTP 状态码为 400 或更高的响应）和 `response_received`（收到其他完整上游响应）。
  入口校验未通过的请求及抽取请求不计入该指标。`attempts_total` 按路由和尝试结果统计执行器向传输层交接的次数。
- `in_flight` 涵盖模型入口至可观测的框架响应体处理。`admitted_in_flight` 仅统计通过 Core 发送准入的
  调用。进程级仪表值无法证明客户端已收到响应。
- `tokens_total` 在调用完成时按完整性汇总已知及经对账的用量。此时 `tokens_missing_total` 统计缺失的用量。
  查看上游活动时，使用
  `attempt_tokens_total{direction}` 查看 Token 总量，使用
  `attempt_token_observations_total{direction,observation}` 查看覆盖情况。两项指标统计完整适配器响应
  （`delivered` 或 `upstream_error`）以及中断前已收到合法用量的尝试。适配器响应也可来自非 HTTP 传输。
  四个方向为 `input`、`output`、`cache_read` 和 `cache_write`。每个方向分别统计服务商报告了该值的响应
  （`known`，含明确报告的零）和其他完整响应（`missing`）。OpenAI 协议报告的输入数量包含缓存读取，
  缓存写入数量可能未知。
- `call_duration_ms`、`attempt_duration_ms`、`response_first_byte_ms`、`release_decision_ms`、
  `release_authorized_ms`、`prepare_duration_ms` 和两项 `check_before_*_duration_ms` 均为以毫秒为
  单位的直方图。最大有限桶为 180,000 毫秒。响应首字节从传输开始计时，到首个非空 HTTP 正文分块或转换后的
  WebSocket 事件为止，两者都可能承载协议元数据。放行时间从请求控制对象创建时开始计算。
- `request_body_bytes` 直方图记录每次尝试交给传输层的最终 HTTP 正文或序列化后的 WebSocket 模型消息字节数，
  不含分帧和请求头。[尝试记录](gateway-evidence.md)区分全量与增量消息，也区分本地写入与实际收到模型事件。
  `response_complete_ms` 直方图记录从 HTTP 发送至正文 EOF 的毫秒数。两者均无标签。
- `upstream_events_total` 统计编号为 2 或以上的尝试（`retry`）、收到的 HTTP 响应头（`http_response`），以及
  零次尝试即被拦截、暂缓、准入过期或被 Core 拒绝的调用（`pre_send_block`）。
  `upstream_http_responses_total{route,status_class}` 在观测尝试时统计已收到 HTTP 响应头的尝试。
  状态类别为 `1xx`、`2xx`、`3xx`、`4xx`、`5xx` 和 `other`。
  `upstream_http_rate_limited_total{route}` 统计 HTTP 429，属于 `4xx` 的子集。响应体未读完时，
  尝试仍可报告已收到的响应头。
  `cache_responses_total{population}` 统计完整适配器响应（`complete`）、输入与缓存读取均已知的响应
  （`paired`）、缓存读取已知的响应（`read_known`）以及缓存读取大于零的响应（`hit`）。缺少协议终态的独立 SSE 流不进入
  上述统计和上游缓存统计，已知 Token 用量仍计入总量。
  `cache_reuse_tokens_total` 按 `direction` 汇总同一批配对响应的输入与缓存读取 Token。
  `delivery_events_total` 按 `boundary` 统计观测到的本地交付节点。
- 独立路由用 `protocol_responses_total{route,result}` 区分模型协议终态与 HTTP 完成。
  `delivered_cache_responses_total{population}` 统计协议成功且本地交付完成的模型步骤。请求命中率取
  `hit / read_known`，配对覆盖率取 `paired / complete`。同组配对样本的
  `delivered_cache_tokens_total{direction}` 分别记录 `input`、`cache_read` 与 `uncached`。
  缓存读取占比用缓存读取总量除以输入总量，分母为零时显示暂无数据。
- `provider_tokens_total{purpose,direction}` 按 `main`、`internal`、`recall_aux` 和 `prefix_extract`
  分列上游尝试中已知的用量。`provider_token_observations_total{purpose,direction,observation}` 统计
  `input`、`output`、`cache_read`、`cache_write` 的已知值（`known`）与缺失值（`missing`），
  包含中断的尝试，排除明确未发出的尝试。`provider_cache_responses_total{purpose,population}` 与
  `provider_cache_tokens_total{purpose,direction}` 按用途统计完整适配器响应，包含上游错误。
  样本分类和配对 Token 方向与交付指标相同。配对要求输入与缓存读取均已知，且缓存读取不大于输入。
  核算任务总成本时还要计入 Core 观察到的普通抽取，同一次前缀抽取只计一次。
- `capture_events_total{event}` 分别报告 `queued`、`started`、`retry`、`accepted`、`skipped`、`failed`、
  `prefix_saved`、`prefix_found` 和 `prefix_missing`。找到句柄仅说明本地存在可用条目。
  用 `capture_queue_wait_ms_total` 的增量除以同期 `started` 的增量得到平均排队毫秒数。
- `context_disambiguation_enabled` 报告进程生效的配置（1 为开启，0 为关闭）。
  `main_call_duration_ms{route}` 以毫秒记录已完成的主调用流程，包含工具续轮。
  `recall_queries_total{route,path}` 对符合条件的用户回合按首次路径计一次。
  `rewritten_prepare_total{route,result}` 统计改写查询已记录的准备结果，包含刷新。
  `recall_rewrite_total{route,result}` 统计辅助回忆的决策。
  `recall_aux_calls_total{route,terminal}`、`recall_aux_attempts_total{route,status}`、
  `recall_aux_cache_tokens_total{route,direction}` 和 `recall_aux_cache_responses_total{route,usage}`
  分别统计辅助调用、其传输尝试、配对的缓存 Token 以及缓存用量覆盖情况。
  `recall_aux_duration_ms{route}` 和 `recall_aux_attempt_duration_ms{route}` 以毫秒记录辅助流程和尝试的耗时。
  `rewritten_context_bytes{route}` 以 UTF-8 字节记录改写查询取得的可复用上下文大小。
  已采样 trace 的 `recall_path`、`recall_rewrite`、`prepare_prepared`、`prepare_empty` 和 `prepare_failed`
  支持按路径、决策和结果搜索。 `before_send_result`、`context_handoff` 和 `model_send_outcome`
  记录检查和传输观测。阶段缓冲区已满时，trace 带有 `phases_truncated` 标记。
- `prepare_total` 按 `hit_replay`、`prepared`、`skipped`、`failed` 或 `empty` 统计准备决定。
  `injected_bytes_total` 和 `injected_contexts_total` 统计发送准入时的 UTF-8 字节与声明的上下文块。
  `context_refresh_total` 统计准备上下文的绑定失效后触发的恢复。
- `blocked_total` 按 `local`、`core_send` 或 `core_release` 统计阻止和 Core 的请求级拒绝。`withheld_total` 按是否
  可重试统计暂扣。`degraded_total`、`send_indeterminate_total`、`evidence_dropped_total` 和
  `evidence_write_failed_total` 分别统计降级调用、可能已发送但未得到完整响应的调用、stdout 证据队列丢弃
  和 stdout 证据写入失败。
- `otlp_enabled{signal}` 在对应的导出器启用时为 `1`，否则为 `0`。
  `otlp_queued_events{signal}` 表示等待导出的事件数。`otlp_queue_dropped_total{signal}` 统计被队列拒收的
  事件数。`otlp_exported_events_total{signal,result}` 按批次结果 `success` 或 `failed` 统计批次中的
  每条事件。`signal` 为 `logs`（日志记录）或 `traces`（span）。接收端返回 HTTP 2xx 表示批次导出成功。
  导出器不解析部分成功的响应正文。要验证能否查询日志或 span，请分别检查 Loki 或 Tempo。

设置 `PC_GATEWAY_OTLP=on` 启用 OTLP/HTTP JSON trace，并用 `OTEL_EXPORTER_OTLP_ENDPOINT` 配置接收端
基础地址。要配置完整的 trace URL，请设置 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`。使用
`OTEL_EXPORTER_OTLP_HEADERS` 或 `OTEL_EXPORTER_OTLP_TRACES_HEADERS` 配置导出凭据。
有效的 00 版本 `traceparent` 提供父级标识和采样标志。启用导出时，无有效父级的调用会创建网关 trace。
`gateway.model_call` span 使用证据中的 `call_id` 作为属性。子 span 覆盖实际观测到的分类、上下文补充、
检查、上游尝试和框架交付。导出使用有界的尽力而为队列。Exemplar 标识已采样的调用，其 trace 可能仍在等待
导出，也可能已被丢弃。指标与 span 不包含请求或响应体、凭据、模型名称、原始 URL 或会话标识。调用标识仅
出现在 span 中，trace ID 可出现在 exemplar 中。这些观测无法证明计费准确性、token 节省或任务成功。

设置 `PC_GATEWAY_OTLP_LOGS=on` 可将 Gateway 证据日志发送到同一个 Collector。参考栈将这些记录保存在 Loki，
服务标签为 `powercontext-gateway`。记录格式、trace 跳转和导出限制见[网关证据](gateway-evidence.md)。

## Tracing

安装 `tracing-otlp` extra、设置 `POWERCONTEXT_SERVER_TRACING_ENABLED=true` 并配置 OTLP HTTP 接收端即可启用追踪（缺 extra 启动失败）。详见 [Phoenix](trace-with-phoenix.md) 或 [Langfuse](trace-with-langfuse.md)。

- **追踪范围与脱敏**：PowerContext 仅追踪自身的传输、应用与模型调用。Model Span 关闭自动 exception event 与 status description，避免导出 Source、Prompt 或响应正文，仅保留有界 `error.type` 与错误状态。
- **环境文件**：使用环境文件部署时，将 Tracing 与 OpenTelemetry 变量写入传给 Server 的显式文件（优先级见[配置 Server 环境](../get-started/configure-server-environment.md)）。

### Background service 与 observation freshness

拆分 `api` 与 `background` 角色需要 OceanBase（SQLite 与嵌入式 seekDB 仅支持 `all`）。

`background` 角色在 `POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT`（默认 `8001`）仅开放 `/health/live` 与 `/metrics`，并复用 `server.observe` 授权与非回环绑定策略。

| Metric（前缀 `powercontext_server_`） | 含义 |
| --- | --- |
| `readiness_state{state}` | `ready`、`degraded`、`not_ready` 的 one-hot 状态，与 `/health/ready` 共用合并聚合结果 |
| `dependency_state{dependency,state}` | 合并 Runtime 探测与总体检查（runtime、supervisor、access/auth provider）的 one-hot 状态 |
| `readiness_evaluated_timestamp_seconds` | 最近一次 aggregate 评估时间（UNIX 秒，可能命中 300 秒/30 秒缓存） |
| `artifact_processing_supervisor_alive`、`artifact_processing_leader`、`artifact_processing_degraded` | 逐 Family 的本进程 Supervisor 存活、Leader 持有与发现状态。数据库退避期间以及重连后核实任期前，`artifact_processing_degraded` 为 `1`。其他发现错误在连续 3 次失败后置为 `1`，在连续 2 次按调度器 tick 间隔的成功（或一次成功发现填满该 family 的发现容量）后清零。前 2 次失败仍会记录在 `errors_total`、`discovery_duration_seconds` 的 `failure` outcome、`observation.last_failure` 和 `artifact_processing.failed` 日志中，但不会反映到 `artifact_processing_degraded` 或 `/health/ready` |
| `artifact_processing_blocked` | Leader 最近一轮扫描中等待重查的被规则阻止的 Scope 数 |
| `artifact_processing_discovered_timestamp_seconds`、`artifact_processing_unacknowledged_observed_timestamp_seconds` | 最近发现与最近未确认数查询时间（UNIX 秒） |
| `artifact_processing_last_success_timestamp_seconds` | 最近一次 Supervisor 验证持久化确认的时间 |
| `artifact_processing_oldest_observed_pending_timestamp_seconds` | 当前 Leader 的扫描首次看到仍待处理请求的最早时间，无观察时为 `0` |
| `artifact_processing_invocation_duration_seconds{family,outcome}` | 已完成 reap 的调用耗时直方图（`success`/`failure`/`blocked`/`deferred`/`cancelled`/`conflict`/`timeout`/`leadership_lost`）。`deferred` 与后续重试分别计入样本 |
| `model_usage_queue_depth`、`model_usage_queue_capacity` | 父进程用量记账队列深度与容量（按原始记录数，不含在写批次与子进程队列） |
| `model_usage_dropped_records_total`、`model_usage_write_failures_total` | 丢弃或写入失败的原始用量记录数（含子进程上报） |
| `model_usage_worker_reports_total{outcome}` | 用量上报的 `received` 与 `missing` 计数 |
| `metrics_collection_failures_total` | Processing 快照刷新失败次数 |

#### Processing 看板与“被规则阻止”排查

Processing 看板顶部展示正在执行、排队等待、并发上限、结果待确认、失败/超时率与 P50/P95。点击按处理类型行可打开该实例与 Family 的日志（要求 `service_target` 与 Prometheus `instance` 一致）并下钻调用链。

看板中的“被规则阻止”（策略阻塞）表示同一批 Source 达到重试或资源预算上限，系统主动停止继续调用模型。常见 `error_code` 如下：

- `window_attempt_limit`：同一 Cursor 后的 Source 窗口已尝试 3 次仍未完成（并发 replace 或 Dream 引发的 Topic `head_conflict` 不计入尝试次数）。
- `invalid_topic_placeholder` 或 `invalid_topic_coordination_content`：这批 Source 已尝试 3 次，且最后一次以该[可恢复拒绝码](#topic-生成拒绝码)被拒绝；若最后一次尝试因其他原因失败，即使更早的尝试曾以这些码被拒绝，阻塞也报告 `window_attempt_limit`。
- `window_provider_budget_exceeded`：该批 Source 已耗尽请求数或 Token 预算。
- `source_complexity_limit`：该窗口的 Source 结构超过处理上限。

排查与恢复步骤：

1. 在“被规则阻止”面板读取 `scope`、`source_after`、`source_through`、`attempts`、`requests` 与 `tokens`，展开查看 `last_error_code`、`last_error_stage`、`last_error_worker_id` 与 `last_error_trace_id`（该组字段保存在该 Scope 的处理 intent 上，保持至确认完成，重启和更换 Leader 后仍在）。
2. 用同一 Scope 筛选日志中的 `artifact_processing.failed` 或 `artifact_processing.worker.failed`，对照下表中的错误码和类别定位根因。
3. 修正源数据或配额边界后，等待约 5 分钟 metadata recheck、下轮自动准入或执行显式 flush 即可恢复（重复 flush 与重启不会自动重置额度）。统计接口的逐 Scope 重试诊断读取自该 Scope 的处理 intent，只保留最近一次失败，参见[Scope 与业务看板](reference-observability-stack.md#scope-与业务看板)。

Worker 将以下访问和数据库错误码传给 Supervisor，不携带 Principal、绑定、异常消息或凭据。
未分类的失败记为 `processing_failed`。

| `error_code` | `error_category` |
| --- | --- |
| `access_denied`、`database_access_denied` | `authorization` |
| `access_identity_required` | `authentication` |
| `access_unavailable`、`target_identity_unavailable` | `dependency` |
| `storage_lock_contention` | `conflict` |
| `storage_connection_unavailable` | `unavailable` |
| `domain_validation_failed`、`projection_verification_failed` | `internal` |

数据库连接失败或断开归为 `unavailable`。权限服务不可用或无法验证目标数据库身份归为 `dependency`。

对于 Memory 系列，`GET /v1/capabilities` 的 `extraction.observation.last_failure` 记录最近一次观测到的失败。
其中 `code` 可以是上表中的六个数据库错误码之一，`stage` 用于区分 Worker 执行、Supervisor 运行、租约续期和 Scope 发现。
后续成功不会清除此历史记录。

> [!NOTE]
> 内置 Worker 在用量记账器关闭后随结果回传丢失计数，崩溃或强杀记为 `missing`；多进程部署应分别采集各 API/background 目标并通过目标标签区分，切勿把多进程瞬时快照相加。

### Worker execution traces

- **W3C 链路传播**：启用 tracing 后，Server 自动组合的 Worker 仅捕获 W3C `traceparent`/`tracestate` 并继承父采样决策，加入对应 Supervisor Trace。
- **进程复用**：Linux 上启用 `POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true` 后，子进程保留追踪提供程序和资源直至退出。每次派发都替换上一任务的追踪上下文，没有父追踪时也会清空旧上下文。多个任务的 Span 可以合并为一批导出。
- **领域与 Dream Span**：Memory 沿用既有 commit stages，Topic Memory 新增 `topic_memory.prepare` 与 `topic_memory.commit`；显式 Dream 派发（含 Topic Dream）复用同一 child span 与模型埋点。`artifact_processing.worker.execute` 记录子进程结果，业务完成仍以 Supervisor 持久化确认为准。
- **定时任务与关闭超时**：Scheduled/coalesced 调用使用独立 Supervisor Trace，不继承历史入站请求 ID。子进程导出与关闭最多等待 1 秒；子进程遥测初始化或导出失败不影响业务结果。

存储与查询验证请参照 [Phoenix](trace-with-phoenix.md)、[Langfuse](trace-with-langfuse.md) 或[参考监控环境](reference-observability-stack.md)。

### 检索最终结果观测

- **日志事件 `retrieval.completed`**：记录过滤与组装后的最终检索结果，复用当前请求、Trace 与 Scope（不含查询与结果正文）。`retrieval_family` 取内置 family、`context` 或 `other`；`retrieval_outcome` 取 `nonempty`、`empty`、`failure` 或 `cancelled`（空与非空结果的普通 `outcome` 均为 `success`）；`result_count` 记录返回条目数（上下文准备与失败时省略）。
- **指标**：`powercontext_server_retrieval_requests_total` 与 `powercontext_server_retrieval_duration_seconds`（秒）使用有界 `operation`/`family`/`outcome` 标签；MCP 内部 HTTP bridge 不重复计数，入口鉴权与校验拒绝由 transport 指标记录。

### Artifact 直接读取观测

- **日志事件 `inference.budget.rejected`**：记录发出前被拒绝的推理请求（`operation` 为受保护生成操作，`stage` 为 Topic Memory 阶段，其余为空；`budget_dimension`、`budget_phase`、`estimated_value`、`limit_value`、`budget_unit`、`estimator_id`、`estimator_version` 给出有界比较事实，`outcome` 固定为 `rejected`；不含 Prompt、消息、证据正文或 Scope 内容，同一异常只记一次）。
- **日志事件 `artifact.read.completed`**：记录已派发的 `get_artifact` 与 `get_artifact_revision` 操作（含条件读取与响应组装，不含正文、Artifact ID 或 ETag）。`family` 取受支持读取类型或 `other`；`read_outcome` 取 `success`、`not_modified`（HTTP 304，普通 `outcome` 仍为 `success`）、`failure` 或 `cancelled`。
- **指标**：`powercontext_server_artifact_read_duration_seconds`（秒）使用有界 `operation`/`family`/`outcome` 标签，`_count` 提供各读取结果完成数。直接读取不计入检索分母，HTTP/MCP 每次应用派发仅统计一次。

## Topic 生成拒绝码

Topic 处理通过以下无内容诊断码标识可恢复的生成拒绝（不表示成功 NOOP），重试消耗既有 Window 持久化预算并在耗尽后保留待处理前沿。记录的拒绝码只属于产生它的那次尝试，下一次尝试会清除它，因此只有最后一次尝试以该码被拒绝时，阻塞才会报告它；每次尝试的 `artifact_processing.worker.failed` 和 `artifact_processing.failed` 事件均带有该次尝试的拒绝码及关联字段，更早尝试的拒绝码仍保留在处理日志中（不得将 Source 文本、生成正文或服务商响应写入运维日志）：

- `invalid_topic_placeholder`：识别到编号占位正文。
- `invalid_topic_coordination_content`：识别到纯身份协调正文。

<details>
<summary>展开查看 LangChain Client Span 与 Rust Gateway 观测边界</summary>

- **LangChain 适配层 Client Span**：按任务隔离并在退出时重置，附加无正文 GenAI 属性：`gen_ai.provider.name=powercontext`，上下文准备使用 `gen_ai.operation.name=retrieval` 与 `gen_ai.data_source.id=powercontext`，辅助调用使用 `powercontext.<operation_id>`；不修改全局 provider/exporter。详见 LangChain 集成指南。
- **Rust Gateway**：模型调用、尝试、用量与 HTTP 框架观测使用独立的[有界证据输出](gateway-evidence.md)，不新增 Python 日志字段。

</details>

`vector_backfill.failed` 表示历史向量补算已因失败停止，包含 `operation=vector_backfill`、
`unit=stage`、`outcome=failure`、`family` 和脱敏的 `error_code`，不包含模型响应或数据库异常原文。
可通过 `/v1/capabilities` 查看该 family 的状态；该事件不会主动发送告警，也不改变 `/health/ready`。

`vector_backfill.started` 记录后台执行开始，`vector_backfill.retry` 记录重启后对失败任务的自动重试，
`vector_backfill.completed` 记录完整性核验结果已提交。这些事件使用相同的 operation、unit 和 family 字段，
`outcome=success`；开始或重试事件不代表该 family 已就绪。已完成的任务不会重复记录完成事件。
