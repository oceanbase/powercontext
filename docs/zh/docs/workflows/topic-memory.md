---
title: 使用 Topic Memory
description: 生成或写入 Topic Memory，检索主题摘要，并在需要详细证据时读取精确版本。
---

# 使用 Topic Memory

Topic Memory 是面向长期主题的 Artifact family。它把一个 Scope 中持续累积的 Source 处理成 `title`、`summary`
和渐进式展开的 `detail`，适合先定位主题、再按需读取全文；调用方也可以按[管理 Artifact](artifacts.md)中的通用接口
直接提交完整主题内容。它不替代 Memory、Experience、Skill 或 Handoff。

Topic Memory 只属于当前 Scope。Source 被采集后不会同步生成主题，必须由已配置的后台处理能力推进。

它适合回答“关于 Aurora 部署，我们在几次对话中形成了什么决定”这类需要串起多次输入的问题。Topic Memory 属于历史
证据，不会覆盖当前 Prompt、实时项目状态、授权边界或 Agent 的其他指令。

## 生成内容准入

Source 必须包含值得长期保留的信息，才能支持新增 Topic 或 revision。“检查 dashboard”之类的模糊请求并不代表已有结果。
没有持久信息补充或纠正时，处理可以不发布 Topic，并正常推进 Source 游标。

Worker 在二次检索前和协调后检查正文，拒绝可识别的编号占位模板，以及仅描述内部身份协调的内容。
检查组合字段，不禁止某个标识符：真实的 `T-19` 协议或引用 `candidate-0001` 的排查内容仍可使用。
普通身份保留规则无需与证据逐字匹配。模板识别还要求有限模板词汇中的生成段落标签或所提供的内部 ID，协调措辞本身不构成拒绝依据。
常见句末标点、成对强调符号、包裹整个字段的行内代码及引用块不会使编号模板免于检查。
引用支持先检查原始字段，再允许移除这些外层展示格式，不删除标点，也不拼接证据字段。
工作项、协调组件及临时 proposal 等已知阶段 ID 在压缩和协调后仍保留给准入检查。
对于模板原文引用，概要与详情可以分别匹配不同的所引用 Source 或所选准确历史记录。
标题无需特定关键词，未引用 Source 与未选历史记录不能提供引用支持；纯编号占位正文仍会被拒绝。
这些保守规则无法验证任意陈述的真实性，也不保证所有生成内容的语义质量。

任一 proposal 被拒绝时，整个 Window 均不发布，原 Head、检索投影和游标保持不变。
Worker 记录 `invalid_topic_placeholder` 或 `invalid_topic_coordination_content`，并可在现有尝试次数和模型预算内重试。
耗尽预算后保留 Source 和待处理前沿，等待运维修复。重复 flush 或重启不会补充预算。内容拒绝不等于成功 NOOP。

准入适用于自动生成，包括自定义 Prompt。通用 Artifact 接口的直接写入仍使用结构校验。
已有 revision 不会被自动扫描、删除或重写；恢复有用内容前，应先检查准确的历史 revision，再通过通用替换接口追加 revision。

自定义示例仅使用显式证据正文和所选历史 Topic 为模板引用提供支持，中间 proposal 只携带引用，不充当 Source 证据。
`reduce`、`reconcile` 或缺少足够显式证据及所选历史的 `evolve` 示例，即使重复中间输入中的模板文字，也会被拒绝。
请使用具体的解释性正文，或在阶段输入允许时提供支持证据；普通业务内容仍可通过。
已保存的自定义 Prompt 在解析使用时会再次检查，不受支持的示例以 `prompt_definition_incompatible` 失败。
示例 JSON 和阶段 schema 保持不变。

## 与其他上下文能力的区别

| 能力 | 保存内容 | 典型用途 |
| --- | --- | --- |
| Source | 用户输入及其他证据 | 追溯信息来源 |
| Memory | 已整理的持久决策、约束或事实 | 召回一条稳定知识 |
| Topic Memory | 一个持续演进主题的标题、摘要、详情和 Source 引用 | 跟踪跨多次输入的项目主线 |
| Prepared Context | 为一次请求组装的有界结果 | 向 Agent 提供相关历史上下文 |

Topic Memory 不会因为显式写入一条 Memory 就自动生成。它需要有意义的 Source 窗口、满足 Topic 要求的 Generation 配置，
以及已启用的 Topic 处理。模型可以修订已有主题、合并证据，也可以判断本轮不需要发布新主题修订。

已注册的远程 Source Observation 可以与内置 Source 在同一窗口中处理。Topic 处理优先使用已保存的标准文本证据投影，
没有该投影时使用采集的 payload，不要求 Server 安装远程 Source 的本地适配器。发布的修订保留原始 Source 引用，便于追溯。

