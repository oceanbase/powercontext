---
title: 管理 Prompt
description: 按 Scope 修改操作提示词、检查示例并恢复 Prompt 版本。
---

# 管理 Prompt

本指南说明如何按 Scope 自定义后台处理阶段的操作提示词、检查示例并恢复历史版本。自定义 Prompt 可调整提取和总结口径，而输出结构、工具可用性与访问权限仍由服务端契约固定。

> [!NOTE]
> 用户在对话中提交的 Prompt 文本属于 [Source 证据](sources.md)，请在独立工作流中管理。

### 关键 Prompt 行为说明

- **`profile.generate`**：自定义自动或手动 flush 时的画像生成指令，仅影响后续处理窗口。画像的证据边界、人物归属、敏感属性禁止推断和输出契约仍由服务端固定。
- **`atomic_memory.reconcile`**：自定义提取出的 Memory 候选与相关记忆及同窗口先前候选的比较方式：
  - **均为 Auto**：`atomic_memory.extract` 与 `atomic_memory.reconcile` 均为 Auto 时，只有达到已发布相关记忆门槛的先前候选才参与比较；无比较对象的候选直接保留，不发起 reconcile。
  - **任一为 Custom**：每个候选都会与同窗口的全部先前候选一起执行 reconcile。
  - **保留边界**：事实筛选由提取阶段负责；内置 reconcile 仅在比较过程中可能丢弃候选，无比较对象的候选不会经过这第二次判断。

## 编辑与验证

1. 通过 `GET /v1/scopes/{scope_id}/prompts/{prompt_key}` 读取当前配置、内置指令及操作状态。
   未启用的操作仍可读取配置，但保存配置不会启用该操作。由外部组件管理的 Prompt 可能没有可用内置指令。
2. 按 Prompt 内容契约设置 Custom 指令和完整 JSON 输入/输出示例；生成的示例应在保存前检查。
3. 通过 Artifact API 创建或条件替换 Prompt。保存成功产生不可变 Revision；遇到版本冲突时重新读取后再协调修改。
4. 再次运行目标操作并检查输出。保存 Prompt 不会重新处理历史 Sources 或重跑先前操作。

下面以 `atomic_memory.extract` 为例演示首次创建和条件替换。

常见 `prompt_key` 包括：`profile.generate`、`atomic_memory.extract`、`memory.rerank`、`experience.incubate`、`experience.generate`、`skill.generate` 和 `handoff.generate`。

> [!IMPORTANT]
> 提交 POST 或 PUT 前，请先调用 GET 检查目标操作状态。如果状态为 `disabled`、`unsupported`，或当前运行时未配置 Prompt customization provider，保存会返回 `prompt_customization_unavailable`；此时请改用内置 Auto 模式，或先配置支持的运行时。

首次创建 Custom Prompt：

```bash
export POWERCONTEXT_URL=http://127.0.0.1:8000
export POWERCONTEXT_SCOPE_ID='已有的-scope-id'
curl --fail --request POST \
  --header 'Content-Type: application/json' \
  --data '{"family":"prompt","prompt_key":"atomic_memory.extract","content":{"schema_version":"powercontext.prompt.v1","mode":"custom","instructions":"只保存有长期复用价值的决策、约束和事实；每条候选必须引用输入证据。","demonstrations":[]}}' \
  "$POWERCONTEXT_URL/v1/scopes/$POWERCONTEXT_SCOPE_ID/artifacts"
```

再次编辑前读取生效配置和 `artifact_etag`，再把该值作为 `If-Match`：

```bash
prompt_json="$(curl --fail -sS "$POWERCONTEXT_URL/v1/scopes/$POWERCONTEXT_SCOPE_ID/prompts/atomic_memory.extract")"
prompt_etag="$(printf '%s' "$prompt_json" | jq -r '.artifact_etag // empty')"
test -n "$prompt_etag"
curl --fail --request PUT \
  --header 'Content-Type: application/json' \
  --header "If-Match: $prompt_etag" \
  --data '{"content":{"schema_version":"powercontext.prompt.v1","mode":"custom","instructions":"只保存经过核对、可长期复用的决策、约束和事实；每条候选必须引用输入证据。","demonstrations":[]}}' \
  "$POWERCONTEXT_URL/v1/scopes/$POWERCONTEXT_SCOPE_ID/artifacts/prompt/atomic_memory.extract"
```

