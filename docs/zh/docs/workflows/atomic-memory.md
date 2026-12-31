---
title: 使用 Atomic Memory
description: 创建、搜索、修订和恢复独立记忆，并接入旧 Memory API。
---

# 使用 Atomic Memory

本指南面向需要精确版本追踪、状态流转和细粒度合并的开发者，说明如何通过 HTTP API 与 Python runtime 管理独立的 `atomic-memory` Artifact，以及如何从旧 Memory API 迁移。

Atomic Memory 将每条事实、偏好或决策保存为独立 Artifact：正文 revision 不可变，生命周期状态单独维护。显式创建与修订直接落盘，不调用生成模型；配置了 Embedding 后，发布时同步生成检索向量。

> [!IMPORTANT]
> 如果部署此前使用旧集合数据库，请先完成[停服迁移](../operate/atomic-memory-migration.md)。

## 创建、读取和修订

以下 HTTP 示例中，`S` 表示已有 Scope ID，`M` 表示创建响应返回的 Artifact ID。所有请求均使用 `Content-Type: application/json`，启用鉴权时携带部署要求的 Bearer token。

### 创建记忆

向 `POST /v1/scopes/S/artifacts` 提交正文：

```json
{
  "family": "atomic-memory",
  "content": {
    "schema": "powercontext.atomic-memory.v1",
    "kind": "decision",
    "text": "公开 API 保持异步。",
    "description": "公开 API 保持异步"
  }
}
```

服务端分配 Artifact 身份、创建 revision 1 并返回正文 `ETag`。写入校验规则如下：

- **类型名称（`kind`）**：由应用自定义，上限 128 字符。
- **正文规范化（`text`）**：新写入先做 Unicode NFC 规范化并去除首尾空白，结果须非空且不超过 8192 个 UTF-8 字节。
- **历史保留**：已有正文与历史版本按原样读取；恢复旧版本时保留当时正文，不重新套用规范化规则。
- **合并标记**：普通写入不接受合并标记 `creation`。

### 读取与修订

使用以下接口查看当前版本与历史记录：

| 操作 | 接口 | 说明 |
| --- | --- | --- |
| 读取当前正文 | `GET /v1/scopes/S/artifacts/atomic-memory/M` | 返回当前正文与 `ETag` |
| 读取精确历史 | `GET /v1/scopes/S/artifacts/atomic-memory/M/revisions/1` | 始终返回指定历史版本 |
| 列出所有版本 | `GET /v1/scopes/S/artifacts/atomic-memory/M/revisions` | 查看完整内容历史 |

修订时，向 `PUT /v1/scopes/S/artifacts/atomic-memory/M` 提交完整正文，并将刚读取到的正文 `ETag` 放入 `If-Match` 请求头：

```json
{
  "content": {
    "kind": "decision",
    "text": "公开 API 保持异步，内部同步适配器另行提供。",
    "description": "公开 API 异步，内部同步适配器独立提供"
  }
}
```

提交成功后会生成下一条正文 revision。缺少 `If-Match` 返回 `428 precondition_required`，`ETag` 过期返回 `412 revision_conflict`，此时请重新读取并协调正文后再提交。

## 当前状态与遗忘

调用 `GET /v1/scopes/S/artifacts/atomic-memory/M/state` 查询当前精确 `artifact` 引用、`state`、`state_version` 和 `merged_into_id`。

该接口的 `ETag` 同时编码正文 revision 与状态版本，支持 `If-None-Match` 和 `304`；修订正文仍需使用正文读取接口的 `ETag`。

| 状态 | 含义 |
| --- | --- |
| `active` | 参与普通搜索和上下文召回 |
| `forgotten` | 正文和历史保留，可恢复在役 |
| `merged` | 作为合并输入被冻结；`merged_into_id` 指向合并结果 |
| `retired` | 退出当前使用，不能编辑或恢复；如需重新采用正文，应创建新 Artifact |

遗忘记忆需调用 `POST /v1/atomic-memory/lifecycle`，并将状态查询返回的精确引用和 `state_version` 原样带回：

```json
{
  "scope_id": "S",
  "target": {
    "artifact": {"family": "atomic-memory", "artifact_id": "M", "revision": 2},
    "state_version": 0
  },
  "state": "forgotten"
}
```