## 生命周期

```text
Source → 后台处理游标 → flush 请求 → 新建或更新不可变 Topic Memory Revision
      → search 当前 head → get 精确 Revision
```

`flush` 只是持久化一次处理请求，不等待后台处理完成。响应为 `accepted` 表示请求已接受，`idle` 表示 Source
游标已经处于最新状态；两者都不等于某个主题已经生成。

## 开启自动 Topic Memory

可以在配置向导中选择完整记忆，也可以直接配置 Server。Topic Memory 需要：

- 受支持的 Generation 模型和有效的 Provider 凭据；
- 将 `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SCHEDULE_SECONDS` 设为正数，以接纳新的自动处理任务；
- Scope 中存在可归纳的 Source 证据。

Topic Memory 本身不强制要求 Embedding。需要向量或混合检索时，再配置兼容的 Embedding 模型和维度。专用搜索会在每次
响应中返回实际使用的检索模式，并使用部署默认策略。[统一 Artifact 检索](search-artifacts.md)还支持显式模式和已开放的检索参数。

调度周期是接纳间隔，不是完成时限。Topic 生成还受到 Provider 请求超时和 Worker 总超时控制。调度未设置时，不再接纳新的
自动任务，但已经接纳的任务不会因此丢失。使用 SQLite 部署时，配置了 Generation 模型的 Topic Worker 要求持久化的
文件型数据库，不能使用内存 SQLite。完整设置和部署约束见[配置模型与完整记忆](../get-started/configure-models.md)及[配置选项](../operate/configuration.md)。

## 验收一个真实主题

