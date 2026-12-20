---
title: 导出和恢复可移植归档
description: 创建、验证并恢复经过校验的 PowerContext 逻辑归档。
---

# 导出和恢复可移植归档

可移植归档（`.pcb`）是用于迁移或恢复完整 PowerContext Scope 的逻辑归档格式。它保存领域 identity 与不可变历史，而不是物理拷贝 SQLite 文件，适用于受控本地备份、离线传输以及跨后端迁移。

- **离线执行**：`archive` 不调用远程 Server API。不传 `--env-file` 时打开默认 SQLite 数据库；传入后读取对应 SQLite、SeekDB 或 OceanBase 配置。
- **一致性与停写**：恢复前先停止所有写入进程；导出在单个数据库事务内获取一致性逻辑快照（MySQL 后端为导出事务显式使用 `REPEATABLE READ`，后续事务沿用部署默认隔离级别）。

## 适用场景与格式选择

需要完整数据库镜像、部署本地状态或时间点恢复（PITR）时，请使用部署原生备份；`.pcb` 专为在受支持的后端之间迁移选定的完整 Scope 而设计，完整保留原始 identity、revision、evidence 与重试语义，同时剥离访问绑定、宿主本地默认选择、调度状态和派生索引。

- SQLite 物理文件不能直接用于 OceanBase，原生 SQL dump 也不会执行应用层的范围筛选与搜索投影重建；schema migration 负责升级表结构，不替代 Scope 级逻辑迁移。
- Checksum 用于验证归档数据完整性（不包含生产者签名认证），恢复前仍会执行完整的领域解码与依赖校验。

## 前提条件

安装与源数据创建时同一 PowerContext revision 的 CLI，并设置与源部署一致的 `POWERCONTEXT_HOME`（未设置时默认读取操作系统用户数据目录中的 `powercontext.db`）：

```bash
uv tool install "powercontext[cli] @ git+https://github.com/oceanbase/powercontext.git@master"
export POWERCONTEXT_HOME="$HOME/.local/share/powercontext"
```

归档会排除凭据与已配置的 provider secret，但包含恢复所需的全部领域正文与元数据，请按项目数据安全等级妥善保管归档文件。

## 创建并检查归档

导出时需显式指定一个或多个完整 Scope（不支持前缀匹配或仅导出单类 record）：

```bash
powercontext archive export \
  --scope-id project:payments \
  --output ./backups/payments.pcb

powercontext archive inspect ./backups/payments.pcb
```

- **输出与安全限制**：外层存储已启用压缩时可加 `--no-compress`。离线导出以当前操作系统文件权限与数据库读权限为准，不导出 Server bearer token；无正文的 JSON 进度输出至 `stderr`，最终 receipt（含 `bundle_id`、record 数与总 checksum）以 JSON 输出至 `stdout`，建议外部备份系统同步记录该 checksum。
- **预检与文件保护**：发布文件前会检查格式、资源限制及依赖完整性，失败时保留输出路径上的原有文件。导出禁止将源 SQLite 数据库或其 `-wal`、`-shm`、`-journal` 侧文件作为输出目标（同目录下不区分大小写拦截）。
- **离线检查**：`inspect` 不打开任何数据库，仅校验 ZIP 结构、单条 record digest、总 digest、record 数与 Scope 列表。

## 恢复前校验与正式恢复

写入前务必先针对目标环境执行只读预检（检查另一个部署时配合 `--env-file ./target.env`）：

```bash
powercontext archive restore ./backups/payments.pcb --dry-run
```

### 预检覆盖的校验项

