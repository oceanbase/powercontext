---
title: 数据库迁移
description: 了解数据库迁移命令、备份策略、服务启停及当前验收范围。
---

# 数据库迁移

本指南面向 PowerContext 运维与部署人员，介绍如何通过统一迁移命令安全升级 SQLite、嵌入式 seekDB 与 OceanBase（MySQL 模式）数据库。

PowerContext 使用 Alembic 管理受管数据库版本，仅在目标库中新增一张控制表 `pc_schema_revision(version_num)`。程序升级与数据库迁移分离执行，所有表结构变更均通过随包发布、不可改写的 revision 显式完成。

## 当前可用范围

`powercontext server db-migrate status/plan/apply/verify` 默认选择 `--bundle server`，并按显式环境文件中的部署配置连接目标数据库。

完整 Server 框架通过两个归一化检查点接入共享迁移链：

- **1.3.0**：`s1300 → s1400 → s1401 → s1402 → v1_4_1_004 → v1_4_1_005 → v1_4_1_006 → v1_5_0_001 → v1_5_0_002 → v1_5_0_003 → v1_5_0_004 → v1_5_0_005 → v1_5_0_006 → v1_6_0 → v1_6_3 → v1_6_4 → v1_6_5`
- **1.4.0**：通过独立冻结的来源桥接接入，`r1400 → s1400 → s1401 → s1402 → v1_4_1_004 → v1_4_1_005 → v1_4_1_006 → v1_5_0_001 → v1_5_0_002 → v1_5_0_003 → v1_5_0_004 → v1_5_0_005 → v1_5_0_006 → v1_6_0 → v1_6_3 → v1_6_4 → v1_6_5`

应用发布版本与 schema revision 分别编号。1.4.0 发行包的 Candidate 结构已是当前格式，但其 Topic 尝试状态仍需通过 `r1400` 桥接。两条路径均保留既有引用和历史，在相同配置下到达相同的受管目标结构。

只有结构、领域数据、搜索视图与任务校验全部通过，迁移才会返回 `state=ready`、`readiness_scope=server` 与 `server_ready=true`。具体平台与后端组合的发布支持状态见[安装与运行](../get-started/install-and-run.md)。

使用受管存储时，Server 父进程、SDK 和 `db-migrate verify` 会完整校验领域业务表。内置后台工作子进程在冷启动时跳过领域业务表和运行时投影扫描，仍会检查数据库布局、Schema 修订版本、可移植恢复收据和 Processing Schema 就绪状态。如果 Topic 检索形态的单例记录缺失，或与当前检索形态、嵌入配置不符，工作子进程会拒绝启动。SQLite 工作子进程还会检查本地维护历史。

### 1.3.0 与 1.4.0 来源路径差异

升级前须先停止全部写入者。两条来源路径的处理差异如下：

| 对比项 | 1.3.0 路径（`s1300`） | 1.4.0 路径（`r1400`） |
| --- | --- | --- |
| **Dream 任务排空** | 必须先排空 queued/running Dream 任务；新版不执行旧提示词契约，终态任务保留原始 payload | 原样保留兼容的当前任务，仅在维护窗口内使旧 worker lease 失效 |
| **Candidate 表处理** | 转换 Candidate 并保留旧表为 `pc_retained_dream_candidate_heads` 与 `pc_retained_dream_candidate_versions` | 原样保留当前格式的 Candidate heads、versions 与 payload；建两张空保留表以统一目标结构 |
| **历史字段与容量** | 历史 Artifact 新增的来源时间与操作者字段保持未知，既有 Source 引用不变；需为视图重建、备份与保留副本预留容量 | 写入前校验当前 Processing 声明、Dream payload 身份与待处理 intent |

两条路径都会保留待处理 Processing intent 计数、fencing 旧 worker lease，并按登记规则保留原有自动处理选择。

### 历史库兼容与归一化规则

SQLite、嵌入式 seekDB（自 `0.1.0` 起引入）与 OceanBase 共用同一套历史兼容归一化路径：

- **宽松结构识别**：未受管的历史库按实际结构和数据状态接入，不再要求 SQL 排版、列顺序、独立扩展表或额外普通索引匹配干净安装指纹。
- **按需补齐与转换**：缺失结构由冻结检查点补齐，原有 Scope ID 保持不变；Processing 初始化与旧 Memory 转换仅在数据状态需要时执行，归一化验证通过后才登记检查点。
- **独立扩展表保护**：独立扩展表及其数据在已登记升级和初始化恢复中保持不变。在 seekdb 和 OceanBase 上，通过外键引用受管表的本地表不属于独立扩展表。遇到未知破坏性转换、冲突约束或未完成领域状态时，命令会明确报错，避免丢弃数据。
- **失败回滚与断点记录**：`plan` 仅展示 `compatibility_steps` 与摘要，不修改数据库。`apply` 确认停写并完成备份后执行；SQLite 失败自动回滚，seekDB/OceanBase 在库外维护日志记录每条 DDL 的意图与完成条件，重试时识别已提交 DDL 并保留原备份。
- **旧 Memory 向量重建**：配置向量检索的旧 Memory 会按 Atomic 输入格式重新生成向量，执行 `apply` 时须保证已配置的 embedding 服务可用。

<details>
<summary>展开查看扩展列约束、字符集、OceanBase 堆表与 CHECK 反射细节</summary>

- **额外必填列与生成列**：额外必填列必须有可用默认值（SQL `DEFAULT NULL` 无法满足 `NOT NULL`，字符串 `'NULL'` 仍可用）。SQLite 接受非 NULL 确定性表达式及 `CURRENT_DATE`、`CURRENT_TIME`、`CURRENT_TIMESTAMP`，拒绝依赖连接状态、随机数或实时时钟的默认值；SQLite 额外生成列必须允许 NULL。
- **字符集与排序规则**：seekDB、OceanBase 新增或修改列时显式采用迁移定义的字符集和排序规则，避免历史表 GBK 默认值影响新 UTF-8 字段，不改写已有表默认字符集或独立扩展字段编码。
- **早期 OceanBase 堆组织表**：主键字符集通过临时表转换，复制全部列、核对主键与逐行数据后切换表名并移除原表；所有步骤均记录恢复意图，需为临时副本预留空间。已有 Memory 行若含归档契约外的非空自定义字段，会要求提供映射。
- **Code 与向量 Profile**：两个来源均登记三种后端的 Code 开关配置，并为单位归一化 L2 向量登记独立 profile。SQLite/OceanBase 的 Code 本地缓存独立于主库；嵌入式 seekDB Code 使用三张已登记的表。
- **MySQL 兼容 CHECK 反射**：支持 CHECK 表达式中的二元 `+`、`-`、`*`、`/`、`%`、一元正负号及嵌套括号，并保留运算优先级；未支持的运算符或函数会报错并标明表名、约束名与未支持语法。

</details>

### 各版本 Revision 变更摘要

> [!WARNING]
> 若数据库中仍保留旧 Artifact 插件框架数据（`v1_5_0_005`）或非空的 `pc_source_write_plugins` 记录（`v1_5_0_006`，曾执行 `source load --kind write`），升级将以 `unsupported_plugin_data` 拒绝，数据库保持不变。此类数据库目前无原地升级路径：请继续使用旧版本或改用新数据库，切勿手工删除框架记录绕过检查。

<details>
<summary>展开查看 s1401 至 v1_5_0_006 的逐项 Revision 变更说明</summary>