按[快速开始中的 Topic Memory 验收](../get-started/quickstart.md#4-按所选模式验收记忆)完成完整的
Agent 和 Dashboard 检查：

1. 在新会话中发送一条具体的项目决策。
2. 确认同一 Scope 中出现这条输入对应的 Source。
3. 等待配置的检查周期和模型处理，确认出现相关 Topic Memory。
4. 再发送一条相关更新，检查主题内容或修订历史。
5. 使用同一 Scope 开启新会话，用 citation 召回该主题。

不要把 `doctor codex`、readiness 响应或“已经过了一分钟”当作业务验收证据。它们只能说明安装或服务状态，不能证明
Source 采集、生成、发布和新会话召回链路成功。

## 请求处理

调用方需要对目标 Scope 具有 `scope.contribute` 权限。以下 HTTP 示例应使用受信任环境中的 Server 地址和凭据；
启用 Access 时，添加 `Authorization: Bearer <token>` Header。所有请求都要将 `project-a` 替换为同一个真实 Scope ID。

发送 flush 请求：

```http
POST /v1/topic-memory/flush
Content-Type: application/json

{"scope_id":"project-a"}
```

响应只包含 `status`。Source capture、主题生成和索引更新由部署配置的 worker 异步完成；没有配置生成模型或后台
处理能力时，flush 不会凭空产生主题。向量或混合检索是否可用也是部署选项，不由调用方在请求中指定。

## 查询并恢复阻塞的处理

处理额度耗尽后，同一 Scope 后续的 Source 会保留待处理。Supervisor 停止为该 frontier 启动 Worker，仅定期检查
metadata，其他 Scope 可继续处理。普通 flush 和重启不会增加额度。

具有 `scope.read` 权限时，可以查询当前 Cursor、Source head、target 和阻塞记录：

```bash
powercontext --json topic-memory status --scope-id "$SCOPE_ID"
```

状态为 `idle`、`pending` 或 `blocked`。阻塞记录包含准确的 `block_id`、已尝试范围、保留的 target、尝试/请求/token
计数、终止原因 `error_code`、最后错误类别 `last_error_code` 和 UTC 时间 `blocked_at`。仍在执行的第三次尝试可能
成功，因此显示为 pending。旧预算的 `blocked_at` 表示首次观察到阻塞的时间，无法追溯的最后错误类别为 null。
`source_through` 表示准确选择终点，未知时为 null；`budget_source_through` 独立保留累计额度覆盖，导入的历史阻塞
已经没有原预算时也可能为 null。`legacy_source_through` 保留旧 attempts 表中无法证明含义的范围原值，新阻塞中为
null。成功和被取代尝试不形成保留历史；阻塞快照和已接受回执永久可查询，不自动过期。

已有数据库须先执行显式的 [Topic 恢复迁移](../operate/database-migrations.md#topic-memory-恢复-bundle)。普通启动在业务
写入前检查格式，不执行迁移。

修复失败原因后，将返回的阻塞 ID 填入 `BLOCK_ID`。Scope 管理员可显式申请一次新的有限额度，并请求后台处理：

```bash
powercontext --json topic-memory retry --scope-id "$SCOPE_ID" --block-id "$BLOCK_ID"
powercontext --json topic-memory block --scope-id "$SCOPE_ID" --block-id "$BLOCK_ID"
```

retry 需要 `scope.admin` 权限，查询还需要该角色未包含的 `scope.read` 权限。`accepted` 表示请求已提交，不保证生成成功。
重复提交同一个 ID 只返回原接受结果，即使后台处理已关闭也如此，
不会重置后续尝试；尚未重试且已不再对应当前 frontier 的记录返回 HTTP 409。Cursor、target 和 Source 均保留，
恢复后仍可读取原阻塞记录和重试时间。普通 flush、重启的额度语义不变；每次明确接受的 retry 使用相同的三次尝试
和 provider 上限。

Worker 生成期间，手动 replace 或 Dream 可能移动它所基于的 Topic head。此时 Worker 的发布无法通过 head 检查，
不写入任何内容；Worker 将 `head_conflict` 记为该次尝试的最后错误，下一次尝试重新读取 head 后重新计算。这类尝试
不计入三次尝试上限，但其 provider 预留仍然计入。因此 head 持续变化时会以 `window_provider_budget_exceeded`
结束。由于额度通常在某次尝试中途耗尽，阻塞记录的 `last_error_code` 一般也是该原因；`attempts` 很小说明预算主要
消耗在 head 冲突后的重新计算上，而不是失败的尝试。

Python Client SDK 对应方法为 `get_topic_memory_processing_status`、`get_topic_memory_processing_block` 和
`retry_topic_memory_processing`。HTTP 路径分别为 `POST /v1/topic-memory/processing/status`、
`POST /v1/topic-memory/processing/blocks/get` 和 `POST /v1/topic-memory/processing/retry`。这些管理操作不作为 MCP 工具提供。

## 搜索当前主题

搜索需要 `scope.read` 权限，输入 `scope_id`、非空 `query`，可选 `limit`（范围 1–20，默认 10）：

```http
POST /v1/topic-memory/search
Content-Type: application/json

{"scope_id":"project-a","query":"release process","limit":5}
```

响应包含部署实际使用的 `mode`（`fts` 或 `hybrid`）和 `hits`。每个命中包括 `artifact` 精确引用、`title`、
`summary`、可为空的 `snippet`、`score` 和 `matched_by`。此专用搜索只查看当前 Scope 的 Topic Memory head，不跨 Scope
检索，也不接受调用方自选的检索模式。

需要完整 Artifact 结果、显式文本/向量/混合模式、准入、评分阈值或通道原分时，使用[检索 Artifact](search-artifacts.md)。
Topic 的融合参数见[融合算法与参数](search-fusion.md)。专用入口保留原来的摘要响应和 `0`–`100` 评分。

显式向量或混合检索在空 Scope 中也使用配置的 query embedding provider；模型错误及回退行为由请求模式决定。
SQLite 对标题/摘要和详情两个向量通道计算精确最近主题。先检查有界的精确邻居前缀；
取得足够的合格不同 Topic 或已穷尽时即返回，否则用一次完整精确查询替换前缀。
最坏延迟会随资格范围内的 chunk 数增长。距离完全相等时，
边界 Topic 的入选和等距最佳 chunk 的选择不保证遵循全局身份或 ordinal 顺序；这可能改变融合候选和得分，
最终融合得分并列时的排序规则仍然适用。
seekdb/OceanBase 的标题/摘要使用近似检索；详情按各 Topic 当前 chunk 的最小距离排序，
再截取候选和读取正文。该路径扫描资格范围内的 chunk，不保证固定时延；标题通道仍是 ANN，
需要测量实际部署的融合召回率与尾时延。启动保留已有 detail HNSW，新库不创建 detail 图。
详情查询不使用该图；旧库中的已有图仍产生数据库维护成本。

## 读取精确详情

不要根据标题自行拼接最新版本。把搜索结果中的 `artifact`（`family`、`artifact_id`、`revision`）原样传给
`get`，读取不可变快照和直接 Source 证据：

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

响应包含 `title`、`summary`、完整 `detail` 和 `source_refs`。即使主题的当前 head 后续前进，精确引用仍指向同一
历史 Revision，适合审计、引用和渐进式 disclosure。

## 通过通用 Artifact 接口写入

除 Source 处理外，Topic Memory 也使用[管理 Artifact](artifacts.md)中的通用接口：

| 操作 | 路由 |
| --- | --- |
| 创建 | `POST /v1/scopes/{scope_id}/artifacts`（`family` 为 `topic-memory`） |
| 整体替换 | `PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` |
| 列举 head | `GET /v1/scopes/{scope_id}/artifacts/{family}` |
| 读取 head、列举修订、读取精确修订 | `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}`、`.../revisions`、`.../revisions/{revision}` |
| 标签读写与查询 | `GET`/`PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/tags`、`POST /v1/scopes/{scope_id}/artifact-tags/query` |

创建需要目标 Scope 的 `scope.contribute` 权限，请求体提交完整的 `title`、`summary` 和 `detail`。内容不经过语义
生成，主题内容、当前 head、分块和当前部署启用的检索索引会在同一次提交内完成，因此通用读取和专用检索看到的是同一个
主题版本。整体替换需要当前 Scope 的 `scope.admin` 权限，生成下一条不可变 Revision，并且必须携带当前 head 的
`If-Match`。新 Revision 的 `sources` 包含记录本次替换输入的系统 Source，`artifacts` 只包含上一条精确 Revision；
更早的修订以及 Worker 使用过的 Prompt 都沿这条链可达。已存储的修订保留写入时的 lineage。

标签按[使用标签整理内容](manage-artifact-tags.md)管理；Topic Memory 的整体标签使用 `scope.read` 读取、
`scope.admin` 修改。

使用 `POST /v1/artifact-publications` 将精确 Revision 发布到明确选定的 Scope。源和目标 Scope 均需要
`scope.contribute` 权限。首次发布会创建独立的目标 Artifact 并构建检索索引。目标使用自己的标签，不复制源的直接 Source。

在目标 Scope 中复用同一个 `idempotency_key`，可用同一主题的较新 Revision 刷新副本。内容变化时，刷新会追加目标
Revision 并更新检索索引，同时保留 Artifact ID。响应头 `X-Publication-Outcome` 在新建时为 `created`，刷新时为
`replaced`，较旧、已发布或内容相同的 Revision 为 `skipped`。跳过时返回最近一次发布结果。不同的源主题使用同一个键会返回 HTTP 409。

已发布 Revision 的当前详情和精确版本详情都包含 `published_from`，其中记录本次发布选定的源 `scope_id`、
`artifact_id` 和 `revision`。普通主题 Revision 省略此字段。查看来源记录不会授予源 Scope 的访问权限。

## 组装到 PreparedContext

需要把主题摘要注入一次 Agent turn 时，在 `POST /v1/context/prepare` 的 `assembly` 中显式加入
`topic-memory`，例如：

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

省略 `assembly` 时，Runtime 可以沿用默认的 Topic Memory recall（若当前部署和数据可用）；传入空的 sections 会
关闭候选制品召回。PreparedContext 仍是临时结果，不会创建新的 Topic Memory Revision。显式 `assembly: {}` 使用
Memory 和 Experience 默认选择，并排除 Topic Memory。组装结果包含有界的标题、摘要、可选匹配片段、Scope 和精确修订
citation；完整 Topic 详情需要按精确修订读取。完整的 Markdown 分组规则见[准备上下文文本](prepare-context-text.md)。

## 通过 MCP 搜索和读取

MCP 暴露只读的 `search_topic_memory` 和 `get_topic_memory` 工具。Agent 应使用聚焦的查询，并将搜索返回的完整 Artifact
引用原样传给精确读取操作。flush 操作只通过 HTTP 提供，不会暴露成 MCP 工具。

## 当前边界

- 通用接口不接受 Topic Memory delete 或 retire 操作；主题以不可变 Revision 保存，当前 head 由后台处理或显式写入推进。
- Source capture 不会同步生成主题；需要后台处理和相应的生成能力。
- 备份、恢复、worker 可用性和检索故障属于[部署与运维](../operate/index.md)，不是本生命周期的一部分。

## 排查主题缺失或过期

| 现象 | 优先检查 |
| --- | --- |
| 没有 Source | Agent Hook 或 Connector、Server 地址、Token 和 Scope 绑定 |
| 有 Source 但没有主题 | Generation readiness、正数 Topic 调度、Worker 错误，以及证据是否足够有意义 |
| 搜索没有结果 | 当前 Scope、查询文本、检索能力，以及处理是否已经完成 |
| 搜索模式是 `fts` 而不是 `hybrid` | Embedding 地址、模型、维度和检索 Profile |
| flush 后主题仍旧 | flush 只负责异步接纳；检查 Worker 状态，完成后再搜索 |
| 新会话召回不到 | Scope 是否相同、上下文组装策略、精确 citation 和 Agent 集成诊断 |

服务和模型故障见[故障排查](../operate/troubleshoot.md)。游标、重试、预算和部署角色见[配置选项](../operate/configuration.md)及
[Topic Memory RFC](../../rfcs/1417_topic_memory.md)。
