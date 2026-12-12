# PR #2735：master 与 Rust 改造性能对比

后续验证：原始单轮 Atomic Memory 写入结果的多轮复核见 [OceanBase 写入复测报告](oceanbase-write-recheck-2026-12-12.zh.md)。下文保留首次测量数据。

最明显的端到端收益出现在宽泛中文 Topic Memory 检索：SQLite 吞吐为 master 的 4.77 倍。Atomic Memory 写入为 1.05 倍，Topic Memory 写入为 1.44 倍。收益依赖场景，不能把纯分词加速比当成整机或完整 Server 加速比。 OceanBase 的单轮结果中，Atomic Memory 写入吞吐为 0.91 倍、混合负载为 0.99 倍，未出现全面提速。

基线为 `origin/master` 的 `5364e994e03530ae2121a18087dc7203165e5cdc`；被测改造版为 `e8d003782`，已包含合并提交 `06a8af813`。

使用两套独立环境和相同 CPython 3.12.13，运行时依赖版本一致。原生扩展通过项目正常构建流程以 release 模式编译，Rust 版本为 1.97.1。宿主 CPU 为 Intel Xeon Platinum 8369B @ 2.90GHz，Server 使用单进程，客户端和 Server 固定使用 CPU 4–7；宿主机和 OceanBase 实例仍与其他任务共享，未控制系统页缓存。

本次使用可复现的合成中文语料，实际启动 Server，通过真实 HTTP 写入、检索真实 SQLite/OceanBase。没有 mock 分词器、数据库或 HTTP。关闭自动处理与模型推理，结果不代表 LLM、Gateway 或宿主集成性能。

[场景与复现方法](../BRANCH-COMPARISON.md) · [完整原始样本](branch-comparison-2026-12-12.json)

## 分词器

三轮交替运行 master/Rust，每轮每个分词场景取七次热态测量，以下为三轮中位数的中位数。该语料的全部输出摘要一致；这不代表不同 Unicode 契约在所有输入上等价。

中文文档批次的各轮中位数范围：master 为 475.6–1234.8ms，Rust 为 66.4–132.4ms。共享主机的轮次波动明显，不应据此宣称精确或具有统计显著性的加速比。

| 场景 | master 耗时 ms | Rust 耗时 ms | 加速比 |
| --- | ---: | ---: | ---: |
| 4K 字符中文文档 × 32 | 495.281 | 86.203 | 5.75× |
| 4K 字符英文文档 × 32 | 30.770 | 8.989 | 3.42× |
| 4K 字符混合文档 × 32 | 79.438 | 33.903 | 2.34× |
| 64K 字符中文长文档 × 2 | 534.941 | 83.220 | 6.43× |
| 短查询 × 1,000 | 47.766 | 9.599 | 4.98× |
| 4K 字符混合文本跨度定位 × 16 | 72.827 | 29.355 | 2.48× |

表中耗时对应一次完整批次；各场景的调用数量、字符数量与每次计时均保留在原始 JSON 中。

## SQLite 真实 HTTP 压测

每轮每版分别写入 128 条 Atomic Memory 和 128 条 Topic Memory，另有每类一条不计时的预热记录。每个检索/混合场景执行 240 次请求。运行三轮，以下为各轮指标的中位数。

| 场景 | master req/s | Rust req/s | 吞吐比 | master p95 ms | Rust p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| atomic-memory_write | 13.6 | 14.3 | 1.05× | 116.9 | 106.4 |
| topic-memory_write | 8.3 | 11.9 | 1.44× | 174.7 | 133.7 |
| atomic-memory_search_c1 | 26.5 | 29.5 | 1.12× | 71.7 | 66.2 |
| atomic-memory_search_c8 | 50.9 | 57.9 | 1.14× | 220.1 | 191.7 |
| atomic-memory_search_c32 | 57.6 | 72.0 | 1.25× | 751.6 | 613.7 |
| topic-memory_search_c1 | 14.2 | 19.7 | 1.39× | 112.9 | 91.6 |
| topic-memory_search_c8 | 21.3 | 40.1 | 1.88× | 515.7 | 273.4 |
| topic-memory_search_c32 | 23.5 | 40.2 | 1.71× | 1853.4 | 1077.4 |
| atomic-memory_broad_chinese_c8 | 19.6 | 46.0 | 2.35× | 557.8 | 247.3 |
| topic-memory_broad_chinese_c8 | 1.0 | 4.8 | 4.77× | 12166.3 | 2452.7 |
| atomic_mixed_80read_20write_c8 | 38.6 | 40.7 | 1.05× | 793.8 | 728.1 |