- **版本替换**：请将示例中的 `revision` 与 `state_version` 替换为实际读取值。
- **状态与修订边界**：遗忘不增加正文 revision；当前 lifecycle 接口仅接受 `forgotten`。普通 Replace 可修订 `active` 或 `forgotten` 正文并保持原状态，但 `merged` 与 `retired` 不可直接修订。

## 搜索和管理列表

### 专用搜索入口

向 `POST /v1/atomic-memory/search` 提交查询，适合日常召回和仅持有单条 Artifact 读权限的调用者：

```json
{"scope_id": "S", "query": "公开 API", "mode": "text", "limit": 10}
```

检索模式与行为如下：

- **模式与前提**：`mode` 支持 `text`、`vector`、`hybrid`（默认 `text`）；向量与混合模式要求已配置匹配的 Embedding profile，否则返回 HTTP `422`，`error.code` 为 `artifact_search_not_supported`。
- **结果范围**：仅返回 `active` 记忆。`hits[].memory` 包含正文、精确 Artifact 引用和状态版本，并附带 `score` 与 `matched_by`；引用结果时请保留 `memory.artifact`。
- **分数含义**：每条命中都带有 `matched_by` 和 RRF 排名分 `score`（单路最大 1/61，混合最大 2/61）。将 `include_scores` 设为 `true` 可额外返回 `matched_by` 中各路的 `scores`，以及响应顶层的 `fusion` 和 `reranked`。该选项默认为 `false`，不影响过滤、排名分和结果顺序。`scores.vector.similarity` 是余弦相似度，`scores.vector.distance` 是单位向量之间的欧氏距离，`scores.text.relevance` 是归一化到 0 到 1 的文本相关性。`fusion` 固定为 `rrf`。`reranked` 为 `true` 表示最终顺序由重排模型决定，此时 `score` 仍是精排前的值。
- **相似度下限**：`min_similarity` 只在 `mode` 为 `vector` 或 `hybrid` 时生效，取值为 0 到 1，省略或传 `null` 时使用默认值 0.3。默认的 `text` 模式会忽略该参数，混合检索的文本路也不受影响。OceanBase 和 seekdb 对 ANN 找到的候选应用阈值。
- **后端向量实现**：seekdb 与 OceanBase 使用原生近似最近邻（ANN）检索，Scope、`kind` 和 `tag` 过滤在截断条数前执行；SQLite 使用按 Scope 分区的 sqlite-vec 精确 KNN。
- **向量完整性核查**：服务启动时核查向量部署完整性；普通 Top-K 查询校验选中结果，抽取阶段的完整阈值枚举与精确恢复探测则要求范围内向量完整，且在所有后端保持精确。

> [!TIP]
> 在 seekdb 或 OceanBase 上使用 ANN 检索时，近似搜索可能遗漏精确最近邻。建议结合所用 Embedding 模型与过滤选择率实测召回率与延迟。

### 统一 Artifact 搜索入口

需要完整 Artifact 结构或高级融合参数时，改用 `POST /v1/scopes/S/artifacts/atomic-memory/search`（要求 `scope.read` 权限）：

- **参数能力**：默认文本检索，支持 `filters`、准入控制、RRF 排名常数与权重、`min_score` 和可选评分元数据；默认返回 10 条，上限 100 条。
- **响应差异**：`results` 返回不可变的 `content` 和 `lineage`，与专用搜索返回当前状态的 `hits[].memory` 不同。
- **评分与重排**：检索评分归一化到 `[0, 1]`，通道原分为实际 BM25/MATCH 相关性或 L2 距离。已配置的重排器会自动生效，请求体不开放 `rerank` 参数。

更多检索参数见[检索 Artifact](search-artifacts.md) 与[融合算法与参数](search-fusion.md)。

### 管理列表

向 `POST /v1/atomic-memory/list` 列出指定状态的记忆（不接受语义查询）：

```json
{
  "scope_id": "S",
  "states": ["active", "forgotten", "merged", "retired"],
  "kind": "decision",
  "limit": 50
}
```

- **默认筛选**：未传 `states` 时仅列出 `active` 记忆；响应 `items` 包含当前正文与状态。
- **分页与过滤**：存在 `next_cursor` 时，保持 Scope、主体和过滤条件不变继续翻页。搜索与列表均支持 `kind`、`tags` 与 `tag_match: "all" | "any"`，条数范围为 1–100。
- **标签管理**：读写标签请使用[Artifact 标签接口](manage-artifact-tags.md)，目标格式为 `{type: "artifact", family: "atomic-memory", artifact_id: "M"}`。

