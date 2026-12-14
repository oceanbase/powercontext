---
title: "RFC 3196：Artifact 向量在线补算"
description: "单 Server 部署下在服务运行期间补齐 Atomic Memory 和 Topic Memory 的历史 embedding；在必要的存储准备后保持读取与全文检索可用，历史向量核验完整后再开放对应 family 的向量召回。"
---

- Proposal Name: `artifact_vector_online_backfill`
- Start Date: 2026-12-07
- RFC PR: https://github.com/oceanbase/powercontext/pull/3196
- Tracking Issue: https://github.com/oceanbase/powercontext/issues/3188

# 摘要

当前受管 Server 在启动时校验向量配置、存储结构和历史向量完整性。已有纯文本库直接新增 `EmbeddingProfile`，或启用向量的
family 存在缺失向量的历史记录时，不能通过启动校验。本文面向单 Server 部署，讨论首次配置 `EmbeddingProfile`，以及已有
`EmbeddingProfile` 的部署升级后某个 Artifact family 新增向量能力这两种场景的历史向量补算。

本文的目标是避免历史向量计算占用整个停服维护窗口，在满足必要的存储维护要求后，让服务能够在补算期间提供读取和全文检索，
并在历史向量完整后开放对应 family 的向量召回。

# 动机

用户可能已经在纯文本部署中积累了大量 Artifact。修改 `server.env` 配置 `EmbeddingProfile`，只改变了运行配置，已有受管库的向量存储声明、结构和历史数据并不会因此自动满足启动要求，Server 会拒绝启动。另一个需要支持的场景是：部署已有
`EmbeddingProfile`，升级后某个此前只有全文检索能力的 Artifact family 新增了向量能力，该 family 的历史记录也需要补齐向量。

历史向量的计算耗时受数据量、文本长度、模型吞吐和限流影响。如果在停服维护窗口内等待全部向量计算完成，
原本可用的读取与全文检索会长时间中断；反之，在历史向量尚未完整时直接开放向量召回，又会漏召回尚未补齐的内容。

同时，服务运行期间 Artifact 会持续发生新增、修订、删除或生命周期变更。补算写回必须保证向量与当前仍可召回的内容一致，
不能让已删除或已退出召回的记录重新被召回，也不能把旧 revision 的向量写给新 revision。

要在服务运行期间补齐历史向量，需要明确三个问题：

1. 首次启用或升级时，谁负责准备向量存储。
2. 服务启动后，谁负责发现缺失、执行补算并恢复中断任务。
3. 补算与正常写入并发时，如何保证结果仍对应当前内容，以及何时可以开放向量召回。

# Guide-level explanation

## 本文用到的概念

| 名称 | 本文中的含义 |
| --- | --- |
| Artifact 类型（family） | 例如 Atomic Memory、Topic Memory。本文按类型独立判断是否开启向量召回 |
| Scope | Memory 所属的业务范围。一个类型的补算覆盖数据库中的全部 Scope |
| revision | 同一个 Artifact 的内容版本。修订生成新 revision，旧内容作为历史保留 |
| head | 记录 Artifact 当前 revision 和生命周期状态的行，保存在 `pc_artifact_heads` |
| projection | 从正文生成、供检索使用的衍生数据，包括全文检索数据和向量 |
| EmbeddingProfile | 当前生效的 embedding 模型及向量维度等配置声明，保存在 `pc_server_storage_profile` |
| Runtime | 执行写入与召回的运行时；每个进程在自己的内存中保存向量就绪态，后台子进程的初始化规则见执行载体章节 |
| Backfill Manager | 本 RFC 新增的内部组件，隶属于 Server Runtime，负责补算任务发现、后台执行、完整性核验与内存就绪切换 |

## 范围与职责边界

首期覆盖**单 Server 部署**下的受管数据库，支持 Atomic Memory 和 Topic Memory，后端为 SQLite（sqlite-vec）、
嵌入式 seekDB 和 OceanBase。补算使用当前生效的 `EmbeddingProfile`，覆盖目标 family 的全部 Scope；
不同 family 分别判断是否补齐，Atomic Memory 完成后即可开启向量召回，无需等待 Topic Memory。

部署前提与写入边界：维护期间须停止全部写入者。完成升级或首次启用后，本文保证通过升级后的 Server 及其后台子进程执行的写入遵守同步向量发布规则，不支持旧版本进程或绕过该规则的直连程序继续写入。

系统职责严格拆分为两层：

- **Migration / Schema 层（`db-migrate`）**：负责准备受管数据库的向量表、列、索引、触发器，维护已有的
  `pc_server_storage_profile` 声明，并建好补算状态表 `pc_vector_backfill_state` 的表结构。
  `db-migrate` 不调用 embedding 模型，也不创建、推进或重置补算任务。
- **Server / Runtime 层（Backfill Manager）**：服务启动时根据当前已启用的 `EmbeddingProfile` 和支持向量的 family，
  核对 `pc_vector_backfill_state`：已完整则立即启用向量召回；存在历史缺失则自动创建并运行后台补算任务，
  失败时发出告警日志，重启后自动断点续跑，完成全量核验后直接在主进程内存中开启该 family 的向量召回。

首期明确排除以下范围：多 Server 副本协同、在线或离线更换模型、停用 embedding、将已 `ready` 的 family 在线退回未就绪、
按 Scope 独立开关、手动暂停/恢复命令、第三方插件接入、为全部历史 revision 保存向量，以及正常写入改异步 embedding。

## 场景一：首次配置 embedding

适用于数据库已经受管、当前尚未登记 `EmbeddingProfile` 的单 Server 部署。

1. 修改 `server.env`，按现有[配置向量检索](../docs/workflows/configure-vector-search.md)文档同时设置模型、稳定的
   profile ID、向量维度及连接参数。
