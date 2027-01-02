---
title: Gateway 调用证据
description: 读取 Rust Gateway 有界、无正文的调用、尝试、usage 与 HTTP 框架观测。
---

# Gateway 调用证据

Rust Gateway 默认向 **stdout** 输出 `powercontext.gateway-evidence.v1` JSON 行，运行日志输出到 **stderr**。接入现有日志采集器时请为两路流分别配置轮转与有界保留策略（仅把 stdout 重定向到文件不会限制文件体积）：

```bash
# 独立采集证据流与运行日志，并配置有界保留
./gateway/target/release/pc-gateway | your-existing-log-collector

# 显式关闭证据输出（启动日志会提示证据覆盖关闭）
PC_GATEWAY_EVIDENCE=off ./gateway/target/release/pc-gateway
```

## 缓冲、丢弃与健康监控

生产应用固定装配有界的 `JsonEvidenceSink`，最多缓存 **1024 条排队记录与 1 条正在写出的记录**（每条含换行不超过 4096 字节，仅含标识符、数值与枚举）。

提交采用非阻塞 `try_send`：队列满时直接丢弃新记录，请求路径不执行 I/O 也不等待队列排空（stdout 阻塞最多占用 1 个写出线程）。

- **尽力输出语义**：每行包含 `schema`、`operation=gateway.model_call`、`unit`（`call`、`attempt`、`delivery`）、`event`（同上三值）、`outcome`、`duration_ms`、`evidence` 与 `loss`。进程内累计 `loss.dropped`、`loss.write_failed` 与 `loss.written` 在写入当前行前采样（重启后清零）。该流用于运行观测与故障诊断，不提供重放、计费或审计持久性保证。读取器应跳过空行与畸形行（写入失败后 exporter 会先补换行再写下一条）。
- **stderr 健康监控线程**：生产宿主每秒读取一次 `JsonEvidenceSink.stats()`。首次观测到非零 `write_failed` 时输出 ERROR `gateway.evidence.write_failed`，首次观测到非零 `dropped` 时输出 WARN `gateway.evidence.dropped`，并每 30 秒输出一次 `gateway.evidence.health` 汇总（无丢失为 INFO，存在累计丢失为 WARN）。事件仅携带 `dropped`、`write_failed` 与 `written` 三个无符号累计快照，不含执行身份、异常原文、正文、URL、凭据或路径；各字段为独立原子快照，不作为财务对账依据。
- **双流独立性**：stdout 阻塞不影响健康监控线程，stderr 阻塞最多占用该监控线程，进程退出时不等待阻塞线程结束。请分别独立采集 stdout 与 stderr，避免单路中断造成观测盲区。嵌入使用 `JsonEvidenceSink` 的宿主需自行实现健康上报；若监控线程启动失败，应用自动降级为 Noop，不影响主业务结果。

## 运维词汇与 exporter 边界

Gateway 证据沿用[可观测性契约](observability.md)与[参考监控栈](reference-observability-stack.md)的有界字段模型。

每条记录固定使用 `operation=gateway.model_call`（表示本地托管模型执行，独立于 Core 的 `context_check` 与 worker 的 inference generation）。三种 `unit` 统计维度不同，不可直接相加：

- **`call`**：统计逻辑调用。
- **`attempt`**：统计实际传输交接。
- **`delivery`**：记录本地 HTTP 框架帧观测。

| 证据事实 | 顶层运维 `outcome` |
| --- | --- |
| 调用 `release_authorized` 或 `degraded`，已观察上游状态码 < 400 | `success` |
| 同上，已观察上游状态码 >= 400 | `failure` |
| 同上，上游状态码缺失 | null |
| 调用 `blocked`、`withheld`、`admission_expired`、`gate_rejected` | `blocked` |
| 调用 `send_indeterminate`、`not_sent`、`gate_paused` 或已确认原因的 `stopped` | `failure` |
| 调用 `abandoned`，不论销毁时的取消意图/期限事实 | null |
| 尝试 `delivered` | `success` |
| future 销毁时的尝试 `possibly_sent` | null |
| 其他终态尝试结果 | `failure` |
| 任何 delivery 观测 | null |