- **退出码与错误输出**：归档无效或无法读取 SQLite 目标文件名时返回退出码 `2`，不兼容或发生数据冲突时返回退出码 `3`；错误信息不打印 record 正文。成功报告包含 `already_present`、`conflicts`、所需的 Source type/Artifact family 列表及目标是否支持投影重建。
- **领域解码与引用链校验**：Candidate version 与 decision head 走完整解码器校验 family 一致性、evidence、原因、状态、proposal 协议及 Dream audit envelope；发布关系沿精确 Artifact Revision 地址核验完整来源链，拒绝链中的环、digest 不一致以及归档未声明的目标冲突关系（存在冲突时不覆盖目标，损坏的历史需通过有效备份恢复至干净目标）。
- **标签上限校验**：每个标签目标最多 32 个标签，归档内超限或与目标合并后超限均会在写入前拒绝。
- **Source 与远程定义校验**：原生 Source 需目标环境已安装对应 Python adapter（校验 payload 结构、索引 identity 及支持的 legacy payload）；远程 worker 预先生成的 `SourceObservation` 自带捕获内容与投影，仅依赖归档随附的 Source Definition manifest 进行身份、指纹与 schema 校验，不额外请求远程 schema 或加载 worker adapter。
- **SQLite 路径校验**：对已有 SQLite 库采用只读校验，支持带 `uri=true` 的 `file:` URI（含 Windows 绝对 `file:///C:/...` 及百分号编码文件名）；目标不存在时 `dry-run` 不创建文件或父目录，非法的 URI authority、目录目标或非目录父路径均直接报错。

### 执行写恢复

对于受管 Server 部署，写恢复前须先按 `powercontext server db-migrate` 完成目标库初始化或迁移（逻辑恢复不初始化受管 schema，也不迁移访问绑定，使用恢复后的 Scope 前须配置目标端访问权限）。

确认预检无冲突后，传入 `--yes` 执行写恢复：

```bash
powercontext archive restore ./backups/payments.pcb --yes
```

输出 JSON 包含 `inserted`、`already_present` 与 `projections_ready`。当 `projections_ready` 为 `true` 时，表示 Memory、Topic Memory 与 Experience 的搜索投影（含已配置的向量投影）已重建完成并可提供检索。

## 归档保留的内容边界

格式版本 `1` 支持以下可移植记录与排除项：

| 归档保留 | 不随归档迁移（非可移植状态） |
| --- | --- |
| Scope identity、层级、context/external reference 与创建 identity | Scope access binding 与宿主本地默认选择 |
| 用于校验目标的受管 Scope 归属 | 组织成员资格、团队归属、项目参与关系和邀请 |
| Source journal head、Source record 与引用的远程 Source Definition manifest | 搜索投影（projection）与索引 |
| 已接受的 Memory evidence：逐 Source 的 declaration binding、引用 Definition manifest 及精确 revision 的 evidence snapshot | 目标环境当前 registry 声明（不覆盖已保存快照） |
| Artifact Revision 及其时间戳、actor、回滚元数据；稳定句柄、lineage、跨 Scope 发布来源与 head | Source cursor 与 scheduler 状态 |
| Atomic Memory 合并关系与带合并输入标记的 lineage | External Skill 注册与宿主本地安装状态 |
| Candidate version、decision head 及 evidence reference | Audit event、usage fact、evaluation receipt 与 restore receipt |
| 托管 Skill 包的文件内容与 manifest；Artifact 标签 | 下载地址与主机本地 Skill 路径 |
| Profile policy、Prompt revision 与 Topic Memory 发布元数据 | 目标环境的 embedding 配置 |
| 作为 Source 保存的 Work contract、task outcome、Handoff boundary 与 receipt | Credential、bearer token、provider secret 与宿主本地 Skill 安装状态 |

