---
title: Gateway 调用证据
description: 读取 Rust Gateway 有界、无正文的调用、尝试、usage 与 HTTP 框架观测。
---

# Gateway 调用证据

Rust Gateway 默认向 **stdout** 输出 `powercontext.gateway-evidence.v1` JSON 行，运行日志使用 **stderr**。
无需额外部署观测平台。沿用现有日志采集器的轮转与保留策略；仅将 stdout 重定向到文件不会限制文件大小。

```bash
# 将证据与运行日志分开；采集器应配置有界保留。
./gateway/target/release/pc-gateway | your-existing-log-collector

# 显式关闭证据。启动诊断会说明证据覆盖缺失。
PC_GATEWAY_EVIDENCE=off ./gateway/target/release/pc-gateway
```

生产应用装配 `JsonEvidenceSink`，不再使用测试/演示保留的无界 `BufferedEvidenceSink`。
最多保留 **1024 条排队记录和 1 条写出线程持有的记录**。接收的记录仅含有界标识符、数值和枚举，
序列化后每条含换行不超过 4096 字节。提交使用 `try_send`，队列满时丢弃新记录。
请求侧不执行 I/O，也不等待写出线程退出或队列排空。stdout 卡住最多占用一个写出线程，
不会持续增加线程或队列条目。Gateway 的请求/响应缓冲与并发仍有各自的资源限制。

每行包含 `schema`、`operation=gateway.model_call`、`unit`（`call`、`attempt`、`delivery`）、
`event`（同样的三个值）、`outcome`、`duration_ms`、`evidence` 和 `loss`。进程内累计的 `loss.dropped`、`loss.write_failed`、
`loss.written` 分别统计被丢弃的提交、失败或无法确认的记录写出、完成写入并 flush 的记录，
采样发生在当前行写出之前。恢复后的输出会携带此前的丢失计数；嵌入宿主也能在拥塞时读取
`JsonEvidenceSink.stats()`。执行身份不作为指标标签。
这些记录是尽力输出：溢出可能丢掉终态或尝试记录，失败/部分写入可能损坏一行，进程退出可能丢掉队列内容。
读取器应跳过畸形行和空行；写出失败后，exporter 会先补换行，再写下一条记录。计数随进程重启清零。
没有重放、计费或审计持久性保证，也不建立财务对账、token 节省或任务成功结论。
生产宿主另启动一个独立的 stderr 健康线程，每秒读取一次 `JsonEvidenceSink.stats()`：首次观察到非零
`write_failed` 时以 ERROR 输出 `gateway.evidence.write_failed`，首次观察到非零 `dropped` 时以 WARN 输出
`gateway.evidence.dropped`，每种通知每个 sink 最多一次。任一首次通知同时输出 `gateway.evidence.health`
汇总，此后每 30 秒汇总一次，即使没有新请求、stdout 仍未恢复也继续报告。无丢失的汇总为 INFO，
存在累计丢失的汇总为 WARN。及时报告依赖正常线程调度与可写的 stderr，仍遵循 `RUST_LOG` 过滤。

stderr 事件使用固定消息，仅携带三个累计无符号记录计数：`dropped` 为被拒绝的提交（含非法记录、队列满或断开），
`write_failed` 为失败或无法确认的序列化/写入/flush，`written` 为成功写入并 flush 的记录。
不携带执行身份、writer 异常原文、正文、URL、凭据或路径。计数随进程重启清零，各字段为独立原子快照，
不是对账账本。JSONL 的 `loss` 字段及 schema 保持不变。此输出由 Rust 宿主通过 tracing 管理，
不新增 Python operational 字段，也不修改其 JSON/console 白名单。

stdout 写出卡住不影响健康线程。stderr 卡住最多占用该健康线程；线程在 I/O 前释放 sink 引用，
不维护记录队列，不会延迟证据提交或 sink 销毁。sink 销毁后 reporter 在下一次轮询时退出；
关闭时不 join 任何可能阻塞的线程，因此不保证最终汇总或排空。应独立采集 stderr 与 stdout；
两路输出同时丢失或被过滤时，不能据此推断没有流量。直接使用 `JsonEvidenceSink` 的嵌入宿主负责自身健康报告，
库不会配置日志或自动启动 stderr reporter。
任一线程无法启动时，应用输出固定诊断并使用 Noop，不改变业务结果。

