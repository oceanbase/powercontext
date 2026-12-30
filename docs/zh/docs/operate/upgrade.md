---
title: 升级 PowerContext
description: 停写、换包、启动，识别升级状态并在中断后安全重试。
---

# 升级 PowerContext

> **版本范围**　本文描述 [RFC 3558](https://github.com/oceanbase/powercontext/pull/3558) 的目标流程，尚未发布。仅在目标版本明确支持当前存储及来源版本时使用。旧版继续按[已发布版本的迁移说明](database-migrations.md)操作，专项迁移遵循相应版本说明。

## 升级前准备

若由 Ops 管理安装，请先核对[目标版本兼容性](managed-local-server.md#数据库兼容与准入边界)。

**使用旧 Candidate 表的部署**（如 1.3.0 的 `pc_artifact_candidate_versions`）须在停服前暂停新 Dream 请求，让旧版处理完所有 `queued` 和 `running` 任务。否则迁移会返回 `dream_tasks_require_drain`。详见 [Dream 协调升级](../workflows/review-dream-revisions.md#协调升级)。

PowerContext 升级不自动备份或还原数据库。启动新版本前，如需回退，请先参考 [数据库备份与恢复](./database-backup-recovery.md) 手工创建恢复点。

先核对进程环境与 Server 配置文件指向同一个数据库。若 `POWERCONTEXT_SERVER_DATABASE_*` 或 `POWERCONTEXT_HOME` 冲突，先消除冲突，再启动或诊断。个人服务必须指向原库的绝对路径。SQLite 用 `POWERCONTEXT_SERVER_DATABASE_URL` 指定原数据库文件，嵌入式 seekDB 用 `POWERCONTEXT_SERVER_DATABASE_PATH` 指定原数据目录。原来使用相对路径时，请按服务进程的工作目录核实原库位置。无法确认时停止升级。

通过 MySQL 协议连接 OceanBase、OceanSeek 或单机服务端 seekDB 时，账号需能查询 `information_schema.USER_PRIVILEGES`、`information_schema.SCHEMA_PRIVILEGES`。PowerContext 必须查到直接授予当前账号的 `TRIGGER` 权限，授权范围为目标库全名或全局。仅通过角色、通配模式或单表授权无法证明触发器可见。建议只授权目标库，无需管理员权限。若报 `database_access_denied`，请核对上述权限。仅凭 `SHOW TRIGGERS` 返回空结果，无法断定库中没有触发器。

使用共享库时，在停服前核对以下权限。

- 账号能验证数据库身份。在 OceanBase 用户租户中，允许执行 `effective_tenant_id()` 并读取 `oceanbase.GV$OB_PARAMETERS` 和 `oceanbase.DBA_OB_TENANTS`。账号还需能查看表、表定义、触发器和索引。
- 允许对同一目标建立两个事务会话。初始化或迁移时，若缺少 `pc_maintenance_state`，需要 `CREATE TABLE` 权限。账号还需能在此表执行 `SELECT`、`SELECT ... FOR UPDATE` 和 `INSERT`。预建锁表后仍需具备待执行修订所需的数据与结构变更权限。

## 标准升级

个人服务升级时，沿用原解释器、软件包来源、扩展、配置和数据库。任一步失败都应停止。

1. 执行 `powercontext service stop`，确认所有写入方都已停止。按需在此时备份。
2. 按原安装方式从下表中**选择一种**换包方式。
3. 执行 `powercontext --version`。如果输出与目标版本不一致，保持停服，检查安装环境及 `PATH`。
4. 如果修改了配置文件，先核对原库路径，在停服期间执行 `powercontext service install --env-file <path>` 重新登记。执行 `powercontext service start` 启动新版。

| 原安装方式 | 换包操作 |
| --- | --- |
| 官方安装脚本 | 使用原参数重新运行[安装脚本](../get-started/install-and-run.md)，指定 `--version <目标版本>`。即使选择 `latest`，脚本也会安装一个固定版本。 |
| uv 固定版本 | 在原安装命令中替换版本，例如 `uv tool install --force "powercontext[cli,server]==<目标版本>"`。保留原有的 `seekdb` 等额外扩展。 |
| uv 未固定版本，目标为最新发布版 | 执行 `uv tool upgrade powercontext`。原安装固定了版本时，此命令可能返回成功却没有换版。 |
| Git | 将原安装命令中的 Git 引用换成目标版本。 |

启动时会自动完成数据库迁移。前台或容器部署请先停止旧进程或容器，更新安装包或镜像后以 `powercontext server run` 启动。

如果服务登记仍指向旧解释器，不要直接启动旧程序。核对安装环境和数据库配置，按[个人服务部署说明](deploy-server.md#运行持久个人-server)重新登记。升级期间沿用原有向量配置。已有库首次开启向量，请在升级后单独执行[在线向量补算](vector-backfill.md)流程。该流程不支持切换已有模型。

## 多实例部署

1. 暂停 Worker、定时任务和自动拉起。停止所有写入并关闭共享数据库的全部实例。
2. 先只升级并启动实例 A。向 A 执行 `powercontext --json ready`，等待服务就绪。
3. 启用向量时，对 A 执行 `powercontext --json capabilities`。确认 `vector_backfill` 中 `atomic-memory` 和 `topic-memory` **两项**的 `status` 都为 `ready`。缺项表示状态未知，暂不启动 B。参见[响应示例](vector-backfill.md)。
4. 为实例 B 及其余实例换包，再启动。

升级锁不能阻止业务写入。不支持滚动升级。B 应使用与 A 相同的版本和存储配置。

## 迁移诊断

切换 [Processing 配置](database-migrations.md#processing-配置维护)或[修复 Atomic Memory 投影](database-migrations.md#atomic-memory-投影维护)需要单独的离线维护。常规升级无需这些步骤。

通用 `powercontext server db-migrate plan` 与 `powercontext server db-migrate apply` 已移除。请使用 `powercontext server db-migrate status` 和 `powercontext server db-migrate verify` 查看状态并诊断问题。

**嵌入式 seekDB** 运行时独占数据目录。请查看 Server 日志，个人服务也可执行 `powercontext service status`。此时数据库诊断可能返回 `migration_locked`，须等引擎停止后再执行。通过数据库连接访问的独立 seekDB 不受此限制。

将发布脚本中的计划、备份确认和执行步骤改为启动新版主进程。单独安排需要的备份，不向新命令透传旧参数。只读检查须使用与服务相同的配置。下例用于前台部署。

```bash
powercontext server db-migrate status --env-file /srv/pc/server.env
powercontext server db-migrate verify --env-file /srv/pc/server.env
```

`status` 返回成功仅代表查询成功，无法观察的执行状态显示为未知。`verify` 检查数据库，验收不完整时返回非零。用指向目标实例的 `powercontext --json ready` 检查能否接流量，用 `powercontext --json capabilities` 查看具体检索能力。

## 超时和重试

个人服务停止时，`powercontext service status --json` 返回非零退出码。存在可信进度记录时，`startup.updated` 和 `startup.committed_revision` 显示上次确认的时间和修订。步骤中断时显示 `phase=unknown`、`applying=null`。已报告的失败保留 `phase=failed` 和 `error_code`。没有进度记录时不能据此判断成败。

| 现象 | 操作 |
| --- | --- |
| 终端超时或失联 | 另开终端，用 `powercontext service status` 或原管理器查看进程和日志。仍在执行就继续等待。在原 `service start` 终端按 Ctrl+C 可能触发停服清理。不要启动第二个执行者。 |
| 进程退出或失锁 | 保持停写。确认原写入方已退出或隔离，并检查是否还有在途 DDL。仅凭锁已释放无法确定操作结束。在原机或已换包的 B 选一处重试原启动命令。已完成的步骤由 Server 复核。 |
| DDL 仍在执行、同名冲突或结果未知 | 等待在途任务结束。无法确认时请 DBA 核对对象定义、数据与可用性。不要清锁、改版本号、重发 DDL 或删除同名对象。 |
| 共享库报告 `recovery_required` 且涉及 `pc_source_write_plugins` 或 `pc_artifact_processing_binding_states` | 重试前先按下文的[共享库修订中断处理](#共享库修订中断处理)核对。 |
| 旧版维护记录停在 `preparing` | 保持停写，保留记录。仅当确认新版没有写入、原工具支持当前数据库时，才用原工具收尾。否则先请 DBA 核查。 |
| 数据库已验收但服务未就绪 | 排查端口、配置及组件，修复后再启动。配置不一致时不要改写共享存储。 |
| 需要回退 | 停止新版及所有写入。仅重装旧包无法撤销已提交的变更。先在隔离环境恢复并验收旧版本及其配套数据。 |

### 共享库修订中断处理

初始化或升级共享库时，迟到的建表请求可能让后续修订已删除的表再次出现。请在 Server 日志中查找 `recovery_required` 和涉及的修订。

| 最后提交的修订 | 待完成的修订 | 涉及的表 |
| --- | --- | --- |
| `v1_4_1_005` | `v1_4_1_006` | `pc_source_write_plugins` |
| `v1_4_1_006` | `v1_5_0_001` | `pc_artifact_processing_binding_states` |

保持停写，隔离原写入方。请 DBA 检查在途 DDL，并对照数据库核实**待完成修订的全部变更**。若变更已全部生效且没有在途 DDL，可在一个实例上重新启动，由 Server 复核。

若变更不完整或无法确认，反复启动无法解决。保留数据库和日志。没有恢复副本时，请将修订号、对象名和脱敏日志提供给 DBA 和 PowerContext 维护者，共同制定恢复方案。不要自行重放 DDL 或修改修订号。
