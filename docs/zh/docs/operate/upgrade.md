---
title: 升级 PowerContext
description: 停写、换包、启动，识别升级状态并在中断后安全重试。
---

# 升级 PowerContext

> **版本范围**　本文描述 [RFC 3558](https://github.com/oceanbase/powercontext/pull/3558) 的目标流程，尚未发布。仅在目标版本明确支持当前存储及来源版本时使用。旧版继续按[已发布版本的迁移说明](database-migrations.md)操作，专项迁移遵循相应版本说明。

## 升级前准备

PowerContext 升级不自动备份或还原数据库。启动新版本前，如需回退，请先参考 [数据库备份与恢复](./database-backup-recovery.md) 手工创建恢复点。

## 标准升级

以下适用于 uv 管理的个人服务。逐条执行，任何一步失败立即停止。保留原配置、解释器、存储位置和安装选项。

```bash
powercontext service stop
# 确认已停稳。在这里完成所需的手工备份。
uv tool upgrade powercontext
powercontext service start
```

启动时会自动完成数据库迁移。前台或容器部署请先停止旧进程或容器，更新安装包或镜像后以 `powercontext server run` 启动。

如果服务登记仍指向旧解释器，不要直接启动旧程序。核对安装环境和数据库配置，按[本地服务管理](managed-local-server.md)重新登记。已有库首次开启向量或切换模型需单独准备。请沿用原有配置完成升级，确认目标版本支持对应的[向量准备流程](vector-backfill.md)后再启用。

## 多实例部署

多实例共享同一数据库时：

1. 暂停 Worker、定时任务和自动拉起。停止所有写入并关闭全部实例。
2. 升级并启动实例 A，等待其就绪，确认多实例所需能力均已通过验收。
3. 实例 A 就绪后，为实例 B（及其他实例）换包再启动。

升级锁不能阻止业务写入。不支持滚动升级。B 应使用与 A 相同的版本和存储配置。

## 迁移诊断

通用 `powercontext server db-migrate plan` 与 `powercontext server db-migrate apply` 已移除。请使用 `powercontext server db-migrate status` 和 `powercontext server db-migrate verify` 查看状态并诊断问题。

将发布脚本中的计划、备份确认和执行步骤改为启动新版主进程。单独安排需要的备份，不向新命令透传旧参数。只读检查须使用与服务相同的配置。下例用于前台部署。

```bash
powercontext server db-migrate status --env-file /srv/pc/server.env
powercontext server db-migrate verify --env-file /srv/pc/server.env
```

`status` 返回成功仅代表查询成功，无法观察的执行状态显示为未知。`verify` 检查数据库，验收不完整时返回非零。用指向目标实例的 `powercontext --json ready` 检查能否接流量，用 `powercontext --json capabilities` 查看具体检索能力。

## 超时和重试

| 现象 | 操作 |
| --- | --- |
| 终端超时或失联 | 用 `powercontext service status` 或原管理器查看进程和日志。仍在执行就继续等待。不要启动第二个执行者。 |
| 进程退出或失锁 | 保持停写。确认原写入方已退出或隔离后，在原机或已换包的 B 选一处重试原启动命令。已完成的步骤由 Server 复核。 |
| DDL 仍在执行、同名冲突或结果未知 | 等待在途任务结束。无法确认时请 DBA 核对对象定义、数据与可用性。不要清锁、改版本号、重发 DDL 或删除同名对象。 |
| 数据库已验收但服务未就绪 | 排查端口、配置及组件，修复后再启动。配置不一致时不要改写共享存储。 |
| 需要回退 | 停止新版及所有写入。仅重装旧包无法撤销已提交的变更。先在隔离环境恢复并验收旧版本及其配套数据。 |
