---
title: 检索 Artifact
description: 在一个 Scope 内检索受支持的 Artifact 家族，并理解检索评分。
---

# 检索 Artifact

本指南面向需要直接查询单个 Scope 内 Artifact 当前 head 的开发者，说明统一检索接口的参数、各 Family 的支持模式与准入规则，以及如何解读返回评分。

每条检索结果包含精确的 `family`、`artifact_id`、`revision`、完整 `content` 与 `lineage`。该接口不跨 Scope 检索，也不做全量枚举：

- 列举制品与读取历史版本见[管理 Artifact](artifacts.md)。
- 为 Agent 组装有界上下文请使用[准备上下文文本](prepare-context-text.md)，避免直接注入完整正文。

## 发起检索

调用方须具备目标 Scope 的 `scope.read` 权限。Scope 与 Family 放在路径中，检索参数放在请求体中；调用者身份、权限和审计上下文均由服务端认证决定（启用 Access 时附带 `Authorization: Bearer <token>`）：

```http
POST /v1/scopes/project-a/artifacts/experience/search
Content-Type: application/json

{
  "query": "release rollback",
  "limit": 5,
  "include_scores": true
}
```

响应格式为 `{"results": [...]}`。`results` 为空表示检索成功但无候选通过准入；每条结果保留原始家族字段与精确版本 lineage。

## 各 Family 的支持范围

