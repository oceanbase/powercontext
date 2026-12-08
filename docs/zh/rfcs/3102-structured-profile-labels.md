---
title: "RFC 3102：Profile 中的结构化标签"
description: "在同一份版本化 Profile 中结合分析与外部属性，支持字段级证据，以及按当前标签取值检索获授权主体的索引查询。"
---

- Proposal Name: `structured_profile_labels`
- Start Date: 2026-12-07
- RFC PR: [oceanbase/powercontext#3102](https://github.com/oceanbase/powercontext/pull/3102)
- Tracking Issue: [oceanbase/powercontext#3101](https://github.com/oceanbase/powercontext/issues/3101)

# 摘要

扩展现有 `family=profile, artifact_id=profile` 制品，引入版本化的 `powercontext.profile.v2` 正文，
同时包含 Markdown 和结构化标签。每个标签具有稳定键、有类型的取值、评估状态及独立的证据引用。
一次生成同时产出两种表示；需要审核时，通过同一个 Candidate 一并审批；通过同一个不可变的 Profile 版本一并保存。
读取标签时展示该标签对应的证据，而不是 Profile 使用的全部 Source。

新增一个小型 `profile-schema` 制品族，用于管理可复用的标签定义，并在 Profile 策略中增加显式绑定，固定到具体版本。
复用现有 Source 采集、加工游标、制品存储、Dream `revise_profile`、条件写入及审核基础设施。
现有用于发现和检索的 Tag 保持不变。

本 RFC 描述拟议行为，不代表已发布功能。核对的实现基线为
`c5c4707169de1e911f73c02439352013e5195242`。首次交付包含单个主体的完整闭环：Schema 配置、联合生成、
确定性的外部字段更新、标签证据查看、审核修订、历史、恢复，以及按当前标签取值检索获授权主体的索引查询。
批量历史重新生成仍是独立扩展；从已保存快照重建查询投影不需要模型。

Schema 声明每个字段由分析写入，还是由外部系统直接提供。获授权的外部更新会原子地采集输入并发布完整 Profile 版本，
无需模型调用。该字段始终可以与模型推断区分，后续生成不得覆盖它。
这复用同一份 Profile 历史，不引入另一种标签制品或审批队列。

新增派生的当前 Profile 查询投影及类型化搜索 API。不可变 Profile 仍是权威记录。
每个主体只有一条当前查询记录，而不是每个标签一条权威记录或一个制品。
搜索返回命中的精确 Profile 版本及主体身份，应用可以将该身份解析为业务号码。
已安装索引、授权、新鲜度和有效期共同限定可支持的查询。

# 动机

“客户购买意向高，偏好配备汽油发动机的越野车”这样的可读段落对人有帮助，但不足以供应用直接使用。
应用需要读取 `purchase_intent=high`，区分证据不足与意向低，并解释为何赋值为
`energy_preference=gasoline`。

Profile 已具备不可变版本、整个制品的来源关系、审核、历史比较和恢复能力。
缺少的契约是结构化取值，以及每个取值与其证据之间的对应关系。
将 `energy_preference:gasoline` 编码为普通制品 Tag，并不能提供类型、定义版本、
属性级证据或内容版本语义。

预期结果是一份一致的 Profile，同时具有可读表示和机器可读属性。
不应创建另一份独立更新的画像，不应将通话转写复制到每个标签中，也不应仅为从新生成的段落中提取标签
而要求第二次模型调用。

应用通常已经持有登记姓名、性别、开户地或职业等属性。从转写文本重新推断这些取值既浪费模型计算，
也可能改变已有信息。这些取值需要确定性的赋值路径、精确指向外部记录的证据，以及显式的更正或撤回路径。
配置允许时，它们可以为分析提供信息，但“外部提供”不等于经过核实的事实，也不意味着置信度为 1.0。

应用还需要查找购买意向高、偏好汽油车且预算至少 200,000 的客户等主体。
读取已知主体的 JSON，并不提供跨主体的索引搜索能力。设计必须显式定义这种查询，
避免将一个标签的键与另一个标签的值错误匹配，并排除过时分析。
仅在 OceanBase 中建立索引，不会自动为 PowerContext 增加这些服务契约。

# 使用指南

## 1. 配置需要提取的内容

管理员在配置 Scope 中创建 Schema。例如：

| 稳定键 | 展示名称 | 类型及取值 | 含义 |
| --- | --- | --- | --- |
| `purchase_intent` | 购买意向 | enum：`high`、`medium`、`low` | 根据配置的业务规则，评估明确的购买计划、条件和时间安排 |
| `vehicle_preference` | 车型偏好 | enum：`off_road`、`sedan`、`other` | 记录明确表达的偏好，不把对话中仅仅提到的车型视为偏好 |
| `energy_preference` | 能源偏好 | enum：`gasoline`、`hybrid`、`electric` | 区分主体明确表达的偏好与销售人员的推荐 |

这些是由应用管理的定义示例，并非内置的行业分类。
“高意向”是依据规则做出的推断，不是测量得到的购买概率。“如果这个价格可以，近期就能订”这样的条件性表述，
必须在解释中保留其条件，不能表示一定会成交。

每个主体 Scope 显式绑定一个确定的 Schema 版本，并标识要分析的主体。
员工 Scope 和客户 Scope 可以绑定不同 Schema。主叫或被叫方向不能确定员工或客户身份；
应用需在证据中提供主体与说话人的映射。

多个主体 Scope 可以引用同一个 Schema，无需复制定义。发布新 Schema 版本不会静默更新这些绑定。
应用需显式修改目标绑定，并在必要时请求修订。这里的父子 Scope 关系既不授予配置继承，
也不授予证据访问权限。

## 2. 直接提供已知属性

例如，管理员将 `gender` 和 `occupation` 声明为外部写入字段，并映射到特定客户记录绑定。
应用通过拟议的外部输入 API 提交有序外部事件。服务校验已声明字段，记录事件，并将提供的取值与分析标签
保存到同一份 Profile 中。模型不解释或改写这些取值。

Profile 可以立即显示“性别：男——外部提供”。点击后展示获授权的来源系统、记录、字段、事件版本和记录时间，
不展示编造的通话片段或模型置信度。如果外部取值有误，应用提交新的更正事件；撤回也必须显式执行。
仅在普通 Source 中增加一个标志，并不能获得这种写入权限。

外部更新不静默重新生成段落。现有分析被标记为等待刷新；当前外部字段仍可使用。
之后，如果有符合条件的新 Source，应用可以请求常规生成；也可以在没有新通话时，针对已保存的 Profile 请求 Dream 修订。
这些分析会消耗模型 Token。如果此前不存在 Profile，外部事件会创建一份包含所提供字段的 Profile，
并给出确定性的“尚未生成分析”提示，无需先调用模型。

```mermaid
flowchart LR
    X["Authorized external record event"] --> V["Validate binding, fields, ordering and revision"]
    V --> T["One transaction: captured event + complete Profile revision"]
    T --> E["Current external labels and exact origin"]
    T --> S["Existing analysis awaits refresh; no model call"]
    E --> C["Allowed external facts as read-only context"]
    C --> G["Later generation or Dream repair"]
    G --> P["Updated analysis + unchanged external labels"]
```

## 3. 联合生成段落和标签

应用使用现有 Source API 采集已获授权的通话转写。现有 Profile 调度或 flush 路径处理一个有界窗口。
生成器接收固定版本的 Schema、上一版 Profile 中允许提供给分析的视图、符合条件的新证据，
以及显式允许的外部事实。服务端保留完整快照用于合并与校验。

```mermaid
flowchart LR
    S["Pinned Schema and subject"] --> G["Joint Profile generation"]
    P["Previous analysis: allowed text, labels, evidence"] --> G
    N["New authorized Source window"] --> G
    G --> V["Type, evidence and snapshot validation"]
    V --> C["One Candidate when review is required"]
    V --> A["Automatic publication when policy permits"]
    C --> A
    A --> R["One Profile revision: Markdown + labels + lineage"]
    R --> E["Click a label to inspect its evidence"]
```

正常成功的一次生成尝试，通过一个模型请求产出段落及全部由分析负责的标签。
服务端将结果与已接受的外部字段合并，模型不能改写这些外部字段。
校验和发布在服务端完成。失败尝试、重试以及后续 Dream 修订属于另外的工作。

## 4. 查看标签

Profile 页面展示段落和标签值。点击“能源偏好：汽油”时，仅打开与该字段关联的证据。
例如，打开通话 `call/T005` 中客户在第 12–13 行的表述。
此例中，该表述明确表达了对汽油车的偏好。仅排除纯电动车，不能据此认定客户偏好汽油车而非混动车。

权威定位信息是结构化 Source locator。`02:08` 之类的时间戳是可选展示信息，来自将这些行映射到音频偏移量的上游 ASR 元数据。
它不是模型任意提供的字符串。首次交付保证文本片段查看，不增加音频播放或通用时间范围定位器。

如果 Source 无权访问、已被移除，或与记录的摘要不再一致，页面报告证据不可用或已变化。
系统绝不静默替换为更新的文档，也不编造引文。

## 5. 更新与修订

当新通话讨论价格而未涉及能源偏好时，原来的能源偏好及其原始证据可以保持不变。
遗漏字段不表示删除旧结论，尚未评估的字段也不表示“低”。

如果抽取规则有误且没有新通话到来，应用可以针对确定的当前 Profile，选择历史证据调用现有 Dream
`revise_profile`。Dream 生成完整替换 Candidate；审核通过后发布新的 Profile 版本，不回退 Source 游标。

历史比较涵盖段落、变化的标签值、证据、状态和 Schema 身份。恢复旧版本时，
只有其外部输入状态仍与当前状态一致，才追加包含完整历史业务快照的新版本。
绝不将旧段落与当前标签拼接，也不回退外部事件水位。恢复过时的外部取值需要新的已授权外部事件。

## 6. 按当前标签取值查找主体

部署安装匹配的索引定义，且 Schema 声明其 `query_indexes` 绑定后，
应用可以使用拟议的 `POST /v1/profile/search`。
例如，管理员在显式选择的企业子树中，使用固定版本的客户 Schema 执行查询。
该 Schema 还定义了整数类型的 `budget_yuan` 字段。
没有子树枚举权限的普通应用，改用已获授权的主体 Scope ID 显式列表。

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

示例响应中，每个主体 Scope 对应一项：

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
    T --> J["One JSON query row per subject; stable label keys"]
    Q["Authorized Scope selection + typed filters"] --> I["Installed indexes + current-state checks"]
    J --> I
    I --> R["Subject key + exact Profile revision + matched labels"]
    R --> B["Application resolves the business number"]
    R --> E["Read that revision and inspect label evidence"]
```

此查询、数据库投影及投影重建都不调用模型。额外成本是数据库存储、索引维护和读取。
并非每个动态字段都自动拥有物理索引；不支持的查询形式必须明确失败。
部分可用或不可用的索引，不得被表示为空客户列表。

# 参考设计

## 1. 范围与不变量

首次实现必须提供：

1. 每个 Scope 只有一个 Profile 身份，与现有契约一致。
2. 选择启用的 v2 正文；未配置的 Scope 保留现有纯文本行为。
3. 不可变、可复用的标签 Schema，以及显式的主体 Scope 绑定。
4. 联合生成、完整快照校验和属性级证据查看。
5. 自动发布及需要审核的 Profile 发布，以及通过现有操作进行的 Dream 修订。
6. 完整快照的条件编辑、比较、受保护的恢复及 v1 历史读取。
7. 明确受限的证据和模型输入；普通读取不调用模型。
8. 在同一份 Profile 中提供确定性的外部字段赋值、更正、撤回和来源追溯。
9. 外部信息变化后明确标识分析新鲜度，模型不得覆盖外部负责写入的字段。
10. 对当前结构化 Profile 提供有索引、遵守授权的检索，携带精确版本身份，并限制查询工作量。
11. 在事务中维护当前查询投影，并支持确定性、无需模型的重建。

不得增加每个标签独立的制品身份、每个标签的游标、独立标签审批系统、隐式跨 Scope Source 读取、
自动 Schema 继承，也不得修改 `Dream.revise_tags`。
不将原始转写复制到标签中。本提案不改变原子记忆或主题记忆的生成。

## 2. 作为配置制品的 Profile Schema

新增 `family=profile-schema`，内容判别字段为 `powercontext.profile-schema.v1`。
它使用现有制品创建、精确版本读取、条件替换和历史基础设施。
创建和替换要求在所属 Scope 中具有管理员权限；读取要求对该配置制品拥有显式访问权限。
本次交付不为 Schema 提供模型生成器、Source 游标或 Dream 操作。

Schema 包含名称、描述及有序 `fields`。还接受可选的 `query_indexes`，默认为空列表，
最多引用八个已安装索引，例如 `{"id":"purchase-filter","version":1}`。
这些引用使 Schema 显式选择声明的查询形式及其类型/长度/范围约束。
创建 Schema 和绑定主体时，校验其与已安装定义的兼容性，绝不创建物理索引。
空列表允许结构化 Profile 存储和读取，但不支持新增的索引搜索。
兼容的新 Schema 复用已安装物理索引，无需 DDL、整部署重建，也不会自动改变其他主体的绑定。
每个字段定义：

| 字段 | 契约 |
| --- | --- |
| `key` | 匹配 `[a-z][a-z0-9_]{0,63}` 的稳定 ASCII 标识符；在 Schema 内唯一 |
| `name` | 供人阅读的展示名称；重命名不改变键 |
| `description` | 属性及其主体的含义 |
| `value_type` | `string`、`integer`、`number`、`boolean` 或 `enum`；不支持任意嵌套 Schema 或可执行代码 |
| `enum_values` | 仅适用于枚举：唯一的稳定字符串键及展示名称 |
| `write_mode` | 默认为 `analysis`，也可为 `external`；每个字段只有一类写入方 |
| `extraction_rule` | 适用于分析字段：声明式业务指引，包括条件和矛盾证据的处理方式 |
| `allow_inference` | 默认为 false；启用后允许执行此处声明的业务推断，不允许无依据的敏感属性推断 |
| `source_types` | 初期仅支持 `["content"]`；证据必须是稳定的已采集内容，包括外部事件回执 |
| `external_binding` | 外部字段必填：在主体 Scope 策略中解析的稳定绑定键 |
| `source_field` | 外部字段必填：指向已采集事件的 JSON Pointer，例如 `/record/gender` |
| `use_as_context` | 适用于外部字段，默认为 false；显式允许在模型分析中使用此取值 |
| `valid_for_seconds` | 可选正数有效期，从最新支持证据的记录时间开始计算 |

首次交付不包含多值标签、任意 JSON Schema 执行、表达式求值或新字段自动发现。
新增字段提案必须形成新的 Schema 版本。

外部字段没有模型抽取规则，也不能启用推断。其取值由已获授权的外部输入命令在通过相同类型/枚举校验后赋予。
首次交付支持直接位于 `/record/` 下的叶节点路径，不支持计算映射、数组遍历或转换。
每个外部字段恰好映射到一个绑定和一条路径。同一绑定内，不允许一条路径含混地填充多个字段。

一旦采纳外部状态，普通 Schema 或策略更新不得移除或改变其字段所有权、取值类型、枚举键、来源映射、
主体或绑定的系统/记录身份，也不得停用结构化模式。展示名称变更和兼容性新增仍然允许。
显式撤回保留来源和顺序水位，不能因此解锁静默的所有权迁移。
改变所有权或停用此类绑定，需要另行设计迁移，不能在常规更新中清空状态。

类型严格校验：布尔值不是整数；数值必须有限；枚举值必须匹配声明的键。
未知、存在冲突或已撤回的评估结果使用 null 值，不编造枚举成员。
已形成结论的字符串取值不能为空字符串。展示名称不用作查询键。

限制契约新增可配置项 `POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_LABELS`（默认 32）和
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_LABEL_EVIDENCE`（默认每份 Profile 最多 128 个不同的证据引用）。
在主体 Scope 内，使用规范化的 `(source_type, source_id, source_digest, locator, external_field_path)` 元组
判定是否为不同证据；普通文本证据的 `external_field_path` 为 null。
多个标签复用同一片段或外部字段只计一次，不同片段或外部字段分别计数。
证据关系及沿用来源起点不产生新的证据身份。
根据各操作的适用范围，两者用于生成、人工写入、审核和 Schema 绑定；它们独立于普通制品 Tag 限制。
现有 256 KiB Profile 内容预算适用于整个序列化的 v2 正文。
超限写入必须明确失败；调低限制后，读取器仍应能读取有效的历史记录。
实现发布前，必须用有代表性的负载验证默认限制。

## 3. 显式策略绑定与配置来源

为 ProfilePolicy 增加可空的 `structured` 配置。更新现有策略时若省略此字段，表示保留当前配置，
而不是清除配置。保留现有 `expected_version` 并发语义。

拟议的策略更新：

```json
{
  "generation_enabled": true,
  "activation_mode": "review_required",
  "expected_version": 3,
  "structured": {
    "schema_address": {
      "scope_id": "scp_config",
      "artifact": {
        "family": "profile-schema",
        "artifact_id": "schema_sales",
        "revision": 2
      }
    },
    "subject": {
      "key": "customer-001",
      "role": "customer"
    },
    "external_bindings": {
      "crm_customer": {"source_system": "crm", "record_id": "C123"}
    }
  }
}
```

绑定使用精确的 `ArtifactAddress`，不是 Scope 内的 `ArtifactRef`。主体键是业务上下文，
不是经过认证的 Principal，也不是权限授予。初始结构化加工要求每个 Scope 显式标识一个主体；
现有多人的文本画像仍可在纯文本模式中使用。

`external_bindings` 将 Schema 绑定键解析为该主体的特定外部系统及记录。
未配置外部字段时，它为空。它既不是跨 Scope 授权，也不是自动的主叫/被叫映射。
绑定键是唯一、稳定的标识符，数量受字段限制约束。首次交付要求主体 Scope 管理员权限才能配置绑定和提交外部更新；
调用方不能通过在负载中填写 `source_system` 或 `origin` 获得此权限。
配置的系统名称标识声称的上游来源，不代表对该系统进行独立核验。
委托连接器凭据及字段级 ACL 不在本 RFC 范围内。

绑定要求在主体 Scope 中具有 Profile 策略管理权限，并对所选 Schema 具有读取权限。
生成和审批需要以实际执行身份重新检查 Schema 访问权限，包括配置的后台执行主体。
共享 Schema 不共享 Source 或 Profile 数据。Profile 读取者不必获得整个企业配置目录；
保存的标签名称和取值快照属于已获授权的 Profile 内容。

服务端在绑定时解析 Schema 版本和内容摘要。每次生成及每个 Candidate 固定绑定、主体、Schema 地址与摘要，
以及选定的 Prompt 版本与摘要。任何相关绑定或 Prompt 选择的变化，都会使基于旧配置准备的发布失效。
对另一个 Schema 版本的无关更新，不会使已固定的版本失效。

对于待审核的 Source 窗口 Candidate，相关策略绑定发生变化时，原子地记录一次拒绝，使用服务端保留原因
`profile_configuration_changed`，清除待处理指针，并保持游标不变。
Prompt 选择发生变化时，在下一次 flush 或审核决策检测到变化后，通过相同的受保护失效路径处理。
即使尚无 Profile head，也没有新 Source 到来，下一次 flush 仍可使用新配置重试原窗口。
Candidate 历史保留。策略、待处理指针和游标的并发保护必须阻止仍在执行的旧 worker 发布结果。
这属于配置失效，不是普通用户拒绝路径；用户拒绝时提交该保留原因，不能改变游标语义。

Profile 将精确的 Schema 地址和摘要记录为配置来源，与推断使用的 `lineage.sources` 和
`lineage.artifacts` 分开。这两个集合仍局限于当前 Scope；不得将其他 Scope 的 ArtifactRef 填入其中。
配置必须保留可读性，以便获授权的历史查看。
被有效绑定或保留中的结构化 Profile/Candidate 引用的 Schema 版本，应受到保护而不被物理清除；
未来的任何删除实现都必须考虑这些引用。

显式的 `structured: null` 会停用后续结构化生成，但不改写 v2 head。
只要 v2 head 仍存在，自动纯文本生成就必须以配置冲突阻止，直至管理员重新绑定 Schema，
或显式恢复一个纯文本版本。一旦已采纳外部状态，则按前后文约定拒绝停用绑定或恢复纯文本内容。
旧客户端不得抹除标签或重置外部顺序状态。

## 4. Profile v2 正文与标签语义

保留 Markdown `content` 和现有 `generation` 元数据。`media_type=text/markdown` 描述的是可读的
content 字段，不是整个制品信封的编码。新增配置身份、主体、标签，
以及由服务端管理的外部输入状态和分析新鲜度状态。

下面是业务正文片段示例；发布过程填入现有生成元数据和实际摘要值：

```json
{
  "schema": "powercontext.profile.v2",
  "media_type": "text/markdown",
  "content": "The customer prefers gasoline engines for the stated charging constraints.",
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {
        "family": "profile-schema",
        "artifact_id": "schema_sales",
        "revision": 2
      }
    },
    "digest": "sha256:<server-resolved-schema-digest>"
  },
  "subject": {"key": "customer-001", "role": "customer"},
  "labels": [
    {
      "key": "energy_preference",
      "name": "Energy preference",
      "value_type": "enum",
      "value": "gasoline",
      "value_name": "Gasoline",
      "state": "asserted",
      "basis": "explicit",
      "origin": {"kind": "model"},
      "explanation": "The customer explicitly prefers gasoline engines and cites inconvenient charging as the reason.",
      "as_of": "2026-12-07T08:00:00Z",
      "valid_until": null,
      "evidence": [
        {
          "relation": "supports",
          "source_ref": {
            "source_type": "content",
            "source_id": "call/T005",
            "locator": {"kind": "line_range", "start_line": 12, "end_line": 13}
          },
          "source_digest": "sha256:<captured-source-content-digest>",
          "recorded_at": "2026-12-07T08:00:00Z"
        }
      ]
    }
  ],
  "external_inputs": {},
  "analysis_state": {
    "status": "current",
    "external_context_digest": "sha256:<empty-external-state-digest>",
    "external_context_valid_until": null
  }
}
```

完整标签集合按 Schema 顺序排列，每个绑定 Schema 键恰有一个条目。
服务端从固定版本的 Schema 提供 `name`、`value_type` 和枚举展示名称 `value_name`；
非枚举或 null 取值的 `value_name` 为 null。这些快照使获授权的 Profile 读取者无需访问 Schema 目录即可呈现结果。
模型选择已声明的分析键和值，不得任意生成新键、展示名称或外部取值。

- `asserted`：具有类型的非 null 值、基于证据的简短解释，以及至少一个支持引用。
- `unknown`：值为 null，不声称得到否定结果；可用上下文证据说明为何缺乏支持。
- `conflicted`：值为 null，附有描述不兼容观察结果的证据；不得仅为填充字段而选择一个值。
- `withdrawn`：外部取值被显式撤回；值为 null，保留撤回回执作为上下文。
- `basis`：已明确陈述的事实或外部提供的取值为 `explicit`，Schema 允许的业务推断为 `inferred`，
  未知、冲突或撤回状态为 null。
- `origin.kind`：`model`、`manual` 或 `external_input`；仅从未评估或提供过的字段为 null。
  服务端按真实写入路径赋值。它不同于 Source 格式 `source_type=content`。
- `relation`：`supports`、`contradicts` 或 `context`。推断可以存在反证；解释需说明相关条件，
  以及为何配置规则仍支持选定取值。

初期的 `recorded_at` 依据服务端校验的 Source 采集时间。这是 PowerContext 中的观察时间，
并非声称通话实际发生于该时间。原始通话时间可以从 Source 元数据中单独展示。
未来的事件时间窗口需要明确的可信事件时间契约。

`as_of` 是实际用于评估该标签的证据中，最新的记录时间。仅延续旧值时保持该时间不变。
若设置了有效期，`valid_until` 从最新支持证据的记录时间计算，而不是从最新生成时间计算。
由外部事实支持的分析标签，还要取这些支持事实中最早的有限到期时间；自身配置的 TTL 不能延长外部依赖的有效期。
重新读取旧证据不会续期。过期是读取时计算的状态；不修改已存储的历史快照，也不需要定期调用模型。
未知、冲突或已撤回标签不得编造基于支持证据的到期时间；没有证据的未知标签，其 `as_of` 为 null。
对于 API 使用者和界面呈现，若存储状态为 `asserted` 且 `valid_until <= evaluation_time`，
有效状态为 `expired`；否则与存储状态相同。规范制品读取仍返回不可变快照。
客户端在读取/使用时计算此规则，不得将已过期取值纳入当前有效值筛选。
分析字段还适用下文的分析新鲜度排除规则。历史查看仍可展示保存的取值及其到期时间。
SDK/界面辅助逻辑共享这些规则。

v1 Profile 表示“未结构化”，而不是一组已经完整评估的空标签。v2 输出遗漏字段属于校验错误。
变更绑定的 Schema 后，必须显式重新评估新增或变化的字段；已移除字段保留在历史中。
已采纳的外部字段适用前述更严格的绑定保护。不将不兼容的旧值强制转换为新类型。
切换 Schema 时，不能把旧结论当作已按不同规则重新验证的结论复用。

### 外部标签来源与分析新鲜度

对于外部提供的标签，相同标签结构还需携带由服务端管理的来源信息。
下面是 Schema 所声明外部字段的片段示例：

```json
{
  "key": "gender",
  "name": "Gender",
  "value_type": "enum",
  "value": "male",
  "value_name": "Male",
  "state": "asserted",
  "basis": "explicit",
  "explanation": "Supplied by the configured customer-record system.",
  "as_of": "2026-12-07T08:00:00Z",
  "valid_until": null,
  "origin": {
    "kind": "external_input",
    "binding_key": "crm_customer",
    "source_system": "crm",
    "record_id": "C123",
    "event_id": "crm-C123-42",
    "sequence": 42,
    "record_version": "v8",
    "field_path": "/record/gender",
    "adopted_in": {"family": "profile", "artifact_id": "profile", "revision": 8}
  },
  "evidence": [
    {
      "relation": "supports",
      "source_ref": {"source_type": "content", "source_id": "<server-derived-external-event-id>"},
      "external_origin": {
        "binding_key": "crm_customer",
        "label_key": "gender",
        "field_path": "/record/gender",
        "adopted_in": {"family": "profile", "artifact_id": "profile", "revision": 8}
      },
      "source_digest": "sha256:<captured-event-content-digest>",
      "recorded_at": "2026-12-07T08:00:00Z"
    }
  ]
}
```

`field_path` 指向不可变采集事件的 JSON 表示。它与 SourceLocator 分开，
不新增 JSON-pointer 定位器变体，也不编造 ASR 行号或音频时间戳。
对于撤回操作，它指向事件 `withdraw` 数组中的对应项。来源详情读取保留事件 JSON 表示，使获授权客户端能够解析该指针。
界面展示“外部提供”、记录的取值、声称的上游版本/时间，以及服务端记录时间。
不得将其描述为模型评估，也不得添加置信度 1.0。外部元数据是来源信息，不是真实性证明。

外部字段证据还携带由服务端管理的 `external_origin`，其中包含 `binding_key`、`label_key`、
`field_path` 和 `adopted_in`。相同证据结构允许模型生成的分析标签引用外部事实，
无需改变其自身的 `origin.kind=model`。服务端从精确的采纳快照及回执中解析上游系统/事件详情。
直接赋值标签的标签来源与证据来源必须一致。外部字段路径参与证据身份判定；
一个回执包含多个字段，并不意味着这些字段位置可以互换。普通转写证据没有 `external_origin`。

`external_inputs` 保留每个配置绑定最后接受的 `sequence`、`event_id`、请求摘要、
采集 Source 引用及精确的采纳 Profile 引用。这是当前 Profile 中有界、由服务端管理的顺序与重放状态，
不是另一张可变标签表。即便其他字段改变，未修改字段仍保留自身原始事件及 `adopted_in`。
所有 Profile 写入器都必须保留这些状态。

`analysis_state.status` 为 `not_generated`、`current` 或 `needs_refresh`。
`analysis_state.external_context_digest` 标识上一次完整分析使用的外部快照；
尚未执行分析时为 null。服务端依据全部外部取值、状态、来源及当前输入水位计算该摘要，不信任模型声明。
每个新接受的外部事件都保守地使现有分析失效，包括仅改变来源信息的更新；精确事件重放不使分析失效。
新的 Profile 将全部分析字段初始化为 `unknown`，来源为 null、无证据，并使用前述确定性提示。
已有分析的 Profile 将旧 Markdown 和分析标签作为历史结果保留，并设置 `needs_refresh`；
尚无分析的 Profile 保持 `not_generated`。通过外部输入升级的 v1 head 仅将其段落保留为历史分析，
并将分析标签初始化为未知，不编造标签证据。导入不会生成替代分析，也不声称旧文本与新事实一致。

Dashboard 展示当前外部字段及分析待更新提示，并明确将旧分析标为历史内容。
`analysis_state.external_context_valid_until` 是上一次完整分析所准入外部事实中最早的有限到期时间，
没有会过期的事实时为 null。由于首次交付没有可靠的逐句依赖映射，这会保守地限制整段叙述的有效期。
使用时，若外部上下文已过期，即便存储的分析状态为 `current`，其有效状态也为 `needs_refresh`，
无需修改版本或调度模型调用。

共享的有效状态计算规则如下：当 Profile 的有效状态为 `needs_refresh` 或 `not_generated` 时，分析字段返回相应状态；
否则使用该字段的存储状态及过期规则。外部字段始终保持自身的存储状态和过期状态，不受分析新鲜度影响。
规范制品读取暴露 `analysis_state`，不改写不可变标签；SDK/界面的当前有效值辅助逻辑使用此计算规则。
当前有效值使用者在分析有效状态不是 `current` 时排除分析标签。
已准备的上下文省略过时段落及过时分析标签，输出确定性的刷新提示；
不得把相互矛盾的旧文本当作当前内容传给下游模型。显式历史读取仍返回不可变快照。
只有针对当前外部快照通过校验的完整分析，才可标记分析为当前有效：常规生成、Dream 修订，
或确认当前外部摘要的已授权完整人工分析替换。跳过仅含内部 Source 的窗口不能清除该标志。
导入本身不得仅为消除待刷新状态而调度模型调用；已经满足条件的独立工作仍可运行。

## 5. 证据身份、来源关系与披露

每个新选择的分析引用，都必须解析到生成证据目录中提供的、符合条件的已采集 Content Source，
或已验证且已采纳的外部事实。
引用包含现有结构化 `SourceRef` 及已存储的 Source 内容摘要。
行范围定位器指向采集时的精确 `content` 字符串。应在摄入时一次性规范化换行符，或定义适配器的精确文本呈现；
不能在生成与展示时使用不同的行编号。

模型接收服务端分配的证据 ID，以及带行号的文本或有界摘录，返回 ID 和选定行范围。
服务端在构建持久化引用之前，校验证据 ID、范围、Source 摘要、配置的主体身份及任何提交的引文。
现有任意 Source 元数据和说话人标签并不构成可信的参与者身份协议。
应用在采集内容中提供说话人上下文；本次交付不承诺确定性地验证每一行由哪个人说出。
JSON 校验不能证明语义真实性；推断质量和说话人归属仍由评估与审核负责。
可信的参与者到文本行映射协议属于独立扩展。

不要编造 Source 版本字段：当前 SourceRef 没有此字段。修正转写文本时，应使用新的 Source 身份，
或另一个有显式版本语义的采集契约，不覆盖已经被引用的文本。

概念界面中的短 `quote` 字符串，来自已授权的 Source 读取，不作为第二份权威转写存入每个标签。
首版制品正文保存引用和解释，不重复保存引文。即便 Profile 访问已获授权，展开证据时也必须检查 Source 权限。
证据不可用时，不返回缓存引文。Profile 结论属于已由 Profile 权限覆盖的派生内容；
撤销 Source 访问权限不会自动撤回这些结论。

对于沿用的标签，服务端从上一份精确 Profile 中携带已校验的引用、摘要及时间。
可以附加服务端管理的 `inherited_from`，它是同一 Scope 内的精确 Profile 引用，标识直接引用最初形成的版本。
延续旧值时保持这个起点稳定，不在每次生成时创建新的递归指针。模型不能创建或修改起点指针。

如果当前输入中没有沿用引用的原始文本，该引用只能支持在字段规则不变时，原样延续未变化的评估。
对于外部依赖，延续时还需将每个 `external_origin` 与当前已接受、获允许、未撤回且未过期的外部字段进行校验。
旧回执仍可读取，并不足以继续沿用过时的外部依赖或清除 `needs_refresh`。
依赖变化时，必须使用当前事实投影和所需原始通话文本重新评估；
支持不足时应明确评估为未知或报告证据缺口，不能原样保留已形成结论的取值。
改变取值、评估状态或抽取规则时，必须将用于重新评估的历史文本纳入当前证据目录，并计入直接输入预算。
旧摘要或单独的引用不是新的证明。如果常规窗口无法提供重新评估所需的证据，
应保持已发布 Profile 和游标不变，并报告证据缺口。
已有 Profile 时，可以通过 Dream 使用有界历史证据修订；不得声称完成实际上没有发生的重新评估。

整个 Profile 的直接来源关系与当前机制一致，包含本加工窗口选中的 Source 和精确的上一版 Profile。
每个标签沿用的引用，依据上一份保存的快照校验，并保留原始 Source 位置；无需展开到新的直接 Source 列表。
不得通过标记为“沿用”混入新的来源引用。首次引用时，制品来源关系中没有自引用。
后续版本可通过上一版 Profile 追溯起点，但不把 Profile 本身视为一次独立观察。

这保留了现有 Source/Artifact 直接证据引用总数为 32 的预算。
单独配置的标签证据限制约束保留的叶节点引用数量。每个请求仅解析一次不同的沿用引用，
批量执行授权与读取检查，并在请求内复用起点读取结果；绝不扫描完整版本历史。
必需的沿用引用若无效或缺失，应阻止新的发布，或要求对受影响标签做显式审核修改，不能静默丢弃。
历史读取可以展示证据不可用，而不改写历史。

如果输入包含既有 AI 分析，应将分析结果及其与原始转写的映射采集到 Content Source 中。
标签必须引用底层转写片段，并将分析标识为次级上下文。
一份转写及其 AI 摘要不能算作两通独立的支持通话。
对任意 AI 分析制品族进行通用遍历，不在初期仅支持 Content 输入的契约范围内。

外部输入提交复用现有人工写入的内部 Content Source，使用由服务端管理的 `internal.role=lineage_only`
以及精确的目标 Profile 版本。在同一事务中，仅存储一份原始事件，并将其绑定到采纳该事件的版本。
新命令复用这种存储模型与事务不变量，不能原样复用通用写入器：当前写入器采集的是 Profile 写入正文，
且会标记加工待执行；此命令采集的是外部事件，并抑制生成调度。
这些 Source 仍被排除在普通 Memory、Profile 和 Topic Source 窗口之外。
不得为了使其可消费而改变通用内部 Source 资格规则，也不得将事件复制为第二份普通 Source。

对于后续 Profile 生成或 Dream，Profile 服务构建有界、只读的 `external_facts` 投影。
对每个投影字段，检查同一 Scope 内的 Source、当前访问权限、存储摘要、精确的原始内部 Source 到 Profile 目标绑定、
采纳 Profile 的真实字段/取值，以及事件字段路径。取值还必须与当前已接受的外部状态一致；
任意内部 Source 或旧的已撤回取值都不能准入。
只有 `use_as_context=true` 且外部取值当前有效的字段才进入模型输入。
过期或撤回的字段可以表示为不可用字段提示，绝不能当作当前事实。
必要来源无法验证时，应阻止依赖它的新分析，而不是静默替换或删去该来源。

当获允许的分析依赖外部属性时，模型可以引用服务端签发的这些投影事实 ID。
服务端在结果标签证据中保留其外部来源及精确事件引用，不将它们变成独立的通话观察。
依赖关系不能为无依据的人口统计属性推断提供理由。这些事实计入证据目录及模型输入预算。
后续版本的来源关系经过上一版 Profile 和最初采纳的 Profile；
不得把已绑定旧版本的内部 Source 添加为新的直接 Source，也不得创建自引用边。
最初采纳版本以该事件作为直接证据；`adopted_in` 是来源元数据，不是自引用来源边。
校验使用精确的起点读取，不扫描完整历史。

## 6. 生成、无变化判断与成本边界

纯文本模式的 `profile.generate` 保持不变。注册独立的 `profile.generate_structured` Prompt 键，
定义版本为 `powercontext.prompt.profile.generate_structured.v1`。其有类型的输入包含：

- 已解析的 Schema 和主体，配置身份在模型控制之外固定；
- 服务端构建的 `previous_analysis_view`，包括允许保留的证据和评估时间；
- 符合条件的新 Source，以及有界的证据 ID 目录；
- 已验证、显式允许的 `external_facts` 及其来源，作为只读上下文。

输出包含 Markdown，以及每个分析字段恰好一项评估。服务端合并未变化的外部字段和顺序状态，
构建完整 Profile 快照。模型响应若尝试给外部字段赋值，则无效。
模型不分配版本号、哈希、生成元数据、来源、外部水位、新鲜度状态、Schema 身份、权限或时间戳。
这些字段由服务端构建。纯文本模式保留现有输出契约。

服务保留完整 Profile 用于校验与合并，但绝不能将其整体序列化到模型请求中。
`previous_analysis_view` 排除外部字段及原始回执；外部取值只能通过已验证的 `external_facts` 选择进入。
如果任一已提供的外部字段被 `use_as_context` 排除，则省略上一版 Markdown，而不是尝试不可靠的逐句脱敏。
同时省略依赖这些被排除外部字段的旧分析条目和证据。Dream、Candidate 生成及结构化 Prompt 示例使用相同输入投影。
上下文选择变化通过配置保护使待处理工作失效。
`use_as_context` 控制的是这条外部事实输入路径；对于其他已授权通话 Source 中独立出现的相同信息，
它不是全局脱敏或授权规则。完整来源仍可通过获授权、非模型的历史与证据读取访问。

保留现有 Scope/Source 窗口归属。发布、显式无变化决策和普通业务拒绝，按现有语义消费常规窗口。
校验失败时，窗口保持未消费。需要审核的提案在做出决策前保持待处理。
配置失效采用前述保留的不消费窗口状态转换，避免使首次生成窗口无法继续处理。
外部输入失效采用下文对应的不消费窗口状态转换。

语义无变化判断比较规范化 Markdown、Schema 身份与摘要、主体，以及标签的规范表示，
包括取值、状态、解释、证据、来源、有业务意义的评估时间、外部输入状态及分析新鲜度。
它排除生成时间戳及沿用来源的机械性记录。
即使 Markdown 不变，仅标签或证据变化也要产生新版本。仅重复生成元数据不产生新版本。

保留的标签必须保留原始引用及有效期。新出现的矛盾证据必须体现在评估中，
不能因为上一版段落简短而被丢弃。
加工仍是增量过程，不是对最近 N 通通话进行穷尽重算，也不是对全量历史做统计计数。
界面不得将有界评估窗口呈现为覆盖完整生命周期。

复用 Prompt 版本管理、编译后提示词身份及示例校验。每个键保留一个有类型的输入输出契约。
管理员可以在启用绑定前准备结构化示例：每个示例在有类型的输入中包含其 Schema，
保存时依据该 Schema 和结构化输出形状进行校验。绑定时额外检查与固定版本 Schema 的兼容性。
结构化模式只选择新键；仅返回 `content` 的旧自定义示例保留在 `profile.generate` 下，不静默迁移。
新键提供可用的内置指令，因此选择启用无需自定义 Prompt。
不引入双模式示例协议或通用 Prompt 模板框架。

模型请求通常一次产出全部分析字段和段落。在提供方支持前缀复用时，将稳定的规则/Schema 前缀放在变化的证据之前；
不承诺缓存命中或价格下降。新增字段与引用会增加输出 Token。
应用现有生成预算，报告实际用量；超预算请求必须明确失败，不能静默省略属性或证据。
证据点击、JSON 读取、比较及恢复均不进行模型推断。
已准备的上下文默认继续呈现 Profile Markdown，不会自动把每个标签及其全部支持证据追加到下游提示词中。
对于 v2，它会补充已保存快照的评估时间范围，并在适用时添加确定性提示，列出已过期的标签键：
该段落属于历史内容，其中这些结论不得视为当前结论。
外部信息变化后，前述更严格的新鲜度规则会完全省略过时分析。
两种呈现都不改写 Markdown，不改变版本，也不调用模型。

外部事件采集、类型化赋值、来源查看和版本创建均使用零次模型调用。
后续生成中提供获允许的外部字段会增加输入 Token；重新计算叙述和推断标签仍需模型计算。
导入不承诺免费更新叙述，也不会把已知属性送入第二次模型抽取。

## 7. Dream、审核、人工修改与恢复

扩展 `Dream.revise_profile`，使其理解完整 v2 业务正文，并生成完整 v2 替换提案。
Profile 证据呈现器提供相同的受限分析视图及获允许的外部事实投影；
当前仅提供 Markdown 的呈现器不足以支持此功能，也不允许直接倾倒整份已存储 Profile。
目标制品是比较基线，不是证明其自身结论正确的证据。
对于结构化分支，将已解析的 Schema 和选定 `profile.generate_structured` Prompt 中的抽取指令
作为生成策略提供，并在 Candidate 上下文中固定其身份。
Dream 固定的信任、证据和审核不变量仍具有更高优先级；对外操作仍是 `revise_profile`。
这样无需增加新操作，即可使显式修订应用预期的抽取策略。

Candidate 保持单一身份和审核历史。服务端管理的上下文固定目标版本、Schema/绑定/主体、
Prompt 身份、当前外部状态摘要及精确的可用证据目录。
发布前，常规生成和 Dream 审批在同一受保护的提交路径中重新检查当前 head、相关配置、证据摘要、
提交时外部事实的有效性及当前权限。
撤权或基线变化不得导致部分提交的 Profile，也不得推进游标。
因配置失效的 Source 窗口 Candidate 遵循前述不消费窗口的状态转换。
使 Dream Candidate 失效从不改变常规 Source 游标。
如果配置未变但目标已过时，仍属于显式冲突，必须生成新提案；不得针对不同版本批准旧提案。

Candidate 编辑可以修改段落、标签评估及已准入目录内的证据选择。
不得加入新 Source，不得改写外部字段或状态，也不得改写已固定的来源/配置上下文。
如需更多证据，应请求新的生成。
审核人除 Markdown 差异外，还需看到标签差异及支持/反驳证据。
审核人修改分析取值或证据时，由服务端赋予 `origin.kind=manual`；
未变化条目保留其已校验的原始来源。

对已有 v2 Profile 的人工写入，必须提交完整业务正文和证据，并携带 `If-Match`。
针对 v2 head 的纯文本请求必须明确失败，不能删除标签，也不能静默保留可能与文本矛盾的标签。
人工替换采用与生成相同的类型/引用检查和配置绑定。
编辑器将段落与标签作为一个可审核单元；机器校验约束结构、类型和引用，
而任意段落与标签之间的语义矛盾，仍可能需要人工审核或模型评估。

通用 Profile 创建/替换、Candidate 编辑及 Dream，均不得创建、修改、删除或重新标注外部取值及其服务端状态。
已配置但从未提供过的外部字段初始化为未知。
对于已有外部取值，通用编辑器可以在可写请求中省略受保护的服务端字段，
或原样回传以做并发校验；服务端补回当前已接受的字段。
人工分析变更获得 `origin.kind=manual`；完整人工替换必须确认当前外部摘要，才能消除 `needs_refresh`。
部分人工修改不能声称过时分析已成为当前分析。
即便调用方本来就能编辑 Profile，外部更正仍必须使用下述专用命令。

恢复操作复制历史格式、段落、标签、Schema 身份、主体和证据；记录新的服务端回滚元数据，并追加一个新版本。
重新校验保留的历史证据与配置访问权限。恢复冲突时绝不静默丢弃无法访问的标签。

在尚未采纳外部状态时，恢复到 v1 快照会明确创建新的 v1 纯文本快照，不借用 v2 标签。
即使策略固定到较新版本，也允许通过显式历史恢复操作恢复到使用旧 Schema 的 v2。
两种操作均不改变生效策略，也不回退 Source 游标。
界面说明后续按照生效策略生成时，可能更新已恢复的结果。不存在隐式的永久人工锁定。

一旦存在外部状态，恢复要求历史快照的外部标签、来源及输入水位与当前快照完全一致。
否则返回冲突且不写入。这也会拒绝抹除外部状态的 v1 恢复。
不得回退已接受的事件序号、重新启用已撤回取值，或把今天的外部标签合并进历史文本却声称是精确恢复。
要恢复较早的外部取值，需使用下一个序号提交新的已授权事件；保留的历史仍可读取。

恢复单个分析标签属于完整快照的人工编辑，需要替换该字段及相应文本，而不是回滚整份历史 Profile。
不引入独立的标签版本计数器。外部状态不变时恢复分析，仍须进行过期和新鲜度检查；
历史上已过时的结果仍保持过时状态。

没有新 Source 时，复用 Dream，以当前目标和选定历史证据进行修订。
它生成需要审核的提案，不推进常规游标。它必须遵守证据/输入限制，
不能在仅选择部分证据时声称完成了全量历史重建。如果尚无 Profile，应使用初始 Profile 生成；
本 RFC 不新增无目标的 `revise_profile` 操作。

## 8. 确定性的外部更新

拟议新增 `POST /v1/scopes/{scope_id}/profile/external-inputs`，作为针对一条已绑定外部记录的批量命令。
这是已授权的直接 Profile 写入，不是生成请求，也不是每个标签独立的生命周期。
它要求调用时具有主体 Scope 管理员权限。即便 Profile 生成使用 `activation_mode=review_required`，
也不创建导入 Candidate；该策略继续管理模型生成的提案。
在另行设计需审核的导入流程之前，要求人工审批外部事件的部署必须在上游完成审批。

以下请求示例假定该绑定已经接受序号 41，Profile 当前为版本 7：

```json
{
  "binding_key": "crm_customer",
  "event_id": "crm-C123-42",
  "sequence": 42,
  "record_version": "v8",
  "source_updated_at": "2026-12-07T08:00:00Z",
  "expected_revision": 7,
  "expected_policy_version": 3,
  "record": {
    "gender": "male",
    "occupation": "engineer"
  },
  "withdraw": []
}
```

`record` 只包含选定且已由 Schema 映射的叶节点字段，不是不受限制的 CRM 数据倾倒。
此示例假定两个字段都存在，且分别具有兼容的枚举/字符串类型。`withdraw` 包含稳定 Schema 键，如 `occupation`。
未出现在这两个集合中的字段保持不变，包括其原始证据和时间。null 值不是删除指令。
同时给同一键赋值和撤回、提供未知或未映射键，或提交既无赋值也无撤回的事件，均校验失败。
一个事件中的多个字段一起提交。
`record_version` 和 `source_updated_at` 是可选的上游声明，保留用于展示；服务端分配自身的记录时间。
上游时间、不透明的版本字符串或随机事件 ID，都不能确定顺序。

策略解析不可变的绑定身份：Scope、主体、绑定键、来源系统和记录 ID。
请求不能覆盖这些值。事件一经接受，即使全部字段都已撤回，该绑定键和身份也不得复用于另一个事件流。
首个事件为 `sequence=1`；后续事件必须恰好使用最后接受序号加一。序号跳跃或过旧均视为冲突。
这是有意要求集成适配器顺序处理同一记录的补丁事件；在缺少补丁 41 时先接受序号 42，
会丢失仅由 41 修改的字段。上游版本不透明或不连续时，适配器为每个绑定提供持久化序号。
服务端不另造乱序重排队列，也不根据时间戳推断事件顺序。

命令执行以下受保护流程：

1. 检查当前管理权限及必要读取权限；校验请求形状和稳定绑定身份。
2. 根据 Scope、绑定身份和 `event_id`，在服务端保留的身份命名空间中派生事件 Source 身份。
   普通 Source 采集不能冒充此类事件。执行请求的当前 head 前置条件之前，通过索引精确查找既有回执。
3. 若回执已存在，比较其规范化请求摘要。完全相同的重放返回该回执原始 Source 引用和精确 Profile 版本，
   `outcome=replayed`；不再次应用补丁，也不把今天的 head 当作旧结果返回。
   相同事件 ID 下内容不同，属于冲突。摘要包括不可变绑定和全部事件数据，
   但排除重试前置条件 `expected_revision` 和 `expected_policy_version`。
   回执保留其最初生效的 Schema 和策略版本。兼容配置变化后仍允许获授权的重放；
   改变重试前置条件不能改写已接受事件。
4. 对新事件，要求 `expected_revision` 等于当前 Profile 版本（没有 Profile 时为 `0`），
   `expected_policy_version` 等于当前策略版本。校验固定 Schema、精确的下一个序号、字段、取值、
   限制和外部所有权。解析当前完整 Profile，或初始化完整 v2 正文。
5. 在同一事务中，重新检查事件唯一性、策略/head/序号和常规待审核 Candidate 的并发保护；
   采集外部事件及经过认证的提交者身份，构建下一份完整 Profile，追加其版本和直接来源关系。
   采集的不可变事件保留原始提交字段、上游声明、已解析绑定及请求摘要，绝不保留凭据。
   内部 Source 目标将此事件绑定到精确的采纳版本。该版本提交前，回执不得可见。
6. 保留省略的外部字段及全部顺序状态。确定性地给所提供字段赋值；
   显式撤回时设置 `state=withdrawn`，清除取值及基于支持证据的有效期，并保留撤回回执作为上下文证据。
   不替换为更早取值，也不让模型填充此字段。更新事件流水位及分析新鲜度，
   返回 `outcome=applied`，附精确的 Profile 和 Source 引用。

任何失败都回滚回执与 Profile 写入。并发重复请求返回唯一已接受结果或可重试冲突，不能产生两个版本。
相同序号、不同事件的请求冲突。新事件即便提供的值重复，也因外部来源及顺序改变而生成一个版本。
精确重放不创建版本。本命令中预期版本/策略不匹配时返回 HTTP 409；
现有 `If-Match` Profile 写入路径保留自身 HTTP 412 语义。

结果版本新增 `generation.mode=external_input`，不带模型生成器身份、Source 加工窗口或 Dream 运行信息。
这标识快照的写入者；每个标签的 `origin` 仍标识自身取值如何获得。
一个外部输入版本可能包含历史模型分析，必须明确展示其新鲜度。
该命令不推进任何 Source 消费游标，不触发 `profile.generate`，也不请求 Dream。
会标记生成待执行的通用人工写入辅助逻辑，不得意外为此路径调度分析。
内部回执记录可能推进日志，但仍不具备进入模型 Source 窗口的资格。

如果常规 Source 窗口 Candidate 正在待审核，同一外部更新事务记录拒绝，使用服务端保留原因
`profile_external_input_changed`，清除其待处理指针，并保持游标不变。
公开拒绝接口不能通过提交该保留原因而选择这种游标语义。
下一次显式或以其他方式满足条件的常规生成，可以针对新 head 重试原窗口。
正在执行的生成提交前必须重新检查 Profile head 和外部状态。
Dream 审批也重新检查其固定目标和外部状态；过时的 Dream Candidate 不能发布。
不需要扫描整个 Candidate 集合。

重新分析仍需要充分证据。旧评估和外部属性不能替代改变推断结论所需的原始通话。
没有符合条件的新通话时，应用可以针对当前 Profile 显式请求 Dream，并选择有界历史证据；
当前 Profile 也可以是由外部输入初始化的。该操作仍有正常模型成本及审核要求。
导入或 `needs_refresh` 均不会自动扫描全量历史、改变抽取游标或启动周期性修订循环。

保留的回执属于保留 Scope 历史的幂等契约。清除/恢复操作必须保留必需的事件回执、采纳版本和事件流状态，
否则拒绝操作；仅移除回执不能使旧事件重新具备准入资格。
拒绝单独删除/重建保留有外部状态的 Profile；获授权的整个 Scope 数据删除属于独立保留策略操作，
不能留下可复用的事件流却抹去其水位。获授权证据读取可以报告数据不可用，
但缺少必需回执不能成为合成替代 Source 或重置序号的理由。

## 9. 按结构化 Profile 取值进行索引检索

### 权威快照与派生的当前视图

完整的不可变 Profile 仍存放在 `pc_artifacts` 中。新增 `pc_profile_query_current`，每个主体 Scope 至多一行；
并为每个部署新增一个小型 `pc_profile_query_state` 就绪记录。这两个资源都不引入标签生命周期或第二份权威数据。
当前查询行包含：

| 列或逻辑字段 | 含义 |
| --- | --- |
| `scope_id` | 主键；关联实际 Scope 及其当前 Profile head |
| `profile_revision`, `profile_digest` | 此行表示的精确已发布快照 |
| `schema_scope_id`, `schema_artifact_id`, `schema_revision`, `schema_digest` | 精确的定义身份；不同 Schema 中的同名字段不等价 |
| `policy_version`, `subject_key`, `subject_role` | 用于解释快照的显式主体绑定 |
| `query_index_refs` | 服务端从固定版本 Schema 解析的已安装索引 ID/版本；使生成表达式仅凭当前行检查索引适用性，无需读取其他表 |
| `analysis_status`, `analysis_valid_until` | 分析新鲜度，以及限制分析有效性的最早外部上下文到期时间 |
| `labels_by_key` | 以稳定 Schema 字段键为键、可由数据库查询的 JSON 对象 |
| `projection_version`, `build_generation` | 投影格式及重建代次身份 |

每个 `labels_by_key` 成员包含 `value_type`、有类型的 `value`、`state`、写入方类别、观察时间及有效期。
例如，`labels_by_key.purchase_intent.value` 只属于 `purchase_intent`。
取值从已校验快照复制，不从段落重新抽取。时间比较使用规范化的 UTC 整数微秒；
可空的到期时间表示未声明到期时间，而不是未知的解析结果。
此行不重复保存证据正文、段落或转写文本。通过 Profile 版本及标签键，从权威存储解析证据。

只有符合条件的当前 v2 head，且与生效的主体/Schema 绑定匹配时，才可被搜索。
v1 head、已删除或不符合条件的 head，以及绑定已变化的 head，都没有符合查询条件的投影行。
待审核 Candidate 不属于当前结果。历史版本仍可通过精确版本 API 读取，但不会混入当前搜索。

### Scope 选择与授权

首版 API 接受现有 `ScopeSelection` 中的 `exact` 和 `subtree` 形式；不支持部署范围的 `all`。
`exact` 要求对每个请求 Scope 具有 `scope.read` 权限。`subtree` 保留现有枚举所需的 `server.observe` 要求；
仅能读取父 Scope 不满足该要求。两种选择模式下，每个返回主体都需要当前 `scope.read` 权限，
并通过 Profile 制品读取及治理检查。仅分享一个制品，不授予 Scope 范围查询权限。
读取固定版本 Schema 需要独立权限。搜索或读取 Profile 的权限不授予底层证据访问权；
查看证据时重新检查 Source 权限。

服务使用有索引的父子关系展开实际层级，并限制 Scope ID 数量。
业务 `account_id`、相同标题或共享 Schema 都不是授权边界。
即使应用认为某主体属于该企业，只要其 Scope 不在子树内，就不会被纳入。
应用必须显式建立层级，或提供通过业务映射得到的 Scope ID。父子关系不授予继承式读取权限。

每一页在当前授权上下文中解析一次选择范围。显式请求的 Scope 未获授权时，返回授权失败；
子树候选中不可访问的主体，在返回结果前排除。响应元数据不得暴露它们的 ID、取值、数量或排序位置。
后续页面重新检查授权及层级变化。实现必须经过真实的访问控制提供方路径，
不能仅依据调用者提供的企业 ID 进行过滤。

### 谓词、有效性及返回身份

请求固定一个精确的 Schema 地址及摘要，并指定一个主体角色。谓词使用稳定字段键，不使用翻译后的名称。
`where.all` 是非空的合取条件。首版索引操作符为：枚举、布尔、整数及有界字符串字段支持 `eq`；
整数范围额外支持 `gte`/`lte`。此查询契约中的整数是有符号 64 位值；
已安装索引使用的 Schema 字段，在绑定和发布时必须符合该范围。
不允许字符串到数字的隐式转换、将布尔值视为整数、静默截断或溢出后转为零。
有界字符串采用声明的 UTF-8 字节长度上限及逐字节精确比较，包含大小写和尾随空格，不做隐式 Unicode 规范化。
各支持后端的比较语义必须一致；仅使用名为 `_bin` 的排序规则，不能证明符合这些语义。
物理定义必须保留字节，例如采用经过验证的二进制标量投影；超长值应被拒绝，不能截断。
通用 `number` 字段仍是有效的 Profile 内容，但不纳入首版查询契约的索引范围。
本次不包含小数精度、多值字段、OR/NOT、子串匹配、同义词、语义相似性或任意排序。
普通制品 Tag 检索保留其独立的现有语义。

所有谓词都针对同一主体、同一个当前 Profile 版本及精确 Schema。
每个谓词还要求该字段在服务端本页评估时间为 `asserted`、非 null 且未过期。
未知、冲突、撤回或过期字段不匹配；缺失不表示否定评估。
如果谓词针对由分析负责的字段，Profile 必须具有当前有效的分析，且外部上下文未过期。
外部字段的谓词使用该字段自身的有效性，即使分析处于 `needs_refresh`，仍可命中。
混合查询同时应用这两类规则。不能对仅含外部字段的查询统一施加“分析必须当前有效”的筛选。

物理索引中可能仍保留已过期标量。到期检查在读取时执行，不依赖后台作业清除索引值。
恢复旧值不会刷新观察时间或有效期。沿用标签仍依据原始支持证据时间判定到期。
返回一行前必须检查 Schema 权限、当前 head 身份、绑定及治理资格。
每一页在同一个一致的数据库快照中读取投影、head、绑定及治理状态；
后端无法提供该能力时，使用有界的身份重检/重试。正常并发发布不属于损坏。
只有一致视图内的不匹配才构成完整性失败；绝不能因此替换成另一个版本。
返回前还必须通过所属访问控制提供方检查当前授权。

响应标识精确的 Profile 和 Schema 版本/摘要、主体键/角色，以及命中的键值对。
不返回原始证据或无界的完整 Profile。首次交付不计算精确总数。
`evaluated_at` 是本页有效性检查所用的服务端时间，不承诺跨页快照。

### 已安装索引定义与有界工作量

版本化的部署索引清单定义所支持的查询形式：稳定索引 ID/版本、字段键、标量类型及边界、生成的 JSON 路径、
比较规则、等值前缀字段、可选的最后一个范围字段，以及执行顺序。
清单还记录支持的后端/版本及物理索引身份。创建 Schema 或绑定主体不会执行 DDL，
也不会自动让每个字段都可搜索。新字段可以在没有索引时存储；
只有运维方通过受管迁移安装匹配定义后，索引检索才可用。
Schema 的 `query_indexes` 绑定已安装定义的 ID/版本；物理索引清单不包含租户 Schema 允许列表。
绑定/发布校验已声明定义的约束；不能静默丢弃不支持的已有取值，然后声称覆盖完整。
每次搜索仍选择一个精确 Schema 身份，因此复用物理路径不会混淆业务语义。
对于无关类型或未绑定该定义的 Schema，生成表达式必须安全返回 null，而不是将其转换为可匹配的值。
添加兼容的 Schema 绑定，不改变物理索引清单，也不强制执行整部署维护。

在已测试的 OceanBase CE 4.3.5.4 实例上，JSON 标量生成列加联合 B-tree 索引可行。
清单将支持的谓词映射到这些生成列名称及等值/范围前缀。
仅增加 JSON 谓词不保证优化器使用该索引。联合索引中非前导字段的查询，不会自动获得支持。
每种允许的查询形式都需要在配置后端上通过真实执行计划及结果验收。
运行时查询值使用绑定参数；Schema 文本和调用者提供的路径不得成为 SQL 标识符或表达式。

例如，清单可以覆盖精确 Schema 身份及角色，后接购买意向、能源偏好、整数预算范围，
并以 Scope ID 作为同值时的排序依据。即使多个企业共享该 Schema，Scope 选择仍是必需的访问筛选。
执行器仅遍历声明的索引范围，并在工作量预算内执行剩余条件检查。
不得通过扫描全部 Profile BLOB 或询问模型来实现不支持的条件组合。
生成列必须防护 JSON 类型并避免有损转换；Profile 标签数组的物理位置绝不能作为索引键。
每个支持后端都必须验证自己的布局和执行计划；OceanBase 结果不构成 SQLite 或 seekDB 验收。

拟议服务端限制为 `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_SCOPES`（默认选择 1,000 个 Scope）、
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_CANDIDATES`（默认每页检查 5,000 个索引候选），以及
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_PAGE_SIZE`（默认上限 100，请求默认值 50）。
最多接受八个谓词。Scope 展开到上限加一时停止并明确失败，不能先遍历无界层级再截断。
这些默认值是验收预算的起点，不是已测量的规模承诺。
发布前必须使用有代表性的授权及过期过滤选择性进行验证。
更大企业范围需要经过验证的上限调整，或由应用显式分批查询。

分页遵循所选索引清单的确定性索引顺序，以 Scope ID 作为唯一的同值排序依据；
不透明游标记录上次返回项的完整排序元组。只有等值筛选时，可以使用 Scope ID；
存在整数范围时，排序元组包含整数值。不得为生成一页执行无界排序或总数扫描。
找到当前页及有界预读结果、到达末尾或耗尽工作量预算时，扫描停止。
如果预算耗尽时仍无法确认完整页面或末尾，返回 `query_budget_exceeded`，不返回成功的部分结果或游标。
因此，过宽查询可能需要收紧谓词；返回 50 行的限制不代表只读取 50 个候选。
候选计数发生在剩余 Scope、状态/到期或授权筛选之前：先按索引范围读取有界批次，再评估这些剩余条件。
剩余条件筛选之后的 SQL LIMIT，不是候选工作量限制。
必须验证物理执行计划不会将无界剩余条件处理或排序提前到该边界之前。
这是逻辑候选预算，不保证 MVCC 版本数或物理磁盘读取量；
这些成本要单独测量，并将后端超时作为明确错误，不能作为空结果。

签名游标绑定 Principal/授权上下文、规范化筛选及选择范围、解析后的选择摘要、精确 Schema、主体角色、
所选索引/顺序、投影代次及到期时间。后续请求必须携带相同查询，并重新通过授权。
查询改变、层级/选择范围改变、索引重建、配置不匹配或游标过期时失败，不能静默重新开始。
普通 Profile 发布不会使全部游标失效。这是实时 keyset 分页：并发取值/head 变化可能使主体跨越页面边界，
造成跨页遗漏或重复。客户端可以按 Scope 去重或重新查询；本 API 不承诺快照导出。
每页都按自身当前时间重新评估到期状态。

### 发布、删除、重建与恢复

所有改变当前 head 或查询资格的操作，都在同一个数据库事务中更新或移除查询行：
常规生成、Candidate 审批、Dream 审批、人工完整快照写入、允许的历史恢复、外部输入命令、
策略/主体/Schema 重新绑定，以及获准的删除/治理变更。
投影写入失败时，head 变更也回滚。外部回执、完整 Profile 版本及其投影共同提交；
幂等重放不推进其中任何一项。未批准 Candidate 等待期间，当前已接受版本仍可查询。
恢复 v1 时移除结构化查询行；恢复 v2 时，为新发布版本建立投影，保留其历史取值和时间，
并遵守已有的外部状态保护规则。
历史 v2 快照的 Schema 如果与生效绑定不同，获准恢复后仍可精确读取，
但在显式兼容重绑定或重新生成之前，不进入当前搜索。
没有 `query_indexes` 的 Schema 仍可通过普通读取访问，不声称支持索引检索。

权限或层级变化无需重写每份 Profile：查询检查当前 Scope 归属及授权。
不能因为查询行仍存在，就继续保留已撤销的访问权。移除主体或其 Profile 后，不能留下可检索的孤立记录。
查询行不得新增阻止获授权保留期清理的外键规则；删除和清除路径必须在事务中移除派生状态。

`pc_profile_query_state` 保存投影格式、索引清单摘要、重建代次、状态（`building`、`ready` 或 `failed`）
及重启检查点。首次构建/重建使用显式维护窗口：暂停受影响的写入器及查询，将该代次标记为 building，
安装/校验索引，并以有界 Scope ID 批次遍历当前符合条件的 head。
从已保存快照确定性地重建查询行，验证完整覆盖及身份一致性，标记 ready 后再恢复服务。
独占且持久化的迁移/维护隔离机制必须覆盖全部服务进程和写入器；单进程内存标记不够。
中断后，查询保持不可用，直至幂等重建恢复或完成。查询请求不触发重建。

就绪记录配合同事务发布，防止部分回填被误认为完整企业结果。
启动时校验清单/格式及已完成的覆盖；发现损坏或行身份不匹配时，拒绝提供查询并要求修复。
不通过请求期间扫描完整集合来证明覆盖。索引升级、恢复及清单变更都重复此就绪流程，并使旧游标失效。
整库原生恢复要么恢复相匹配的完整投影及状态，要么将其标记为不可用并等待重建。
可移植导入保留权威身份并重建派生的当前视图，不信任导入的索引行。
重建索引不调用模型，不创建 Profile 版本，也不推进 Source 游标。

### OceanBase 可行性证据及边界

2026-12-08 在一个临时 MySQL 模式 OceanBase CE **4.3.5.4** 数据库中，使用 **10,010 条合成记录**执行了实验。
实验使用按键组织的 JSON 对象及标量生成列。其示例业务表不是 PowerContext 迁移；
SQL 中的 `account_id` 是测试数据筛选条件，不是授权实现。已测试的代表性定义如下：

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
| 企业 A + 当前有效分析 + 高意向 + 汽油车 + 预算至少 200,000，且意向已确认、未过期 | 精确返回主体 S001 和 S002；无索引提示的 EXPLAIN 使用 `TABLE RANGE SCAN profile_lookup(idx_profile_filter)` |
| 将 S001 意向从高改为低 | 只剩 S002 |
| 将 S002 分析标记为 `needs_refresh` | 此依赖分析的查询无命中 |
| 将 S002 恢复为当前有效，再删除其投影行 | 删除后无命中 |
| 用等价 JSON 表达式代替生成列谓词 | 结果相同，但该次执行采用企业主键范围加 JSON 筛选，没有使用联合索引 |
| 执行截图样式的两种 `CREATE SEARCH INDEX ... WITH PARSER standard` 形式及一种 `INCLUDE_PATHS` 形式 | 此 4.3.5.4 服务端返回 SQL 错误 1064；未验证原生 Search Index |
| 分别搜索数组的键和值 | 错误匹配 `intent_level=low` 与另一个标签的 `value=high`；保持对象对应关系的 `JSON_CONTAINS` 谓词正确排除该记录 |
| 通过字符转换及 JSON 提取读取 UTF-8 JSON Profile BLOB | 成功；固定数组位置的生成列索引 DDL 也成功，但它不是稳定键查询设计，也没有通过执行计划验收 |

测试数据的状态/到期场景只改变意向字段，并使用固定评估时间。
更新/删除测试是手工 SQL，不是 PowerContext 自动传播。
这些结果证明数据库可行性，不能证明生产规模延迟、并发、全部字段的到期正确性、真实 API 行为或已发布功能可用性。
测试后已移除临时数据库。仍须完成下文规定的发布到搜索完整链路验收。

OceanBase 在 [v4.6.0 发布说明](https://github.com/oceanbase/oceanbase/releases/tag/v4.6.0_CE)中介绍了原生 Search Index。
[CREATE INDEX 参考](https://docs.oceanbase.com/oceanbase-database/V4.6.0-create-index-mysql-compatible-mode)
区分 Search Index 路径选项与全文解析器选项。
较新版本的原生 Search Index 可以作为未来的执行后端，不是前置条件，也不是自动启用的兜底。
其实际版本、堆表/布局约束、路径/类型匹配、同对象语义、迁移及执行计划，都必须单独验证。
当前 Profile BLOB 是 UTF-8 JSON，并非本质上不可解析的数据；
引入派生当前投影，是为了稳定标签身份、选择当前 head、提供高效索引，以及保证授权和生命周期正确。

## 10. API 与界面变更

以下各项均描述拟议扩展。实现变更从 `openapi/powercontext.yaml` 开始，并重新生成 HTTP/SDK 契约；
JSON 示例不证明当前端点已经接受这些输入。

| 接口或界面 | 变更 |
| --- | --- |
| `POST /v1/scopes/{scope_id}/artifacts` | 允许 `profile-schema`；接受完整 v2 Profile 写入正文 |
| `GET/PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` | 使用现有条件写入读取/编辑 Schema 版本及完整 Profile 正文 |
| `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions/{revision}` | 保留精确的历史格式、标签和证据 |
| `GET/PUT /v1/scopes/{scope_id}/profile-policy` | 在现有策略版本检查下增加显式 `structured` 和外部记录绑定 |
| `POST /v1/scopes/{scope_id}/profile/external-inputs` | 拟议新增批量命令：采集外部事件，不经过推断即可给外部字段赋值或撤回 |
| `POST /v1/profile/search` | 拟议新增类型化搜索，检索获授权的当前结构化 Profile；支持 exact/subtree 选择、索引 AND 谓词及实时游标分页 |
| `POST /v1/profile/flush` | 按配置生成快照；没有新 Source 时，也可重试因配置变化而失效的窗口 |
| 现有 Prompt 定义及编辑 API | 新增 `profile.generate_structured`，具有独立的类型化示例契约 |
| 现有 Dream 运行提交，使用 `operation=revise_profile` | 配置结构化加工时，提出完整 v2 正文 |
| `/v1/candidates/get,history,revise,approve,reject` | 携带并审核整个结构化快照和固定配置 |
| 现有 Source 读取 API | 依据当前权限检查，解析精确采集文本或外部事件 JSON；保留原始字段及回执元数据 |
| Dashboard 的 Profile 和 Review | 展示标签来源、证据、未知/冲突/撤回/过期状态、待更新分析、差异及受保护的恢复 |
| 运行时查询限制及部署索引清单 | 注册 Scope/候选/页面预算、支持的类型化查询形式、物理索引身份及就绪状态；不由请求触发 DDL |

不新增每个标签的 CRUD 路由。客户端可以读取 Profile 的 `labels` 并选择稳定键，无需调用模型。
独立的搜索命令通过已安装索引及第 9 节规则查找主体，不复用普通 Tag 搜索，也不扫描全部 Scope/Profile BLOB。
首次交付通过 API 提供搜索；可视化企业分群构建器不在本 RFC 范围内。

拟议错误区分如下：

| 条件 | 结果 |
| --- | --- |
| 过时的制品 ETag | 现有 HTTP 412 条件写入失败 |
| 目标、Schema 绑定、生成配置、外部序号发生变化，或事件重放冲突 | HTTP 409 冲突，不部分发布、不改变游标 |
| 类型/枚举无效、缺失字段、未知证据 ID、无效 locator、不兼容的写入格式 | HTTP 422，附字段级原因 |
| 所需权限被撤销 | HTTP 403；错误中不回显无权访问的证据 |
| 超出 Schema/字段/证据大小预算 | HTTP 422，标明违反的限制 |
| 读取时历史证据不可用 | 显式的证据不可用/已变化状态；不提供替代引文 |
| 无效谓词/类型/操作符，或未安装匹配的查询形式 | HTTP 422 `unsupported_filter` 或 `query_not_indexed`；不兜底扫描或调用模型 |
| 超出 Scope 或候选工作量预算 | HTTP 422 `query_budget_exceeded`；不返回成功的部分结果 |
| 投影构建中、不完整、不一致或后端索引不可用 | HTTP 503 `profile_query_not_ready`；绝不返回空命中列表 |
| 查询/选择范围/配置变化，游标过期或无效 | HTTP 409 `profile_query_cursor_invalid`；权限撤销仍返回 HTTP 403 |

v2 写入通过内容格式判别字段显式标识。服务端区分应用业务字段与服务端管理的 `generation`、
已解析的 Schema 摘要、标签来源、外部顺序状态、分析新鲜度、沿用来源起点及已校验的观察时间。
人工客户端提交可写正文和证据引用；服务重建服务端管理的字段。
历史恢复从所选存储版本读取这些字段，不信任客户端复制的元数据。

首次交付通过 API 提供 Schema 管理和绑定。Profile 页面可以展示已解析的 Schema/版本，
并链接到获授权的详情；完整可视化 Schema 编辑器及批量绑定控制台留待后续。

## 11. 持久化、迁移与兼容性

Profile v2 和 Schema 正文使用现有不可变的 `pc_artifacts.content`，当前 head 使用 `pc_artifact_heads`，
直接证据使用现有来源关系表，审核使用 Candidate 负载。
不需要独立的标签事实表或每个标签的生命周期表。搜索新增两个派生资源：
`pc_profile_query_current`（每个主体一条当前 JSON 记录）和 `pc_profile_query_state`（每个部署一个就绪记录）。
它们可以重建，不改变权威历史。

为 `pc_profile_policies` 增加可空的规范化 `structured_config` 负载，保存精确绑定、主体、外部记录绑定及已解析的 Schema 摘要。
现有记录该字段为 null，保持原有行为。策略版本检查保护此配置。
引用由所属服务校验；不得将其他 Scope 的 Schema 地址隐藏在 Scope 内的来源关系记录中。

| 存储资源 | 必要变更 |
| --- | --- |
| 制品内容负载与制品族注册表 | v1/v2 Profile 读取器、新 Schema 读写器、规范化比较 |
| Candidate 负载/注册表 | 双格式读取器、完整 v2 提案、固定配置及证据目录 |
| `pc_profile_policies` | 新增可空 `structured_config` 列；保留现有启用状态及审核选项 |
| 现有 Source 与来源关系存储 | 原子提交外部事件回执和 Profile；精确的内部目标绑定及有索引的事件重放查找；不复制原始转写 |
| `pc_profile_query_current` | 新增当前 head 的 JSON 投影表；受管生成列/索引覆盖声明的类型化查询形式 |
| `pc_profile_query_state` | 新增小型就绪/重建表；记录格式、清单摘要、代次、状态及检查点 |
| `pc_scopes` 父级查询索引 | 注册受管的 `(parent_scope_id, scope_id)` 索引，支持有界子树展开；迁移中协调后端已有等价索引 |
| 现有文本/搜索投影 | 当前文本排除过时分析，并随同一次 head 变化刷新；类型化标签搜索使用独立投影 |
| 可移植归档及原生恢复 | 注册并校验 v2 和 Schema 格式及配置依赖 |

在 Server 和 MySQL 两条迁移链中，通过累计未发布的 `000` 迁移应用列、两张表、父级查询索引，
以及已安装的生成列/索引定义。索引定义是经过审核的部署资源，
不是任意应用 SQL，也不在创建 Schema 时执行 DDL。
同步更新 SQLite/OceanBase/seekDB 布局、快照、指纹、领域及恢复注册。
不得修改已冻结版本。已发布版本升级验收必须使用真实注册的源发布版本和目标制品，
而不是仅给数据库盖上新标记。

新读取器接受不可变的 v1 和 v2 历史。不得将历史 v1 负载改写为 v2，不得从段落推断缺失的标签证据，
也不得重置日志位置。旧 v1 Candidate 保持可读；仅当原有纯文本策略/配置仍兼容时才允许审批。
不得静默升级为结构化 Candidate。绑定变化采用留有记录且不消费窗口的配置失效路径，
并允许从未消费的窗口重新生成。

旧二进制不兼容 v2。迁移/就绪标记必须阻止不兼容的旧写入器打开已升级存储；不支持混合版本写入器。
二进制降级要求恢复升级前的数据库，并制定明确的切换方案。
严格解析旧契约的客户端必须升级后才能读写 v2；旧纯文本客户端在纯文本 Scope 上继续工作。
无法解析 v2 的客户端，不得在保存时静默丢弃标签。

可移植导出必须保留精确的 Profile/Schema 身份及所有选中的配置依赖。
恢复时若 Schema 依赖缺失或冲突，应在写入前失败，而不是把绑定改指向任意当前定义。
现有授权和导出选择规则仍然适用；读取 Profile 不代表获准导出整个配置 Scope。
外部输入恢复必须保留顺序状态、精确来源版本及支持幂等重放所需的事件回执。
必需回执缺失或冲突时，在激活前校验失败，不能用新 ID 替代。
不新增独立外部字段表；数据库资源、恢复和负载注册仍须同步更新。

选择启用后，原始 v1 历史仍可访问。补齐历史结构化取值是需要模型参与的操作，
必须选择有界证据并记录成本，而不是数据库 Schema 迁移。
类型化查询投影的回填遵循第 9 节，且是确定性的。重新计算历史业务结论属于独立模型工作；
安装索引不会重新生成标签，也不会为 v1 合成缺失属性。

## 12. 实施切片与验收

仅在以下所有首批切片通过后，交付这一可选择启用的功能：

| 切片 | 主要代码归属 | 可观察的验收结果 |
| --- | --- | --- |
| 格式和 Schema 配置 | `builtin/artifacts/profile`、制品注册表、`builtin/persistence/profile.py`、OpenAPI | 创建/读取/修订 Schema；固定版本绑定；保留旧策略及 v1 读取 |
| 联合生成 | Profile 服务/生成器、Prompt 定义/编译器/校验、运行时组装 | 一次成功的联合生成；保存仅标签或仅证据的变化；重复元数据视为无变化 |
| 证据 | Source/证据解析器、Profile 校验、沿用引用处理 | 点击精确字段；校验摘要/行号；保留旧证据而不使直接来源关系超出预算 |
| 审核与 Dream | Profile 审核、Dream 绑定/生成、证据呈现器 | 一个 Candidate/决策；过时配置或已撤权证据不能发布 |
| 外部输入 | Profile 管理/策略、Source 直接写入事务、OpenAPI、新鲜度呈现 | 零模型赋值、原子回执、幂等有序的更正/撤回、受保护的外部字段 |
| 编辑与恢复 | Profile 管理、通用持久化回滚、Dashboard 版本辅助逻辑 | 比较/恢复完整快照；外部取值和水位不能回退 |
| 主体索引检索 | Profile 持久化/查询服务、Scope 选择/授权、OpenAPI、受管索引资源 | 同事务当前投影；类型化谓词、新鲜度/到期、精确证据身份、有界分页及完整重建 |
| 交付 | 迁移资源、归档/恢复、API 生成、Dashboard/Profile 与审核组件 | 已发布数据升级、重启/读回、界面证据查看及完整恢复 |

最低验收场景包括：

1. 一个主体的三通通话生成一个段落及三个有类型的标签，各标签使用不同证据子集。
2. 同一转写中的员工和客户事实，归属于显式配置的主体。
3. 新增价格讨论时，保留原来的能源偏好及其原始证据/时间。
4. 证据不足时得到 `unknown`，而不是 `low`；矛盾证据保持可见。
5. Markdown 完全相同，但取值或其证据变化：保存一个新版本。
6. 完整业务正文不变，仅生成时间变化：不保存新版本。
7. 伪造 Source ID、无效行范围、摘要不匹配或错误枚举时失败，不推进游标。
8. 多个标签复用同一个 Source，不复制正文；沿用证据不耗尽直接来源关系限制。
9. 沿用的 Source 已移除或不可读：历史查看报告该状态，依赖其的新发布被阻止。
10. 生成/审核期间 Schema/Prompt/主体绑定或目标发生变化：不批准过时结果，不部分提交。
11. 旧纯文本客户端尝试编辑 v2：明确失败，不丢失标签。
12. 不存在外部状态时，将 v2 恢复为新版本，将 v1 恢复为新的纯文本版本；游标不回退。
13. 没有新 Source 时，通过 Dream 修订产生可审核结果，常规游标保持不变。
14. 过期后复用旧支持证据：生成时间不刷新其有效期。
15. 升级包含 v1 历史及待处理 Candidate 的已发布数据库；重启、读取、写入 v2、导出/恢复，
    并验证不兼容的旧写入器被拒绝。
16. 将 Token 输入/输出和模型尝试次数与数据库读取分别计量；普通标签点击不调用模型。
17. 首个 Candidate 待审核且尚无 Profile 时修改 Schema：使其失效而不推进游标，
    随后使用新 Schema 从同一窗口生成，不要求新的 Source。
18. 绑定前配置结构化 Prompt 示例；纯文本示例保持独立有效。
19. 变化后的评估不能引用未提供给本次重新评估的历史原文；所选历史证据计入直接输入预算，
    而原样延续保留原始引用。
20. 到期时，当前有效值筛选排除保存的取值，已准备的上下文提示其历史状态，
    不改变存储版本，也不调用模型。
21. 使用外部字段创建首份 Profile：一个采集回执和一个完整版本、未知的分析、
    确定性提示且无模型调用；即便启用了自动生成也如此。
22. 点击外部字段：展示精确且获授权的事件、记录、JSON 字段、上游版本和记录时间；
    不编造转写定位器，不赋予置信度 1.0，也不声称该取值由模型推导。
23. 响应丢失后重试已接受事件，包括发生后续 Profile 版本之后：返回原始引用，
    不产生重复回执、版本或模型调用。相同事件下变更负载会被拒绝。
24. 新事件 ID 复用序号、事件过旧或序号跳跃时失败，不部分修改字段。
25. 补丁省略一个外部字段而修改另一个时，保留省略字段精确的原始来源。
    显式撤回保留回执、移除当前取值，模型兜底不能撤销此操作。
26. 未授权导入、错误绑定、未知路径、以 null 表示删除、类型不匹配或伪造来源元数据，
    均在写入前失败。携带类似元数据的普通 Source 不会成为外部赋值。
27. 模型输出、Dream、通用编辑、Candidate 编辑及不兼容 Schema/策略变化，
    均不能修改或抹去已接受的外部取值、主体绑定或顺序状态。
28. 外部更新与常规生成或待审核操作竞争时：原子地使待审核的常规 Candidate 失效而不推进其游标；
    过时 worker 和 Dream Candidate 不能针对新 head 发布。
29. 导入改变了旧文本所使用的事实时：界面和已准备上下文不得将旧分析当作当前内容；
    无变化、仅内部 Source 的加工或回显过时外部依赖，均不能清除新鲜度标志。
    通过校验的新分析恢复当前有效状态。外部事实自然到期时，使用阶段排除依赖该事实的分析和旧叙述，
    无需新事件或模型调用；到期后的审批不能发布当前有效结果。
30. 外部事实投影存在目标绑定无效、采纳值错误、摘要变化、来源缺失或权限撤销时失败；
    内部回执仍不具备普通 Source 窗口消费资格。
31. 历史 Profile 的外部取值或水位不同，恢复失败。历史 v1 恢复不能抹除已采纳的外部状态。
    可以通过新的有序事件显式恢复旧取值。
32. 存储失败会同时回滚事件回执和 Profile。真实重启/恢复保留字段来源、撤回和顺序状态，
    支持历史事件重放且不扫描完整历史。
33. 导入重放不创建分析工作；后续分析将投影外部事实计入预算。
    发布就绪验证包括测量查找/存储成本，并核实当前文本投影及下游已准备上下文中不存在过时分析。
    被外部模型上下文排除的字段，不得通过上一版完整 Profile、原始回执、Dream 目标呈现或 Prompt 示例重新进入。

34. 在选定企业中按高意向、汽油车偏好及整数预算范围查询：只返回匹配且获授权的主体及精确版本。
    应用将每个返回的主体键解析为业务号码。
35. 标签数组包含 `purchase_intent=low` 和 `satisfaction=high`：查询高购买意向不能命中。
    数组重新排序或展示名称翻译，不改变稳定键的查询结果。
36. 未知、冲突、撤回、过期及缺失值不匹配。对每个筛选条件应用状态/到期检查；
    分析过时时，外部/分析混合筛选及仅外部字段筛选都符合各自规则。
37. 不同企业的 Schema 名称/字段键相同，但精确 Schema 身份、主体角色、Scope 选择或权限不同：
    不出现跨企业结果。仅有父级读取权不能枚举子树；通过配置的访问控制提供方，
    验证显式选择及当前逐制品/Source 授权。
38. 所有发布路径都原子更新查询投影。常规审批及外部输入期间注入投影失败：
    新 head 和回执均不可见，原已发布查询结果保持可用。
39. 改变绑定、恢复 v1/v2、删除、撤回、到期或撤销访问权：查询不能返回不符合条件的当前值。
    之前返回的条目仍解析到其自身获授权的精确版本，绝不替换成其他 head。
40. 不支持的字段/组合，以及不可用的原生 Search Index 必须明确失败，不进行 BLOB 扫描、模型调用，
    也不返回成功的空列表。拒绝隐式类型转换、数值溢出及字符串截断；验证大小写、尾随空格及 Unicode 字节差异。
    兼容的新 Schema 复用声明的已安装索引定义，无需 DDL 或全局维护；
    无关 Schema 类型不能因有损生成列转换而写入失败或被误匹配。
41. 在每个支持的真实后端上，已安装生成列索引及有代表性的选择性查询采用声明的执行计划。
    使用普通及低选择性筛选测量候选读取量、写入量、投影/索引大小和延迟；
    将授权及到期作为剩余条件测试，不仅在小型测试数据上验证 DDL 创建。
42. Scope 展开及候选预算在边界处明确失败。页面上限不能掩盖无界排序/计数或未计量的剩余条件筛选。
    并发 head 变化不应被误报为损坏。重建中断或覆盖验证失败时，查询保持不可用，
    不能部分完成就开放；所有写入器进程遵守维护隔离机制。
43. 从精确当前 head 重启/恢复/重建，不调用模型、不新增 Profile 版本、不改变 Source 游标。
    投影/索引代次变化使旧游标失效。覆盖/完整性验证能发现缺失或不匹配的当前行，
    不能将其表示为成功且完整的结果。
44. 更改游标的筛选条件、Schema、角色、选择范围或 Principal；在页面之间改变层级或撤销权限：
    按契约失败或重新授权。普通 Profile 更新不使全部游标失效；说明实时分页的位置变化，
    并在每页重新评估到期状态。不暗示快照导出保证。

先运行聚焦行为测试和 HTTP/Dashboard 验收，再验证真实 SQLite 和 OceanBase 持久化/升级路径；
按照 seekDB 支持的部署契约纳入验证。模拟模型输出只能验证校验行为，不能证明抽取质量。
对准确性或节省效果做出承诺之前，必须使用真实配置的模型和带标注的通话样本，
评估 Schema 遵循、主体归属、每个标签的证据正确性、矛盾场景和联合生成成本。

# 缺点

该功能扩展了生成、审核、人工编辑、恢复及数据恢复等链路中的 Profile 契约。
仅增加一个 JSON 字段会留下不兼容的写入路径。Schema 访问与固定版本引入了显式配置依赖。
即使共享原始转写，保留的属性级证据仍会增加负载大小和校验工作量。
统一快照意味着字段修正产生 Profile 版本，而不是独立字段版本。
一次模型调用不能保证每句话与每个标签在语义上都一致。
外部所有权增加了事件顺序及新鲜度状态；零模型导入有意将叙述刷新推迟。
记录适配器必须顺序处理事件，外部事实改变后，精确历史恢复会受到限制。

索引检索新增两张派生表、索引存储、同步发布工作、维护窗口重建，以及运维管理的索引覆盖。
它不会减少生成 Token；其作用是在筛选时避免调用模型。
任意动态字段和任意企业规模都不会自动具有高效率。跨页结果是实时的，预算可能拒绝过宽查询。
这些成本必须独立于模型成本进行测量。

# 设计依据与替代方案

- **仅通过普通 Source 传入外部取值：**可以提供证据，但将赋值和保留交给推断，
  无法建立受保护的所有权、确定性更新或零模型发布。
- **独立的外部属性制品或可变字段表：**可支持更广泛的实体数据平台，
  但增加另一套权威生命周期及协调边界。首个闭环保留在现有 Profile 中。
- **包含键值字符串的普通 Tag：**适合发现和检索，但不能替代有类型、有版本、携带证据的 Profile 内容。
  不应让 Tag 成为这些取值的另一份权威副本。
- **每个标签一个制品：**允许独立生命周期，但会增加身份、版本、跨字段一致性工作和审核开销，
  而初始用户流程并不需要这些。
- **第二次模型调用提取标签：**重复部分输入，并引入另一处一致性边界。
  联合生成提供一个可审核结果；校验失败时仍可进行修订调用。
- **仅输出结构化数据，确定性地渲染全部文本：**提供更强的展示一致性，但会移除所需的可读叙述及上下文。
  保留两者，对可检查的内容做校验，对语义差异进行审核。
- **将内联 Schema 复制到每个 Scope：**初期授权更简单，但重复企业定义，也使版本身份变得不清晰。
  专用的小型配置制品配合显式绑定更准确。
- **自动父级继承或跟随最新 Schema：**便于集中推广，但需要独立的激活、失效和授权语义。
  显式精确绑定使首个闭环的范围保持可控。

- **每次搜索解码所有 Profile BLOB：**能够计算 JSON 条件，但集合工作量无界，且未经仔细筛选时会混入历史版本。
  采用持续维护的当前投影及经过准入的索引查询形式。
- **认为所有 JSON 索引可以互换：**生成列 B-tree 与原生 Search Index 的版本、布局和查询约束不同。
  只允许经过单独验证的执行后端。
- **每个标签一条权威表记录：**可以支持属性索引，但重复承担生命周期所有权。
  本设计保存完整 Profile 快照，每个主体另有一条派生的当前 JSON 查询记录。

# 既有设计

- [Profile 制品](1485_profile_artifact.md) 确立每个 Scope 一个 Profile 及其生成/审核生命周期。
- [制品 Candidate 审核收件箱](0050_artifact_candidate_review_inbox.md) 提供通用决策机制。
- [制品 Tag](1467_artifact_tags.md) 定义用于发现和检索的元数据，与内容属性不同。
- [Scope 自有 Prompt 管理](1468_scope_owned_prompt_management.md) 提供版本化操作指令。
- [制品 Dream](1510-artifact-dreaming.md) 和[多制品 Dream](1715_multi_artifact_dreaming.md)
  提供需要审核的修订流程。
- [Source 与 Artifact REST API](1437_source_artifact_rest_api.md) 提供精确读取和证据导航。
- [数据库迁移](../docs/operate/database-migrations.md) 定义所需的存储升级生命周期。

以上是设计参考；当前可用性以实现契约为准。

# 未决问题

上述核心快照、审核、证据和兼容性选择属于本提案的一部分，不是推迟到实现阶段再决定的事项。
发布前，必须使用有代表性的多通话 Profile，测量确认拟议标签/证据限制及有界读取成本。
测量结果可以支持调整默认值，但不能改变显式限制和禁止静默截断的语义要求。
索引检索还需要验证各后端的覆盖、访问控制提供方、失败/恢复及低选择性成本；SQL 探测不构成该项验收。

标准化的 ASR 行号到音频时间元数据契约，需要另行决策。
在此之前，支持的交互是精确文本查看，适配器提供的时间戳仅作为可选展示元数据。

# 未来可能性

可视化 Schema 管理/分群控制台；经过独立验收的原生 Search Index 执行；更广泛的索引查询形式及小数比较规则；
快照导出和在线投影重建；受控的批量绑定升级；可恢复的历史重新生成；多值字段；可信业务事件时间窗口；
委托外部连接器、需审核的外部导入、显式外部所有权迁移；
以及音频导航，都可以扩展这一闭环。
跨主体 Scope 共享单份 Source 和通用父级配置继承，仍是独立设计。
初始统一 Profile 快照的正确性不依赖上述任何一项。
