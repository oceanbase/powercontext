---
title: 在 Kubernetes 上部署
description: 使用 Helm 和外部 OceanBase 部署 API 与后台进程。
---

# 在 Kubernetes 上部署

> **先确认目标版本。** 下文的计划、执行和备份参数只适用于提供这些命令的版本。支持启动时升级的版本请使用[升级指南](upgrade.md)，需要回退时请先阅读[备份与恢复](database-backup-recovery.md)。

本文面向平台工程师，说明如何通过 [Helm Chart](https://github.com/oceanbase/powercontext/tree/master/deploy/helm/powercontext) 部署 `api` 与 `background` 角色并连接外部 OceanBase。

- **内置能力**：提供已有 Secret 引用、API 健康探针、ClusterIP Service、可选 Ingress 与资源配置。
- **外部管理项**：Pod Disruption Budget（PDB）与 topology-spread constraints 需在 Chart 外单独管理；MCP 的 stateless Streamable HTTP 由运行时挂载行为决定，无独立环境变量开关。

## 部署前提与限制

- **镜像与后端**：部署前需指定固定版本的应用镜像并准备 Secret。Chart 仅支持连接外部 OceanBase，不支持 SQLite 或内嵌 seekdb（这两类后端请使用单进程部署）。
- **支持[启动时升级](upgrade.md)的镜像**：Chart 没有迁移钩子。预先创建 OceanBase 数据库并核对[账号权限](../get-started/install-and-run.md#使用-oceanbase)。跳过手工迁移，按下文分阶段拉起副本。
- **旧版镜像**：首次安装前即使是空库也要使用目标镜像完成完整 Server [数据库迁移](database-migrations.md)，确认输出 `server_ready=true` 后再启动 Pod。使用持久化证据目录和 `--lock-coordination single-host`，所有命令及重试都在同一台维护主机上运行，保持 hostname 与目录路径一致。

## 架构角色与资源规划

- **后台副本与处理队列**：多个 `background` 副本通过数据库租约选出一个活跃 supervisor，由它扫描待处理的工作。`background.queue` 选择处理队列：默认的 `memory` 只有这个 supervisor 运行 Worker，其余副本候选待命；`database` 或 `redis` 让每个 `background` 副本都从共享队列取出并运行 Worker，见[多进程处理](configuration.md#多进程处理)。`redis` 从 Secret 的 `redis-url` 键读取地址。
- **后台健康判断**：当前 `background` runner 没有 HTTP 健康端点，Pod Ready 仅反映容器进程存活，运维时应结合数据库租约续期、进程日志与持久化处理进度判断任务状态。
- **并发配额与资源预算**：`background.maxWorkers` 通过兼容别名设置 Topic Memory 配额，代表启用能力的总配额基数而非进程上限。配额按每个运行 Worker 的副本分别计算。例如，`maxWorkers=2` 且七个内置 family 全部启用时，每个这样的副本配额合计为 11；使用验收配置（启用四个 family）时，配额合计为 8；未配置生成模型时默认不启用任何 family。请为 supervisor 及其拉起的子进程共同规划 CPU 与内存资源。

## 集群安全上下文配置

可通过 `commonLabels`、`podAnnotations`、`podSecurityContext` 与 `securityContext` 适配集群安全策略。

> [!TIP]
> 若集群通过准入控制器自动分配 UID/GID，请将 `podSecurityContext` 中的 `runAsUser`、`runAsGroup` 与 `fsGroup` 设为 `null`，并提前验证准入规则与持久卷权限。

## 安装与升级流程

具体容器命令参见 Chart 目录下的 README。生产部署与升级按以下顺序执行：

1. **升级已有数据库时**：停止全部写入和自动拉起，按需备份。旧版还需审阅迁移计划并完成整库迁移，专项流程见 [Atomic Memory 迁移](atomic-memory-migration.md)和[处理状态迁移](artifact-processing-migration.md)。
2. **分阶段拉起副本**：先启动一个 `api` Pod，保持 `background` 副本数为 `0`。等静态 Bearer 的 Access 绑定初始化完成且 API 就绪。支持启动时升级且启用了向量的版本，还要确认[两类向量补算](vector-backfill.md)都已就绪，再恢复目标副本数。
3. **升级镜像验证**：每次更换应用镜像或 schema 时，使用目标镜像单独验收初始化、副本启动与 Pod 替换流程。

## 集群验收

在隔离的测试 namespace 与可丢弃的外部 OceanBase 实例中，将 Chart 的 `values-acceptance.yaml` 与目标镜像、Secret 引用配合使用，执行集群验收。

该验收配置默认启用 2 个 `api` 副本、1 个初始 `background` 副本以及 `test` 生成模型，并按以下规则检查集群行为：

- 验收脚本会写入测试数据、删除并重建 Pod、调整 `background` 副本数，因此必须显式传入 `--confirm-disposable`。
- 脚本拒绝少于 2 个 `api` 副本的拓扑，并在创建测试数据前后及替换 `api` Pod 后确认至少 2 个 `api` Pod 处于 Ready 状态。
- 脚本在两个子 Scope 中验证跨 Pod 游标分页：在一个 `api` Pod 上以 `limit=1` 获取游标后，由其余 `api` Pod 续读，确认签名键在多副本间正确共享且结果无遗漏、无重复。