共 14,496 次计时请求，错误 0 次。精确查询逐次核验 Artifact 身份；宽泛查询逐次核验数量、去重和身份集合。
master：Server 采样 RSS 峰值 380.0MiB；3 轮计时阶段的累计 Server CPU 用量 681.14 秒。
rust：Server 采样 RSS 峰值 351.0MiB；3 轮计时阶段的累计 Server CPU 用量 239.65 秒。

## OceanBase 真实 HTTP 压测

每轮每版分别写入 128 条 Atomic Memory 和 128 条 Topic Memory，另有每类一条不计时的预热记录。每个检索/混合场景执行 240 次请求。真实 OceanBase CE 4.3.5.4 运行一轮，作为后端补充证据，不能视为统计上稳定的提速结论。

| 场景 | master req/s | Rust req/s | 吞吐比 | master p95 ms | Rust p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| atomic-memory_write | 13.2 | 12.0 | 0.91× | 110.2 | 154.6 |
| topic-memory_write | 7.7 | 9.4 | 1.23× | 188.6 | 153.5 |
| atomic-memory_search_c1 | 25.7 | 25.8 | 1.00× | 69.2 | 72.9 |
| atomic-memory_search_c8 | 53.4 | 59.4 | 1.11× | 291.0 | 316.2 |
| atomic-memory_search_c32 | 48.3 | 60.8 | 1.26× | 920.2 | 796.7 |
| topic-memory_search_c1 | 10.6 | 14.5 | 1.36× | 145.6 | 111.9 |
| topic-memory_search_c8 | 15.5 | 23.2 | 1.49× | 978.8 | 645.3 |
| topic-memory_search_c32 | 18.9 | 24.0 | 1.26× | 2371.7 | 2080.8 |
| atomic-memory_broad_chinese_c8 | 17.4 | 39.9 | 2.28× | 791.5 | 339.6 |
| topic-memory_broad_chinese_c8 | 0.9 | 3.5 | 4.04× | 13691.5 | 4198.6 |
| atomic_mixed_80read_20write_c8 | 32.8 | 32.3 | 0.99× | 839.1 | 850.6 |

共 4,832 次计时请求，错误 0 次。精确查询逐次核验 Artifact 身份；宽泛查询逐次核验数量、去重和身份集合。
master：Server 采样 RSS 峰值 389.4MiB；1 轮计时阶段的累计 Server CPU 用量 230.55 秒。
rust：Server 采样 RSS 峰值 367.7MiB；1 轮计时阶段的累计 Server CPU 用量 83.97 秒。

## 升级与验证

- 已完成 master 真实 HTTP 写入 → SQLite `v1_6_0` 升级至 `000` → verify → Server 重启 → HTTP 检索。10 个权威版本字节保持一致，8 个记录身份检索正确，重复 apply 为无操作。这是独立兼容性探针；性能对比使用全新数据库。
- 核心相关测试 141 通过、10 跳过；CI/发布契约测试 468 通过、1 跳过；Rust 测试 5 通过。fmt、locked clippy、全量 prek、迁移冻结历史、runner 路由和 469 个 action 引用检查通过。
- OceanBase 已实际执行新库迁移、启动、写入和检索；本次没有证明 OceanBase 旧数据升级、macOS/Windows wheel、Docker 或完整 GitHub CI 验收。

## 结果边界

分词器耗时与 HTTP 吞吐衡量不同边界。SQL、事务、投影发布、结果构造与网络传输仍占用端到端时间，并发提高也可能只增加排队。当前是小规模索引上的闭环负载，不能直接推导生产数据规模的极限容量、长时间稳定性或开放到达模型下的过载表现。请结合各轮原始样本查看波动，不能只引用最高加速比。
