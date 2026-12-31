---
title: 使用 Topic Memory
description: 生成或写入 Topic Memory，检索主题摘要，并在需要详细证据时读取精确版本。
---

# 使用 Topic Memory

本指南面向希望跨多次对话沉淀长期项目主线的开发者与运维人员，说明如何开启自动 Topic Memory、处理阻塞与重试、检索主题摘要，以及通过通用 Artifact 接口读写主题。

Topic Memory 将单个 Scope 内持续累积的 Source 提炼为 `title`、`summary` 和按需展开的 `detail`：先检索摘要，再按精确版本读取详情。调用方也可通过[管理 Artifact](artifacts.md) 的通用接口直接提交完整主题。

> [!NOTE]
> Topic Memory 仅在当前 Scope 内生效。采集 Source 后由后台 Worker 异步提炼，不会同步生成。作为历史证据，读取结果优先级低于当前 Prompt、实时项目状态与授权边界。

## 生成内容准入

仅当 Source 包含值得长期保留的信息（如项目决策、约束变化）时，Worker 才会新建 Topic 或推进 revision；例如“检查 dashboard”这类无持久价值的请求会被跳过，Source 游标照常推进。

### 拒绝与重试机制

- **整窗原子回退**：任一 proposal 被准入规则拒绝时，整个 Window 均不发布，原 Head、检索索引和游标保持不变。
- **错误码与预算**：Worker 记录 `invalid_topic_placeholder` 或 `invalid_topic_coordination_content`，并在剩余尝试次数与模型预算内重试。预算耗尽后 Scope 保留当前待处理前沿等待排查，重复 `flush` 或重启服务不会重置预算。
- **适用范围**：准入校验同样作用于自定义 Prompt 自动生成；通过通用 Artifact 接口直接写入仅做结构校验。已发布 revision 不会被自动修改，如需修正请读取精确历史后通过通用替换接口追加新 revision。

<details>
<summary>展开查看模板拦截规则与自定义 Prompt 示例约束</summary>

- **拦截对象**：Worker 在二次检索前与协调后检查组合字段，拦截编号占位模板和仅描述内部身份协调的内容；不会误伤真实业务标识符（如 `T-19`、`candidate-0001`）。
- **防绕过与引用匹配**：句末标点、强调符号、行内代码或引用块不能绕过编号模板检测。引用支持先校验原始字段，再剥离外层格式标记，但不删标点或拼接字段；工作项、协调组件与临时 proposal 等阶段 ID 在压缩协调后仍保留供校验。概要与详情可分别引用不同 Source 或已选历史记录，未引用的内容不提供支持。
- **自定义 Prompt 示例**：示例仅可引用显式证据正文与已选历史 Topic（中间 proposal 仅传递引用）。`reduce`、`reconcile` 或缺少足够证据的 `evolve` 示例照抄模板文字也会被拒绝。已保存的自定义 Prompt 加载时会重新校验，不兼容则以 `prompt_definition_incompatible` 失败。

</details>

## 与其他上下文能力的区别

| 能力 | 保存内容 | 典型用途 |
| --- | --- | --- |
| Source | 用户输入及其他证据 | 追溯信息来源 |
| Memory | 已整理的持久决策、约束或事实 | 召回一条稳定知识 |
| Topic Memory | 一个持续演进主题的标题、摘要、详情和 Source 引用 | 跟踪跨多次输入的项目主线 |
| Prepared Context | 为一次请求组装的有界结果 | 向 Agent 提供相关历史上下文 |

Topic Memory 依赖有意义的 Source 窗口、兼容的 Generation 配置及后台处理，不会因显式写入单条 Memory 而自动生成。

已注册的远程 Source Observation 可与内置 Source 同窗处理：Worker 优先读取标准文本证据副本，缺失时直接读采集 payload（无需安装远程适配器），发布时保留原始 Source 引用。

## 生命周期

```mermaid
flowchart LR
  S["Source"] --> C["后台处理游标"] --> F["flush 请求"] --> R["新建或更新不可变 Topic Memory Revision"]
  R --> Q["search 当前 head"] --> G["get 精确 Revision"]
```

`flush` 仅提交并持久化处理请求，不等待后台任务完成。响应 `accepted` 表示已接纳，`idle` 表示 Source 游标已全部处理完毕；待后台完成后再检索确认新主题。

## 开启自动 Topic Memory

可在配置向导中选择完整记忆，或直接配置 Server。开启自动 Topic Memory 需满足三项条件：

