# 制品处理故障恢复与 10 万 Scope 测试

[English](README.md) · [逐轮数据](results.jsonl) · [RFC 3481](https://github.com/oceanbase/powercontext/pull/3481) · [百万 Scope 重启测试](million_CN.md) · [百万 Scope 队列补充](million-refill_CN.md)

2026-12-25，Linux，Python 3.14.6。基线为 [master 8ce80944](https://github.com/oceanbase/powercontext/commit/8ce80944f27e3622f902bb17ce3a024eaa5969c8)。运行时压测使用独立的 OceanBase CE 4.3.5.6 实例和合成数据。每轮有 100,000 个不同的 Scope ID，每个 ID 对应一条持久化待办。模型吞吐量和 10 万个并发 Worker 均未测量。

三次 503 后，Topic 能自动继续最后一次业务尝试。已提交的请求和 Token 预留仍会累计。已知必须使用同一故障模型的 10 万条待办，在冷却期间扫描一遍用了 **21.854 秒**，模型出站 **0 次**。健康缓存命中时，准入和成功结算未产生逐次 SQL。共享主机的延迟波动较大，无法据此承诺固定吞吐或无性能回退。

## 故障与数据一致性

| 场景 | 操作与观测 |
| --- | --- |
| 真实模型恢复 | SQLite 上通过 Server 的 ASGI 测试客户端写入一条合成 Source，实际派生 Topic Worker。HTTP 代理给前三次处理请求返回 503，随后转发到已配置的真实生成模型。第三次失败发生在第 39.53 秒，结算后有效尝试为 0，已预留 3 次请求、356,250 Token。第 78.76 秒重新预留。两个上游 200 响应分别报告 2,031 和 2,314 Token。第 122.66 秒游标和已处理代次均为 1，全程无人工重试。503 由代理注入，就绪探测单独应答 |
| 原子记忆与 SDK 重试 | SQLite 上实际派生 Worker，使用受控 HTTP 服务。一次 SDK 调用内 3 次 503 只算 1 次逻辑失败。另一次实验中，连续 9 次 503 构成 3 次逻辑失败，第 60.54 秒进入观察期，Scope 没有新增失败报告。第 90.63 秒重新认领，第 106.78 秒出站，返回 200 后于第 106.93 秒确认游标只推进一次。从第 9 次 503 到恢复出站的 46.34 秒包含冷却和 Worker 启动 |
| 只剩一次机会 | 在 SQLite 3.53.1、嵌入式 SeekDB 1.4.0.0 和 OceanBase 上，直接驱动 Topic 处理器和带认领校验的结算。先用掉 2 次业务尝试和 4 次请求、1,000 Token。HTTP 测试端点连续返回 3 次 503，每次结算后存储次数 3、有效次数 2。预留增至 10 次请求、751,000 Token。立即重试未出站也未扣费。三个后端分别在 30.304、30.352、30.341 秒后再次出站。OceanBase 上另在发布时断开 SQL 连接，保留 12 次请求、1,001,000 Token，重连后再次执行，游标只推进一次 |
| 阶段和预算 | 派生 Worker 分别在 probe、global 连续遭遇 3 次 503。两组共出站 4 次和 8 次，global 暂停时没有重复执行 probe。三个后端上已预留 510 次请求再申请 3 次，均读回 `window_provider_budget_exceeded`，仍为 510 次请求、1,000 Token，未发出新请求 |
| 试跑与预留同时提交 | 在 SQLite 观察期注入共享故障，等待冷却结束。HTTP 端点收到请求时，通过独立只读连接看到了第 3 代试跑令牌、12 次请求、1,001,000 Token 和存储尝试 3。成功后第 4 代恢复健康，游标推进到 1 |
| 两节点确认和反证 | 同一物理机上三个 Linux 进程使用独立 UTS 主机名，共用 OceanBase，通过真实 HTTP 连接访问受控端点。A、B 对同一模型分别连续收到 3 次 429，遵守 1 秒 Retry-After。C 得知观察轮次后成功调用，集群恢复健康。关停另一个 HTTP 监听端口后出现真实拒连，仅本机暂停，恢复监听后可再次调用 |
| 试跑者失联 | A、B 对另一模型分别收到 3 次 503，无反证，进入冷却。C 取得试跑资格后在出站前退出。2 秒后仍无法抢占，再等 70 秒，A、B 同时申请过期令牌，只有一次请求到达端点，成功后两者都能调用。另用 SQLite 触发器拒绝试跑结算写入，已得到的结果仍返回，未过期令牌继续阻止重发 |
| 数据库中断 | TCP 代理实际断开 OceanBase 连接 3.363 秒，覆盖续租。真实 Supervisor 配合受控 Worker，301 次唤醒没有新增扫描。重连后任期从 1 变为 2，恢复连接后 3.117 秒确认完成，另一个任务的业务失败恰好记录一次 |

## 10 万条待办的调度

[scheduler.py](scheduler.py) 使用生产 Supervisor、数据库队列和一个仅确认完成的 Worker。前 99,999 条已有有效认领，最后一条可执行。每页 100 条，页间隔 10 毫秒，扫描和消费周期各 1 秒。记录启动至首次派发的时间，最多读取 1,000 页。两版在不同数据库同步起跑，队列容量为 100。

| 轮次 | master 秒 | 新分支秒 | 耗时变化 | SELECT 次数，master / 新分支 |
| --- | ---: | ---: | ---: | ---: |
| 1 | 45.723 | 45.452 | −0.59% | 3,078 / 3,078 |
| 2 | 40.799 | 40.651 | −0.36% | 3,072 / 3,072 |
| 3 | 42.393 | 43.309 | +2.16% | 3,073 / 3,074 |

两版均只派发最后一条。合并三轮样本后，续租 P95 为 27.00 / 34.59 毫秒（各 25 次），`FOR UPDATE` 语句总耗时 P95 为 22.07 / 25.89 毫秒（各 43 次，最近秩法）。另做了每版 4 次非同步扫描，中位数分别为 37.853 / 47.447 秒。主机同时在运行其他任务，非同步结果有明显差距，仍需在独占环境复测尾延迟。

**队列只剩 1 个空位**时，同样读 1,000 页，master 用 39.005 秒检查 1,000 条，未派发。新分支用 38.212 秒检查 100,000 条并派发最后一条。收益来自跳过已认领任务时仍按页读取，不能外推为模型吞吐提升。

## 健康调用和集群冷却

[run.py](run.py) 使用同进程内三个控制器、一个数据库连接池、一个生成模型和本机 HTTP 固定响应。预热后按 100 条一页连续扫描，再串行抽取 128 条，依次执行入队、出队、认领、PydanticAI 调用和确认。每次续租结束 200 毫秒后再续租。首次出站计到 HTTP 端点收到请求，端到端计到确认提交，均从该样本开始计时，不包含进程启动和完整制品发布。P95 采用包含端点的线性插值。

| 顺序 | 扫描秒 | 扫描 SQL / 其中批量 Lease 读取 | 首次出站 P95 毫秒 | 端到端 P95 毫秒 | 续租 P95 毫秒 | 加锁语句 P95 毫秒 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| master | 13.434 | 2,240 / 0 | 150.968 | 208.061 | 69.914 | 8.841 |
| 新分支 | 19.949 | 2,402 / 26 | 215.232 | 308.297 | 111.373 | 12.819 |
| 新分支 | 20.120 | 2,398 / 26 | 144.759 | 186.109 | 110.349 | 11.253 |
| master | 31.018 | 2,448 / 0 | 234.664 | 338.847 | 121.365 | 15.981 |

- SQL 总数包括事务启动、取数据库时间和续租。批量读取只数 Lease 主键查询。新分支两轮各连续执行 10,000 次热缓存准入和成功结算，分别用时 413.120 和 187.349 毫秒。这个独立循环没有模型 I/O，也没有让出事件循环，两轮均为 0 SQL。实际运行时仍有按时间触发的后台刷新。
- 加锁语句耗时包括网络和执行时间。四轮 `GV$OB_SQL_AUDIT` 各覆盖 8,100 至 8,933 条审计记录，读锁时间与并发等待时间字段均为 0。额外故障轮中，事件名含 `lock` 的语句总等待时间为 3,722 微秒。该统计覆盖整个测试库，包含初始化，不能单独归因到 Lease 行锁。
- 故障轮通过 HTTP 503 返回明确的部署不可用标识和 60 秒 Retry-After。故障提交后 203 毫秒，三个控制器都已暂停。对 10 万条已知依赖执行分页查询和本地判断，共 2,528 条 SQL，其中 64 次批量读取。冷却到期后 488 毫秒，首个试跑到达端点。约 736 毫秒后全部控制器允许调用。时间按数据库截止和本机采样估算。随后扫描与 128 条抽样的结果见逐轮数据。
- 该故障轮在调用准入层指定必需依赖。实际调度器仅缓存每个制品族最近 1,000 条中断提示，按请求代次核对。依赖未知、空投影或可回落的任务仍可能启动 Worker 检查。未测量 10 万个未知窗口同时恢复时的清空时间。

## 停写升级

从 master 的 `v1_6_4` 迁到 `000`，SQLite 空库和直接写入 10 万条 `pc_scopes` 的数据库各 3 个。后者升级前每库 9,719,808 字节。下表单位为毫秒，各列独立取中位数。

| Scope 数 | 规划 | 执行含自动备份 | 验证 | 总耗时 |
| ---: | ---: | ---: | ---: | ---: |
| 0 | 90.14 | 579.18 | 98.51 | 756.44 |
| 100,000 | 124.19 | 1,569.00 | 198.10 | 1,969.65 |

Scope 摘要和两个调度任期（9、17）均未改变，新增 `recovery_state TEXT` 为 SQL `NULL`，再次执行无变更。只跟踪这两张表的写操作时，仅看到 Lease 的一次 ALTER。三个后端另行验证了换主、维护、清理和异常行隔离。SeekDB 和 OceanBase 在执行 Lease ALTER 后立即注入中断，随后从已记录的进度继续，保留了制品和维护记录。原生数据库测试提供了操作员确认的备份引用，未执行备份还原。

## 复现

使用带建库、删库和 SQL 审计读取权限的独立 OceanBase MySQL 测试租户，设置 `POWERCONTEXT_TEST_OCEANBASE_URL`。脚本各自创建并删除随机命名的测试库。三后端回归另设 `POWERCONTEXT_TEST_MIGRATION_SEEKDB=1` 和独立的 `POWERCONTEXT_TEST_MIGRATION_OCEANBASE_URL`。以下命令在仓库根目录执行。`TMPDIR` 应指向可写的临时目录。

```bash
uv sync --locked --extra seekdb
export OPENBLAS_NUM_THREADS=1
BASE=$(mktemp -d "${TMPDIR:?}/master.XXXXXXXX")
git archive 8ce80944f27e3622f902bb17ce3a024eaa5969c8 src | tar -x -C "$BASE"
BENCH=docs/benchmarks/cluster-recovery
for tree in "$BASE" "$PWD" "$PWD" "$BASE"; do
    PYTHONPATH="$tree/src" .venv/bin/python "$BENCH/run.py"
done
OUTAGE=1 PYTHONPATH="$PWD/src" .venv/bin/python "$BENCH/run.py"
for capacity in 100 100 100 1; do
    export PAIR_DIR=$(mktemp -d "$TMPDIR/pair.XXXXXXXX")
    CAPACITY=$capacity PYTHONPATH="$BASE/src" .venv/bin/python "$BENCH/scheduler.py" &
    baseline=$!
    CAPACITY=$capacity PYTHONPATH="$PWD/src" .venv/bin/python "$BENCH/scheduler.py"
    wait "$baseline"
done
uv run --locked --extra seekdb pytest -q tests/builtin/runtime/test_{cluster_recovery,processing_dependency_recovery,topic_memory_work_budget}.py \
    tests/e2e/test_processing_lease_isolation.py \
    tests/e2e/test_processing_nodes_oceanbase.py::test_dropped_database_connections_defer_and_resume_an_unfinished_claim \
    tests/e2e/test_topic_memory_terminal_frontier.py::test_spawned_topic_recovers_last_attempt_after_three_http_503s
uv run --locked --extra seekdb pytest -q tests/builtin/persistence/test_mysql_migration_runner.py -k lease-recovery
```

调度器配对数据采集时复用了已填充的库。脚本会在新库预置一条已过期的调度租约。不设置 `PAIR_DIR` 可顺序运行，复现单空位对照。上面的多进程和真实上游测试为额外手工实验，脚本只使用本机 HTTP 测试端点。