- **隐私与路径规范**：Source record 作为证据原样保留 capture metadata（如 Agent 写入的绝对工作目录 `cwd`），分享归档前请知悉其中包含的路径信息。导出与恢复均会拒绝任何 record 中形似凭据的字段，以及 Source 之外 record 中的主机绝对路径。
- **Manifest 与版本化校验**：归档包含版本化 manifest（`format_version`、producer version、scope、计数、排除项与总 checksum）及 NDJSON record，逐条 digest 用于内容冲突比对，总 digest 用于校验流完整性。CSV 仅可用于有限分析，不可用于恢复。
- **Recurrence 与合并 Lineage**：归档保留已冻结的 recurrence 匹配决策与事件（含幂等键、Source 位置与精确 revision），后续 Experience 版本演进不改变历史决策。已合并输入及合并输入 lineage 参与冲突校验并保持冻结，恢复后仍支持撤销合并。
- **Atomic Memory 历史**：归档保留迁移后的 Atomic Memory identity、不可变 revision 与 lineage；已退出公共读路径的旧 entry 表及离线 collection archive 不属于可移植状态，如需保留请使用部署原生备份。

## 幂等性、冲突处理与中断恢复

受组织管理的 Scope 使用 `scope_organization_owner` 记录保存 `scope_id`、`org_id`、`owner_kind` 和
`owner_id`。个人 Scope 使用原始 `member_id` 作为归属对象 ID。dry-run 和实际恢复都要求目标数据库已保存同一
组织下的相同 Scope 归属。归属缺失或不一致会在恢复写入前被拒绝。成员资格和 Access 权限以目标库为准。
恢复整个组织目录时，请使用原生数据库备份，并一并备份和恢复该部署的游标签名密钥（显式配置时为
`POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET`，未显式配置 SQLite 密钥时为数据库同级目录下的
`.<数据库文件名>.cursor-key` 文件），否则恢复后的 Server 启动时会因邀请密钥校验不一致而拒绝启动。

- **幂等与严格冲突保护**：重复恢复同一归档时，完全一致的记录计入 `already_present`；若同一不可变 identity 对应不同 payload，恢复立即回滚事务并以退出码 `3` 退出，绝不静默覆盖。解决冲突或换用干净目标后重试即可。
- **维护模式限制**：`restore` 以维护模式打开 Runtime，不预先创建默认 Scope（使含规范默认 Scope 的归档可在干净库中还原原始 identity 与创建幂等键，后续启动自动复用），且不启动后台 Artifact 处理 supervisor。
- **中断恢复与 Durable Receipt**：若写入事务前中断，权威数据不会部分落盘；目标库会按 `bundle_id` 持久化保存恢复回执（`authoritative_restored` 表示权威数据已提交但投影未就绪，`ready` 表示投影重建完成）。若投影重建中断，使用相同目标 embedding 配置重新运行同一归档的 `restore --yes` 即可跳过已写入记录并补完重建，直到 `projections_ready=true`。存在未完成回执时，正常 Server/Runtime 启动、`worker` 启动与 `export`（返回退出码 `3`）均会被拒绝。
- **磁盘空间与 MySQL 时间戳升级**：写事务开始前会在临时磁盘索引中暂存记录，请为归档副本与解压内容预留充足临时空间。部分早期 MySQL 模式库可能在启动时需将时间戳列由 `DATETIME` 升级为 `DATETIME(6)`，请提前备份并确保账号具备 DDL 权限。

## 跨后端迁移示例（SQLite 至 OceanBase）

分别准备源库与目标库的环境文件（配置 `POWERCONTEXT_SERVER_DATABASE_KIND` 与 `POWERCONTEXT_SERVER_DATABASE_URL`，凭据不会写入归档）：

```bash
powercontext archive export --env-file ./sqlite.env \
  --scope-id project:payments --output ./payments.pcb
powercontext archive restore ./payments.pcb --env-file ./oceanbase.env --dry-run
powercontext archive restore ./payments.pcb --env-file ./oceanbase.env --yes
```

执行 `--yes` 写入前，确认 `--dry-run` 输出中无不支持的 family 且冲突数为零。

## 格式限制与兼容窗口

