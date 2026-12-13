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
操作者应能为已有画像增加检索能力，既不重发业务 Schema，也不重新调用模型。
共享同一套字段定义的其他企业有多少客户，不应决定一次小范围查询能否完成。

# 使用指南

运维方为精确 Schema 和主体角色启用查询形式后，管理员可在企业子树中执行下列查询。
没有子树枚举权限的应用可以改用 `exact`，列出已授权的 `scope_ids`。

```json
{
  "selection": {"mode": "subtree", "root_scope_id": "scp_company"},
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "customer", "revision": 2}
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
        "artifact": {"family": "profile-schema", "artifact_id": "customer", "revision": 2}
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
    Q["Authorized Scope selection + typed filters"] --> I["Installed indexes + current-state checks"]
    J --> I
    I --> R["Subject key + exact Profile revision + matched labels"]
    R --> B["Application resolves the business number"]
    R --> E["Read that revision and inspect label evidence"]
```

# 参考设计

## 1. 部署独立启用检索

受管迁移安装版本化的物理索引清单，列出后端和版本、索引 ID 和版本、键、JSON 路径、标量类型和边界、
比较规则、等值前缀、可选的整数范围列及排序。查询只绑定参数，业务文本不能生成 SQL。
运维管理员通过部署配置将精确的 Schema 地址和摘要、主体角色、允许的查询形式关联到已安装的执行计划。
下例表示为同一组字段启用 Scope 主键计划。

```json
{
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "customer", "revision": 2}
    },
    "digest": "sha256:<schema-digest>"
  },
  "subject_role": "customer",
  "fields": ["purchase_intent", "energy_preference", "budget_yuan"],
  "plan": {"id": "scope-primary", "version": 1}
}
```

业务 Schema 不包含 `query_indexes`。计划绑定不授予任何数据权限。
管理员须能读取目标 Schema，服务端校验精确版本、摘要、字段定义、类型、边界及实际后端能力。
启用前在受影响范围内分批核验全部符合条件的当前版本并建立投影，任何不兼容存量都会阻止该绑定就绪。
不得舍弃异常行、截断或强制转换。已有物理计划可复用，无需 DDL、修改主体策略、重发 Profile 或调用模型。

运行时逐页核验绑定、计划版本和就绪代次。新值符合业务 Schema 却超出检索计划边界时，
在发布事务内将受影响计划标为不可用并阻止其继续返回结果，允许合规的业务写入。
撤销部署绑定时先停止查询并使旧游标失效，再清理不再需要的派生数据。其他计划仍需的投影保留。
这些操作都不改变业务版本、证据或 Source 游标。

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

请求固定一个精确的 Schema 地址及摘要，并指定一个主体角色。谓词使用稳定字段键，不使用翻译后的名称。
`where.all` 是非空的合取条件。首版允许枚举、布尔、整数及有界字符串字段使用 `eq`。
整数范围额外支持 `gte`/`lte`。此查询契约中的整数是有符号 64 位值。
已安装索引使用的 Schema 字段，在激活和发布时必须校验该范围。
不允许字符串到数字的隐式转换、将布尔值视为整数、静默截断或溢出后转为零。
有界字符串采用声明的 UTF-8 字节长度上限及逐字节精确比较，包含大小写和尾随空格，不做隐式 Unicode 规范化。
各支持后端的比较语义必须一致。仅使用名为 `_bin` 的排序规则，不能证明符合这些语义。
物理定义必须保留字节，例如采用经过验证的二进制标量投影。拒绝超长查询值。
业务写入超出计划限制时按第 1 节处理，生成列安全返回 null，不能截断或阻止合法的业务写入。
通用 `number` 字段仍是有效的 Profile 内容，但不纳入首版查询契约的索引范围。
本次不包含小数精度、多值字段、OR/NOT、子串匹配、同义词、语义相似性或任意排序。
普通制品 Tag 检索保留其独立的现有语义。

同页按一个 `evaluated_at` 判定同一主体、精确 Schema 和当前 Profile 版本的所有条件。
每个命中字段必须为 `asserted`、非空且未过期。未知、冲突、撤回、缺失或过期均不命中，缺失不表示否定。