| Revision | 变更内容与运维要求 |
| --- | --- |
| `s1401` | 在三种后端登记 `pc_memory_artifact_archive`，供离线维护保存 Memory 历史快照；新库为空表，重复迁移保留原始字节 |
| `s1402` | 登记可移植归档的恢复回执，并为 MySQL 兼容后端中可移植的 Artifact、Profile、Topic 发布及标签时间戳保留微秒精度 |
| `v1_4_1_004` | 登记 `pc_access_owner_recovery`，持久保存 Artifact 与 Candidate 的所有权写入意图；重启后保留原 deployment、Principal 与幂等身份 |
| `v1_4_1_005` | 新增可空列 `pc_atomic_memory_current.description`；不改写历史正文，已有副本摘要保持空值直至新写入或显式重建 |
| `v1_4_1_006` | 登记 `pc_source_write_plugins`，保存 Source write 插件声明 |
| `v1_5_0_001` | 新增 Artifact 插件注册字段、family schema、检索状态与索引登记，以及 SQLite 可移植向量/FTS 辅助结构；原生向量表须通过精确布局检查 |
| `v1_5_0_002` | 新增 Source 证据绑定、Atomic Memory 证据快照与结构标记，并校验历史证据；未声明的既有记录保持中性（`untrusted`/`unknown`）。runtime bundle 对应写入 `p0005` |
| `v1_5_0_003` | 登记可丢弃的精确 revision 证据副本 `pc_atomic_memory_evidence`，由保留历史派生并可重建 |
| `v1_5_0_004` | 登记可选关系表 `pc_artifact_source_locators`（见[Source 引用位置](../workflows/sources.md)）；保留既有血缘与历史向量，不重新生成 embedding |
| `v1_5_0_005` | 移除旧 Artifact 插件框架存储并新增可空的 `pc_artifacts.metadata`；存在旧插件数据时拒绝升级，卸载插件或导出归档不会清除框架记录 |
| `v1_5_0_006` | 新增 Source 采集用表 `pc_source_runners` 与 `pc_source_collect_targets`（见[Source 插件](../workflows/source-plugins.md)），并删除空表 `pc_source_write_plugins`；旧 Source 管理服务的独立 SQLite 不迁移 |

</details>

### 启动检查、向量与兼容命令

- **普通启动与初始化**：普通 Server 启动只做只读就绪检查，不修补已有库。空的本地持久 SQLite/seekDB 可按同一版本链初始化；OceanBase 须先执行显式迁移命令初始化。内存 SQLite 仅作临时运行时存储。
- **Server Identity**：受管库上的 identity 初始化只检查已登记表，不执行 DDL；首次创建与已停止副本的显式轮换沿用原有事务语义。
- **归档恢复中断**：[可移植归档恢复](portable-archive.md)中断后，请使用同一校验通过的归档重新执行 `powercontext archive restore <bundle> --yes`；普通启动与 worker 会拒绝检索索引不完整的库。
- **向量配置维护**：要求声明与历史数据完全一致的 embedding profile（ID、模型、维度、距离、归一化方式），并由 `pc_server_storage_profile` 持久化。已有 Atomic 数据升级保留历史向量与 Topic 配置，不调用 embedding provider；SQLite 会补建并回填 vec0 辅助索引与触发器。已有受管库首次启用向量时，先用目标配置离线执行 `db-migrate` 准备存储，再启动单个 Server 进行[在线向量补算](vector-backfill.md)。此流程不支持更换或停用已有 embedding profile。缺少 Code 表的受管库不可隐式扩展。
- **seekDB 依赖版本**：嵌入式 seekDB 必须固定使用 `pylibseekdb==1.4.0.post2`（含恢复事务锁修复）。
- **局部原型 Bundle**：`--bundle artifacts`（自 `p0001` 起）与 `--bundle topic-memory-recovery` 仅处理各自登记布局，输出 `server_ready=false`，不得将其版本号标记为完整 Server 版本。
- **兼容转发命令**：受管库上的 `server processing-migrate` 转发到 `db-migrate --bundle processing`（见[迁移 Artifact 处理状态](artifact-processing-migration.md)）；受管库或完整 1.3.0 基线库上的 `server atomic-memory-migrate` 转发到 `db-migrate --bundle server`（见[迁移到 Atomic Memory](atomic-memory-migration.md)），已就绪时 `apply` 保持只读。部署参考[部署 Server](deploy-server.md)。

## `v1_6_5` 之后的企业建表规范兼容

未发布的 `000` 接在 `v1_6_5` 之后。请用副本演练，生产升级时使用包含该变更的正式版本。下表中的升级场景沿用 1.6.5 的向量、Code 和 Gateway 配置。更早的受支持版本会先执行已冻结的前置步骤，其中 `v1_6_5` 新增 Dream 历史索引和访问关系索引，并按配置创建向量回填进度表和 Gateway 会话状态表。

| 场景 | 迁移内容 |
| --- | --- |
| 已有 OceanBase（MySQL 模式）或嵌入式 seekdb，`native`（默认） | 补齐缺失注释。保留已有索引和 24 张表上的全部 32 个外键。数据库对所有写入方执行引用约束，直接 SQL 写入也受保护。 |
| 已有 OceanBase（MySQL 模式）或嵌入式 seekdb，`logical` | 补齐缺失注释，保留已有索引。先创建 12 个关联查询索引，再移除 32 个外键。受管事务检查引用并执行级联或限制删除。迁移发现孤儿记录时停止。 |
| 新建 MySQL 兼容库 | 按配置直接创建目标结构，仅 `native` 模式创建外键。默认 74 张业务表另加版本表 `pc_schema_revision`。向量增加 4 张表，嵌入式 Code 增加 3 张表，Gateway 会话状态增加 2 张表。三者同时启用时共 84 张表、728 列。 |
| SQLite | 更新版本记录，保留表定义、索引和原生外键。 |

**升级前先检查本地扩展。** 1.6.4 或 1.6.5 上能正常运行的 seekdb 或 OceanBase 数据库，在 `native` 和 `logical` 模式下都可能无法通过 `db-migrate plan`。请检查是否有本地表通过外键引用受管表，以及受管表上是否有额外添加的带 `ON UPDATE CURRENT_TIMESTAMP(3)` 的列、生成列或 `FULLTEXT` 索引。即使这些列允许为空，也会受到影响。

遇到以上对象时，`extension_conflict` 会指出表名以及相关外键列、列名或索引名。规划阶段会在执行 DDL 前停止。请保留数据，与 DBA 在数据库副本上检查提示中的扩展，解决冲突后重新运行 `plan`，并保留原有的维护证据。

**制定计划前先选择模式。** 受管 seekdb 和 OceanBase 省略配置或指定 `POWERCONTEXT_SERVER_DATABASE_FOREIGN_KEYS=native` 时保留外键。部署禁止外键时，在 `--env-file` 指向的环境文件中设置 `POWERCONTEXT_SERVER_DATABASE_FOREIGN_KEYS=logical`。所有维护命令、Server 进程和 SDK 客户端使用相同模式。未受管存储不支持 `logical`。SQLite 沿用原有的布尔型 `foreign_keys` 配置。

使用 OceanBase SDK 访问 `logical` 模式的数据库时，请在 `OceanBaseConfig` 中设置 `foreign_keys="logical"`，并将配置传给 `OceanBaseProfile.open()` 或 `OceanBaseProfile.open_existing()`。使用调用方自有引擎的 `OceanBaseProfile.attach()` 仅支持 `native` 模式。

