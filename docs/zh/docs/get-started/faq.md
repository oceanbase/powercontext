---
title: 常见问题
description: 关于制品类型、证据、审核与 Agent 集成的常见问题。
---

# 常见问题

本页回答使用 PowerContext 时的常见问题。系统概念见[核心概念](./core-concepts.md)，具体操作见各工作流指南。

## Artifact 速览

### 各种 Artifact 有什么区别，应该分别在什么时候用？

以 Agent 修复 `amount.py` 中的 CSV 金额解析 bug 为例，七类 Artifact 的定位如下：

| Family | 在修复 bug 过程中扮演的角色 | 适用场景 |
| --- | --- | --- |
| **Atomic Memory** | 保存一条项目约定：“金额以整数分存储；超过两位小数的输入必须拒绝。” | 独立保存和更新事实、偏好、决策或规则，供后续会话检索。 |
| **Topic Memory** | 围绕“CSV 金额处理”整理精度规则、边界输入和讨论依据，提供摘要与详细内容。 | 将同一主题的相关信息组织在一起，先查摘要，再按需展开。 |
| **Profile** | 概括当前 Scope 的背景和协作习惯：“这是财务数据导入项目，团队偏好中文说明和可复现的验证步骤。” | 为后续交互提供用户、团队或项目的整体背景。 |
| **Handoff** | 记录“我已确认 bug 在 `cents()` 函数里；明天由下一个 Agent 跑失败的测试并打补丁。” | 把未完成工作的当前状态交接给另一个 Agent 或会话。 |
| **Experience** | 记录已经验证的教训：“直接调用 `int(Decimal(text) * 100)` 把 `1.999` 静默截断成了 `199`；现在我们在转换前先校验精度。” | 保留基于证据的情境教训。 |
| **Skill** | 保存可复用流程：“如何验证金额转换修复：运行测试夹具、检查边界、记录结果。” | 供其他 Agent 加载并遵循的操作流程。 |
| **Prompt** | 配置本 Scope 的记忆抽取指令，例如“提取金额约束时保留币种、精度和适用条件”。 | 调整支持自定义的操作提示词，并保留配置版本。 |

各类制品都有独立的写入或生成路径，采集一次 Source 不会自动产出全部制品。

按需查阅详细指南：

- [原子记忆](../workflows/atomic-memory.md)与[Topic Memory](../workflows/topic-memory.md)
- [Scope 画像](../workflows/use-profiles.md)与[Memory 与 Handoff](../workflows/memory-and-handoff.md)
- [Experience 与 Skill 的生命周期](../workflows/experience-and-skill-lifecycle.md)与[操作提示词](../workflows/manage-prompts.md)

## Source、Candidate 与知识流水线

### Source、Candidate 和 Artifact 是一条强制流水线吗？

不是。Source 保存输入证据，Artifact 保存有版本的结果，只有需要审核的流程才经过 Candidate：

```mermaid
flowchart LR
  S["Source（证据）"] --> C["Candidate（提案）"]
  A["已有 Artifact"] --> C
  C --> R["Review"]
  R --> P["已批准 Artifact"]
```

- **直接提交**：配置生成模型后，Atomic Memory 与 Topic Memory 可直接从 Source 生成并提交；人工写入（如 `remember_memory` 或通用 Artifact API）也直接提交。
- **按策略或审核提交**：Profile 按 Scope 策略自动提交或进入审核；Experience 和 Skill 的生成提案均通过 Candidate 审核后才成为正式 Artifact。

### pending 状态的 Candidate 会被 `PreparedContext` 召回吗？

不会。pending Candidate 尚未成为正式 Artifact，不参与召回。

`PreparedContext` 只从已提交的制品中筛选，并受权限、生命周期和 assembly 配置约束（例如普通召回只取 `active` Atomic Memory，Profile 需在 assembly 中显式选择）。

### 批准了 Skill Candidate 后，为什么 Agent 还用不了？

批准、导出和执行是三个独立步骤，方便团队控制 Skill 何时、在何处生效：

1. **批准**：在 PowerContext 中创建不可变的 Skill Revision。
2. **导出 / 安装**：将已批准 Revision 写入 Agent 宿主可发现的目录。例如 Codex 使用 `powercontext skill export --target codex`（详见[创建与导出 Skill](../workflows/create-and-export-skill.md)；仅调用 `download_skill_package` 只会下载压缩包）。
3. **发现与执行**：在宿主中确认已识别导出的 `SKILL.md`；实际命令执行由宿主自身权限机制控制。

## Atomic Memory

### Source 和 Atomic Memory 有什么区别？

- **Source**：原样保存的原始证据，例如聊天消息、文件或 HTTP 调用记录。
- **Atomic Memory**：整理后的单条可复用事实、偏好、决策或约束，可显式写入或由模型从 Source 抽取，并通过引用关联依据。