## 在 Dashboard 中对比相似记忆

两条在役记忆可能分别写着项目需要 Python 3.11 和 Python 3.12。要确认它们说的是不是同一个环境，请在 Dashboard 中打开其中一条，
然后选择**查找相似记忆**。在此之前不会执行任何搜索。只有在役记忆，并且你能读取整个 Scope 时，才会显示这个操作。

每次搜索或重试只向 `POST /v1/atomic-memory/search` 发送一个 `text` 请求，搜索当前 Scope，使用所打开版本的正文和 `limit: 6`，
不需要 Embedding 提供方。查询最多容纳 8,192 个字符，正文更长时页面会说明已截短。所打开的记忆不论哪个版本都不会出现在结果中，
其余在役记忆按返回顺序最多显示五条，每条都链接到对应的精确版本。搜索失败时可以重试，不会显示为没有结果。

选择**对比**，即可并排阅读两段正文及其 ID、版本和类型：

| 标记 | 含义 |
| --- | --- |
| `−`、删除线 | 仅出现在所打开记忆（左侧）中的文字 |
| `+`、双下划线 | 仅出现在相似记忆（右侧）中的文字 |
| `↵` | 仅一侧有的换行 |
| 斜线单元格 | 该侧没有这一行 |

两段正文完全相同时，页面会明确说明。两段长文本差异过大、无法逐词标记时，会整体标记不同的部分。

对比始终使用所选的两个版本。如果其中一条记忆后来有了改动，页面会注明它的当前版本，并继续显示所选版本。如果所选版本已无法读取，
页面会指出是哪一个，不会用其他版本代替。切换 Scope、打开另一条记忆或失去访问权限都会清除结果。
页面任何位置发现访问权限已失效都会触发清除，例如刷新**产物处理概览**时；如果只是暂时故障，结果会保留。

匹配结果只是基于文字的建议。页面不会给出重复概率，也不会判断两条记忆是否冲突。搜索和对比不会改变内容、标签或生命周期状态。

## 合并与恢复

### 合并多条记忆

调用 `POST /v1/atomic-memory/merges` 将至少两条 `active` 记忆合并为一条新记忆，须传入每条输入的精确引用、状态版本以及合并后的正文：

```json
{
  "scope_id": "S",
  "inputs": [
    {"artifact": {"family": "atomic-memory", "artifact_id": "A", "revision": 1}, "state_version": 0},
    {"artifact": {"family": "atomic-memory", "artifact_id": "B", "revision": 3}, "state_version": 2}
  ],
  "content": {"kind": "decision", "text": "公开 API 异步，内部适配器可同步。"}
}
```

服务端创建结果 `C` 并将 `A`、`B` 置为 `merged`。合并输入自动成为精确 Artifact 依据，额外依据可放入 `source_refs` 和 `artifact_refs`。合并与恢复均会校验全部目标权限，写入目标须归当前主体所有。

### 直接恢复与级联撤销

调用 `POST /v1/atomic-memory/restorations` 恢复记忆：

```json
{"scope_id": "S", "target": {"artifact_id": "B"}}
```

不同状态的恢复语义如下：

- **恢复 `forgotten`**：使其重新回到 `active` 状态；若目标已为 `active` 且未指定 `revision`，则返回 `changed: false` 且不追加版本。
- **恢复 `merged`**：撤销冻结该目标的后续合并链。例如 `A+B→C`、`C+D→E` 时，恢复 `B` 会让 `A`、`B`、`D` 重新在役，`C`、`E` 退役；普通下游 Artifact 和 Source cursor 不随之回滚。
- **版本追加规则**：每个实际恢复或退役的记忆都在原身份下追加新 revision（当前 revision 加一）。恢复输入默认采用被冻结时的正文，指定 `target.revision` 时采用所选历史正文。
- **历史保留**：旧版本与原始合并关系保持不变，精确历史读取返回原内容，当前读取与检索跟随恢复后的新版本。

### 预览影响范围与撤销合并

在执行复杂恢复前，先调用 `POST /v1/atomic-memory/restoration-previews` 查看影响范围：

```json
{"scope_id": "S", "operation": "restore", "target": {"artifact_id": "B", "revision": 3}}
```

