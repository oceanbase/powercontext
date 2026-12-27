# API readiness and background processing

## English

When the local Artifact Processing Supervisor is the only failing check, `GET /health/ready` returns HTTP 200
with `status: degraded`. Load balancers can keep serving requests on an `all` instance while background work is delayed.
A failed Runtime, database, or enabled authentication or access check still yields HTTP 503 with `status: not_ready`.

On both 200 and 503 responses, scripts that previously used HTTP 503 to detect background faults should inspect
`checks["artifact_processing_supervisor"]` when present. A value of `degraded` signals a local Supervisor fault.
Overload (`server_overloaded`), an unbound Runtime, or a failed Runtime probe can leave this check absent.
Record the Supervisor as unobserved in that case and keep the API's 503 alert active. For separate background
processes, use the [Supervisor metric](../../docs/en/docs/operate/observability.md#processing-metrics).

## 中文

仅本地 Artifact Processing Supervisor 降级时，`GET /health/ready` 返回 HTTP 200 和 `status: degraded`。
即使后台加工延迟，负载均衡器也可以继续向 `all` 实例转发请求。Runtime、数据库或已启用的认证或访问控制检查失败时，
仍返回 HTTP 503 和 `status: not_ready`。

原先通过 HTTP 503 识别后台加工故障的脚本，在收到 200 或 503 时，若存在 `checks["artifact_processing_supervisor"]`，
可根据其值判断本地 Supervisor 是否降级（`degraded`）。过载（`server_overloaded`）、Runtime 未绑定或 Runtime
探测异常时，响应可能缺少此项。此时将 Supervisor 记为未观测，并保留 API 的 503 告警。对于独立的后台进程，请使用
[Supervisor 指标](../../docs/zh/docs/operate/observability.md#后台处理指标)。
