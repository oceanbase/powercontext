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

- `null` 表示分类不可得（非 `success` 或 `noop`）。future 销毁时即便检测到取消信号，也因无法确认实际中断原因而保持 `null`（不归类为 `cancelled`）。详细状态请结合嵌套的 `terminal`、`sending`、`interruption` 与尝试 `outcome` 判断；顶层 `outcome=success` 仅反映上游状态码或释放流程正常。
- 顶层 `duration_ms` 复制 `call`/`attempt` 耗时（`delivery` 置 `null`，因其 `elapsed_ms` 起点不同）。
- 托管 Collector 默认接收 Server OTLP 日志并按白名单字段裁剪，**不采集** Gateway stdout，且会丢弃嵌套的 `schema`/`evidence`/`loss`。若需保留完整 JSONL，请直接接入具备有界保留策略的日志采集器并自行验证查询链路。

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

`call` 记录包含 `terminal`、`sending`、`attempts`、`upstream_status`、归一化 `usage`、`internal`、`core_status`、`core_error_code`、`core_reason`、可选 `interruption` 与计时字段（`internal=true` 表示宿主用 `X-PowerContext-Turn: internal` 标记了请求，或网关发起了追问消歧调用；两类调用都经过模型检查，并跳过准备、注入、重放与回合捕获。消歧调用有独立的 `call_id`，若父请求有请求 ID 则共享相同请求指纹，其 `turn_kind` 为 `null`；`core_status`/`core_error_code`/`core_reason` 仅在 Core 以 HTTP 400/422 拒绝上下文检查时携带对应状态、错误码和有界原因码，不含请求内容，其余情况为 `null`；`gate_rejected` 表示 Core 带请求级原因码的不可重试 400/422 拒绝并归入 `blocked`，仅 access 层错误码的 400/422 保持 `gate_paused`）：

- **`terminal` 取值**：`release_authorized`、`blocked`、`withheld`、`send_indeterminate`、`not_sent`、`gate_paused`、`degraded`、`admission_expired`、`abandoned`，以及生命周期停止编码 `{"stopped":"deadline_exceeded"}`、`{"stopped":"gateway_shutdown"}`、`{"stopped":"request_cancelled"}`。生命周期快照与证据共享 `pc-gateway-types` 中的 `ExecutionTerminal`、`ModelSendState`（`ManagedOutcome` 仅保留单一终态映射，现有 Rust 重导出名称保持兼容）。
- **`sending` 与销毁观测**：`sending` 独立记录 `no_send`、`definitely_not_sent`、`possibly_sent` 或 `response_received`（获取响应后即便释放被拒或过期，仍保留 `response_received` 及已知 usage）。pending future 被销毁时保留所有者已确认的终态和发送状态；无已知停止原因的销毁记为 `abandoned`，`interruption` 依据当时信号记为 `cancellation_requested`、`deadline_elapsed` 或 `future_dropped`。传输中途取消维持 `possibly_sent` 与未知 usage。
- **`attempt` 结果与缓冲区超限**：每个 `attempt` 记录 `attempt`、`outcome`（`possibly_sent`、`delivered`、`upstream_error`、`connect_refused`、`rejected_locally`、`lost_after_handoff`、`timeout_awaiting_response`、`buffer_limit_exceeded`）、`started_ms`、`duration_ms`、`upstream_status`、归一化 `usage`、`response_first_byte_ms` 与 `response_complete_ms`。`timeout_awaiting_response`（含等待响应头及读取正文超时）与 `lost_after_handoff` 均禁止自动重试；部分响应失败保留已观察到的状态码与首字节时间，响应体超限时调用记为 `withheld`、`sending` 为 `possibly_sent` 并仅产生一次 `buffer_limit_exceeded` 尝试（不释放响应前缀、不重试，降级直通亦然）。

## Usage 映射

`usage_mapping` 由实际线格式 renderer 决定（`open_ai_chat`、`open_ai_responses` 或无法识别时为 `null`），不依赖客户端模型名。

`usage.input`、`usage.output`、`usage.cache_read`、`usage.cache_write` 均包含 `tokens`（非负整数或 `null`）与 `completeness`（仅输出上游明确上报的 `known` 或 `unknown`，不做本地估算）：

| 用量字段 | OpenAI Chat | OpenAI Responses |
| --- | --- | --- |
| 输入 | `usage.prompt_tokens` | `usage.input_tokens` |
| 输出 | `usage.completion_tokens` | `usage.output_tokens` |
| 缓存读取 | `usage.prompt_tokens_details.cached_tokens` | `usage.input_tokens_details.cached_tokens` |
| 缓存写入 | 未知 | 未知 |

- 上述输入字段已包含缓存读取 Token，切勿再与缓存读取相加或从中扣除；不会把 Anthropic 缓存字段猜测映射为 OpenAI 字段。缺失、畸形或负数计为未知，明确上报的 `0` 记为已知零，仅含 `total_tokens` 无法推导输入输出拆分。
- SSE 仅读取 Chat usage chunk 中的明确 usage 对象或 Responses 的 `response.usage`（保留最后一个有效对象而不累加）。SSE 媒体类型剥离参数后大小写不敏感匹配；usage 与首内容检测仅跳过流开头的单个 UTF-8 BOM（首内容字节偏移仍以含 BOM 的原始字节为准），响应体与 `Content-Type` 原样透传。

