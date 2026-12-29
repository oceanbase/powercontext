---
title: Upgrading PowerContext
description: Stop writers, update the package, restart the Server and safely resume interrupted upgrades.
---

# Upgrading PowerContext

> **Version scope.** This page previews [RFC 3558](https://github.com/oceanbase/powercontext/pull/3558). Use it only when the target release explicitly supports startup migration for your backend and source version. For older releases see the [Migration guide for earlier releases](database-migrations.md). Follow any dedicated migration instructions for your release.

## Before You Upgrade

PowerContext does not create or restore backups automatically during upgrades. Before starting the new version, create a recovery point if you need rollback following [Database Backup and Recovery](./database-backup-recovery.md).

Confirm the process environment and Server file point to the same database. Resolve conflicting `POWERCONTEXT_SERVER_DATABASE_*` settings or `POWERCONTEXT_HOME` overrides before starting or diagnosing the Server. For a personal service using persistent SQLite, set `POWERCONTEXT_SERVER_DATABASE_URL` to the **absolute path of the original file** in URL form. If you change the file, review the target and register it with `powercontext service install --env-file <path>` while stopped.

For OceanBase, OceanSeek and standalone seekDB over the MySQL protocol, the account must be able to query `information_schema.USER_PRIVILEGES` and `information_schema.SCHEMA_PRIVILEGES`. PowerContext must see a direct `TRIGGER` grant to that account on the exact target database or globally. Role, wildcard and table-level grants alone cannot establish visibility. Prefer a database-level grant. Administrator access is unnecessary. If the check fails with `database_access_denied`, verify those privileges. An empty `SHOW TRIGGERS` result alone cannot establish that no triggers exist.

For a shared database, check these permissions before the maintenance window.

- Verify the database identity. On OceanBase user tenants allow `effective_tenant_id()` and read access to `oceanbase.GV$OB_PARAMETERS` and `oceanbase.DBA_OB_TENANTS`. Allow inspection of tables, definitions, triggers and indexes.
- Allow two transactional sessions on the same target. Initialization and migration require `CREATE TABLE` if `pc_maintenance_state` is missing, plus `SELECT`, `SELECT ... FOR UPDATE` and `INSERT` on that table. Pre-creating the lock table does not replace the data and schema privileges needed by pending revisions.

## Standard Upgrade

For a personal service installed with uv, run one step at a time and stop on error. Keep the interpreter, configuration, data location and original install options.

```bash
powercontext service stop
# Confirm the stop. Take any required manual backup now.
uv tool upgrade powercontext
powercontext service start
```

Startup runs required database migrations automatically. For foreground or container deployments, stop the running process or container, update the package or image, and start with `powercontext server run`.

If the service still points to an old interpreter, check the environment and target database, then [update the registration](deploy-server.md#run-a-persistent-personal-server) before starting. Keep the original embedding configuration throughout the upgrade. To enable vectors for the first time on an existing database, follow [Online vector backfill](vector-backfill.md) separately. This procedure does not switch existing models.

For Ops-managed installations, check [target version compatibility](managed-local-server.md#database-compatibility-boundary) before updating.

## Multi-Instance Deployments

1. Pause workers, scheduled writers and automatic restarts. Stop all writes and shut down every instance sharing the database.
2. Upgrade and start only Instance A. Point `powercontext --json ready` at A and wait for readiness.
3. If embeddings are enabled, use `powercontext --json capabilities` against A. Require `vector_backfill` to report `status=ready` for **both** `atomic-memory` and `topic-memory`. Treat missing results as unknown and keep B stopped. See the [response example](vector-backfill.md).
4. Upgrade the package on Instance B and the remaining instances, then start them.

The migration lock cannot block business writes. Rolling upgrades are unsupported. Use the same release and storage configuration on B.

## Diagnostics

The generic `powercontext server db-migrate plan` and `powercontext server db-migrate apply` commands are removed from the standard upgrade path. Use `powercontext server db-migrate status` and `powercontext server db-migrate verify` to inspect state and diagnose issues.

Replace plan, backup acknowledgement and apply jobs with a normal Server start. Arrange any required backups separately. Do not forward old flags. Use the same Server configuration for diagnostics. For example, for a foreground deployment run these in another terminal.

```bash
powercontext server db-migrate status --env-file /srv/pc/server.env
powercontext server db-migrate verify --env-file /srv/pc/server.env
```

A successful `status` means the query completed. Unobservable execution is unknown. An incomplete database `verify` returns nonzero. Use `powercontext --json ready` against the intended instance for traffic admission and `powercontext --json capabilities` for individual search features.

## Timeouts and retries

For a personal service, `powercontext service status --json` returns a nonzero exit code while stopped. When a trusted progress record exists, `startup.updated` and `startup.committed_revision` show the last confirmed time and revision. An interrupted step has `phase=unknown` and `applying=null`. A reported failure retains `phase=failed` and `error_code`. Missing progress does not prove success or failure.

| Observation | Action |
| --- | --- |
| CLI timeout or lost contact | In a second terminal, inspect `powercontext service status` or the original supervisor and logs. Wait if still running. Pressing Ctrl+C in the original `service start` terminal can trigger service shutdown. Do not start a competing process. |
| Process exited or lock lost | Keep writers stopped. Confirm the old writer has exited or is isolated and check for outstanding DDL. A released lock alone cannot establish that the work stopped. Retry startup on one host, either A or an upgraded B. The Server checks completed work. |
| In-flight DDL, name conflict or unknown result | Wait for active jobs. Ask the DBA to check definitions, data and usability if uncertain. Do not clear locks, edit the revision, replay DDL or drop conflicting objects. |
| Earlier maintenance left a `preparing` record | Keep writes stopped and preserve the record. Use the original tool to finish only after confirming that the new version made no writes and the original tool supports the current database. Otherwise consult the DBA before proceeding. |
| Database accepted but service unready | Correct ports, configuration or component failures and start again. Do not reconfigure shared storage to match one node. |
| Rollback needed | Stop the new version and all writers. Reinstalling an older package cannot undo committed changes. Restore and validate the matching old release and data in isolation first. |
