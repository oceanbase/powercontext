---
title: Deploy on Kubernetes
description: Deploy API and background roles with Helm and external OceanBase.
---

# Deploy on Kubernetes

> **Check the target release first.** The plan, apply and backup options below apply only to releases that provide them. For a release with startup migrations, follow the [upgrade guide](upgrade.md). Review [backup and recovery](database-backup-recovery.md) before starting if you need rollback.

The [Helm chart](https://github.com/oceanbase/powercontext/tree/master/deploy/helm/powercontext) packages the current
`api` / `background` roles with an external OceanBase database. It includes Secret references,
API health probes, a ClusterIP Service, optional Ingress and configurable resources.

The chart requires an explicitly pinned application image and existing Secrets. Background
replicas elect one active supervisor through a database lease, and it scans for pending work.
`background.queue` selects the processing queue. With the default `memory`, only that supervisor
runs workers and the other replicas wait as candidates. With `database` or `redis`, every background
replica runs workers from the shared queue; see
[processing in several processes](configuration.md#processing-in-several-processes). `redis` reads
its URL from the Secret key `redis-url`. The background runner has
no HTTP health endpoint; Pod readiness alone does not establish processing health.
`background.maxWorkers` controls the Topic Memory quota through a legacy alias, not the
total process count. Quotas apply to each replica that runs workers. With `maxWorkers=2` and all
seven built-in families enabled, their quotas sum to 11 per such replica; the acceptance profile's
`test` model enables four families with quotas totaling eight.
Without a generation model, no families are enabled by default. Actual concurrency depends on
enabled capabilities and scheduling. Size resources accordingly.

Use `commonLabels`, `podAnnotations`, `podSecurityContext` and `securityContext` for cluster
policy overrides. In clusters that assign UID/GID values, set `runAsUser`, `runAsGroup` and
`fsGroup` to `null` under `podSecurityContext`; validate admission and volume permissions.
PDBs and topology-spread constraints are managed outside this chart. MCP is mounted as
stateless Streamable HTTP by the runtime; the chart does not configure that property.

Follow the chart's installation, coordinated upgrade and acceptance-test instructions. SQLite
and embedded seekdb remain single-process evaluation options outside this chart.

The chart has no migration hook. Select the procedure for the target image before installation.

- **[Startup migration](upgrade.md).** Provision the OceanBase database and [account privileges](../get-started/install-and-run.md#use-oceanbase). For an upgrade, stop all writers and automatic restarts. Take any required backup. Start one API Pod with zero background replicas and skip manual migration.
- **Earlier releases.** Even an empty OceanBase database needs the target image's full Server [database migration](database-migrations.md) and `server_ready=true` before installation. Use a persistent evidence directory, `--lock-coordination single-host` and the same maintenance host and hostname for retries. Stop writers, review the plan and arrange backup for existing databases. See [Atomic Memory migration](atomic-memory-migration.md) and [processing migration](artifact-processing-migration.md) for dedicated paths.

Follow the chart README to seed static bearer Access bindings on one API Pod. Wait for readiness before restoring the remaining replicas. With startup migration and embeddings enabled, also verify [both vector backfills](vector-backfill.md) are ready.
Historical cluster evidence uses an older image and schema;
validate initialization, replica startup and Pod replacement with the target application image separately.

For cluster acceptance, use the chart's `values-acceptance.yaml` together with your local image and
Secret references. It configures two API replicas, one initial background replica, and the local
`test` generation model. The acceptance script rejects fewer than two configured API replicas and
requires two Ready API Pods before creating test data and after replacing API Pods. Run it only in
an isolated test namespace with a disposable external OceanBase database; it creates data, deletes
Pods, and changes background replica counts. Pass `--confirm-disposable` explicitly. The script
also creates two child Scopes, obtains a cursor with `limit=1` on one API Pod and resumes it
on each other API Pod to verify shared signing keys without skipped or repeated results.
A passing configuration test is not cluster acceptance.