- `null` 表示分类不可得，不是 `success` 或 `noop`。销毁时已有取消意图，仍不能据此确认取消原因，因此不记为 `cancelled`。请结合嵌套的 `terminal`、`sending`、`interruption` 与尝试 `outcome` 判断；顶层 `outcome` 不能替代这些事实。
- 这里的 `success` 只对应上表中的上游状态码或释放结果。降级输出是否获得 strict 释放批准、客户端是否收到、任务是否被采用或已经成功，要另看嵌套字段。
- 顶层 `duration_ms` 复制 `call` / `attempt` 耗时。`delivery` 为 `null`，因为其 `elapsed_ms` 起点不同。

设置 `PC_GATEWAY_OTLP_LOGS=on` 后，Gateway 同时通过 OTLP/HTTP JSON 发送证据：

| 变量 | 作用 |
| --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | 接收端基础地址 |
| `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` | 完整日志地址 |
| `OTEL_EXPORTER_OTLP_HEADERS`、`OTEL_EXPORTER_OTLP_LOGS_HEADERS` | 导出认证 |

- **Loki 与 stdout**：参考 Collector 把完整 Gateway JSON 正文写入 Loki 的 `service_name="powercontext-gateway"` 日志流，并继续按字段白名单精简 Server 日志。stdout 仍可用于本地审计。采集 stdout 的工具需自行配置轮转和保留期，且不要把同一路证据再写入同一个 Loki。
- **导出边界**：OTLP 使用独立的有界尽力队列。Collector 故障不改变 Gateway 请求结果，也不改变 stdout。`loss` 只记录 stdout sink 的计数。Loki 保留期和导出失败会造成远端副本缺失。`PC_GATEWAY_EVIDENCE=off` 同时关闭两种输出。
- **按 trace 或 call 查询**：已采样调用的 OTLP JSON 正文带有 trace ID，可在 Grafana 里用 `trace_id` 在 trace 与日志之间跳转。没有采样 trace 时，查询 `{service_name="powercontext-gateway"} | json | evidence_call_id="<call-id>"`。这些 ID 留在日志正文中。

## 关联与覆盖范围

- **关联字段**：`call_id` 在请求控制创建时生成一次，串联同一次调用的 `call`、编号 `attempt` 与 `delivery`；`request_id_fingerprint` 为绑定的请求 ID 在进程内生成的带密钥指纹（无宿主关联时为 `null`）；`target_fingerprint` 为实际传输 URL 的指纹（非客户端自报模型名，重定向默认禁用）。指纹密钥随进程启动随机生成，仅用于单次进程内关联，日志中绝不输出原始 URL、请求 ID、缓存键、会话 ID、Scope、provider 异常、模型名、凭据、prompt 或响应正文。
- **覆盖起点**：统计自 `Executor::run` 开始轮询起生效，认证失败、非法请求体与中间件前置拒绝不进入该证据流。`attempts` 仅统计实际交接给 transport 的次数（含降级发送；准入过期未发时记 `0`），重试沿用同一 `call_id`（不确定尝试禁止重发）。`record_not_sent(0, ...)` 等内部演示诊断不会作为真实发送事实导出。

## 回合类型

每条 `call` 记录均含 `turn_kind`（未接入判定时为 `null`），标识入口请求尾部的消息形态：

| `turn_kind` | 含义 |
| --- | --- |
| `user_turn` | 尾部为用户消息 |
| `tool_continuation` | 尾部为工具调用或工具结果条目 |
| `assistant_only` | 尾部为纯助手消息或助手侧条目 |
| `empty` | 空消息或仅含 `system`/`developer` 消息 |

- **判定规则**：Chat 请求锚定最后一条用户消息并检查其后尾部；Responses 请求保留非用户条目，直接读取条目自身的 `role` 与 `type`（客户端工具调用/结果与 MCP 审批往返计为 `tool_continuation`；纯助手消息、reasoning 条目及服务端已完成的内置工具计为 `assistant_only`；无用户消息且仅含 `system`/`developer` 条目计为 `empty`）。客户端或网关固定指令在用户问题之后追加的 `system`/`developer` 提示不会掩盖 `user_turn`。
- **与注入行为的关系**：判定过程不读取正文内容也不发起额外网络请求。只有 `user_turn` 会向 Core 请求准备上下文；其他类型若存在可重放结果则复用当前回合已准备块，否则跳过准备与重放。`turn_kind` 描述请求本身的形状，当宿主发送用户形状但并非回合的请求时，可与 `internal=true` 同时出现（如 `user_turn` 且 `internal=true`）。
- **日志与计数器**：执行器每次判定输出一条 debug 级 `turn_kind` 事件；`Executor::turn_counters()` 在进程内累计四类计数及 `skipped_prepare`（仅统计具备注入资格、非 `user_turn` 且无复用结果的请求，以及追问消歧选择跳过召回的用户回合，其 `call` 记录标记 `prepare_skipped=true`，服务停止时生产宿主以 INFO 级输出 `gateway turn classification totals`）。

