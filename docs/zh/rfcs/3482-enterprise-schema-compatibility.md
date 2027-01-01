---
title: "RFC 3482：企业建表规范与统一数据库迁移"
description: "界定现有表的改造范围、存量库的停写升级流程，以及新装和后续变更如何共用同一条迁移链并保留 DBA 扩展。"
---

- Proposal Name: `enterprise_schema_compatibility`
- Start Date: 2026-12-24
- RFC PR: [oceanbase/powercontext#3482](https://github.com/oceanbase/powercontext/pull/3482)

# Summary

本提案沿用 [RFC 1771](1771-unified-database-migrations.md) 的版本管理方式。**受管 seekdb 和 OceanBase 默认保留原生外键。** 禁用外键的部署可以选择应用检查。两种模式共用一条迁移链，均补齐缺失注释、保留业务时间精度，并允许附加兼容的审计列。维护者对每次业务变更只写一份增量定义，发布时比较相同配置下新装与升级的结果。

# Motivation

某个部署要求建表时禁止外键、表和列必须有注释，业务表还需记录创建人、创建时间、修改人、修改时间，审计时间精确到毫秒。DBA 能让 SQL 通过审核，应用却可能在重启或下一次升级时拒绝这个库。反过来，直接放开所有检查会让缺失的唯一约束、错误的字段精度或未完成的迁移进入运行时。

禁止外键的审批规则会使 DDL 无法通过审核，手工删除约束又会使启动校验失败。保留原生外键也可审核 SQL、由 DBA 执行变更、追加兼容扩展列，并由数据库保护直接 SQL 和应用写入。只有需要移除外键的部署才承担应用额外查询的开销。

在一次 [OceanBase 4.3.5.6 对照试验](https://github.com/oceanbase/powercontext/pull/3482#issuecomment-8177274796)中，创建带引用的 Scope 时，原生外键和应用检查的事务耗时中位数分别为 15.20 ms 和 28.91 ms。删除带一条级联引用的 Scope 时，两者分别为 12.03 ms 和 50.29 ms。每种配置下的每项操作按 6 种执行顺序共采集 360 次。这些数据只反映该负载下的仓储层事务耗时，不能推算端到端延迟。

重建检索索引的后台任务无法确定记忆的作者。追溯内容来源和操作责任时，应查阅 Source、Artifact 修订和访问审计事件。需要扩展审计列的部署自行明确记录谁的身份。新增时间列按排序、租约或审计用途选择精度。

以 `pc_scopes` 为例，DBA 加了四个可空审计列。下一版要新增一个业务列时，维护者应只写一次加列操作。升级前要能发现同名冲突，升级后原来的审计值必须还在。删除父 Scope 时，仍然要阻止留下悬空的子 Scope。能否同时满足这三点，决定了这套方案是否可持续维护。

# Guide-level explanation

## 1. 哪些库需要做什么

| 场景 | 操作者的动作 | 完成条件 |
| --- | --- | --- |
| 已发布的受管 seekdb 或 OceanBase 库 | 在维护窗口运行一次标准 Server 迁移。允许外键的部署保留默认的 `native` 模式 | 到达统一版本，约束与配置一致，原有数据和兼容扩展保留 |
| 全新 OceanBase 库 | DBA 审核目标版本的建表 SQL，在空库执行初始化任务 | 初始化业务配置、校验并登记版本后才可启动 |
| 全新嵌入式 seekdb | 本地初始化在持锁后使用同一生成机制 | 无须用户逐个执行历史建表脚本 |
| SQLite | 执行标准 Server 迁移 | 从 `v1_6_5` 升级到共用版本，保留 SQLite 表、索引和原生约束 |
| 已手工改过的库 | 先用目标发行包只读检查实际结构，区分允许的扩展和未知变更 | 差异均有明确处理方式后才允许写入 |

受管 seekdb 和 OceanBase 如需应用检查，在部署环境文件中设置 `POWERCONTEXT_SERVER_DATABASE_FOREIGN_KEYS=logical`。省略时使用 `native`。迁移、Server 进程和 SDK 客户端应使用同一模式。SQLite 保留原生约束。

本文描述拟议行为。已发布版本的支持范围和维护要求见[数据库迁移指南](../docs/operate/database-migrations.md)。范围限于受管 Server 存储，包含 SDK 对同一库的访问。独立的第三方存储、局部恢复工具的版本链和任意 MySQL 实例不因此获得新的支持承诺。

## 2. 现有表要改多少

盘点基线为 [PowerContext 1.6.5 的迁移资源](https://github.com/oceanbase/powercontext/tree/powercontext-v1.6.5/src/powercontext/builtin/persistence/migrations/server_resources)，对应 `v1_6_5`。该版本已包含 Dream 历史索引和两个访问关系索引，并按配置创建向量回填进度表和 Gateway 会话状态表。按 `MySQLSchema.required(bundle.head)` 的最终布局计数，排除了迁移中删除的历史表。下列各项有重叠。

| 对象 | 范围 | 统一改造 | 对存量数据的影响 |
| --- | --- | --- | --- |
| 默认受管表 | 74 张表、663 列，含 2 张保留的 Dream 历史表 | 为每张表、每列提供有业务含义的注释。已有非空注释保留 | 无业务回填，保留表内容和身份不变 |
| 外键 | 24 张子表、32 条关系，父子表去重后共 27 张 | `native` 保留全部 32 个外键。仅 `logical` 新增 12 个关联查询索引并移除外键。两种模式都保留原有索引，14 条级联删除、18 条限制删除，全部限制更新父键 | 迁移时查孤儿记录，不触发业务删除，不自动修复异常数据 |
| 业务时间 | 10 张表的 17 列 `DATETIME`、9 张表的 13 列 `DATETIME(6)` | 全部保留原精度。可选审计时间只需毫秒精度时可使用 `DATETIME(3)` | 无时间转换，不改变既有排序、租约边界和归档值 |
| 四项审计信息 | 默认 74 张表中有 10 张已使用 `created_by`、`created_at`、`updated_by`、`updated_at` 中的部分列名 | 不批量追加四列。DBA 按适用表扩展，先核对已有列含义 | 历史未知值保留为空，禁止用升级时间或当前账号冒充历史事实 |
| 版本控制表 | 另计 `pc_schema_revision(version_num)` | 补表和列注释，保留单列主键及版本语义，禁止附加列和触发器 | 仅由迁移器推进版本 |
| 可选对象 | 向量配置增加 4 表、23 列，含回填进度表，并改变 `pc_atomic_memory_current.embedding` 的布局。嵌入式 seekdb Code 增加 3 表、25 列。Gateway 会话状态增加 2 表、16 列 | 只创建已启用的对象。三者同时启用时共 83 表、727 列，不含版本表 | 保留已有向量、索引和 Code 数据。跳过两列存量向量的注释变更 |

**从 `v1_6_5` 直接升级且保持原存储配置时，无需搬迁或回填业务数据。** 实测 seekdb 在原地重述 `NOT NULL VECTOR` 列以补注释时返回错误 `1138`。因此，存量库保留 `pc_topic_memory_vector_topics` 和 `pc_topic_memory_vector_chunks` 两列 `embedding` 的原定义和原注释。原来没有注释的列仍为空，迁移程序不会为补注释复制或替换这两张表，也不会重新计算向量。两张表的表注释和其余列注释照常补齐。新建库仍为所有受管表和列提供注释。

不统一重命名存量表或索引，不替换主键，不转换字符集，企业规范本身不引入管理表。以下明细供升级评审使用。实现时以发布资源生成的差异清单为准，不能把本文的数字写成运行时判断条件。

<details>
<summary>展开 24 张子表涉及的 32 条外键</summary>

每行列出子表和对应的父表。多张子表并列时，每张都具有该行的关系。同一父表出现两次时按不同列组计数。

| 子表 | 删除父行时 CASCADE | 删除父行时 RESTRICT |
| --- | --- | --- |
| `pc_artifact_handles`, `pc_artifact_heads`, `pc_topic_memory_revision_publications` | — | `pc_artifacts` |
| `pc_artifact_lineage_artifacts` | `pc_artifacts` | `upstream_*` → `pc_artifacts` |
| `pc_artifact_lineage_sources` | `pc_artifacts` | `pc_sources` |
| `pc_artifact_publications` | — | `source_*` → `pc_artifacts`, `target_*` → `pc_artifacts` |
| `pc_artifact_source_locators` | `pc_artifact_lineage_sources` | — |
| `pc_artifact_tags` | `pc_artifact_heads` | — |
| `pc_candidate_heads` | `pc_candidate_versions`, `pc_scopes` | `result_*` → `pc_artifacts` |
| `pc_candidate_versions` | `pc_scopes` | `target_*` → `pc_artifacts` |
| `pc_context_bootstrap_receipts`, `pc_dream_runs`, `pc_recurrence_match`, `pc_recurrence_observation`, `pc_scope_external_references` | `pc_scopes` | — |
| `pc_memory_entry_heads` | — | `pc_memory_entry_versions` |
| `pc_profile_policies` | `pc_scopes` | `pending_candidate_id` → `pc_candidate_heads` |
| `pc_scope_bindings`, `pc_scope_creation_requests`, `pc_scope_settings` | — | `pc_scopes` |
| `pc_scope_context_references` | `pc_scopes` | `referenced_scope_id` → `pc_scopes` |
| `pc_scopes` | — | `parent_scope_id` → `pc_scopes` |
| `pc_topic_memory_active_chunks`, `pc_topic_memory_active_topics` | — | `pc_topic_memory_revision_publications` |

</details>

<details>
<summary>展开保留原精度的 30 个时间字段</summary>

| 表 | DATETIME(6) |
| --- | --- |
| `pc_artifact_processing_intents` | `claim_expires_at` |
| `pc_artifact_processing_queue` | `put_at` |
| `pc_artifact_tags` | `assigned_at` |
| `pc_artifacts` | `created_at` |
| `pc_context_prepare_diagnostics` | `started_at`, `finished_at` |
| `pc_profile_policies` | `updated_at` |
| `pc_source_collect_targets` | `updated_at`, `last_attempt_at`, `last_success_at` |
| `pc_source_runners` | `registered_at`, `last_seen_at` |
| `pc_topic_memory_revision_publications` | `published_at` |

| 表 | DATETIME |
| --- | --- |
| `pc_agent_skill_targets` | `enrollment_expires_at`, `last_seen_at`, `created_at`, `updated_at` |
| `pc_artifact_processing_binding_states` | `last_auto_wave_completed_at`, `last_schedule_checkpoint_at` |
| `pc_artifact_processing_leases` | `lease_expires_at` |
| `pc_context_bootstrap_receipts` | `created_at` |
| `pc_decision_observations` | `created_at` |
| `pc_portable_restore_receipts` | `updated_at` |
| `pc_skill_packages` | `created_at` |
| `pc_skill_publications` | `observed_at`, `updated_at` |
| `pc_topic_memory_work_blocks` | `blocked_at`, `retried_at` |
| `pc_topic_memory_work_budgets` | `started_at`, `finished_at` |

</details>

例如，`pc_topic_memory_revision_publications.published_at` 参与 Topic Memory 的排序和分页。两个发布时间的尾数分别为 `.123101` 和 `.123102`，改成毫秒后都可能变为 `.123`，原先的先后关系就丢失了。要求所有时间列一律改为毫秒的部署需要为这些字段申请例外。

## 3. 存量用户如何升级

以共享一个 OceanBase MySQL 模式数据库的多节点部署为例。使用目标发行包和原库外证据目录。常规升级保留 `oceanbase.env` 的原配置。如需移除原生外键，在制定计划前设置 `POWERCONTEXT_SERVER_DATABASE_FOREIGN_KEYS=logical`。将 `PLAN_ID` 替换为本次计划返回的值。

1. 在副本上演练，记录各表行数、DDL 耗时、锁等待、临时空间及恢复时间。分别估算数据库及维护证据的备份空间和 DDL 所需的额外空间。无业务回填也可能需要长时间维护。
2. 停止 API、后台进程、调度器、直接写库的 SDK 及其他写入者，暂停自动重启。固定一台维护主机，整个共享库只执行一次。
3. 用 `plan` 核对来源版本、待执行步骤、受影响表、保留的扩展、冲突和完整性检查范围。确认可恢复的数据库备份及配套维护证据后再执行 `apply`。
4. `verify` 通过后检查 `state=ready`、`readiness_scope=server` 和 `server_ready=true`。先启动一个新版实例，读回旧记录，验证新写、检索和删除约束，再启动其余新版节点。禁止新旧写入者混跑。

```bash
powercontext server db-migrate plan --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
powercontext server db-migrate apply --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host \
  --plan-id PLAN_ID --backup-confirmed --maintenance-confirmed --yes
powercontext server db-migrate verify --env-file oceanbase.env \
  --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
```

**在同一版本切换模式。** 已达到目标版本且保留原生外键的库可以按同一停写流程切换到 `logical`，版本号不变。首次启用向量前先完成此项操作。按通过校验的模式重启。仅将配置改回 `native` 无法恢复外键。若要撤销切换，须恢复切换前的数据库备份、配置和维护证据。

已有兼容扩展不需要删除。缺少原版本应有的外键、擅自改过时间精度或缺失维护证据的库不能自动认定为已升级。先依据原始备份和变更记录恢复到已登记状态，无法证明来源时停止。更早的受支持发行版先走已冻结的前置步骤，再执行同一个新增版本。若历史步骤本身违反当地 DDL 审核规则，须先获准执行这些步骤，不能用空库初始化脚本覆盖现有库。

新装、从 `v1_6_5` 直接升级或在同一版本切换到 `logical` 时，可用 `plan --export-sql NEW_FILE` 导出本次待执行的 DDL 供审核。若须由 DBA 执行，使用 `apply --external-ddl NEW_FILE` 逐条授权。每次返回 `awaiting_ddl` 后，DBA 执行本次文件中的一条语句，等操作结束再重新计划，用新文件继续。最后一条执行完仍要重新计划并运行 `apply` 以完成校验和维护。全程停写，不能同时使用 `--manage-service`。详见[数据库迁移指南](../docs/operate/database-migrations.md)。

首次在已有全文库中启用向量时，迁移还会创建向量存储，运行时负责回填历史向量。这项操作不支持 `--export-sql`、`--reviewed-sql` 或 `--external-ddl`。如果升级需要 DBA 逐条审批，请先保留全文配置完成升级，再单独安排首次启用向量。

### 中断与回退

MySQL 兼容 DDL 可能已经提交。假设迁移到 `logical` 时，进程在删除第 9 条外键后退出。恢复时需匹配执行前写下的意图、数据库身份、该操作的实际结果和剩余约束。确认远端操作已结束后，在原维护主机使用相同模式，按[中断恢复流程](../docs/operate/database-migrations.md)重新计划并续跑。若第 10 条也被人工删除，且没有相应意图，必须停止。

重复执行已完成的升级返回 `changed=false`。失败时保留停写状态和原恢复点，不能手改版本号或只换回旧程序。需要回退时恢复同一时点的数据库、配置和维护证据，使用匹配的旧版本验证后再恢复写入。若已开放新版写入，先处理备份之后的业务增量，避免覆盖新数据。

## 4. 下次加表、改表，维护者写几次

假设某次发布新增示例表 `pc_example`，下一次发布增加 `status`。以下是两次发布各自的 MySQL 变更示意，表名仅用于说明流程。

```sql
CREATE TABLE pc_example (
    id BIGINT NOT NULL COMMENT '记录标识',
    content TEXT NOT NULL COMMENT '记录内容',
    PRIMARY KEY (id)
) COMMENT='示例记录';
```

DBA 可以额外添加四列，以下是部署方的选择。PowerContext 的迁移仓库不保存这段 SQL。省略这些列的写入必须成功。

```sql
ALTER TABLE pc_example
    ADD COLUMN created_by VARCHAR(64) NULL COMMENT '创建人',
    ADD COLUMN created_at DATETIME(3) NULL COMMENT '创建时间',
    ADD COLUMN updated_by VARCHAR(64) NULL COMMENT '最后修改人',
    ADD COLUMN updated_at DATETIME(3) NULL COMMENT '最后修改时间';
```

下一次发布只需为这个后端登记一次加列操作。

```sql
ALTER TABLE pc_example
    ADD COLUMN status INT NOT NULL DEFAULT 0 COMMENT '状态，0 表示待处理';
```

| 升级前 | 迁移器应做什么 | 结果 |
| --- | --- | --- |
| 只有 `id` 和 `content` | 执行登记的加列操作 | 老记录的 `status` 为 0 |
| 已有四个审计列及其值 | 执行相同操作 | 同样得到 `status`，四列及原值不变 |
| DBA 已有一个名为 `status` 的列 | 在第一条变更执行前报告表、列和冲突原因，即使类型相同也停止 | DBA 先保留数据并更名，重新运行 `plan` |
| 直接新装后一版本 | 使用自动生成的最终建表 SQL | 建表时已包含 `status`，不重放两次发布的 SQL |

如果审核要求在第一条 `CREATE TABLE` 中就出现四列，DBA 可在审核阶段向新表定义末尾附加兼容列。迁移器只接受与登记语句相比**仅多出允许的列定义**的建表语句，仅提取新增列，由迁移器按原定义重新生成 SQL，拒绝额外语句和其他改动。审核内容有变化就重新生成 `plan_id`，不直接执行上传的 SQL。新装或后续升级中创建业务表时，在 `plan` 和 `apply` 中传入同一份 `--reviewed-sql FILE`。从 `v1_6_5` 升级到 `000` 且存储配置不变时，不会新建业务表。已有表的扩展由 DBA 单独维护。无需为其他表重新提供扩展，也没有按组织选择脚本的分支。

# Reference-level explanation

## 1. 一处定义变更，两个入口使用

**一套迁移指一条逻辑版本链，每个后端对一次业务变更只维护一份增量定义。** SQLite 和 MySQL 兼容后端仍有各自的方言入口。两种外键模式、已登记的历史来源、向量配置和 Code 配置共用同一目标版本。是否在计划中纳入关联查询索引和删除外键的操作，取决于所选模式。

| 产物 | 谁维护 | 用途 |
| --- | --- | --- |
| 业务变更和必要的数据任务 | 变更作者 | 在公共 `000` 中登记一次，包含列定义、注释、数据转换及校验。涉及引用时同时声明逻辑关系 |
| 目标结构、每步可恢复的结构及来源登记 | 构建工具根据版本链生成或校验，作者审查 | 供迁移器识别版本、检验执行结果和恢复中断操作 |
| 初始化 SQL 和升级审核清单 | 发布或计划阶段自动生成 | DBA 审核实际要执行的操作。生成文件不可反向成为下一次变更的来源 |
| 本地扩展 | 部署方 | 仅登记在该库的维护计划和证据中，不影响发行版本号 |

### 贡献者流程

1. 从最新冻结版本出发，首个结构变更创建公共 `server_resources/versions/000.py` 和 `server_resources/mysql/versions/000.py`。后续变更编辑同一草案，沿用现有 SQL、快照、领域任务与来源登记机制。路径相对于 `src/powercontext/builtin/persistence/migrations/`。
2. 每个配置下，所有受支持的来源路径须得到相同的目标结构。同步检查 SQLite 指纹、MySQL 中间状态、两种外键模式、向量和 Code 布局以及持久化兼容性说明。已发布的脚本和依赖保持原样。仅放宽注释解析且无持久化变更时无需空版本。
3. 冻结前从公共 `000` 生成并核对新库 SQL。发布时依次运行 `make version-bump`、`make schema-freeze` 和 `make release-check`，均指定 `VERSION=X.Y.Z`。冻结工具同步更名已登记资源并检查冻结历史。只允许已发布版本作为存量升级来源。
4. 从干净安装和实际升级两端分别读取实库结构和领域状态，比较受管部分。生成 SQL 漂移、遗漏新列或新增一条部署专用版本链均阻止发布。

### 如何从一次变更生成完整建表 SQL

对于 MySQL 兼容后端，每步登记的增量 SQL 是唯一手写的 DDL 来源。开发者将变更及每步恢复布局登记在 `schemas/mysql-000.json`，将表和列说明登记在 `schemas/mysql-comments-000.json`。构建工具在临时 seekdb 中重放冻结历史、公共 `000` 及领域任务，从实库提取最终建表定义，剔除当前库名、计数器等实例状态，保留显式指定的建表属性、注释和索引。每步的校验布局仅用于对照，不能单独用来反推 SQL。例如，`v1_6_4` 的 `pc_artifact_processing_queue` 声明了 `TABLE_MODE = 'EXTREME'`，现有结构比较会忽略该选项。生成和实库对照时须单独检查此类属性。无法还原时阻止发布，不能再手写一份初始化脚本补差异。

```bash
uv run --locked --extra seekdb python scripts/schema_mysql_initialize.py --write
uv run --locked --extra seekdb python scripts/schema_mysql_initialize.py
make schema-check
```

第一条命令从 `logical` 布局生成共用的 `schemas/mysql-initialize-000.json`。新装 `native` 库时，迁移器省略额外的 12 个索引，并按登记内容创建外键。仅允许更新未发布的 `000`。第二条命令重新执行迁移并比对生成文件。`make schema-check` 静态检查两条来源路径（默认来源和 1.4.0 桥接来源）、两种外键模式、向量、嵌入式 Code 和 Gateway 会话状态的 32 种组合，比较受管列、索引、表模式、注释和引用关系。实库升级与恢复仍需单独验收。

### 新库为何可以跳过历史 DDL

[现有 MySQL 迁移器](https://github.com/oceanbase/powercontext/blob/powercontext-v1.6.5/src/powercontext/builtin/persistence/migrations/mysql.py)逐版本执行并校验。旧版本有创建外键后按名称查找并删除的步骤。在禁止外键的空库上，即使最后一步会删除外键，第一条建表语句也可能被拦截。

`db-migrate` 使用实库重放得到的建表定义和已登记的引用关系，直接生成所选模式的目标结构。`native` 模式先建父表再建子表，并创建外键。`logical` 模式创建关联查询索引，整个新装过程无需先建外键。两种模式均按已启用的配置补充可选对象。向量维度等值在计划阶段按登记配置固定。禁止直接拼接历史 SQL、按文本删掉外键或调用 ORM 自动建表代替迁移。

1. 仅在确认目标为空且无未结束维护操作后生成初始化计划。计划绑定数据库身份、发行版本、配置和实际 SQL 摘要。已有业务对象的库进入原有识别流程。
2. 维护任务受锁保护。自动执行和 DBA 工单使用同一份计划。自动和外部执行都在每条 DDL 前将操作意图、语句摘要、预期前后状态持久化到库外，确认实库后才授权下一条。仅有待执行的版本号不足以恢复。只允许继续同一任务已确认的步骤，未知的半成品库不能直接接管。
3. 建表后先核对完整结构，确认没有计划外的业务数据。目标版本登记可安全重试的空库初始化任务，复用领域逻辑，直接写入 Processing 配置、授权初始版本、检索投影版本、Topic 检索形态和适用的向量配置。对每项初始状态检查缺失、重复和配置冲突。不得假设已存在旧版本的中间记录。
4. 最后一条 DDL 完成后，将初始数据写入、逻辑关系和领域校验、`pc_schema_revision` 版本登记放在同一个数据事务中。提交后写入兼容后续升级的版本校验信息和库外完成证据，标明走的是空库初始化。若提交前中断，核对已建结构后重试事务。若已提交但证据未写完，须先匹配原意图并复验版本及数据，再补证据，不得重复初始化或手填版本号。后续升级只读取同一条增量链。

## 2. 外键模式与存量注释

### `logical` 模式如何保证删除和写入行为

`native` 模式由数据库执行引用约束，应用跳过额外的父记录查询。`logical` 模式由 PowerContext 在受管事务内执行以下规则。

新增版本从旧布局提取并审查 32 条关系，冻结子表列组、父表列组、空值规则和更新、删除动作。未来关系随业务变更一起登记。迁移校验按该清单检查，避免[当前验证器](https://github.com/oceanbase/powercontext/blob/powercontext-v1.6.5/src/powercontext/builtin/persistence/migrations/mysql_schema.py)在实库外键消失后失去检查依据。关系定义随包发布，无须新增数据库表。

- **新增或改动引用**。所有写入路径，包括批量导入、后台任务和恢复，都要在同一事务内按稳定顺序锁定父键、核对完整组合键并写入子记录。保留原有可空语义及 CHECK 约束，禁止跨 Scope 错配。锁冲突按现有事务边界处理。
- **删除或修改父键**。同样锁定父记录并读取最新的引用状态。先确定级联范围和限制删除的引用，再按依赖顺序处理子记录。任一限制不满足则整体回滚。存在引用时禁止修改被引用的键。自引用和多级级联必须覆盖并发插入、删除和失败重试。
- **例子**。若 A 通过 `pc_scope_context_references` 引用 B，删除 A 时清理 A 发出的引用。只要这条引用仍存在，就要拒绝删除 B。并发写入引用和删除 B 必须串行判定，不能同时成功并留下孤儿。直接绕过受支持写入路径的 SQL 失去数据库外键保护，需限制写权限。
- **离线检查**。停写后按完整键执行反向存在性检查，发现孤儿记录即停止。迁移前后各核验一次。日常启动只做已有就绪检查，不增加逐条关系的全表扫描。

### 迁移器的执行顺序

1. 预检全部待执行变更，记录约束的结构身份和真实名称，确认反查索引、扩展依赖和可用空间。核对自动生成的外键索引，必要时先登记并创建能支持反查的普通索引，不能按名称猜测或一并删除。
2. 切换到 `logical` 时，先新增 12 个关联查询索引。按子表和列组、父表和列组及动作唯一定位约束，逐步删除并核对其余约束，名称不明确时停止。`native` 模式跳过新增关联查询索引和移除外键这两项操作。
3. 使用已登记定义补缺失的表和列注释。需要重述列定义时，保留原类型、精度、字符集、排序规则、默认值、空值及其他属性。对比变更前后的结构，防止注释操作意外改变字段。跳过存量 Topic 向量表的两个非空 `embedding` 列，保留原定义和注释。
4. 完成维护前校验目标结构、扩展保留和领域数据。仅在版本升级时推进版本号。同一版本切换模式也要记录实际执行的语句和每步预期结果的摘要。即使日常校验忽略注释文本，恢复时仍要单独核对注释是否已写入，不能把注释步骤误判为完成。

## 3. 启动校验与扩展边界

启动、`plan`、`apply`、`verify` 和中断恢复共用同一套结构比较规则。正常启动只读检查存量库，不执行修补。仅版本号一致还不够。`native` 模式要求具备已登记的全部外键，`logical` 模式要求具备已登记的关联查询索引且无物理外键。比较时保留实际结构用于恢复和差异诊断，另取受管部分与配置对应的目标定义比较。

| 对象 | 允许的差异 | 必须拒绝的情况 |
| --- | --- | --- |
| 受管对象 | 表和列的普通注释文本、既有规则允许的后端显示差异 | 缺表、缺列、改类型或精度、破坏标识符排序规则、改变主键、唯一性、CHECK、必需索引或已登记的约束 |
| 额外业务列 | 可空，或非空且具备已验证可用的非空默认值 | 无法省略写入、同名冲突、生成表达式或无法解析的修饰符 |
| 审计默认值 | 兼容的常量，及仅限扩展时间列且精度一致的 `DEFAULT CURRENT_TIMESTAMP(3)` | 任意函数、依赖会话的表达式、未经支持的自动更新行为 |
| 额外索引和对象 | 不改变约束语义的独立普通索引和无依赖的独立表 | 新增唯一性限制、受管表触发器、未登记外键或会阻碍迁移的依赖 |
| 控制与特殊对象 | 版本表仅允许注释差异。保留表、向量与 Code 对象按各自登记规则验证 | 通过业务表扩展规则跳过专用校验 |

解析器只剥离语法位置明确的普通 `COMMENT`，未知语法依旧拒绝。发布时检查新建库的每张受管表和每个受管列都有注释。运行时允许 DBA 改写说明文字。迁移计划需要检测计划生成后的实库变化，发现与已批准内容不符时重新计划。

写入、读取、复制和恢复显式列举受管列。按列位置写入的路径须先修正或保持专用限制。四列可以保存部署方提供的值，PowerContext 不保证自动获取最终用户身份，也不将数据库账号当作业务操作者。扩展列不自动加入业务 API 或可移植归档。要求完整审计历史的部署需另行管理审计记录。

### 修改、重命名和重建表

- **普通加列或建索引**。计划检查整个升级区间内的新增名称，保留本地列和普通索引。额外列不能满足尚未执行的受管变更。只有原任务的维护证据可以证明某步已经提交。
- **改名、删列或改类型**。先查依赖该列的本地索引及其他对象。存在冲突时在第一条写操作前停止，列明对象和处理建议。禁止自动丢弃、覆盖或把本地列纳入受管结构。
- **必须重建或删除整表**。重建时按实库保留兼容列的定义、注释、值及索引，按明确的键映射复制。切换前核对行数、键集合和每个扩展值，保留可恢复的原表。无法建立无损映射或整表删除会丢失扩展时，须先由 DBA 迁出相关数据并消除冲突，再生成计划。

## 4. 交付与验收

本提案不改变 HTTP、SDK 业务接口或业务表的主键。运维侧扩展现有迁移计划，支持输出审核 SQL、核验附加列、记录外部执行进度和初始化空库。以上是新增的维护能力，不能假设当前 CLI 已支持这些操作。

先完成注释解析、扩展保留与差异预检。在真实无外键库上独立验证应用侧完整性，并在保留外键的对照库上运行同组并发和删除用例，避免数据库约束掩盖遗漏。移除外键、补齐注释和新库生成路径一起通过验收后，方可发布统一目标版本。后续每个结构变更沿用以下检查。

| 验收场景 | 必须证明 |
| --- | --- |
| 从空库安装和从已发布版本升级 | 在真实 seekdb、OceanBase MySQL 模式上按相同配置比较结构、初始化不变量和关联规则。覆盖两种外键模式、受支持来源、向量开关和适用的 Code 配置，SQLite 通过原有升级测试 |
| 同一版本切换模式 | 停写后从 `native` 切换到 `logical`，在删除外键后中断、恢复并校验。确认版本号不变，重复执行无变更，配置不匹配时拒绝启动，禁止自动反向切换 |
| 连续两次变更 | 分别在无扩展和有四个带值审计列的库上建表示例、再加列。使用同一组发布资源，旧值逐项保留，新版读写、重启和再次升级成功 |
| 冲突与恢复 | 同名列、未知默认值、与配置模式不符的外键和扩展索引依赖在写前被发现。逐步注入 DDL 提交后中断、初始化登记中断和注释变更中断，验证能恢复或明确拒绝 |
| 参照完整性 | 覆盖全部 32 条关系、空引用、自引用和多级级联。并发插入子记录与删除父记录，检查事务回滚、孤儿检测和限制删除 |
| 历史数据 | 升级前后逐项核对 Scope、Artifact 版本、时间精度、分页、队列和检索结果。旧向量可读取，原业务身份不重分配 |
| 运行时开销 | 同一后端分别使用原生外键和应用检查，交替执行相同的带 Source 引用的记忆写入。验证两者都拒绝孤儿记录，报告 SQL 数、事务耗时中位数和 p95。另行测试并发写入 |
| 升级成本 | 按代表性数据量记录 DDL、关联检查和领域数据校验各自的耗时、锁等待与空间峰值，发布维护窗口估算依据 |

# Drawbacks

无扩展的存量用户也要安排一次维护。选择 `logical` 的部署需由应用控制并发，承担额外查询开销并限制直接 SQL 写入。全表注释、反向查找和表重建的实际成本取决于后端与数据规模。只维护一条升级链仍需要验证不同配置和扩展组合。

# Rationale and alternatives

- **所有部署都要求使用原生外键**。数据库约束覆盖全部写入方，但禁止外键的部署需要先申请豁免才能安装 PowerContext。
- **所有部署都移除外键**。这会让全部受管部署承担额外查询的开销，并让直接 SQL 写入失去数据库外键保护。
- **复制向量表以补齐历史注释**。这样可以满足所有列都有注释的要求，但要额外写入全部向量并重建索引。仅为补注释承担这些维护成本并不划算。
- **按部署维护两套迁移**。每次新增表、修复数据或恢复中断都要对照两条历史，长期容易遗漏。
- **只放宽启动校验**。仍会在建表审核和后续升级时遇到冲突，也无法保护已经失去外键保障的数据。
- **为所有表固定增加四列并统一到毫秒**。这会把局部的命名要求带入所有部署，造成历史归属不清和时间精度损失。
- **保留一条升级链并生成初始化 SQL**。第一次改造需要额外工作，此后变更作者只描述业务变化。生成物可从已冻结的定义复现，部署方只维护自身的附加要求。

# Prior art

[RFC 1771](1771-unified-database-migrations.md) 已规定统一版本链、停写维护和库外证据。本提案沿用这些约束，调整空库初始化方式，并把[现有结构兼容判断](https://github.com/oceanbase/powercontext/blob/powercontext-v1.6.5/src/powercontext/builtin/persistence/migrations/mysql_schema.py)扩展到注释、审计列以及升级时的保留检查。

# Unresolved questions

- 审核 SQL 与 DBA 执行结果由现有 CLI 通过哪种文件格式交换，才能在不同审批平台上复核同一份计划？
- 哪些后端版本需要将同一维护窗口内的注释变更分批执行？发布前需要用真实大表确定执行策略。

# Future possibilities

如果部署方需要由应用填写审计身份、自动维护最后修改时间，或将扩展列随可移植归档迁出，可分别定义身份来源、更新语义和归档兼容规则。首期不提供任意 SQL 改写、客户专用迁移分支或在线混合版本升级。