2. 停止全部写入进程，按现有[数据库迁移](../docs/operate/database-migrations.md)文档执行 `db-migrate plan` 和
   `db-migrate apply`（备份策略 `auto` / `manual` / `skip` 及 OceanBase 维护参数均沿用既有规范）。`db-migrate apply`
   准备向量结构和存储声明并完成迁移校验，不调用 embedding 模型；停服时间仍包含所选备份、结构准备和校验，但不包含历史向量的模型计算。
3. 执行 `powercontext server run` 启动服务。Backfill Manager 自动检查各支持向量的 family，发现历史向量缺失即启动后台补算。
   补算期间，正常写入携带完整向量，未就绪 family 自动走全文检索；核验通过后，Runtime 直接在内存中切换为 `ready`，无需重启服务。
4. 通过 `/v1/capabilities` 查看各 family 的补算与就绪状态。

> 若仅修改 `server.env` 就直接启动 Server，启动检查会拒绝，并提示先完成向量存储准备。

## 场景二：已有 EmbeddingProfile，升级后某个已有 Artifact family 新增向量能力

适用于已有 `EmbeddingProfile` 的部署：升级后，某个原本只有全文检索能力的 Artifact family 新增向量能力，其历史 Artifact
尚无对应向量。`server.env` 和 `EmbeddingProfile` 保持不变。

1. 停止 Server 与全部写入进程，按现有安装方式更新 PowerContext。
2. 按现有 `db-migrate` 升级流程执行 `plan`、`apply` 和 `verify`。升级迁移复用已有模型配置为新 family 准备向量结构，不调用
   embedding 模型，也不影响其他已就绪 family。`db-migrate verify` 验证迁移后的存储要求，它通过不等于历史向量已补齐；在线补算的完成状态由 Server 启动后的完整性核验决定。
3. 执行 `powercontext server run` 启动服务：原有完整的 family 保持向量召回，新增向量能力的 family 存在历史缺失时自动后台补算，
   核验完整后自动开启向量召回（各状态的详细启动初始化规则见参考级说明第 3 节）。

若升级时部署尚未配置 `EmbeddingProfile`，目标 family 保持 `absent`，不建专用向量对象，也不触发补算。

## 从存储准备到补算完成的主流程

单 Server 下的完整流程如下：

```mermaid
sequenceDiagram
    participant U as 用户
    participant M as db-migrate
    participant D as 数据库
    participant R as Runtime 与 Backfill Manager
    participant E as embedding 模型

    alt 首次配置 embedding
        U->>M: 改完 server.env，停写并执行 db-migrate apply
        M->>D: 准备向量结构、声明与校验过渡
    else 已有模型，升级后已有 family 新增向量能力
        U->>M: 停写升级程序后执行 db-migrate apply
        M->>D: 按已有 profile 准备新 family 向量结构
    end

    Note over U,M: 若未执行迁移直接启动 Server，启动准入拒绝并提示运行 db-migrate apply

    U->>R: 启动 powercontext server run
    R->>D: 读取 pc_vector_backfill_state
    alt 已有匹配的 completed 记录
        Note over R: 直接置内存 ready，不进入补算
    else 尚无状态记录，且只读完整性核验已通过
        R->>D: 写入 completed
        Note over R: 直接置内存 ready，零模型调用
    else 首次发现历史向量缺失，或存在 running / verifying / failed 记录
        R->>D: 记录或恢复任务状态，内存保持未就绪
        loop 按 Scope 分批限流补算（单次模型请求仅含一个 Scope，verifying 恢复则跳过扫描）
            R->>D: 短只读事务读取一批待补算记录
            R->>E: 计算缺少的 embedding
            E-->>R: 返回向量
            R->>D: 锁定 head，核对 revision 后同事务写回向量与游标
        end
        R->>D: 从 head 出发做全量完整性核验
        R->>D: 提交 family completed
        Note over R: 更新主进程内存 ready，召回切到向量/混合检索
    end
```

## 正常写入与召回行为

无论通过接口直接写入 Memory，还是由后台处理器消费 Source 后生成或修订 Memory，正常写入继续同步计算向量：

```text
准备正文；Topic Memory 同时准备 chunks
→ 调用 embedding 模型并等待结果（此时不持有数据库事务）
→ 开启事务，检查 revision 和生命周期
→ 同一事务写入正文、head、全文检索数据和向量
→ 提交，新的 revision 才可见
```

模型调用失败时，本次写入或修订失败，不发布缺少向量的新 revision；数据库提交失败时，正文与向量一起回滚。
这样在历史补算期间到达的新写入不会继续制造缺少向量的记录。

下表说明正常写入和公共召回行为；后台抽取是否继续执行，按第 5 节的后台处理规则判断。

| Artifact 类型的向量就绪态 | 正常新增、修订 | 自动选择检索方式的召回 | 显式向量或混合查询 |
| --- | --- | --- | --- |
| `absent`（未启用向量） | 保存正文和全文检索数据 | 全文检索 | 返回现有的“未启用”错误 |
| 未就绪（`running` / `verifying` / `failed`） | 按当前 `EmbeddingProfile` 计算向量，与正文一起提交 | 全文检索 | 返回“向量未就绪”；HTTP 503 |
| `ready`（已核验完整） | 继续计算向量，与正文一起提交 | 按配置使用向量或混合检索 | 正常执行 |

显式文本查询始终走全文检索。某个 family 未就绪时，即使查询文本的 query embedding 命中缓存，也不能启用向量召回。
`ready` 只表示历史向量完整；后续单次查询遇到模型超时或失败，仍沿用现有错误与降级策略，不重新触发历史补算。

## 状态观测与失败处理

补算随 Server 启动自动运行。用户通过状态接口确认各 family 是否正在补算、已经完成或因错误停止；失败时保留已提交进度，
修复故障并重启 Server 后继续执行。

