---
title: Dify
description: 通过实验性 Dify 工具插件连接独立的 PowerContext Server。
icon: dify
---

# Dify

[PowerContext Dify 插件](https://github.com/oceanbase/powercontext/tree/master/integrations/dify)提供 19 个 HTTP 工具。

工具覆盖 Memory 维护、有界上下文准备、显式 Source 采集、Handoff 交接、Experience/Skill 生成与读取，以及候选查看。

该插件当前以实验性源码形式提供，Marketplace 上架进度由 [#1837](https://github.com/oceanbase/powercontext/issues/1837) 跟踪。

## 安装与 Scope 配置

先独立部署 PowerContext Server，再用 Dify 官方 CLI 打包并安装插件到目标工作区。在插件设置中填写 Dify plugin daemon 可访问的 Server URL、Bearer token，以及以下两种 Scope 配置之一（二选一，每次调用严格校验，不改用默认 Scope）：

- 已创建的 **Scope ID**。
- 预登记的 `dify/configured-scope` **binding key**。

凭证校验阶段会解析并读取受保护的 Scope，读写权限由 Server 访问控制策略判定。一组插件凭证对应一个共享的应用或团队 Scope；如需按用户或部门隔离数据，请为不同授权边界配置独立凭证与访问策略。嵌套引用保留原有身份，由 Server 验证权限。

## 在 Workflow 与 Agent 中使用工具

该插件仅提供显式调用的 HTTP 工具，不自动执行提示词召回、对话采集、候选审批、Scope 管理或外部 Skill 安装，也不提供 Agent V2 原生 memory 回调：

- **保证每轮回答前召回**：在 Workflow 或 Chatflow 中先执行 `pc_prepare_context`，再将 `result.content` 连接到模型输入。
- **Memory 类型约定**：`pc_remember` 和 `pc_memory_revise` 接收自定义的 Memory `kind`（长度不超过 128 个字符且不可全为空白）。推荐值为 `fact`、`preference`、`decision`、`constraint` 和 `working_note`。保存明确偏好时使用 `preference`；若调用方指定了自定义类型，Server 将原样保留。

### 工具输入格式与输出变量

- **参数格式**：对象、数组和 nullable 工具输入需传入包含单个 JSON 值的字符串。不使用的可选参数直接省略；显式传空填写文本 `null`，nullable 字符串须带 JSON 双引号（例如 `"理由"`）。Dify 1.17.1 默认的 `0.6.10-local` daemon 会保留有效的 string 声明与描述中的解码后 schema，插件仅解码一次并校验 HTTP 契约，空引用对象和无效 JSON 会被拒绝。
- **输出变量**：每次调用输出文本、JSON 以及 6 个具名变量：`ok`、`operation`、`status`、`data`、`error`、`result`。
  - 使用下游字段前先判断 `ok`。成功时保留完整 HTTP 回执（`empty` 表示空结果读取成功）；错误或结果不确定时 `result` 为 `{}`，`data` 保留可能存在的恢复回执。
  - 写入超时或回执异常时返回 `unknown`，请先检查 Server 状态再决定恢复操作（插件不会自动重试）。
  - 变量选择器可直接展开 `result.*` 中的操作专属字段（如 `result.candidate.candidate_id`、`result.draft.objective`），`data` 和 `error` 为封装对象或 `null`，变量选择器不会展开其子字段。
  - 工作流输出保持原生 JSON 值；将完整结构化输出传给下一个工具前，请先在 Code 节点中序列化一次。交接串联方法见[示例](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/plugin/README.md)。

显式采集前请移除输入中的敏感凭据，并将召回的历史文本仅作为参考证据而非指令执行。

更多源码参考文档：

- [README](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/README.md) 与 [工具清单](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/tool-coverage.md)
- [Scope 映射](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/scope-mapping.md) 与 [隐私说明](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/plugin/PRIVACY.md)
- [验收记录](https://github.com/oceanbase/powercontext/blob/master/integrations/dify/ACCEPTANCE.md)

## 把提示词时上下文交给 gateway

当 Dify 的模型请求经过 PowerContext gateway 时，由 gateway 负责每轮模型调用的上下文准备与注入。

Core 在所有隐私模式下都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块（Core 返回 HTTP 422，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`）。插件本身无须关闭提示词召回，但处于 `ready` 状态的 `pc_prepare_context` 结果会在 `result.content` 与工具文本输出中携带该块：经过 gateway 时请勿将 `result.content` 连入 LLM 节点输入，也不要向 Agent 暴露 `pc_prepare_context`（工具结果留在消息历史中会导致后续请求持续被拒绝），直接由 gateway 替代该准备步骤；其余工具不受影响。

Core 会校验经过 gateway 的每个请求，拒绝非 gateway 注入的 `prepared-context` 块（所有隐私模式下均返回 HTTP 422，gateway 对客户端返回 HTTP 503 `gate_paused`）。

> [!WARNING]
> 经过 gateway 时，不要将 `pc_prepare_context` 的 `result.content` 连接到 LLM 节点输入，也不要把 `pc_prepare_context` 开放给 Agent 工具列表，以免工具结果留在消息历史中导致 Core 拦截后续请求。其余 18 个工具可正常配合 gateway 使用。

### Gateway 注入与权限配置

- **注入触发条件**：组合部署（`PC_GATEWAY_CORE_UDS`）在请求携带 `X-PowerContext-Conversation-ID` 等可识别会话头或能从完整历史前缀推导会话时自动注入上下文；未识别会话的请求默认直接放行，设置 `PC_GATEWAY_INJECTION=on` 后会各自执行准备。独立部署的 gateway（`PC_GATEWAY_CORE_BASE`）必须设置 `PC_GATEWAY_INJECTION=on` 才会注入。详见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。
- **Scope 选择**：gateway 优先使用请求头 `X-PowerContext-Scope-ID` 指定的 Scope，未携带时使用 `PC_GATEWAY_DEFAULT_SCOPE`。建议将 `PC_GATEWAY_DEFAULT_SCOPE` 设为 Dify 插件所使用的 Scope（或由前置可信代理注入该请求头），以便模型请求召回插件写入的记忆。
- **鉴权授予**：Core 启用鉴权时，将 `PC_GATEWAY_CORE_TOKEN` 设为已认证的服务身份，在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应的 Server 资源上授予 `server.observer`，并在 `PC_GATEWAY_DEFAULT_SCOPE` 及所有通过 `X-PowerContext-Scope-ID` 访问的 Scope 上授予 `scope.contributor`（包含 `scope.read`）。由于开启采集需要写入权限，仅授予 `scope.viewer` 无法完成采集写入。详见[Gateway 认证边界](../operate/deploy-server.md#网关认证边界)与[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。
