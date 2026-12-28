---
title: 在线向量补算
description: 在单个受管 Server 中补齐历史 Atomic Memory、Topic Memory 和 Experience 向量。
---

# 在线向量补算

单个受管 Server 可以在继续提供读取、全文检索和正常写入的同时，计算缺失的历史 Atomic Memory、Topic Memory 和 Experience embedding。正常新增和修订仍同步计算 embedding，并与正文一起提交。本流程支持使用 sqlite-vec 的 SQLite、嵌入式 seekDB 和 OceanBase。

## 首次配置 embedding

1. 按[配置向量检索](../workflows/configure-vector-search.md)在 `server.env` 中配置 embedding 模型、稳定的 profile ID 和向量维度。
2. 停止 Server 和其他全部写入进程，备份数据库，然后使用修改后的配置执行现有维护命令：

   ```bash
   powercontext server db-migrate plan --env-file /path/to/server.env --backup manual
   powercontext server db-migrate apply \
     --env-file /path/to/server.env \
     --plan-id REPLACE_WITH_PLAN_ID \
     --backup manual --backup-confirmed --maintenance-confirmed --yes
   powercontext server db-migrate verify --env-file /path/to/server.env
   ```

   即使 schema 已是最新，计划仍会包含 `embedding_enablement`。维护过程准备向量存储及 profile 声明，不计算历史 embedding。OceanBase 还需要[数据库迁移](database-migrations.md)说明的证据目录和协调参数。
3. 启动 Server：

   ```bash
   powercontext server run --env-file /path/to/server.env
   ```

   Runtime 自动创建并执行补算。仅修改 `server.env`，不能让已有受管数据库在启动时自动创建向量存储。空的本地数据库保留自动初始化行为。

## 升级后已有 family 新增向量能力

保留现有 embedding 配置。停止写入、升级 PowerContext、应用并核验数据库迁移，然后重启 Server。Runtime 发现历史向量缺失后自动补算，无需单独执行命令。向量已完整的其他 family 保持向量召回。

Experience 补算覆盖数据库中的所有 Scope。`trigger` 或 `resolution` 任一路缺失时会重新计算两个向量。
即使请求或提交上限设为 1，两个向量仍在同一事务中提交。验证完成前，Prepare 对 Experience 使用文本检索，
完成后自动切换为混合召回。搜索接口仍默认查文本。详见[检索 Artifact](../workflows/search-artifacts.md)。

## 查看完成状态

使用部署现有的认证方式访问 `GET /v1/capabilities?include_vector_backfill=true`。默认响应省略 `vector_backfill`。显式请求后，该字段分别报告各 family 的状态。

```json
{
  "vector_backfill": {
    "atomic-memory": {"status": "running", "last_error_code": null},
    "topic-memory": {"status": "ready", "last_error_code": null},
    "experience": {"status": "verifying", "last_error_code": null}
  }
}
```

请按 family 名称读取状态，允许 Server 增加新键。若 `vector_backfill` 缺失、为 `null` 或未包含某个 family，该 family 的状态未知。

`absent` 表示未配置 embedding profile；`running` 表示补算待执行或执行中；`verifying` 表示正在核验完整性；`failed` 携带脱敏后的错误类别 `last_error_code`；`ready` 表示可使用向量召回。补算状态不改变 `/health/ready`。

已配置模型的 family 处于 `running`、`verifying` 或 `failed` 时，自动召回使用全文检索，显式 vector/hybrid 查询返回 HTTP 503 和 `vector_not_ready`。Atomic Memory 后台抽取在 `atomic_memory_related_mode=auto`（默认）或 `fts` 时使用全文检索并继续处理。显式选择 `vector` 或 `hybrid` 时，只有启用 `atomic_memory_related_fts_fallback` 才会改用全文检索，否则暂缓抽取，不消费 Source。Topic Memory 后台处理使用全文检索召回历史候选，并继续为新内容生成向量。

补算完成后自动开放向量召回，无需重启。中断后重启会从已提交的进度恢复。失败任务记录错误日志和状态，排除原因后重启即可重试。不提供手动暂停/恢复命令。本流程不支持更换模型、停用 embedding 或多个 Server 副本。

## 限制后台工作量

历史补算与正常写入共用[推理配置](configuration.md) `embedding_batch_size`（默认 10）、`embedding_input_tokens_per_text_limit` 和
`embedding_input_tokens_per_batch_limit`。未配置 token 上限时，PC 仅按条数分批。以下 `server.env` 配置只控制后台补算。

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_BATCH_SIZE` | `20` | 每批扫描读取的 Artifact head 数量 |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_CONCURRENCY` | `1` | 补算模型请求的最大并发数（`1` 为串行，`> 1` 启用有界流水线） |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_REQUESTS_PER_SECOND` | `1` | 每秒最多发起的补算请求数量 |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_COMMIT_MAX_VECTORS` | `5`（SQLite）/ `20`（seekDB、OceanBase） | 单个回写事务的向量条数上限。即使超过上限，同一 Topic 的全部向量或同一条 Experience 的两个向量也会在一个事务内提交。 |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_WRITE_PAUSE_MS` | `30`（SQLite）/ `10`（seekDB、OceanBase） | 每片写回事务提交后在锁外让出的毫秒数 |

每次模型请求只包含一个 Scope。Topic 及其原有分块的向量一起发布。
对于 Atomic Memory 和 Topic Memory，单条输入超过配置的单条或整批 token 上限时，补算失败。
对于 Experience，PC 会[切分超长输入并聚合向量](../workflows/search-artifacts.md#experience-向量与混合检索)。
每次重试和每次分段请求都受相同的限速与并发约束。
如果模型服务连单个字符都判定为超长，补算失败，游标停留在上次提交的位置。

所有后端默认使用 `concurrency=1` 和 `requests_per_second=1`，以减少对在线读写的影响。
SQLite 应保持 `concurrency=1`，每次少量提交，并保留非零的写入暂停时间，以减少单写入者限制带来的争用。
对于 seekDB 和 OceanBase，如果数据库和模型服务均有余量，可以显式提高 `concurrency` 和 `requests_per_second`，
例如将两者都设为 `2`，同时保持 `write_pause_ms=10`。这可以缩短历史补算时间，代价是补算期间在线检索的尾延迟更高。