- 配置受支持的 Generation 模型与有效的 Provider 凭据。
- 将 `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SCHEDULE_SECONDS` 设为正数以接纳新任务。
- Scope 中存在可归纳的 Source 证据。

关键配置与约束如下：

- **可选 Embedding**：Topic Memory 不强制要求 Embedding；需要向量或混合检索时再配置兼容的 Embedding 模型和维度。专用搜索按部署默认策略执行并在响应中返回实际模式，[统一 Artifact 检索](search-artifacts.md) 支持显式模式与高级参数。
- **调度与超时**：调度周期是任务接纳间隔，受 Provider 请求超时与 Worker 总超时控制。取消调度周期后不再接纳新任务，已接纳任务不受影响。
- **SQLite 约束**：配置 Generation 模型的 Topic Worker 要求使用持久化文件型 SQLite 数据库，不支持内存 SQLite。详见[配置模型与完整记忆](../get-started/configure-models.md)与[配置选项](../operate/configuration.md)。

## 验收一个真实主题

按[快速开始中的 Topic Memory 验收](../get-started/quickstart.md#4-按所选模式验收记忆)完成五步端到端检查（`doctor codex` 和 readiness 仅检查安装与服务就绪状态）：

1. 在新会话中发送一条具体的项目决策。
2. 确认同一 Scope 中出现对应 Source。
3. 等待调度周期和模型处理，确认生成相关 Topic Memory。
4. 再发送一条相关更新，检查主题内容或修订历史。
5. 使用同一 Scope 开启新会话，用 citation 召回该主题。

## 请求处理

调用方须对目标 Scope 具备 `scope.contribute` 权限。启用 Access 时添加 `Authorization: Bearer <token>` 请求头，并将示例中的 `project-a` 替换为真实 Scope ID：

```http
POST /v1/topic-memory/flush
Content-Type: application/json

{"scope_id":"project-a"}
```

响应仅返回 `status`。Source 采集、主题生成和索引更新由后台 Worker 异步完成；未配置生成模型或后台处理时，`flush` 不会生成主题。检索模式由部署配置决定。

## 查询并恢复阻塞的处理

处理额度耗尽后，同一 Scope 后续 Source 会保持待处理，Supervisor 停止为该 frontier 启动 Worker，其他 Scope 照常推进。普通 `flush` 和重启不会增加额度。

> [!IMPORTANT]
> 已有数据库须先执行显式的 [Topic 恢复迁移](../operate/database-migrations.md#topic-memory-恢复-bundle)。普通启动仅在写入前校验格式，不执行迁移。

### 查看阻塞状态与发起重试

通常最多尝试三次。新发生的 `model_unavailable`、`model_timeout` 或 `worker_timeout` 触发带抖动和上限的指数退避。下次窗口最多取上次范围的一半，向下取整且至少保留一条 Source。仅这些故障可将同一 Cursor 的总尝试上限延至五次。所有尝试共用 512 次请求和 6400 万 token 额度。永久拒绝和已有阻塞仍需处理。每次成功提交并推进 Cursor 后，下一窗的恢复上限翻倍，直到配置上限。上限为 8 时，连续三次临时故障后若连续四窗成功，窗口依次为 `8 → 4 → 2 → 1 → 2 → 4 → 8`。恢复到 4 时再次发生临时故障，下一窗减为 2。仅因末批剩余数据少不会调低上限。输入和 token 预算仍可限制实际窗口大小。

从首次快速失败开始，默认情况下第二至第五次尝试前的等待时间在加入抖动前依次为 30、60、120 和 240 秒。第五次尝试约在首次尝试后七分半钟开始（计入抖动约 6–9 分钟），还需加上处理和调度耗时。如果第五次仍然失败，即使供应商已恢复，每个受影响的 Scope 也会保持阻塞，直到管理员分别重试。恢复期间 Worker 崩溃会消耗本次尝试并保留供应商额度消耗。第四次崩溃后还剩一次机会，第五次崩溃后不再自动尝试。仅发生崩溃不会增加尝试额度。

如果供应商在批量超过某个阈值时持续失败，每次成功提交后翻倍可能反复触及该阈值。若供应商容量长期受限，可调低配置的窗口上限。

恢复上限与该 Scope 和绑定的 Cursor 原子保存。更换 Worker、重启或切换处理目标后仍会延续。未记录恢复上限的 Cursor 按常规规则选择窗口。自动处理时，只有推进 Cursor 才会获得新的窗口额度。

具备 `scope.read` 权限时，查看当前 Cursor、Source head、target 与阻塞记录：

```bash
powercontext --json topic-memory status --scope-id "$SCOPE_ID"
```

状态为 `idle`、`pending` 或 `blocked`。修复失败原因后，具备 `scope.admin` 权限的管理员可将阻塞 ID 填入 `BLOCK_ID`，显式申请一次新的有限额度并触发后台处理：

```bash
powercontext --json topic-memory retry --scope-id "$SCOPE_ID" --block-id "$BLOCK_ID"
powercontext --json topic-memory block --scope-id "$SCOPE_ID" --block-id "$BLOCK_ID"
```

- **权限与幂等**：`retry` 要求 `scope.admin`，查询需额外具备 `scope.read`。重复提交同一 `BLOCK_ID` 返回原接受结果且不重置后续尝试；若未重试且记录已不再对应当前 frontier，返回 HTTP `409`。
- **额度语义**：`accepted` 表示请求已提交，每次接受的 `retry` 享有相同的尝试次数与 Provider 上限；Cursor、target、Source 及原阻塞记录均持久保留。
- **SDK 与 HTTP 对应**：Python Client 提供 `get_topic_memory_processing_status`、`get_topic_memory_processing_block` 和 `retry_topic_memory_processing`；HTTP 路由分别为 `POST /v1/topic-memory/processing/status`、`POST /v1/topic-memory/processing/blocks/get` 和 `POST /v1/topic-memory/processing/retry`（不作为 MCP 工具提供）。

<details>
<summary>展开查看阻塞记录字段说明与 Head 冲突预算行为</summary>

- **阻塞记录字段**：包含 `block_id`、已尝试范围、保留 target、尝试/请求/token 计数、终止原因 `error_code`、最后错误类别 `last_error_code` 和 UTC 时间 `blocked_at`（仍在执行的最后一次尝试显示为 `pending`）。`source_through` 表示准确选择终点，`budget_source_through` 独立记录累计额度覆盖，`legacy_source_through` 保留旧 attempts 表原值（新阻塞为 `null`）。阻塞快照与回执永久可查。
- **Head 冲突处理**：Worker 生成期间若手动 replace 或 Dream 推进了 Topic head，发布会被 head 检查拦截，记录 `head_conflict` 后重新读取 head 计算。此类冲突不计入尝试次数上限，但计入 Provider 预留预算。临时重试期间发生冲突，会保留扩展额度并以相同的缩小窗口重算。若 head 持续变动，最终以 `window_provider_budget_exceeded` 阻塞（表现为 `attempts` 很小但预算已耗尽）。

</details>

## 搜索当前主题

搜索要求 `scope.read` 权限，提交 `scope_id`、非空 `query` 和可选 `limit`（1–20，默认 10）：

```http
POST /v1/topic-memory/search
Content-Type: application/json

{"scope_id":"project-a","query":"release process","limit":5}
```

- **专用搜索行为**：响应返回部署实际使用的 `mode`（`fts` 或 `hybrid`）和 `hits`，每项包含 `artifact` 精确引用、`title`、`summary`、可空 `snippet`、`score`（`0`–`100`）和 `matched_by`。仅检索当前 Scope 的 Topic head，不支持跨 Scope 或请求级覆盖模式。
- **高级检索入口**：需要完整 Artifact、显式模式、准入控制、评分阈值或通道原分时，请改用[检索 Artifact](search-artifacts.md)（融合参数见[融合算法与参数](search-fusion.md)）。

<details>
<summary>展开查看各数据库后端的向量检索行为</summary>

- **空 Scope 调用**：显式向量或混合检索在空 Scope 中也会调用配置的 query embedding provider，错误与降级行为由请求模式决定。
- **SQLite**：对标题/摘要与详情两个向量通道计算精确最近主题，先检查有界精确邻居前缀，数量足够或穷尽候选时返回，否则执行完整精确查询（延迟随 chunk 数增长）。距离完全相等时，边界 Topic 与代表分块选择不按全局 ID 固定，最终融合得分并列规则仍生效。
- **seekdb / OceanBase**：标题/摘要通道使用近似检索；详情通道按各 Topic 当前 chunk 最小距离排序后截取候选并读正文（需扫描范围内 chunk，建议实测召回与尾时延）。新库不再创建 detail HNSW 图，旧库中保留的图仍产生维护开销但不再用于详情查询。

</details>

## 读取精确详情

请将搜索返回的完整 `artifact`（`family`、`artifact_id`、`revision`）原样传给 `get`，不要按标题自行拼接版本号：

```http
POST /v1/topic-memory/get
Content-Type: application/json

{
  "scope_id":"project-a",
  "artifact":{
    "family":"topic-memory",
    "artifact_id":"topic-release",
    "revision":3
  }
}
```

响应返回 `title`、`summary`、完整 `detail` 和 `source_refs`。即使后续 head 推进，精确引用仍指向同一不可变历史版本。

## 通过通用 Artifact 接口写入

除后台 Source 提炼外，Topic Memory 也支持[管理 Artifact](artifacts.md) 的通用接口：

| 操作 | 路由 |
| --- | --- |
| 创建 | `POST /v1/scopes/{scope_id}/artifacts`（`family` 为 `topic-memory`） |
| 整体替换 | `PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` |
| 列举 head | `GET /v1/scopes/{scope_id}/artifacts/{family}` |
| 读取 head、列举修订、读取精确修订 | `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}`、`.../revisions`、`.../revisions/{revision}` |
| 标签读写与查询 | `GET`/`PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/tags`、`POST /v1/scopes/{scope_id}/artifact-tags/query` |

写入与发布规则如下：

- **直接创建**：要求 `scope.contribute` 权限，提交完整 `title`、`summary` 和 `detail`（不经语义生成）。正文、head、分块与已启用的检索索引在同一提交内生效。
- **整体替换**：要求 `scope.admin` 权限并携带当前 head 的 `If-Match`，生成新不可变 Revision。新版本的 `sources` 包含记录本次替换的系统 Source，`artifacts` 指向前一条精确 Revision，沿此链可追溯更早历史与 Prompt。
- **标签与跨 Scope 发布**：整体标签按[使用标签整理内容](manage-artifact-tags.md)管理（`scope.read` 读取、`scope.admin` 修改）。使用 `POST /v1/artifact-publications` 可将精确 Revision 发布到目标 Scope（需双边 `scope.admin`），在目标 Scope 生成独立身份与检索索引，不复制标签和直接 Source。

## 组装到 PreparedContext

将主题摘要注入单次 Agent turn 时，在 `POST /v1/context/prepare` 的 `assembly` 中加入 `topic-memory`：

```json
{
  "scope_id": "project-a",
  "query": "release process",
  "assembly": {
    "sections": [
      {"family": "topic-memory", "limit": 2}
    ]
  }
}
```

- **默认组装**：省略 `assembly` 时，Runtime 在部署与数据可用时沿用默认 Topic Memory 召回；显式 `assembly: {}` 仅选 Memory 与 Experience，排除 Topic Memory；传入空 `sections` 则关闭候选制品召回。
- **结果边界**：`PreparedContext` 属于临时组装结果，包含有界标题、摘要、可选片段、Scope 与精确 citation，不新建 Revision；读取完整详情须调用精确读取接口。详见[准备上下文文本](prepare-context-text.md)。

## 通过 MCP 搜索和读取

MCP 提供只读的 `search_topic_memory` 和 `get_topic_memory` 工具。Agent 应提交聚焦查询，并将搜索返回的完整 `artifact` 引用原样传入精确读取。`flush` 仅通过 HTTP 提供，不作为 MCP 工具开放。

## 当前边界

- 通用接口不支持删除或退役 Topic Memory；主题以不可变 Revision 保存，当前 head 仅由后台处理或显式写入推进。
- Source 采集不会同步生成主题，依赖后台 Worker 与配置的生成模型。
- 备份、恢复、Worker 可用性与检索故障排查见[部署与运维](../operate/index.md)。

## 排查主题缺失或过期

| 现象 | 优先检查 |
| --- | --- |
| 没有 Source | Agent Hook 或 Connector、Server 地址、Token 和 Scope 绑定 |
| 有 Source 但没有主题 | Generation readiness、正数 Topic 调度、Worker 错误，以及证据是否足够有意义 |
| 搜索没有结果 | 当前 Scope、查询文本、检索能力，以及处理是否已经完成 |
| 搜索模式是 `fts` 而不是 `hybrid` | Embedding 地址、模型、维度和检索 Profile |
| flush 后主题仍旧 | flush 只负责异步接纳；检查 Worker 状态，完成后再搜索 |
| 新会话召回不到 | Scope 是否相同、上下文组装策略、精确 citation 和 Agent 集成诊断 |

服务与模型故障见[故障排查](../operate/troubleshoot.md)；游标、重试、预算和部署角色见[配置选项](../operate/configuration.md)及 [Topic Memory RFC](../../rfcs/1417_topic_memory.md)。
