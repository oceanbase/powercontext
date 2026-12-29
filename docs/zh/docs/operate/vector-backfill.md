---
title: 在线向量补算
description: 在单个受管 Server 中补齐历史 Atomic Memory 和 Topic Memory 向量。
---

# 在线向量补算

本文适用于支持[启动时升级](upgrade.md)和 `server prepare-vectors` 的版本。旧版请遵循[对应版本的迁移说明](database-migrations.md)。

单个 Server 可以在继续提供读取、全文检索和正常写入的同时，补齐历史 Atomic Memory 和 Topic Memory 向量。新增和修订内容仍同步计算 embedding，并与正文一起提交。该流程支持带 sqlite-vec 的 SQLite、嵌入式 seekDB 和 OceanBase。

## 首次配置 embedding

全新空库在首次启动前配置 embedding profile 即可。**已有受管数据库首次启用向量**时，按以下步骤操作。命令以前台部署为例。

1. 如需升级数据库，先用**原配置**完成[标准升级](upgrade.md)，不要在升级数据库修订的同时启用向量。
2. 停止全部 Server、Worker 和定时写入任务，暂停自动拉起。需要回退时，在变更存储前[创建恢复点](database-backup-recovery.md)。
3. 保持数据库目标不变。复制一份受保护的主 Server 配置，在副本中设置[embedding 模型、稳定的 profile ID 和向量维度](../workflows/configure-vector-search.md)。准备和启动都使用这份文件。

   ```bash
   powercontext server prepare-vectors --env-file /srv/pc/vectors.env
   ```

   仅在命令成功且返回 `state=prepared` 后继续。此时已准备向量存储并登记待办，历史向量尚需计算。若中断，保持停写，排查提示的原因，确认安全后用同一配置重试。
4. 仅启动**一个**使用新配置的 Server。

   ```bash
   powercontext server run --env-file /srv/pc/vectors.env
   ```

   个人服务请先将新配置登记到服务，再启动该服务。不要同时启动第二个前台进程。

## 升级后已有 family 新增向量能力

沿用原 embedding profile 完成[标准升级](upgrade.md)。第一个新版 Server 会自动安排待补算的任务，无需执行 `prepare-vectors`。向量已完整的 family 仍可进行向量检索。

## 查看完成状态

在另一个终端将客户端指向第一个 Server，沿用部署现有的认证方式。

```bash
powercontext --json capabilities
```

CLI 会主动查询两项补算状态。直接访问 HTTP 接口时，用 `GET /v1/capabilities?include_vector_backfill=true`。默认 HTTP 响应省略 `vector_backfill`。以下响应片段中，Server 可以接流量，但 Topic Memory 仍在补算。

```json
{
  "vector_backfill": {
    "atomic-memory": {"status": "ready", "last_error_code": null},
    "topic-memory": {"status": "running", "last_error_code": null}
  }
}
```

**共享库启动第二个副本前**，先确认第一个 Server 已就绪。启用 embedding 时，还要确认 `atomic-memory` 和 `topic-memory` **两项**的 `status` 都为 `ready`。仅靠 `ready` 命令和检索模式列表无法判定补算完成。若第二个实例报 `vector_backfill_requires_single_server`，让它保持停止，等两项都就绪后再启动。

| 分项状态 | 操作 |
| --- | --- |
| `running` 或 `verifying` | 等待补算或验收完成，再次查询。 |
| `failed` | 查看 `last_error_code` 和 Server 日志，排除原因后重启单个 Server。 |
| `absent` | 未启用 embedding profile。若原本需要向量检索，请核对配置。 |
| 缺少字段、值为 `null` 或缺少某一项 | 状态未知，核对访问地址、版本和请求参数。 |

某一类记忆补算期间，自动召回使用全文检索，显式 vector/hybrid 查询返回 HTTP 503 和 `vector_not_ready`。Atomic Memory 后台抽取在 `atomic_memory_related_mode=auto`（默认）或 `fts` 时使用全文检索并继续处理。显式选择 `vector` 或 `hybrid` 时，只有启用 `atomic_memory_related_fts_fallback` 才会改用全文检索，否则暂缓抽取，不消费 Source。Topic Memory 后台处理使用全文检索召回历史候选，并继续为新内容生成向量。

补算完成后自动开放向量召回，无需重启。中断后重启会从已提交的进度恢复。没有手动暂停或恢复命令。本流程不支持更换或停用 profile，也不支持多副本同时补算。

## 限制后台工作量

历史补算与正常写入共用[推理配置](configuration.md) `embedding_batch_size`（默认 10）、`embedding_input_tokens_per_text_limit` 和
`embedding_input_tokens_per_batch_limit`。未配置 token 上限时，PC 仅按条数分批。以下 `server.env` 配置只控制后台补算。

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_BATCH_SIZE` | `20` | 每批扫描读取的 Artifact head 数量 |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_CONCURRENCY` | `1` | 补算模型请求的最大并发数（`1` 为串行，`> 1` 启用有界流水线） |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_REQUESTS_PER_SECOND` | `1` | 每秒最多发起的补算请求数量 |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_COMMIT_MAX_VECTORS` | `5`（SQLite）/ `20`（seekDB、OceanBase） | 单个回写事务最多提交的向量条数（超大 Topic 仍保持单事务原子提交） |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_WRITE_PAUSE_MS` | `30`（SQLite）/ `10`（seekDB、OceanBase） | 每片写回事务提交后在锁外让出的毫秒数 |

每次模型请求只包含一个 Scope。Topic 向量可以分多次请求计算，但主题及其原有分块的向量一起发布。
单条输入超过已配置的单条或每批 token 上限时，补算失败，不截断正文或重新分块。

所有后端默认使用 `concurrency=1` 和 `requests_per_second=1`，以减少对在线读写的影响。
SQLite 应保持 `concurrency=1`，每次少量提交，并保留非零的写入暂停时间，以减少单写入者限制带来的争用。
对于 seekDB 和 OceanBase，如果数据库和模型服务均有余量，可以显式提高 `concurrency` 和 `requests_per_second`，
例如将两者都设为 `2`，同时保持 `write_pause_ms=10`。这可以缩短历史补算时间，代价是补算期间在线检索的尾延迟更高。