预览响应返回 `preview_token`、`expires_at`、当前链终点 `endpoint`、待恢复 `restore`、待退役精确引用 `retire` 与 `undo_merge_results`。

预览不加锁，也不写入待审批记录。确认后，用同一主体、Scope、`operation` 和 `target` 提交 `preview_token`：

```json
{
  "scope_id": "S",
  "operation": "restore",
  "target": {"artifact_id": "B", "revision": 3},
  "preview_token": "复制预览响应中的原值"
}
```

- **响应字段**：成功返回 `changed`、恢复后的精确 `restored` 引用、`retired` 和 `undo_merge_results`。`changed: true` 时引用新追加版本；no-op 返回 `changed: false` 且不追加版本。
- **撤销指定合并（`undo_merge`）**：将 `operation` 设为 `"undo_merge"`、`target` 设为合并结果 `{"artifact_id": "C"}`（不能指定 `revision`）。对输入记忆或非合并创建的记忆调用 `undo_merge` 会返回 `invalid_memory_state`；若要恢复某个输入，请使用 `restore`。

通过公共 Python runtime，可按主新版本查询本次操作的完整历史结果：

```python
outcome = await runtime.artifact_merge.for_scope("S", "atomic-memory").restoration_outcome("B", revision=2)
```

将 `2` 替换为本次操作产生的主版本；若该版本没有保存恢复结果则返回 `None`。读取需具备所有受影响制品的读权限。

### 常见错误与重试约定

| 错误 | HTTP 状态 | 处理 |
| --- | --- | --- |
| `invalid_preview` | 422 | 检查 token、主体、Scope、operation、target 及共享签名配置 |
| `preview_expired` | 409 | 重新预览 |
| `preview_stale` | 409 | 重新读取影响范围并预览 |
| `invalid_memory_state` | 409 | 不直接编辑 merged，不恢复 retired，也不对非合并结果的记忆撤销合并 |
| `atomic_memory_changed` | 409 | 当前内容或状态已变，重新读取后决定是否重试 |
| `invalid_memory_relation` | 409 | 关系数据不一致，需要排查存储数据 |

> [!WARNING]
> 恢复与合并接口没有 `idempotency_key`，不会自动重放历史响应。不带 token 的恢复按当前关系重新计算，可能撤销之后新发生的合并；带 token 的重发可能返回 `preview_stale`。提交期间若连接中断，请先查询各对象当前状态再决定是否重新预览。Python SDK 不会盲目重试结果未知的写入。