写入与版本恢复遵循以下规则：

- **首次创建与条件更新**：Prompt 尚不存在时，GET 返回的 `artifact_etag` 为 `null`，应直接调用 POST，不要传空的 `If-Match`。若返回 `409` 或 `412`，请重新 GET 协调后再提交。
- **切回 Auto 模式**：将 `instructions` 设为空字符串、`demonstrations` 设为空数组，系统会自动沿用当前部署的内置指令。
- **恢复历史版本**：系统基于所选历史内容新建不可变 Revision 并保留中间历史；恢复到 Auto 模式时同样应用当前内置指令。

Dashboard 在 `/dashboard/prompts`（可通过 **Profile → 画像生成提示词** 进入）提供 `profile.generate` 的可视化编辑入口，其他 Prompt key 目前在 Dashboard 中为只读：

- 选择 Scope 后，可查看 Auto/Custom 模式、当前生效指令、内置默认值、能力状态以及已保存版本；首次切换到 Custom 模式时以内置默认值为起点。
- 只有当能力状态为 `supported` 时才允许保存新的 Custom 指令；能力为 `disabled` 时仍可查看配置，并可将已有 Custom 配置切回 Auto（保存空 `instructions` 和 `demonstrations`），但无法保存新的 Custom 指令。外部管理的无指令 Prompt 显示为不可用。
- 在 Dashboard 编辑指令会保留已有的 `demonstrations`；保存新版本不会触发模型推理、自动启用生成或重处理历史 Source。
- 遇到创建冲突（`409`）或版本冲突（`412`）时，界面会保留当前草稿并将提交目标刷新为当前 ETag，以便核对后重试。

在 enforced 模式下，创建、替换、切换 Auto 和恢复版本均要求调用者拥有当前 `scope.admin` 权限。Scope 管理角色被撤销后，即使仍拥有 Prompt Artifact 所有权，也不能继续修改它。

要在另一个 Scope 中复用指令，请使用已注册的 `prompt_key` 创建或替换目标 Scope 的 Prompt。
通用 Artifact 发布接口会拒绝 Prompt，返回 `422 / artifact_publication_unsupported`，目标 Scope 保持不变。

应用可通过 `GET /v1/scopes/{scope_id}/prompts/{prompt_key}` 读取生效配置，再使用带条件写入的
[Artifact API](artifacts.md)保存版本。支持的 key、请求结构和示例生成见 [HTTP API](../develop/http-api.md)。

## 部署方系统提示词

在 Server 启动前设置以下环境变量。示例中的两个条目可分别绑定到不同 Scope，用于同一个操作：

```bash
export POWERCONTEXT_SERVER_SYSTEM_PROMPTS='{"personal":{"version":1,"keys":{"profile.generate":"总结资料中有证据支持的长期偏好。"}},"group":{"version":1,"keys":{"profile.generate":"总结资料中有证据支持的团队协作约定。"}}}'
```

在 Server 的 `system_prompts` 设置里配置带名称和版本的条目。条目可以为所有已注册且可自定义的内置 Prompt key
提供默认指导，包括 Atomic Memory 的提取与协调、Topic Memory 的各阶段、Profile 生成、Memory 的提取与重排、
Experience 的孵化与生成、Skill 生成以及 Handoff 生成。内置操作先采用服务端固定约束，再采用选中的默认指导。
Custom 指令和示例附在其后。条目中省略某个 key 时，该操作沿用原有行为。

条目可包含旧版 `memory.extract`，但标准 Server 未接入该生成器。绑定条目不会启用它：
Prompt 读取接口仍返回 `disabled` / `provider_not_configured`，不返回生效的条目 ID。
Server 的 Atomic Memory 处理器使用 `atomic_memory.extract` 和 `atomic_memory.reconcile`；
如需为该处理流程提供指导，请配置这两个 key。

