---
title: Database backup and recovery
description: Prepare a recovery point before upgrading and restore it to an isolated target for SQLite, seekDB, OceanBase or OceanSeek.
---

# Database backup and recovery

Use this guide before the first new Server starts. Select the method for your actual storage. Examples use placeholder paths, ports, tenant names and accounts. Check tool compatibility, space and access first. Each restore below targets a **new, isolated destination**. Never overwrite the original database during a rehearsal.

## Prepare a recovery point

1. Stop all Servers, workers and scheduled writers. Disable automatic restarts. Confirm the last write and the exact source file or tenant. Keep the source quiescent through capture.
2. Record package and engine versions, extensions, schema revision, clock and acceptable loss window. Keep the matching package, protected configuration, key references and external data. If the source release uses a maintenance evidence directory, copy it separately at the same point. Never transplant an old target identity to authorize a different database.
3. Capture reference counts, Scope IDs, current and historical Artifact versions, permissions and representative queries. Keep recovery copies protected and independent of the source volume. A [portable archive](portable-archive.md) covers selected Scopes and omits deployment state.

## SQLite

Use the [SQLite backup API](https://www.sqlite.org/backup.html) through the CLI. Copying only a live main file can miss committed [WAL](https://www.sqlite.org/wal.html) data. The example fails if the destination directory exists. Run each shell block separately and stop on any error.

Stop all writers and keep the source file in place. With WAL, SQLite may need to create or open the `-shm` and `-wal` sidecars even for an integrity check. Use an account that can write to the directories. The example opens existing files with `mode=rw` to prevent accidental creation and sets `query_only` on the connection reading each database. Keep the original WAL files with the source. Use URI-escaped paths if the filename contains `?`, `#` or `%`.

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

To rehearse, verify the checksum and restore into a fresh directory without stale sidecars. Require an integrity result of `ok` and **no rows** from the foreign-key check. Use a compatible SQLite build with any required extensions loaded.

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

## Embedded seekDB

Wait for the embedded engine to exit completely. Preserve the entire data directory, engine configuration, ownership and permissions. Check for links or external volumes first. The example assumes a self-contained directory and a trusted archive. For split storage use a coordinated snapshot of every volume instead.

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

Check the archive against the saved digest, extract it as the service owner and reopen the restored directory with the matching engine and bindings. Only one process may open that directory.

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

## Standalone seekDB

Connect directly. Compare `SELECT VERSION(), @@server_uuid, DATABASE()` and `SHOW CREATE DATABASE powercontext` with the source inventory. The [seekDB logical export procedure](https://docs.seekdb.ai/seekdb/zh-CN/upgrading-via-mysqldump/) below skips triggers. Confirm that the account can see triggers on the target database before running `SHOW TRIGGERS FROM powercontext` on the source and after restore. Without `TRIGGER` access, an empty result is inconclusive. Preserve grants, events, triggers and any excluded objects independently. If you cannot reproduce the full layout and data, use an engine-supported complete instance backup and restore with your administrator.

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

Verify the checksum, then open a separate **empty** test instance. The dump creates a database with the source name and may drop objects. Inspect the destination in this same interactive session before importing.

```bash
cd /backups/pc-standalone-001 && shasum -a 256 -c SHA256 && mysql -h127.0.0.1 -P3881 -u restore_user -p -A
```

```sql
SELECT VERSION(), @@server_uuid;
SHOW DATABASES;
```

Only continue if the destination is the intended isolated instance and the database is absent. Review the entire import log and restore excluded dependencies. On error, discard the failed rehearsal target after investigation and use a fresh instance.

```sql
source pc.sql;
SHOW FULL TABLES FROM powercontext;
SHOW TRIGGERS FROM powercontext;
```

## OceanBase and OceanSeek

A physical restore operates on a **tenant**, potentially including unrelated databases. Have the DBA use the system tenant or authorized console. Identify the tenant, compatibility mode, build and database behind the direct address or ODP route. Never rewind a shared production tenant just to recover one application.

1. Verify the backup destination, continuous log archive, credentials, encryption keys and restore capacity. After the final application commit and before any upgrade writes, have the DBA record the recovery SCN. An existing restorable backup chain plus uninterrupted archived logs covering that point can be reused. Otherwise keep writes stopped while taking a new backup and choosing a covered point.
2. Use the matching product procedure below. Record tenant ID, job ID, backup set, data and archive locations, and the covered SCN range. Check the final job result, backup file availability and archive checkpoint. A submitted job alone is insufficient.
3. Prepare an isolated resource pool and a new tenant name. Restore the selected backup and archive chain to the recorded SCN. Specify a cutoff to avoid replaying the upgrade itself. Compare the final restore history and actual recovery SCN with the request. Keep application traffic disabled.

### OceanBase Database 4.3.5 (MySQL)

Use [tenant backup](https://docs.oceanbase.com/oceanbase-database/V4.3.5-sql-tenant-backup) and check [archiving progress](https://docs.oceanbase.com/oceanbase-database/V4.3.5-check-archiving-progress). In the restore console choose physical recovery to a new tenant, supply the data and archive paths, destination pool and cutoff SCN, then check [physical restore progress](https://docs.oceanbase.com/oceanbase-database/V4.3.5-check-physical-restore-progress). If the recovered tenant is a standby, the DBA must confirm isolation and perform the supported role transition before write tests.

### OceanSeek 4.6.3 (MySQL)

Verify [backup prerequisites](https://docs.oceanbase.com/oceanseek/V4.6.3-preparation-before-backup) for the exact build. For a new [full backup](https://docs.oceanbase.com/oceanseek/V4.6.3-initiate-full-data-backup), the DBA can issue `ALTER SYSTEM BACKUP TENANT = pc_prod;` once after replacing the tenant name. Check [backup history](https://docs.oceanbase.com/oceanseek/V4.6.3-view-data-backup-history). Use the OceanSeek [physical restore procedure](https://docs.oceanbase.com/oceanseek/V4.6.3-perform-physical-restore) and check the tenant role before [activation](https://docs.oceanbase.com/oceanseek/V4.6.3-sql-tenant-activate). Validate vector indexes and the matching PC adapter independently. A successful tenant restore does not establish PC upgrade support.

## Validate and switch over

Use the original matching PC release and a protected configuration pointing only at the restored destination. Confirm the identity before opening it. Where supported, run that release's read-only `server db-migrate status` and `verify` with its required options. Confirm the revision, constraints, permissions, Scope counts, historical versions and search results. Test a new write on the isolated copy and verify it after restart. Keep external jobs and integrations isolated.

Before a real switch, reconcile writes after the recovery point and confirm the accepted loss window. Restore to a clean destination without rehearsal writes, revalidate, switch the connection and start one matching Server. Resume traffic and workers only after readiness and capability checks pass. Keep the original source isolated until sign-off. If any check fails, leave traffic stopped and retain diagnostics.