- **状态查询（`/v1/capabilities`）**：通过 `/v1/capabilities` 查看各 family 的状态：`absent` 表示未启用向量；
  `running` 表示正在补算；`verifying` 表示正在检查完整性；`failed` 表示本次补算已停止，需要查看错误分类和告警；
  `ready` 表示可以使用向量召回。
- **失败记录**：补算发生不可恢复错误（如数据异常、模型配置错误或重试耗尽）时，将对应 family 标为
  `failed`、保留已提交的向量与断点进度，并记录结构化错误日志。补算失败本身不影响读取与全文检索。
- **修复后重启续跑**：运维排查修复外部故障（如恢复模型额度、修正网络或连接参数，不改变 `EmbeddingProfile`）后重启
  `pc server`，Backfill Manager 自动从已提交断点恢复执行，无需重算已完成提交的批次。

# Reference-level explanation

## 1. 迁移层与启动准入

受管数据库的向量配置声明继续复用已有表 `pc_server_storage_profile` 与 `ServerVectorProfile`
（`profiles/vector.json`），不引入额外的全局状态表。

### 启动准入判定

以下是本 RFC 拟调整的启动准入规则。`stored = None` 表示按现有读取规则判定数据库尚未登记 `EmbeddingProfile`，
不包括声明损坏。`prepare_server_storage()` 对比 `stored = read_embedding_profile(connection)` 与
`configured = configured_embedding_profile(settings)`：

| 数据库 `stored` | 配置 `configured` | 启动行为 |
| --- | --- | --- |
| `None` | `None` | 按仅启用全文检索的受管库正常校验并启动 |
| `P1` | `P1` | 校验 Schema、指纹与内容完整性后启动 |
| `None` | `P1`（场景一） | 拒绝启动（`migration_required`），提示停写后执行 `powercontext server db-migrate apply` |
| `P1` | `P2`（换模型） | 拒绝启动（`embedding_profile_mismatch`），提示不支持更换模型 |
| `P1` | `None`（停用） | 拒绝启动（`embedding_profile_mismatch`），提示不支持停用模型 |

SQLite、嵌入式 seekDB 与 OceanBase 共用同一套判定语义。

### `db-migrate` 的准备与校验边界

- **首次启用过渡**：当受管库尚未登记 `EmbeddingProfile` 但配置了有效 `EmbeddingProfile` 时（即使数据库 schema revision
  已是最新），`db-migrate plan/apply` 须将其识别为合法的一次性向量结构启用变更，并在停写期间完成：
  1. 创建对应后端的向量表、列、索引和触发器，写入 `pc_server_storage_profile`。
  2. 将已有合法 `fts` 声明（`pc_topic_memory_retrieval_shape`）转换为 `hybrid` 和当前模型指纹；没有 Topic Memory
     历史记录且声明尚未初始化时，可以创建声明；已有 Topic Memory 却缺少声明时，仍按数据异常拒绝。保留已有正文、
     chunks、发布时间和全文索引。该声明表示存储形制，是否开放向量召回仍由 Runtime 内存就绪态决定。
  3. 复用现有迁移恢复机制，记录并识别首次启用的未完成转换；向量结构或 profile 已写入，不表示转换已经完成。
  4. 中断恢复时按后端既有恢复流程重新生成计划并续执行（例如 OceanBase 按现有要求确认旧远端执行结束并提供
     `--acknowledge-previous-run`），仍核验来源配置和历史 checksum，不无条件覆盖校验值。
  5. 只有向量结构、profile 声明和维护记录全部核验通过后，才允许 Server 正常启动。
- **升级新增 family**：对应版本的数据库迁移脚本检测到 `pc_server_storage_profile` 存在时，按该 profile 创建新 family
  的向量结构；不清空其他 family 向量，也不创建、推进或重置 `pc_vector_backfill_state`。
- **区分合法缺向量与数据异常**：`db-migrate verify`、`server_vector_domain.validate`（对 `pc_vector_backfill_state`
  仅作只读检查）以及 Runtime 启动校验（如 `atomic_index.validate_current`、`TopicMemoryRepository.initialize`）放开的**仅限**“历史记录缺少向量（Atomic 为 `NULL`，Topic 向量表缺行），且该 family 在 `pc_vector_backfill_state` 中尚未标记为 `completed`”。以下异常仍必须严格拦截：
  - 已有向量的 `profile_fingerprint` 与当前模型不匹配或维度长度错误；
  - `pc_atomic_memory_current` 缺失正文 projection，或 Topic 缺失 `pc_topic_memory_active_topics` /
    `pc_topic_memory_active_chunks` / `pc_topic_memory_revision_publications`；
  - 向量表结构、触发器或检索形制声明（`pc_topic_memory_retrieval_shape`）损坏。

## 2. 读取与写回的数据表

补算只补齐当前可召回 revision 的向量，不修改正文、revision、head、lineage、发布时间、已有 chunks 和全文索引。

| 现有表 | 作用 | 在线补算处理 |
| --- | --- | --- |
| `pc_artifacts`、`pc_artifact_heads` | 正文与当前 revision、生命周期状态 | 按 head 定位当前记录；写回前锁定 head，不修改 head |
| `pc_atomic_memory_current` | Atomic Memory 当前检索数据，主键 `(scope_id, artifact_id)` | 仅更新当前 revision 的 `embedding`、`profile_fingerprint`、`embedding_input_hash`，三列同事务提交 |
| `pc_topic_memory_active_topics` | 当前 Topic 的 revision、标题、摘要和全文字段 | 读取标题与摘要作为输入，保留原行 |
| `pc_topic_memory_active_chunks` | 当前 Topic 的 chunk 文本、序号、偏移和 `policy_version` | 按原序号读取 chunks，不重新分块，保留原行 |
| `pc_topic_memory_vector_topics`、`pc_topic_memory_vector_chunks` | Topic 及其 chunks 的向量记录 | 将同一 revision 的 Topic 向量和全部 chunk 向量在单事务中写入 |
| `pc_topic_memory_revision_publications` | 已发布 revision 的发布时间 | 核对已发布状态，不修改发布时间 |