### 通过通用 Artifact API 创建的记忆，能被 `search_memory` 检索吗？

可以。使用 `family=atomic-memory` 创建的记忆与兼容入口效果一致：

| 路径 | 结果 |
| --- | --- |
| `POST /v1/scopes/{scope_id}/artifacts`（`family=atomic-memory`） | 创建 `active` 记忆并同步更新检索索引 |
| `POST /v1/memory/remember` | 通过兼容入口创建 `active` Atomic Memory 并更新索引 |

在役记忆可被 `search_memory` 和 `prepare_context` 召回（受 Scope、权限和查询条件约束）。`family=memory` 已停用，旧集合数据库需先执行[停服迁移](../operate/atomic-memory-migration.md)。

### 修订 Atomic Memory 时旧版本会被删除吗？

不会。修订会创建新的正文 Revision 并推进 head，同时保留生命周期状态与全部历史版本：

- **普通检索**：始终命中在役记忆的当前正文。
- **历史读取与恢复**：旧版本可通过 `GET /v1/scopes/{scope_id}/artifacts/atomic-memory/{id}/revisions/{n}` 精确读取；恢复历史内容会追加新 Revision，详见[原子记忆](../workflows/atomic-memory.md)。

## Handoff

### Handoff 是手动创建的还是 Agent 自动创建的？

两者都支持。应用可在人类决定移交时调用 `handoff_current_work`，Agent 也可在工具流程中提出 Handoff。两种路径均先返回临时预览，只有调用 `commit_handoff` 才会写入持久 Revision。

### 接收方 Agent 怎么知道要做什么？

Handoff 携带结构化字段：目标、带证据引用的当前状态、处置方式（`continuable` / `complete`）、下一步动作以及已声明的遗漏。接收方直接阅读这份结构化记录，无需通读完整历史会话。

## Experience 与 Skill

### Experience 和 Skill 有什么区别？

- **Experience**：经过验证的叙事（情境 → 行动 → 结果 → 教训），说明*当时发生了什么、学到了什么*。
- **Skill**：可复用的操作流程（名称、描述、指令、验证步骤），说明*后续该怎么做*。

常见路径是先批准 Experience，再基于它生成 Skill Candidate，审核通过后导出供 Agent 使用。

### PowerContext 会自动安装 Skill 吗？

不会。Skill 以 Artifact 形式保存在 Server 中，需由应用或 Remote Skill Receiver 显式下载并安装到 Agent 工作目录。

## Middleware、工具与 MCP

### 教程里经常看到“Middleware”，它是什么？

Middleware 在 Agent 的模型或工具调用前后插入钩子。`PowerContextMiddleware` 基于 LangChain 公开中间件 API，在每次模型调用前根据最近一条非空用户消息请求有界上下文，并将标记为不可信历史的上下文块注入当次请求，不替换 Agent 核心循环。

### 什么时候用 Middleware，什么时候用 MCP 工具？

| 接入方式 | 适用方式与连接协议 |
| --- | --- |
| **LangChain Middleware** | 模型调用前通过 HTTP 自动请求上下文，无需等待模型主动发起搜索 |
| **LangGraph 工具** | `powercontext_tools()` 提供原生 LangChain 工具，经 Python HTTP Client 显式读写 Memory，不走 MCP |
| **MCP 工具** | 兼容 MCP 的客户端可发现并调用 Server 工具，可由宿主直接触发或交给模型调用 |

例如用 Middleware 自动召回金额约束，用显式工具保存新确认的规则。详见 [LangChain](../integrations/langchain.md)、[LangGraph](../integrations/langgraph.md) 和[选择接口](../develop/interfaces.md)。

### 接入 PowerContext 需要重写我的 Agent 吗？

不需要。保留现有模型与应用工具，安装适配器并配置到运行中 Server 的连接即可。

以下示例使用异步 API，前置假设如下：

- **连接参数**：`server_url` 为 Server HTTP 地址（远程必须用 HTTPS，明文 HTTP 仅限本机回环），`scope_id` 为已有 Scope，`token` 为裸 Bearer token（无认证时传 `None`）。
- **权限要求**：启用访问控制时，调用方需具备解析 Scope 和执行 Memory 操作的权限，见 [Scope 与访问控制](../workflows/scopes-and-access.md)。

```python
from langchain.agents import create_agent
from powercontext_langchain import PowerContextMiddleware, PowerContextScope

agent = create_agent(
    model,
    tools=application_tools,
    middleware=[PowerContextMiddleware()],
    context_schema=PowerContextScope,
)

result = await agent.ainvoke(
    {"messages": [{"role": "user", "content": question}]},
    context=PowerContextScope(scope_id=scope_id, base_url=server_url, token=token),
)
```