## 终态与发送事实

调用和尝试记录中的可选 `route` 表示网关入口：`chat`（Chat Completions）或 `responses`（Responses）。证据 sink 无法识别入口时省略该字段。

`call` 记录包含 `terminal`、`sending`、`attempts`、`upstream_status`、归一化 `usage`、`internal`、`early_release`、`core_status`、`core_error_code`、`core_reason`、可选 `interruption` 与计时字段。

- **`internal`**：为 true 时，表示宿主用 `X-PowerContext-Turn: internal` 标记了请求，或网关发起了追问消歧调用。两类调用都经过模型检查，并跳过准备、注入、重放与回合捕获。消歧调用有独立的 `call_id`；父请求有请求 ID 时共享同一请求指纹，其 `turn_kind` 为 `null`。
- **Core 拒绝字段**：`core_status`、`core_error_code`、`core_reason` 始终存在。只有 Core 以 HTTP 400 或 422 拒绝上下文检查，或以 HTTP 401/403 回应检查且带有 Core 错误信封时，才填入 HTTP 状态、Core 错误码和有界原因码，不含请求内容；其余情况为 `null`。401/403 仍是可重试的 `gate_paused` 终态，但其 `core_*` 字段和一条网关日志会指明凭据或访问失败。
- **`terminal` 取值**：`release_authorized`、`blocked`、`withheld`、`send_indeterminate`、`not_sent`、`gate_paused`、`gate_rejected`、`degraded`、`admission_expired`、`abandoned`，以及 `{"stopped":"deadline_exceeded"}`、`{"stopped":"gateway_shutdown"}`、`{"stopped":"request_cancelled"}`。`gate_rejected` 是 Core 带请求级原因码的不可重试 400/422 拒绝，归入 `blocked`；只有 access 层错误码的 400/422 仍为 `gate_paused`。生命周期快照与证据共享 `pc-gateway-types` 中的 `ExecutionTerminal`、`ModelSendState`。`ManagedOutcome` 只保留一处终态映射；core 与 evidence 现有 Rust 导入名称继续通过重导出提供。
- **`sending`**：独立记录 `no_send`、`definitely_not_sent`、`possibly_sent` 或 `response_received`。取得响应后再发生释放拒绝或期限过期，仍保留 `response_received` 与已上报的 usage。
- **销毁观测**：执行所有者记录已确认的期限、停机或取消。pending future 被销毁时，证据保留所有者已确认的终态和发送事实；没有已知停止原因的销毁记为 `abandoned`。此时 `interruption` 只描述销毁瞬间看到的信号：共享取消信号已设置时为 `cancellation_requested`，否则宿主期限已过时为 `deadline_elapsed`，其余为 `future_dropped`。已确认的停止原因看共享执行终态。证据层不新增取消权或定时器。传输途中取消时，发送状态保持 `possibly_sent`。如果客户端在网关收到完整的用量事件后取消请求，调用记录和尝试记录都会保留已上报的计数。缺失的计数保持未知。
- **`early_release`**　网关在接收回复的同时开始转发时，记录 `early_release=true`，见[流式回复](deploy-server.md#流式回复)。完整缓冲后再交付时记录 `false`。可通过 `delivery` 记录查看 HTTP 响应的交付进度。
  - 在受管路由上，Core 可以允许提前转发。网关开始转发后，才执行 `before_release` 检查和可选的沉淀。若终态为 `release_authorized` 以外的值，表示沉淀未完成，客户端可能已经收到输出。
  - 在独立路由上，网关跳过每次请求的 `before_release` 检查。实时转发时可同时记录 `early_release=true` 和 `terminal=release_authorized`，此时 `release_decision_ms` 与 `release_authorized_ms` 均为 `null`。这个终态记录执行结果。交付仍可能中断，后台沉淀也可以独立完成。
- **`attempt` 结果**：每个 `attempt` 记录 `attempt`、`outcome`、`started_ms`、`duration_ms`、`upstream_status`、归一化 `usage`、`response_first_byte_ms` 与 `response_complete_ms`。`outcome` 取值为 `possibly_sent`（pending 发送被中断）、`delivered`、`upstream_error`（完整 HTTP 响应且状态码 >= 400）、`connect_refused`、`connect_failed`、`tls_untrusted`、`tls_expired`、`tls_hostname`、`tls_handshake`、`proxy_failed`、`rejected_locally`、`lost_after_handoff`、`timeout_awaiting_response`、`buffer_limit_exceeded`。建连失败时，只有确认 TCP 连接被拒绝（`connect_refused`）才允许自动重试。其他未归入更具体类别的建连失败（如 DNS 解析失败、建连超时）记为 `connect_failed`。
- **超时与部分响应**　响应中断时保留已观察到的状态码、首字节时间和从完整事件中读到的用量。例如，最后一个完整用量事件上报输入 17 个、输出 5 个、缓存读取 0 个 token，即使流在最终答案到达前中断，调用与尝试记录仍分别保留 `17`、`5` 和 `0`。显式上报的零是已知计数，未上报的计数保持未知。传输未到达末尾时，完成时间不可得。`timeout_awaiting_response` 覆盖写入、等待首个事件、等待响应头和读取超时。`lost_after_handoff` 表示交接后的其他传输失败。两者均不自动重试。解码或放行失败仍保留已知用量。
- **响应缓冲区超限**　记录一次 `buffer_limit_exceeded` 尝试，保留已观察到的状态码、首字节时间和已从完整事件中取得的用量。缓冲交付会扣留回复，不自动重试，降级直通时也如此。启用 `early_release` 时，即使网关无法保留回复用于沉淀和放行记录，转发仍可完成。仅凭容量失败无法判断上游是否已计费。

可选字段 `request_body_bytes` 记录渲染后交给传输层的 HTTP 正文或序列化后的 WebSocket 模型消息字节数，不含请求头、分帧、升级请求和控制帧。写入失败前就可以知道该值，无法据此推断上游实际收到多少字节。CLI 尝试和交接前失败的请求省略该字段。发送前拦截没有尝试记录。

只有实际收到 HTTP 模型响应头时才记录 `http_status`。WebSocket 升级和连接内的错误都不计作 HTTP 模型响应。HTTP 的 `response_complete_ms` 计到正文 EOF，后续适配失败仍保留。WebSocket 计到转换后的事件流结束。CLI 可以记录执行时长。只有 HTTP 模型响应计入 HTTP 完成时长直方图。

可选的 `transport` 对象记录最后观测到的进度，取消时也会保留。所有时间均从传输开始计时，单位为毫秒，包含建连耗时。

| 字段 | 含义 |
| --- | --- |
| `protocol`、`stage` | 选定后记录 `http` 或 `websocket`。阶段包括 `upgrade`、`writing_request`、`awaiting_first_event`、`awaiting_headers`、`streaming` 和 `complete`。 |
| `upgrade_attempts`、`fallback` | 无正文升级尝试次数，以及适用时改用 HTTP 的原因。 |
| `socket_tag`、`reused`、`incremental` | 进程内的连接序号、是否复用连接、是否引用上一条响应。 |
| `write_completed_ms`、`first_event_ms` | 本地 WebSocket 写入完成和首个应用事件的时间。两者都无法证明客户端交付成功。 |
| `failure`、`close_code` | 首次观测到的失败和可用的标准 WebSocket 关闭码。记录不含对端文本、正文或路由值。 |
| `pings_sent`、`pongs_received` | 本次请求期间观测到的 WebSocket 保活计数。控制帧不推进模型进度。 |

传输层读到 EOF 时仍可能记录 `failure=missing_terminal`。已知用量照常记录，缺少终态的独立流式响应不计入完整响应数或缓存命中数。中断时未知的用量仍标为未知。已采样 trace 的 `upstream.send` span 带有对应的 `attempt` 序号。

### Session 指纹

设置 `PC_GATEWAY_SESSION_EVIDENCE=on` 后，调用、尝试、交付记录及已采样的根 span 会加入 `session_fingerprint`。

- **派生范围**：Gateway 用已识别的带命名空间宿主会话 ID 和所选 Scope 派生指纹。随机密钥属于当前 Gateway 进程及其配置的 Core 连接。同一宿主会话与 Scope 在当前进程内使用同一指纹；进程重启后重新派生。不同进程、Scope 和宿主身份命名空间各自独立。
- **省略条件**：没有宿主会话 ID 的调用和内部回合省略该字段，包括只有上游缓存键、或用历史推导身份重放准备结果的调用。
- **查询与保留**：Session 通过 Loki 日志 JSON 正文查询。指纹不进入指标标签或 Loki 流索引。该值供运维人员关联记录，本身不授予访问权限。能查询遥测后端的人可以读取指纹及关联的运维记录。请使用带认证的监控栈，限制查看权限，并按监控栈保留期管理已有观测。

## Usage 映射

`usage_mapping` 由实际线格式 renderer 决定（`open_ai_chat`、`open_ai_responses` 或无法识别时为 `null`），不依赖客户端模型名。

`usage.input`、`usage.output`、`usage.cache_read`、`usage.cache_write` 均包含 `tokens`（非负整数或 `null`）与 `completeness`（仅输出上游明确上报的 `known` 或 `unknown`，不做本地估算）：

| 用量字段 | OpenAI Chat | OpenAI Responses |
| --- | --- | --- |
| 输入 | `usage.prompt_tokens` | `usage.input_tokens` |
| 输出 | `usage.completion_tokens` | `usage.output_tokens` |
| 缓存读取 | 按顺序取 `usage.prompt_tokens_details.cached_tokens`、`usage.input_tokens_details.cached_tokens`、`usage.prompt_cache_hit_tokens` 中第一个有效数量 | `usage.input_tokens_details.cached_tokens` |
| 缓存写入 | 未知 | 未知 |

- 上述输入数量**包含**缓存读取，不能再把缓存读取加到输入上，也不能从已上报的输入字段中减掉。Claude Code print-mode 适配器收到原生 usage 后使用 `anthropic`：直接读取 `cache_read_input_tokens`、`cache_creation_input_tokens` 和 `output_tokens`；读取、写入以及未缓存 `input_tokens` 三者都已知时才相加得到总输入。契约见 [Anthropic 提示缓存](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)。其他当前适配器的缓存写入保持未知。
- 适用字段均缺失、为 `null`、格式无效或为负数时，数量为未知。明确上报的 `0` 记为已知零。仅有 `total_tokens` 不能确定输入与输出。SSE 只采用 Chat usage chunk 中明确的 usage 对象，或 Responses 事件的 `response.usage`，保留最后一个对象而不累加。SSE usage 缺失或无法解析时保持未知。
- SSE 媒体类型在去掉参数后按大小写不敏感比较。usage 与首内容检测只跳过流开头的一个 UTF-8 BOM；首内容字节偏移仍按含 BOM 的原始字节计算。响应体与原始 `Content-Type` 原样保留。这不扩大 Core 接受的流式协议范围。

## 计时与 HTTP 交付

所有计时均采自单调时钟，单位为毫秒并向下取整（不可得时为 `null`）：

| 字段/边界 | 含义 |
| --- | --- |
| 调用 `duration_ms` | 创建请求控制至执行终态/销毁，含入口准备耗时 |
| 尝试 `started_ms` | 创建请求控制至交给 transport |
| 尝试 `duration_ms` | 交给 transport 至得到传输结果或 future 销毁 |
| `response_first_byte_ms` | 从传输开始至首个非空 HTTP 正文块或转换后的首个 WebSocket 事件 |
| `response_complete_ms` | 从传输开始至 HTTP 正文 EOF 或转换后的 WebSocket 事件流结束。CLI 尝试可记录执行时长。 |
| `upstream_ttft_ms` | 始终为 `null`（HTTP JSON/SSE 字节到达时间与上游模型首 token 生成时间语义不同） |
| `release_decision_ms` | 创建请求控制至 `before_release` 检查返回（含错误与拒绝）。独立路由记为 `null`。 |
| `release_authorized_ms` | 创建请求控制至通过校验且未过期的释放批准（位于可选沉淀之后）。独立路由记为 `null`。 |
| 交付 `elapsed_ms` | 创建请求控制至所标记的 HTTP 框架观测节点 |

> [!NOTE]
> 执行器交接与 transport 实际发送起点间存在未记录的微小偏移，因此 `started_ms + response_first_byte_ms` 与相对调用起点的绝对偏移存在微小差异。

`delivery` 记录 HTTP 响应体交付生命周期。在受管路由上，严格模式下的释放批准先于框架交接、首个数据帧与首内容观测。提前转发时，放行检查随后执行。独立路由与降级直通均没有释放批准时间戳。

| 边界名称 | 含义 |
| --- | --- |
| `framework_handoff` | 响应体交予 HTTP 框架 |
| `first_body_frame` | 框架首次轮询到非空 data frame |
| `first_model_content` | 轮询到包含首个可识别模型输出编码字节的 frame |
| `body_completed` | 包装体读取完成 |
| `body_dropped` | 响应体在读取完成前被丢弃 |

- **首内容检测规则**：识别 OpenAI Chat/Responses JSON 及受支持 SSE 输出中的非空 assistant 文本、拒绝字符串、函数调用名称及参数（含 Responses 重放）；仅含 `role`、`usage`、`reasoning`、`error` 或控制信息的事件不触发（`item-added` 事件仅在确实包含函数名或输出文本时触发）。检测器只向观察器传递字节偏移，支持任意 frame 切分，也不修改响应字节。记录基准为首个**编码**内容字节（即使处于 JSON 转义序列中）。按 `early_release` 转发的回复在交接时还没有完整正文：观察器保留已轮询的 frame，最多 256 KiB，直到一个完整的 SSE 事件确定内容边界，随该 frame 报告边界后丢弃这些 frame。
- **缺失语义**：仅控制事件、空体、畸形/不支持输出或轮询到内容前即被丢弃时，不产生 `first_model_content`（缺失代表不可得，而非耗时为零）。由于首个 body frame 可能仅为 `response.created` 等控制帧，消费方应单独读取 `first_model_content`（若同一 frame 同时命中两个边界，两者共用相同时间戳）。上述边界仅观察框架轮询行为，不观测底层 socket 实际写出或客户端接收情况；非流式 JSON 首字节及重放 SSE 输出亦不等同于上游 TTFT。

## 部署与兼容说明

- **日志脱敏**：运维诊断仅输出 TCP/UDS 连接模式，不打印 Core URL、socket 路径、非法 injection 输入值或 steering 文件路径（请直接查看受保护配置文件）。Gateway 返回给客户端的 HTTP 503 `gate_paused` 响应中，`detail` 已统一归一化为 `gate_unavailable`（Core 不可用）或 `malformed_gate_response`（响应畸形），不再输出原始诊断文本，客户端应依据状态码和 `decision` 字段处理；Core 以 400/422 拒绝检查时返回不可重试 HTTP 400（含 `decision=gate_rejected`、Core `code` 与 `reason_codes`，无可用 code 时回退为 `core_http_<status>`；若拒绝响应体超时 2 秒或超过 8 KiB 则回退为可重试 `gate_paused`，401/403/408/409/413/429 亦同）。Gateway 生成的 HTTP 502（`{"decision":"send_indeterminate"}`）响应附带 `x-should-retry: false`，状态码与 JSON 决策体保持不变；确认未发送（`not_sent`）、上游错误透传与其他 Gateway 结果不设置该响应头。当连接在返回 HTTP 响应前关闭（例如受管请求截止时间到期）或发生传输连接错误时，客户端不会收到任何 HTTP 重试提示头；需要单次提交语义的调用方仍须禁用 SDK 对连接错误的自动重试（例如设置 `max_retries=0`），对不识别 `x-should-retry` 的客户端也需显式配置重试策略。
- **消费方兼容**：消费方应兼容顶层 `outcome`、`duration_ms` 的 `null` 值、枚举 `delivery.boundary=first_model_content` 及调用 `terminal` 的 `gate_rejected`，不可假定单次调用产生固定数量记录。原本从 stdout 采集运行日志的部署需改为从 stderr 采集日志、从 stdout 单独解析证据流。本特性无需数据库迁移、新增 HTTP 端点、修改 Python operational 字段或重新生成 OpenAPI。
- **嵌入与 Rust SDK 升级**：自定义同步 sink 回调须保持有界且非阻塞（阻塞 writer 请接入 `JsonEvidenceSink`，每个宿主保留一个实例并在出错时返回 I/O 错误而非 panic）。Rust 集成方需读取 `CallEvidence.usage` 中逐字段的数量与完整性，将 `RawResponse.ttft_ms` 替换为首字节/完整响应字段，并将 `SendOutcome::IncompleteResponse` 视为不确定结果保留进度且禁止重试。