## 运维词汇与 exporter 边界

[Server 运维契约](observability.md)和 [#2388](https://github.com/oceanbase/powercontext/pull/2388)
的托管监控栈使用有界的 operation/unit/outcome 字段。Gateway 证据沿用这些字段的含义，
使用自身所属操作 `gateway.model_call`：统计一次本地托管模型执行，不是 Core 的 `context_check`
application operation，也不是 worker 的 inference generation。
`unit=call` 统计逻辑执行，`attempt` 统计实际 transport 交接，`delivery` 描述本地框架观测。
三种 unit 不能相加，delivery 事件也不能当作额外调用。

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

null 表示分类不可得，不是 `success` 或 `noop`。销毁时存在取消意图不能证明取消原因，因此不投影为
`cancelled`。保留嵌套的 terminal、sending、interruption 和尝试 outcome；通用 outcome 不能替代这些事实。
这里的 `success` 不证明降级输出获得 strict 释放批准、客户端收到、任务采用或任务成功。
顶层 `duration_ms` 复制调用/尝试耗时；delivery 为 null，因为其 `elapsed_ms` 使用不同的起点。

设置 `PC_GATEWAY_OTLP_LOGS=on` 可同时通过 OTLP/HTTP JSON 发送证据。使用
`OTEL_EXPORTER_OTLP_ENDPOINT` 设置接收端基础地址，或用 `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` 设置完整日志地址。
使用 `OTEL_EXPORTER_OTLP_HEADERS` 或 `OTEL_EXPORTER_OTLP_LOGS_HEADERS` 配置认证。参考 Collector 将完整的
Gateway JSON 正文保存在 Loki 的 `service_name="powercontext-gateway"` 日志流中，并继续按字段白名单精简 Server
日志。Gateway stdout 仍可用于本地审计。为采集 stdout 的工具配置轮转和保留期，避免将同一路证据重复采集到同一个 Loki。

OTLP 使用独立的有界尽力导出队列。Collector 故障不改变 Gateway 请求结果或 stdout 输出。`loss` 对象记录 stdout
sink 的计数。Loki 保留期和导出故障可能造成远端副本缺失。`PC_GATEWAY_EVIDENCE=off` 同时关闭两种证据输出。
已采样调用的 OTLP JSON 正文包含 trace ID。使用 `trace_id` 在 Grafana 的 trace 和日志之间跳转。
对于没有采样 trace 的调用，查询 `{service_name="powercontext-gateway"} | json | evidence_call_id="<call-id>"`。
这些 ID 保留在日志正文。

## 关联与覆盖范围

`call_id` 标识一次执行，关联它的 `call`、编号 `attempt` 和 `delivery` 记录。
它在请求控制中生成一次，贯穿执行完成与响应体生命周期。
`request_id_fingerprint` 是已绑定请求 ID 的进程内带密钥指纹；没有宿主关联时为 null。
`target_fingerprint` 是实际传输 URL 的指纹，不是客户端请求的模型或自报目标。重定向仍被禁用。
指纹密钥在进程内随机生成，不是可跨重启使用的身份，也不承诺密码学匿名化。
不输出原始 URL、请求 ID、缓存键、会话 ID、Scope、provider 异常、模型名、凭据、prompt 或响应正文。
记录不证明任务身份或 Source 投影覆盖；除非嵌入宿主另行提供关联，否则没有任务关联能力。

覆盖从 `Executor::run` 被轮询时开始。认证、非法请求体、中间件拒绝以及其他执行前入口错误不在本证据流内。
完整模型响应不代表释放成功。`attempts` 只统计实际交给 transport 的尝试，包含降级发送；
准入过期而未发送时为零。重试沿用同一 `call_id`，只有重新准入后真实发送才增加尝试编号。
不确定尝试不重发。演示接口 `record_not_sent(0, ...)` 的 prepare/capture/降级诊断不导出，
也不被当作模型未发送事实。

## 回合类型

每条 `call` 记录包含 `turn_kind`，表示入口请求尾部的类型：`user_turn`（用户消息）、
`tool_continuation`（工具结果或工具调用条目）、`assistant_only`（不带工具调用的助手消息或其他助手侧条目）、
`empty`（没有消息、system/developer 消息，或只有这类条目）。嵌入式宿主未判定该调用时为 `null`。

Chat 请求以最后一条用户消息为锚点，由其后的尾部判定。Responses 请求把非用户 item 逐字放在 `tool` 承载里，
因此类型取自 item 自身的 `role` 与 `type`：客户端工具调用、其工具结果以及 MCP 审批往返为工具续写，助手消息、
reasoning 一类条目以及服务商已在响应内执行完毕的工具为 assistant_only，没有用户消息且只有 system/developer
条目时为 empty。客户端与网关固定指令会在用户提问之后追加 system/developer 提示，这类尾部不隐藏该用户回合。
判定本身不读取消息正文，不新增 provider 或 Core 请求；只有用户回合会向 Core 查询上下文，其他类型在存在重放
结果时复用本回合已准备的块，否则跳过准备与重放。

`turn_kind` 描述请求本身的形状。当宿主发送的是用户形状但并非回合的请求时，
两者可以同时出现（例如 `user_turn` 且 `internal`）。

执行器还为每次判定输出一条 debug 级结构化事件，字段为 `turn_kind`；需要记录时提高 core crate 的 `RUST_LOG`。
各类型累计次数与跳过准备次数是进程内累计计数器（`Executor::turn_counters()`），不是指标标签或逐记录字段；它们
在进程重启后归零。四类分项计数覆盖每次判定，包括不具备上下文注入资格的请求；跳过准备次数只统计具备注入资格、
尾部不是用户回合且没有可复用结果的请求，也包含追问消歧选择跳过召回的用户回合。这样的调用把 `call` 记录的 `prepare_skipped` 设为 `true`；发起准备或
复用重放结果的调用保持 `false`。服务停止时，生产宿主以 INFO 级输出一条
`gateway turn classification totals` 事件，携带同样的五个计数（`user_turn`、`tool_continuation`、`assistant_only`、
`empty`、`skipped_prepare`）；该事件不含请求身份，`RUST_LOG` 过滤仍然生效。

## 终态与发送事实

调用和尝试记录中的可选 `route` 表示网关入口，取值为 `chat`（Chat Completions）或 `responses`（Responses）。
证据 sink 无法识别入口时省略此字段。

`call` 记录包含 `terminal`、`sending`、`attempts`、`upstream_status`、归一化 `usage`、`internal`、`early_release`、
`core_status`、`core_error_code`、`core_reason`、可选 `interruption` 和计时字段。`internal` 为 true 表示宿主用 `X-PowerContext-Turn: internal` 标记了请求，或网关发起了追问消歧调用。两类调用都经过模型检查，并跳过准备、注入、重放和捕获。消歧调用有独立的 `call_id`。如父请求有请求 ID，消歧调用共享相同请求指纹，其 `turn_kind` 为 null。`core_status`、`core_error_code` 和 `core_reason` 始终存在；除非 Core 以 HTTP 400 或 422 拒绝上下文检查，
它们的值为 `null`。出现时分别携带 HTTP 状态、Core 错误码和有界的原因码，不含请求内容。
终态取值为 `release_authorized`、`blocked`、`withheld`、
`send_indeterminate`、`not_sent`、`gate_paused`、`gate_rejected`、`degraded`、`admission_expired`、`abandoned`。
`gate_rejected` 表示 Core 带请求级原因码的不可重试 400/422 拒绝，归为 `blocked`，不是可重试暂停；只有 access 层错误码的 400/422 仍为 `gate_paused`。
已知生命周期停止编码为 `{"stopped":"deadline_exceeded"}`、`{"stopped":"gateway_shutdown"}`
或 `{"stopped":"request_cancelled"}`。
生命周期快照与证据共享 `pc-gateway-types` 的 `ExecutionTerminal`、`ModelSendState`；
`ManagedOutcome` 只保留一处终态映射。core 与 evidence 现有 Rust 导入名称继续通过重导出提供。
`sending` 独立表示 `no_send`、`definitely_not_sent`、`possibly_sent`、`response_received`。
取得响应后发生释放拒绝或期限过期，仍保留 `response_received` 与已上报的 usage。

执行所有者记录已确认的期限、停机或取消停止。pending 执行 future 销毁时，证据保留所有者的终态和发送事实；
没有已知停止原因的销毁仍记为 `abandoned`。共享取消信号已设置时，销毁观测字段 `interruption` 为
`cancellation_requested`；否则宿主期限已过时为 `deadline_elapsed`，其余情况为 `future_dropped`。
该字段描述销毁时的观测，共享执行终态标识已确认的停止原因。证据层不新增取消权或定时器。
传输中取消保持 `possibly_sent` 和未知 usage，不能记成 `not_sent`。

Gateway 经 Core 许可、在回复到达时就把它转发给了客户端时，`early_release` 为 true（见
[流式回复](deploy-server.md#流式回复)）。这样的调用里，`terminal`、`release_decision_ms` 和 `release_authorized_ms`
描述的是客户端拿到回复之后完成的放行记录与沉淀，不是交付之前的关卡：`release_authorized` 以外的终态表示回合没有
沉淀，不表示回复没有交给客户端。交给框架的内容以 `delivery` 记录为准。回复完整之后才交付的调用，这个字段都是 false。

每个 `attempt` 包含 `attempt`、`outcome`、`started_ms`、`duration_ms`、`upstream_status`、归一化
`usage`、`response_first_byte_ms`、`response_complete_ms`。
结果取值为 `possibly_sent`（pending 发送被中断）、`delivered`、`upstream_error`（完整 HTTP 响应且状态码 >= 400）、
`connect_refused`、`rejected_locally`、`lost_after_handoff`、`timeout_awaiting_response`、`buffer_limit_exceeded`。
部分响应失败保留已观察到的状态码与首字节时间，完整响应时间和 usage 保持未知。
`timeout_awaiting_response` 包含等待响应头超时和读取正文超时（含已经收到部分正文）；
`lost_after_handoff` 表示其他传输/正文读取失败。两者均不允许自动重试。
transport 交付完整响应后，解码或释放失败不会丢掉 usage。
响应缓冲区超限时，调用记录为 `withheld`、发送事实为 `possibly_sent`，仅有一次 `buffer_limit_exceeded` 尝试；
usage 与完整响应时间未知，保留已观察到的状态码和首字节时间。不释放响应前缀，也不重试，降级直通同样遵循此行为；
`early_release` 的调用里，回复已经转发到结束，缺少的只是沉淀和放行记录。
容量限制的拒绝结论与可能计费事实分别保留。

可选字段 `request_body_bytes` 记录补充上下文、渲染及协议转换完成后交给 HTTP 客户端的最终请求体字节数，
不含 HTTP 头或分帧。连接被拒绝时仍可知道交接大小，即使上游收到零字节。请求构建失败、未到达 HTTP 客户端、
或使用 CLI 传输时，大小未知。发送前拦截没有尝试记录。只有收到真实上游响应头才有 `http_status`。
取消保留已观测到的传输事实。HTTP 正文读到 EOF 即可得到完整响应时长，后续适配失败也会保留该值。
CLI 尝试可在 `response_complete_ms` 中记录执行时长，但没有 `http_status`，也不计入 HTTP 延迟。
已采样 trace 的 `upstream.send` span 带有对应的 `attempt` 序号。

### Session 指纹

设置 `PC_GATEWAY_SESSION_EVIDENCE=on` 后，调用、尝试、交付记录及已采样的根 span 会加入
`session_fingerprint`。Gateway 使用已识别的带命名空间宿主会话 ID 和所选 Scope 派生指纹。随机密钥
属于当前 Gateway 进程及其配置的 Core 连接。相同会话与 Scope 可关联至进程重启。不同进程、Scope 和
宿主身份命名空间各有独立的关联范围。没有宿主会话 ID 的调用和内部回合省略该字段。这包括只有上游缓存键
或使用历史推导身份进行准备结果重放的调用。

Session 通过 Loki 日志 JSON 正文查询。指纹不进入指标标签或 Loki 流索引。该值供运维人员关联记录，
本身不授予访问权限。能查询遥测后端的人可以读取指纹及关联的运维记录。使用带认证的监控栈，限制查看权限，
并按监控栈保留期管理已有观测。

## Usage 映射

`usage_mapping` 为 `open_ai_chat` 或 `open_ai_responses`，由实际线格式 renderer 选择，不使用客户端模型名。
无法识别 renderer 时 mapping 为 null、usage 保持未知。
`usage.input`、`usage.output`、`usage.cache_read`、`usage.cache_write` 各有 `tokens`（非负整数或 null）
与 `completeness`（`known`、`estimated`、`unknown`、`reconciled`）。当前只输出 provider 明确报告的
`known` 或 `unknown`，不执行估算或对账。

| 数量 | OpenAI Chat | OpenAI Responses |
| --- | --- | --- |
| 输入 | `usage.prompt_tokens` | `usage.input_tokens` |
| 输出 | `usage.completion_tokens` | `usage.output_tokens` |
| 缓存读取 | 按顺序取 `usage.prompt_tokens_details.cached_tokens`、`usage.input_tokens_details.cached_tokens`、`usage.prompt_cache_hit_tokens` 中第一个有效数量 | `usage.input_tokens_details.cached_tokens` |
| 缓存写入 | 未知 | 未知 |

输入数量**包含**缓存输入；不能把缓存读取再加到输入上，也不能从已上报的输入字段减掉它。
Claude Code print-mode 适配器收到原生 usage 后使用 `anthropic`。它直接读取 `cache_read_input_tokens`、
`cache_creation_input_tokens` 和 `output_tokens`。读取、写入以及未缓存 `input_tokens` 均已知时才相加得到总输入。
参见 [Anthropic 提示缓存契约](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)。
其他当前适配器的缓存写入保持未知。适用字段均缺失、为 null、格式无效或为负数时，数量为未知。
明确上报的零为已知零。
仅有 `total_tokens` 不能确定输入/输出数量。SSE 只使用 Chat usage chunk 中明确的 usage 对象或 Responses
事件的 `response.usage`，保留最后一个对象，不累加累计 chunk。SSE usage 缺失或无法解析时保持未知。
SSE 媒体类型在分离参数后按大小写不敏感方式比较。usage 与首内容检查只忽略流开头的一个 UTF-8 BOM；
首内容偏移仍对应包含 BOM 的原始输出字节。响应字节与原始 Content-Type 保持不变。
这不会扩展 Core 接受的流式协议范围。

## 计时与 HTTP 交付

所有时长使用单调时钟，单位为毫秒，向下取整。null 表示不可得。

| 字段/边界 | 含义 |
| --- | --- |
| 调用 `duration_ms` | 创建请求控制至执行终态/销毁，包含创建控制后的入口耗时 |
| 尝试 `started_ms` | 创建请求控制至交给 transport |
| 尝试 `duration_ms` | 交给 transport 至得到传输结果或 future 销毁 |
| `response_first_byte_ms` | 从等待响应头**之前**的 transport 发送起点至首个非空 HTTP 正文 chunk |
| `response_complete_ms` | 从同一 transport 起点至完整缓冲响应；转发中的回复同样会缓冲 |
| `upstream_ttft_ms` | 始终为 null；HTTP JSON/SSE 字节无法证明模型首 token |
| `release_decision_ms` | 创建请求控制至 before-release 检查返回，包含错误与拒绝 |
| `release_authorized_ms` | 创建请求控制至通过校验且未过期的释放批准，位于可选 capture 之后 |
| 交付 `elapsed_ms` | 创建请求控制至所标记的框架观测 |

执行器交接与 transport 自身的发送起点不同，两者的精确偏移没有记录。
`started_ms + response_first_byte_ms` 或 `started_ms + response_complete_ms` 不能得到精确的调用相对时间戳。

`delivery` 在获准/降级响应体放入 HTTP 响应时报告 `framework_handoff`，框架首次轮询取出非空 data frame
时报告 `first_body_frame`，取出包含首个可识别模型输出编码字节的 frame 时报告 `first_model_content`，
包装的 body 报告完成时为 `body_completed`，观察到完成之前被丢弃时为 `body_dropped`。
strict 模式的释放批准先于框架交接、首个 data frame 与首内容观测；`early_release` 的调用里它在这些观测之后。降级响应没有释放批准时间。

首内容边界识别 OpenAI Chat/Responses JSON 与所支持 SSE 输出中的非空 assistant 文本、拒绝字符串、
函数调用名称及参数，包含 Responses 重放。仅含 role、usage、reasoning、error 及其他控制信息的事件不触发。
item-added 事件若确实包含函数名或输出文本，也可以建立内容边界；仅凭事件名称不能建立。
定位器检查实际发送的完整缓冲正文，只把字节偏移交给观察器。按 `early_release` 转发的回复在交接时还没有完整
正文：观察器保留已轮询的 frame（最多 256 KiB），直到一个完整的 SSE 事件建立内容边界，随该 frame 报告边界后丢弃。观察器累计已轮询 data 字节，支持任意 frame
切分，不保留正文，不改变响应字节。记录的是包含首个**编码**内容字节的 frame，该字节可能属于 JSON 转义，
不等待完整解码字符或完整 SSE 事件。

仅控制事件、空、畸形或不支持的输出没有 `first_model_content` 事件；在轮询到内容 frame 之前丢弃 body
也不产生该事件。缺失表示证据不可得，不是耗时为零；消费方还须考虑 sink 丢失计数。
首 body frame 可能只有 `response.created` 等 SSE 控制信息，因此 G8 必须单独读取 `first_model_content`。
同一 frame 同时包含两种边界时，两条记录可以使用相同时间戳。
这些边界都不证明 socket 写入、客户端收到、呈现或采用。当前宿主无法观察实际 socket 写出。
非流式 Responses JSON 的首字节及重放的 SSE 输出不是 provider TTFT。

## 部署与兼容

运维诊断只说明 TCP/UDS 连接模式，不输出配置的 Core URL 或 socket 路径。
非法 injection 配置不输出输入值；steering 文件拒绝使用固定原因，不包含文件路径。
运维人员应从受保护配置中检查端点和路径。
新增顶层 `outcome`、`duration_ms` 字段，嵌套领域记录保持原有含义。消费方必须接受 null 分类，
包括 abandoned 执行与 delivery 观测。
新增 `delivery.boundary=first_model_content` 值，穷举匹配枚举的消费方需要接受该值，
不能假定每次调用的记录数量固定。调用 `terminal` 同样新增 `gate_rejected`，穷举匹配终态的消费方也需要接受。
原来从 stdout 采集人类可读 tracing 的部署，需要改为采集 stderr，并单独解析 stdout 证据。
无需数据库迁移、新 HTTP 端点、Python operational 字段或 OpenAPI 重新生成。
该 JSON schema 独立于 Server 的 Python 日志白名单与现有 exporter。
Gateway 客户端可见的 HTTP 503 `gate_paused` 响应中，Core 不可用错误的 `detail` 归一化为
`gate_unavailable`，Core 响应畸形错误的 `detail` 归一化为 `malformed_gate_response`，不再暴露原始诊断文本。
客户端不应依赖原来的自由文本 detail，应使用状态码和 `decision` 处理结果。
Core 以 400/422 拒绝检查时，网关改为返回不可重试的 HTTP 400，响应体含 `decision=gate_rejected`、可用的
Core `code` 和 `reason_codes`；Core 未给可用 code 时回退为 `core_http_<status>`。拒绝响应体超过 2 秒或 8 KiB 时只剩状态、没有 Core envelope，
同样回退为可重试的 `gate_paused`；401/403、408、409、413 和 429 也走该路径。
自定义嵌入 sink 的同步回调必须有界、不阻塞且不执行 I/O；将阻塞 writer 接入 `JsonEvidenceSink`，
每个宿主保留一个 sink。自定义 writer 应返回 I/O 错误，不应 panic。
Rust 集成改为读取 `CallEvidence.usage` 中逐字段的数量与完整性，不再读取演示记录原来的扁平 token/completeness 字段。
不存在生产记录存储迁移。集成需将 `RawResponse.ttft_ms` 替换为明确的首字节/完整响应字段，并将
`SendOutcome::IncompleteResponse` 视为不确定结果，保留其进度，禁止重试。
