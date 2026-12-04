---
title: "RFC 2916：Scope 统一继承机制"
description: "定义通用父子 Scope 继承语义，首批接入操作 Prompt、画像生成开关和新增 Scope 属性，明确统一接口、存储及数据权限边界。"
---

- Proposal Name: `scope_configuration_inheritance`
- Start Date: 2026-11-19
- RFC PR: [oceanbase/powercontext#2916](https://github.com/oceanbase/powercontext/pull/2916)

# Summary

在现有 Scope Parent 上建立统一的继承机制：按对象类型定义继承单元，本级定义优先；本级未定义时，沿单父链
选择最近的共享定义；恢复跟随则移除本级选择。父级保存后，未覆盖的后代在下一次新操作使用新值。
继承解析返回来源和修订，不把父对象复制到子级，不扩大数据检索范围，也不传递角色或访问权限。

**首批接入操作 Prompt、画像生成开关和新增 Scope 属性**：`prompt` 按 `memory.extract`、`profile.generate` 等操作键覆盖；
`profile_policy` 首期只开放已有的 `generation_enabled`；`attributes` 按属性键独立覆盖。Prompt 和策略继续存放在各自领域存储中，新增属性存放在 Scope，三者使用统一继承语义与生效查询。
其他现有对象按其领域语义明确是否适合继承，
不会因为具有相同字段或位于父 Scope 就自动参与。

本文是待实现的设计。通用机制、共享设置、Prompt 的 inherit 模式、画像策略的三态和来源返回均为拟新增能力；
Scope 属性及其读写也是新增能力。现有 Parent、操作 Prompt、generation_enabled、Artifact 修订和授权体系是复用基础。
助手系统提示词、Scope 标签、独立偏好配置，以及 Source/制品的通用属性扩展不在首期范围内。

# Motivation

需求跟踪：[oceanbase/powercontext#2915](https://github.com/oceanbase/powercontext/issues/2915)。

Scope 已有单父关系，但缺少统一的“共享定义、局部覆盖、恢复跟随”语义。现有操作 Prompt 在当前 Scope
选择 custom 或内置实现；多个相关 Scope 要复用同一套提取、重排或画像生成规则时，需要重复维护。

设计应把继承作为 Scope 的基础能力，让应用自行映射业务对象，不预设节点类型。首个闭环是父 Scope
维护一个操作 Prompt，子级默认跟随、按需覆盖，父级修改一次即可影响所有跟随者，并能解释实际选中了哪份修订。

这里的 Prompt 是 PowerContext 内部操作的提示词，**不是外部助手对话的 system prompt**。
因此首期能统一记忆提取等内部行为，不能据此宣称已经实现所有宿主的助手话术继承。

相关契约：[Scope 组织](1345_scope_organization_and_agent_integration.md)、[权限](1396_handoff_access_control.md)、
[Prompt](1468_scope_owned_prompt_management.md)、[Profile](1485_profile_artifact.md)、
[上下文装配](1489_prepared_context_text_assembly.md)、[上下文回执](1435_explainable_prepared_context_receipts.md)。

# Guide-level explanation

## 1. 通用父子 Scope 模型

每个 Scope 最多有一个 Parent，可以有多个子级；父与子是相对位置，同一个 Scope 可以同时继承和提供默认值。
根节点没有特殊业务类型，兄弟节点互不继承。沿父链支持多级级联，不预设企业、项目或用户的固定层数；部署配置默认最多 5 层，根节点计为第 1 层。

| 概念 | 含义 |
| --- | --- |
| 继承类型 | 明确接入继承机制的对象类型；首批为 prompt、profile_policy 与 attributes |
| 继承键 | 类型内部可独立覆盖的单元；Prompt 使用已有操作键，画像策略使用 generation_enabled，属性使用应用定义的属性键 |
| 本级定义 | 当前 Scope 持久化的选择或内容，只能由当前 Scope 的有权编辑者修改 |
| 共享定义 | 本级开启该类型的向下共享后，可被后代消费的本级定义 |
| 生效选择 | 本级、可用祖先和产品默认按优先级选出的结果，不是复制到后代的对象 |
| 来源 | 来源 Scope、对象标识、精确修订和选择模式；产品默认则记录对应实现版本 |

```text
根 Scope R：操作键 k = A（共享）
  ├─ Scope P：操作键 k = B（共享）
  │    └─ Scope S：未定义 → B
  └─ Scope T：未定义 → A
```

解析顺序为“本级 → 最近的共享祖先定义 → 更远的共享祖先定义 → 产品默认”。
各类型负责定义覆盖单元和默认值，通用层只负责父链、优先级、来源与快照，不对任意对象做 JSON 深合并。
未来类型只有在定义了明确的消费与授权语义后才能接入，不由调用方任意填写类型名启用。

## 2. 首期操作体验

有权管理员在 Scope 继承设置中按类型开启“应用到子 Scope”。开启时列出受影响的键，并通过现有
`GET /v1/scopes?parent_scope_id=...` 筛选，按已有列表权限分页展示直接子节点。页面明确说明：共享可到达所有层级中
仍跟随的后代，包括接入授权检查引入前已有的关系。受权限过滤的列表不代表完整受众；应提示该限制，不泄露无权读取的节点。
不要求全子树扫描或逐子级审批。开启后在 Prompt、画像策略或 Scope 属性编辑入口正常保存即可。旧内容升级后保持私有；
创建流程可以提供共享选项，但必须由有权管理员明确选择。

子级无需开启开关。每个操作键提供三个选择：

| 选择 | 行为 |
| --- | --- |
| 跟随上级 | 无本级定义或显式 inherit，寻找最近的共享祖先；没有则使用内置 |
| 自定义 | 本级 custom 整体覆盖该键的 instructions 与 demonstrations |
| 使用内置 | 本级 auto 直接选择部署内置实现，不再向上查找该键 |

页面同时展示本级选择和生效来源，例如“跟随 Scope R · 修订 7”。点击“恢复跟随”写入新的 inherit 修订，
不删除历史。现有 auto 仍是“使用内置”，不能升级后悄悄改成“跟随”。自定义正文不能留空来表示继承。

关闭本级向下共享，只使本级定义对后代不可用；不阻断更远祖先共享内容。上图 P 关闭共享后，P 仍用 B，
S 改用 R 的 A，T 不变。父级修改不会覆盖子级 custom 或 auto，也不会反向修改父级或兄弟。
首期不提供配置锁、专用角色或批量复制到后代的同步流程。


统一的本级状态只有 `inherit`（跟随）和 `override`（覆盖）。Prompt 的 custom 与 auto 都映射为 override，
但保留各自领域含义；画像开关的 true 与 false 也都是 override，不能将 false 当作缺失。

| 子 Scope 的画像生成选择 | 父级共享 generation_enabled=true 时 |
| --- | --- |
| 未设置或恢复跟随 | 生效 true，基于子 Scope 的授权数据生成自己的画像 |
| 明确关闭 | 生效 false，覆盖父级开启 |
| 明确开启 | 生效 true，父级以后关闭也不影响本级覆盖 |

画像生成开关和 `profile.generate` Prompt 是两个独立键：继承 Prompt 不会自动开启生成，开启生成也不共享画像内容。
当继承链没有开关定义时，产品默认仍为 false。开关允许运行，不替代服务端调度配置、Provider 可用性与当前操作授权。

### 2.1. 复用已有 Prompt 编辑入口

现有 `/dashboard/prompts` 已能编辑 `profile.generate`，其他操作键在 Dashboard 仍为只读。首期在此入口增加
跟随和来源展示，其他键先通过既有 Artifact API 编辑，不把“所有键已有网页编辑器”当作前提。
当前接口与编辑行为见[管理 Prompt](../docs/workflows/manage-prompts.md)。

读取生效值与编辑本级值分别展示。跟随时，“恢复跟随”和“使用内置”是不同操作；点击自定义可复制已显示的
来源修订作为本级草稿，但保存只向当前 Scope 写入。首次本级写入检查本级是否已有 head，后续写入使用本级 ETag，
不能把祖先 ETag 用作当前 Scope 的 If-Match。保存成功读取本级新修订和生效值核实；409/412 保留草稿与提交目标，
切换 Scope、浏览器返回和前进不能把草稿保存到其他 Scope。编辑本级 custom 时保留已有 demonstrations；
从祖先复制时复制同一精确修订的正文与 demonstrations，auto/inherit 则都写空内容。

能力 disabled 时仍可读取配置、查看来源和恢复 auto/inherit，不能因为暂时未配置 Provider 就失去配置管理能力。
Custom 保存继续遵循现有 supported 校验，未知或外部管理而不可读取的正文显示不可用。enforced 模式下仍需要
当前 Scope 的 scope.admin 才能编辑 Prompt；禁用 Access Control 的受信部署保留原有行为。保存 Prompt 本身不调用
推理、不启用画像生成，也不重处理历史 Source。

### 2.2. Scope 属性的操作体验

属性是 Scope 新增的键值映射，不叫 Scope tag，也不复用制品标签。父级可维护 `语言=中文`、`业务线=客服`，
并开启 attributes 共享；子级只设置 `语言=英文`，最终生效为 `语言=英文`、`业务线=客服`。
每个键独立选择来源，本级设置一个键不会覆盖整个父级属性集合。

属性页面分别展示本级值、生效值和来源。新增或编辑本级键表示覆盖；“恢复跟随”删除该键的本级定义，
父级未定义时该属性不存在。删除本级键不是禁止继承，也不会删除父级键。首期只提供跟随/覆盖，不增加 mask、
锁定或逐键共享选项。空字符串、false、0、空数组、空对象和 null 都是显式值，不当作未设置。
父级关闭 attributes 共享后，子级查找更远的共享祖先；兄弟与独立根不参与解析。

Scope 属性的首期消费入口是 Scope 编辑、统一生效查询和 SDK 读取。设置语言不会自动切换 Prompt、模型语言、
画像开关、检索过滤或权限；应用需要显式读取有效值并定义其用途。消费某键的操作冻结该键的有效值与来源，
不能只读本级 attributes 后自行拼接父值。属性不存凭据，也不充当已验证的用户事实或访问控制规则。

## 3. 各对象的继承判断

| 对象 | 首期决定 | 原因与适合的使用方式 |
| --- | --- | --- |
| 操作 Prompt | 接入继承 | 是可复用的操作定义；已有稳定操作键、版本和消费端，可确定性选择整份定义 |
| ProfilePolicy.generation_enabled | 接入继承 | 是已有生成行为设置；未设置跟随，显式 false 覆盖。activation_mode 暂保留本级规则，pending_candidate_id 等运行状态不参与 |
| Scope attributes（新增） | 接入继承 | 显式维护的键值属性，逐键覆盖并展示来源；属于 Scope 描述，不自动成为制品事实、模型指令或授权依据 |
| Profile | 不继承内容 | 是当前 Scope 的整份 Markdown 画像及生成证据；把父画像传下去会改变事实归属。可以继承 `profile.generate` 的生成规则，但结果仍使用当前操作已授权的输入并写入当前 Scope |
| Memory | 不自动继承 | 是记忆内容，不是默认配置；父记忆不是子记忆。继续通过已授权查询和受支持的直接引用读取 |
| Atomic Memory | 不自动继承 | 原子记忆的身份、来源与修订必须保留；可继承提取/协调 Prompt，不迁移记忆本身 |
| Topic Memory | 不自动继承 | 主题状态及归并结果有自身来源与生命周期；生成操作 Prompt 可以继承，状态不能作为子级初值隐式复制 |
| Source | 不自动继承 | 是原始输入与证据，读取由权限和引用决定；不能为复用 Prompt 而把父输入加入子级读取集 |
| Handoff | 不自动继承 | 是一次交接内容与访问边界，不是长期默认值；继承 `handoff.generate` 不等于共享交接记录 |
| Experience | 首期不接入 | 是有来源的经验对象，可能适合显式复用；没有等价于操作键的覆盖契约，不能按同名自动替换 |
| Skill | 首期不接入 | 是独立能力对象，复用需要明确版本、身份和授权；不能通过 Parent 自动获得执行能力 |
| Experience/Skill 自动审批配置 | 首期不继承 | 现有部署配置按精确 Scope ID 指定审批资格；继承生成 Prompt 不继承批准或发布权，详见第 9.3 节 |
| 对象已有的标签、属性或元数据 | 不独立继承 | 属于具体对象，不存在通用“父 Scope 标签”。Prompt 使用来源修订时携带必要来源信息，不把父标签写为子对象事实 |
| Scope title、summary、external_references | 不继承 | 描述当前节点的身份与外部关系；summary 不是隐藏的提示词配置 |
| Parent、Context References、ScopeBinding | 不继承 | 是显式关系或路由；继承解析使用 Parent，不复制这些关系 |
| AccessBinding、角色、凭证、运行状态 | 不继承 | 分别由授权、凭证和运行生命周期管理；不能从定义复用推出访问或执行权限 |

“继承生成规则”与“继承生成内容”必须分开。例如子级采用父级的 `profile.generate` Prompt，
不代表子级采用父级 Profile，也不把 Prompt 正文作为用户亲口陈述的事实写进画像。
对暂不继承的内容，不另建禁止用户正常共享的机制：继续使用已有对象的访问与复用路径。

## 4. 两个业务映射示例

### 4.1. 企业 → 部门 → 员工

业务将各层映射为普通 Scope。企业共享 `memory.extract` 的提取规则 A；部门自定义并共享同一操作的规则 B；
员工甲未定义该键，因此使用 B；员工乙自定义 C，因此使用 C。部门恢复跟随后，员工甲使用 A，员工乙仍用 C。
企业修改 A，只影响正在跟随 A 的操作。企业还可以共享 `profile.generate`，统一画像生成要求；员工画像及记忆
仍按各自数据与权限生成，不继承同事或主管的事实。另一企业的独立根树不参与这条配置查找。

企业还可共享画像生成开关 true：员工未设置时自动跟随开启，明确关闭的员工保持关闭，各自生成自己的画像。

企业共享属性 `语言=中文`、`业务线=客服`，员工只覆盖 `语言=英文`，则员工的有效属性为英文与客服；部门未共享的本级属性不会泄露给员工。

此例统一的是内部操作配置；企业要求外部助手统一对话话术时，还需单独设计宿主的提示词对象与消费路径。

### 4.2. 项目 → 环境 → 实验

项目 Scope 共享 `memory.rerank` 的规则 A；验证环境共享自定义 B，发布环境不覆盖；验证环境下实验甲跟随 B，
实验乙选择 auto，使用部署内置规则。项目修改 A，发布环境跟随更新，验证环境的 B 与实验乙的 auto 不变。
实验乙恢复跟随后使用 B。若验证环境关闭共享，环境自己仍使用 B，跟随中的实验改用 A。

项目可共享画像生成开关 true，验证环境覆盖 false，其跟随实验保持关闭，发布环境仍跟随项目开启。
恢复验证环境的开关跟随后，该环境及跟随实验重新开启。实验记录、Source 和模型凭证不随配置下传。实验与环境只是应用的命名，Core 使用的字段、解析规则和
授权检查与第一个例子完全相同。

项目共享属性 `语言=中文`、`组件=检索`，验证环境覆盖并共享 `语言=英文`；未覆盖的实验得到英文与检索。修改实验自己的属性不修改环境或项目，也不把这些属性自动写入实验制品标签。

# Reference-level explanation

## 5. 当前契约与功能增量

核对源码基线：`origin/main@d896b799ab316a452e868565c228f6807818e734`。2026-12-03 核对；以下代码证据以该提交为准。

| 现有能力与源码 | 需要的增量 |
| --- | --- |
| [Scope models](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/scope/models.py) 有 Parent，没有通用属性、偏好或 Scope 标签 | 新增类型化共享设置 inheritance 与本级键值属性 attributes；不复用 title/summary 或对象标签 |
| [ScopeApplication](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/scope/application.py) 已有单父、防环和 Binding 解析 | 复用父链；新增目标父节点接入授权，继承读取不复用全量 subtree 扫描 |
| [Prompt models](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/artifacts/prompt/models.py) v1 有 auto/custom、instructions、demonstrations | v2 增加 inherit，复用操作键与内容大小校验 |
| [Prompt service](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/artifacts/prompt/service.py) 读取本级 head，已有请求快照 | 扩展为祖先选择和完整来源快照，继续复用重试选择 |
| [ProfileService](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/artifacts/profile/service.py) 按当前 Scope 读取策略，后台筛选本级开启；[策略存储](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/persistence/profile.py) 默认创建 false | 增加模式区分、统一有效策略消费与调度候选发现，保留旧 false 的含义 |
| [Profile models](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/artifacts/profile/models.py) 保存 Markdown 画像及生成信息 | 内容不变；只允许其生成操作消费继承 Prompt |
| [Runtime](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/runtime/application.py) 有当前 Scope、直接 Context References 与 reuse 约束 | 不扩大读取集；受 Prompt 选择影响的重用路径纳入快照校验 |
| [Casbin](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/authz/casbin.py) 的 ROLE_CHILD_ACTIONS 指 Scope 对内部资源的关系 | 不作为父子 Scope 的角色继承 |
| [Access profiles](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/authz/profiles.py) 的 Prompt 直接 grantable_roles 为空 | 新增共享 Prompt 的窄消费授权，不能假设已有直接共享路径 |
| [Dashboard Prompt 编辑器](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/server/dashboard/prompts_editor.py) 已支持 profile.generate 的 Auto/Custom 编辑、ETag 与冲突草稿保留 | 扩展现有入口和三态；本级写入版本与祖先来源版本分开 |
| [诊断读取](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/runtime/scope_reads.py) 可返回独立保存的 prepare 正文，并复验引用对象权限 | 继承来源不成为祖先正文的诊断旁路，不将诊断历史当作缓存 |
| [宿主 Binding helper](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext_integration_lifecycle/scope_binding.py) 可按 session/workspace/main checkout 候选解析 | 宿主路由回退不等于 Parent 继承；先选定唯一 Scope |
| [Persistence](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/persistence/tables.py) 有 Scope version、部署级 Binding/创建幂等键 | 共享设置参与 Scope version；路由命名空间仍由集成维护 |

现有自动审批、调度发现和宿主路由还提供以下接入约束：

| 现有能力与源码 | 需要的增量 |
| --- | --- |
| [自动审批](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/runtime/relational.py) 按精确 Scope ID 决定新 Experience/Skill 候选能否自动批准 | 共享生成 Prompt 不传播审批资格；保留当前 Scope 的审批、证据与归属检查 |
| [调度发现](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/src/powercontext/builtin/runtime/artifact_processing.py) 有容量门控、失败重试和降级/恢复滞后 | 有效画像策略接入候选发现时保留这些机制，解析失败不能伪装为关闭 |
| [OpenCode 请求头](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/integrations/opencode/plugins/powercontext/src/index.ts) 可向指定 Gateway provider 传递 Session Scope | 先以实际请求 Scope 路由，再解析继承；默认 Scope 回退不是父级查找 |
| [Desktop 连接](https://github.com/oceanbase/powercontext/blob/d896b799ab316a452e868565c228f6807818e734/desktop/ui/src/app/Overview.tsx) 支持新 HTTPS 连接的自定义 CA | CA 信任属于连接上下文，不参与 Scope 配置继承 |

对于显式共享的类型，本文替代 RFC 1468“不支持父级继承”的规则及其排除父继承方案的结论，并仅对共享配置收窄
RFC 1345 中“Parent 不授予读取能力”的约束：有效父路径、显式类型共享和当前操作授权共同允许第 8 节定义的窄消费/读取。
Parent 单独仍不授予访问权。RFC 1468 对动态关系图的顾虑由每操作快照与依赖记录解决（第 10 节），隔离顾虑由显式共享
和类型权限检查解决。普通祖先数据读取、写入、发布、Scope 身份和未接入类型维持原契约。这些均为本文提出的契约变更，
只有实现后才成为运行时行为。

## 6. 通用解析与类型接入契约

领域层输入为已确定的当前 Scope、继承类型、继承键集合与当前操作的授权上下文。输出是生效选择及来源。
类型接入需要给出稳定键、可持久化的本级状态、默认选择、整体替换规则、内容消费权限与来源版本。
首批适配 prompt、profile_policy 与 attributes；类型由服务端注册，不开放任意类型名或动态代码加载。

| 类型适配器职责 | 必须提供的契约 |
| --- | --- |
| 能力描述 | 稳定 type/key、值 schema、支持的操作与默认选择 |
| 本级读取与模式映射 | 返回 inherit 或 override；不存在、false、auto 不能混淆 |
| 值与覆盖 | 类型校验及覆盖粒度；首批均为每键整体替换，无深合并 |
| 授权 | 本级编辑、向下共享、有效值查看和内部消费的权限检查 |
| 版本与依赖 | 本级修订/版本、缺失标记、默认实现版本、失效依赖 |
| 写入与恢复跟随 | 复用领域命令、CAS、历史和副作用，不在通用层再存正文 |
| 真实消费端 | 将有效值接入执行、调度与复用；不能只实现查询 API |

```mermaid
flowchart LR
    Request[请求或后台任务] --> Binding[Binding 定位当前 Scope]
    Binding --> Auth[当前操作授权]
    Auth --> Resolver[Core 统一解析器]
    ScopeStore[(Scope 父链、共享策略、本级属性)] --> Resolver
    DomainStore[(Prompt 修订、ProfilePolicy)] --> Resolver
    Resolver --> Snapshot[有效值、来源、快照]
    Snapshot --> Prompt[内部 Prompt 消费]
    Snapshot --> Profile[画像生成与调度]
    Snapshot --> Attributes[属性查询与显式应用消费]
    Prompt --> Output[业务产物仍归当前 Scope]
    Profile --> Output
```

读取和解释来自 Core；领域写入只更新所属对象的本级定义。属性查询本身不生成制品，也不触发模型调用。

公共解析器统一负责父链遍历、共享过滤、优先级、来源、快照和缓存。新增类型只实现适配器与领域消费端，
不复制解析算法，也不新增类型专用的生效查询路径。注册新类型不会自动给已有 Scope 开启共享。

1. 先按现有 Binding/调用参数确定当前 Scope，授权当前操作。
2. 沿 Parent 读取祖先及关系/共享字段与一致性令牌，防环；不列出全部后代。
3. 对每个键先检查本级；本级缺失或 inherit 才继续检查由近及远、对该类型开启共享的祖先。
4. 私有定义跳过；inherit 继续查找，override 停止查找并返回类型定义的值。Prompt custom 选整份修订、auto 选内置；画像开关 false 同样停止查找。
5. 无可用定义时选择类型默认：Prompt 为内置，画像开关为 false，属性为不存在；记录完整依赖并冻结为本次操作快照。

权限失败、存储失败、未知内容版本不能当作“未定义”静默回退。内置能力仍受现有 supported/disabled/unsupported
状态约束；继承不能使未支持的操作变得可用。多级级联受部署级 scope_max_depth 约束，默认 5 层，同时保留防环与解析资源预算；
超深或预算不足返回明确错误，不悄悄截断父链，也不转用内置默认。

### 6.1. 父子层级配置与深度保护

新增部署级 `RuntimeConfig.scope_max_depth`，Server 配置路径为 `runtime.scope_max_depth`，默认值为 **5**。
根 Scope 深度为 1，因此默认最多读取当前节点和 4 个祖先；不是“父级之外再允许 5 层”。
该值为正整数，1 表示只允许根节点，0、负数、非整数均拒绝；需要更深层级的部署可显式调大，不提供无限深度值。
这不是可继承的 Scope 属性，普通 Scope 编辑者不能覆盖它。所有 Server 实例、后台 worker 和嵌入式 Core 使用同一配置；
变更按部署配置重启生效，滚动更新期间不得让不同限制的实例同时接收关系写入。

拟新增配置示例（实现前不属于已发布配置）：

```json
{
  "runtime": {"scope_max_depth": 5}
}
```

对应 Server 环境变量为 `POWERCONTEXT_SERVER_RUNTIME_SCOPE_MAX_DEPTH=5`。嵌入式使用方通过 RuntimeConfig
传入同一字段，由 Core 的 Scope 领域统一执行校验，不能只在 HTTP 或 UI 层限制。

| 场景 | 行为 |
| --- | --- |
| 创建子 Scope | 校验父节点深度 + 1；创建第 5 层允许，第 6 层拒绝，写入前返回 scope_depth_exceeded |
| 修改 Parent / 移动子树 | 校验新父深度 + 被移动子树高度 ≤ 上限；子树高度包含被移动节点，脱离父级时新父深度按 0 计算；不能只检查移动节点本身 |
| 并发关系变更 | 深度、防环、Parent 与版本更新在同一存储一致性边界完成；对相关关系变更串行化或重验，包括子树并发增加节点，不能依赖事务外预检 |
| 继承读取 | 所有类型使用同一父链校验，私有或无定义节点也计层数；最多读取配置允许的节点数，顶端仍有 Parent 即判超深，不继续无界读取 |
| 普通本级编辑 | Parent 未变时不扫描子树；已有超深节点仍可读取本级描述、修改本级字段并通过合法关系调整修复 |

继承查询即使命中本级覆盖，也在同一请求快照中完成有界父链校验；共享缓存内的父链校验结果可在依赖有效时复用。
`scope_depth_exceeded` 是明确的结构限制错误，不是未配置或画像关闭，不应自动重试为默认值。
错误响应携带配置上限，但不泄露无权读取的祖先标识；客户端提示调整 Parent 或由管理员提高上限。
类型发现接口在公共 limits 中返回 `scope_max_depth` 与 `root_depth=1`，供客户端解释限制；客户端预检不能替代 Core 校验。

升级及调低配置不删除、不自动拆分已有超深树，也不要求服务启动全树扫描。受影响 Scope 的继承查询和依赖该查询的操作
明确失败，已有数据、本级管理和不消费继承配置的精确 Scope 读取仍可用。管理员可先评估旧树并选择临时调大配置，
或调整关系后采用默认值；后台任务将结构错误单独报告，避免忙循环，不把它记作 generation_enabled=false。

该配置不新增数据库表或列，也不持久化每节点 depth。普通配置保存不遍历后代；关系移动才需要计算受影响子树高度，
应使用既有 Parent 查询能力在一致性边界内有界探测，发现超限即可停止。默认 5 层限制父链查询长度，不限制每层子节点数量，
也不等于最多 5 次 SQL 或固定延迟；批量属性量、授权及各领域读取仍受各自资源预算约束，需真实后端测量。
Parent 继承不扩大 Memory 检索范围；该保护解决的是操作中的配置祖先解析成本。

## 7. 存储和兼容

在 Scope 的创建、修改和读取模型中新增类型化字段 `inheritance`，首批接受以下按类型的共享策略：

```json
{
  "inheritance": {
    "prompt": {"share_with_children": true},
    "profile_policy": {"share_with_children": true},
    "attributes": {"share_with_children": true}
  }
}
```

inheritance 只记录共享行为；属性值另存 attributes，不混入共享策略。新增 Scope 未传该字段和旧记录均按 false 处理；更新时省略则保持
原设置，显式 false 关闭本级共享。prompt 设置作用于本级已有及后续新增的所有操作 Prompt，profile_policy 首期只作用于 generation_enabled，attributes 设置作用于本级已有及后续新增的属性键，开启时 UI 明确展示各类型范围。
旧子级不必回填：无本级 Prompt 即可跟随。Parent 改变后不复制定义，共享策略和 Prompt 本级覆盖跟随原节点保留。

共享策略与 Scope 其他字段一起受 version 控制，在 `pc_scopes` 增加共享策略 `inheritance_json` 与本级属性 `attributes_json`，
兼容默认值为不共享。复用现有 Scope CAS；不新增 scope_config Artifact、配置发布清单或每后代物化表。
这涉及数据库 schema 变更，实施时纳入当前公共累计迁移 `000`，不创建按 PR 编号命名的新修订；本 RFC 不注册迁移。
Scope 两个字段、ProfilePolicy generation_mode 列及数据任务共同并入已有 `000`，协调 SQLite/MySQL 脚本、schema 快照、指纹、
恢复布局与来源/profile 登记，保留冻结历史。合并结果运行 `make schema-check`、冻结基线比较及所选发布版升级验收。
`000` 变更后的开发库与恢复计划重建；发布时由发布流程执行 `make schema-freeze VERSION=X.Y.Z`，冻结为版本修订。
具体契约遵循[数据库迁移](../docs/operate/database-migrations.md)，不为本功能独立提升发布版本。

Prompt 内容继续使用现有 family 和操作键标识。新增 `powercontext.prompt.v2`，保留 auto/custom 并增加 inherit。
inherit 与 auto 的 instructions/demonstrations 必须为空，custom 沿用当前校验。旧 v1 auto 永远表示内置；
显式恢复跟随写 v2 inherit，不删除旧修订，不将 Prompt 复制到当前 Scope。来源是祖先不改变当前操作的写入归属。

旧客户端继续处理 v1；不识别 v2 时应明确报不支持，不能解释为 auto。更新 Scope 时未传 inheritance 或 attributes 不得清空对应字段。
二进制降级需验证新列和新内容版本的兼容性；业务回滚使用旧 Prompt 内容创建新修订，或关闭共享，不能承诺任意降级。

### 7.1. 画像开关的三态与旧数据

ProfilePolicy 保留现有 generation_enabled 布尔值，并增加 `generation_mode`（inherit / override）。
override 时布尔值是明确本级选择；inherit 时存储中的布尔值不参与解析。不存在策略行同样表示跟随，
整条链无定义时返回 false，不创建隐式覆盖行。

旧记录全部迁移为 override，保留 true/false 的原效果。现有系统可能为内部协调自动创建 false 行，无法可靠
区分其历史意图，因此也保留为 override；页面提供显式“恢复跟随”，不按 false 猜测用户意图。升级后新建内部
协调行使用 inherit，不能因为手动写画像或创建游标而意外屏蔽父设置。旧客户端 PUT 仅提供 generation_enabled
时映射为 override；新客户端恢复跟随只传 generation_mode=inherit，不同时提交布尔值。

沿用 ProfilePolicy.version 做 CAS，mode 与值原子更新；activation_mode、pending_candidate_id、处理游标均保持本级。
现有策略 GET/PUT 响应描述本级行：generation_enabled 是存储中的本级布尔值，generation_mode 表明它是否参与解析；
inherit 模式下该布尔值不是有效开关。无行时 GET 固定保留 404，含义为“无本级策略”，不能解释为“画像关闭”；
创建仍使用 expected_version=0。读取不伪造 version、updated_at，也不创建行。统一生效接口返回有效开关及来源，
无需本级行存在。旧客户端读后再写会建立明确覆盖，UI 应提示该含义。策略存储新增 mode 列，与 Scope 字段变更纳入
同一个逻辑迁移，并验证旧请求、序列化及持久化读回。

### 7.2. Scope 属性存储与写入契约

`attributes` 为应用定义的键到 JSON 值的映射；键为非空、大小写敏感的字符串，按完整键精确匹配，
不沿用标签的 casefold 规则，也不把点号或等号解释为路径。值可以是 JSON 标量、数组或对象；同键整体替换，
不深合并、不拼接数组。null 是合法显式覆盖，不是删除标记。JSON 重复键在接受写入前拒绝，避免解析器选择不同值。
沿用请求大小与资源预算约束；不预设行业字段或要求注册每个业务属性键。

创建 Scope 未提供 attributes 时为 `{}`。更新时省略整个 attributes 字段表示保持现值；提供映射则在 Scope CAS
保护下整体替换本级映射。客户端先读取本级映射与 version，再修改需要的键；从映射移除键即恢复跟随，`{}` 表示
清除所有本级覆盖。不得把统一查询的生效集合直接保存成本级属性。共享设置与属性可以在同一次 Scope 更新中原子保存；
不影响既有字段各自的更新语义。版本冲突拒绝写入并保留草稿，不能用祖先版本提交子级更新。

```json
{
  "inheritance": {"attributes": {"share_with_children": true}},
  "attributes": {"语言": "中文", "业务线": "客服"}
}
```

上例是 Scope 写入的新增字段片段，完整请求仍携带既有必需字段和并发版本。子级本级 attributes 只需保存
`{"语言":"英文"}`；不保存从父级得到的业务线。

| 存储对象 | 变更 | 旧数据与归属 |
| --- | --- | --- |
| pc_scopes | 新增 inheritance_json、attributes_json | 旧记录默认不共享、属性为空；只存本级定义，复用 Scope.version |
| 现有 ProfilePolicy 存储 | 新增 generation_mode | generation_enabled 已存在；旧行迁移为 override |
| 现有 Prompt Artifact 存储 | 支持 powercontext.prompt.v2 | 不新增 Prompt 表；保留历史 v1 内容与修订 |
| pc_artifact_tags | 无 schema 变更 | 标签仍为字符串；key=value 不获得键唯一性或结构化属性语义 |
| Source metadata | 无变更 | 保持各 Source 原有领域用途，不参与父链解析 |

不新增属性表、每后代生效表或 Scope 到制品的属性同步任务。应用如显式把属性映射为 `key=value` 标签，
必须把它作为一次制品标签写入处理，遵循现有标签规范和授权；它表示写入时的选择，父属性以后变化不会自动更新历史标签。
不从已有标签、Source metadata、Scope title/summary 猜测或回填属性。归档保存本级属性和共享设置，不能保存生效值冒充本级。

统一查询指定 key 时逐键解析；合法但全链不存在的键返回 `present=false`。不传 key 时，枚举本级以及对 attributes
开启共享的祖先本级键集合，按同一快照逐键解析并按键稳定排序。私有祖先的键不进入集合；无定义返回空 items。
全量读取成本与父链上属性总量相关，受响应和解析预算约束；超出预算明确报错并提示指定键查询，不静默截断。
新增类型若采用动态键，必须声明键校验、枚举与预算契约，不能假定所有键都在类型注册时已知。

属性来源 version 使用选中 Scope 的 version，object_ref 为 null；这只是读取时的来源版本，并不新增历史属性修订库。
操作快照冻结所消费的值和来源，历史操作不能靠读取当前 Scope 重建旧值。快照摘要比较相关键的语义状态，
不因其他属性或 title 修改而失效；涉及值的内部快照沿用消费端的内容保护，普通日志和公开摘要不记录属性值。

## 8. 授权与关系变更

Scope 属性本级读写分别沿用 `scope.read` / `scope.admin`；读取继承属性要求当前 Scope 的读取权限及有效共享路径，不要求授予祖先通用读取权。共享整个 attributes 类型意味着其中所有本级属性键可被后代按规则消费，编辑器应明确其受众；首期不增加逐键 ACL。属性名和值不能改变服务端授权判定。

沿用已有角色及操作权限。Prompt 正文和画像策略编辑各自保留现有写入检查；改变共享设置使用当前 Scope 的 `scope.admin`。
管理权不自动带来正文读取权；共享界面仅展示调用者有权读取的正文。第一次开启可以改变既有 Prompt 的受众，
因此是明确的管理操作；开启后正文编辑不再额外审批，也不创建逐子级 AccessBinding。

拟新增的消费规则是：当前操作已在子 Scope 获得授权，祖先对请求类型开启共享，且有效 Parent 路径连接两者，
该操作即可消费选中的祖先定义。Prompt 继续检查适用的 `prompt.use`；画像开关继承不授予生成、数据读取或审核权限；不授予祖先 `scope.read` 或通用 `artifact.read`。
有效值明文查看使用该类型在当前 Scope 的对应读取权限与同一共享路径检查；不能借来源元数据枚举其他父数据。
外部 PDP 必须实现等价的窄规则，不支持时明确报能力不支持，不能用宽泛父 Scope 权限临时替代。

共享 Prompt 可能被后代的有权用户和模型看到，不能作为秘密保存。修改或关闭共享、删除/恢复相关设置、
通用存储写入都需要相同领域检查。角色和工具权限不继承，提示词也不能绕过真实的数据或执行授权。

Parent 影响共享受众。强制授权模式下，带父节点创建需要原有创建权限以及目标父节点的 `scope.admin`；
移动已有节点需要移动节点及新父节点的 `scope.admin`。不复用用于 Handoff viewer/receiver 委托的 `scope.delegate`。
只在建立非空父关系或父节点相对存储值发生变化时检查目标接入权限。全量替换请求携带未变化的父节点不新增父权限要求；
脱离成为根节点只需移动节点的管理权限。所有支持的写入入口在所属领域边界执行同一检查。已有关系继续有效，
不逐子级重新审批；首次共享按第 2 节说明既有受众。并发移动在存储边界保持防环和版本一致性。已有隔离边界继续适用，
独立根树不等于完整数据隔离；本地受信 SDK 不需为了继承引入业务认证流程。

## 9. Binding、数据读取与执行路径

| 现有机制 | 继承接入后的规则 |
| --- | --- |
| ScopeBinding | 保留 explicit → 首个匹配 durable key → 可选 default；先定位当前 Scope，再解析 Prompt，不改路由 |
| AccessBinding | 精确资源授权保持原义，不沿 Parent 自动复制 |
| Context References | 仍是直接、非传递的数据引用，不作为第二父节点或 Prompt 多重继承来源 |
| Context reuse Binding | 保留身份和有效期检查；依赖 Prompt 的路径增加选择快照校验，token 不等于授权 |
| Profile、Capture 和生成结果 | 仍写入当前 Scope；祖先 Prompt 不是祖先数据读取许可，也不是用户事实证据 |

宿主的 session、workspace、linked worktree 主检出等候选键可能解析到同一个 Scope；这只决定当前 Scope，
不会自动创建 Parent 关系。多个工作区命中同一 Scope 时共享同一份本级定义，不存在互相覆盖的父子语义；
需要子级独立配置时显式建立不同 Scope 和 Parent，再绑定到各工作区，保留原有候选顺序与会话绑定行为。

Binding 和创建幂等键仍是部署级标识；集成需要为相同外部 ID 提供可信命名空间。身份或目标不明确时，要求
隔离的集成不能靠回退部署级 default 获得正确性。这些路由问题不由 Prompt 继承解决。

OpenCode 在关闭插件召回并设置 `POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER` 时，会向匹配的 provider 发送
Session Scope 的 `X-PowerContext-Scope-ID`。未配置此 provider、解析失败或 ID 不符合请求头语法时，现有插件
不发送该头，Gateway 使用 `PC_GATEWAY_DEFAULT_SCOPE`。继承从 Gateway 实际选择的 Scope 开始，不能把此回退解释为
Session Scope 的父级选择，也不能假设工具与模型调用一定落在同一 Scope。要求精确隔离的集成须在路由层验证目标一致性；
本提案不修改既有回退行为。请求头是目标选择，不是调用者身份；Gateway 的 Core 服务身份仍需具备目标 Scope 权限，
配置继承不提供独立的终端用户身份隔离。

所有内部操作和后台任务通过同一个 PromptService 解析，后台任务保留原有可信执行身份，不能伪造交互用户权限。
首期不向 Prepare Context 添加助手说明块，不扩展外部宿主 system prompt 协议，不要求 Gateway 理解继承。
Gateway 继续执行 Core 决策与原有双阶段、字节精确的协议；不能把操作 Prompt 转为面向用户模型的额外注入内容。

### 9.1. 画像实际执行与调度

Dashboard Source-consumption 面板必须通过有效解析获得开关，不能因本级策略行缺失或为 false 显示画像关闭。
本级 activation_mode、pending candidate 和游标分别展示；读取不物化策略行。现有
`GET /v1/scopes/{scope_id}/processing-status?family=profile` 与 Artifact-processing 界面展示被动读取的进度和执行器证据，
不是策略开关：继承 true 不证明 worker 正在运行，pending/idle 也不证明是否开启。若在这些证据旁展示开关说明，
使用统一生效接口，不改写观测状态及其授权、时效契约。
启动补偿 `SourceProcessingPendingProvider.reconcile` 和自动准入 `enabled_profile_scopes` 同样包含本级 true 过滤，
必须接入有效解析并保留 fence 与分页预算。

ProfileService 的生成入口、自动调度、Dream、复用和结果提交都必须使用有效 generation_enabled；只修改 GET
展示不算接入。现有后台选择会过滤本级 generation_enabled=true，必须替换该条件，否则跟随开启但没有本级 true
记录的 Scope 永远不会被处理。后台按已有可处理 Source/任务候选分页枚举，再批量解析有效开关；父级变更不逐个
写入后代，已有积压在下一次完整调度遍历发现，新增输入走现有任务入口。记录遍历周期与延迟，不能承诺一次 tick
覆盖所有后代；服务端 profile 调度关闭时，继承 true 不会自动启动调度。

有效策略解析必须保留 Supervisor 的容量门控、分页预算、发现失败重试、降级/恢复滞后及领导权 fence。
解析或存储错误走已有失败处理，不能转换成 false 后把候选当作关闭而跳过，也不能因一轮发现失败改变画像策略。
发现健康状态与有效开关分别展示；恢复期间继续遵守既有调度节奏，不新增绕过预算的全树扫描或紧密重试。

调度后和结果提交前重验有效策略与依赖版本；关闭、撤权或父链变化导致快照失效时，不提交过期自动生成结果，
按现有冲突/禁用语义结束或重新调度。已发出的模型请求无法收回。pending candidate 不自动删除、不沿父链共享；
原有审核/手动编辑规则继续生效，generation_enabled=false 不自动删除已有画像或禁止正常手动维护。

### 9.2. 桌面端、团队空间与共享资源

[Desktop RFC 1455](1455-desktop-control-center.md) 区分认证团队 Server、精确选中的 Scope 和单独获授权的共享资源。
配置继承是另一项范围明确的能力：在同一部署的 Parent 树内复用共享定义。选择已保存的连接或空间不建立 Parent 关系，
不同部署中相同的 Scope ID 也不连接两棵树。本文为桌面端契约增加第 8 节的共享配置例外；Parent 仍不共享 Context、
不发布 Artifact，也不传递权限。

例如，团队 Scope 可以向员工 Scope 共享 `profile.generate` 和画像生成开关；各员工根据获授权的输入生成自己的画像。
团队记忆仍属于团队 Scope，用户通过获授权的空间选择，或另有支持的显式共享/引用路径访问。跟随团队配置不会复制
这些记忆，也不会把它们加入员工的搜索结果。某个精确共享项的授权，不意味着有权读取其所在 Scope 的配置或枚举祖先。

桌面端的继承查看与编辑遵循以下契约：

| 关注点 | 必须满足的行为 |
| --- | --- |
| 连接与缓存身份 | 有效值缓存、游标、草稿和待返回响应绑定已验证的 endpoint/deployment 身份、Principal/凭据代次、活动连接代次、精确 Scope 及请求的 type/key。单独的 scope_id 或已保存 profile ID 不够。身份切换清除私有视图并丢弃迟到响应；临时断线仅在验证原上下文后恢复。客户端身份键不能替代 Server 的快照及授权检查。 |
| 草稿与已提交写入 | 展示目标服务和空间。取消切换时保留未提交草稿；确认丢弃后才切换。已提交写入及不确定结果保留原目标和本级 CAS 版本，不自动改投或重放到新空间。本地恢复草稿明确标注，与新上下文中获授权的 Server 内容分开。 |
| 空间选择与统计 | 已验证服务没有可访问的默认 Scope 时，引导用户明确选择获授权的 Scope，不静默选择父节点、其他连接或部署级回退。配置继承不扩大精确 Scope 的 Memory 列表、搜索结果、库存或用量统计范围。 |
| 来源与访问权 | 展示“跟随空间……”及选中的配置修订，精确标识逐步展开。配置来源与记忆或画像生成使用的 Source 证据分开展示。继承配置读取不授予父目录或通用 Artifact 读取权；共享项独立授权。共享或访问权撤销后清除缓存的继承正文及来源，不能通过界面继续暴露历史内容。 |
| 能力发现 | 通过 Server 公布的能力以及统一继承类型/生效接口识别支持情况。旧服务缺少接口表示不支持，不能解释成继承链为空或静默使用内置值。区分“不支持继承”和“已登记操作暂停执行，但有权配置仍可读”；Desktop 不在本地重做祖先解析或合并规则。 |

Desktop 的自定义 CA 仅作用于所属连接，并继续验证服务主机名；它不是可继承类型，也不向父子 Scope 或其他连接传播。
连接信任设置变化时重新验证服务身份与能力，不能仅因 endpoint 和 scope_id 相同就继续复用旧连接的有效配置响应。
Memory 详情保留精确 Artifact 引用与数据来源，统计保留精确 Scope ID；新增配置来源展示沿用这些身份边界，不能将
显示名称或经过裁剪的 ID 当作解析键。

这些边界对应[连接失效 #2937](https://github.com/oceanbase/powercontext/issues/2937)、
[能力发现 #2938](https://github.com/oceanbase/powercontext/issues/2938)、
[服务身份 #2945](https://github.com/oceanbase/powercontext/issues/2945)、
[切换草稿 #2946](https://github.com/oceanbase/powercontext/issues/2946)、
[写入恢复 #2949](https://github.com/oceanbase/powercontext/issues/2949)、
[空间选择 #2950](https://github.com/oceanbase/powercontext/issues/2950)、
[精确来源 #2951](https://github.com/oceanbase/powercontext/issues/2951) 和
[统计范围 #2952](https://github.com/oceanbase/powercontext/issues/2952)。这些是接入必须满足的行为，不表示上述 issue 或本功能已经实现。

RFC 1455 的桌面端首期范围尚未承诺专门的 Prompt 管理。继承首期使用前述现有 Dashboard 编辑器及领域 API，
不以完整桌面继承编辑器为前置条件。Desktop 接入时通过支持的原生操作边界使用相同的发现/生效查询和领域写入，
按需更新生成的 HTTP/IPC 契约；不新增第二套解析器、不绕过原生凭据处理，也不把“向子空间共享配置”显示成“共享团队记忆”。
共用静态 Bearer 仍是一个服务身份；配置继承不创建独立员工身份或团队成员体系。

### 9.3. 生成 Prompt 与自动审批

现有 `experience_auto_approve_scopes` 和 `skill_auto_approve_scopes` 是 Runtime 的部署配置，按精确 Scope ID
匹配，默认空列表；并非 Scope 上已持久化的通用审批策略。首期不将其注册为继承类型，也不沿 Parent 扩展匹配范围。
画像 `generation_enabled`、Profile 的本级 activation_mode 与 Experience/Skill 自动审批是不同控制，不互相启用。

当前自动审批可覆盖显式生成或定时孵化的新 Experience，以及由 Experience 生成的新 Skill；替换、手工提案、Dream、
导入、直接基于 Source 生成的 Skill 和已有待审候选不因此自动批准。访问控制启用时继续使用可信后台审批身份，
检查当前 Scope 的 `scope.review`、证据读取和事务内归属；不能因继承 Prompt 而借用父级的审批身份、权限或产物所有者。
权限或归属确认失败时保留现有待审语义，不能通过继承绕开它。

生成入口实际可能返回 pending、approved 或 no_op；客户端保留实际状态与 `auto_approved_by`，不能统一显示为“待人工审核”。
父级共享 `experience.generate`、`experience.incubate` 或 `skill.generate` 后，已独立获准自动审批的跟随子级可能
直接发布受该 Prompt 影响的新 Artifact。因此影响说明须覆盖生成与后续自动发布，不能宣称共享 Prompt 只影响待审草稿；
未配置自动审批的子级仍保持原审批流程，不要求新增逐子级发布审批。历史候选及已发布版本不因父 Prompt 修改而重审或重写，
Skill 导出、安装和执行仍是显式操作。

## 10. 快照、缓存与规模

一次操作冻结所需类型的选择，重试沿用同一快照（画像提交前的策略复验见上节）；父更新后，新操作读取新版本，
已开始的操作不在中途换 Prompt。快照记录当前 Scope、遍历节点身份及 `parent_scope_id`、所请求类型的共享设置、
查找过程中相关 Prompt head、ProfilePolicy version/mode 与所请求属性键的本级值/缺失状态、选中修订及操作 definition/builtin 版本。
全量属性查询还记录参与枚举的键集合，以检测新增或删除的键；只查询指定键时，其他属性变化不改变摘要。
只有查找实际使用的依赖参与比较；只记录胜出定义无法检测中间新增覆盖。

Scope.version 继续承担写入 CAS 和读取一致性校验，不作为继承语义依赖。版本变化时重读并比较相关父关系、共享字段和实际请求的属性依赖；
仅修改 title、summary 或 external_references 不得改变选择摘要，也不得丢弃已完成的画像生成。
画像提交前在当前授权下重新解析，比较选中来源/修订、途经中间状态及共享/关系依赖，不能仅因 Scope 原始版本变化拒绝提交。
真实依赖变化按第 9.1 节的冲突/禁用语义处理，无需新增全树版本表。

以一致性读取事务或读取后复验构造快照；争用时有限重试后报可重试错误。缓存使用完整语义依赖；跨进程校验存储一致性令牌，变化时重读后比较语义依赖，
通知只能加速失效。普通配置保存只写本级，无需扫描全部后代；Parent 变更的子树深度校验见第 6.1 节。解析成本与链深和请求键数相关，默认父链最多 5 个节点。
首期不引入全树 epoch 协调表，实测后再决定优化，影响预览统计不能阻塞普通保存。

新操作与复用前重新检查共享和访问权。取消共享后缓存不能继续选旧祖先；撤销访问后不能靠旧 token 消费。
已经发往模型的字节不能收回；后续模型调用和有相应授权检查的输出释放点重验权限。历史来源保留原修订，
不得按当前父链重解释过去的选择。受引用的历史修订保留或明确标记不可回放，不能静默换成最新正文。

### 10.1. 诊断记录与公开回执

内置 Server 已独立保存 prepare 的 query、候选文本和最终正文，公开 Receipt 和普通日志仍不含正文。
本提案不改变该采集契约，不以“日志无正文”声称所有诊断都无正文，也不把历史诊断用作继承缓存。
不将祖先 Prompt 正文或继承画像配置自动复制进 prepare 诊断；来源解释使用统一继承接口和修订身份。
如诊断视图展示新增来源信息，须使用该类型当前的授权与共享路径检查，不能仅凭子 Scope 的诊断读取权
读取祖先原始 Artifact。关闭共享或撤权后，历史记录中潜在的配置正文同样不能成为旁路；原有查询/候选/最终正文
继续遵循诊断自身的读取权限。祖先配置引用不得扩展 prepare 的数据读取 Scope 集合。

## 11. 统一接口与领域写入

| 接口或结构 | 契约 |
| --- | --- |
| Scope create/update/read 的 inheritance | 按类型管理共享策略，沿用 Scope version；省略的类型保持原值，未知类型拒绝 |
| Scope create/update/read 的 attributes | 创建接口及 `/v1/scopes/{scope_id}` 读写只传本级属性；省略保持，传入完整映射替换，删除本级键恢复跟随；与 inheritance 共用 Scope version |
| `GET /v1/inheritance/types` | 返回调用方可用的类型、键/键规则、值 schema、默认选择及领域编辑/恢复跟随方式，不含 Scope 内容；公共 limits 返回 scope_max_depth 与 root_depth=1 |
| `GET /v1/scopes/{scope_id}/inheritance/effective` | 统一生效查询；必传 type，key 可重复以批量选择该类型的键；未传 key 时，Prompt/画像策略返回全部已登记键，attributes 返回本级与共享祖先的有效属性键并集；一致性与预算见第 7.2 节 |
| 现有 Prompt CRUD | custom/auto 映射 override，v2 inherit 映射跟随；仍存原 Prompt Artifact |
| 现有 ProfilePolicy GET/PUT | 增加 generation_mode；布尔 true/false 映射 override，inherit 恢复跟随，沿用策略 version |
| Dashboard / SDK | 所有类型使用一致的跟随/覆盖交互，值编辑控件由类型 schema 决定；版本由客户端自动携带 |

统一返回信封如下；value 的内容由类型决定，Prompt 包含其领域选择 auto/custom 及可读正文，画像开关是布尔值，属性是 JSON 值。local/effective 的 present 区分缺失与显式 null。
所有实际值都在授权后返回，快照摘要不含正文，local.mode 始终只使用 inherit/override：

```json
{
  "scope_id": "scp_child",
  "type": "profile_policy",
  "snapshot_digest": "sha256:example",
  "items": [{
    "key": "generation_enabled",
    "capability": {"status": "supported", "reason": null},
    "local": {"mode": "inherit", "present": false, "value": null, "version": null},
    "effective": {
      "present": true,
      "value": true,
      "source": {"kind": "ancestor", "scope_id": "scp_parent", "version": 7, "object_ref": null}
    }
  }]
}
```

local.value=null 与 version=null 在本例表示没有本级策略行；存在 inherit 行时返回其版本。显式关闭返回
local.mode=override、local.value=false。source.kind 为 local/ancestor/default；default 的 scope_id 为 null，
version 标识产品默认版本。Prompt 的 object_ref 返回实际 Artifact 标识与修订，version 为相应修订；ProfilePolicy
使用策略 version。由祖先 auto 选内置时 source 仍指祖先，value 标记 auto 并携带 builtin_version，不能丢掉停止查找的来源。

属性沿用同一信封，例如查询 `type=attributes&key=language`，父级共享 language，子级没有本级值：

```json
{
  "scope_id": "scp_child",
  "type": "attributes",
  "snapshot_digest": "sha256:example",
  "items": [
    {
      "key": "language",
      "capability": {
        "status": "supported",
        "reason": null
      },
      "local": {
        "mode": "inherit",
        "present": false,
        "value": null,
        "version": 3
      },
      "effective": {
        "present": true,
        "value": "zh-CN",
        "source": {
          "kind": "ancestor",
          "scope_id": "scp_parent",
          "version": 7,
          "object_ref": null
        }
      }
    }
  ]
}
```

local.present 表示是否存在本级覆盖值，inherit 时为 false，即使存储中有显式 inherit 行；version 仍可标识该行。
属性的 local.version 使用当前 Scope.version，包括本级缺失时，便于本级 CAS。其他类型继续使用自身版本规则。
下面这类祖先命中不创建本级覆盖。合法属性键全链不存在时，effective 为 present=false、value=null、source.kind=default；
显式 null 则 present=true 且 source 指向实际定义。不可读取的内容仍通过能力状态/原因区分，不能解释成显式 null。

每项增加 capability.status（supported/disabled/unsupported）与 capability.reason，用于区分配置选择和当前执行能力。
未知 type、固定键类型的未知 key 或不合法的属性键返回明确参数错误；合法但不存在的属性键返回 present=false；已登记但 disabled/unsupported 的类型或键仍可返回有权读取的本级选择、来源与
可读取的生效值；正文不可获得时 value 为 null 并带原因，不伪造内置正文，也不转选其他祖先。执行入口再按能力状态
拒绝实际运行，查询本身不因暂停执行而失败。无本级定义是正常继承，
不报未找到。调用者无权读取则拒绝，不能跳过该项伪装默认；批量查询在同一快照内完成，任一项失败则整次失败。
不返回其他类型的私有内容，也不接受客户端提交祖先列表。元数据发现只描述能力，不授予使用权。

统一的是状态、查询信封与操作语义，不是通用正文写入接口。编辑和恢复跟随仍委派已有领域接口，确保验证、
CAS 和副作用只有一份实现。原有独立 Scope/策略/Prompt 保存分别原子化，不承诺跨对象事务。实现须同步 OpenAPI、
生成代码、Python 与实际暴露的 MCP 表面；上述新路径不是当前已发布 API，也不保留独立 prompts/effective 路径。
归档/导入导出需保存本级模式、值、共享策略与版本身份，不把生效结果当作本级覆盖。


## 12. 验收与实施顺序

| 场景 | 应验证的结果 |
| --- | --- |
| 根共享、子覆盖、孙跟随，多个操作键 | 最近共享定义优先，不同键独立；恢复跟随保留历史 |
| 中间节点仅本级 | 跳过本级定义，继续使用更远共享祖先；本节点行为不变 |
| v1 auto/custom 与 v2 inherit | 旧含义不变；auto 截止查找；未知版本不静默降级 |
| 旧树升级、首次开启共享 | 升级不公开内容；开启后无本级定义的后代直接跟随 |
| 子级使用父 Prompt | 可以完成已授权操作；不能读取父 Source、Memory、Profile 或兄弟内容 |
| 画像开关跟随/true/false、旧 false 记录 | 未设置继承，明确 false 截止；升级不猜测历史意图，内部新建行不屏蔽继承 |
| 父开启、无本级策略行、有积压 Source | 调度遍历可发现并生成；不依赖本级 true 过滤，父更新不逐后代写入 |
| 生成过程中父关闭/移动/撤权 | 提交前复验，不提交过期自动生成结果，不删除已有画像 |
| 已有 Prompt 编辑器、disabled 能力、继承来源 | 可查看并恢复跟随；本级 ETag 不与祖先混用；冲突/导航保留正确 Scope 的草稿，复制保留 demonstrations |
| 多工作区命中同一 Scope、显式子 Scope | 前者只有一份本级定义，后者才应用父链；不把主检出 fallback 视为继承 |
| 历史诊断、来源查询、关闭共享 | 诊断不绕过祖先授权；新增来源不扩大数据读取集 |
| 类型发现、统一查询、领域写入 | 三类型信封一致，固定类型未知键报错，动态属性缺失与 null 分开，权限不旁路，读回保留本级模式 |
| `profile.generate` 继承 | 生成规则来自祖先，输入和产物仍符合当前 Scope 的原授权与归属 |
| 通用写入、父链移动、外部 PDP | 不绕过共享管理与接入授权；不支持的能力明确报错 |
| 并发保存、移动、新增覆盖、多进程与重启 | 完整快照、正确失效、无混合版本；重试选择稳定 |
| 撤权、关闭共享、reuse | 不靠缓存和旧 token 恢复访问，历史来源不被改写 |
| 画像生成期间修改祖先 title/summary | 重读保证一致性；继承依赖未变则提交结果，不重复模型调用 |
| 旧子节点、首次共享、创建/移动/父节点未变的更新 | 展示共享受众；仅新接入检查目标父管理权；子级普通元数据编辑仍可用 |
| 无本级策略行且继承 true | 旧 GET 保留 404；统一生效查询和 Source-consumption 显示开启；被动处理证据独立保留；读取不建行 |
| Desktop 切换服务/Principal 时仍有生效查询或写入未完成 | 不跨上下文复用缓存/响应；草稿及不确定写入保留原目标，不自动重放 |
| 不同部署的相同 scope_id；无可访问默认 Scope | 不跨部署继承，不隐式选择父节点；明确选择获授权的精确 Scope |
| 团队配置、员工私有记忆、精确共享项 | 继承规则不扩大 Memory/统计范围或父目录读取权；配置来源与数据证据分开 |
| Desktop 连接旧 Server 或操作暂停执行 | 明确不支持继承；暂停执行仍保留有权配置查看；不增加客户端回退解析器 |
| 父共享生成 Prompt，只有部分精确 Scope 配置自动审批 | Prompt 可继承，审批名单不扩展；分别保留 pending/approved/no_op、审批身份与当前 Scope 归属 |
| 继承画像开启时发现失败、恢复或领导权切换 | 不把错误写成关闭；保留容量/分页预算、降级恢复和 fence，不忙循环 |
| OpenCode Session 请求头缺失或 ID 不支持 | 按实际 Gateway Scope 解释配置来源，不假装与工具 Scope 一致，不把默认回退当父链 |
| Desktop 连接 CA 变化、精确 ID 与来源展示 | 信任不继承，重新验证连接；配置来源不替代 Memory 的精确证据或统计范围 |
| 属性同键覆盖、不同键保留、恢复跟随 | 语言覆盖后业务线仍继承；删除本级键恢复父值，无父值则不存在 |
| null/false/0/空值、对象/数组值 | 均为显式覆盖，同键整体替换；不深合并、不把 null 当删除 |
| 属性全量读取、缺失键、私有祖先 | 有效键并集不泄露私有键；缺失与 null 分开；超预算明确失败，无静默截断 |
| 属性写入省略/完整映射/空映射、旧客户端、并发 | 分别保持/替换/恢复全部跟随；版本冲突拒绝；旧客户端不清空新增字段 |
| 属性来源、快照和无关字段修改 | 消费值冻结，新增中间覆盖可检测；无关属性键变化不失效指定键查询；不假称有属性历史版本库 |
| Scope 属性与 Source/制品标签 | 不自动映射或回填，父属性变更不改写历史 tag，不授予访问权 |
| 深度默认 5、根为 1、上限可配置 | 第 5 层创建成功，第 6 层拒绝；配置 1 只允许根；非法配置拒绝 |
| 子树移动、并发添加或移动节点 | 按整个子树最深节点校验，事务内防止竞态；拒绝后关系不变 |
| 旧超深树、调低配置、本级覆盖 | 不自动拆树；继承读取一致报 scope_depth_exceeded，不回退；本级管理和合法修复仍可用 |
| 私有祖先、全部本级覆盖、类型发现 | 私有节点仍计深度，本级覆盖不绕过父链保护；发现接口返回实际上限 |
| 十万后代与配置范围内的深链 | 普通配置保存无逐后代写入；单独测量关系移动、真实后端读取量、延迟及资源预算失败行为 |
| 真实内部操作执行 | 最终模型调用使用选定 Prompt，不只验证 resolver 返回值；无 Provider 时明确标注未完成该项 |

先实现共享策略和迁移、通用父链选择及窄授权，再接入 Prompt v2/PromptService、ProfilePolicy 三态与实际调度、Scope 属性读写与解析、统一有效读取和界面。
这三类共同组成首个闭环；属性以 Scope 编辑和生效查询作为首期消费入口，不假设自动模型消费。运行现有 Scope、Prompt、授权测试，再补上述跨组件回归；
真实数据库升级、多进程与真实模型执行分别报告，mock 不能替代。日志不记录 Prompt 正文或输入输出，
仅记录允许的操作元数据；详细来源通过受授权接口展示。文档校验不代表继承功能已实现。

### 12.1. 影响范围与发布边界

| 范围 | 直接变更与影响边界 |
| --- | --- |
| 部署配置 | 新增 runtime.scope_max_depth，默认 5；Server、后台任务与嵌入式 Core 一致；不增加数据库字段 |
| 持久化 | 两个 Scope 列、一个 ProfilePolicy 列及 Prompt v2 内容；统一累计迁移 000，不新增表，不复制后代数据 |
| 公共契约 | 两个新 GET 接口；扩展 Scope create/update/read 与 ProfilePolicy GET/PUT、Prompt 内容 schema；同步 OpenAPI、生成代码、SDK 与实际提供的 MCP/界面 |
| Core | 统一解析器、窄授权、快照和缓存；Prompt 消费、Profile 实际生成/调度以及属性查询接入；Binding 仍只定位当前 Scope |
| 父级修改 | 影响经过该共享定义且未覆盖该键的后代新操作；共享开关和 Parent 变化可能改变整个子树的选择，不限制为直接子级 |
| 数据与发布 | 不回写历史 Source、画像、记忆或制品标签；新生成内容可能受继承 Prompt 影响，自动审批后发布的影响见第 9.3 节 |
| 客户端 | 展示本级/生效/来源、覆盖与恢复跟随；缓存绑定服务、身份、Scope；不另建客户端继承算法 |
| 保持不变 | Gateway 的两阶段执行、角色与工具授权、数据检索范围、Source metadata 和制品 tag 存储均不因属性继承扩展 |

默认不共享使升级本身不会公开父级定义；首次开启共享是实际行为变化。关闭共享会让跟随者重新解析更远祖先或默认，
不是清除历史结果，也不影响已有本级覆盖。属性只影响显式消费该键的应用，不能将整个 Scope 的所有行为计为自动受影响。

# Drawbacks

动态祖先读取增加成本，共享 Prompt 的修改可能影响很多后代，需在编辑器清楚展示受众。完整 Prompt 覆盖
不会自动吸收父文本的局部修改。v2 内容和 Scope 存储字段需要明确升级兼容。首期不会解决外部助手话术复用，
也不会自动共享记忆或技能；这些是不同对象的消费契约，不能用一个递归读取操作替代。

# Rationale and alternatives

| 方案 | 判断 |
| --- | --- |
| 统一继承框架 + Prompt、画像开关、Scope 属性 | 推荐：现有操作配置复用原存储，新增属性只扩展 Scope，三类共用解析与生效查询 |
| 为 Scope、Source、制品同时新建通用属性体系 | 不纳入首期；Source metadata 和制品标签保持原语义，不新增属性表或同步链路 |
| 任意父对象按字段深合并 | 不采用；破坏事实、对象身份与授权边界，缺少统一覆盖键 |
| 复制 Prompt 到每个后代 | 不采用；写放大，难以区分本级覆盖与继承 |
| 显式发布、逐键授权、锁定和新角色 | 首期不做；共享一次后正常保存即可 |
| Context References 多重继承或客户端合并 | 不采用；前者混淆数据引用，后者让消费端语义不一致 |

类似 Java 的部分是单父链和就近覆盖；不同之处是继承对象需显式接入、来源有修订、消费有动态授权。
不能把“继承父类所有成员”直接套用到 Scope 的所有数据上。

# Unresolved questions

实现前需确定统一接口的响应字段与现有 API 命名对齐、各支持后端的迁移实现，以及性能验收目标。
这些不改变首批接入操作 Prompt、画像生成开关和 Scope 属性的范围。任何新增可继承类型都需单独说明覆盖键、缺失/禁用语义、数据归属、
权限和真实消费端，不能仅凭通用机制存在就声明支持。

# Future possibilities

后续可以评估 Skill/Experience 的显式模板复用；它们可能更适合引用或复制，而不是隐式继承。
助手系统提示词、Source/制品的通用属性、偏好和 Scope 标签若成为独立产品需求，应先定义各自对象与消费契约，再考虑接入。
不为未来扩展预先增加用户必须配置的选项或限制。
