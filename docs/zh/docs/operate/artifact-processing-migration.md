---
title: 迁移 Artifact 后台处理状态
description: "在启动 Supervisor 前迁移已有的 Artifact 后台处理状态，完成迁移规划、异常恢复和就绪检查。"
---

# 迁移 Artifact 后台处理状态

已有 Topic Memory 处理数据库必须先完成显式维护迁移，再启动按 Scope 调用的 Artifact Processing Supervisor。全新的空数据库会自动初始化；已有数据但缺少迁移完成标记时，普通启动会在后台处理开始前拒绝运行。

## 适用范围与入口

- **受管数据库**：含有 `pc_schema_revision` 表的数据库自动转发至[Processing 配置维护](database-migrations.md#processing-配置维护)，`plan`/`apply`/`verify` 使用统一响应格式。自动化 `apply` 须传入审阅后的 `--plan-id`、明确 `--backup` 策略与 `--yes`，并遵守 `db-migrate` 备份声明与 OceanBase 协调选项。
- **未就绪整库升级**：尚未完成整库升级，或已有 Server 身份标记但未登记 revision 的数据库，须先完成整库升级。
- **未受管 SDK 存储**：以下独立命令仅适用于不含上述归属标记的未受管存储。显式 `--env-file` 优先级最高，未指定时查找当前目录 `.env`；所有权检查与执行须使用同一份配置。

## 查看计划并执行迁移

1. **生成只读迁移计划**：使用迁移后部署所采用的配置查看计划：

   ```shell
   powercontext server processing-migrate --action plan --env-file .env
   ```

   早期版本写入的数据库可能缺少本版本新增的 intent 列。计划在 `missing_intent_columns` 中列出这些列，并报告 `required: true`。`apply` 在执行其他任何步骤之前补上这些列，根据已有计数器推导请求与 dirty 标记并建立索引，claim 与报告列初始为空；配置不变时不会使任何 Lease 失效。执行这一步期间，迁移阶段为 `intent_columns:` 加上完成后要回到的阶段。如果 `apply` 在这一阶段中断，计划会报告 `required: true`，`verify` 会报告 `intent marker backfill is not complete`，Server 拒绝启动，直到再次运行 `apply` 完成这一步。

   如果已有同名列但不是 `apply` 添加的（例如扩展列），计划会在 `unsupported_schema` 中将其列为 `was not added by this migration`；本迁移不会沿用或覆盖这样的列。

   计划在 `unsupported_schema` 中列出已有处理表里的其他差异，本迁移不修复这些差异，此时命令以非零状态退出。`apply` 在改动任何内容之前拒绝这样的数据库：不会使任何 Lease 失效，迁移阶段保持原状。

   配置声明了本版本未登记的 Processing Family 时（例如 `artifact_processing_families` 中的名称拼写有误），每个动作都会在写入维护日志之前以 `unsupported_upgrade_configuration` 拒绝，原先可用的配置仍可启动。

2. **停机与备份**：在执行写入前，手动完成以下准备工作：
   - 备份数据库；
   - 停止全部旧后台候选进程及 Worker，并停用自动重启；
   - 暂停所有输入写入与显式触发请求。

3. **执行迁移并校验**：确认上述停机与停写条件就绪后，运行：

   ```shell
   powercontext server processing-migrate --action apply --env-file .env \
     --migration-id rfc1515 --batch-size 100 --maintenance-confirmed
   powercontext server processing-migrate --action verify --env-file .env
   ```

4. **恢复服务**：仅当 `verify` 返回 `ready: true` 后，再恢复 API 写入和后台进程。所有副本必须采用一致的运行模式及 binding/Family 映射（普通启动会拒绝未完成迁移或不兼容的部署配置）。SQLite 和嵌入式 seekDB 上，仅新增能力的变更（例如首次配置 Generation 模型）由 Server 在下次启动时记录，无需在这里执行切换；后续仅调整调度周期、Worker 额度和超时参数时，无需重新执行模式迁移。

## 中断恢复与事务一致性

- `apply` 按有限批次分别提交事务。若中途退出，保持相同的 `--migration-id` 与环境配置重新执行即可；切勿手动清除迁移标记、收据或旧自动目标来尝试“重新开始”。
- 每个 Scope 的迁移收据与 intent、Topic 目标更新在同一事务内提交，因此重复执行已提交的分页不会重复增加请求计数。
- MySQL DDL 在恢复时会逐步核对实际数据状态，不会将“新列已存在”误判为迁移完成。

## 保留的运行时状态

迁移会保留 Topic Pending、Source Cursor 值、CAS generation、证据及发布数据：

- 未覆盖的 Source 转为普通 dirty；未确认的 flush 与未完成自动目标转为已接受调用。Topic 的冻结输入目标仍保存在领域表中，后续新增的普通 Source 不会扩大已知的旧自动目标。
- 旧实现可能在自动波次之外启动 catch-up，并在调用仍在运行时结束原波次。因此缺少 wave 行无法说明 dirty Scope 未曾触发运行；在缺少冻结目标确定边界时，迁移会保守保留旧 Topic Pending 对应的调用责任，交由处理器从 Cursor 恢复（关闭新配置中的自动调度不会撤销这部分恢复责任）。缺少旧 Pending 的 Source 仅校准为普通 dirty，不额外触发新的业务动作。
- 旧自动完成时间保留作为新调度检查基准，延续剩余等待窗口，不以迁移时间重新计时。只有当替代请求、Topic 目标与 Cursor 一致性验证全部通过后，才会清理旧自动目标行。旧表和迁移收据会保留在库中，但运行时不再将旧表作为活动调度队列。

## 切换 global 与 dedicated 模式

`global` 与 `dedicated` 两种模式的双向切换均采用相同的协调停机和写入暂停流程：

1. 修改所有副本的模式配置，重新运行 `plan` 检查迁移计划。
2. 使用**新的迁移 ID** 执行 `apply`（例如 `global-to-dedicated-1`；切回时同样需要使用新 ID）。
3. 迁移会推进并作废旧模式的全部 Lease generation，然后再允许新模式启动，同时保留请求计数、dirty 状态、Topic 目标、Cursor 与调度检查时间，不会重复导入旧处理责任。

SQLite 与 embedded SeekDB 在两种模式下均保留单宿主 `all` 角色，切换模式不会开启进程角色拆分能力；不支持在滚动升级期间混用两种模式。
