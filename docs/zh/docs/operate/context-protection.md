---
title: 上下文复用与最终准入
description: 复用精确的 Atomic Memory 上下文，并按当前授权检查最终请求与响应。
---

# 上下文复用与最终准入

单次准备上下文并获取短期复用证明后，调用方可在每次模型请求发出前和完整响应交付前核验实际字节。需要完整隐私检查的部署，请先按[推理隐私保护](inference-protection.md)启用 `enforcing` 模式。检查接口本身不调用模型，也不授予模型调用额度，实际请求发送与响应交付由调用方负责。

升级提供该 API 的 Server 前，请遵循[更新或替换安装](../get-started/install-and-run.md#更新或替换安装)中的版本兼容要求；即使关闭保护开关，旧版客户端仍会拒绝新增的能力字段。

## 准备上下文并获取复用证明

`POST /v1/context/prepare` 默认返回 `schema`、`status`、`content` 与 `content_bytes`；传入 `include_reuse: true` 后会附带复用证明：

```json
{
  "schema": "powercontext.prepared-context-with-reuse.v1",
  "context": {
    "schema": "powercontext.prepared-context.v1",
    "status": "ready",
    "content": "<完整的历史上下文>",
    "content_bytes": 26
  },
  "reuse": {
    "schema": "powercontext.context-reuse.v1",
    "constraints": {
      "preserve": ["content", "citations", "trust", "order"],
      "refresh_on": ["permission_change", "source_ineligible", "context_boundary"]
    },
    "expires_at": "2026-10-26T12:05:00Z",
    "binding": "<不透明的加密绑定>"
  }
}
```

实际调用时请原样使用接口返回的正文与 `binding`。传入 `include_receipt: true` 可同时返回无正文的准备回执（位于 `context.receipt`），该回执仅记录准备元数据，与复用证明相互独立。

### 客户端行为与失效条件

- **Python Client 与进程内调用**：Python Client 返回 `PreparedContext` 或 `PreparedContextWithReuse`，读取字段前先检查结果类型。进程内继续使用 `runtime.context.for_scope(scope_id).prepare(request)`；`validate_reuse` 仅核验保留的加密证明，不执行检索或 Embedding，由嵌入式应用自行提供当前授权上下文。
- **Atomic Memory 范围**：复用支持单 Scope、实际选中的 Atomic Memory 与代码证据（`include_code: true`），不支持 context references。接口记录最终选中的当前 revision、生命周期版本与有界历史依赖（合并结果的旧祖先在领域规则允许时保留作为证据）。若根记忆被修订或遗忘、访问权限撤销、引用范围变化、绑定过期、Source 失效或选中了其他 family，复用校验会立即拒绝。
- **代码证据范围**：接口记录每个引用文件的仓库相对路径、SHA-256 摘要以及索引指纹。校验时按与建索引一致的路径和排除规则从当前工作区读取引用文件；一旦被引用文件被修改、删除、不再可索引或仓库不可用，复用即失效（修改未引用文件或重建索引不会影响复用）。代码文件与 Atomic Memory 共用依赖数量上限。
- **加密绑定与密钥管理**：绑定采用认证加密，有效期为 **5 分钟**，最多覆盖 **64 个依赖**和 **8 层祖先**（访问权限仍按请求实时校验）。Server 从现有签名密钥派生独立用途的子密钥并绑定持久 Server 身份，同部署的多进程实例需共享该密钥；进程内 Runtime 默认使用临时密钥，不新增 prompt 或响应缓存表。

## 检查最终载荷

调用 `POST /v1/context/check`（扁平操作名 `check_context`）在两个时机完成校验：

1. `before_send`：在原生协议渲染与缓存参数设置完成后、写出任何模型请求字节之前。
2. `before_release`：在收齐完整原始响应后、向用户交付正文、工具参数或错误内容之前。

两个阶段均沿用根级 `scope_id`、当前认证/委托身份与 Scope/资料权限。`scope.read` 权限不授予模型调用或工具执行权限，请求字段也不能放宽服务端部署策略。

### 请求载荷与位置声明

请求体需提交完整原始 JSON 文本，不接受重新拼装的摘要对象：

```json
{
  "scope_id": "<已有 Scope>",
  "phase": "before_send",
  "target_profile": "coding",
  "payload": {
    "schema": "powercontext.model-json-payload.v1",
    "headers": {"content-type": "application/json"},
    "body": "{\"model\":\"approved-model\",\"max_tokens\":1024,\"messages\":[{\"role\":\"user\",\"content\":\"Hello\"}]}"
  },
  "prepared_contexts": []
}
```

复用上下文时，每个历史准备块需在 `prepared_contexts` 中提交对应 `binding` 与 `powercontext.model-json-text-location.v1` 位置（JSON Pointer 及解码后 UTF-8 文本的 `[start_byte, end_byte)` 区间）：

- 位置必须精准匹配完整准备块，保留历史资料信任包装与原始顺序，并位于受支持的 `user` 消息文本中。
- 将上下文提升至 `system`/`developer` 消息、篡改正文、位置重叠或乱序、遗漏准备块，均会被拒绝；要求包含准备块的目标也不能静默降级为无绑定检查。
- 准入检查不提供脱敏或占位符还原。修改或替换准备块中的姓名、路径或地址会改变字节内容并使既有复用证明失效；任何改写后的载荷都需重新发起准入，本 API 不提供占位符映射或逆向还原权限。

### 目标解析与服务身份边界

同时拥有 `gateway.invoke` 与对应 `scope.read` 权限的已认证**服务主体**，可附加 `X-PowerContext-Resolve-Target: true` 请求头。

Python 调用方使用 `PowerContextClient.check_context(request, resolve_target=True)`：

- 仅当 `before_send` 准许放行时，Core 才从可信 profile 返回 `target_endpoint` 与 `target_protocol`；普通检查和拒绝响应不返回目标地址。若客户端开启 `resolve_target=True` 但准许响应缺少目标字段，客户端会直接拒收。
- Gateway 必须在 `valid_until` 期限前向返回端点发送获准的精确字节；确定未发送成功而重试时必须重新发起检查。目标字段缺失、协议不匹配或准入前 Core 不可用时，一律禁止发出请求。已签发的准入在 `valid_until` 到期前有效，不受随后 Core 短暂不可用或配置变更影响。
- UDS 传输不替代身份认证；远端 Core 必须通过 HTTPS 传递高权限凭据（环回地址允许 HTTP）。目标解析仅绑定上游端点与协议，不负责核验独立配置的服务商凭据背后的账号或区域。Gateway 客户端密钥必须与 Core 服务凭据分开配置；该服务身份不提供逐客户端的 Scope 授权。

### 决策处理、响应转换与流式缓冲

- **决策判断与状态码**：调用方要求完整隐私检查时，必须在返回 `allow` 且 `coverage.complete=true` 时才可执行后续动作。`block` 与 `withhold` 虽然返回 HTTP 200，但同样禁止放行，不可仅以 HTTP 状态码判断结果。载荷或位置不合法返回 422，权限校验失败返回 401/403，正文超限返回 413；必需检查不可用时既不发送也不交付。
- **非强制模式的行为**：在 `disabled`、`shadow` 和 `advisory` 模式下，Core 完成授权与复用核验后可返回 `allow` 与绑定，但 `coverage.complete` 为 `false`。仅当 Gateway 通过可信能力发现确认 Core 明确返回 `enforcing=false` 时才接受不完整覆盖（仍需满足允许决策、有效绑定与未过期期限；能力发现失败时保持严格拒放）。调整 Core 隐私模式后需重启 Gateway 以刷新能力状态。
- **请求与响应绑定关联**：`before_send` 的 60 秒发送期限与 5 分钟响应关联期限分开计算。调用 `before_release` 时需将发送批准的 `binding` 填入 `before_release.request_binding`，连同完整响应载体与 `completion: "complete"` 提交，以再次校验当前策略、身份与准备依赖。交付批准不能用于发送新请求，关联期限也不延长发送期限，且绑定不提供恰好一次执行保证。
- **提前交付**：保护模式为 `disabled` 时，准许的 `before_send` 还会返回 `early_release: true`。这个模式不检查响应，执行器可以在这次请求的响应到达时转发给调用方。许可只属于这一次请求，并在转发任何字节之前确定；Core 不会中断已经在转发的响应。执行器仍要在收齐响应后调用 `before_release`，把完整响应与请求绑定关联起来。`shadow`、`advisory` 和 `enforcing` 不返回这个字段，执行器在 `before_release` 准许之前不交付任何内容。
- **响应转换场景**：若中间件在交付前改写了提供方响应字节，需在 `before_release` 的 `upstream_payload` 中同时携带原始响应，由 Core 同时检查原始 JSON/Responses SSE 与最终交付载荷（两份正文共用响应字节上限）。升级时请先升级 Core 再升级发送 `upstream_payload` 的 Gateway，旧版 Core 会拒绝该未知字段。
- **流式 SSE 支持**：公开载体默认要求完整 JSON；显式开启 `allow_streaming=true` 后，本地 protected transport 另外支持单 choice 的 OpenAI Chat SSE 与以成功 `response.completed` 事件结尾的 Responses SSE，其余流式协议暂缓交付。本地传输层会按字节、超时和并发上限缓冲完整流并完成检查后再交付原始字节（严禁将 SSE 摘要包装为 JSON 当作完整响应）；严格缓冲会推迟首段内容到达调用方的时间。

### 外部执行器参考实现

HTTP over UDS 与远端 HTTP(S) 使用相同的 DTO 结构。仓库内的 `examples/context_protection/external_executor.py` 演示了如何围绕单次精确 JSON 请求落实字节上限、超时取消、期限控制与 `request_binding` 关联。

外部执行器必须在本地保管每次调用对应的 `request_binding`。对于不透明的上游网关，检查覆盖范围仅止于实际观测到的目标端点。

## 能力与成本边界

调用方负责保管并刷新复用元数据。在有效期内复用准备结果可避免重复检索与组装，但该机制不会创建服务端上下文缓存，也不管理供应商侧 KV cache。评估端到端成本时，应同时对比重复准备、精确复用与单次准备基线。

准入响应放行后，应用在执行工具调用或持久化模型生成的事实前，仍需按照业务权限校验具体操作与目标参数；模板占位符仍按普通文本处理，系统不会自动推测缺失值或修正模型已选定的错误操作。
