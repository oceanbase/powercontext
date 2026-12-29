---
title: "RFC 0000：Experience 版本的 metadata 与等值过滤"
description: "每个 Experience 版本都可以保存应用提供的 metadata。检索时，各通道在选取候选前按 metadata 中的标量值做等值过滤。"
---

- Proposal Name: `experience_metadata_filtering`
- Start Date: 2026-12-29
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)
- Tracking Issue: [#3341](https://github.com/oceanbase/powercontext/issues/3341)

# Summary

应用可在创建或修订 Experience 时提交自定义的 `metadata`，记录项目、适用环境和处理结果等信息。
每个版本分别保存自己的 `metadata`，应用可按版本读取。直接检索 Experience 时，`filters.metadata` 只支持标量等值匹配。
满足全部条件的经验才能参与排名。其他制品、插件和 Prepare 保持原有行为。

# Motivation

具身 Agent 在探索中会为同一个任务积累多种做法。以“拿起一只碗”为例，上次碗单独放在桌上，
机器人从两侧夹住碗身就能提起来。这次要取的是一摞碗中最上面的一只，只有碗沿露在外面。
任务描述完全相同，上次的抓法却用不上。

机器人用两指夹爪试了一次，碗沿从夹爪间滑脱了。再次尝试前，Agent 希望先找到过去使用两指夹爪、
面对同样的叠放状态、最终成功取出最上面一只碗的经验，再从中查找“怎样避免碗沿滑脱”。

排障也有类似需求。值班 Agent 收到“数据库连接池耗尽”的告警时，需要找到在 `backend` 项目的生产环境中
奏效过的办法。目前 Experience 检索只接受空的 `filters`。把“生产环境”和“成功”加进查询，仍可能命中
“在测试环境验证成功，尚未在生产环境验证”。客户端如果只请求一条结果，丢弃这条经验后就会错过排在第二的生产环境方案。

不同应用判断经验能否复用的条件各不相同。应用可以自行选择 `metadata` 中的键，用字符串、布尔值或数字记录这些条件。
检索时先按这些值做等值过滤，再从满足全部条件的经验中选出与当前问题最相关的做法。

# Guide-level explanation

## 记录一次成功取碗的经验

在过去的一次任务中，机器人尝试从一摞碗中取出最上面的一只。第一次抓取时，碗沿从夹爪间滑脱。
它调整了夹爪的位置，让指垫贴合碗沿，第二次就成功了。`success` 记录任务最终是否成功，`retry_count` 记录重试次数。
应用向 `POST /v1/scopes/{scope_id}/artifacts` 提交这条经验，将自定义的 `metadata` 与 `content` 放在同一层。

```json
{
  "family": "experience",
  "content": {
    "situation": "The bowl rim slipped from the gripper as the robot tried to lift the top bowl from a stack.",
    "action": "The robot repositioned the gripper so the finger pads rested flat against the rim.",
    "outcome": "The robot lifted just the top bowl on the next attempt.",
    "lesson": "Check that the pads make full contact with the rim before lifting to keep the bowl from slipping."
  },
  "metadata": {
    "gripper_type": "two_finger",
    "stacked": true,
    "success": true,
    "retry_count": 1
  }
}
```

## 查找避免碗沿滑脱的办法

下次遇到碗沿滑脱时，Agent 向同一 Scope 的 `POST /v1/scopes/{scope_id}/artifacts/experience/search` 提交查询。
它把问题写在 `query` 中，用 `filters.metadata` 筛选使用两指夹爪、碗处于叠放状态且抓取成功的经验。

```json
{
  "query": "how to keep the bowl rim from slipping",
  "mode": "text",
  "filters": {
    "metadata": {
      "gripper_type": "two_finger",
      "stacked": true,
      "success": true
    }
  },
  "limit": 1
}
```

假设另一条经验也提到碗沿滑脱，但当时碗单独放在桌上（`stacked: false`）。
这条经验会在排名前被排除，不会占用唯一的结果名额。

若命中上面写入的经验，`results[0].metadata` 会包含该版本的所有键值对，包括未参与过滤的 `retry_count`。
如果没有符合条件且通过相关性门槛的经验，`results` 为空。

## 更正夹爪类型

假设核对任务记录后发现，当时用的是三指夹爪。应用读取这条经验的第 1 版，只把 `metadata` 中的
`gripper_type` 从 `two_finger` 改为 `three_finger`。

应用通过 `PUT /v1/scopes/{scope_id}/artifacts/experience/{artifact_id}` 提交原来的完整正文和修改后的完整
`metadata`，并原样带回读取第 1 版时服务端返回的版本标识。

如果第 1 版仍是最新版，系统就保存第 2 版。上面的两指夹爪查询不再返回这条经验，读取第 1 版仍能看到
`two_finger`。如果其他人已经提交了新版本，系统会拒绝这次修改，避免覆盖对方的改动。

# Reference-level explanation

## 1. `metadata` 的归属和可见性

[RFC 2549](2549-plugin-interfaces.md) 规定，插件制品在 `pc_artifacts.metadata` 中记录插件溯源信息，
内置制品将该列留空。该列的内容不参与检索。

本提案只改变 Experience 的行为。每个版本可以在 `pc_artifacts.metadata` 中直接保存应用提供的扁平键值对，
提交后不可修改。检索时用这些键值对判断经验是否符合条件。`plugin` 和 `version` 也可以用作应用自定义的键。
插件制品继续保存原有溯源信息，公共接口不会把这些信息作为应用的 `metadata` 返回。

`metadata` 沿用所属版本的读写权限。能读取正文的调用方也能读取完整的 `metadata`。这些键值对不能授予权限或用于租户隔离。
`metadata` 不进入正文、`content_digest`、全文检索文本、向量模型输入或 Prepare 渲染内容。
检索时，`metadata` 只决定经验是否满足过滤条件，不直接参与相关性评分。

## 2. 现有接口的变化

本提案扩展 Experience 的创建、修订、读取和检索接口，沿用现有的请求方法和路径。

| 操作 | 当前行为 | 本提案的变更 |
| --- | --- | --- |
| 创建 | 应用提交制品类型和正文，创建第 1 版。 | 在 `content` 同级增加可选的 `metadata`。创建回执不变。 |
| 修订 | 应用提交完整正文并指明修改基于哪个版本。服务端校验后保存并返回新版本。 | 在 `content` 同级增加可选的 `metadata`，并在响应中返回新版本的 `metadata`。 |
| 读取 | 当前版本、指定版本和历史版本页均不返回应用自定义的 `metadata`。 | 每条记录在顶层返回对应版本的 `metadata`。`POST /v1/experience/get` 同样返回该字段。普通制品列表不变。 |
| 检索 | Experience 只接受空的 `filters`。 | 可通过 `filters.metadata` 指定等值条件。无论是否指定过滤条件，每个命中项都在顶层返回该版本完整的 `metadata`，包括未参与过滤的键。 |

如果某个版本没有设置 `metadata`，修订、读取和检索的响应都省略该字段。

### 创建和修订时如何处理 `metadata`

| 请求中的 `metadata` | 创建 | 普通修订 |
| --- | --- | --- |
| 省略 | 不设置 | 保留当前版本的值 |
| 空对象 `{}` | 不设置 | 清空所有键 |
| 非空对象 | 保存提交的键值对 | 整体替换，未提交的键不再保留 |

仅修改 `metadata` 也要提交完整正文。修订成功后会生成新版本，正文摘要（`content_digest`）保持不变。
回滚时，正文和 `metadata` 都取自指定的历史版本，详见第 3 节。

### 写入校验

修订沿用[制品的版本校验规则](../docs/workflows/artifacts.md)。应用提交修改时要原样带回读取经验时收到的版本标识。
缺少版本标识时，服务端返回 HTTP 428。版本标识与当前版本不符时，服务端返回 HTTP 412。两种情况下都不会保存修改。

创建或修订经验及其候选版本时，服务端会拒绝违反[可移植归档](../docs/operate/portable-archive.md)规则的
`metadata`。例如，`{"workspace":"/srv/backend"}` 会阻止整个 Scope 导出，因此写入时返回 HTTP 422，
不保存该版本，也不回显 `metadata` 中的值。检索时不执行这项归档检查。

## 3. 审批、恢复和发布

### 提交与审核候选

以下变更仅适用于 Experience 正文提案，标签提案保持不变。
提交提案或修订候选时，传入非空的 `metadata` 对象会整体替换原值，传入 `{}` 会清空所有键。省略时按下表处理。

| 操作 | 现有接口的变更 | 省略 `metadata` 时 |
| --- | --- | --- |
| 提交提案 | `POST /v1/experience/propose` 新增可选的 `metadata`，与 `proposal` 平级。 | 新建经验时不设置，修订经验时从指定的目标版本继承。 |
| 修订候选 | `POST /v1/candidates/revise` 新增可选的 `metadata`，与 `proposal` 平级。 | 保留上一候选版本的值。若已清空，继续保持清空状态。 |

自动生成提案时，模型只生成正文。`metadata` 的处理与提交提案时省略该字段相同。

审核人通过现有的 `POST /v1/candidates/get` 查看候选详情。响应中新增待发布的完整 `metadata`，
与 `proposal` 平级，未设置时省略。若目标版本有 `metadata` 而候选版本没有，批准后将清空该字段。

批准时，服务端校验候选版本和目标版本，按审核人看到的内容发布。冲突或拒绝不影响当前经验。

### 回滚、合并和跨 Scope 发布

现有修订接口在回滚时要求历史版本的正文与当前版本不同。本提案允许在正文相同、仅 `metadata` 不同时回滚 Experience。
正文和 `metadata` 都相同时，仍拒绝重复回滚。

回滚沿用现有修订接口的 `restored_from_revision` 和 `reason`。正文和 `metadata` 都取自指定的历史版本。
省略 `metadata` 时恢复历史值，显式提交时必须与历史值一致。

现有的 `POST /v1/scopes/{scope_id}/artifacts/experience/merges` 新增可选的 `metadata`，与 `content` 平级。
合并结果使用提交的值，省略时不设置。按 [RFC 1859](1859_artifact_merge.md) 恢复或撤销合并时，
每条恢复的经验都从同一版本取回正文和 `metadata`。

跨 Scope 发布时，目标版本初始不设置 `metadata`，避免将源环境的适用条件带到目标 Scope。

## 4. 标量和匹配规则

`filters.metadata` 中的所有条件必须同时满足。经验的 `metadata` 必须包含每个指定的键，
且对应值的类型和取值都与条件相同。有过滤条件时，缺少指定键或未设置 `metadata` 的经验不匹配。
省略 `filters`，或将 `filters` 或 `filters.metadata` 设为 `{}`，都表示不过滤。

| 项 | 规则 |
| --- | --- |
| 键 | 完整匹配 `[A-Za-z_][A-Za-z0-9_]{0,63}`，区分大小写，不允许重复。 |
| 字符串 | 最多 512 个 UTF-8 字节，允许空串。逐字节比较，保留大小写、尾空格和 Unicode 组合形式。 |
| 数值 | 有限 IEEE 754 binary64，绝对值不超过 `2^53 − 1`。`1` 等于 `1.0`，`-0` 等于 `0`。 |
| 布尔值 | `true`、`1` 和 `"true"` 互不相等。 |
| 容量 | 每个版本最多 32 个键，每次查询最多 16 个条件。`metadata` 和 `filters.metadata` 各自按 [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) 编码后最多 8 KiB。 |

`filters.metadata` 接受任何符合上述规则的键。即使还没有经验使用过 `gripper_type`，
`{"filters":{"metadata":{"gripper_type":"two_finger"}}}` 也是合法的过滤条件，缺少该键的经验不会命中。
直接写成 `{"filters":{"gripper_type":"two_finger"}}` 则会返回 HTTP 422，因为 `filters` 下没有定义该字段。

写入或过滤时，`metadata` 中的值只能是标量。显式 `null`、数组、嵌套对象、操作符以及其他违反上述规则的输入
均返回 HTTP 422，空 Scope 也一样。
检索仍需提供查询文本。[#3341](https://github.com/oceanbase/powercontext/issues/3341) 中的数值范围和集合查询不在本次范围内。

## 5. 检索如何使用 `metadata`

按 [RFC 1858](1858-artifact-search.md)，Experience 自行定义过滤条件。每个检索通道都要先应用
`filters.metadata` 中的全部条件，再选取候选。被排除的记录不占候选名额或名次。

### 检索需要新增哪些列

`pc_artifacts.metadata` 保存各版本的原始值，仍允许为 `NULL`。
按 [RFC 1803](1803-artifact-search-projections.md)，OceanBase 选取候选时不能关联业务表。
本提案在全文检索使用的 `pc_artifact_heads` 表中新增 `experience_metadata_terms` 列，保存从当前版本的 `metadata` 生成的等值匹配项。
接入向量检索时，在 #3292 提议的 `pc_experience_embeddings` 表中新增同名列。各通道可直接按匹配项过滤，无需单独建表。

| 检索通道 | 表 | 变更 |
| --- | --- | --- |
| 全文 | 现有的 `pc_artifact_heads` | 新增一列，保存当前 Experience 版本的匹配项。其他制品使用空列表。 |
| 问题向量和解决办法向量 | [向量检索提案 #3292](https://github.com/oceanbase/powercontext/pull/3292) 中的 `pc_experience_embeddings` | 接入向量检索时增加同名列。问题和解决办法各有一行，两行保存相同的匹配项。 |

每个键值对生成一个匹配项，比较时遵守第 4 节的类型和值规则。例如，`stacked: true` 只匹配布尔值 `true`。
为统一表示没有匹配项的情况，`experience_metadata_terms` 设为非空（`NOT NULL`）。未设置或已清空 `metadata` 时，
检索列一律保存空列表 `[]`，接口响应仍省略该字段。这类经验不满足任何非空的过滤条件，未指定条件时仍可参与检索。

升级时按每条记录对应的当前版本回填新增列。发布新版本时，正文和各通道的匹配项在同一事务中更新。
仅修改 `metadata` 时也要同步更新。重建检索数据时，从对应版本重新生成匹配项，不创建新版本。

### 各检索模式如何过滤

只有获准访问的 Scope 内当前有效的 Experience 版本可以参与排名。文本检索可以先行提供，
向量和混合检索接入后遵守同一规则。显式请求尚未支持的组合时返回错误。

- `text` 只在满足全部条件的经验中选取全文候选。
- `vector` 在问题和解决办法两个向量通道分别选取候选。
- `hybrid` 在全文、问题向量和解决办法向量三路应用相同条件。各路对符合条件的记录从第 1 名开始连续排名，再融合名次。

`vector` 和 `hybrid` 中的两个向量通道都沿用向量检索提案的就绪检查，只使用与当前模型配置匹配的向量。
先取固定数量的近邻再过滤，可能漏掉最接近的合格经验。因此，指定非空过滤条件时，
每个向量通道选出的近邻必须与在符合条件的记录中精确检索的结果一致。距离相同时按制品 ID 升序排列。

保留各模式的相关性门槛、`min_score` 和最终 `limit`。无过滤时保留原有命中、顺序和分数。
排名确定后，根据命中项的制品 ID 和版本号，单独批量读取正文和完整的 `metadata`。
排名和读取必须基于同一时点的数据。版本缺失或数据不一致时返回错误，不能静默删项或换用其他版本。

## 6. 兼容性与验收

- 未设置 `metadata` 的旧经验保持原样。旧客户端只提交正文时，保留当前版本的 `metadata`。OpenAPI、Python 和 Desktop 同步支持新增字段。
  严格校验响应字段的客户端需在启用 `metadata` 写入前升级。
- 经验版本是 `metadata` 的权威来源。发布后正文和过滤结果同时生效。重建索引或恢复归档后，
  各版本的 `metadata` 保持不变，相同过滤条件对同一版本的匹配结果也保持不变。目标环境使用不同的向量模型时，排名和分数可能变化。
  旧归档缺少 `metadata` 时，恢复后仍不设置该字段。重复恢复同一版本保持幂等，同一版本的 `metadata` 不同则报告冲突。
- 升级或导入时遇到无效的 `metadata`，报告受影响的版本并停止操作。
- 升级或恢复时，引入 `metadata` 之前创建的旧候选沿用第 3 节中提交提案时省略该字段的规则。
  若候选已显式清空 `metadata`，则保留清空状态，不再从目标版本继承。
- SQLite、OceanBase 和嵌入式 seekDB 必须遵守相同的比较和检索规则。以下场景用于验收。

| 场景 | 预期结果 |
| --- | --- |
| 33 条经验均通过各通道的相关性门槛。过滤前，同一条 production 经验在每个通道都排第 33 位，前 32 条都是 staging。按 production 过滤并设 `limit=1`。 | 每个可用通道都将这条 production 经验排在首位，混合检索返回该条。 |
| 升级或重建检索数据后，旧经验没有设置 `metadata` | 各通道的检索列均为 `[]`。无过滤时仍可参与检索，指定任何非空条件时均不匹配。 |
| 对同一个键，分别用 `true`、`1`、`1.0` 和 `"true"` 写入并查询。 | 三种数据库中，`1` 与 `1.0` 互相匹配。布尔值 `true`、数值 `1` 和字符串 `"true"` 互不匹配。 |
| 目标版本有 `metadata`。提交候选时传 `{}`，再次修订候选时省略该字段，然后批准。 | 审核人可以确认将清空 `metadata`。批准后新版本不再返回该字段，原版本仍保留原值。 |
| 同一条经验的两个版本分别设置了不同的 `metadata`。读取历史版本页、普通制品列表，并执行无过滤条件的检索。 | 历史版本页逐条返回对应版本的 `metadata`，普通制品列表省略该字段。检索命中该经验时返回当前版本完整的 `metadata`。 |
| 正文不变，环境从 production 改为 staging，再回滚到第一版 | 三个版本的正文摘要相同。用旧版本提交修改会被拒绝。检索只命中当前版本，可按版本读回历史 `metadata`。 |
| 并发修订、过期审批或发布失败 | 读者不会看到不同版本的正文和 `metadata` 拼在一起。过期审批或失败的发布不会改变当前版本及其过滤结果。 |
| 直接写入或提交候选时，`metadata` 中含有无法归档的值 | 写入被拒绝，原有版本仍可导出。 |

# Drawbacks

即使只改动 `metadata` 中的一个值，也会产生新版本。各通道维护过滤信息会增加存储和写入开销。
在较大的 Scope 中，保证返回满足条件的最近邻可能增加检索延迟。

# Rationale and alternatives

复用 `pc_artifacts.metadata` 可以沿用现有版本身份、历史读取和归档冲突规则。单独建表能进一步隔离应用的 `metadata`，
但需要额外维护版本关联和归档一致性。将 `metadata` 放进正文会改变正文摘要，可变标签则无法还原每个版本当时的 `metadata`。

目前只有 Experience 需要这套标量等值规则。仅凭一个 Family 的需求就确定公共接口，可能限制其他 Family
选择合适的标量类型和比较规则。因此，先由 Experience 统一写入校验和查询比较规则，并决定条件如何组合。
等第二个 Family 有相同需求时，再考虑将共用的标量类型和等值判断提取到 Artifact Core。

# Prior art

[RFC 1467](1467_artifact_tags.md) 支持按标签筛选制品。标签可独立修改，系统不保留各版本的标签快照。
取碗示例要求更正夹爪类型后仍能读到第 1 版的 `two_finger` 和第 2 版的 `three_finger`，因此 `metadata` 随版本保存。

[Mem0 Platform](https://docs.mem0.ai/platform/features/v2-memory-filters) 允许在 `filters` 中用 `metadata` 的键值对筛选记忆。
[LangGraph Store](https://docs.langchain.com/oss/python/concepts/memory) 将长期记忆保存为 JSON 文档，检索时用
`filter` 匹配文档字段。启用语义检索后，还可用 `query` 按语义相似度排序。本提案也将问题和条件分开表达。
Agent 用 `query` 描述“怎样避免碗沿滑脱”，用 `filters.metadata` 限定夹爪类型、碗的叠放状态和任务的最终结果。

[Pinecone](https://docs.pinecone.io/guides/search/filter-by-metadata) 支持对 `metadata` 中的字符串、数字和布尔值做等值匹配，
也支持按数值范围或一组可选值筛选。本文的取碗和排障示例只需匹配已知的值，因此本提案只支持标量等值匹配，且所有条件必须同时满足。

[Milvus 的标准过滤](https://milvus.io/docs/filtered-search.md) 先按标量条件限定检索范围，再对符合条件的记录执行近似最近邻检索。
本提案要求文本和向量检索的各个通道都先过滤，再选取候选。以取碗任务为例，设置 `limit=1` 后，
即使最相似的经验描述的是单独摆放的碗，也会因不满足 `stacked: true` 而被排除，不占用唯一的结果名额。

# Unresolved questions

- Scope 的大小和满足过滤条件的经验占比如何影响检索延迟？
- `metadata` 的大小和需要同步更新的检索通道数量如何影响写入成本？

# Future possibilities

其他 Family 可以根据各自的需求，独立决定是否支持对 `metadata` 做标量过滤。