- **插件 Artifact**：恢复包含插件 Artifact 的归档时，目标环境需配置 `POWERCONTEXT_SERVER_PLUGINS_DIR`（`--dry-run` 同样需要）；命令在子进程校验声明及归档携带的不可变 Source 定义，不启动插件 host、不触发 `setup` 也不调度生成，插件独立外部存储不包含在归档内。导出直接读取 Core 记录，无需加载插件。
- **大小与编码约束**：Bundle ID 须为标准小写带连字符 UUID；归档总文件上限 **512 MiB**、manifest 上限 **256 KiB**、解压后 record 流上限 **2 GiB**（最多 **2,000,000** 条 record，单行 NDJSON 不超过 **8 MiB**）。二进制字段采用 canonical Base64，时间戳采用无时区规范 ISO 文本（不接受替代编码、带时区偏移或越界值）。
- **Schema 演进规则**：Reader 拒绝未知的 archive/record schema version（`writer` 仅产出格式 `1`，不支持降级至 `0`）。`artifact_revision` 当前使用 schema version `3`（较 `2` 新增 `metadata` 字段，兼容读取旧版 `2` 记录并将 `metadata` 设为 `null`）；`artifact_head`、`artifact_lineage_artifact` 与 `candidate_head` 要求 schema version `2`，拒绝不完整的 `1` 表示。若源库历史 revision 元数据为空，导出保留 `null` 不自动补造。跨大版本升级前，请保留旧版二进制直至完成恢复演练。

## 部署原生备份建议

需要 crash-consistent 的全库物理备份时，请使用部署原生方案：

- **SQLite**：复制前停止所有 PowerContext 写入进程，或使用 online backup API：
  `sqlite3 powercontext.db ".backup './backups/powercontext.db'"`，随后运行 `sqlite3 ./backups/powercontext.db "PRAGMA integrity_check"` 并测试重新打开。若部署启用了组织目录且未显式设置 `POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET`，请将数据库同级目录的 `.<数据库文件名>.cursor-key` 一并备份并按原权限（`0600`）恢复；否则在恢复启动前保持相同的 `POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET`。
- **OceanBase**：按部署版本启用租户级数据备份与日志归档，独立保管备份目录与加密密钥，并在隔离租户中定期演练时间点恢复（PITR）。恢复包含组织目录的部署时，请妥善保留并在恢复环境中配置相同的 `POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET`。

## 性能与内存工作集边界

- **批量校验预算**：目标兼容性检查按记录类型分组批量查询，每条 SQL 最多检查 **100** 条记录（最多 **900** 个绑定参数，编码键与预期摘要上限 **1 MiB**），缓存仅保存键与摘要而不常驻记录正文，结果游标逐条读取（峰值内存仅包含单条解码记录、单条目标记录、编码缓冲与驱动开销）。对含 1 个 Scope、1 个日志头与 `N` 条小 Source 的典型归档，目标表已就绪时兼容性查询预算为 `ceil(N / 100) + 2`（100 / 1,000 / 5,000 条 Source 分别最多 3 / 12 / 52 次查询；目标表不存在时不触发兼容性查询）。
- **键比对与进度报告**：批量查询严格沿用目标数据库键排序与 SQL `NULL` 语义检查逻辑及物理唯一键，`dry-run` 结果不缓存给后续 `restore` 复用，写入阶段仍会复核并整事务回滚冲突。每完成一批即汇报一次进度；`export` 流式写入临时 NDJSON，`restore` 按依赖层流式回放，归档聚合 payload 不会常驻进程内存。归档支持 Artifact Candidate，会在导出或恢复前明确拒绝 tag-change Candidate。
- **本地测量基准**：如需评估本地校验耗时与 SQL 查询次数，可在临时 SQLite 库运行 `uv run python scripts/benchmark_archive_validation.py --sources 100 1000 5000 --runs 3`（计时不含数据准备与导出；若统计恢复耗时，则包含重新校验、暂存、权威数据写入与回执，不含投影重建）。由于归档解析、依赖索引、解码与摘要计算仍需逐条完成，远程 OceanBase 等真实拓扑的耗时建议直接在目标环境实测。
