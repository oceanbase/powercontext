---
title: 上下文历史与隐私检查
description: 将准备好的上下文保留为历史输入，按部署隐私模式检查内容。
---

# 上下文历史与隐私检查

Core 先检查所选 Scope 和资料的访问权限，再准备上下文。Gateway 负责模型路由、凭据、执行和交付。召回块一旦成为历史输入，就不会因时间经过或来源后来变化而使已完成的模型响应失效。完整合同见 [#3047 设计](https://github.com/oceanbase/powercontext/blob/master/docs/zh/design/gateway-context-lifecycle-3047.md)。

## 准备与工具循环

`POST /v1/context/prepare` 返回普通的 `powercontext.prepared-context.v1`，包含 `status`、`content` 和 `content_bytes`。`include_receipt: true` 仍可请求有界、无正文的准备回执。Python 调用方获得 `PreparedContext`；嵌入式调用方使用 `runtime.context.for_scope(scope_id).prepare(request)`。

Gateway 按 Scope、会话和用户回合保存第一次准备结果，包括成功的空结果。同一回合后续工具请求复用相同字节。缓存保留容量限制，但没有五分钟期限，也不依赖 Core 凭据的有效期。来源编辑不会刷新历史召回块。容量淘汰和进程重启仍有原来的限制；本次不增加持久化历史恢复。

## 模式与执行顺序

隐私模式由可信部署配置决定，客户端请求不能将其关闭。

| 模式 | 模型原始输入 | 新准备的召回块 | 模型输出 |
| --- | --- | --- | --- |
| `disabled` | 不扫描 | 不扫描 | 不扫描 |
| `shadow` | 观察，不阻断 | 观察，不阻断 | 不扫描 |
| `advisory` | 观察，不阻断 | 观察，不阻断 | 不扫描 |
| `enforcing` | 通过后才召回 | 通过后才返回该块 | 通过后才交付 |

`shadow` 和 `advisory` 保留不同的配置值和诊断模式名，执行行为相同。修改 Core 隐私模式后需重启 Gateway；不支持运行中切换模式及迁移缓存。

要了解哪些内容会触发拦截，请在 Core 服务端的 `INFO` 日志中查找 `context.privacy.observed`。`stage` 字段区分原始输入（`input`）和新渲染的召回块（`prepared_context`）。事件包含模式和原因码，不记录命中的原文。

普通模式（`disabled`）下，Gateway 按需准备、注入并调用模型，不调用 `/v1/context/check`，模型响应直接返回。

隐私模式下，Gateway 先渲染所有非召回的模型可见输入，包括历史、工具、指导词和协议转换，再检查这些输入。检查发生在**召回、embedding 和查询消歧之前**。Core 单独检查最终渲染的召回块后才返回。Gateway 使用固定分隔符保真注入该块并发送，不执行第三次组装后整包扫描。内部请求和前缀抽取即使不召回，也对其自身完整输入遵循相同模式规则。

`enforcing` 下，原请求检查被拒或不可用时，不召回、不调用模型。召回块被拒或未完成检查时，省略该块，已检查通过的原请求可以无增强继续；这属于准备失败，不是成功的空缓存结果。输出检查被拒或不可用时，不交付、不重新生成。`shadow` 和 `advisory` 的观察失败不增加阻断。

分开扫描覆盖各部分的完整逻辑文本，包括部分内部的解码和文本拼接。不承诺匹配横跨召回块、固定两个换行和原输入边界的任意禁用字符串。这是分开扫描合同明确规定的边界。

在 `disabled` 模式下，网关实时转发受支持的流式响应。在 `shadow` 和 `advisory` 模式下，原生 Chat Completions 流可实时转发，Responses 会缓冲后重放。

在 `enforcing` 模式下，原生 Chat 请求若指定 `stream: true`，网关会在调用模型前返回 HTTP 400 `streaming_unsupported`。使用 Chat 时，请省略 `stream` 或设置 `stream: false`。对于流式 Responses 请求，网关会缓冲完整回复，待输出检查通过后再重放。详见[流式回复](deploy-server.md#流式回复)。

## 无状态内容 API

`POST /v1/context/check` 按传入协议扫描内容，不选择模型、不批准费用、不签发许可，也不重验历史上下文。HTTP 认证和 Scope 访问检查仍然生效；UDS 不能替代认证。

```json
{
  "scope_id": "<existing Scope>",
  "phase": "before_send",
  "protocol": "openai-chat",
  "payload": {
    "schema": "powercontext.model-json-payload.v1",
    "headers": {"content-type": "application/json"},
    "body": "{\"model\":\"example-model\",\"messages\":[{\"role\":\"user\",\"content\":\"Hello\"}]}"
  }
}
```

载体包含原始 JSON 文本。结果使用 `powercontext.context-check.v2`，包含 `phase`、`decision`、`reason_codes`、`coverage`、`policy_version` 和 `mode`。`policy_version` 只用于诊断，不是执行凭据。强制模式调用方要求 `allow` 且覆盖完整，仅 HTTP 200 不表示检查通过。非法请求返回 422，认证或授权失败返回 401/403，载荷过大返回 413。

`before_release` 增加 `completion: "complete"` 和完整输出载体，不依赖之前的调用或发送证明。响应转换改变 provider 字节时，还需通过 `upstream_payload` 提交原始内容类型和正文。Core 检查 provider 响应和交付表示，两者共同计入响应字节上限。支持的 Responses SSE 按原始流检查，不能用未经检查的摘要替代。强制输出扫描需要缓冲完整内容，因此不提供实时流式交付。

[外部执行器示例](https://github.com/oceanbase/powercontext/blob/master/examples/context_protection/external_executor.py) 演示可信模式配置、字节限制、取消和请求期限下的内容 API。路由和传输凭据仍由执行器管理。响应扫描无法撤回已经发给模型的信息，也不能证明 provider 内部路由和保留行为。

## 升级要求

按[配套安装步骤](../get-started/install-and-run.md)同时升级 Server、Gateway 和 SDK。这是 Core API 的不兼容调整，Harness 使用的模型 API 不变。

- 删除 `include_reuse`、`PreparedContextWithReuse`、复用 binding 和 `validate_reuse` 调用，使用普通准备结果。
- 将 check v1 改为 v2 并传入 `protocol`。从相应请求或结果中移除 `target_profile`、`prepared_contexts`、`request_binding`、`binding`、`valid_until`、`correlate_until`、`target_endpoint` 和 `target_protocol`。
- 移除 `X-PowerContext-Resolve-Target`、SDK 的 `resolve_target` 选项，以及 Gateway 专用的 `gateway.invoke` / `gateway.user` 新授权配置。已有的停用角色授权和审计记录仍可读取，不再用于批准 Gateway 执行。现有 Scope 权限仍然必需。移除推理目标配置中废弃的 `require_prepared_contexts`；Core 内部推理的目标、模型和预算配置继续使用。
- 删除要求 Core 审批目标的 `PC_GATEWAY_TARGET_BINDING=required` 配置并在 Gateway 指定上游，否则 Gateway 会拒绝启动。
- 移除 `PC_GATEWAY_DEGRADE`。各模式的行为按上表执行，不再另设回退策略。
- 能力发现报告 `mode`、check v2 和实际载荷限制，不再报告 reuse 版本或类型、凭据或依赖数量限制、发送或关联期限。未知隐私模式不等于关闭隐私。
- 执行证据使用 `released` 和 `response_ready_ms`，替代 `release_authorized` 和 `release_authorized_ms`。普通成功交付不表示 Core 已批准。

不增加兼容许可、续期定时器、依赖快照或数据库迁移。无关的准备回执、bootstrap 状态和分页游标保持原合同。Core 内部受保护推理传输继续执行自己的目标和内容检查。

## 边界

缓存减少保留期间工具循环中的重复检索，但不是 provider KV 缓存，也不保证成本下降。上下文隐私检查不证明事实正确、工具安全或有权执行生成的操作；Harness 仍需在执行前验证操作。现有取消、资源限制和不确定发送禁止重试的规则继续保留。