## 计时与 HTTP 交付

所有计时均采自单调时钟，单位为毫秒并向下取整（不可得时为 `null`）：

| 字段/边界 | 含义 |
| --- | --- |
| 调用 `duration_ms` | 创建请求控制至执行终态/销毁，含入口准备耗时 |
| 尝试 `started_ms` | 创建请求控制至交给 transport |
| 尝试 `duration_ms` | 交给 transport 至得到传输结果或 future 销毁 |
| `response_first_byte_ms` | 从等待响应头**之前**的 transport 发送起点至首个非空 HTTP 正文 chunk |
| `response_complete_ms` | 从同一 transport 起点至完整缓冲响应 |
| `upstream_ttft_ms` | 始终为 `null`（HTTP JSON/SSE 字节到达时间与上游模型首 token 生成时间语义不同） |
| `release_decision_ms` | 创建请求控制至 `before_release` 检查返回（含错误与拒绝） |
| `release_authorized_ms` | 创建请求控制至通过校验且未过期的释放批准（位于可选 capture 之后） |
| 交付 `elapsed_ms` | 创建请求控制至所标记的 HTTP 框架观测节点 |

> [!NOTE]
> 执行器交接与 transport 实际发送起点间存在未记录的微小偏移，因此 `started_ms + response_first_byte_ms` 与相对调用起点的绝对偏移存在微小差异。

`delivery` 记录 HTTP 响应体交付生命周期（strict 模式下释放批准先于框架交接、首个 data frame 与首内容观测；降级直通无释放批准时间戳）：

| 边界名称 | 含义 |
| --- | --- |
| `framework_handoff` | 响应体交予 HTTP 框架 |
| `first_body_frame` | 框架首次轮询到非空 data frame |
| `first_model_content` | 轮询到包含首个可识别模型输出编码字节的 frame |
| `body_completed` | 包装体读取完成 |
| `body_dropped` | 响应体在读取完成前被丢弃 |

- **首内容检测规则**：识别 OpenAI Chat/Responses JSON 及受支持 SSE 输出中的非空 assistant 文本、拒绝字符串、函数调用名称及参数（含 Responses 重放）；仅含 `role`、`usage`、`reasoning`、`error` 或控制信息的事件不触发（`item-added` 事件仅在确实包含函数名或输出文本时触发）。检测器仅向观察器传递字节偏移，支持任意 frame 切分而不缓存或修改正文；记录基准为首个**编码**内容字节（即使处于 JSON 转义序列中）。
- **缺失语义**：仅控制事件、空体、畸形/不支持输出或轮询到内容前即被丢弃时，不产生 `first_model_content`（缺失代表不可得，而非耗时为零）。由于首个 body frame 可能仅为 `response.created` 等控制帧，消费方应单独读取 `first_model_content`（若同一 frame 同时命中两个边界，两者共用相同时间戳）。上述边界仅观察框架轮询行为，不观测底层 socket 实际写出或客户端接收情况；非流式 JSON 首字节及重放 SSE 输出亦不等同于上游 TTFT。

## 部署与兼容说明

- **日志脱敏**：运维诊断仅输出 TCP/UDS 连接模式，不打印 Core URL、socket 路径、非法 injection 输入值或 steering 文件路径（请直接查看受保护配置文件）。Gateway 返回给客户端的 HTTP 503 `gate_paused` 响应中，`detail` 已统一归一化为 `gate_unavailable`（Core 不可用）或 `malformed_gate_response`（响应畸形），不再输出原始诊断文本，客户端应依据状态码和 `decision` 字段处理；Core 以 400/422 拒绝检查时返回不可重试 HTTP 400（含 `decision=gate_rejected`、Core `code` 与 `reason_codes`，无可用 code 时回退为 `core_http_<status>`；若拒绝响应体超时 2 秒或超过 8 KiB 则回退为可重试 `gate_paused`，401/403/408/409/413/429 亦同）。
- **消费方兼容**：消费方应兼容顶层 `outcome`、`duration_ms` 的 `null` 值、枚举 `delivery.boundary=first_model_content` 及调用 `terminal` 的 `gate_rejected`，不可假定单次调用产生固定数量记录。原本从 stdout 采集运行日志的部署需改为从 stderr 采集日志、从 stdout 单独解析证据流。本特性无需数据库迁移、新增 HTTP 端点、修改 Python operational 字段或重新生成 OpenAPI。
- **嵌入与 Rust SDK 升级**：自定义同步 sink 回调须保持有界且非阻塞（阻塞 writer 请接入 `JsonEvidenceSink`，每个宿主保留一个实例并在出错时返回 I/O 错误而非 panic）。Rust 集成方需读取 `CallEvidence.usage` 中逐字段的数量与完整性，将 `RawResponse.ttft_ms` 替换为首字节/完整响应字段，并将 `SendOutcome::IncompleteResponse` 视为不确定结果保留进度且禁止重试。