在 `logical` 模式下，直接执行 SQL 可能写入找不到父记录的子记录。请限制直接写入权限，导入后运行 `verify`。校验会报告孤儿记录，保留原数据供排查。查询父记录可能增加网络往返，请在上线前用副本对比典型写入的耗时。

从 `v1_6_5` 直接升级且保持原存储配置时，无需搬迁或回填业务数据。MySQL 兼容库会补齐受管表和列的缺失注释，下述两列除外。保留已有说明和兼容的本地扩展。已有 `DATETIME` 和 `DATETIME(6)` 列保持原精度，可以另外加 `DATETIME(3)` 审计列。建索引和修改注释可能持锁或触发数据库内部重建，请先在副本上测量耗时与临时空间。

**存量向量列的注释例外。** `pc_topic_memory_vector_topics` 和 `pc_topic_memory_vector_chunks` 上的非空 `embedding` 列保持原样。若原来缺少注释，升级后仍缺少。迁移程序不会为补注释复制或替换向量表，也不会重新计算向量。两张表的表注释和其余列注释照常补齐。新建库所有受管表和列均有注释。

**存量库升级**时，先用目标版本的 `status` 和 `plan` 核对来源、目标和备份策略。确认所有节点、Worker、SDK 和自动重启都已停写，按[备份选择](#备份选择)保存数据库和配套的维护证据。使用停写后的最新计划执行 `apply`，再运行 `verify`。只有 `state=ready` 且 `server_ready=true` 时才恢复新版本写入。回滚须同时恢复升级前的数据库、配置和证据。切勿手工删除外键、改写版本表或用新库 SQL 覆盖旧库。

**在同一版本从 `native` 切换到 `logical`** 时，先停写并备份数据库、配置和维护证据。选择 `logical`，使用原维护证据目录。运行 `db-migrate plan`，确认来源和目标版本号相同，`domain_steps` 中包含 `logical_references`。按上述流程运行 `apply` 和 `verify`。若还需首次启用向量，先完成切换，再单独启用向量。实际结构与配置模式不符时，应用拒绝启动。迁移程序不会自动恢复外键。若要撤销切换，须恢复切换前的数据库备份、配置和维护证据。

## 迁移编号与软件版本

目标发布版本为 **PowerContext 1.6.5**。下一个版本的结构变更累积在公共未发布 revision `000` 中，发版 PR 将其冻结为 `v<主版本>_<次版本>_<补丁版本>`。

执行顺序由 `down_revision` 决定，与名称无关。没有结构变化的发布沿用原数据库 head，不新增 revision。已发布的三位序号、PR 号及历史别名均保持不可改写；`v1_3_0_000` 中的 `000` 表示基线，与完整 ID 为 `000` 的开发草案不同。

| 迁移名称 | 所属软件版本 | 步骤 | 兼容保留的 revision | 含义 |
| --- | --- | --- | --- | --- |
| `v1_3_0_000` | 1.3.0 | 基线 | `s1300` | 已发布的 1.3.0 Server 存储 |
| `v1_4_0_000` | 1.4.0 | 基线 | `r1400` | 已发布的 1.4.0 Server 存储 |
| `v1_4_1_001` | 1.4.1 | 第一步 | `s1400` | 完整 Server 存储转换 |
| `v1_4_1_002` | 1.4.1 | 第二步 | `s1401` | 离线 Memory 历史归档 |
| `v1_4_1_003` | 1.4.1 | 第三步 | `s1402` | 可移植恢复回执与时间戳适配 |
| `v1_4_1_004` | 1.4.1 | 第四步 | `v1_4_1_004` | 持久外部所有权恢复意图 |
| `v1_4_1_005` | 1.4.1 | 第五步 | `v1_4_1_005` | Atomic Memory 可空摘要列 |
| `v1_4_1_006` | 1.4.1 | 第六步 | `v1_4_1_006` | Source write 插件注册 |
| `v1_5_0_001` | 1.5.0 | 第一步 | `v1_5_0_001` | Artifact 插件存储与检索登记 |
| `v1_5_0_002` | 1.5.0 | 第二步 | `v1_5_0_002` | 保留 Source 证据及历史验证 |
| `v1_5_0_003` | 1.5.0 | 第三步 | `v1_5_0_003` | 可丢弃的精确 revision 证据副本 |
| `v1_5_0_004` | 1.5.0 | 第四步 | `v1_5_0_004` | Source 引用位置定位信息 |
| `v1_5_0_005` | 1.5.0 | 第五步 | `v1_5_0_005` | 移除旧插件框架存储并新增可空的 Artifact 元数据 |
| `v1_5_0_006` | 1.5.0 | 第六步 | `v1_5_0_006` | Source 采集的 runner 与目标表，移除 write 插件登记表 |
| `v1_6_0` | 1.6.0 | — | `v1_6_0` | 独立上下文准备诊断 |
| `v1_6_3` | 1.6.3 | — | `v1_6_3` | Processing 待处理标记及索引 |
| `v1_6_4` | 1.6.4 | — | `v1_6_4` | Processing 任务认领、处理报告和数据库队列 |
| `v1_6_5` | 1.6.5 | — | `v1_6_5` | Dream 和访问关系索引，按配置创建向量补算和 Gateway 状态表 |

迁移 `v1_6_3` 为 `pc_artifact_processing_intents` 新增 `is_requested` 和 `is_dirty` 两列，分别与 `binding_name`、`pending_sequence` 组成索引。迁移根据已有的代次计数器回填标记，保留计数器原值。

迁移 `v1_6_4` 为 `pc_artifact_processing_intents` 新增 `claim_token`、`claim_expires_at`、`last_report` 和 `report_generation` 四列。现有记录初始没有认领信息和处理报告，报告代次为 0。迁移还会创建空表 `pc_artifact_processing_queue` 和索引 `ix_pc_processing_queue_put`。Leader 会根据处理意图记录将待处理任务放入队列，无需回填队列表。

迁移 `v1_6_5` 为所有受管数据库增加三个索引，保留现有数据。

- `pc_dream_runs` 上的 `ix_pc_dream_operation_list` 支持按操作分页读取 Dream 运行历史。
- `pc_access_relationships` 上的 `ix_pc_access_relationships_subject_resource` 和 `ix_pc_access_relationships_scope_binding` 支持权限查询和按 Scope 分页列出绑定。

启用向量存储时，迁移还会创建 `pc_vector_backfill_state`，用于记录历史向量的补算进度。启用 Gateway 会话状态时，迁移会创建 `pc_gateway_conversations` 和索引 `ix_pc_gateway_expiry`，MySQL 兼容后端还会创建 `pc_gateway_epoch_admission`。关闭 Gateway 会话状态会保留已有表。

即使未启用向量和 Gateway 会话状态，已有受管数据库也需要离线完成整库迁移。迁移前停止所有旧版 Server、Worker 及其他写入者，并暂停自动重启。新旧节点不能混用，旧版节点可能无法及时识别按 Scope 撤销的权限。请[备份数据库及其维护证据](#备份选择)，再依次执行 `powercontext server db-migrate` 的 `plan`、`apply` 和 `verify` 子命令。验证通过后再启动服务。

两条已登记来源路径都在 `v1_6_4` 之后到达 `v1_6_5`。CI 升级验收选择 1.3.0 基线。

```mermaid
flowchart LR
  V13["1.3.0: v1_3_0_000"] --> M1["v1_4_1_001 -> v1_4_1_006"]
  V14["1.4.0: v1_4_0_000"] --> M1
  M1 --> M2["v1_5_0_001 -> v1_5_0_002 -> v1_5_0_003 -> v1_5_0_004 -> v1_5_0_005 -> v1_5_0_006"] --> V16["v1_6_0"] --> V163["v1_6_3"] --> V164["v1_6_4"] --> V165["v1_6_5"]
```

`status` 与 `plan` 在机器字段前输出 `source_migration`、`target_migration` 与 `pending_migrations`；`apply` 与 `verify` 输出 `migration`。

每项包含 `name`、`software_version`、`sequence` 与兼容保留的 `revision` ID：

```json
{"revision":"v1_5_0_001","name":"v1_5_0_001","software_version":"1.5.0","sequence":1}
```

未发布累计迁移的描述如下：

```json
{"revision":"000","name":"000","software_version":null,"sequence":null}
```

- **展示字段语义**：`software_version` 描述已登记的数据库状态，与当前运行的软件包版本独立；冻结后 `sequence` 为 `null`，历史序号与 PR 格式继续兼容。
- **别名边界**：`s1300`、`r1400`、`s1400`–`s1402` 继续保存在版本表、计划标识、冻结资源与恢复证据中。新名称仅作展示别名，切勿手工写入版本表。局部原型 bundle 保留独立编号。

### 开发公共累计迁移

涉及表结构的开发变更统一累积在单一未发布草案 `000` 中：

- **文件入口**：发布后首个结构 PR 创建 `src/powercontext/builtin/persistence/migrations/server_resources/versions/000.py`（原生后端入口为 `server_resources/mysql/versions/000.py`），设置 `revision = "000"` 且 `down_revision` 指向最新冻结 head；后续 PR 编辑同一迁移。
- **同步登记契约**：须同步更新主清单、来源清单、SQLite 指纹、原生恢复布局、向量/Code profile 与领域任务。专属文件名须含 `000`（如 `schemas/sqlite-000.json`、`schemas/mysql-000.json`、`domain_000.py`），并使用字面量 ID 与路径供冻结工具替换。已冻结迁移不得依赖可变开发资源；无存储变更时不创建空迁移。
- **合并前检查**：同步 `master` 解决冲突后，运行 `make schema-check` 与受影响迁移测试，并在合并结果上通过升级检查。
- **开发库一次性原则**：仅支持正式版本之间升级。`000` 修改或冻结后须重建开发数据库，不要在旧开发库上重放脚本，也不要手工将 `000` stamp 为正式版本。

#### 从同一迁移生成新库 SQL

新增表或修改列时，把 MySQL 变更及逐步恢复布局合并到 `schemas/mysql-000.json`，在 `schemas/mysql-comments-000.json` 补齐表和列的业务说明。保持本节所列来源和配置登记同步。新库与升级库共用这些定义。DBA 的审计列留在部署侧，无须维护第二套迁移脚本。

```bash
uv run --locked --extra seekdb python scripts/schema_mysql_initialize.py --write
uv run --locked --extra seekdb python scripts/schema_mysql_initialize.py
make schema-check
```

第一条命令在隔离的临时 seekdb 中从空库重放迁移与领域任务，逐步校验后生成已登记的 `schemas/mysql-initialize-000.json`。`--write` 仅能更新未冻结的 `000` 产物，禁止手改生成文件。第二条命令独立重放并比对文件。`make schema-check` 静态比较两条来源路径（默认来源和 1.4.0 桥接来源）、两种外键模式、向量、嵌入式 Code 和 Gateway 会话状态的 32 种组合，检查新装与升级目标的列、索引、注释、表模式和引用关系。真实后端升级仍须单独验收。

### 迁移正在开发的表结构 PR

已进入 `master` 基线的历史 revision 保持不可变，切勿改为 `000`。尚未合并且含未发布独立 revision 的 PR 须按以下步骤收拢：

1. 同步最新 `master`，仅提取尚未包含在冻结历史或 `000` 中的增量变更。
2. 将增量变更并入已有 `000`（若不存在则基于最新冻结 head 创建），并协调执行顺序与依赖。
3. 替换被取代的未发布 SQLite/原生入口与专属资源名，同步更新清单、指纹、检查点、领域任务及来源/向量/Code 登记，同时保持所有冻结资源不变。
4. 重建开发数据库与计划，并在合并结果上运行 `make schema-check`、`uv run --locked python scripts/schema_release.py check --base-ref origin/master`、受影响迁移测试及升级验收。

### 在发版 PR 中冻结

确定发布版本后，将下方 `X.Y.Z` 替换为稳定版本号并依次执行：

```bash
make version-bump VERSION=X.Y.Z
make schema-freeze VERSION=X.Y.Z
make release-check
```

- **命令分工**：`version-bump` 同步发布声明与生成的 API；`schema-freeze` 校验版本一致与来源链，将 `000` 冻结为 `vX_Y_Z`、重命名专属资源、更新字面量引用并刷新持久化摘要（无开发迁移时沿用原 head）。
- **发版门禁**：发版 PR 须在发布说明中记录软件版本与 schema head，并通过升级门禁验证最终产物（正式产物禁止含未冻结 `000`）。发布后的下次结构变更再基于新 head 创建 `000`。

> [!NOTE]
> 历史版本对照：1.5.2 的数据库 head 为 `v1_5_0_005`，Source 采集迁移 `v1_5_0_006` 接在其后。使用原 PR 编号标识的 Source 采集开发库和恢复计划须重建，运行时不提供别名。1.6.0 至 1.6.2 共用 `v1_6_0`，1.6.3 的数据库 head 为 `v1_6_3`，1.6.4 为 `v1_6_4`，1.6.5 为 `v1_6_5`。

## 初始化与维护职责

含有 `pc_schema_revision` 的数据库均视为受管库（包括未知 revision）。Profile 准入先验证整库结构与领域状态，局部领域检查通过无法跳过整库检查。

重新打开已初始化的存储时，Server 启动执行一次完整业务数据校验，并将通过结果共享给本次启动的内置 Access
和 runtime 初始化。每个入口仍检查实时结构、维护与恢复状态；runtime 配置必须与已校验的配置一致。
结果绑定到该数据库和进程，在初始化结束或失败后失效。重启或独立的 SDK 打开操作会重新校验存储。工作子进程保留上文所述的轻量检查。
显式迁移和修复验证保留完整检查。

| 入口或辅助函数 | 受管数据库 | 未受管数据库 |
| --- | --- | --- |
| `SQLiteProfile.open`、`SeekDBProfile.open`、`OceanBaseProfile.open`；`schema.create_tables` | 使用前先做整库就绪检查；所选表必须已经存在 | 保留所选表创建和领域准入 |
| Runtime composition：Skill 分发、标签 Family、Scope 搜索、revision 元数据和 Artifact Head 列 | 跳过兼容性 DDL 与回填，由已登记的 Server 版本链负责 | 保留既有兼容辅助函数 |
| Runtime Atomic Memory 权威记录、current 索引和 SQLite FTS 辅助对象 | 校验 current 数据；结构准入后通过 `db-migrate --bundle atomic-projection` 修复 | 保留领域初始化与离线索引修复 |
| Runtime Experience/Skill 搜索文本与 FTS 索引 | 由已登记的 Server 领域步骤构建和校验；启动不重建 | 保留领域初始化与索引恢复 |
| Runtime Topic Memory 索引、恢复表和检索配置 | 工作子进程校验检索形态的单例记录。其他运行时可复用 Server 已完成的检查，否则使用 `validate_only=True` 初始化；局部 Topic 恢复拒绝受管库 | 保留领域初始化；局部恢复只覆盖其登记的布局 |
| Processing 结构与所有权配置 | 启动时校验；配置变更走 `db-migrate --bundle processing` | 保留领域 bootstrap 和 `processing-migrate` |
| `ServerIdentityRepository.initialize` | 检查 identity 表，不执行 DDL；创建 identity 值和显式轮换仍使用普通事务 | 保留支持并发的 identity 表初始化 |
| 离线 Memory 归档 | Server 版本链在 `s1401` 登记结构，运行时准入检查该结构 | 旧 Memory 离线转换负责其归档和转换回执 |
| `atomic-memory-migrate`、`processing-migrate` | 转发到共享 Server 或已登记的维护计划 | 保留领域独立行为；识别为历史完整 Server 的库必须先完成整库升级 |
| 向量对象 | 所选 Server profile 负责结构、辅助索引回填及精确配置准入；切换 embedding 空间需要独立转换 | 完整的已发布向量结构可显式迁移；独立未受管 SDK 存储保留领域初始化 |
| 嵌入式 seekDB Code 对象 | 已登记 Code profile 创建并验证三张表及全文索引；Code 启动不修补缺失的受管对象 | 完整的已发布 Code 启用结构可显式迁移；独立未受管 Code 保留既有初始化 |
| SQLite、OceanBase 的独立 Code 缓存 | 保留缓存文件，主数据库走共享版本链 | Code 服务负责本地缓存创建和索引构建 |

- **受管对象演进原则**：底层辅助函数仅供所属 runtime 或维护操作内部使用；未来受管对象变更应加入已登记 revision、领域步骤与校验器，不再另建启动迁移入口。
- **Code 存储边界**：嵌入式 seekDB 在部署库中添加 `pc_code_generations`、`pc_code_nodes`、`pc_code_edges` 与 `ix_code_search`，由冻结扩展登记校验，拒绝隐式扩展；SQLite 与 OceanBase 的 Code 缓存使用独立本地 SQLite 文件，不改动主库结构。

## Processing 配置维护

`--bundle processing` 在已升级到当前 revision 的受管 Server 库上执行离线所有权配置切换。它不推进 `pc_schema_revision`，每次切换须指定新的 `--migration-id`：

```bash
powercontext server db-migrate plan --bundle processing --env-file .env \
  --migration-id global-to-dedicated-1 --backup auto
powercontext server db-migrate apply --bundle processing --env-file .env \
  --migration-id global-to-dedicated-1 --backup auto --plan-id PLAN_ID \
  --maintenance-confirmed --yes
powercontext server db-migrate verify --bundle processing --env-file .env \
  --migration-id global-to-dedicated-1
```

- **前置与锁协调**：执行前须自行停止全部写入者并暂停自动重启；操作复用结构迁移的目标锁、备份策略与维护连接。OceanBase 须指定固定维护主机、`--evidence-dir` 与 `--lock-coordination single-host`，上次运行未结束时需传入准确确认 token。
- **单事务与幂等恢复**：所有权声明与租约撤销在同一事务中提交，提交前失败整体回滚。中断后保留原配置、迁移 ID、备份策略与证据目录继续；配置已匹配时只读返回，成功后重试不再撤销租约。
- **前置证据与向量校验**：接受操作前校验原迁移证据、revision 校验和以及数据库保存的 embedding profile。Atomic Memory 投影维护即使命令行遗漏 embedding 配置，也会在生成计划前拒绝向量存储；Processing 配置维护只接受创建这些向量的 Embedding 设置，profile 缺失或与库中不一致时，在写入任何内容前以 `embedding_profile_mismatch` 停止。

## Atomic Memory 投影维护

`--bundle atomic-projection` 修复受管 Server 库的 Atomic Memory current 行与 SQLite FTS 辅助索引，适用于无向量配置（含独立 Code 缓存）。

该操作保留 revision、不可变正文与历史、生命周期、正式标签、权限及 Source/Processing 状态：

```bash
powercontext server db-migrate plan --bundle atomic-projection --env-file .env --backup auto
powercontext server db-migrate apply --bundle atomic-projection --env-file .env \
  --backup auto --plan-id PLAN_ID --maintenance-confirmed --yes
powercontext server db-migrate verify --bundle atomic-projection --env-file .env
```

- **执行边界**：`plan` 与 `verify` 只读；`apply` 仅修复派生行并在完整 Server 校验通过后提交，权威数据损坏或结构未登记时拒绝执行。索引已就绪时只读返回。
- **中断恢复与锁**：提交前中断自动回滚，恢复时沿用新计划与原产物、配置、备份策略及证据目录。若存在未完成的其他维护须先完成原操作。OceanBase 同样要求单机维护协调与确认 token。
- **扫描范围与兼容入口**：停服执行全量键集分页扫描，不登记向量 profile 切换或嵌入式 seekDB Code 配置。受管库上的 `server atomic-memory-rebuild-projection` 转发到此 bundle，支持 `--action plan/apply/verify` 及相同的确认与备份参数。

> [!NOTE]
> `--bundle processing` 与 `--bundle atomic-projection` 的证据准入均使用内置 Source registry。若部署注册了自定义 native `SourceDefinitionRegistry` 且需要与运行时 `AtomicMemory.evidence` 一致的判定结果，请通过 Python API 传入 `sources=<configured repository>` 执行重建。

## Topic Memory 恢复 bundle

`--bundle topic-memory-recovery` 执行版本化的 `powercontext.topic-memory-recovery.v1` 转换，识别旧预算与旧 attempts 表布局，保留已消费额度、终止阻塞与回执。

该 bundle 仅校验登记的 Topic 对象与共享处理 lease fencing，输出 `server_ready=false`。

> [!WARNING]
> 此 bundle 仅适用于未纳入统一框架的存储。只要数据库包含 `pc_schema_revision`（即使 revision 未知），命令会在备份与写入前直接拒绝；请改用 `--bundle server` 或受管维护操作。

先停止全部 API、Worker、调度与 SDK 写入者并暂停自动重启，再执行：

```bash
powercontext server db-migrate plan --bundle topic-memory-recovery --env-file deployment.env --backup auto
powercontext server db-migrate apply --bundle topic-memory-recovery --env-file deployment.env --backup auto --plan-id PLAN_ID --yes --maintenance-confirmed
powercontext server db-migrate verify --bundle topic-memory-recovery --env-file deployment.env
```

- **备份与断点恢复**：SQLite 使用整库原生备份；OceanBase 须额外传入 `--evidence-dir` 与 `--lock-coordination single-host` 并选择支持的备份策略。SQLite 回滚未完成转换，MySQL 兼容 DDL 仅恢复库外证据登记的准确前缀。
- **旧 Attempts 转换**：当前尝试 metadata 移入预算，`pc_topic_memory_work_blocks` 仅保留终止阻塞与回执；原数值写入 `legacy_source_through`，`source_through` 为 `null`，`budget_source_through` 仅从仍存在的同一额度复制。验证通过后才删除旧 attempts 表。
- **Lease 一次性撤销**：通过递增 generation、按 UTC 过期 lease 并设置维护窗口 holder，一次性撤销旧 processing lease（中断恢复不重复推进）。

<details>
<summary>展开查看空恢复库初始化与 SQLite Atomic 续建路径</summary>

- **空恢复存储初始化**：先创建阻塞表再创建预算表（SQLite 原子提交）。仅在存在冻结空阻塞表前缀且无其他业务状态时可续建；允许已知 Access bootstrap 与独立 Code 图表共存并保持不变。
- **SQLite Atomic 续建**：若在正常 Server 启动前先用 `server atomic-memory-migrate --action apply --maintenance-confirmed` 初始化了 SQLite 新库（含准确 Atomic current 表、FTS5 表/触发器与空 Memory archive），正常启动与 `--bundle topic-memory-recovery` 均可安全续建；离线路径会先备份已有库再建 Topic 表。此路径仅适用于已登记 SQLite 布局。

</details>

## 只读检查与一次确认

下面以 SQLite 的 `deployment.env` 为例（OceanBase 须额外传入 `--evidence-dir` 与 `--lock-coordination single-host`）。先运行只读检查，这些命令不会创建缺失数据库、父目录或控制表：

```bash
powercontext server db-migrate status --env-file deployment.env
powercontext server db-migrate plan --env-file deployment.env --backup auto
powercontext server db-migrate verify --env-file deployment.env
```

计划绑定目标身份、源/目标 revision、结构摘要、冻结脚本摘要、配置摘要（含规范 Processing 归属模式、能力与自动绑定声明）、备份策略、服务范围与协调范围。诊断输出不包含配置凭据；预期错误返回稳定 JSON 类别与非零退出码。修改 Processing 声明后必须重新生成计划。

在支持范围内，终端用户可直接运行交互式 `apply`（默认自动备份），审阅计划、备份方式与停写责任后确认一次即可执行：

```bash
powercontext server db-migrate apply --env-file deployment.env --backup auto
```

自动化场景必须显式指定策略、计划 ID 以及维护与备份声明：

```bash
powercontext server db-migrate plan --env-file deployment.env --backup manual
powercontext server db-migrate apply --env-file deployment.env --backup manual \
  --plan-id PLAN_ID --backup-confirmed --maintenance-confirmed --yes
```

- **确认参数边界**：`--yes` 仅接受计划，不隐含手动备份声明、无备份风险或全节点已停写。
- **共享库标记**：`--shared-database` 将共享库维护责任写入计划，不使 SQLite 具备跨主机能力。
- **幂等只读返回**：数据库已到达目标状态且无需变更时，`apply` 返回 `changed=false`，不执行备份或服务启停。

## 审阅与分步执行 MySQL DDL

以下选项适用于 `000` 两种外键模式的完整 Server 迁移，可用于新装、从直接前序 `v1_6_5` 升级或在同一版本切换到 `logical`。更早的受支持来源仍须按原流程完成冻结的前置步骤。SQLite 沿用原命令。`plan --export-sql NEW_FILE` 将当前计划中实际待执行的全部 DDL 写入一个新文件，各条语句以分号结束，之间留一空行。该文件供审阅，不能整批交给 DBA 执行。文件路径须可写且尚不存在。

首次在已有全文库中启用向量时，迁移还会创建向量存储，运行时负责回填历史向量。这项操作不支持 `--export-sql`、`--reviewed-sql` 或 `--external-ddl`。如果升级需要 DBA 逐条审批，请先保留全文配置完成升级，再单独安排首次启用向量。

### 新库追加审计列

下面的 Bash 示例用于 OceanBase 固定维护主机。嵌入式 seekdb 改用 `db=(--env-file seekdb.env)`。以下两种流程共用同一个 `db` 参数数组。

```bash
db=(--env-file oceanbase.env --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host)
powercontext server db-migrate plan "${db[@]}" --backup auto --export-sql installation.sql
cp installation.sql reviewed.sql
```

`--reviewed-sql FILE` 仅允许为本次新建的受管业务表追加兼容列，适用于新装和后续含建表操作的升级。从 `v1_6_5` 升级到 `000` 且存储配置不变时，不会新建业务表。在 `reviewed.sql` 中某张新业务表的最后一项后加逗号，在右括号前追加列定义。保留原有声明、表选项、语句顺序和分隔符。不得修改 `pc_schema_revision`。例如，可为 `pc_scopes` 追加四列。

```sql
  dba_created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) COMMENT 'Creation time',
  dba_created_by VARCHAR(64) NULL COMMENT 'Creator',
  dba_updated_at DATETIME(3) NULL COMMENT 'Update time',
  dba_updated_by VARCHAR(64) NULL COMMENT 'Updater'
```

允许 `VARCHAR(n)`、`DATETIME(3)`、`INT` 和 `BIGINT`。列须可空或带可用的非空默认值。上述示例只会自动生成创建时间。操作者和更新时间需要部署方写入。对同一份完整文件重新生成计划，用新的 `plan_id` 替换 `PLAN_ID`。

```bash
powercontext server db-migrate plan "${db[@]}" --backup auto --reviewed-sql reviewed.sql
powercontext server db-migrate apply "${db[@]}" --backup auto --reviewed-sql reviewed.sql \
  --plan-id PLAN_ID --maintenance-confirmed --yes
powercontext server db-migrate verify "${db[@]}"
```

已有库需要的审计列由 DBA 在生成升级计划前单独添加。受管列的类型、约束或时间精度发生变化时，启动校验仍会拒绝不兼容的结构。

### DBA 逐条执行

如果必须由 DBA 执行 DDL，可在 `apply` 时指定 `--external-ddl NEW_FILE`。全程保持停写，不能与 `--manage-service` 一起使用。以下为 `v1_6_5` 存量库已完成手动备份后的第一步，`db` 沿用上例，`PLAN_ID` 取自本次计划。

```bash
powercontext server db-migrate plan "${db[@]}" --backup manual --export-sql upgrade.sql
powercontext server db-migrate apply "${db[@]}" --backup manual --backup-confirmed \
  --plan-id PLAN_ID --maintenance-confirmed --yes --external-ddl step-001.sql
```

1. `state=awaiting_ddl` 和 `server_ready=false` 表示尚未完成。DBA 只执行 `step-001.sql` 中本次授权的一条 SQL，等待数据库完成操作。
2. 重跑 `plan`，保留相同的备份和协调选项，可省略 `--export-sql`。使用最新的 `plan_id` 再次运行 `apply`，指定新文件名，如 `--external-ddl step-002.sql`。新装采用此流程时，沿用新库备份策略。使用过 `--reviewed-sql` 的每轮都须传入同一文件。
3. 最后一条 DDL 执行后，仍须先运行 `plan`，再运行带 `--external-ddl` 的 `apply`，由迁移程序核验结果并完成维护。仅切换模式时版本号不变。随后执行 `verify`。遇到中断或结构不符时，保留维护证据并按恢复流程排查，切勿跳步或切换执行模式。

## 目标配置与库外证据

数据库目标通过现有[配置选项](configuration.md)指定，维护连接不执行业务表自动建表。

OceanBase 须预先存在 MySQL 模式租户与数据库，且维护账号可查询 `effective_tenant_id()`、`oceanbase.GV$OB_PARAMETERS` 与 `oceanbase.DBA_OB_TENANTS`（缺权报 `target_identity_unavailable`）。

领域迁移或校验遇到锁等待超时、死锁或 SQLite 锁冲突时，返回 `storage_lock_contention`。无法建立数据库连接或连接中断时，若驱动能够识别原因，返回 `storage_connection_unavailable`。登录或领域操作被拒绝时，返回 `database_access_denied`。如果 `apply` 因锁冲突或断线中止，请先检查迁移状态与恢复证据，再决定是否重新执行。

### 嵌入式 seekdb 存储格式

执行历史建表语句时，新表和索引使用引擎默认的物理存储选项和默认的 SPACE 全文分词配置。
原生迁移仍会校验分词配置、索引定义及向量参数。嵌入式 seekdb 1.4.0 和 1.4.1 使用不同的磁盘格式。
在两者之间迁移已有数据库时，使用与原库匹配的引擎导出数据，再用目标引擎将数据恢复到新的目录。首次部署使用空目录。

### 独立 seekdb 服务器

独立 seekdb 服务器通过 `oceanbase` kind 与 `mysql+aoceanbase://` URL 连接。当 `ob_compatibility_mode` 缺失或为空且 `VERSION()` 包含 `-OceanBase seekdb-` 时，维护命令将其识别为独立 seekdb：

- **身份与前提**：以已连接数据库名与 `@@server_uuid` 构成目标身份，不查询 `oceanbase.*` 租户表，也不启用嵌入式 seekDB Code 存储。目标数据库须预先存在，四个命令均须在固定维护主机传入 `--evidence-dir` 与 `--lock-coordination single-host`，就绪后再启动 `powercontext server run`。
- **只读与建库边界**：seekdb 只读检查遇到缺失路径或空目录时不启动引擎；打开有效引擎可能写入原生日志，但不执行业务 DDL。

| 错误码 | 触发场景与处理方式 |
| --- | --- |
| `target_identity_unavailable` | 数据库名或 server UUID 缺失/为空，或 OceanBase 租户元数据查询权限不足 |
| `unsupported_target` | 非空目录缺少可识别引擎结构，或 MySQL 版本不含 seekdb 标识 |
| `explicit_database_required` | 未显式配置库名，且旧 `test` 库中存在 PowerContext 表；请显式指定库名后重跑 |
| `database_missing` | 引擎中缺少所选库（`plan` 返回 `uninitialized` 计划，确认后由 `apply` 建库初始化） |
| `database_creation_required` / `database_access_denied` | 无建库权限或访问被拒；错误载荷提供管理员建库语句与准备指引 |

### 证据目录与单机锁协调

`--evidence-dir PATH` 指定目标库之外的持久目录，保存维护进度与恢复引用。每个数据库使用独立目录，权限仅限迁移操作者；`status`、`plan`、`apply`、`verify` 与重试必须共用同一目录。

| 后端 | 证据目录与协调要求 |
| --- | --- |
| **SQLite** | 默认为规范化数据库文件旁的 `<数据库文件名>.pc-migration-state`，可用 `--evidence-dir` 覆盖 |
| **嵌入式 seekdb** | 默认为规范化引擎目录旁的 `<目录名>.pc-migration-state`，可用 `--evidence-dir` 覆盖 |
| **OceanBase** | 四个命令均须显式传入 `--evidence-dir` 与 `--lock-coordination single-host`，并固定在同一维护主机执行 |

OceanBase 在 `<evidence-dir>/<database-id>` 中使用操作系统原生文件锁（不依赖数据库命名锁、`PROCESS` 权限或物理会话 ID）：

- **固定主机与稳定主机名**：业务 Server 可多节点共享数据库，但所有迁移 Job 须固定在同一维护主机并保持主机名稳定；替换容器或 Job 时主机名变化会触发主机绑定冲突。切勿通过共享文件系统在不同主机并发运行迁移。
- **需持久保留的协调文件**：保留 `<evidence-dir>/coordinator.json`、`coordinator.lock` 以及数据库专属目录下的 `migration.lock`、`active-run.json` 与恢复摘要。
- **协调错误码**：缺少目录返回 `evidence_required`，未选协调模式返回 `coordination_required`，不支持原生锁返回 `migration_lock_unsupported`，他进程持锁返回 `migration_locked`，锁或连接丢失返回 `migration_lock_lost`，旧运行未确认/证据损坏/主机冲突返回 `recovery_required`。

### 常见后端执行与中断恢复示例

嵌入式 seekdb 手动备份交互示例（先停写并完成备份）：

```bash
powercontext server db-migrate status --env-file seekdb.env
powercontext server db-migrate apply --env-file seekdb.env --backup manual
powercontext server db-migrate verify --env-file seekdb.env
```

多节点共享 OceanBase 迁移示例（在固定维护主机执行）：

```bash
powercontext server db-migrate status --env-file oceanbase.env \
  --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
powercontext server db-migrate plan --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
powercontext server db-migrate apply --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host \
  --plan-id PLAN_ID --backup-confirmed --maintenance-confirmed --yes
powercontext server db-migrate verify --env-file oceanbase.env \
  --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
```

OceanBase 执行中断或主连接关闭失败时，系统会保留 `active-run.json`，并在新计划中展示 `coordination.pending_run_id` 与 `state=recovery_required`。此时须先由 DBA 确认全部远端执行与后台 DDL 已结束，再在同一主机与目录执行恢复：

```bash
powercontext server db-migrate plan --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
powercontext server db-migrate apply --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host \
  --plan-id NEW_PLAN_ID --acknowledge-previous-run PENDING_RUN_ID \
  --backup-confirmed --maintenance-confirmed --yes
powercontext server db-migrate verify --env-file oceanbase.env \
  --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
```

- **确认 Token 规则**：`--acknowledge-previous-run TOKEN` 仅支持 OceanBase `apply`（SQLite/seekdb 拒绝），用于人工声明 DBA 已核验远端执行结束；`--yes` 不会自动填入。缺少或不匹配返回 `recovery_required`，无遗留运行时传入返回 `stale_ack`。恢复时重新声明原手动备份，勿用中间态新备份覆盖原恢复点。

> [!IMPORTANT]
> 嵌入式 seekdb 引擎必须固定使用 `pylibseekdb==1.4.0.post2`，以包含恢复事务锁与重启进程清理修复。

## 备份选择

停止所有写入后，在**执行 `apply` 前**复制受管数据库的维护证据目录，将副本与数据库备份一起保存。SQLite 默认使用数据库文件旁的 `<数据库文件名>.pc-migration-state`。若指定了 `--evidence-dir`，请复制该目录。SQLite 的 `--backup auto` 不包含该目录。升级会将新迁移的校验和写入原证据目录，旧版 Server 读取这些记录时可能报 `checksum_conflict`。

回滚时，停止所有写入，将数据库及配套的升级前维护证据一起恢复到各自的原路径。使用旧版 Server 和同一证据目录执行 `powercontext server db-migrate verify`，验证通过后再恢复写入。回滚不会恢复备份之后的写入。

| 策略 | 行为与报告状态 | 参数 |
| --- | --- | --- |
| **PC 自动备份** | 使用受支持的数据库原生方式备份并校验，报告 `completed`（空库初始化报告 `not_required`） | `--backup auto` |
| **用户已手动备份** | 记录人工声明（不核验文件或可恢复性），报告 `user_confirmed` | `--backup manual --backup-confirmed`，可选 `--backup-ref BACKUP_ID` |
| **不备份** | 明确接受失败后无法恢复原数据的风险，报告 `skipped` | `--backup skip --accept-no-backup` |

自动备份不受支持或失败时，命令在写入前中止并返回 `backup_unsupported` 或备份失败类别，不会自动改用跳过策略。在确认升级后部署可用前，请始终保留原始备份与恢复点。

### 后端备份实现与 Fork 版本起点

独立 `BackupProvider` 复用后端配置与维护连接：

- **SQLite**：使用 Online Backup API 生成含已提交 WAL 的独立备份文件并校验完整性。
- **seekdb / OceanBase**：通过 `ForkBackupProvider` 优先采用原生 `FORK DATABASE`（当前拒绝自动 `FORK TABLE`）。

| 产品 | `FORK TABLE` 起始版本 | `FORK DATABASE` 起始版本 |
| --- | --- | --- |
| **OceanBase AI 数据库** | V4.6.2 | V4.6.2 |
| **seekdb** | V1.1.0 | V1.2.0 |

> [!TIP]
> Fork 共享底层存储，不提供跨盘物理隔离保护。OceanBase 生产环境若需物理隔离恢复，建议使用人工标准备份（`--backup manual`）。

- **历史副本与保留对象**：旧业务表、Fork 恢复点与 SQLite 备份均在迁移后保留，由后续显式维护或独立 revision 清理。局部 bundle 的 SQLite `p0003` 重建标签表并将旧表保留为 `pc_retained_p0002_artifact_tags`；seekdb/OceanBase 原地修改 CHECK，不创建副本。
- **维护记录与本地锁探测**：完整 Server 迁移在三个后端均会检查证据目录中未完成的 Processing 或 Atomic 投影维护，存在未完成记录时返回 `recovery_required`。本地启动只读探测 SQLite/seekdb 活动锁（持锁返回 `migration_locked`）及默认相邻证据目录；若使用自定义 `--evidence-dir`，启动前须显式执行 `verify`。

## 服务停止、启动与升级

本机个人服务提供以下启停命令，保留既有注册与配置：

```bash
powercontext service stop
powercontext service start
powercontext service restart
```

- **手动更新服务注册**：执行 `service stop` 后，可在新版环境用 `service install`（沿用原 `--env-file`）更新已停止的服务注册，更新后保持停服直至显式执行 `service start`；未验证完成的迁移会阻止更新注册。涉及迁移时切勿用 `restart` 替代停写维护。
- **使用 `--manage-service` 编排升级**：`--bundle server` 支持将本机自有服务注册与目标可执行程序绑定到待确认计划（配置不一致时在停服前拒绝）。执行顺序为：抑制自动重启 → 停止本机服务 → 取锁校验并备份 → 迁移与验证 → 切换注册 → 恢复原运行状态并检查 readiness；失败时保留旧注册与停服保护。
- **适用边界**：`--manage-service` 仅管理已确认的本机服务，需同时满足 `--maintenance-confirmed` 对外部写入者的声明。局部 Artifact 与 Topic recovery bundle 需变更时返回 `service_unsupported`。

> [!NOTE]
> 数据库验证与服务启动分别报告。若返回 `service_start_failed` 且 `database_state=ready`，说明数据库迁移已成功验证；修复启动问题后直接执行 `powercontext service start` 即可，无需重跑 `apply`。若在数据库验证后、切换注册前中断，可重新审阅并应用 `--manage-service` 计划完成切换。

前台部署升级时退出旧进程，并在新版环境运行：

```bash
powercontext server run --env-file deployment.env --role all
```

## 共享数据库、接口与旧任务

- **多节点共享库编排**：每库仅运行一个迁移 Job。升级前由部署系统停止流量与任务生产、排空在途请求与旧契约任务、停止全部写入者并暂停扩容与自动重启；OceanBase 替换 Job 须复用同一固定维护主机与 `--evidence-dir`。全部节点升级并通过自身检查后再恢复流量。
- **API 与接口演进**：公共 API 不兼容变更须先标记弃用并给出替代入口与移除计划；保留的旧 API 可通过请求/响应转换复用当前实现。
- **旧格式任务处理**：在只读计划阶段、停写取锁后和迁移后均校验任务状态。Server 父进程在启动时也会先做此项校验，再派生工作子进程。保留任务 ID、幂等键、Scope、重试与领域收据。完整 Server bundle 在 1.3.0 路径拒绝 queued/running 的旧提示词任务并保留终态 payload，在 1.4.0 路径校验当前任务身份并保留兼容排队任务。

## 存储层与恢复边界

维护执行器使用专用连接运行 Alembic，冻结历史 SQL 不依赖当前 Repository 或应用 metadata：

- **锁与连接顺序**：seekdb 在引擎启停全程持目录锁；OceanBase 在每条 DDL 前后校验文件锁、主机绑定、运行记录与维护连接，正常结束先关连接再清记录释锁。平台不支持原生文件锁或降级为软锁时直接拒绝。
- **DDL 隐式提交与前缀恢复**：seekdb/OceanBase 的 DDL 可能隐式提交，继续执行前须通过实际结构、数据检查与库外证据确认已完成前缀，后置条件通过才推进 Alembic 版本。`v1_5_0_002` 若在写入最终 `p0005` 证据标记前中断，可从已登记建表前缀继续。
- **读写锁分离**：在线就绪校验在同一快照中读取 Atomic 权威记录与派生索引，不锁定业务 head 行；离线索引修复仍保留加锁比较与并发保护。
- **独立显式回滚**：恢复须在停写状态下独立执行，还原数据库、必要文件与匹配程序后重新验证；仅回退应用二进制不会回滚数据库。

<details>
<summary>展开查看 MySQL/seekDB 布局注册、Wrapper 入口与未来 Revision 规范</summary>

- **局部 Artifact 原型顺序**：`p0001` 建冻结四表与两索引；`p0002` 加两列可空 `MEDIUMBLOB`；`p0003` 删标签 family CHECK；`p0004` 加精确 revision Artifact handle。
- **布局与入口登记**：`manifest.json` 的 `mysql_layouts` 注册冻结布局片段并完整覆盖 Alembic 链，`mysql_wrappers` 将 revision 映射到冻结 Python 入口并纳入 `revision_resources` 与计划摘要；打开目标前校验线性覆盖，无参数 DDL 采用单语句驱动选项确保 `%` 原样传给后端。
- **来源覆盖层**：1.4.0 桥接由共享资源与 `server_sources/1.4.0` 覆盖层组装，两条完整来源链均通过 `mysql_state_layouts` 登记逐语句结构变化与可恢复前缀。
- **追加新 Revision**：新持久化变更沿同一链追加不可改写 revision，声明各后端完成条件与可恢复转换逻辑，测试同时覆盖历史演化库、当前受管库、重复执行与中断恢复。

</details>

## 旧版 Scope 搜索列的启动恢复

未受管 MySQL 兼容存储的 Scope discovery 启动修复会检查搜索列实际可空性：若上次启动在加列或回填后中断，下次启动按原文补齐缺失值再施加 `NOT NULL`（已是 `NOT NULL` 的列不再执行 `MODIFY COLUMN`），并保留原标题、摘要、外部引用与 binding 标识。

受管 Server 存储仅通过登记迁移链与只读启动准入管理，启动时不调用此修复。

### 上下文准备诊断存储

迁移 `v1_6_0` 仅新增 `pc_context_prepare_diagnostics` 及其 Scope/时间/状态索引，不改动既有记录，也不回填历史调用。该表无 Scope 删除外键或级联；既有受管部署须在启动前完成迁移，Server 捕获始终开启，恢复沿用既有备份流程且不自动删除诊断记录。