| Family | 统一检索 | 模式与默认策略 | 检索内容 |
| --- | --- | --- | --- |
| `experience` | 支持 | 默认 `text`，配置 Embedding 的 SQLite、OceanBase 和 seekDB 支持 `vector` 和 `hybrid` | 已批准、处于 active 状态的 Experience head |
| `skill` | 支持 | `text`；省略模式时使用文本检索 | 已批准、处于 active 状态的托管 Skill head；不检索外部 Skill 目录 |
| `topic-memory` | 支持 | `text`、`vector`、`hybrid`；配置 Embedding 时默认混合检索，否则默认文本检索 | Topic Memory 当前 head，分别检索标题/摘要和详情通道 |
| `atomic-memory` | 支持 | `text`、`vector`、`hybrid`；默认文本检索 | 可读取 Scope 内处于 active 状态的独立 Atomic Memory head |
| `memory` | 已移除；此入口返回 `404` | 旧集合不再是已注册的 Artifact Family | 见[使用 Atomic Memory](atomic-memory.md#旧-memory-api-兼容) |
| `profile` | 不支持 | 此入口不提供相关性检索 | 见[使用 Profile](use-profiles.md) |
| `handoff` | 不支持 | 此入口不提供相关性检索 | 见 [Memory 与 Handoff](memory-and-handoff.md) |
| `prompt` | 不支持 | 此入口不提供相关性检索 | 见[管理 Prompt](manage-prompts.md) |

> [!NOTE]
> Source 是证据、Tag 是元数据，两者不属于 Artifact Family。使用统一检索前，部署须启用对应 Family 的索引；Experience、Topic 与 Atomic 的向量/混合模式还要求配置兼容的 Embedding 模型和索引 Profile，详见[配置向量检索](configure-vector-search.md)。

## 通用参数与限制

| 字段 | 类型与默认值 | 支持范围 |
| --- | --- | --- |
| `query` | 必填非空字符串 | 去除首尾空白。Experience、Topic 和 Atomic 上限 8192 字符，Skill 上限 2000 字符 |
| `limit` | 整数，默认 `10` | Experience、Skill 为 `1`–`200`；Topic 为 `1`–`20`；Atomic 为 `1`–`100` |
| `mode` | 可省略字符串 | 选择该 Family 支持的模式；省略时沿用默认策略 |
| `filters` | 对象，默认 `{}` | Atomic 支持 `kind`、`tags` 和 `tag_match`；Experience、Skill 和 Topic 仅支持 `{}` |
| `admission` | 可省略对象 | 决定候选能否进入评分，字段见下文 |
| `min_score` | 可省略有限数值 `[0, 1]` | 仅保留归一化分数不低于该值的结果；省略时不设阈值 |
| `include_scores` | 布尔值，默认 `false` | 为每条结果附加归一化评分与通道原分 |
| `fusion` | 可省略对象 | Experience、Topic 和 Atomic 开放 `rrf`，见[融合算法与参数](search-fusion.md) |

- **严格类型校验**：使用默认值时请省略字段；显式 `null`、未知字段、数字字符串及数值位上的布尔值均被拒绝。`rerank` 与 `weighted_score` 融合暂未开放；Skill 不接受 `fusion`。
- **过滤顺序**：准入与评分完成后，先按 `min_score` 过滤再按 `limit` 截断（过滤后不用更低分候选补齐）。开启 `include_scores` 仅追加元数据，不改变候选与排序。

## 统一分词

中文按词切分，拉丁词与标识符保留完整词形。未加引号的查询过滤常见中英文停止词并保留否定词；如需匹配停止词请加引号（引号不代表短语匹配）。

记录格式保持 v1。升级前请停止现有 Server 和 Worker；分词器升级后首次启动会自动刷新存量词元（正文、历史与向量不变），存量越大首次启动耗时越长。

## Experience 和 Skill 文本检索

两个 Family 均使用单一 `text` 通道，支持以下词法准入参数：

| 字段 | 默认值 | 范围 |
| --- | --- | --- |
| `admission.lexical_coverage` | `0.25` | 有限数值 `[0, 1]` |
| `admission.lexical_min_matched_terms` | `2` | 不小于 `1` 的整数 |

- **准入计算**：设 `n` 为分析去重后的查询词数。`n <= 2` 时至少匹配 1 个词；更长查询至少匹配 `max(lexical_min_matched_terms, ceil(lexical_coverage × n))` 个词。未批准或非 active 的 head 不参与返回。
- **默认评分**。Skill 和 Experience 文本检索默认按 `relevance / (1 + relevance)` 评分。SQLite 的 `relevance` 取 BM25 原分的相反数，OceanBase 和 seekDB 取 MATCH 原分。得分都在 `[0, 1]` 内，但不同后端的标尺不同，请用实际部署中的样本确定 `min_score`。
- **按名次评分**。Experience 在 `text` 模式下显式指定 `fusion.method` 为 `rrf` 时，按文本检索的名次评分，第一名得 `1` 分。此时 `min_score` 过滤的是[归一化后的 RRF 得分](search-fusion.md)。

## Experience 向量与混合检索

在 SQLite、OceanBase 或 seekDB 上配置单位归一化的 [Embedding 模型](configure-vector-search.md)，然后在 Experience 检索请求中传入
`"mode": "vector"` 或 `"mode": "hybrid"`。`text` 通道使用 SQLite FTS5 或原生 FULLTEXT，并遵循上述词法准入规则。
两路向量在 SQLite 上使用 sqlite-vec 精确 L2 检索，在 OceanBase 和 seekDB 上使用原生 VECTOR/HNSW 近似 L2 检索。

向量模式用同一个查询向量，分别按问题（`trigger_vector`）和解决办法（`resolution_vector`）排名。
每路候选的余弦相似度须达到 `admission.min_semantic_similarity`（默认 `0.3`，范围 `[-1, 1]`）。
混合模式再加入 `text`。任一正权重通道命中即可入选，多路命中时各路的 [RRF 得分](search-fusion.md) 相加，同一条经验只返回一次。

在 `vector` 和 `hybrid` 模式下，每个通道最多取 `min(100, max(32, 4 × limit))` 条候选参与融合。
即使请求 `limit=200`，只有一路命中时也最多返回 100 条。多路命中不同经验时，合并去重后可以返回超过 100 条。

默认情况下，向量模式两路等权。混合模式将 `recall_fts_weight` 分配给文本，将 `recall_vector_weight` 平分给两路向量。
只想按问题排名时，可将解决办法的权重设为零。

```json
{
  "query": "数据库连接池耗尽",
  "mode": "vector",
  "fusion": {"method": "rrf", "params": {"weights": {"resolution_vector": 0}}}
}
```

显式指定 `fusion` 会覆盖部署权重，未指定的通道权重默认为 `1`，`rank_constant` 默认为 `60`。
零权重通道仍会检索，其他通道选中该结果时可在 `scores.channels` 中看到它的命中分数。
权重只能指定已启用通道，且总和必须为正。
`min_score` 应用于归一化检索分数。显式向量和混合请求会返回模型或存储故障。

每条有效经验在 `pc_experience_embeddings` 中保存两个向量。两个向量各自记录版本号、输入哈希和包含输入规则版本的模型配置指纹。

- `trigger` 表示问题。按顺序拼接 `failure.signature.recall_cue`、`failure.signature.symptom` 和 `situation`，跳过缺失字段。
- `resolution` 表示解决办法。按顺序拼接 `lesson`、`action` 和 `outcome`。

写入、在线补算和归档恢复时，如果 Experience 的某一路输入超过配置的单条或整批 token 上限，PC 会在发送前切分这段文本。
如果模型服务报告上下文超限，PC 会先缩小批次重试。单独发送一条文本仍然超限时，再切分这条文本。
PC 优先在段落之间切分，其次选换行处，再选句末。同类切分点有多个时，选择两侧估算 token 数最接近的位置。
找不到这些边界时，才按字符数从中间切分。
PC 按各段的估算 token 数对分段向量加权平均，再做 L2 归一化。每条经验仍只保存两个向量。
切分可能增加模型调用次数，短段落中的细节对最终向量的影响也可能减弱。

Prepare 使用与默认混合检索相同的排序规则。文本、问题和解决办法各自排名，默认权重比为 `2:1:1`。
两路向量共享一个查询向量。两路都命中时，分数分别计入同一条经验，结果只保留一条。
Prepare 使用部署权重，暂不支持按请求指定 `fusion`。

审批、直接写入、发布、合并和恢复会在提交前生成向量，在同一个事务中更新当前版本、全文索引和向量索引。
经验失效时，同一事务会删除它的两条向量。SQLite 通过触发器同步辅助索引。OceanBase 和 seekDB 直接在向量表中
选取近邻，确定结果后再批量读取对应版本的正文。重启复用已保存的向量。

### 向量就绪状态与在线补算

已有托管数据库先停写并通过 `db-migrate` 准备存储。重启后，单个 Server 会[在线补齐历史向量](../operate/vector-backfill.md)，
同时继续提供文本检索和写入。可通过 `GET /v1/capabilities?include_vector_backfill=true` 查看 `vector_backfill.experience.status`。
状态为 `running`、`verifying` 或 `failed` 时，显式向量和混合检索返回 HTTP 503（`vector_not_ready`）。
Prepare 直接使用文本，不为 Experience 请求查询向量。全库状态变为 `ready` 后，Prepare 自动切换为混合召回。
共享等待预算耗尽、模型暂时不可用，或查询超过本地或模型服务的输入上限时，Prepare 会回退到文本。
查询过长时，回执记录 `inference_unavailable`。显式 `vector` 和 `hybrid` 检索直接返回错误。搜索接口始终默认查文本。

托管库校验会拒绝未知通道、不匹配的模型配置和向量表结构。在线补算完成前的校验和就绪后的托管库校验都会拒绝
无法对应当前有效版本的向量。SQLite 还会检查向量字节长度和辅助索引内容。
补算失败时，查看 `last_error_code`，排除故障后重启 Server，即可从上次已提交的批次继续。

非托管数据库没有在线补算任务。启用向量模型后，运行时会在启动时检查全库的 Atomic Memory 和 Experience。
每条有效经验都必须有两路向量，且与当前版本和向量模型配置匹配。任一 Scope 中的经验缺少向量、向量不匹配，
或仍有失效版本的向量，都会导致启动失败并抛出 `ArtifactSearchUnavailable`。

原来只使用文本检索的数据库仍可按原配置打开。旧版数据库即使已启用向量模型，也可能缺少 Experience 向量，
导致新版 CLI 在导出前就因启动校验失败而退出。要为这两类数据库补齐向量，请按以下步骤迁移。

1. 使用**升级前版本的 CLI 和原配置**执行 `powercontext archive export`，导出所需的 Scope。已有可用归档时可跳过此步。
2. 使用**新版 CLI** 对已启用向量模型的**新数据库**执行 `powercontext archive restore`。恢复时会自动生成 Experience 向量。

详见[可移植归档](../operate/portable-archive.md)。

配置向量模型后，写入和归档恢复需要先同步生成文档向量再发布结果，会增加模型调用和延迟。
文档向量用量记入 `experience_indexing`，查询向量用量记入 `experience_recall`。

## Topic Memory 参数

Topic 使用四个命名通道：

| 公开模式 | 启用通道 |
| --- | --- |
| `text` | `topic_fts`、`detail_fts` |
| `vector` | `topic_vector`、`detail_vector` |
| `hybrid` | 全部四个通道 |

文本与混合查询上限 64 个分析去重后的查询词；纯向量查询沿用 8192 字符上限。

### 准入与融合

- **语义准入**：除上述词法准入外，Topic 支持 `admission.min_semantic_similarity`（有限数值 `[-1, 1]`，默认 `0.3`）。每个向量通道要求归一化向量的 L2 距离满足 `clip(1 - distance² / 2, -1, 1) >= min_semantic_similarity`。单通道未通过准入仅剔除该通道贡献，其他通道仍可保留同一主题。
- **默认融合**：使用 RRF 合并各通道排名；省略 `fusion` 时默认 `rrf`、排名常数 `60`、各启用通道权重为 `1`。公式见[融合算法与参数](search-fusion.md)。

```http
POST /v1/scopes/project-a/artifacts/topic-memory/search
Content-Type: application/json

{
  "query": "release rollback",
  "mode": "hybrid",
  "limit": 5,
  "admission": {"lexical_coverage": 0.5},
  "fusion": {
    "method": "rrf",
    "params": {
      "rank_constant": 60,
      "weights": {"topic_fts": 2, "detail_vector": 0.5}
    }
  },
  "include_scores": true
}
```

### 参数约束与降级规则

即使 Scope 为空也会校验参数组合：

- **`text` 模式**：不接受显式语义准入或任何向量权重键（含权重 `0`）。
- **`vector` 模式**：不接受显式词法准入或任何 FTS 权重键（含权重 `0`）。
- **权重键与能力校验**：权重键须属于当前启用通道，启用通道总权重不能为 `0`。显式 `vector`、`hybrid`、语义阈值或向量权重键均要求向量能力（传入默认值亦然）。
- **自动降级边界**：省略 `mode` 且已配置 Embedding 时默认使用混合检索；若请求无显式向量要求且 FTS 总权重为正，Embedding 暂时不可用、超时，或查询超过 Embedding 模型的长度上限，会自动降级为文本检索。显式要求向量、FTS 权重全为 `0`，以及非法向量、Profile 不兼容或存储故障均直接返回错误，不降级。

## Atomic Memory 参数

Atomic 检索要求 `scope.read`（单条分享仅允许精确读取，不授予 Scope 检索权限）；旧 `memory` Family 已移除。

- **模式与默认策略**：支持 `text`、`vector`、`hybrid`，省略 `mode` 时始终使用 `text`（即使已配置 Embedding）。向量与混合模式要求启用匹配索引 Profile 及 Embedding 模型，不可用时不降级。空 Scope 返回前同样校验能力与参数。
- **通道与准入**：通道名为 `text` 和 `vector`，默认词法覆盖率 `0.25`、最小匹配词数 `2`、语义相似度 `0.3`。`text` 模式不接受语义准入，`vector` 模式不接受词法准入，权重键须属于启用通道。

Scope 读权限校验通过后，先应用 `filters` 与 active 状态过滤，再执行排名与截断：

| 字段 | 合法值 |
| --- | --- |
| `filters.kind` | 应用定义的非空白类别，上限 128 字符 |
| `filters.tags` | 1–16 个 Tag（每个 1–64 字符，无首尾空白或控制字符；规范化后重复即拒） |
| `filters.tag_match` | `all` 或 `any`；提供 `tags` 时默认 `all`，显式设置须同时传 `tags` |

Tag 匹配遵循 NFC 与大小写折叠规则；迁移后的 entry 标签归属 Atomic Artifact，通过 `filters.tags` 筛选，详见[管理 Artifact Tag](manage-artifact-tags.md)。

```http
POST /v1/scopes/project-a/artifacts/atomic-memory/search
Content-Type: application/json

{
  "query": "release rollback",
  "mode": "hybrid",
  "limit": 10,
  "filters": {"kind": "decision", "tags": ["release"], "tag_match": "all"},
  "fusion": {"method": "rrf", "params": {"rank_constant": 60, "weights": {"text": 2}}},
  "include_scores": true
}
```

- **单通道 RRF 与重排**：Atomic 在单通道模式下同样输出归一化 RRF。`min_score` 在部署重排与最终截断前生效；已配置的重排器可调整顺序，但保持检索分数与通道原分不变（请求不开放重排开关）。
- **状态读取**：响应返回不可变正文与 lineage，当前生命周期和 `state_version` 通过[Atomic Memory 接口](atomic-memory.md#当前状态与遗忘)读取。

## 理解评分

设置 `include_scores: true` 时，每条结果附加 `scores` 对象（为 `false` 时省略）：

```json
{
  "scores": {
    "retrieval": 0.5,
    "channels": {
      "topic_fts": {
        "raw": -0.000004,
        "metric": "sqlite_bm25",
        "higher_is_better": false
      }
    }
  }
}
```

`retrieval` 是 `[0, 1]` 范围的归一化检索分数，用于 `min_score` 过滤及重排前排序；`channels` 记录该结果通过准入的通道原分：

| 度量 | 含义 | 更好的方向 |
| --- | --- | --- |
| `sqlite_bm25` | SQLite FTS 的带符号 BM25 原分 | 越小越好；匹配分数为负数 |
| `oceanbase_match` | OceanBase MATCH 相关性原分 | 越大越好 |
| `l2_distance` | Experience、Topic 或 Atomic 向量 L2 距离 | 越小越好 |

- **通道命名与缺省**。Skill 使用 `text`。Experience 按模式使用 `text`、`trigger_vector` 和 `resolution_vector`，Atomic 使用 `text` 和 `vector`，Topic 使用上述四个通道名。未命中通道不输出，若其他通道选中同一 Artifact，通过准入但权重为 `0` 的通道仍会出现在 `channels` 中。Topic 详情原分对应所选代表分块。
- **分数作用域**：通道原分依赖 backend 与当前查询，代表 FTS 原分或 L2 距离（非 RRF 贡献值），不可跨查询或跨 backend 直接比较。评分仅属于本次响应，不改动存储内容。

## 故障与原有接口

### HTTP 错误语义

| 状态码 | 触发场景 |
| --- | --- |
| `404` | 未知 Family，或已移除的旧 `memory` 统一检索入口 |
| `422` | 不支持统一检索的已知 Family、未配置所需能力或非法参数（返回具体参数路径；缩小 `limit` 或空 Scope 均不跳过校验） |
| `503` | 历史向量尚未通过验证或补算失败时，显式向量与混合请求返回 `vector_not_ready`。不允许降级时，模型超时或不可用也返回 `503`。实现与存储故障保留失败状态。 |

### 与原有专用接口的兼容关系

- **Atomic 与旧 Memory 路由**：停服迁移移除旧 Memory 集合；保留的 `POST /v1/memory/search` 将请求转换为 Atomic Memory 调用并返回 Atomic 记录，详见[Atomic Memory 兼容说明](atomic-memory.md#旧-memory-api-兼容)。
- **Topic 专用搜索**：`POST /v1/topic-memory/search` 沿用部署默认策略，返回摘要命中和 `0`–`100` 旧评分，不开放高级融合参数；统一入口则返回完整正文与 `[0, 1]` 归一化分数。详见[使用 Topic Memory](topic-memory.md)。
- **其他入口**：Skill Library 搜索与既有 SDK/内部 Experience 召回保持兼容。