> [!NOTE]
> 上述 `PowerContextScope` 仅配置 LangChain 中间件，不影响独立的 LangGraph 工具。值为 `None` 的字段会改用中间件默认配置；连接无认证 Server 时应省略 token。

### Middleware 注入的内容会污染会话历史吗？

不会。注入的上下文块只作用于当次模型请求，不写入 Agent 状态或 checkpointer。

后续调用按最新用户消息重新请求上下文；普通对话仍由应用自身管理。可选的完整回合采集默认关闭，见 [LangChain 生命周期](../integrations/langchain.md)。

### MCP 是什么？它解决了什么问题？

MCP（Model Context Protocol）统一了兼容客户端发现和调用 Server 工具的方式。当宿主支持 MCP 时，可直接连接 PowerContext 的 `/mcp` 端点（仍需配置连接、认证和 Scope）。

- **`powercontext_tools()` 不依赖 MCP**：其中的 Memory 工具直接调用 HTTP 端点，关闭 MCP 也能正常工作。
- **工具覆盖范围**：MCP 提供面向 Agent 的常用工具子集，完整接口见 HTTP API 与[选择接口](../develop/interfaces.md)。

### 可以同时使用 Middleware 和显式 Memory 工具吗？

可以，但需同步两套配置。LangChain Middleware 和 LangGraph 工具各自定义了 `PowerContextScope` 类；LangGraph 工具不识别 LangChain 的 Scope 对象，会改用 `POWERCONTEXT_LANGGRAPH_*` 环境变量。

对于单 Scope 进程，启动前将两套环境变量设为同一组值即可（不传包内 Scope 对象）：

```python
import os

from langchain.agents import create_agent
from powercontext_langchain import PowerContextMiddleware
from powercontext_langgraph import powercontext_tools

connection = {"BASE_URL": server_url, "SCOPE_ID": scope_id, "TOKEN": token}
for prefix in ("POWERCONTEXT_LANGCHAIN", "POWERCONTEXT_LANGGRAPH"):
    for key, value in connection.items():
        name = f"{prefix}_{key}"
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

agent = create_agent(
    model,
    tools=powercontext_tools(),
    middleware=[PowerContextMiddleware()],
)

result = await agent.ainvoke(
    {"messages": [{"role": "user", "content": question}]},
)
```

> [!WARNING]
> 凭据应来自密钥管理服务，不要硬编码。环境变量为进程级配置，仅在启动时设置一次，不要在多 Scope 并发应用中逐请求修改。详见 [LangChain](../integrations/langchain.md) 与 [LangGraph](../integrations/langgraph.md)。

## 导入与派生外部 Skill

### 已经有现成的 Skill 包，应该选择 `import` 还是 `fork`？

| 模式 | 适用情况 | 实际行为 |
| --- | --- | --- |
| **`import`** | 将现有包原样纳入管理 | 直接按捕获并校验过的包提出候选，保留文件路径和字节内容，无需生成模型 |
| **`fork`** | 基于外部包生成适配当前项目的新指令 | 由生成模型基于原包提出新指令建议（可能返回 `no_op`），可能调整或省略原有脚本和资源 |

两种模式均不修改外部原包，生成的 Candidate 经 Review 批准后才创建 managed Skill Artifact（`fork` 指派生 Skill 提案，不同于 GitHub 仓库 Fork）。

详见[外部 Agent-native Skill](../develop/interfaces.md)与[在 Agent 中安装 Skill](../workflows/configure-agent-skill-targets.md)。

### 导入后再修改外部文件，managed Skill 会自动更新吗？

不会。外部 registration 通过整包 fingerprint 标识扫描时的快照，已批准的 managed Skill Revision 独立保存导入时的内容：

- **修改外部包后**：即使 `SKILL.md` 未变，修改脚本或参考文件也会改变 fingerprint。继续使用旧 fingerprint 解析会返回 `unavailable`，导入会被拒绝，需重新扫描并选择新 fingerprint 显式导入。
- **已批准版本不受影响**：外部 registration 失效后，已批准的受管 Revision 仍可按精确引用读取和下载。

### `fork` 返回 Candidate 后，能直接替代原包使用吗？

不能直接替代。`fork` 生成的新提案可能调整或省略原包中的脚本与资源文件。

审核前请核对候选包清单并先在隔离工作区验证，再按[审核 Candidate](../workflows/review-candidates.md)与[Experience 与 Skill 生命周期](../workflows/experience-and-skill-lifecycle.md)批准导出。

## 还有疑问？

- 概念模型请见[核心概念](./core-concepts.md)。
- 端到端流程请见[工作流](../workflows/index.md)章节。
- API 细节请见 `openapi/powercontext.yaml`。
- 如有疑问或文档疏漏，欢迎[提出 Issue](https://github.com/oceanbase/powercontext/issues/new)。