为 `handoff.generate` 使用部署指导时，Handoff 会记录生成时选中的条目 ID 和版本，叠加 Custom Prompt 时也是如此。
绑定 Handoff 指导前，请先将客户端和集成升级至支持这两个字段的版本。采用严格响应校验的旧版客户端（包括
v1.6.3 Python 客户端）可能拒绝含有新字段的 finalize 或 continue 响应。

Server 管理员可用 `GET /v1/scopes/{scope_id}/prompt-assignment` 读取当前 Scope 的绑定。首次绑定时向同一路径
发送 `PUT`，请求体为 `{"entry_id":"personal","expected_revision":0}`。后续修改携带返回的版本，
将 `entry_id` 置为 null 可清除绑定。在 enforced 模式下，这两个接口都要求 `server.admin`。
版本过期返回 `409 / system_prompt_assignment_conflict`。

Scope 的 Prompt 编辑、审查和回滚继续使用 `powercontext.prompt.v1`，绑定有自己的历史。
部署配置移除已绑定的条目时，受覆盖的操作会在调用模型前返回 `system_prompt_entry_missing`。
启用重排时，即使缺失的条目从未配置 `memory.rerank`，记忆搜索（`/v1/memory/search` 和 `/v1/atomic-memory/search`）
以及上下文准备（`/v1/context/prepare`）也可能返回带有该错误码的 `503`。
恢复条目或清除绑定后即可恢复推理。Prompt 读取视图和追踪只报告实际生效的条目 ID 和版本，部署指导正文保留在 Server。

## 原子记忆与经验 Prompt 的证据要求

在 `atomic_memory.extract` 和 `experience.incubate` 的示例中，为每条候选填写非空的 `evidence_ids` 列表。
在 `atomic_memory.reconcile` 中，每个目标只列一次。模型生成写入内容时，如果只看到一条证据，Core 可以补全
缺失或为空的引用列表。例如，窗口中有一条提醒和一条任务结果（Task Outcome），只有任务结果会参与经验孵化。
Core 不会在多个来源之间猜测，也不会替换未知的 ID。经验孵化会拒绝候选或响应顶层的额外字段。
例如，在候选中写成单数 `evidence_id`，或把 `evidence_ids` 放在响应顶层，都会使本次窗口处理失败。
Core 不会为此再次请求模型，游标保持不变。

复核新建的原子记忆时，Core 先从对应候选补全省略的正文和引用，再比较重复的决定。
等价修订只写入一次。修订互相冲突时，旧记忆和游标保持不变。

对于纯文本任务结果，在普通经验字段中说明哪里失败了、后来发生了什么。例如，CSV 导出改用 UTF-8 后通过了
校验，这条经验值得保留。如果引用的任务结果全是纯文本，孵化时会保留经验正文和来源，移除模型额外附加的
`failure` 字段。跟踪失败是否复发要求有匹配的、经过验证且带精确证据的检查或观测。引用结构化任务结果的
候选和直接提交审核的提案如果包含 `failure`，仍须通过这项校验。

## Topic Memory 内容要求

Topic Memory 各阶段的 Prompt 定义版本为 `v2`，内置指令版本为 `v3`。Auto 和自定义生成都必须基于所提供
材料输出具体业务内容，更新时保留仍然有效的历史信息，并将不透明 ID 限制在路由字段内。数量限制为上限，
无需凑满。`probe` 和 `global` 可返回空结果，`evolve` 可返回 `proposal: null`。`temporary` 和
`reduction` 仍需返回非空结果并保留证据。

在 `topic_memory.reconcile` 中，对每个已绑定目标执行一次更新，或将其 `candidate_id` 在可选数组
`keep_candidate_ids` 中列出一次，保留原主题。保留已绑定目标时，其他结果必须覆盖对应草稿的全部证据 ID。
数组也可以列出本组提供的未绑定历史候选。这仅表示保留该候选，不能代替对已绑定目标的决定。
不得列出重复编号、本组未提供的编号或已选作更新的目标。

包含可识别占位模板或纯协调说明输出的自定义示例会被拒绝并返回 `prompt_definition_incompatible`，
推理前解析已有自定义版本时也会检查。已存储的 Prompt 版本保持不变。自定义 Prompt 无法关闭运行时内容
准入。仅提供指令的自定义 Prompt 仍受支持，其输出需通过与 Auto 相同的检查。
