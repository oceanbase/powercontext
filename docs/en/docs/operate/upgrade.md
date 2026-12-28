---
title: Upgrading PowerContext
description: Stop writers, update the package, restart the Server and safely resume interrupted upgrades.
---

# Upgrading PowerContext

> **Version scope.** This page previews [RFC 3558](https://github.com/oceanbase/powercontext/pull/3558). Use it only when the target release explicitly supports startup migration for your backend and source version. For older releases see the [Migration guide for earlier releases](database-migrations.md). Follow any dedicated migration instructions for your release.

## Before You Upgrade

PowerContext does not create or restore backups automatically during upgrades. Before starting the new version, create a recovery point if you need rollback following [Database Backup and Recovery](./database-backup-recovery.md).

## Standard Upgrade

For a personal service installed with uv, run one step at a time and stop on error. Keep the interpreter, configuration, data location and original install options.

```bash
powercontext service stop
# Confirm the stop. Take any required manual backup now.
uv tool upgrade powercontext
powercontext service start
```

Startup runs required database migrations automatically. For foreground or container deployments, stop the running process or container, update the package or image, and start with `powercontext server run`.

If the service still points to an old interpreter, check the environment and target database, then [update the registration](managed-local-server.md) before starting. Keep the original embedding configuration throughout the upgrade. First-time vector enablement on an existing database and model changes require separate preparation. Confirm the release supports the relevant [vector workflow](vector-backfill.md) before enabling it.

## Multi-Instance Deployments

When multiple instances share one database:

1. Pause workers, scheduled writers and automatic restarts. Stop all writes and shut down every instance sharing the database.
2. Upgrade and start Instance A, then wait for readiness and all capabilities required by multiple replicas.
3. Upgrade the package on Instance B (and remaining instances), then start them.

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

| Observation | Action |
| --- | --- |
| CLI timeout or lost contact | Inspect `powercontext service status` or the original supervisor and logs. Wait if still running. Do not start a competing process. |
| Process exited or lock lost | Keep writers stopped. After the old writer exits or is isolated, retry the same startup command on one host, either A or an upgraded B. The Server checks completed work. |
| In-flight DDL, name conflict or unknown result | Wait for active jobs. Ask the DBA to check definitions, data and usability if uncertain. Do not clear locks, edit the revision, replay DDL or drop conflicting objects. |
| Database accepted but service unready | Correct ports, configuration or component failures and start again. Do not reconfigure shared storage to match one node. |
| Rollback needed | Stop the new version and all writers. Reinstalling an older package cannot undo committed changes. Restore and validate the matching old release and data in isolation first. |