签名密钥、有效期及直接恢复重试预算详见[配置](../operate/configuration.md#atomic-memory)。

### 在另一个客户端恢复记忆

假设当前是修订版 2，手机端预览了恢复修订版 1 的效果。用户确认前，电脑端修改了内容，或将记忆标为 `forgotten`。
这两种操作都会使预览失效。遗忘操作不会改变内容的 `ETag`，但此时恢复会让这条记忆重新生效。

收到 `409 preview_stale` 后，读取 `/state` 并重新预览。向用户展示变更后的状态和预计影响，待用户再次确认后提交新令牌。
不要去掉令牌重试，也不要自动确认新预览。

本例只恢复一条记忆，可将用户确认的预览中的 `restore[0].source_revision` 与响应中的新引用 `restored[0]` 配对记录。
如果电脑端已将内容改到修订版 3，恢复修订版 1 的内容会生成修订版 4，而不会退回编号 1。
发起恢复的客户端需要由应用单独记录，不能从内容来源版本推断。

在仓库根目录运行 `uv run --locked pytest -q tests/e2e/test_atomic_memory_stale_restore.py` 即可验证这两种情况。

## 旧 Memory API 兼容

旧 Memory 路由仅保留五个兼容入口，由 Server 请求层转换为 Atomic 调用。兼容路由直接返回 `atomic-memory` 的 `ArtifactRef` 与记录结构，不再分配旧集合版本、`entry_version_id` 或 `MemoryCitation`：

| 保留入口 | 升级后行为与响应 |
| --- | --- |
| `entries/get` 传旧 `target` | 用旧集合 ID 和 entry ID 计算对应 Atomic ID，返回当前 `AtomicMemoryRecord` |
| `entries/list` | 返回 Scope 下的 `entries: AtomicMemoryRecord[]` 与 `next_cursor`；`include_inactive=true` 包含四态 |
| `search` | `fts` 按 `text` 模式执行，`auto/vector/hybrid` 与 `tag_filter` 保留；每个 hit 的 `memory` 是 `AtomicMemoryRecord` |
| `remember` 不传或传 null `expected_revision` | 创建独立记忆；返回 `changed`、`records: AtomicMemoryRecord[]` |
| `flush` | 运行 Atomic Source 处理，`memory` 为 null。写入闸门返回 HOLD 时不写入 Memory，但仍推进游标；`held_count` 为 0 或 1，`hold_codes` 返回拒绝码，被拒窗口不自动重试 |

### 已移除的旧操作

以下旧行为在执行前直接拒绝，不读取旧存储：

- `entries/get` 传旧 `citation`（精确历史读取改用 `ArtifactRef(atomic-memory, artifact_id, revision)`）。
- `remember` 带非空集合 `expected_revision`（按原并发意图改用新 API）。
- `entries/revise`、`entries/retire`（分别改用 Atomic Replace 和 `forgotten` lifecycle）。
- `changes`、`capacity` 和集合 compact。
- `family=memory` 的创建、替换和集合回滚（改用独立 Artifact 写入与恢复）。
- 旧集合标签读写，以及在标签查询中显式选择 `memory` family 或 `memory_entry` 目标（默认标签查询不含旧 Memory，迁移后的 entry 标签通过 Atomic Artifact 目标读写）。
- 以旧 `memory_entry` selector 发起的授权检查和 binding 创建。

不支持的旧操作返回 HTTP `422` 和 `error.code: "legacy_memory_operation_unsupported"`。

`error.details` 包含 `operation`、替代 `alternatives` 路由、`instruction`，并保留 `kind`、`name`（无替代操作时 `alternatives` 为空）。客户端不得自动剥离旧集合 CAS 前提后重试。

### 按旧身份读取与 Python SDK 适配

通过旧逻辑身份读取当前版本时，调用 `POST /v1/memory/entries/get`：

```json
{
  "scope_id": "S",
  "target": {"type": "memory_entry", "family": "memory", "artifact_id": "OLD", "entry_id": "E"}
}
```

服务端在请求 Scope 内将旧身份映射到对应 Atomic Artifact 并返回其 head 和当前状态。若原记忆已 `merged`，仍返回原对象的冻结正文、`merged` 状态及 `merged_into_id`，不自动跳转到合并结果。升级后新建的记忆直接使用新 Artifact ID。

Python Client 适配要点如下：

- **旧方法返回变更**：`remember_memory` 返回 `.records`，`search_memory` 的 hit 使用 `.memory.artifact`，`list_memory_entries` 返回 `.entries` 和 `.next_cursor`，`get_memory_entry` 仅接受 `target` 模式并返回带 `.artifact` 的 `AtomicMemoryRecord`。
- **错误检查**：不支持的操作通过 `ServerResponseError.status_code`、`.code`、`.details` 捕获；旧集合 `.memory` 与 `citation` 字段不再适用。
- **新入口方法**：包括 `get_atomic_memory_state`、`list_atomic_memories`、`search_atomic_memory`、`merge_atomic_memories`、`change_atomic_memory_lifecycle`、`preview_atomic_memory_restoration` 和 `restore_atomic_memory`；创建、修订与精确历史读取使用通用 Artifact Client 方法。

### 权限边界与 Source 抽取一致性

搜索和列表沿用 Memory、Topic Memory 的 Scope 边界，要求 `scope.read`。单条 Artifact 分享允许精确读取和历史读取，不授予整个 Scope 的列表或搜索权限。若重排或上下文组装前 `scope.read` 被撤销，即使单条分享有效，请求仍返回 `403`。

<details>
<summary>展开查看 Source 抽取枚举、鉴权快照与并发冲突机制</summary>

- **全量阈值枚举与分页读取**：Source 抽取在同 Scope 内枚举满足相关阈值的全部 `active` 记忆（不按所有者预筛选）。首次调用排定完整轻量排名后，按页读取正文并交由授权服务检查 Artifact 读写权限，再交给模型比较。页大小只限制单页批量，不限制总数；排名固定后不因其他 Scope 语料变化重算。
- **快照与提交校验**：每页读取与鉴权在同一一致性快照内完成，已比较记忆的读取依赖保留到提交时重新校验正文 revision。若排名后某条记忆发布了新 revision，当前窗口触发冲突重试，耗尽重试上限后显式失败。明确拒绝的候选会被跳过，授权服务故障则终止处理。
- **词法召回特性**：在 `fts` 和 `hybrid` 关联模式下，词法阈值也会衡量记忆自身的索引词，较长候选仍能匹配同一事实的较短记忆。
- **授权存储一致性**：使用同一数据库的 Builtin 或 Casbin 服务进行 Scope 检查时，授权读取与业务数据共享快照；独立决策存储与自定义服务遵循各自配置的读取一致性契约。

</details>

## 只读元数据的召回清单

`POST /v1/recall/manifest`（MCP / Python：`get_recall_manifest`）按页列出活跃 Atomic Memory 的窄元数据，用于先筛选再按需读正文。

该接口仅覆盖 Atomic Memory，不含 Topic Memory、Experience、Skill 或 Source，也不替代 `prepare_context`。

```json
{"scope_id": "S", "limit": 50, "kind": "decision"}
```

### 响应与分页规则

- **返回结构**：包含 `items`、`next_cursor` 和 `code`（`page` 或 `empty_inventory`）。每项含精确版本引用 `ref`、`kind`、`description` 和 `state_version`。选中目标后，调用 `get_artifact_revision` 读取正文并引用证据。
- **分页限制**：每页默认 50 条，允许 1–100 条（超限报错）。翻页时携带 `next_cursor`，保持 Scope、调用主体、类型和标签筛选一致；`next_cursor: null` 表示末页。
- **游标语义**：游标带签名并绑定接口，按 Artifact ID 做实时键集分页（非跨请求快照），并发新增且 ID 排在游标之前的记录需重新遍历。读取清单要求 `scope.read` 权限。
- **指纹与兼容**：游标以固定长度指纹绑定身份与筛选条件，长 Unicode 标签不会超出 4,096 字符上限，且保留 Unicode 组合/分解原始形式。格式升级前签发的旧游标会被拒绝，须从第一页重新分页。

> [!NOTE]
> `description` 摘要仅用于辅助筛选，不作为正式依据。返回 `empty_inventory` 仅说明当前筛选条件无匹配条目，仍需按需调用 `prepare_context`。大小、Token 估算、时间戳、来源概要和其他记忆类型不在第一版契约中。

### 摘要（`description`）规则

新增、修订、合并和 `remember_memory` 成功写入时都包含 `description`：须与正文同语言、非纯空白、单行、长度 1–200 个 Unicode 字符。

- **显式写入**：调用方可自行提供摘要；省略时，写入路径将规范化正文中的连续空白折叠为单空格，截取前 200 个 Unicode 字符（超长末尾以 `…` 截断，省略号计入上限），不调用生成模型。
- **自动抽取与协调**：在原有模型调用中同时生成正文与摘要，不增加额外模型请求；格式不合格时拒绝结果。自定义 Atomic Memory 提示词需适配 v2 抽取和协调定义。
- **提交与恢复校验**：默认简介在写入准备阶段补齐，之后才固定内容哈希和搜索索引；提交边界拒绝缺少简介的新增写入，恢复历史版本则保留当时内容，不补写摘要。

<details>
<summary>展开查看摘要存储、迁移与历史数据补齐</summary>

- **窄列查询与迁移**：权威摘要随 Artifact 内容版本保存，并在同一事务复制到 `pc_atomic_memory_current.description`。清单查询仅读窄元数据列，不触及 `text`、`searchable_text`、向量或 `pc_artifacts.content`。迁移 `v1_4_1_005` 添加可空索引列而不扫描正文；已有受管库需显式迁移，旧索引行在修复或新写入前保持空值。
- **Topic 恢复与离线重建**：Topic 恢复初始化兼容原始空 Atomic 结构与仅新增可空简介列的结构，拒绝未知列、改动的 FTS 对象及已有 Atomic 证据。离线命令 `atomic-memory-rebuild-projection` 仅复制已保存摘要而不生成新摘要，完整校验与重建会扫描权威历史并可能重算活跃记忆向量。
- **补齐空摘要**：无摘要的历史版本仍可读取且不输出空字段。如需补齐，由有权限的写入者读取当前版本并携带 `If-Match` ETag，通过普通替换接口提交原类型与正文（可附带审核后的摘要，或省略以生成默认简介）。这会创建新版本，不原地修改历史 JSON 或内容哈希。

</details>
