---
title: RFC 1417：Topic Memory 主题记忆
description: Topic Memory 的设计提案，从 Source 日志增量生成主题记忆，约束后台处理，并先召回摘要再按需展开详情。
---

- RFC ID: 1417
- Proposal Name: `topic_memory`
- Start Date: 2026-09-01
- RFC PR: [oceanbase/powercontext#1417](https://github.com/oceanbase/powercontext/pull/1417)
- Related RFCs: [RFC 0014](0014_memory_layer_design.md)、[RFC 0019](0019_local_source_memory_runtime.md)、
  [RFC 0051](0051_experience_skill_artifact_families.md)、[RFC 0080](0080_memory_search_reranking.md) 和
  [RFC 0081](0081_end_to_end_evaluation_architecture.md)

# Summary

本 RFC 为 PowerContext 增加 `topic-memory` Artifact Family。一个 Topic Memory Artifact 表示一个长期主题，
包含标题、概要和详细正文。标题、概要与正文都参与检索；自动召回只返回标题、概要、可选正文片段和精确
ArtifactRef，Agent 判断有必要时再读取完整正文，从而实现渐进式披露。

Topic Memory 从每个 Scope 的不可变 Source Journal 中增量生成。处理器先从有界 Source Window 生成轻量
Probe，检索当前 Topic Heads，再根据上下文大小选择全局直接演进、按 Work Item 演进或临时 Topic 降级路径。
新建结果会在发布前进行第二次历史检索和相关组协调。最终只执行 CREATE、UPDATE 或 NOOP；模型只提供
`title`、`summary`、`detail` 和 `evidence_ids`，目标 Revision、Artifact identity、操作类型与发布状态全部
由服务端控制。

生成、检索、协调、chunking，以及向量部署中的 Embedding 在后台 Worker 中完成。通用的
`ArtifactProcessingSupervisor` 使用持久化 Pending dirty set 发现待处理 Scope，使用独立 Source Cursor 保存
完成进度，并通过 Supervisor fencing、Cursor CAS 和 Artifact Head CAS 防止多副本、重复 Worker 或迟到 Worker
提交过期结果。新 Revision 只有在当前部署启用的全部检索通道准备完成后，才在一个短事务中替换旧的可检索 Revision。

# Motivation

## 长期主题的内容组织

现有 Memory 适合保存可独立检索的事实、偏好、决定、约束和工作笔记。一个长期主题却需要把跨会话、跨任务的
多条证据整理成一个持续演进的整体，例如：

~~~text
标题：PowerContext 后台制品处理架构
概要：Source 驱动的制品使用独立 Cursor；global Supervisor 负责队列、Worker 和多副本选主。
详细内容：
  - Source Journal、Window、Cursor 与 Pending
  - SQLite 与 OceanBase 的 Supervisor 模式
  - Worker fencing、原子发布与故障恢复
~~~

把这些内容拆成许多 Memory Entry 会丢失主题结构；每次都加载完整主题正文又会浪费 Agent 上下文。Topic
Memory 提供独立主题 identity，并把发现、判断与完整读取分开。

## 主题需要随新证据演进

新 Source 可能补充、纠正或改变一个历史主题。只追加新记录会积累重复和冲突；只按相似度覆盖又可能把相关但
不同的主题错误合并。系统需要先检索历史 Topic，再让受约束的演进流程结合精确 Source 与精确历史 Revision
决定新建、更新或不处理。

## 长任务不能阻塞交互请求

一个 Topic Window 可能需要多次生成、多路检索、正文切片、向量部署中的批量 Embedding 和原子索引切换。Source 写入事务和
显式 flush 都不应等待整条链路完成。后台执行需要在 SQLite 单机与 OceanBase 多副本部署中保持相同的业务语义，
并能从进程崩溃、超时、重复派发和主备切换中恢复。

# Guide-level explanation

## 一个 Artifact 表示一个主题

Topic Memory 不在一个 Artifact 内保存多个 Topic Entry。每个主题拥有稳定、不透明的 `artifact_id`；标题可以
随内容演进，不是唯一键。Topic 内容为：

- `title`：简短且可区分的主题标题；
- `summary`：帮助 Agent 快速判断相关性的概要；
- `detail`：完整主题正文。

同一主题更新时保留 `artifact_id`，并产生新的不可变 Revision。`ArtifactRef` 精确引用
`family + artifact_id + revision`；完整定位还需要调用方提供 `scope_id`。搜索后展开必须继续使用搜索返回的
精确 ArtifactRef，不能改用 `artifact_id` 读取最新 Head，否则搜索与读取之间的并发更新可能改变内容。

Topic Memory 与 Memory、Experience、Skill 和 Handoff 共存。它不替代其他 Family，也不改变 Handoff 必须由
用户主动选择和继续的行为。

## Source、Window、Cursor 与 Pending

每次 Source add 都创建一条新的 Source，并获得稳定 SourceRef。一个 Source 可以封装一条消息、一轮对话、
多轮对话或一段文档，因此 Source 数量不等于原始消息数量。

每个 Scope 拥有一条按 journal position 单调递增的 Source Journal。不同处理 binding 为同一 Journal 保存独立
Cursor：

~~~text
Scope A Source Journal: 1 2 3 ... 20

Memory Cursor:       18  -> 待处理 19..20
Topic Memory Cursor: 15  -> 待处理 16..20
Experience Cursor:   10  -> 待处理 11..20
~~~

Source Window 是运行时选择的连续区间 `(after, through]`，不是持久化实体，没有 ID，也不会创建新的 Source。
Pending 说明哪些 `(binding_name, scope_id)` 可能落后；Cursor 说明该 binding 已经原子发布到哪里；Window
说明本轮实际处理哪些连续 Source。

## Topic 与 Source 的证据关联

Source Window 只是允许模型读取的输入边界，不等于每个 Topic 的证据。服务端为 Window 中的 Source 建立
本次操作内有效的证据 ID。服务端按当前调用实际可见的材料确定可用 ID，包括分片批次、筛选后的窗口、
工作项原文或临时摘要、协调组内的提案。若整个输入只有一个不同的 ID，服务端可为非空结果自动绑定它。
若有多个 ID，每条结果都必须给出实际使用的 `evidence_ids`，即使它只引用其中一条。服务端按首次出现顺序
去重，拒绝越界引用，发布时再核对精确 SourceRef。多来源漏引且无法唯一补全时，仍使用当前阶段原有的
结构化输出重试额度。额度耗尽后，按原有窗口失败流程处理。

例如：

~~~text
Window = Source 1..3

Topic A evidence_ids = [s1, s2]
Topic B evidence_ids = [s3]
~~~

最终 Topic A 的直接 lineage 只保存 Source 1、2，Topic B 只保存 Source 3。UPDATE 的新 Revision 还引用服务端
持有的精确旧 ArtifactRef。Window 本身不会被保存成证据，也不会生成 Source 归档。

## 渐进式检索与展开

Topic Memory 自动进入当前 Scope 的检索候选。标题、概要和全部 Detail chunks 从第一次检索开始就参与召回，
但自动返回的内容保持紧凑：

1. 搜索返回精确 ArtifactRef、标题、概要和可选正文 snippet。
2. Agent 根据这些信息判断 Topic 是否值得展开。
3. Agent 使用精确 ArtifactRef 读取完整 Detail 和 Source lineage。

渐进式披露控制的是“向 Agent 返回多少内容”，不是“哪些字段参与检索”。

## 自动处理与显式 flush

Source 写入只更新 Pending，不同步生成 Topic。Topic Memory 的自动处理默认关闭；部署者可以配置自动处理间隔。
用户也可以调用 `POST /v1/topic-memory/flush`，要求后台尽快基于最新 Source 快照启动处理波次。

flush 在处理意图持久化后立即返回 HTTP 200：

~~~json
{"status": "accepted"}
~~~

如果 Topic Memory Cursor 已覆盖调用时的 Source Head，则返回：

~~~json
{"status": "idle"}
~~~

`accepted` 不表示生成已经完成，也不创建可查询的一次性任务。并发 flush 会合并到同一 Pending 记录；运行中的
波次之后收到的 flush 最多触发一个后继波次。

# Reference-level explanation

## Family、binding 与处理范围

Artifact Family 描述持久化内容类型；processing binding 描述如何消费 Source 并产生或演进 Artifact。本 RFC
注册 `topic-memory` Family 和 `topic-memory-source-window` binding。

首版检索、生成和精确读取都限定在一个 `scope_id`。不接受 `scope_ids`，不执行跨 Scope 检索。Topic Memory
自动发布，不进入 Experience/Skill 使用的 Review Inbox。首版也不提供用户手动 create、update、delete、retire
Topic 的 API。

本 RFC 提取一层最小 Source-driven Artifact processing substrate，负责：

~~~text
发现 Pending
  -> 读取独立 Cursor
  -> 选择有界 Window
  -> 建立并验证 evidence ID
  -> 在事务外执行 Processor
  -> 使用 fencing、Cursor CAS 与 Head CAS 发布
  -> 失败后从相同 Cursor 重试
~~~

Topic Memory 是首个使用者。本 RFC 不迁移现有 Memory、Experience 或 Skill。

## Window 选择与上下文预算

Topic Window Policy 按 Journal 顺序选择 Cursor 后满足以下限制的最大连续前缀：

- Source 数量不超过 `runtime.topic_memory_source_window_limit`，默认 10；
- Source 估算 token 总量不超过生成模型上下文窗口的 80%；
- canonical evidence 不超过下文“累计工作量与证据上限”中的字符上限，并在任何无法投影的 Source 之前结束。

`inference.generation_model_context_window_tokens` 默认 125,000，因此默认 Source Window 上限为 100,000
tokens。一次实际 generation 请求仍必须满足：

~~~text
系统提示词
+ 阶段指令
+ Source
+ 历史 Topic
+ 结构化输出 schema
+ 输出预留
<= generation_model_context_window_tokens
~~~

如果加入下一条 Source 会超预算，它留到下一 Window。如果 Cursor 后的第一条 Source 单独就超过 Window token
预算，仍选择它形成单 Source Window。Probe 与临时 Topic 请求将其规范化原文分成连续片段，每段连同 JSON
转义、阶段指令和输出 schema 一起满足阶段预算。所有字符完整保留，每段携带原 evidence ID 和字符偏移，不创建
新 Source，也不占用新的 Journal 位置。全部片段处理成功后，Window 才统一发布并推进 Cursor；任一片段失败时，
原 Source 与 Cursor 保持不变，供后续重试。

分片结果使用同时受 20 个驻留项和阶段输入 token 预算约束的流式累加器，20 不是整条 Source 的结果总上限。
完全相同的 Probe 先去重；累加器将溢出前，私有归并阶段把预算内的前缀合成一个中间结果。归并必须覆盖每个
输入位置、保留 evidence IDs 的精确并集，不能选择历史身份或返回 NOOP。结果最多占阶段输入预算的八分之一。
单项归并必须缩小估算体积，多项归并必须减少项数；每次压缩最多尝试“输入项数的两倍加一”次，防止模型造成
无限压缩循环。所有调用继续使用现有阶段请求/输出限制与 Worker timeout。

### 累计工作量与证据上限

一个 Topic Window 最多接纳 100 条 Source（配置默认值仍为 10），canonical evidence 合计最多 4,194,304 个字符。
每条 eligible Source 在 canonical JSON 序列化前限制访问的值/键总数不超过 65,536、深度不超过 32、文本字符总数
不超过 4,194,304；最终序列化内容也必须满足字符上限。这是包含 metadata 的 Topic 处理边界，不是新的 capture
API 限制。过大或过深的捕获内容仍保留，但 Topic 处理持久记录 `source_complexity_limit`。Selector 在第一条无法
投影、或加入后会使 Window 超过字符上限的 Source 之前结束 Window；它之前的 Source 仍按数量和 token 上限组成
Window。只有这条 Source 紧接 Cursor 时，Selector 才把它隔离为单 Source Window，由 Worker 记录拒绝，避免每次
发现任务都重复序列化失败内容。

所有生成阶段（包括 temporary、reduction）、结构化重试和 Embedding 共用 `(scope_id, binding_name, source_after)`
上的持久额度：通常最多 **3 次处理尝试**，模型不可用、模型超时或 Worker 超时后总计最多 **5 次**。跨全部重试共用 **512 次预留 provider 请求、64,000,000 个预留 token 容量单位**。
每次调用生成 delegate 前，先在短 fenced 事务中预留 `generation_max_requests` 次请求及同样数量的完整阶段 context
容量，涵盖输入、schema、重试 transcript 与输出；快速空响应也不能绕过。Embedding 按每条输入文本预留一次请求及
其估算输入 token，provider 批处理可以实际使用更少请求。token 数是保守估算容量，不是精确账单。未使用的额度、
缺失 usage、异常、取消、timeout 和进程死亡都不退还已预留额度。

Worker 使用由 OpenAI/Anthropic SDK 支持的 provider（含兼容端点），并禁用 SDK 内部 transport 重试。
binding 装配及 Worker 启动时执行相同校验，拒绝不支持的 provider。Topic 生成设置只允许有界标量形式的采样、输出、timeout 和
service-tier 参数；Embedding 只允许 `dimensions` 与 `truncate`。`openai-chat:<model>` 生成额外允许精确的
`extra_body={"chat_template_kwargs":{"enable_thinking":false}}`：值必须是布尔值，两层均不能包含其他字段。
此例外不能覆盖 messages、输出上限、tools 或重试策略。拒绝其他形式的 `extra_body`（包括 Embedding）、隐藏 response/conversation 历史、
background 生成和 native tools，避免未计量工作。底层模型响应边界会拒绝 suspended response，阻止推理库把分别收费
的 continuation 合并计为一次请求。普通非 Topic 推理保留既有行为；不兼容配置不注册 Topic Worker，并明确声明 Topic
处理不可用（含 API-only 副本）。若显式配置了自动 Topic 调度，则启动时返回配置错误。模型设置、Source metadata、新 Worker、flush
generation、Window 终点、换主和重启均不能提高或重置这些硬上限。

## Probe 与历史 Topic 选择

Worker 首先读取当前 Source Window。服务端标记为 `lineage_only` 的 Source 在 token 估算与生成之前排除，其
Journal 位置仍计入原子 Cursor 推进。全部由这类 Source 构成的 Window 无需调用模型即可完成。允许用于生成的
Source 生成零到多个轻量 Probe。Probe 是语义查询句或关键词及其 evidence IDs，
不包含 Topic 正文，也不决定 CREATE、UPDATE 或 NOOP。

每个 Probe 在当前 Scope 和当前部署启用的 Topic 检索通道中召回当前可检索 Revisions。通道结果先按 Topic 合并，再通过
RRF 融合。历史候选选择使用三个部署配置：

~~~text
history_max_candidates = 20
history_rrf_threshold = 70
history_min_candidates = 5
~~~

RRF 分数归一化到 0..100。先选择达到阈值的候选，最多 20 个；如果不足 5 个，再按融合排名从剩余候选补足；
如果总候选少于 5 个，则使用实际存在的全部候选。

## 分层演进流程

所有中间结果只存在于 Worker 内存，不是 Artifact、Source、Job 或可检索记录。

### 全局直接演进

服务端先估算：

~~~text
全部 Source Window 原文
+ 全部入选历史 Topic 正文
+ 提示词、schema 和输出预留
~~~

如果总量不超过上下文预算，并且服务端能够确定性地把输出绑定到操作目标，则跳过 Work Planner，由 Global
Topic Evolver 直接形成最终内容。

Global、Planner 和 Reconcile 都可以不选检索结果。只有实体、具体事项和适用范围都匹配时，才应选择
已有主题作为更新目标。即便是更正或只命中一个候选，也可能需要单独新建主题。模型无须引用旧原文来证明匹配。

Global Evolver 是优化路径，不承担正确性责任。如果一次输出可能对应多个 UPDATE、不能唯一绑定历史 Topic，
或结构校验后仍存在目标歧义，服务端丢弃尚未发布的内存结果并降级到 Work Planner。模型超时、网络错误或
数据库错误属于处理失败，进入正常重试，不属于语义降级。

### Work Planner 与直接 Work Item

只有全局材料超过预算或全局目标无法确定性绑定时，才运行 Work Planner。Planner 只读取：

~~~text
Probe
+ Probe 对应的 SourceRef
+ 历史 Topic 的 title、summary、snippet
~~~

Planner 不读取完整 Source 或全部历史 Detail。它把材料分成 Work Items，并遵守：

- 每个 Probe 只属于一个 Work Item；
- 不同 Probe 可以命中相同候选并明确更新不同主题，每个更新目标都必须出现在组内每条 Probe 的候选中；
- 新建任务命中本轮已选的更新目标时，必须显式设置 `create_separately=true` 并省略目标；
- 多个 Work Item 明确更新同一目标时，服务端先合并线索并去重证据，再生成一次完整正文；
- 一个历史 Topic Head 本轮只由一个 Work Item 负责；
- 同一 SourceRef 可以属于多个不同主题的 Work Item；
- 一个 UpdateWorkItem 只绑定一个由服务端持有的目标 ArtifactRef；
- CreateWorkItem 不绑定历史目标。

计划通过 Schema 校验后，服务端先去除完全相同的 Work Item，再校验分配结果。如果计划遗漏或重复分配
Probe、引用未知 Probe、选择不合格的目标，或没有明确处理共享命中，Planner 会在现有的结构化输出
请求预算内反馈违反的规则。遗漏或重复分配时，反馈会指出 Probe 在输入中的位置。纠正后的计划仍需通过
相同的校验。

每条 Probe 只能选择更新一个符合条件的历史主题，或用于新建主题。只有不同的 Probe 才能对共享命中
选择不同操作。例如，场馆调整开放时间并公布新的门票价格时，开放时间的 Probe 可以更新原有时间表，
票价的 Probe 可以单独新建主题。如果 Planner 同时将开放时间的 Probe 分给更新和新建两个任务，
就必须重新选择其中一个。同一任务同时指定 `candidate_id` 和 `create_separately=true` 时，
Planner 也必须纠正这两个互斥的选择。如果任何一条 Probe 被分给多个历史目标，反馈会优先要求
Planner 解决目标归属问题。

纠错额度耗尽后，服务端检查最后一次计划。若仍有遗漏或未知的 Probe，或目标不合格，Window 以
`invalid_plan` 失败，Cursor 和已存储的主题均保持不变。如果计划覆盖全部 Probe 且所有引用都有效，
仅存在分配重复、冲突或共享命中未决的情况，服务端会重新分组，各组均不绑定目标。
默认按候选集合的重叠关系分组。规划输入超过自身预算时也采用这一规则。

分配冲突后，如果至少两条 Probe 提议更新，且合计指向至少两个不同的历史目标，服务端会将只指向
一个目标的 Probe 按目标分组，并为每条指向多个目标的 Probe 单独准备一个不绑定目标的 Work Item。
未提议更新的 Probe 仍按命中重叠关系分组。这可能增加 Evolve 调用次数。被拒绝的计划不能授权写入。
二次检索决定哪些历史主题可以更新。

例如，开放时间的 Probe 同时指向时间表和票价，而票价的 Probe 只指向票价，服务端会准备两份草稿。
票价更新所需的证据由票价的 Probe 提供。如果某个目标只被多目标 Probe 提及，这些 Probe 对应的
证据 ID 集合必须一致。无法确定证据归属，或提议更新的目标数超过可用的更新草稿数时，
Window 以 `invalid_plan` 失败。同组有多个可用目标时，Reconcile 可以在原有纠错额度内检查
是否遗漏了独立更新。

分配冲突后的最终结果必须覆盖所有 Probe 引用的证据 ID。上述各项独立更新还必须分别引用自己的
证据，即使两项更正来自同一条 Source。例如，只更新票价不能算作已修改开放时间。
如果 Planner 误选了无关的历史主题，且同组已确认另一项独立更新，Reconcile 可以在
`keep_candidate_ids` 中明确保留误选的目标。归一化后，每个这样保留的目标都必须在同组中
分别有一个新主题承载完全相同的证据 ID。与更新内容完全相同的副本不计作独立的新主题。
将所有更正都改为新建会让旧记录保留过时内容。
覆盖不全时，Window 以 `invalid_plan` 失败，Cursor 和已存储的主题均保持不变。
普通规划和仅因预算触发的分组仍可返回 NOOP。

多个 Work Item 共享证据时，服务端可通过 Evolve 输入的可选字段 `focus` 传入各自的 Probe 查询。
如果不同工作项使用相同查询，服务端会附上长度受限的 Probe 关键词以区分主题。若请求超出预算，
先尝试仅保留查询，仍超出则省略 `focus`。这些提示只用于指定改写范围，不能作为证据。

每个 Work Item 加载自己的 Source 原文与至多一个历史 Topic 完整正文。材料在预算内时，Item Evolver 可直接
生成正文或返回 NOOP。服务端沿用工作项选定的目标，模型无须重复填写目标，显式冲突会被拒绝。

### 超长 Work Item 与临时 Topic

如果单个 Work Item 的 Source 原文加历史 Topic 仍超过预算，只对该 Work Item 启用临时 Topic 路径：

~~~text
Work Item Source
  -> 拆成有界 Source Batch，必要时将单个超长 Source 分段
  -> 每个 Batch 在不加载历史 Topic 的情况下生成临时 Topics
  -> 对全部贡献的临时 Topics 做有界中间归并
  -> 归并后的临时 Topics + 一个历史 Topic或空白目标
  -> 最终 CREATE / UPDATE / NOOP
~~~

临时 Topic 只包含本批 Source 对当前主题贡献的新信息，并保留自己的 evidence IDs。最终 lineage 是实际进入
结果的临时 Topics 所引用 SourceRef 的并集。临时 Topic 没有 identity，不写数据库，不参与检索，Worker 结束
后即丢弃。

临时结果在数量或 token 溢出前增量归并，加入历史 Topic 前必要时再归并。归并时，`covered_indices`
必须恰好列出每个输入位置一次。服务端据此计算证据并集，模型可省略证据列表。归并过程不发布中间状态。
覆盖不全、证据不符、虚构目标、结果超预算或未取得压缩进展都会使 Window 失败并保留 Cursor。
如果归并结果加单个历史 Topic 仍不能适配上下文，则失败关闭，不拆分或截断历史内容，也不进入无限归并循环。这不保证模型摘要的语义质量，
也不保证任意大的输入都能在 Worker timeout 内处理成功。

## 二次检索与相关组协调

所有路径产出的 CREATE 内容在发布前使用完整的 `title + summary + detail` 再检索一次历史 Topics。第二次
检索用于弥补 Probe 表达不足造成的漏召回。

服务端根据二次检索结果和草稿相似度形成有界相关组。如果不同工作项在初次检索时命中过同一候选，
服务端也会将这些工作项的草稿放在一起比较。共同命中不会增加可选的更新目标。如果合并请求会挤掉历史候选
或超过 Token 预算，服务端保留原分组。以下示例展示了一次协调。

~~~text
本轮 CREATE B + 本轮 CREATE C + 历史 Topic D
  -> 一个 UPDATE Topic D
~~~

Planner 应先消除明显重复；相关组协调只是兜底。它可以把多个本轮 CREATE 合成一个 CREATE，或把多个本轮
CREATE 合入同一个历史 Topic 的一次 UPDATE，但不得把两个已经存在的历史 Artifact identities 合并。没有
CREATE 时跳过第二次检索和协调。

Reconcile 的指令要求将主题、动作、条件和结果一致的新草稿合并为一条，引用证据编号的并集，并将不同事项分开。
服务端保留未绑定的新建草稿临时编号用于校验，在协调请求和对应的 Token 估算中省略这些编号。
生成的 Prompt 示例保留这些编号，以便内容未改动的输出沿用对应草稿的证据引用。
输出通过 Schema 校验后，服务端先去除完全相同的提案。剩余提案数不能超过该组的输入草稿数。
历史候选不会提高这个上限。

Reconcile 对每个已绑定目标必须且只能做一次决定。草稿与目标匹配时更新该目标。若草稿涉及另一件事，
可以将目标的 `candidate_id` 列入 `keep_candidate_ids`，明确保留原主题（KEEP）。KEEP 不写入新 Revision。
组内其他通过校验的结果必须保留新信息，并合计覆盖对应草稿的全部证据 ID。

KEEP 也可以列出本组提供的未绑定历史候选。这仅表示保留该候选，不能代替对已绑定目标的决定。
遗漏已绑定目标不代表 KEEP。服务端拒绝重复编号、本组未提供的编号以及同时被选作保留和更新的目标。

如果输出数量超限，Reconcile 会告知模型该组的具体上限，并要求省略未变化的历史主题。遗漏决定或
KEEP 无效时也会收到针对性反馈。此类纠错共用现有的结构化输出重试预算。重试耗尽后，Window 失败，
不发布结果，也不推进 Cursor。每次输出都须通过相同的校验。

更新可用提案编号或历史目标编号识别绑定。如果同时提供两者，它们必须与原绑定一致。
如果某条结果的正文和证据集合只与被 KEEP 的草稿完全匹配，服务端拒绝将它原样写入其他历史主题。
协调可以把新草稿绑定到本组尚未绑定的历史主题。已绑定的更新若省略其中任一编号，服务端会将其正文和证据集合
与所有输入草稿（包括新建草稿）逐一比较。如果存在完全匹配的草稿，但其中没有该更新绑定的草稿，
服务端会拒绝该更新。调整结果或证据的排列顺序不影响绑定。

多来源协调有一个例外。如果证据列表省略或为空，且标题、摘要和正文与唯一一条输入草稿完全相同，
历史目标没有变化，提供的提案编号也一致，服务端沿用该草稿的证据。改写、歧义或显式错误引用不适用。
同一协调组中，正文各字段与证据集合都完全相同的新建结果只保留第一条。

## 演进操作与模型输出

后台演进只产生三种内部操作：

- CREATE：服务端分配新 `artifact_id` 并创建 Revision 1；
- UPDATE：保留 `artifact_id`，完整替换 `title + summary + detail` 并创建下一 Revision；
- NOOP：不创建 Artifact 或索引，但 Window 仍成功，Cursor 正常推进。

UPDATE 是完整内容重写，不是 patch，也不以检索 chunk 为更新单位。补充、纠正、时间变化或范围收窄都通过
UPDATE 表达。旧 Revision 保留审计，但不参与默认检索。

首版不定义 MERGE、SPLIT、RETIRE 或 DELETE。新证据中出现独立主题时可以 CREATE；如果原 Topic 同时需要
纠正或收窄，则另做一次 UPDATE。两个历史 Topic 不自动合并。

Topic 内容生成阶段允许模型提供的业务字段只有：

~~~text
title
summary
detail
evidence_ids
~~~

UpdateWorkItem 的目标 ArtifactRef 由服务端持有；CreateWorkItem 的新 Artifact ID 由服务端生成。操作类型、
Revision、lineage 与发布状态也由服务端决定。NOOP 不保存实体或 reason，日志最多记录代码已知的
`no_change` 及处理上下文。

## Detail chunk 与按部署启用的检索通道

公开 TopicMemoryContent 只保存 `title`、`summary` 和 `detail`。Detail chunk 是可重建的内部检索投影，
没有业务 identity，不是公开数据模型，也不能作为 UPDATE 单位。

首版支持两种部署形态。FTS-only 部署维护两个全文通道；启动时已经配置匹配 Embedding model 与 vector
infrastructure 的部署额外维护两个向量通道：

~~~text
title + summary 全文
embed(title + summary)
detail chunk 全文
embed(detail chunk)
~~~

Detail embedding 不拼接全局 Topic title，避免短 chunk 被标题主导。Detail 自身的局部 Markdown 标题可以作为
正文的一部分保留。FTS-only 部署不生成这两个 embedding projection，也不声明 vector/hybrid 能力。

Chunk policy：

1. 先按 Markdown 标题、段落、列表和句子边界形成不可再分的语义块；
2. 将相邻语义块装配到内部目标大小；
3. 过短尾块优先并入前一个 chunk；
4. 只有单个语义块超过最大长度、必须固定窗口切分时才使用有限 overlap；
5. 搜索命中后围绕最佳位置动态扩展 snippet；
6. exact get 始终返回完整 Detail。

具体 chunk 长度、尾块阈值和 overlap 比例是带 policy version 的内部常量，不是公共配置。实现还会强制每个 Topic
的 chunk 数量上限，保证向量通道最坏情况下的近邻扫描不超过后端限制；对抗性 Markdown 会回退为有界重叠窗口。
Chunk 策略变化需要重建对应检索投影。

每个检索通道先按 Topic collapse，同一 Topic 的多个 detail 命中只保留最佳位置用于 snippet。当前部署启用的
两个或四个通道通过 RRF 排名融合，不比较全文分数和向量距离的原始数值。最终一个 Topic 最多占一个结果位置，并保留
`matched_by` 说明被选中 Topic 通过准入的所有命中通道。零权重通道不贡献排名分数，也无法单独选中 Topic；但当同一 Topic
被其他正权重通道选中时，该通道的证据仍保留在 `matched_by` 中。`hybrid` mode 对对应类型的 Topic 和 Detail 通道同时应用部署级
归一化 FTS/vector 相对权重，单独的 FTS 和 vector mode 仍不加权。开启通道的加权理论最大值作为归一化分母，使公开 score 保持在
`0..100`。每个通道都先按 Topic 折叠，再应用候选上限，因此单个 Topic 的大量命中 chunk 不会
遮蔽其他 Topic。全文 snippet 以 Analyzer v1 查询命中为中心截取有界窗口；只有向量命中时，则稳定截取其命中 chunk
内部的窗口。
首版搜索 limit 与历史候选配置统一限制为 20。查询最多 8,192 个字符、64 个不同的 Analyzer term；构造后端
全文检索表达式前会去除重复 term。

## 存储、Head 与原子激活

Topic 内容、identity、Revision、Head 和 lineage 复用共享 Artifact 存储：

- `pc_artifacts` 保存不可变 TopicMemoryContent Revision；
- `pc_artifact_heads` 保存当前 Topic Head；
- `pc_artifact_lineage_sources` 保存直接 Source evidence；
- `pc_artifact_lineage_artifacts` 保存 UPDATE 所依据的精确旧 Revision。
- `pc_topic_memory_retrieval_shape` 保存部署级不可变检索形态（`fts` 或 `hybrid`）以及 hybrid 部署所需的
  embedding-profile 指纹。启动时若形态缺失或不匹配必须拒绝，不能把向量数据库静默降级为 FTS-only，也不能静默
  更换 profile。
- `pc_topic_memory_revision_publications` 为每个已发布 Topic Revision 保存一份不可变的数据库 UTC
  `published_at`；Head 推进后，历史精确读取仍返回该 Revision 自身的发布时间。

Topic 专属检索存储维护两类 active projection records：

- `pc_topic_memory_active_topics`：精确 ArtifactRef、title、summary、全文字段、来源数量，以及向量部署中的
  title/summary vector；
- `pc_topic_memory_active_chunks`：精确 ArtifactRef、chunk ordinal、正文位置、snippet 文本、全文字段，以及
  向量部署中的 detail vector。

数据库适配器可以按 SQLite FTS/vector virtual table 或 OceanBase full-text/vector index 的现有模式实现这些
逻辑记录，但搜索只能查询当前完整可检索的 active records，不能先读取所有 Revision 后构造大型 `IN` 查询。

Topic Content、chunks、全文字段，以及向量部署中的所有 Embeddings 都在事务外准备。仓储在写入边界重新计算版本化
chunk 序列和 Analyzer v1 title/summary 文本，任何不完整或伪造的 projection 都会在 Artifact 写入前被拒绝。更新已有
Topic 时，旧 active Revision 继续服务；新建 Topic 在首个 Revision 完整前不可检索。只有当前部署启用的全部通道就绪后，
Worker 才在一个短事务中：

~~~text
验证 Supervisor 任期
-> Cursor CAS
-> 对每个 UPDATE 执行 Artifact Head CAS
-> 写入全部 Topic Revisions 与 lineage
-> 记录不可变的数据库 UTC 发布时间
-> 写入并切换全部 active projections
-> 推进 Cursor
-> 更新 Pending
-> commit
~~~

一个 Window 的全部 CREATE 和 UPDATE 与 Cursor 原子提交。任一验证或 CAS 失败则整批回滚，并基于最新状态
重新处理。系统不存在只有部分 Detail chunks 可检索的 Revision；向量部署也不存在只有全文、没有向量或向量不完整的
可检索 Revision。FTS-only 部署中的完整 Revision 不需要向量投影。

## Pending dirty set

`pc_artifact_processing_pending` 不是 Job 队列，也不保存
`queued/running/retry_wait/failed/completed`。表结构为：

~~~text
binding_name                NOT NULL
scope_id                    NOT NULL
source_through              BIGINT NOT NULL
flush_generation            BIGINT NOT NULL DEFAULT 0
handled_flush_generation    BIGINT NOT NULL DEFAULT 0

PRIMARY KEY (binding_name, scope_id)

CHECK source_through >= 1
CHECK flush_generation >= 0
CHECK handled_flush_generation >= 0
CHECK handled_flush_generation <= flush_generation
~~~

Source 写入事务执行：

~~~text
source_through = max(existing, new_source_position)
~~~

两个 flush generation 不变。显式 flush 在短事务中执行：

~~~text
source_through = max(existing, current_source_head)
flush_generation = flush_generation + 1
~~~

Supervisor 启动一个波次时冻结 `wave_target = source_through` 和
`claimed_flush_generation = flush_generation`。一个波次可以包含多个受 Window 限制的 Worker 作业。只有最后
一个 Window 成功覆盖 wave target 后，才执行：

~~~text
handled_flush_generation =
    max(current, claimed_flush_generation)
~~~

如果运行期间又发生 flush，`flush_generation` 会继续递增；当前波次完成后立即启动最多一个使用新快照的后继
波次。普通 Source 新增只提高 `source_through`，留给下一次自动或显式波次。

只有同时满足以下条件才能删除 Pending：

~~~text
cursor >= source_through
and handled_flush_generation == flush_generation
~~~

普通显式处理可以在推进 Cursor 的同一事务中按上述条件删除单个 Pending。自动波次中的 Worker 只推进 Cursor，
暂不删除 Pending；该波次冻结的全部目标完成后，由 binding 自动波次完成事务统一清理，以便 Pending 清理与
`last_auto_wave_completed_at` 原子提交。

Worker 失败不推进 handled generation。Supervisor 重启后可以从 Cursor 和 Pending 恢复，不需要 Job history 或
阶段 checkpoint。

## Artifact Processing Supervisor

首版提供通用 `ArtifactProcessingSupervisor`，Supervisor group 固定为 `global`。同一个 group 使用一套：

- `pc_artifact_processing_pending`；
- `pc_source_cursors`；
- `pc_artifact_processing_leases`；
- `pc_artifact_processing_binding_states`；
- 内存公平队列和全局 Worker pool。

本 RFC 不增加 `pc_artifact_processing_routes`。只有未来需要把 binding 在线、无停机地从 `global` 迁移到
独立 group 时，才需要持久化路由和 routing generation。

### 进程角色

`runtime.artifact_processing_role` 支持：

- `all`：API + global Supervisor；
- `api`：只运行 API；
- `background`：只运行 global Supervisor。

OceanBase 支持三种角色与多副本候选 Supervisor。SQLite 首版只支持单进程 `all`，不支持 API 与 Supervisor
分进程部署。

### Leader、任期与 fencing

`pc_artifact_processing_leases` 以 `supervisor_group` 为主键，当前只有 `global`，至少保存：

~~~text
supervisor_group
holder_id
supervisor_generation
lease_expires_at
~~~

每个 Supervisor 进程启动时生成 UUIDv4 `holder_id`。`supervisor_generation` 是单调递增的领导任期，
用于防止同一 holder 失去并重新获得领导权时出现 ABA。

OceanBase 允许多个候选者，但只有一个有效 `global` Leader。获得过期 Lease 时递增 generation；续租不递增。
Worker 最终事务必须验证 `holder_id + supervisor_generation` 且 Lease 未过期。

SQLite 不做选主或续租。Supervisor 启动时覆盖 holder、递增 generation，并令
`lease_expires_at = NULL`；这个任期持续到下一次合法启动。Worker 使用与 OceanBase 相同的业务流程，但只验证
holder 与 generation。即使旧 Supervisor 崩溃后留下孤儿 Worker，新启动产生的 generation 也会拒绝旧提交。

### Supervisor 故障接管与恢复

OceanBase Leader 续租失败后立即停止派发并尽力终止本地 Worker。其他候选 Supervisor 定期尝试获取 Lease；
Lease 过期后，成功通过原子更新接管的候选者递增 `supervisor_generation` 并成为新 Leader。

新 Leader 不接收旧 Leader 的内存队列、波次目标或退避状态，而是从持久化 Pending、flush generation、Cursor 和
binding 调度状态重新发现工作。未完成的显式 flush 立即恢复；普通 Pending 是否立即形成自动恢复波次，由对应 binding
的 `last_auto_wave_completed_at` 与自动处理间隔决定。旧 Leader 在自动波次完成前退出时不会推进该时间，因此新 Leader
会立即恢复已经到期但未完成的波次；最近已经完成的自动波次则只等待剩余间隔，不因换主提前执行。内存退避在接管后清空，
但失败 Topic Scope 只有在持久工作额度仍可用时才能获得额外尝试。旧 Leader 或孤儿 Worker 即使继续运行，其最终事务也会因 holder、generation 或
Lease 校验失败而整体回滚，不能写入 Artifact、projection、Cursor、Pending 或 binding 调度状态。

SQLite 不提供多副本自动接管；进程重启就是它的恢复路径。新 Supervisor 启动时递增 generation，使旧孤儿 Worker
失去发布权，再按相同的 Pending、flush generation 和 Cursor 规则恢复工作。

### 内存队列与 Worker

Leader 内存中按 `(binding_name, scope_id)` 维护公平队列。同一键同时最多一个 Worker；不同键可以在
`artifact_processing_max_workers` 限制内并行。每个 Worker 一次只处理一个 Window；仍有本波次积压的键回到
队尾，避免热点 Scope 饥饿其他 Scope。

Worker 是 Supervisor 管理的子进程，不发送进度心跳。Supervisor 只判断它是否在
`artifact_processing_worker_timeout_seconds` 内结束；超时则终止并重新派发。Worker 可以访问数据库，但只能
执行一次带 fencing、Cursor CAS 和 Head CAS 的最终短事务。`deadline_at` 不是数据库正确性条件，也不出现在
WorkAssignment 中。

### 自动调度

自动处理间隔按 binding 计算，而不是按 Supervisor 全局活动时间计算。调度进度持久化在：

~~~text
pc_artifact_processing_binding_states

binding_name                    PRIMARY KEY
last_auto_wave_completed_at     TIMESTAMP NULL
~~~

该表只保存跨 Supervisor 任期恢复自动调度所需的最小状态；binding 的 family、自动处理间隔和 Window limit 仍由
进程启动时的注册配置提供，它不是路由表或任务表。不同 binding 独立更新自己的完成时间，一个繁忙制品不能重置或推迟
另一个制品的自动波次。

为避免大量 Pending Scope 被一次性实体化到 Leader 内存，当前任期会把自动波次的冻结目标持久化到
`pc_artifact_processing_auto_wave_targets`：

~~~text
wave_id            VARCHAR(36)
binding_name       VARCHAR(128)
scope_id           VARCHAR(256)
source_through     BIGINT NOT NULL
completed          BOOLEAN NOT NULL DEFAULT FALSE

PRIMARY KEY (wave_id, binding_name, scope_id)
~~~

这张表只是当前任期的有界调度暂存，不是可恢复 Job 队列；Pending、Cursor 与 binding 完成时间仍是接管后的权威输入。
新任期在开始调度前清除旧目标并从 Pending 重新冻结。每个 binding 在 wave-start 的同一 fenced 数据库事务中，用一条
集合式语句完整冻结当时全部 Pending 成员及其 `source_through`；之后只从目标表有界分页调度，不再读取 live Pending
补充旧波次。最后用目标表完成一次集合式 Pending 清理，因此 ready/running 内存与单轮扫描保持固定上限，同时
completion time 与整波清理仍在同一短事务提交。

显式与自动处理之间仍保持 per-key single-flight。若冻结目标已由同 key 的显式尝试或 retry 占用，Supervisor 会暂缓
该目标并继续发现后续冻结页；自动目标自身失败时也按同样方式暂缓。因此其他 Scope 可以继续推进，但只有所有暂缓
目标最终都被 Cursor 覆盖后，binding completion time 才能更新。

若暂缓目标让旧波次长期未结束，冻结目标表中不存在的后到 Scope 仍可在不加入旧波次的前提下推进：显式 flush
保持显式语义；普通 Pending 可执行一次只推进 Cursor、保留 Pending 的 automatic catch-up。两条路径都不会改变
旧波次的不可变成员或 completion time。

当 binding 启用了自动调度、存在普通 Pending，且 `last_auto_wave_completed_at` 为 `NULL` 或数据库当前时间已经达到
`last_auto_wave_completed_at + automatic_processing_interval` 时，Leader 可以启动自动波次。波次启动时冻结该
binding 当前各 Pending Scope 的 `source_through`，用多个 Window 处理到这些目标；波次期间新增 Source 留给下一波。

自动波次中的 Worker 只提交 Artifact、projection 和 Cursor，不删除 Pending。只有本次冻结的全部目标都处理完成后，
Supervisor 才执行一个使用相同 backend-specific fencing 的短事务：OceanBase 验证 holder、generation 和未过期
Lease，SQLite 验证 holder 与 generation；事务重新确认每个冻结目标的 Cursor 已覆盖目标，使用数据库时间更新该
binding 的 `last_auto_wave_completed_at`，再删除满足既有 Cursor/flush generation 条件且未被新 Source 推高的
Pending。完成时间和 Pending 清理一起提交。

失败、超时、失去领导权或只完成部分目标都不更新时间或清理自动波次的 Pending；显式 flush 也不更新时间。若
Supervisor 在所有 Worker 完成后、完成事务前退出，新 Supervisor 仍能看到 Pending，并把已到期工作恢复为新波次；
Cursor 可避免重复发布已经提交的 Window。binding 状态行在没有 Pending 时仍保留，避免换主后丢失自动调度基准。

SQLite 使用进程内 flush signal 和自动 timer 唤醒同进程 Supervisor。OceanBase Leader 使用短周期事件循环完成
续租、发现持久化 flush generation 和自动 deadline；同进程信号只用于降低延迟，正确性由数据库状态保证。

自动调度关闭时，普通 Pending 等待显式 flush，`last_auto_wave_completed_at` 不参与调度。未完成的 flush generation
在重启后仍需恢复；自动调度开启时，Supervisor 重启或故障接管后按持久化完成时间恢复每个 binding 的 deadline。

### 重试与可观测性

处理失败时不推进 Cursor、不删除 Pending，并阻塞同一 binding/scope 的后续 Source，但不阻塞其他键。Supervisor
在内存中维护：

~~~text
retry_states[(binding_name, scope_id)] = {
  consecutive_failures,
  next_retry_at
}
~~~

采用带抖动的指数退避：约 30 秒、1 分钟、2 分钟，直至约 30 分钟上限。Supervisor 可继续检查失败键，但 Topic
Worker 的持久额度限制整窗重算次数。尝试计数在 Source 投影前提交，provider 额度在调用前提交。最后一次允许的尝试可用剩余
provider 额度完成工作，但耗尽额度后不能再开始下一次。请求或 token 额度耗尽记录 `window_provider_budget_exceeded`，尝试次数
耗尽报告 `window_attempt_limit`。派发前由 Topic 领域的 metadata probe 检查当前 Cursor、target/Source head 和额度
记录；尝试次数已耗尽但 failure code 仍为空的旧记录也能识别。检查不选择或 materialize Source、不估算 token，
也不构造模型。Worker 内 Selector 和调用前预留继续保留检查，防止准入后状态发生变化；已开始的最后一次尝试仍可完成。

持久拒绝进入终止等待，不按普通失败退避反复启动 Worker，不消耗 provider 额度、不增加失败计数，也不确认调用完成
或推进进度。Supervisor 在五分钟后、新的显式 flush 或自动准入时重新检查 metadata；额度或 Cursor 经明确修复后
可直接恢复处理，无需重启。暂时错误继续采用原有退避。首次发现终止或诊断发生变化时输出 `artifact_processing.blocked`，
包含 stage、error code、Family、binding、Scope、已尝试的 Window 范围和尝试/请求/token 计数；缓存内状态未变化的
检查保持安静。日志去重缓存有界且仅在当前 Supervisor 任期内有效，重启或缓存淘汰后可能再次报告该状态。
淘汰的终止键仍由领域准入检查保护，并通过有界的持久调用发现重新检查；终止缓存压力不暂停其他 Scope 的准入。
metadata 重新检查出错时保留已知终止状态、等待间隔和日志去重信息；Supervisor 共享准入时间额度耗尽时让出控制，
不将正在检查的 Scope 记成新的失败。

终止的 frontier 保留 Source、Cursor、Pending 以及同 Scope 尾部；不会视为 NOOP、成功或跳过证据的授权。其他 Scope
仍可处理。剩余额度内重试成功后仍按原合同发布，并继续处理尾部。不提供自动额度重置或 quarantine 跳过操作。
`POST /v1/topic-memory/processing/status` 返回当前 Cursor、Source head、target 和阻塞记录；仍在执行的最后一次尝试
显示为 pending。`POST /v1/topic-memory/processing/blocks/get` 读取准确的历史阻塞记录。这些查询需要 `scope.read`。
`POST /v1/topic-memory/processing/retry` 需要 `scope.admin` 和查询得到的 block ID，在一个事务中保留旧诊断、申请一次
新的有限额度并接受处理请求，不推进 Cursor、不删除 target 或 Source。重复 ID 返回原接受结果，不能重置后续尝试；
尚未重试且已过期的 ID 返回冲突。普通 flush 和重启仍不能重新授权模型成本。

`pc_topic_memory_work_attempts` 为每次尝试保留一条 metadata 记录，包含准确的执行 owner、已尝试范围、target、额度
快照及最后错误类别。首次观察到终止时记录稳定 block ID 和 `blocked_at`；retry 保存重试时间及接受的请求 generation，
不覆盖原诊断。记录不含 Source 或模型原文。正常启动会创建新增表，不修改旧预算表。旧记录使用首次观察时间，缺失的
历史错误类别为 null，不推测原始失败时间。没有逐次审计记录的旧范围保留预算的累计覆盖范围，不推测最后一次尝试的
实际终点。查询使用索引身份，写入仅作用于一个 frontier；正常每个窗口额度最多产生
三条尝试记录，显式接受的 retry 可再申请相同的有限额度。记录保留用于审计。

`pc_topic_memory_work_budgets` 保存 frontier、尝试过的最远终点、不透明 attempt ID、尝试次数、预留请求/token 与有界
failure code，不保存 prompt、Source 原文或模型输出。可结合 Cursor 和结构化错误日志检查这些列，区分持久终止与暂时
退避。同一任期内新尝试也会使旧尝试失去发布权。成功原子发布事务与 Cursor CAS、Topic/index 写入一起删除额度记录，
回滚会恢复记录。显式接受的 retry 也可在一个事务中移除准确的耗尽额度，并保留旧审计记录与新的处理请求。不创建
分片 checkpoint。新增表会在现有受支持数据库打开时创建。

模型调用、输出校验、检索、启用后的 Embedding、数据库提交、Worker crash 和 timeout 等实际错误采用同一退避策略，
但必须按 `stage` 和 `error_code` 写结构化日志。Cursor/Head CAS 冲突与 leadership lost 是控制信号，不增加
普通内存失败次数；已提交的 Topic 尝试及 provider 预留额度仍然消耗。
Cursor 与 Head conflict 使用固定的短 retry deadline，而不是立即重新派发；冲突目标在延后期间释放当前页，使冻结
尾页继续推进且不会形成热循环。

Console 和 JSON 运维日志保留 binding、Family、Scope、Window 范围、stage、error code 及适用的额度/重试计数。
实际 Worker 错误保留子进程的 stage、异常类型和 Worker 身份。内部 Worker 失败诊断保留脱敏的栈位置；运维 formatter
不序列化任意 extra 或 traceback 内容。不得记录 Source 原文、Prompt、模型完整输出或密钥。

## HTTP、MCP 与 Prepared Context

### HTTP API

首版公开三个 HTTP operation。

`POST /v1/topic-memory/flush`：

~~~json
{
  "scope_id": "project:powercontext"
}
~~~

返回 `{"status":"accepted"}` 或 `{"status":"idle"}`，均为 HTTP 200。它只持久化 Pending 与 flush generation，
不等待后台完成。鉴权、请求校验、依赖不可用和内部错误沿用现有 401、422、503 和 500 语义。

`POST /v1/topic-memory/search`：

~~~json
{
  "scope_id": "project:powercontext",
  "query": "Supervisor 如何故障恢复？",
  "limit": 10
}
~~~

每个命中返回精确 ArtifactRef、title、summary、nullable snippet、融合 score 和 `matched_by`。同一 Topic 的
多个 chunk 命中只返回一个结果。

`POST /v1/topic-memory/get`：

~~~json
{
  "scope_id": "project:powercontext",
  "artifact": {
    "family": "topic-memory",
    "artifact_id": "topic-a",
    "revision": 3
  }
}
~~~

返回该精确 Revision 的 title、summary、完整 detail 和 SourceRefs，不暴露内部 chunks。

### MCP

MCP 只投影面向 Agent 的只读操作：

- `search_topic_memory`；
- `get_topic_memory`。

`flush_topic_memory` 不投影为 MCP tool，与现有 Memory flush 和 Experience/Skill generation 的 HTTP-only
边界保持一致。

### Prepared Context

`POST /v1/context/prepare` 自动检索 Topic Memory，并只加入：

~~~text
title + summary + optional snippet + exact ArtifactRef
~~~

不自动加入完整 Detail，也不在历史内容中注入“调用工具”的控制指令。MCP/API 工具描述负责告诉 Agent 可以按
精确 ArtifactRef 展开。

每个 Family 的候选上限为：

~~~text
Memory:       8
Topic Memory: 8
Experience:   2
~~~

不再使用“所有 Family 合计最多 8 条”的固定上限。Runtime 在各 Family 内部保持各自排序，跨 Family 不比较原始
score，并交错填充结果。请求的 `max_bytes` 是最终输出的统一约束；Topic-only 场景可以返回完整 8 条紧凑命中。

## Configuration

第一版新增或使用以下部署级配置：

| 配置 | 默认值 | 语义 |
|---|---:|---|
| `runtime.topic_memory_schedule_seconds` | `None` | 未配置时关闭自动波次；大于 0 时为波次间隔；小于等于 0 为配置错误 |
| `runtime.topic_memory_source_window_limit` | `10` | 一个 Window 最多包含的 Source 数 |
| `runtime.topic_memory_history_max_candidates` | `20` | 历史 Topic 候选上限 |
| `runtime.topic_memory_history_rrf_threshold` | `70` | 0..100 归一化 RRF 接纳阈值 |
| `runtime.topic_memory_history_min_candidates` | `5` | 阈值后不足时的最小召回数 |
| `runtime.artifact_processing_max_workers` | `10` | global Worker pool 总并发 |
| `runtime.artifact_processing_worker_timeout_seconds` | `600` | 一个 Window Worker 的本地超时秒数 |
| `runtime.artifact_processing_role` | `all` | `all / api / background` |
| `inference.generation_model_context_window_tokens` | `125000` | 生成模型单次请求的总上下文窗口，包含输入和输出预留 |

Source Window token 上限固定派生为 generation context window 的 80%；Topic 单请求 context 预算为 100%。两个比例首版
不是公共配置。

Topic Memory 复用现有 generation model、generation timeout 和 generation max requests。向量部署还复用现有
Embedding model、Embedding profile、dimension、normalization、timeout 和 batch size。Probe、Planner、Evolver
与 Reconciler 使用同一个 generation model；分阶段模型选择留给后续 RFC。

检索形态在首个 Topic 发布后固定。尚无 Topic 数据时，初始化允许在 FTS-only 与 hybrid 之间切换，或选择其他兼容的
Embedding profile。新部署可以选择 FTS-only，或在启动时配置完整且匹配的 Embedding/vector
infrastructure
以启用 FTS、vector 和 hybrid。首版不支持把已有 Topic Heads 的 FTS-only 部署原地切换为向量部署，也不因后来增加
Embedding 配置而自动回填历史 Heads 或声明 vector/hybrid。该切换需要后续单独定义停写、投影创建、全量回填、完整性
校验和能力恢复流程；在该流程实现前，部署必须继续使用原有 FTS-only 配置或创建新的向量部署。

Runtime 使用向量配置打开已有 Topic 数据时，必须在 readiness 前验证每个当前 Head 已有完整且与配置 profile 匹配的
Topic-level 和全部 Detail-chunk 向量投影。任一 Head 只有全文投影、缺少部分向量或 profile 不匹配时，初始化以 typed
configuration error 失败；Runtime 不创建或回填这些历史向量，也不降级后继续声明 vector/hybrid。移除新增的向量配置后，
原部署仍可按 FTS-only 方式打开。没有现有 Topic Head 的新部署可以直接初始化为向量部署。

配置在进程启动时读取。OceanBase 多副本的 `all/background` 候选应使用一致配置，并在启动日志中记录有效值。

# Drawbacks

- Topic Memory 增加多次生成、两个或四个逻辑检索通道、后台进程和索引存储，成本明显高于现有 Memory。
- 自动演进可能错误新建或错误更新主题；不可变 Revision 与 lineage 提供审计能力，但不能自动保证语义质量。
- 只有完整索引才能激活 Revision，会增加写入延迟。
- Pending dirty set 增加 Source 写事务的写放大。
- 不保留分片 checkpoint 或持久 Job；失败可在持久额度内整窗重算，额度耗尽需要明确修复，同 Scope 尾部保留待处理。
- `global` Supervisor 统一资源控制，但未来多个重型 Family 共用 Worker pool 时可能成为瓶颈。
- Source 分段和中间归并增加模型调用次数；结构校验保护输入覆盖，但信息保真的措辞仍依赖模型，超长历史上下文仍可能失败关闭。

# Rationale and alternatives

## 独立 Family，而不是扩展 Memory Entry

一个 Topic 拥有独立 identity、完整 Detail 和渐进展开语义。把它塞进 Memory Entry 会混合两种粒度，并让版本、
检索和评估难以区分。因此 Topic Memory 与 Memory 共存。

## Probe-first，而不是固定 candidate-first

每个 Window 先生成完整候选 Topic 会增加所有处理的第一轮成本。Probe 足以低成本召回历史；完整新 Topic 的
第二次检索再弥补漏召回。临时 Topic 只用于超长 Work Item，不成为每个 Window 的固定步骤。

## 分层降级，而不是硬截断

全局材料能放下时直接演进；放不下时按 Work Item 分组；单个 Work Item 仍过长时才生成临时 Topic。这样正常
路径保留完整原文，超长路径才承担压缩成本。普通多 Source Window 不会因为预算而静默丢弃尾部 Source。

## Pending + Cursor，而不是持久 Job 状态机

Cursor 已经权威表达完成位置，Pending 只需要指出哪些键可能落后。每 Window 一条 Job 会重复表达进度，并引入
状态清理、阶段恢复和任务历史。本 RFC 不需要公开任务查询、取消或 checkpoint，因此采用可合并 dirty set。

## 一个 global Supervisor，而不是每个 Family 一套后台系统

首版只有 Topic Memory 使用新骨架。一个 global Leader 可以统一 Worker 和模型并发，而不提前建立路由系统。
未来拆组仍可复用相同 Pending、Cursor、Lease 和 Worker 协议。

## 当前部署的完整索引就绪后激活，而不是融合不完整 Revision

FTS-only 部署以两个全文通道完整作为激活条件。向量部署如果允许无向量的新 Revision 先参加全文检索，会让不同
Revision 拥有不同通道数，融合排名不可比较，因此保留旧 active Revision，直到新 Revision 的四个通道全部就绪。
两种部署都只查询完整 active projection，避免大型 Revision `IN` 过滤和临时评分补偿。

# Prior art

- [OpenViking](https://github.com/volcengine/OpenViking) 使用分层上下文、Session commit、持久队列和异步记忆提取；
  它证明了紧凑发现信息与完整内容读取分离的价值。
- [Hindsight](https://github.com/vectorize-io/hindsight) 的 Mental Models 将持续积累的 Memory 汇总成可刷新主题视图，
  并支持事件或计划刷新。
- [TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory) 使用异步队列、分布式协调和分层
  Memory processing，说明显式 flush 不应等待后续长链路完成。
- [Infini Memory](https://github.com/infinigence/Infini-Memory) 使用结构化正文边界、局部检索与命中后扩展，支持本 RFC
  的结构优先 chunk 和动态 snippet 设计。
- PowerContext RFC 0051 已定义 Experience/Skill 的精确 evidence、target Revision、Review 与 Head CAS；现有
  Experience incubation 也提供独立 Cursor、有界 Window、operation-local evidence IDs 和事务外生成。本 RFC
  复用这些原则，但增加自动历史检索、自动发布、完整索引屏障和多副本 Supervisor。

# Unresolved questions

当前范围没有阻塞 RFC 接受的未决设计。

以下边界已明确排除，不作为实现者自行选择的开放问题：

- 对历史 Topic 内容无限递归压缩或拆分的策略；
- 两个已有 Topic identities 的自动合并；
- 跨 Scope Topic 检索；
- 用户手动管理 Topic 的 create/update/delete/retire API；
- 可查询的后台任务、取消、分片 checkpoint 或工作额度之外的持久 retry 调度；
- 将已有 FTS-only Topic Heads 原地升级为向量部署，以及历史向量投影的离线回填；
- 独立 Topic Supervisor group 与在线路由迁移。

# Future possibilities

- 独立 Artifact 配置 RFC，允许部署或用户选择启用哪些 Family，并按 Scope 覆盖调度和预算。
- 多模型 RFC，允许 Probe、Planner、Evolver、Reconciler、Embedding 和 rerank 使用不同模型。
- 将 Experience incubation 与 Skill usage evolution 迁入 Artifact Processing Supervisor。
- global 出现瓶颈后增加 `topic`、`experience` 或 `skill` group；只有要求在线无停机迁移时再增加持久路由。
- 为超长历史 Topic 和递归协调设计专门的降级策略。
- 增加 Topic 人工纠正、回滚、retire、历史可视化和评估标注能力。
- 为已有 FTS-only Topic Heads 增加停写、向量投影回填、完整性校验和能力恢复的离线迁移流程。
- Topic Memory 开发完成并通过功能验收后，再设计并执行 LoCoMo 对比评测与调参，不把该评测作为本 RFC 实现验收条件。

## 生成内容准入

最终 proposal 在二次检索前及协调后、准备投影之前接受保守的内容准入检查。
可识别的编号占位正文和纯身份协调说明会导致整个 Window 被拒绝。
规则使用所引用的规范证据、所选准确历史内容及服务端分配的 ID；仅含标识符、短文本、停用词或词汇相似度低均不构成拒绝原因。
普通身份保留规则无需与证据逐字匹配。模板识别还要求有限模板词汇中的生成段落标签或所提供的内部 ID，协调措辞本身不构成拒绝依据。
常见句末标点、成对强调符号、包裹整个字段的行内代码及引用块不会使编号模板免于检查。
引用支持先检查原始字段，再允许移除这些外层展示格式，不删除标点，也不拼接证据字段。
工作项、协调组件及临时 proposal 等已知阶段 ID 在压缩和协调后仍保留给准入检查。
对于模板原文引用，概要与详情可以分别匹配不同的所引用 Source 或所选准确历史记录。
标题无需特定关键词，未引用 Source 与未选历史记录不能提供引用支持；纯编号占位正文仍会被拒绝。
这不是通用事实验证器，也不能证明语义质量。

`invalid_topic_placeholder` 与 `invalid_topic_coordination_content` 是记录在现有预算中的可恢复生成拒绝。
拒绝保留 Head、投影和 Source 游标；后续尝试消耗相同的持久化额度，耗尽后遵循现有终止前沿策略。
拒绝不能通过过滤 proposal 被转为成功 NOOP，也不能部分发布 Window。普通空结果仍使用正常 NOOP 语义，无额外模型调用。
检查仅访问当前有界 proposal、Window 证据及所选历史 Topic，不扫描 Scope；同批检查共享证据归一化结果。
Topic 正文与持久化 schema 保持不变。

主题记忆的七个阶段均使用提示定义版本 `v2` 和内置提示版本 `v3`，规定内容要求、证据边界和各阶段的空结果规则。
自定义提示保留这些要求，其示例使用运行时准入规则。

- Planner 输出的可选字段 `create_separately` 是 JSON 布尔值，默认 `false`。新建任务命中已选更新目标时，
  必须显式设置为 `true` 并省略 `candidate_id`。字符串和数字均无效。
- Evolve 输入的可选字段 `focus` 是字符串数组，用于区分共享证据的工作项。服务端绑定工作项目标，模型可省略 `candidate_id`。
- 在 Probe、Global、Temporary、Evolve 和 Reconcile 阶段，若当前阶段只看到一个不同的证据 ID，结果可省略 `evidence_ids`。
  有多个 ID 时，只有 Reconcile 能从唯一匹配且绑定不变的原样草稿继承引用。Reduce 在确认 `covered_indices` 完整覆盖后计算证据并集。
- Reconcile 可通过 `proposal_id` 或 `candidate_id` 识别已绑定的更新。可选数组 `keep_candidate_ids`
  默认为空。服务端为新草稿分配编号。

预算按实际选中的指令和 schema 核算。Auto 编译逻辑、其他 Artifact 家族、通用直接写入及已存储的主题修订维持现有契约。

自定义示例仅使用显式证据正文和所选历史 Topic 为模板引用提供支持，中间 proposal 只携带引用，不充当 Source 证据。
`reduce`、`reconcile` 或缺少足够显式证据及所选历史的 `evolve` 示例，即使重复中间输入中的模板文字，也会被拒绝。
请使用具体的解释性正文，或在阶段输入允许时提供支持证据；普通业务内容仍可通过。
已保存的自定义 Prompt 在解析使用时会再次检查。服务端保留已存储的示例 JSON 原文，
不兼容的示例以 `prompt_definition_incompatible` 失败。
