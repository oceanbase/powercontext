---
title: Memory 与 Handoff
description: 了解长期项目 Memory 与临时工作 Handoff 的不同用途和边界。
---

# Memory 与 Handoff

本指南帮助开发者与团队负责人区分长期项目 Memory 与临时工作 Handoff 的适用场景，并介绍用于新会话启动定位的可选连续性提示。PowerContext 通过这两种机制分别负责跨任务的知识沉淀与单次任务的进度转交。

## Memory：长期项目知识

Memory 保存后续任务仍可能需要的、可独立理解的信息，例如决策、约束、当前状态和下一步。它属于项目 scope，可被检索，
也可以修订或停用；修订和停用保留历史，不会静默覆盖旧记录。

用户明确要求保存时，Codex 才应写入 Memory。Prompt Hook 会采集提示词作为 Source 证据，但采集不等同于自动创建
Memory，也不应为了复制当前提示词而额外写入一条 Memory。

## Handoff：临时工作交接

Handoff 将一个任务当前的目标、已验证进度、阻塞项、下一步和证据组织为可交给接手者的临时内容。它需要显式准备、检查
和完成；接手者应收到完整的 Prepared Handoff，并先核对当前代码和指令。

Draft 和 Prepared Handoff 默认不是长期项目知识。只有用户明确要求保留某个里程碑时，才提交 Handoff。

## 可选的连续性提示

新会话可以通过 Python Client、HTTP（`POST /v1/handoff/hint`）或已提供该操作的 MCP 连接，显式调用
`prepare_handoff_hint`。返回标准四字段 PreparedContext，其中包含紧凑的历史定位信息。
现有上下文准备和续接操作不会自动请求提示。

```python
from powercontext.http import PrepareHandoffHintRequest

hint = await client.prepare_handoff_hint(
    PrepareHandoffHintRequest(scope_id=scope_id, selection="exact", revision=committed.reference)
)
if hint.status == "ready":
    host_context = hint.content
```

### 选择目标与权限

- **`selection="exact"` / `"latest"`**：优先传入精确的已提交 Revision；仅在确认 Scope 对应目标工作流时使用 `latest`。两者均需对选定 Handoff 拥有 `artifact.read` 和 `handoff.evidence.inspect`（无需通用 Scope 读权限）。
- **`selection="prepared"`**：传入完整的 `prepared` 交接值，要求调用方拥有 `scope.read`。其 `base` 仅指向完成交接时观察到的已提交版本；`prepared` 不提供精确 Revision 引用或服务端读取句柄，收件方必须持有完整交接值。
- **证据准入**：引用的 Source 证据必须在原始来源 Scope 中可用且符合条件（发布到其他 Scope 的 Handoff 同样遵守）；通用证据 API 仍沿用各自权限。

### 内容与字节预算

- **汇总内容**：包含历史目标、处置状态、完整的下一步及引用、已知遗漏和选定证据引用。生成过程不调用模型、不概括转录，也不注入原始 Source 正文。
- **阻塞任务保护**：对阻塞工作，只有完整提示能放入预算时才包含全部已记录 state，否则整段省略，避免基于残缺 state 误判原因。
- **字节预算**：默认 `max_bytes` 为 2,000 UTF-8 字节（可选 `1–4,000`），涵盖信任声明、边界、标签、转义与引用，不含外层 HTTP JSON 编码。
- **空结果与错误**：完整提示超限、`latest` 无交接或引用证据不可用时，返回 `status="empty"`、`content=null`、`content_bytes=0`，绝不截断。非法选择、认证失败、无权限或服务故障返回原错误。

> [!NOTE]
> 提示仅作为**历史定位参考**。收到提示后，接收方仍需读取完整精确 Handoff、核验引用证据并检查当前仓库与指令。宿主应校验响应结构与实际 UTF-8 字节数，启动预算充足时原样注入 `content`，不足时整段省略。

## 如何选择

| 你的需求 | 使用 |
| --- | --- |
| 后续项目工作仍需了解一项决策、约束或下一步 | Memory |
| 把正在进行的任务完整交给另一个任务、会话或模型 | Handoff |
| 记录用户当前提示词作为处理证据 | 让 Prompt Hook 采集 Source |
| 保存已经验证、需要长期复用的交接里程碑 | 经用户要求提交 Handoff，或保存为 Memory |

无论使用哪一种，都不要存储密钥、访问令牌或其他敏感信息。使用 Handoff 的具体步骤见
[在 Codex 中交接工作](handoff-with-codex.md)。