输入构造与模型指纹完全复用正常写入路径：
- **Atomic Memory**：输入为 `kind + "\n" + text`，复用 `atomic_memory_profile_fingerprint()`。
- **Topic Memory**：为 `title + "\n" + summary` 和每个已有 chunk 文本分别计算向量，复用
  `topic_memory_embedding_profile_fingerprint()`。因 Topic 向量表不保存 `embedding_input_hash`，执行器在内存中记录本次读取的
  revision、标题、摘要及全部 chunk（序号、文本、偏移、`policy_version`）的输入摘要，写回加锁后重新核对，确保模型结果仍对应原输入。

各后端写回方式沿用现有实现：

| 后端 | Atomic Memory | Topic Memory |
| --- | --- | --- |
| SQLite | 更新 `pc_atomic_memory_current` 后，由现有触发器在同事务中同步 `pc_atomic_memory_current_vec` | 同事务维护两张 vector 表及 `pc_topic_memory_topic_vec`、`pc_topic_memory_chunk_vec`（通过 `vector_id = rowid` 关联） |
| seekDB / OceanBase | 写入 `pc_atomic_memory_current.embedding`，由数据库维护原生向量索引 | 直接写入两张 vector 表的 `embedding` 列 |

## 3. 补算状态表与初始化生命周期

新增一张表 `pc_vector_backfill_state`（按数据库迁移规范累积到未发布 revision `000`），每个支持向量的 family 最多一行。
表结构由迁移层创建，迁移校验可只读其完成状态；**记录的创建、推进、核验与状态更新由 Runtime / Backfill Manager 独占**：

| 字段 | 说明 |
| --- | --- |
| `family`（PK） | Artifact family 名称（如 `atomic-memory`、`topic-memory`） |
| `profile_fingerprint` | 该 family 对应的模型指纹（复用各 family 自身指纹算法） |
| `status` | `running`、`verifying`、`failed` 或 `completed` |
| `cursor_json` | 已连续提交的扫描游标 `(scope_id, artifact_id)` |
| `progress_json` | 已处理、已写入、各类跳过和失败的累计计数 |
| `last_error_code` | 最近一次失败的脱敏错误分类（不含正文、凭据或原始 provider 报错） |
| `verified_at` | 完整性核验通过的时间戳 |
| `updated_at` | 最近一次状态或进度提交时间 |

未配置 `EmbeddingProfile`（即 `stored = None` 且 `configured = None`）时，Runtime 直接在内存中将各支持向量的 family 设为
`absent`，不读写 `pc_vector_backfill_state`，也不启动补算。Server 通过存储准入并确认 `EmbeddingProfile` 已启用后，
Backfill Manager 对每个已注册支持向量的 family 执行以下初始化：

| 启动时 `pc_vector_backfill_state` 状态 | 启动行为 |
| --- | --- |
| `completed` 且 `profile_fingerprint` 匹配 | 通过启动准入后，Backfill Manager 复用匹配的 `completed` 记录，直接构造内存 `ready`，不额外执行补算完整性扫描 |
| 行不存在（首次启用、升级新增 family，或已有全量向量库升级到本版本） | 按第 5 节同一完整性核验标准执行只读核验（不调用模型）：发现历史向量缺失即插入 `running` 行、内存标为未就绪并转入后台补算；全部可召回记录均有效且完整时才写入 `completed` 并标为 `ready`（0 次模型调用）；发现数据损坏、指纹不匹配或非法向量数值则报错拦截 |
| `running`（上次进程退出或重启中断） | 内存标为未就绪，后台任务自动从 `cursor_json` 续跑 |
| `verifying`（上次在核验阶段中断） | 内存标为未就绪，重新执行完整核验，不凭阶段标记直接发布 `ready` |
| `failed`（上次遇到错误停止） | 内存标为未就绪，记录告警日志，并从 `cursor_json` 自动重试恢复（保留已提交向量与进度）；若再次失败则维持 `failed` 并告警 |
| `profile_fingerprint` 与当前模型不一致 | 视为异常状态，拒绝启动 |

> 若单 Server 进程在模型返回后、数据库提交前崩溃，重启后该批次会被重新计算，可能产生重复模型费用；写回幂等校验确保数据本身安全。

## 4. 扫描、分批限流与并发写回

### 扫描与限流

- 执行器按 `(scope_id, artifact_id)` 固定顺序分页读取当前 head，在短只读事务中读取正文与检索数据后立即释放连接；先跳过已有完整匹配向量的记录，再将缺失项组成模型请求。
- 每个模型请求仅包含单个 Scope 的输入，沿用该 Scope 的推理隐私检查与用量归属（`model_usage_observer`）。
- 将同一 Scope 内的多条 Atomic Memory 记录合批。若单个 Topic Memory 超出单次请求上限，则分多次请求，待所有向量校验通过后，将 Topic 及其所有 chunk 向量一起提交。
- 等待模型期间不持有数据库连接、事务或 head 锁。
- `cursor_json` 只推进到“此前所有批次均已成功提交”的连续位置；乱序完成或前序批次失败时，绝不越过未完成批次推进游标。跳过须记录原因（revision 变更、不可召回、向量已完整）；模型失败或非法输入不得记为跳过。

历史补算使用独立于在线 `embedding_batch_size` 的配置。

| 配置项 | 默认值 | 含义 |
| --- | --- | --- |
| `batch_size` | `20` | 每页扫描的 Artifact head 数 |
| `request_max_items` | `10` | 每次补算请求的最大输入条数，独立于在线批量大小 |
| `request_max_tokens` | `8192` | 每次模型请求的最大估算输入 token 数（未显式设置时受模型声明的 `embedding_input_tokens_per_batch_limit` 限制） |
| `concurrency` | `1` | 补算模型请求的最大并发数（`1` 为串行，`> 1` 使用有界流水线） |
| `requests_per_second` | `1` | 模型请求的最大发起速率 |
| `commit_max_vectors` | `5`（SQLite）/ `20`（seekDB、OceanBase） | 每次写回事务提交的最大向量数（超出上限的单个 Topic 仍原子提交） |
| `write_pause_ms` | `30`（SQLite）/ `10`（seekDB、OceanBase） | 每个写回分片提交后暂停的毫秒数，暂停时不持有锁或事务 |

