---
title: 部署与运维
description: 持续运行 Server，查找部署、监控与恢复步骤。
---

# 部署与运维

本组文档面向 SRE、平台工程师与自托管运维人员，覆盖 PowerContext Server 与 Gateway 的部署、配置、数据库迁移、可观测性及故障恢复。

按当前运维任务选择入口：

| 任务 | 指南 |
| --- | --- |
| 持续运行个人 Server、部署容器或启用认证 | [部署 Server](deploy-server.md) |
| 了解统一数据库升级、备份与服务启停设计 | [数据库迁移设计](database-migrations.md) |
| 升级或切换后台监督模式 | [迁移 Artifact 处理状态](artifact-processing-migration.md) |
| 导出本地 SQLite 归档或恢复归档 | [可移植归档](portable-archive.md) |
| 查看日志、指标和 Trace | [可观测性](observability.md) |
| 将 Trace 发送到分析服务 | [Phoenix](trace-with-phoenix.md)、[Langfuse](trace-with-langfuse.md) |
| 诊断失败并恢复服务或数据 | [诊断与恢复](troubleshoot.md) |
| 在 Dashboard 中管理会话启动候选记忆 | [为会话启动选择记忆](../workflows/manage-artifact-tags.md#为会话启动选择记忆) |
| 查找默认值和环境变量 | [配置](configuration.md) |

原生个人服务在 Linux 使用 `systemd`，在 macOS 使用 `LaunchAgent`，在 Windows 使用 `Task Scheduler`。Windows 支持目前处于 `experimental` 阶段，安装时需遵循对应的服务与环境文件要求。
