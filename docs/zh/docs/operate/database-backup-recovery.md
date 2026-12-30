---
title: 数据库备份与恢复
description: 在升级前准备 SQLite、seekDB、OceanBase 或 OceanSeek 的恢复点，先在隔离目标完成恢复验收。
---

# 数据库备份与恢复

首次启动新版 Server 前，按实际存储选择流程。示例中的路径、端口、租户及账号需要替换。先确认工具兼容性、空间和权限。以下恢复均使用**全新的隔离目标**，演练时禁止覆盖原库。

## 准备恢复点

1. 停止所有 Server、Worker 和定时写入方，暂停自动拉起。确认最后写入时点和实际源文件或租户。采集过程中保持停写。
2. 记录包和引擎版本、扩展、结构修订、时区及允许的数据损失窗口。保留匹配的软件包、受保护配置、密钥引用和外部数据。源版本若有维护证据目录，在同一时点单独保存。禁止用旧目标身份为另一数据库授权。
3. 保存数量、Scope ID、Artifact 当前和历史版本、权限及典型查询作为对照。恢复副本应受保护并独立于源卷。[可移植归档](portable-archive.md) 只覆盖选定 Scope，缺少部署状态。

## SQLite

通过命令行使用 [SQLite 备份接口](https://www.sqlite.org/backup.html)。只复制运行中的主文件可能遗漏已提交的 [WAL](https://www.sqlite.org/wal.html) 数据。目标目录已存在时示例会退出。每个命令块独立执行，报错即停止。

停稳所有写入方，保持源文件原位。WAL 模式下，即使只检查完整性，SQLite 也可能需要创建或打开 `-shm` 和 `-wal` 辅助文件。请使用对目录有写权限的账号。示例以 `mode=rw` 打开已有文件，避免误建空库，并为读取数据库的连接设置 `query_only`。请保留源库原有的 WAL 文件。文件名包含 `?`、`#` 或 `%` 时，先对 URI 中的路径进行转义。

```bash
(
  set -eu
  umask 077
  src=/srv/pc/powercontext.db
  test -f "$src"
  mkdir /backups/pc-sqlite-001
  cd /backups/pc-sqlite-001
  sqlite3 -bail -cmd 'PRAGMA query_only=ON' "file:$src?mode=rw" ".backup snapshot.db"
  check=$(sqlite3 -bail -cmd 'PRAGMA query_only=ON' 'file:snapshot.db?mode=rw' 'PRAGMA integrity_check')
  test "$check" = ok
  shasum -a 256 snapshot.db > SHA256
)
```

演练时校验摘要，恢复到没有旧日志文件的新目录。完整性检查应返回 `ok`，外键检查应**没有记录**。使用兼容的 SQLite 版本并加载所需扩展。

```bash
(
  set -eu
  umask 077
  cd /backups/pc-sqlite-001
  shasum -a 256 -c SHA256
  mkdir /rehearsal/pc-sqlite-001
  dest=/rehearsal/pc-sqlite-001/powercontext.db
  sqlite3 -bail "$dest" ".restore snapshot.db"
  check=$(sqlite3 -bail -cmd 'PRAGMA query_only=ON' "file:$dest?mode=rw" 'PRAGMA integrity_check; PRAGMA foreign_key_check;')
  printf '%s\n' "$check"
  test "$check" = ok
)
```

## 嵌入式 seekDB

等待嵌入式引擎完全退出。保留整个数据目录、引擎配置、属主及权限。先排查链接与外部挂载。示例假设数据目录完整独立且归档可信。多卷存储需同时为所有卷制作一致快照。

```bash
(
  set -eu
  umask 077
  test -d /srv/pc/seekdb
  mkdir /backups/pc-seekdb-001
  cd /backups/pc-seekdb-001
  tar -cpf engine.tar -C /srv/pc/seekdb .
  shasum -a 256 engine.tar > SHA256
)
```

核对已保存的摘要，用服务账号解包，使用匹配的引擎和绑定版本打开恢复目录。同一目录只允许一个进程打开。

```bash
(
  set -eu
  umask 077
  cd /backups/pc-seekdb-001
  shasum -a 256 -c SHA256
  mkdir /rehearsal/pc-seekdb-001
  tar -xpf engine.tar -C /rehearsal/pc-seekdb-001
)
```

## 独立 seekDB Server

直连实例。核对 `SELECT VERSION(), @@server_uuid, DATABASE()` 和 `SHOW CREATE DATABASE powercontext`。以下 [seekDB 逻辑导出流程](https://docs.seekdb.ai/seekdb/zh-CN/upgrading-via-mysqldump/) 跳过触发器，在源库及恢复后的目标库上，都要先确认账号具备相应库的 `TRIGGER` 权限，再执行 `SHOW TRIGGERS FROM powercontext`。权限不足时，空结果不能证明库中没有触发器。单独保存授权、事件、触发器和未导出的对象。如果无法还原完整结构和数据，请由管理员使用引擎支持的整实例备份与恢复方式。

```bash
(
  set -eu
  umask 077
  mkdir /backups/pc-standalone-001
  cd /backups/pc-standalone-001
  mysqldump -h127.0.0.1 -P2881 -u backup_user -p --skip-triggers \
    --databases powercontext --skip-extended-insert > pc.sql
  test -s pc.sql
  shasum -a 256 pc.sql > SHA256
)
```

校验摘要后，连接**空的隔离**测试实例。导出文件会创建同名数据库，也可能删除对象。导入前在同一交互会话中核对目标。

```bash
cd /backups/pc-standalone-001 && shasum -a 256 -c SHA256 && mysql -h127.0.0.1 -P3881 -u restore_user -p -A
```

```sql
SELECT VERSION(), @@server_uuid;
SHOW DATABASES;
```

确认是预期的隔离实例且同名库不存在后，再执行下面的导入。检查全部导入输出并补齐先前排除的依赖。失败时保留现场排查，再换新的目标演练。

```sql
source pc.sql;
SHOW FULL TABLES FROM powercontext;
SHOW TRIGGERS FROM powercontext;
```

## OceanBase 与 OceanSeek

物理恢复以**租户**为单位，可能涉及其他数据库。由 DBA 使用系统租户或授权控制台操作。确认直连或 ODP 后面的租户、兼容模式、构建版本和业务库。禁止为了恢复单一应用回退共享生产租户。

1. 核对备份目的地、连续日志归档、凭据、加密密钥和恢复容量。最后一笔业务提交后、升级写入前，由 DBA 记录恢复 SCN。已有可恢复备份链及连续归档覆盖该点时可以复用。否则保持停写，完成新备份后选择该备份可覆盖的恢复点。
2. 选择下方匹配产品的流程。记录租户 ID、任务 ID、备份集、数据与归档位置和可恢复 SCN 范围。确认任务成功、文件可用、归档检查点已覆盖所选 SCN。提交任务本身不能证明完成。
3. 准备隔离资源池和新租户名。选择备份与归档链，显式指定目标 SCN，避免回放升级本身。核对恢复历史终态和实际恢复 SCN，暂不开通业务流量。

### OceanBase Database 4.3.5 (MySQL)

按[租户备份](https://docs.oceanbase.com/oceanbase-database/V4.3.5-sql-tenant-backup)建立备份并检查[归档进度](https://docs.oceanbase.com/oceanbase-database/V4.3.5-check-archiving-progress)。在恢复控制台中选择物理恢复到新租户，填写数据与归档路径、目标资源池和截止 SCN，核对[物理恢复进度](https://docs.oceanbase.com/oceanbase-database/V4.3.5-check-physical-restore-progress)。如果恢复后为备租户，由 DBA 确认隔离并按该版本流程转为可写角色，再测试写入。

### OceanSeek 4.6.3 (MySQL)

按实际构建确认[备份前提](https://docs.oceanbase.com/oceanseek/V4.6.3-preparation-before-backup)。需要[新全备](https://docs.oceanbase.com/oceanseek/V4.6.3-initiate-full-data-backup)时，由 DBA 替换租户名后执行一次 `ALTER SYSTEM BACKUP TENANT = pc_prod;`。核对[备份历史](https://docs.oceanbase.com/oceanseek/V4.6.3-view-data-backup-history)，按 OceanSeek 的[物理恢复流程](https://docs.oceanbase.com/oceanseek/V4.6.3-perform-physical-restore)操作，在[转主](https://docs.oceanbase.com/oceanseek/V4.6.3-sql-tenant-activate)前核对租户角色。向量索引及 PC 适配器需单独验证，租户恢复成功不能证明 PC 支持该升级路径。

## 验收与切换

使用与恢复点匹配的旧版 PC 和仅指向隔离目标的受保护配置，打开前复核身份。原版本支持时，按其参数要求运行只读的 `server db-migrate status` 和 `verify`。确认修订、约束、权限、Scope 数量、历史版本及检索结果。在演练副本上新增记录，重启复核。外部任务和集成继续隔离。

正式切换前核对恢复点之后的写入，确认可接受的数据损失窗口。使用没有演练写入的干净恢复目标，再次验收，切换连接并启动一台匹配版本的 Server。就绪和能力检查通过后再恢复流量和 Worker。验收完成前保留隔离的原库。任何检查失败均保持停写并保留诊断信息。