已完成批次中的每个写回分片均遵循下文的写回协议。

在 seekDB 和 OceanBase 上，仅当数据库和模型服务均有余量、在线流量可承受更高的尾延迟时，才同时提高并发与请求速率。
调优这两项时保留默认写回暂停。实测结果和默认配置的选择依据见[第 6 节](#实测结果与默认配置分析)。

### 并发写回协议

单 Server 内，在线 API 写入、后台抽取子进程与补算执行器可能并发修改同一个 Artifact。所有写路径统一通过
`ArtifactRepository.lock_heads()` 锁定同一条 `pc_artifact_heads` 记录（seekDB / OceanBase 使用 `SELECT ... FOR UPDATE`，
SQLite 使用不改 revision 的 `UPDATE` 取得写锁），并遵守固定加锁顺序；SQLite 下每批写回事务保持足够短以降低写锁争用。

单批模型结果返回后的写回步骤：

1. 开启写事务，锁定本批 head（若某条 head 已被删除导致批量加锁缺失，回滚后排除该项、记录跳过并重试其余项）。
2. 在持锁后读取当前 `revision`、生命周期与 `governance_generation`（seekDB / OceanBase 须读取持锁后的最新数据，不能沿用旧快照）。
3. 若 revision 已变、Artifact 已删除或不再可召回，丢弃该条旧结果并记为跳过，不重新插入正文或全文索引。
4. 读取当前 projection 核对输入内容（Topic 核对正文与全部 chunks 的摘要及 `policy_version`）；若 revision 未变但内容/chunks 不匹配，回滚整批并将该 family 状态置为 `failed`（数据异常）。
5. 若当前 revision 已有完整匹配向量则跳过；否则按后端规则原子写入该 revision 的全部向量字段及关联表。
6. 在同一事务中更新 `pc_vector_backfill_state` 的进度计数与连续游标，提交并释放锁。

| 并发场景 | 结果 |
| --- | --- |
| 正常修订先提交 revision 2 | 补算加锁后发现 revision 1 已过期，丢弃旧结果；revision 2 的向量已随正常修订提交 |
| 补算先锁住 revision 1 | 正常修订等待锁；补算提交后，正常修订再一起提交 revision 2 的正文与向量 |
| Memory 被 forget / retire 但 revision 未变 | 持锁检查生命周期与治理状态后丢弃结果，不会让已退出召回的数据重新进入向量索引 |
| Topic Memory 从 3 个 chunks 修订为 4 个 | 整组旧结果丢弃，不会凭相同 `chunk_ordinal` 混写到新 revision |

## 5. 完整性检查、执行载体与内存就绪切换

### 完整性核验

扫到末尾或处理计数达标都不等价于补齐。扫描完成后，执行器将状态置为 `verifying`，在同一数据库一致性快照下、从
`pc_artifact_heads` 出发分批核验所有当前应参与召回的记录（不能只扫向量表，也不能仅比对行数）：

- **Atomic Memory**：
  - current projection 的 `revision` 与 head 一致；
  - `profile_fingerprint` 与该 family 当前模型指纹一致；
  - `embedding_input_hash` 与当前 `kind` 和 `text` 重新计算的摘要一致；
  - `embedding` 满足当前 profile 的维度、数值有效性和归一化要求。
- **Topic Memory**：每个可召回 Topic 及其全部已有 chunks 在同一 revision 下与向量表一一对应、模型指纹匹配且无旧 revision 残留，同时 Topic 及每个 chunk 的向量均满足上述维度、数值有效性和归一化要求。
- **后端结构**：原生向量索引或 SQLite `vec0` 映射与主表一致，无缺失结构或 Scope 错配。

为缩短快照持续时间并减少与在线流量的争用，核验以有界批次对权威记录、投影、标签和后端辅助条目执行非锁定读取（不使用
`FOR UPDATE`），启动时的缺失检查则在遇到第一条缺少向量的记录时立即结束，仅在单条探测未发现向量缺失时才切换到批量扫描。

核验期间允许正常写入（因新写入必带完整向量）。若核验发现遗漏向量，将遗漏项重新补算后再核验；若发现正文/chunks 损坏、错误模型指纹或非法向量数值，则置为 `failed` 并告警。

核验通过后，在短事务中将 `pc_vector_backfill_state` 更新为 `status = 'completed'` 并写入 `verified_at`；事务提交成功后，
直接更新主进程 `BuiltinRuntime` 内存中的就绪态，该 family 立即开放向量/混合召回。

### 执行载体与进程边界

Backfill Manager 作为 Server `lifespan` 托管的进程内异步任务运行，复用数据库连接池、embedding 模型和用量记录器，
完成后直接更新主进程内存。

停服时停止派发新批次；取消模型等待中的批次；已进入写回事务的批次结束为提交或回滚后释放资源，只有已提交进度用于重启恢复。

- **主进程召回路径**：`index.capabilities` 保持启用以支持正常写入；公共搜索、context 准备、多轮召回等所有检索入口在开启读事务前，仅从当前进程内存读取就绪快照决定检索方式（不查状态表），并在该读事务生命周期内保持一致，避免旧事务快照中途切到向量。
- **后台抽取子进程（`ArtifactProcessingSupervisors`）**：单 Server 下，`ArtifactProcessingSupervisors` 会按窗口派生短生命周期子进程（如 `run_family_worker`、`run_topic_memory_worker`）。每次 Worker 调用启动时获取该次调用使用的就绪快照（若通过 worker spec 传递，须按每次调用更新，不能永久复用 Server 启动时的旧状态）。主进程补算完成后，已经运行的子进程可以继续使用原来的全文检索判断，后续调用获取新状态。

后台处理规则如下，适用于已配置 `EmbeddingProfile`、对应 family 尚未 `ready` 的情况。此时 Atomic Memory 的
`atomic_memory_related_mode=auto` 按当前向量是否就绪自动选择检索方式（未就绪时走全文检索，与公共自动召回语义一致）；
显式配置为 `vector` 或 `hybrid` 时，是否允许退化为全文检索由现有配置 `atomic_memory_related_fts_fallback` 决定，不改变这两个配置的默认值。

| 后台操作 | `atomic_memory_related_mode` | `atomic_memory_related_fts_fallback` | 对应 family 尚未 ready 时 |
| --- | --- | --- | --- |
| Atomic Memory 自动抽取（含相关记忆查重/归并） | `auto` 或 `fts` | 任意 | 使用全文检索，继续处理 |
| Atomic Memory 自动抽取（含相关记忆查重/归并） | `vector` 或 `hybrid` | `true` | 使用全文检索，继续处理 |
| Atomic Memory 自动抽取（含相关记忆查重/归并） | `vector` 或 `hybrid` | `false` | 暂缓本次处理 |
| Topic Memory 历史候选召回 | 不适用 | 不适用 | 使用全文检索，继续处理 |
| Topic Memory 二次检索与相关组协调 | 不适用 | 不适用 | 使用全文检索，继续处理 |

“暂缓”指在调用抽取模型前结束本次尝试，不推进 Source 消费位置，保留待处理工作，由后续调度重新检查就绪状态。
不让 Worker 长期等待，不因等待消耗模型请求预算，也不将未就绪记为不可恢复错误；同步触发同一处理流程时采用相同规则。
Atomic Memory 默认配置为 `auto + false`，因此尚未 `ready` 时仍以全文检索继续后台抽取（新写入的 Memory 仍同步计算并提交向量）；
仅在显式要求 `vector` 或 `hybrid` 且禁止 FTS 降级时暂缓后台抽取，Source 采集和直接新增、修订 Memory 仍可继续。

Topic Memory 的上述规则仅控制历史候选搜索，不停用 embedding 模型；本次新内容的向量仍正常计算并随正文提交。
对应 family 变为 `ready` 后，后续调用恢复原配置决定的检索方式，已经开始的调用保持其启动时的就绪快照。

## 6. 耗时估算、实测结果与可观测性

假设待补算向量输入共 N 条（每条 Atomic Memory 为 1 条，含 8 个 chunks 的 Topic Memory 为 9 条），每次模型请求 B 条，
单次请求耗时 L，并发 C 个请求，理想模型耗时约为 `N / B × L / C`。不同 Scope 不可合批、限流、重试、数据库写锁与最终全量核验会增加总耗时。

| 假设每批 10 条、单批 500ms（示例值，非实测） | 单并发 | 4 并发理想值 |
| --- | --- | --- |
| 1 万条向量输入 | 8 分 20 秒 | 2 分 5 秒 |
| 10 万条向量输入 | 83 分 20 秒 | 20 分 50 秒 |

### 实测结果与默认配置分析

#### 测试条件与边界

测试通过 HTTP 访问单个受管 Server，使用 1024 维真实模型 `qwen3.7-text-embedding`。标准数据集包含 512 条 Atomic 记录、
16 个 Topic 和 166 个 chunk（694 条历史向量）。SQLite 另测了 4-Scope 数据集，以及包含 2,000 条 Atomic 记录、50 个 Topic
和 540 个 chunk 的规模测试集。OceanBase 使用 4.6.1.0 版本和 2 CPU、6 GiB 的租户。并发在线流量合计 13.5 QPS
（Atomic FTS 8、Topic FTS 2、Atomic `auto` 2、Atomic `create` 1、Atomic `revise` 0.5），另有 `/v1/capabilities` 轮询。
共享主机上的实测用于观察各后端内部的在线争用，不用于跨数据库排名，也不构成生产延迟保证。

#### 实测结果

模型服务接受了 20 条输入，耗时约 4.9 s，输入为 21 条时返回 HTTP 400，验证了单次请求最多 20 条的硬上限。

表中 `C` 为补算请求并发数，`RPS` 为补算请求发起速率，`commit` 为每个写回分片的向量数上限，`pause` 为提交后暂停时间，
`items` 为单次模型请求的条数上限。HTTP 至就绪耗时从 HTTP 可用起算，直到两个 family 均报告 `ready`。
破折号表示此处未列出耗时。除非另有说明，P95 倍数均相对于同轮无补算基线。原生后端的对照数据既有单次结果，也有中位数，
用于描述实际观察到的取舍，不用于单独归因于某一配置项。

| 后端 | 补算配置 | HTTP 至就绪耗时 | 在线失败与延迟 |
| --- | --- | --- | --- |
| SQLite（`sqlite-vec`） | `C=1, RPS=1, commit=5, pause=30ms, items=10` | 3 轮标准测试为 115.7–132.2 s | 标准、4-Scope 和规模测试均无查询或写入失败。Atomic FTS P50 在标准集从 49 ms 升至 61 ms，在规模集从 77 ms 升至 112 ms。规模测试的分阶段 P95 检查通过 8/8 项，但标准测试未通过全部检查。 |
| SQLite | `C=1, commit=5, pause=0ms` | — | 无查询或写入失败，但 FTS 和写入 P95 多次超过测试门槛，达到基线的 2.2–3.2×。 |
| SQLite | `C=2` 或 `C=4`，`commit=5, pause=30ms` | — | 两种配置均在 3 轮中出现 3 次在线写入失败（HTTP 500，`SQLITE_BUSY`）。`revise` P95 达 2.7–7.5 s，单次请求最长耗时 10.35 s。 |
| SQLite | `C=1, commit=5, pause=30ms, items=20` | 149.9 s，慢于 `items=10` | `running` 阶段在线 P95 达基线的 2.28–2.87×。 |
| 嵌入式 seekDB | `C=2, RPS=2, commit=20, pause=10ms` | 中位数 50.5 s，串行单次为 158.8 s | 3 轮均无查询或写入失败，向量完整性为 100%。`running` 阶段 P95 分别为 Atomic FTS 2.60–2.89×、`create` 1.78–2.22×、`revise` 1.43–2.88×。 |
| 嵌入式 seekDB | `C=2, RPS=2` 或 `C=4, RPS=4`，均为 `pause=0ms` | 相比带暂停的 `C=2` 测试无明显提升 | 在线 `running` 阶段 P95 高于 `C=2`、`pause=10ms` 的测试。 |
| OceanBase | `C=2, RPS=2, commit=20, pause=10ms` | 中位数 49.9 s，串行单次为 160.7 s | `running` 阶段 P95 倍数的中位数分别为 Atomic FTS 1.71×（1.52–2.73×）、Topic FTS 1.62×（1.39–3.31×）、`create` 1.64×、`revise` 1.44×。就绪后的 ANN 超时见下文。 |
| OceanBase | `C=2, RPS=2, pause=0ms` | 84.6 s，慢于 `pause=10ms` | 在线 `running` 阶段 P95 超过配对的 `pause=10ms` 测试的两倍。 |
| OceanBase | `C=4, RPS=4, pause=0ms` | 相较带暂停的 `C=2` 测试提升很小 | 写入尾延迟约为带暂停的 `C=2` 测试的两倍。 |

- **分批非锁定核验** 512 条 Atomic 记录的耗时中位数在 seekDB 为 1.44 s，在 OceanBase 为 1.18 s。
  两个原生后端的 Topic 核验耗时均约为 0.50 s。在另一个包含 2,520 条 Atomic 记录和 50 个 Topic 的 SQLite 数据集上，
  Atomic 核验执行了 55 条 SQL（约 2.9–4.4 s），Topic 核验执行了 35 条 SQL（约 0.6 s）。
- **真实模型崩溃恢复** 在三种后端均通过。首个含 5 条向量的分片提交后，以 `SIGKILL` 终止 Server，
  重启后保留已提交的向量，已提交项的模型重算次数为 0，最终达到 `ready`。
- **OceanBase 就绪后超时** 发生在 `REPEATABLE READ` 下的并发近似最近邻（ANN）查询。查询在 HNSW 索引自动重建前后
  遇到内部 `-5627`（`OB_SCHEMA_EAGAIN`）Schema 缓存重试，直至触发 10 s 查询超时（`4012`）。
  没有重建与查询重叠的基线测试中，363 次查询的失败次数为 0。时间上的关联不能证明重建本身导致了超时。

#### 从实测结果推导默认配置

三种后端统一默认使用 `concurrency=1`、`requests_per_second=1`，以限制后台补算与在线流量的争用。提高并发会在 SQLite
上引发写入失败。在 seekDB 和 OceanBase 上，`C=2, RPS=2` 缩短了补算时间，但相较无补算时仍提高了在线尾延迟。
只有数据库和模型服务均有余量、在线延迟符合部署预算时，才显式启用。实测的 `C=4` 组合没有带来足以抵消在线影响的收益，不推荐使用。

模型请求和数据库写回都需要控制节奏。SQLite 的 `commit_max_vectors=5` 限制单个分片持有写锁时的工作量，
`write_pause_ms=30` 则让在线写入有机会在分片之间取得写锁。seekDB 和 OceanBase 使用 `commit_max_vectors=20`
分摊事务开销，使用 `write_pause_ms=10` 在提交之间给在线请求留出处理时间。在所测配置中，非零暂停比连续写回更能保护在线 P95。
暂停发生在事务之外，单个 Topic 仍原子提交。

扫描分页和模型请求上限独立于在线 `embedding_batch_size`。`batch_size=20` 限制单页读取的 head 数。单次模型请求中，
`request_max_items=10` 限制输入条数，`request_max_tokens=8192` 限制估算 token 数。将条数设到模型服务上限未能改善 SQLite
的表现，因此不将服务上限作为吞吐量调优目标。如果模型每次最多接收少于 10 条输入，部署者需显式调低 `request_max_items`。
模型声明的每批 token 上限会限制 `request_max_tokens` 的自动值，显式配置超过该上限时会被拒绝。

实现验收时需实测并报告：不同输入长度下模型耗时中位数与 P95、每秒写入向量数、限流/重试次数、补算对在线查询延迟的影响，
以及最终全量核验的耗时与资源占用。

### 向量补算状态接口

`/v1/capabilities` 新增可选对象字段 `vector_backfill`，以 Artifact family 名称为键。本 RFC 的内置 Server 为
`atomic-memory` 和 `topic-memory` 均返回条目；字段缺失表示 Runtime 未提供这项状态，不能解释为 `absent`。
每个条目包含以下两个必需字段：

| 字段 | 类型与含义 |
| --- | --- |
| `status` | 字符串，固定为 `absent`、`running`、`verifying`、`failed` 或 `ready`；含义见指南级说明中的状态观测 |
| `last_error_code` | 可为 `null` 的字符串；接口仅在 `failed` 时返回脱敏错误分类，其他状态返回 `null` |

响应中的相关部分示例：

```json
{
  "vector_backfill": {
    "atomic-memory": {
      "status": "running",
      "last_error_code": null
    },
    "topic-memory": {
      "status": "ready",
      "last_error_code": null
    }
  }
}
```

接口复用 `Capabilities.extraction` 的内存动态刷新模式，不查询数据库也不调用模型；实现时同步更新
`openapi/powercontext.yaml` 与生成代码。持久化状态变更提交成功后再更新对应内存状态，数据库的 `completed` 对外映射为
`ready`。首期报告阶段状态和失败原因，不承诺完成百分比或剩余时间。

现有 `search_modes` 来自 Atomic Memory 的检索能力，需要与 `vector_backfill` 从同一次内存快照构造：Atomic Memory
尚未 `ready` 时只报告可用的 `auto` 和 `fts`，就绪后再报告其支持的向量模式。Topic Memory 已就绪不能使 Atomic Memory
提前报告向量可用；内部用于正常写入的 `index.capabilities` 保持启用。

### 日志与指标

遵守[可观测性规范](../development/observability.md)，通过 `log_safely` 记录启动、完成、重试和 `failed` 告警日志；
严禁记录正文、模型输入、向量、凭据或敏感路径；新增结构化字段按规范登记。

## 7. 验收要求

| 范围 | 必须验证的行为 |
| --- | --- |
| 启动准入与引导 | 尚未登记 profile 的受管库配置 embedding 后直接运行 `server run`，明确拦截并提示执行 `db-migrate apply`；换模型或停用模型明确报 `embedding_profile_mismatch` 拒绝 |
| 场景一（首次启用） | `db-migrate apply` 创建向量结构、写入 `pc_server_storage_profile` 并将已有合法 Topic `pc_topic_memory_retrieval_shape` 转为 `hybrid`（不调模型）；首次启用中途中断后按后端既有恢复流程重生成计划并续执行完成（核验历史 checksum）；启动后自动补算，期间 FTS 可用、正常写入带向量，完成后内存自动开启向量召回 |
| 场景二（升级新增 family） | `db-migrate apply` 复用原 profile 建新 family 结构；启动后已有完整 family 恢复 `ready`（有 `completed` 则免补算扫描，无行则零模型核验后登记），新 family 自动补算 |
| 老库兼容与空库快路径 | 已有全量向量的库或空库首次启动时，按第 5 节完整核验标准确认无误后直接记 `completed` 并 `ready`，0 次模型调用；非法向量（如不满足归一化的全零向量）不能通过核验 |
| 异常识别 | 错误 `profile_fingerprint`、维度不符、已有 Topic 历史却缺声明、缺失正文或 chunks 在迁移与启动校验中被严格拦截，不会误走在线补算 |
| 正常写入与并发写回 | 模型失败不发布缺向量 revision；加锁先后顺序不混写 revision；已 forget/retire 的记录不会重新进入向量召回；已删除 head 不阻塞同批其余项；Topic chunks 变更丢弃旧结果且不重切分 |
| 核验与断点恢复 | 扫描完必经从 `pc_artifact_heads` 出发的全量核验；提交前后崩溃、乱序完成、失败重启均从连续已提交游标恢复；失败批次不被跳过 |
| 召回与子进程一致性 | 主进程召回路径零状态表查询；公共自动召回未就绪时走 FTS，显式向量/混合查询返回 503，query embedding 缓存不绕过检查；每次子进程调用获取当前就绪快照，已开始的调用保持原快照 |
| 后台处理配置 | 逐项覆盖第 5 节后台处理表；Atomic Memory 的 `auto` 与 `fts` 在允许/禁止 FTS 降级下均使用全文检索继续处理，`vector` 和 `hybrid` 分别验证允许与禁止 FTS 降级的情况；暂缓发生在抽取模型调用前，不消耗模型请求预算、不推进 Source，后续调度就绪后恢复，同步触发采用相同规则；Topic 两条历史候选搜索路径使用 FTS，新内容仍带完整向量发布 |
| 能力暴露与告警 | `/v1/capabilities` 从内存返回两个 family 的 `vector_backfill` 状态，不查库或调用模型；仅 `failed` 返回错误分类，缺少字段不视为 `absent`；Atomic Memory 的 `search_modes` 与同次快照一致，不受 Topic 就绪提前影响；失败触发脱敏告警日志 |
| 多后端 | SQLite 文件库（sqlite-vec）、真实嵌入式 seekDB、真实 OceanBase 分别验证 DDL、事务、锁等待、映射与回滚 |

验收报告需区分模拟模型、真实模型与真实数据库的验证范围。

# 缺点

- 后台补算与在线写入、查询共享模型额度和数据库资源，可能产生资源争用；完整性核验需要扫描目标 family，中断恢复或发现遗漏时可能重复核验。SQLite 写锁和核验读事务对在线请求的影响需通过实测确定。
- 补算批次在模型返回后、数据库提交前因进程崩溃而中断，重启后该批需重算，可能产生重复模型费用。

# 相关文档

- [RFC 1771：统一数据库迁移](1771-unified-database-migrations.md)：受管库 Schema 校验、备份与升级流程。
- [RFC 1809：Atomic Memory](1809-atomic-memory.md)：revision、生命周期与正常修订。
- [RFC 1417：Topic Memory](1417_topic_memory.md)：同一 revision 的 Topic 与 chunks 原子发布。
- [RFC 1803：Artifact search projections](1803-artifact-search-projections.md)：正文权威数据与检索 projection 的分离。
- [RFC 1515：Artifact processing supervisor](1515_artifact_processing_supervisor.md)：Server 后台子进程调度与并发写入边界。

# 未解决问题

SQLite、seekDB 和 OceanBase 均已采用保守默认值。适用于专用高容量部署的更高吞吐量默认值，以及 OceanBase 自动重建 HNSW
索引与一致性快照下的并发向量读取之间的相互影响，仍需在运行中验证。

# 未来可能性

- 多 Server 部署的任务协调和就绪状态传播，可由后续独立提案设计。
- 更换或停用 `EmbeddingProfile` 涉及向量生命周期维护，不由本文规定其存储转换和恢复流程。
- 其他可独立演进的方向包括：手动暂停/恢复控制、正常写入异步 embedding、第三方插件接入与按 Scope 独立就绪。