`analysis_state.status` 描述段落。每个分析字段独立计算有效状态，只有 `current` 可命中，
`needs_refresh` 和 `not_generated` 均不命中。新联合评估的字段共享实际准入的外部输入集，未引用不代表无依赖。
输入变化或到期会使依赖它的字段失效。原样沿用且独立有效的标签仍可匹配，即便段落已过时。
只有更新的字段位于该结果的依赖集中，才会影响该结果。人工改写的结果关联全部外部字段。
检索直接使用发布版本中各标签的状态和依赖到期时间。外部字段只检查自身状态和到期时间。混合查询逐项应用相应规则。
到期在读取时计算，沿用和恢复不延长有效期。

## 3. 两种有界执行计划

建议的默认预算需经实测确认。`POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_SCOPES` 限制每页展开
1,000 个 Scope，`POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_CANDIDATES` 限制每页检查 5,000 个候选，
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_PAGE_SIZE` 限制返回 100 项，默认请求 50 项。
每次最多八个谓词。

**小范围优先按 Scope 读取。** `exact` 和可在上限内展开的 `subtree` 使用已准入的主键计划。
通过 `(parent_scope_id, scope_id)` 索引展开，发现第 1,001 项即停止。
按 `scope_id` 主键批量点查，每个请求的 ID 先计一个候选，再筛选当前投影。
在有界集合内按 Scope ID 排序并续页。禁止扫描全表或解码历史 Profile BLOB。
假设目标客户预算 22 万，同一 Schema 下另一企业有 5,000 人预算介于 20 万和 22 万之间。
只查该客户时只计一个候选。全局按预算排序会把该客户排在第 5,001 位。

**大范围先限定业务范围。** 超限的 `exact` 需显式分批。超限的 `subtree` 仅当请求根恰好对应已安装、
覆盖完整的业务分区时才可使用范围计划。预先在部署绑定中登记允许的子树根，再按服务端核验的真实子树派生 `partition_root_scope_id`。
所有范围计划共享一套互不重叠的根，每个主体至多属于一个分区。层级变更须在同事务内更新成员资格或使受影响计划失效并等待重建。
分区代次代表精确成员集合，不能用请求方声明的企业 ID 替代，也不能替代逐项授权。

联合索引以分区根、精确 Schema 和角色开头，再按等值条件、可选整数范围及 Scope ID 顺序读取。
生成列对无关类型或未绑定计划安全返回 null。固定数组位置、非前导列和任意 JSON 表达式不能证明计划可用。
每批先计索引候选，再做状态、到期和授权过滤。不能先全局扫描再按 Scope 排除无关组织。
未安装匹配计划时拒绝该查询，无法在展开预算内完成且无适用分区的请求需要分批。

范围计划按完整索引顺序续页。两种计划都使用最后返回项的完整排序元组，Scope ID 消除同值歧义。
预读也计入候选预算。预算内不能确认完整页及后续命中或末尾时，明确失败且不返回部分结果或游标。
剩余筛选后的 SQL LIMIT 不能约束候选工作量。验收须排除无界排序、总数扫描及提前执行的无界剩余筛选。
另测 MVCC 版本和物理读取成本，后端超时须显式失败。

每页使用一致的数据库快照核对投影、head、绑定、层级和治理状态，或有界地重检身份并重试。
正常并发发布不构成损坏，一致视图中的身份不符须停止查询。返回前重新检查当前权限。
响应不包含原始证据、完整画像或精确总数。

签名游标绑定 Principal/授权上下文、规范化筛选及选择范围、解析后的选择摘要、精确 Schema、主体角色、
所选索引/顺序、投影代次及到期时间。后续请求必须携带相同查询，并重新通过授权。
查询改变、层级/选择范围改变、索引重建、配置不匹配或游标过期时失败，不能静默重新开始。
普通 Profile 发布不会使全部游标失效。实时 keyset 分页中，并发取值/head 变化可能使主体跨越页面边界，
造成跨页遗漏或重复。客户端可以按 Scope 去重或重新查询。本 API 不承诺快照导出。
每页都按自身当前时间重新评估到期状态。

后续请求在原查询中携带 `cursor`。选择摘要对小范围使用展开集合，对大范围使用分区根和成员代次。
实现时更新 `openapi/powercontext.yaml` 并重新生成 HTTP/SDK 契约。

| 条件 | 结果 |
| --- | --- |
| 所需权限被撤销 | HTTP 403。错误中不回显无权访问的证据 |
| 无效谓词/类型/操作符，或未安装匹配的查询形式 | HTTP 422 `unsupported_filter` 或 `query_not_indexed`。不兜底扫描或调用模型 |
| 超出 Scope 或候选工作量预算 | HTTP 422 `query_budget_exceeded`。不返回成功的部分结果 |
| 投影构建中、不完整、不一致或后端索引不可用 | HTTP 503 `profile_query_not_ready`。绝不返回空命中列表 |
| 查询/选择范围/配置变化，游标过期或无效 | HTTP 409 `profile_query_cursor_invalid`。权限撤销仍返回 HTTP 403 |

## 4. 当前投影、发布与恢复

完整的不可变 Profile 仍存放在 `pc_artifacts`。`pc_profile_query_current` 为已启用检索的每个主体 Scope
保留至多一行，`pc_profile_query_state` 按部署和绑定保存就绪信息。

| 列或逻辑字段 | 含义 |
| --- | --- |
| `scope_id` | 主键。关联实际 Scope 及其当前 Profile head |
| `profile_revision`, `profile_digest` | 此行表示的精确已发布快照 |
| `schema_scope_id`, `schema_artifact_id`, `schema_revision`, `schema_digest` | 精确的定义身份。不同 Schema 中的同名字段不等价 |
| `policy_version`, `subject_key`, `subject_role` | 用于解释快照的显式主体绑定 |
| `query_index_refs`, `partition_root_scope_id` | 部署解析的计划身份及可选业务分区根 |
| `labels_by_key` | 稳定字段键对应的 JSON 对象，每个分析标签另存 `analysis_status` 和 `analysis_valid_until`，分别记录该标签的分析状态及其外部依赖的最早有限到期时间 |
| `projection_version`, `build_generation` | 投影格式及重建代次身份 |

每个 `labels_by_key` 成员包含 `value_type`、有类型的 `value`、`state`、写入方类别、观察时间及有效期。
例如，`labels_by_key.purchase_intent.value` 只属于 `purchase_intent`。
取值从已校验快照复制，不从段落重新抽取。时间比较使用规范化的 UTC 整数微秒。
可空的到期时间表示未声明到期时间，而不是未知的解析结果。
此行不重复保存证据正文、段落或转写文本。通过 Profile 版本及标签键，从权威存储解析证据。

只有符合条件的当前 v2 head，且与生效的主体/Schema 绑定匹配时，才可被搜索。
v1 head、已删除或不符合条件的 head，以及绑定已变化的 head，都没有符合查询条件的投影行。
待审核 Candidate 不属于当前结果。历史版本仍可通过精确版本 API 读取，但不会混入当前搜索。

已启用检索的范围内，常规生成、Candidate 和 Dream 审批、人工写入、恢复、外部输入、重新绑定、
删除和治理变更必须在修改 head 或查询资格的同一事务中更新或移除投影。写入失败则一并回滚，
包括外部回执。重放不推进状态。恢复 v1 时移除投影，恢复 v2 时保留历史时间并重新检查绑定。
派生数据不能阻止合法清理。

`pc_profile_query_state` 保存投影格式、索引清单摘要、重建代次、状态（`building`、`ready` 或 `failed`）
及重启检查点。首次构建或重建在显式维护窗口内进行。暂停受影响的写入器及查询，将该代次标记为 building，
安装/校验索引，并以有界 Scope ID 批次遍历当前符合条件的 head。
从已保存快照确定性地重建查询行，验证完整覆盖及身份一致性，标记 ready 后再恢复服务。
独占且持久化的迁移/维护隔离机制必须覆盖全部服务进程和写入器。单进程内存标记不够。
中断后，查询保持不可用，直至幂等重建恢复或完成。查询请求不触发重建。

就绪记录配合同事务发布，防止部分回填被误认为完整企业结果。
启动时校验清单/格式及已完成的覆盖。发现损坏或行身份不匹配时，拒绝提供查询并要求修复。
不通过请求期间扫描完整集合来证明覆盖。索引升级、恢复及清单变更都重复此就绪流程，并使旧游标失效。
整库原生恢复要么恢复相匹配的完整投影及状态，要么将其标记为不可用并等待重建。
可移植导入保留权威身份并重建派生的当前视图，不信任导入的索引行。
重建索引不调用模型，不创建 Profile 版本，也不推进 Source 游标。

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

实验索引以 `account_id` 开头。它未验证真实 Scope 分区、主键批取及共享 Schema 下的候选隔离。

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
7. 不支持的字段/组合，以及不可用的原生 Search Index 必须明确失败，不进行 BLOB 扫描、模型调用，
    也不返回成功的空列表。拒绝隐式类型转换、数值溢出及字符串截断。验证大小写、尾随空格及 Unicode 字节差异。
    为兼容的新 Schema 复用已安装的索引计划，无需 DDL 或全局维护。
    无关 Schema 类型不能因有损生成列转换而写入失败或被误匹配。
8. 在每个支持的真实后端上，已安装生成列索引及有代表性的选择性查询采用声明的执行计划。
    使用普通及低选择性筛选测量候选读取量、写入量、投影/索引大小和延迟。
    将授权及到期作为剩余条件测试，不仅在小型测试数据上验证 DDL 创建。
9. Scope 展开及候选预算在边界处明确失败。页面上限不能掩盖无界排序/计数或未计量的剩余条件筛选。
    并发 head 变化不应被误报为损坏。重建中断或覆盖验证失败时，查询保持不可用，
    不能部分完成就开放。所有写入器进程遵守维护隔离机制。
10. 从精确当前 head 重启/恢复/重建，不调用模型、不新增 Profile 版本、不改变 Source 游标。
    投影/索引代次变化使旧游标失效。覆盖/完整性验证能发现缺失或不匹配的当前行，
    不能将其表示为成功且完整的结果。
11. 更改游标的筛选条件、Schema、角色、选择范围或 Principal。在页面之间改变层级或撤销权限。
    按契约失败或重新授权。普通 Profile 更新不使全部游标失效。说明实时分页的位置变化，
    并在每页重新评估到期状态。不暗示快照导出保证。
12. 另一企业有 5,000 个排在前面的候选时，单主体查询只计一个候选。验证大范围首列分区、
    无合适分区时拒绝、层级移动、两种计划的分页及边界预读。
13. 对已有 Schema 激活、撤销和重新启用计划，Profile 版本和模型调用次数不变。
    不兼容存量阻止就绪，后续超限取值使对应计划不可用。中断恢复不得绕过覆盖检查。
14. 段落过时且一个分析标签依赖过期事实时，独立沿用的有效标签和有效外部字段仍能分别命中。
    同轮新评估且准入了该事实的标签即使没有引用它也不能命中。

# 缺点

事务投影会增加存储和写入成本。大范围计划需要维护分区成员资格，重建期间相关查询不可用。
实时分页不能提供一致快照，低选择性查询可能耗尽候选预算。

# 设计依据与替代方案

按标签维护派生索引行也能保留一份权威 Profile，且可减少为新字段安装生成列的需求。
代价是每次发布可能更新多行，多条件检索还须按同一主体和版本求交、去重并控制中间候选数量。
首版选择每个主体一行，优先验证有界主键计划和少量明确的联合索引。
普通制品 Tag 缺少类型和逐项有效性。全量解码 Profile BLOB 无法限制集合工作量。

# 既有设计

[Profile 制品](1485_profile_artifact.md) 定义按 Scope 管理的画像。
[制品 Tag](1467_artifact_tags.md) 负责发现。两者保留各自的生命周期。

# 未决问题

发布前需根据真实负载确认预算、分区维护成本和后端计划支持范围。未通过验收的计划不得启用。

# 未来可能性

在线重建、快照导出、更多谓词和原生 Search Index 可另行评估。
