---
title: "RFC 3257：按结构化 Profile 属性检索主体"
description: "在授权范围内按当前标签筛选主体，返回精确画像版本。部署可独立启用索引，无需重新生成画像。"
---

- Proposal Name: `structured_profile_search`
- Start Date: 2026-12-14
- RFC PR: [oceanbase/powercontext#3257](https://github.com/oceanbase/powercontext/pull/3257)
- Tracking Issue: [oceanbase/powercontext#3101](https://github.com/oceanbase/powercontext/issues/3101)

# 摘要

拟议的 `POST /v1/profile/search` 在已获授权的 Scope 范围内按当前标签值查找主体。
本提案采用 [RFC #3102](https://github.com/oceanbase/powercontext/pull/3102) 提议的结构化 Profile 取值、证据和新鲜度规则。
本提案独立定义检索、索引和运维契约。未启用检索时，Profile 的生成、外部输入、审核和读取仍可独立工作。

# 动机

应用想找出购买意向高、偏好汽油车且预算至少 200,000 元的客户。
逐份下载历史画像会混入过期结论，逐个请求当前画像又需要大量往返。
对已有的结构化画像，管理员应能直接启用检索，无需重发业务 Schema 或调用模型。
其他企业即使共用同一份 Schema，其客户数量也不应影响本次查询能否完成。

# 使用指南

应用选择一个企业子树，用两个分析标签和一个外部提供的整数预算 `budget_yuan` 筛选客户。
管理员为指定 Schema 版本和主体角色启用这些字段后，应用可以任意组合受支持的条件。
没有子树枚举权限的应用可以改用 `exact`，列出已授权的 `scope_ids`。

```json
{
  "selection": {"mode": "subtree", "root_scope_id": "scp_company"},
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "schema_sales", "revision": 2}
    },
    "digest": "sha256:<schema-digest>"
  },
  "subject_role": "customer",
  "where": {"all": [
    {"key": "purchase_intent", "op": "eq", "value": "high"},
    {"key": "energy_preference", "op": "eq", "value": "gasoline"},
    {"key": "budget_yuan", "op": "gte", "value": 200000}
  ]},
  "limit": 50
}
```

每个命中的主体 Scope 返回一项。

```json
{
  "items": [{
    "scope_id": "scp_customer_001",
    "subject": {"key": "customer-001", "role": "customer"},
    "profile": {
      "address": {
        "scope_id": "scp_customer_001",
        "artifact": {"family": "profile", "artifact_id": "profile", "revision": 8}
      },
      "digest": "sha256:<profile-digest>"
    },
    "label_schema": {
      "address": {
        "scope_id": "scp_config",
        "artifact": {"family": "profile-schema", "artifact_id": "schema_sales", "revision": 2}
      },
      "digest": "sha256:<schema-digest>"
    },
    "matched_labels": [
      {"key": "purchase_intent", "value": "high"},
      {"key": "energy_preference", "value": "gasoline"},
      {"key": "budget_yuan", "value": 220000}
    ]
  }],
  "evaluated_at": "2026-12-08T00:00:00Z",
  "next_cursor": null
}
```

`subject.key` 来自显式策略绑定。如果它是客户 ID，应用通过已有业务映射解析电话号码。
如果应用有意将电话号码用作该键，则按相同授权规则返回。
搜索绝不从生成的段落或主被叫方向猜测号码。
点击命中标签时，读取响应中指定的精确 Profile 版本，并沿该标签的证据引用查看来源。
后续 head 变化不得为已展示结果静默替换另一份证据。

```mermaid
flowchart LR
    P["One immutable Profile revision: prose + labels + evidence"] --> T["Head and current query projection commit together"]
    T --> J["One JSON query row per subject with stable label keys"]
    Q["Authorized Scope selection + typed filters"] --> I["Batch reads by Scope ID + current-state checks"]
    J --> I
    I --> R["Subject key + exact Profile revision + matched labels"]
    R --> B["Application resolves the business number"]
    R --> E["Read that revision and inspect label evidence"]
```

# 参考设计

## 1. 按 Schema 和主体角色启用检索

可读取目标 Schema 的运维管理员在部署配置中指定精确的 Schema 地址、摘要、主体角色和允许筛选的字段。
例如，以下配置支持单独按预算筛选，也支持指南中的三个条件一起筛选。

```json
{
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "schema_sales", "revision": 2}
    },
    "digest": "sha256:<schema-digest>"
  },
  "subject_role": "customer",
  "fields": ["purchase_intent", "energy_preference", "budget_yuan"]
}
```

每个精确 Schema 和角色组合共用一份完整的当前投影及就绪状态。首次启用时按第 4 节核验并投影所有符合条件的
v2 画像，包含当前尚未开放筛选的字段。v1 文本画像没有结构化取值，检索服务不会为它生成标签。

服务端按 Schema 校验字段清单。增加一个已投影且受支持的筛选字段只需修改清单，无需登记查询组合、
安装索引、重建投影或改动主体策略。业务 Schema 不含 `query_indexes`。检索配置不授予数据权限。
撤销检索时先停止相关查询并使相应游标失效，再清理闲置投影。上述操作均保留业务版本、证据和 Source 游标。

## 2. 授权与匹配

首版 API 接受现有 `ScopeSelection` 中的 `exact` 和 `subtree` 形式。不支持部署范围的 `all`。
`exact` 要求对每个请求 Scope 具有 `scope.read` 权限。`subtree` 保留现有枚举所需的 `server.observe` 要求。
仅读取父 Scope 无法满足该要求。两种选择模式下，每个返回主体都需要当前 `scope.read` 权限，
并通过 Profile 制品读取及治理检查。仅分享一个制品，不授予 Scope 范围查询权限。
读取固定版本 Schema 需要独立权限。搜索或读取 Profile 的权限不授予底层证据访问权。
查看证据时重新检查 Source 权限。

服务使用有索引的父子关系展开实际层级，并限制 Scope ID 数量。
业务 `account_id`、相同标题或共享 Schema 都不是授权边界。
即使应用认为某主体属于该企业，只要其 Scope 不在子树内，就不会被纳入。
应用必须显式建立层级，或提供通过业务映射得到的 Scope ID。父子关系不授予继承式读取权限。

每一页在当前授权上下文中解析一次选择范围。显式请求的 Scope 未获授权时，返回授权失败。
子树候选中不可访问的主体，在返回结果前排除。响应元数据不得暴露它们的 ID、取值、数量或排序位置。
后续页面重新检查授权及层级变化。实现必须经过真实的访问控制提供方路径，
不能仅依据调用者提供的企业 ID 进行过滤。

### 谓词、有效性及返回身份

请求固定一个精确的 Schema 地址及摘要，并指定一个主体角色。使用稳定字段键，不使用翻译后的名称。
`where.all` 接受一至八个条件，字段必须已开放筛选，全部条件满足才命中。

- 枚举、布尔、整数及有界字符串支持 `eq`。枚举按稳定键匹配。
- `integer` 是有符号 64 位整数，还支持 `gte` 和 `lte`。拒绝溢出、字符串转数字及把布尔值当作整数。
- `string` 须由 Schema 声明 UTF-8 字节上限 `max_bytes`。拒绝超长查询值。各后端均按字节精确比较，
  保留大小写、尾随空格及 Unicode 字节差异。仅凭 `_bin` 排序规则名称不能证明符合这些语义。

`number` 和未声明上限的字符串可以存入 Profile，首版不开放筛选。多值字段、OR/NOT、子串、同义词、
语义相似性和任意排序也不在范围内。普通制品 Tag 检索保留其现有语义。

同页按一个 `evaluated_at` 判定同一主体、精确 Schema 和当前 Profile 版本的所有条件。
每个命中字段必须为 `asserted`、非空且未过期。未知、冲突、撤回、缺失或过期均不命中，缺失不表示否定。

`analysis_state.status` 描述段落。每个分析字段独立计算有效状态，只有 `current` 可命中，
`needs_refresh` 和 `not_generated` 均不命中。新联合评估的字段共享实际准入的外部输入集，未引用不代表无依赖。
外部字段重新赋值、撤回或到期，仅使依赖它的结果失效。同值的新回执也算重新赋值，精确重放无影响。
原样沿用且独立有效的标签仍可匹配，即便段落已过时。人工改写的结果关联全部外部字段。
检索直接使用发布版本中各标签的状态和依赖到期时间。外部字段只检查自身状态和到期时间。混合查询逐项应用相应规则。
到期在读取时计算，沿用和恢复不延长有效期。

## 3. 按 Scope 有界查询

每页先解析并授权选择范围，再按 `scope_id` 主键批量读取当前投影。对所有受支持的筛选组合使用相同的工作量计量和排序规则。
以下默认预算须通过真实负载验证。

| 限制 | 建议默认值 | 计量方式 |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_SCOPES` | 1,000 | `exact` 的唯一 ID 或 `subtree` 中含根的全部 Scope，包含没有画像的节点 |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_CANDIDATES` | 5,000 | 每批查找前按每个 ID 计一个候选，含未命中、预读和重试。在取值、状态、到期及逐项权限筛选前计量 |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_PAGE_SIZE` | 100 | 返回的主体数，请求默认 50 |

`exact` 先检查列表长度。`subtree` 通过 `(parent_scope_id, scope_id)` 索引逐层展开，发现第 1,001 个 Scope 即停止。
两种选择超限都返回 HTTP 422，不返回部分结果或游标。缩小返回页不能绕过展开限制。

例如，总部下设华东、华南两个大区，各有 1,500 个客户。总部和两个大区的子树都超出默认上限。
如果应用持有获授权的客户 ID 映射，可以将每个大区的客户 Scope 分为 1,000 和 500 两批，用 `exact` 独立查询。
也可以逐个查询上限内的门店子树。若组织节点本身也有目标画像，应用还须覆盖这些节点。
各批独立分页，应用按 Scope ID 合并。分批查询不保证同一时刻的完整快照。

### 读取与可选索引

按 Scope ID 升序处理，只读取选定 ID。即使共用同一 Schema 的另一企业有 5,000 位客户预算更低，
单查一位预算 22 万元的客户也只计一个候选。禁止全局按预算扫描再排除其他企业，禁止解码历史 Profile BLOB。

受管迁移可安装少量联合索引，例如按 `(scope_id, purchase_intent, energy_preference, budget_yuan)` 组织的生成列索引，
用于在读取完整 JSON 前排除不匹配的值。采用参数绑定，业务文本不能生成 SQL。启用可选索引须满足两项条件。

1. 启用前按精确 Schema 验证稳定键、JSON 路径、类型、全部合法取值和比较规则。验证所有枚举键、整数全范围及
   字符串的 `max_bytes`，不能仅抽查存量。例如 Schema 允许 128 字节，索引只支持 64 字节，则该 Schema 不使用此索引。
   后续合法的 65 字节取值仍可写入并通过主键查询。对不适用的类型或取值，生成列须安全返回 null，不能截断、
   强制转换或导致其他 Schema 的写入失败。
2. 真实执行计划须证明只对选定 Scope 做有界查找，并与主键读取使用相同的候选计数、授权、有效性判断和返回顺序。
   只有实测能减少读取成本时才采用。索引缺失或无法证明兼容时，继续按主键查询。

### 分页与失败

以最后返回的 Scope ID 为界，下一页只检查更大的 ID。预算内无法确认本页及下一项命中或末尾时，
明确失败且不返回部分结果或游标。筛选后的 SQL LIMIT 无法替代候选预算。禁止无界排序、总数扫描或未计量的剩余筛选。
另测 MVCC 版本和物理读取成本，后端超时须显式失败。

每页使用一致的数据库快照核对投影、head、绑定、层级和治理状态，或有界地重检身份并重试。
正常并发发布不构成损坏，一致视图中的身份不符须停止查询。返回前重新检查当前权限。
响应不包含原始证据、完整画像或精确总数。

签名游标绑定 Principal/授权上下文、规范化筛选及选择范围、展开集合的摘要、精确 Schema、主体角色、
最后返回的 Scope ID、投影代次和到期时间。续页在原请求中携带 `cursor`，再次检查授权和成员集合。
普通 Profile 发布或可选索引调整不使游标失效。每页重新判断有效期，已经翻过的 Scope 若新近符合条件，
须重新查询才能看到。实现时更新 `openapi/powercontext.yaml` 并重新生成 HTTP/SDK 契约。

| 条件 | 结果 |
| --- | --- |
| 所需权限被撤销 | HTTP 403。错误中不回显无权访问的证据 |
| 字段未开放，或谓词、类型、操作符无效 | HTTP 422 `unsupported_filter`。不兜底扫描或调用模型 |
| 超出 Scope 或候选工作量预算 | HTTP 422 `query_budget_exceeded`。不返回部分结果 |
| 未启用该 Schema 和角色的检索 | HTTP 422 `query_not_indexed` |
| 投影构建中、不完整、不一致或查询所需的主键或父级索引不可用 | HTTP 503 `profile_query_not_ready`。绝不返回空命中列表 |
| 查询、选择集合或投影代次变化，游标过期或无效 | HTTP 409 `profile_query_cursor_invalid`。权限撤销仍返回 HTTP 403 |

## 4. 当前投影、发布与恢复

完整的不可变 Profile 仍存放在 `pc_artifacts`。`pc_profile_query_current` 为已启用检索的每个主体 Scope
保留至多一行，`pc_profile_query_state` 在部署内按精确 Schema 和主体角色保存就绪信息。

| 列或逻辑字段 | 含义 |
| --- | --- |
| `scope_id` | 主键。关联实际 Scope 及其当前 Profile head |
| `profile_revision`, `profile_digest` | 此行表示的精确已发布快照 |
| `schema_scope_id`, `schema_artifact_id`, `schema_revision`, `schema_digest` | 精确的定义身份。不同 Schema 中的同名字段不等价 |
| `subject_key`, `subject_role` | 用于解释快照的显式主体绑定 |
| `labels_by_key` | 稳定字段键对应的 JSON 对象，每个分析标签另存 `analysis_status` 和 `analysis_valid_until`，分别记录该标签的分析状态及其外部依赖的最早有限到期时间 |
| `projection_version`, `build_generation` | 投影格式及重建代次身份 |

每个 `labels_by_key` 成员包含 `value_type`、有类型的 `value`、`state`、写入方类别、观察时间及有效期。
例如，`labels_by_key.purchase_intent.value` 只属于 `purchase_intent`。
取值从已校验快照复制，不从段落重新抽取。时间比较使用规范化的 UTC 整数微秒。
可空的到期时间表示未声明到期时间，而不是未知的解析结果。
此行不重复保存证据正文、段落或转写文本。通过 Profile 版本及标签键，从权威存储解析证据。

只有当前已发布的 v2 画像与生效主体和 Schema 一致且符合治理要求时，才有可检索的投影。
v1、已删除的画像、待审核 Candidate 和历史版本不参与当前检索。仅策略版本计数器递增不影响投影。

改绑 Schema 时立即移除不匹配的旧投影。在发布匹配版本前，新旧 Schema 均查不到该主体。
例如，新增贷款偏好后，即使还没有新通话，外部系统也可以撤回预算并按新 Schema 发布。
若已为该版本启用检索，独立有效的能源偏好可立即命中。撤回的预算、依赖预算的过时分析、
处于 `unknown` 和 `not_generated` 的贷款偏好均不命中。该过程不调用模型。

已启用检索的范围内，常规生成、Candidate 和 Dream 审批、人工写入、恢复、外部输入、重新绑定、
删除和治理变更必须在修改 head 或查询资格的同一事务中更新或移除投影。写入失败则一并回滚，
包括外部回执。重放不推进状态。恢复 v1 时移除投影，恢复 v2 时保留历史时间并重新检查绑定。
派生数据不能阻止合法清理。

`pc_profile_query_state` 记录投影格式、重建代次、状态（`building`、`ready` 或 `failed`）及重启检查点。
启用时缺少完整投影、投影格式变化或数据需要修复时，在维护窗口内执行以下操作。

1. 通过持久化的维护隔离机制暂停所有进程对相关画像的写入和查询，标记新代次为 `building`。
2. 按 Scope ID 有界分批读取符合条件的当前快照，确定性地构建投影。中断后从检查点幂等恢复。
3. 校验完整覆盖及每行身份，确认无缺失、冗余或不匹配的行后标记为 `ready`，再恢复服务。
   失败时保持查询不可用。查询请求不触发重建。

启动时核验投影格式和已完成的覆盖，发现不一致即停止相关查询，不能在每次请求中扫描全集。
重建投影使旧游标失效。复用、更换或移除兼容的可选索引不改变投影代次，也不要求重新回填投影。
整库原生恢复必须恢复匹配的完整投影和就绪状态，否则等待重建。可移植导入保留权威身份，
按目标部署的绑定从快照重建，不信任导入的索引行。重建不调用模型、不产生 Profile 版本、不推进 Source 游标。

按[数据库迁移](../docs/operate/database-migrations.md)在 Server 和 MySQL 的累计 `000` 中注册两张派生表、
父级查询索引和已安装生成列及索引。同步 SQLite、OceanBase、seekDB 布局、快照、指纹及恢复注册，
不修改冻结历史。可移植导入按目标部署独立核验绑定，不继承原部署的授权或就绪状态。

## 5. OceanBase 可行性证据及边界

2026-12-08 在一个临时 MySQL 模式 OceanBase CE **4.3.5.4** 数据库中，使用 **10,010 条合成记录**执行了实验。
实验使用按键组织的 JSON 对象及标量生成列。其示例业务表不是 PowerContext 迁移。
SQL 中的 `account_id` 是测试数据筛选条件，不是授权实现。以下定义来自该次实验。

```sql
intent_level VARCHAR(16) GENERATED ALWAYS AS (
  JSON_UNQUOTE(JSON_EXTRACT(tags, '$.intent_level.value'))
) VIRTUAL,
budget_yuan BIGINT GENERATED ALWAYS AS (
  CAST(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(tags, '$.budget_yuan.value')), 'null') AS SIGNED)
) VIRTUAL,
energy_preference VARCHAR(16) GENERATED ALWAYS AS (
  JSON_UNQUOTE(JSON_EXTRACT(tags, '$.energy_preference.value'))
) VIRTUAL,
KEY idx_profile_filter (
  account_id, analysis_status, intent_level, energy_preference, budget_yuan
)
```

这些是已测试的建表定义片段，不是可直接复制的生产校验或迁移。
测试数据中的 `intent_level` 字段与指南中的 `purchase_intent` 示例作用相同。
生产生成列仍需遵守前述严格类型/范围校验，以及精确 Schema 限定的覆盖规则。

| 实验 | 观察结果 |
| --- | --- |
| 企业 A + 当前有效分析 + 高意向 + 汽油车 + 预算至少 200,000，且意向已确认、未过期 | 精确返回主体 S001 和 S002。无索引提示的 EXPLAIN 使用 `TABLE RANGE SCAN profile_lookup(idx_profile_filter)` |
| 将 S001 意向从高改为低 | 只剩 S002 |
| 将 S002 分析标记为 `needs_refresh` | 此依赖分析的查询无命中 |
| 将 S002 恢复为当前有效，再删除其投影行 | 删除后无命中 |
| 用等价 JSON 表达式代替生成列谓词 | 结果相同，但该次执行采用企业主键范围加 JSON 筛选，没有使用联合索引 |
| 执行两种 `CREATE SEARCH INDEX ... WITH PARSER standard` 形式及一种 `INCLUDE_PATHS` 形式 | 此 4.3.5.4 服务端返回 SQL 错误 1064。未验证原生 Search Index |
| 分别搜索数组的键和值 | 错误匹配 `intent_level=low` 与另一个标签的 `value=high`。保持对象对应关系的 `JSON_CONTAINS` 谓词正确排除该记录 |
| 通过字符转换及 JSON 提取读取 UTF-8 JSON Profile BLOB | 成功。固定数组位置的生成列索引 DDL 也成功，但它不是稳定键查询设计，也没有通过执行计划验收 |

测试数据的状态/到期场景只改变意向字段，并使用固定评估时间。
更新/删除测试是手工 SQL，不是 PowerContext 自动传播。
这些结果证明数据库可行性，不能证明生产规模延迟、并发、全部字段的到期正确性、真实 API 行为或已发布功能可用性。
测试后已移除临时数据库。仍须完成下文规定的发布到搜索完整链路验收。

OceanBase 在 [v4.6.0 发布说明](https://github.com/oceanbase/oceanbase/releases/tag/v4.6.0_CE)中介绍了原生 Search Index。
[CREATE INDEX 参考](https://docs.oceanbase.com/oceanbase-database/V4.6.0-create-index-mysql-compatible-mode)
区分 Search Index 路径选项与全文解析器选项。
较新版本的原生 Search Index 可以作为未来的执行后端，不是前置条件，也不是自动启用的兜底。
其实际版本、堆表/布局约束、路径/类型匹配、同对象语义、迁移及执行计划，都必须单独验证。
当前 Profile BLOB 是 UTF-8 JSON，并非本质上不可解析的数据。
引入派生当前投影，是为了稳定标签身份、选择当前 head、提供高效索引，以及保证授权和生命周期正确。

实验索引以 `account_id` 开头。它未验证有界子树展开、主键批取、以 `scope_id` 开头的可选索引或共享 Schema 下的候选隔离。

## 6. 验收

在 HTTP、SDK、实际访问控制提供方以及真实 SQLite、OceanBase 和受支持的 seekDB 版本上分别验证查询、升级与恢复。
以下场景均为实现要求。

1. 在选定企业中按高意向、汽油车偏好及整数预算范围查询。只返回匹配且获授权的主体及精确版本。
    应用将每个返回的主体键解析为业务号码。
2. 标签数组包含 `purchase_intent=low` 和 `satisfaction=high`。查询高购买意向不能命中。
    数组重新排序或展示名称翻译，不改变稳定键的查询结果。
3. 未知、冲突、撤回、过期及缺失值不匹配。对每个筛选条件应用状态/到期检查。
    分析过时时，外部/分析混合筛选及仅外部字段筛选都符合各自规则。
4. 不同企业的 Schema 名称/字段键相同，但精确 Schema 身份、主体角色、Scope 选择或权限不同。
    不出现跨企业结果。仅有父级读取权不能枚举子树。通过配置的访问控制提供方，
    验证显式选择及当前逐制品/Source 授权。
5. 所有发布路径都原子更新查询投影。常规审批及外部输入期间注入投影失败。
    新 head 和回执均不可见，原已发布查询结果保持可用。
6. 改变绑定、恢复 v1/v2、删除、撤回、到期或撤销访问权。查询不能返回不符合条件的当前值。
    之前返回的条目仍解析到其自身获授权的精确版本，绝不替换成其他 head。
7. 校验字段清单、谓词及参数类型。拒绝数值溢出、隐式转换和字符串截断。验证大小写、尾随空格和 Unicode 字节差异。
    不支持的筛选明确失败，不进行 BLOB 扫描、模型调用或返回成功的空列表。
8. 在每个真实后端验证有界的父子索引展开和主键批取。对可选联合索引比较相同请求的结果、顺序、候选计数和执行计划。
    使用普通及低选择性条件测量物理读取、写入量、投影及索引大小和延迟，覆盖到期和授权过滤。
9. 分别用 1,000 和 1,001 个 Scope 测试 `exact` 和 `subtree`。超限时即使只请求一项也返回 422。
    验证总部及大区超限后可按授权客户 ID 分批查询。另设较低的候选预算，验证预读和重试均被计量。
10. 验证并发发布、重建中断、跨进程写入隔离、缺失行及错误版本。恢复前拒绝不完整投影。
    从精确当前版本恢复或重建，无模型调用、Profile 版本或 Source 游标变化。重建后旧游标失效。
11. 更改查询、Schema、角色、选择集合或 Principal，在翻页期间移动子树成员或撤销权限。
    按契约失败或重新授权。普通发布不使全部游标失效，每页重新判断有效期。
12. 即使另一企业有 5,000 位客户排在全局预算顺序前面，单查一位客户只计一个候选。
    开放其他已投影字段后可自由组合筛选，无需登记组合或重建。更换兼容的可选索引后原游标仍可用。
13. Schema 允许 128 字节的字符串，存量均在 64 字节以内。拒绝启用仅支持 64 字节的索引。
    写入合法的 65 字节取值后，通过主键可查到该值，共用 Schema 的其他企业仍可查询。
14. 段落过时且一个分析标签依赖过期事实时，独立沿用的有效标签和有效外部字段仍可分别命中。
    同轮新评估且准入了该事实的标签即使没有引用它也不能命中。
15. 仅策略版本计数器变化时，原投影继续可查。改绑新增贷款偏好的 Schema 后，先验证旧投影移除，
    再提交预算撤回。新版本的独立能源偏好仍可查，预算、依赖它的旧结论及尚未评估的贷款偏好均不命中。

# 缺点

事务投影会增加存储和写入成本，投影重建期间相关查询不可用。
超出范围上限需要应用分批查询并合并。实时分页及分批结果均不保证一致快照。

# 设计依据与替代方案

按标签维护派生索引行也能保留一份权威 Profile，且可减少为新字段安装生成列的需求。
代价是每次发布可能更新多行，多条件检索还须按同一主体和版本求交、去重并控制中间候选数量。
首版选择每个主体一行。按主键查找即可处理范围内的任意受支持组合，联合索引只用于降低实际读取成本。
若按组织根预先划分互斥的查询范围，总部和下属大区就无法同时成为查询根，部门迁移也需要维护成员关系。
普通制品 Tag 缺少类型和逐项有效性。全量解码 Profile BLOB 无法限制集合工作量。

# 既有设计

[Profile 制品](1485_profile_artifact.md) 定义按 Scope 管理的画像。
[制品 Tag](1467_artifact_tags.md) 负责发现。两者保留各自的生命周期。

# 未决问题

发布前需根据真实负载确认预算、各后端的主键批取成本，以及哪些可选联合索引值得维护。

# 未来可能性

面向大型多层级组织的单次查询、在线重建、快照导出、更多谓词和原生 Search Index 可另行评估。
