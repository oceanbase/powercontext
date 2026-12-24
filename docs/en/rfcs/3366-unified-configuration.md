---
title: "RFC 3366: Unified configuration management and updates in PowerContext"
description: "This proposal describes how PowerContext stores and manages shared settings, scopes parameters, and applies changes at runtime, on restart, and during upgrades."
---

- Proposal Name: `unified_configuration`
- Start Date: 2026-12-18
- RFC PR: [oceanbase/powercontext#3366](https://github.com/oceanbase/powercontext/pull/3366)

# Unified configuration management and updates in PowerContext

**Document status**　Design review\
**Design baseline**　PowerContext [`37b924f22`](https://github.com/oceanbase/powercontext/commit/37b924f22497dceedf228a14e244092ca87b79e5)\
**Scope**　Server, Runtime, Inference, ~~Gateway~~, Desktop

> Chapter 2 and the descriptions of current behavior for each module cover capabilities available at the baseline. This proposal introduces the parameter and version tables, the Core configuration API, initial setup and subsequent backfills at Server startup, and live updates. The proposed background check interval is 5 seconds. The time it takes changes to take effect needs verification in the deployment environment.
>
> Strikethrough marks the deferred proposal to manage Gateway settings through Core. Gateway keeps its own deployment configuration. Its existing capability discovery, access control, and request handling rules continue to apply.

**Contents**

| Design | Management and application | Deployment and operations | Recovery and rollout |
|---|---|---|---|
| [1. Design overview](#1-design-overview) | [5. Configuration scopes](#5-configuration-scopes) | [9. Consistency across processes and replicas](#9-consistency-across-processes-and-replicas) | [13. Failure handling and configuration recovery](#13-failure-handling-and-configuration-recovery) |
| [2. Background and current behavior](#2-background-and-current-behavior) | [6. Configuration storage](#6-configuration-storage) | [10. Sensitive settings](#10-sensitive-settings) | [14. Rollout plan](#14-rollout-plan) |
| [3. Architecture](#3-architecture) | [7. Unified configuration interface](#7-unified-configuration-interface) | [11. Configuration by module](#11-configuration-by-module) | [15. Design tradeoffs](#15-design-tradeoffs) |
| [4. Parameter model](#4-parameter-model) | [8. How configuration changes take effect](#8-how-configuration-changes-take-effect) | [12. Upgrades, restarts, and maintenance migrations](#12-upgrades-restarts-and-maintenance-migrations) | [16. Summary](#16-summary) |

---

## 1. Design overview

Administrators can use one interface to see where a value comes from, choose the scope of a change, and find out when the relevant processes will use it. For example, a single save can adjust the vector recall weight across a Server deployment, background concurrency for Memory, and the capacity of the model usage queue. New hybrid searches without an explicit fusion policy and newly dispatched tasks that use the weight read the new value. The scheduling process uses the new concurrency limit after a refresh. The queue capacity changes when the relevant processes restart.

The design makes the following choices.

| Area | Decision |
|---|---|
| Parameter definitions | Product code defines each parameter's name, type, default, scope, and how changes take effect |
| Storage | Each managed Server primary database stores one shared configuration in two new tables, a parameter table and a single-row version table |
| Management | Core provides one interface for the CLI, Dashboard, and Desktop |
| Naming | Flat, globally unique names |
| Classification | A separate `section` column identifies the owning module |
| Scope | Server settings apply across the deployment. Artifact Family settings are independent for each applicable Family. Each writable parameter belongs to exactly one of these categories |
| Update behavior | `dynamic`, `static`, `readonly` |
| Reads | The API reads the table per request. The scheduling process checks the version once for all Supervisors, which apply their rules independently. New Workers receive the applicable dynamic business settings at dispatch |
| Sensitive information | Processes read it as needed from existing protected sources. The unified interface never accepts, stores, or displays it |
| Compatibility | At each startup, Server checks the records for managed writable parameters. During initial setup, it uses explicit settings where provided and product defaults elsewhere. Once initialized, it ignores environment variables and file settings for managed parameters, keeps existing records, and fills gaps with the current release's defaults |

**Each parameter has one authoritative source.**

All managed writable parameters come from the parameter table. Deployment inputs and credentials retain their existing management interfaces. Domain settings keep the storage and permissions of the modules that own them. Existing request options apply only to that operation and never write back to the parameter table.

---

## 2. Background and current behavior

### 2.1 How configuration is managed today

The examples use names from the existing interfaces. Server and Gateway use environment variable names, Runtime and Inference use nested parameter names, and Dashboard lists the settings it displays.

| Module | Current configuration | Two examples | How changes take effect today |
|---|---|---|---|
| Server | Environment variables, environment files, startup arguments | `POWERCONTEXT_SERVER_LOGGING_LEVEL`, `POWERCONTEXT_SERVER_SOURCE_CONTENT_MAX_CHARS` | Most require a restart |
| Runtime | Runtime settings nested under Server | `recall_vector_weight`, `memory_max_workers` | Most are set at startup |
| Inference | Models, endpoints, credentials, and inference parameters | `generation_model`, `generation_timeout_seconds` | Most require a restart |
| Gateway | Independent environment variables | `PC_GATEWAY_DEFAULT_SCOPE`, `PC_GATEWAY_MAX_CONCURRENT` | Read at startup |
| Dashboard | Displays selected runtime settings | `profile_cron`, `generation_concurrency` | These two are read-only. Some domain settings can change online |
| Desktop | Local connection settings and managed local service | Connection name, Server address | Editable locally. See Section 11.5 for model settings |
| Local Ops | Protected environment file and service registration | `http_port`, `dashboard_enabled` | Switches configurations after validation and restarts as needed |
| Prompt | Artifact and its Revision | `profile.generate`, `memory.extract` | Conditional online replacement creates an immutable Revision |
| Profile Policy | Policy for a Scope | `generation_enabled`, `activation_mode` | Changes online through the domain API |

In the existing CLI, `config init` creates or edits files, `config show` displays file assignments, and `config validate` checks settings and required runtime conditions. Saving the file does not reload the service. Successful validation does not establish actual model or database availability.

Local Ops can change the managed service's port, toggle Dashboard, and configure startup at login. It also has dedicated workflows for checking and changing local model settings. There is currently no general remote API for managing deployment settings.

See [Configure the Server environment](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md), [Configuration options](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/configuration.md), [Local Server operations tools](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/local-server-ops.md), [Dashboard runtime information](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/dashboard/runtime.py), [Gateway startup configuration](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/gateway/crates/pc-gateway-app/src/main.rs), and [Desktop local model settings](https://github.com/oceanbase/powercontext/pull/3082).

### 2.2 Current problems

#### Configuration is spread across several interfaces

Users need to know the environment variables, files, and management interfaces for each module to complete a configuration change.

The values in a configuration file can also differ from the values in use.

#### Configuration changes are costly

Changing runtime parameters such as recall weights, log levels, and background task concurrency usually requires editing deployment settings and restarting the service.

This adds operational overhead and risks interruptions in production environments that run continuously.

#### Users lack a clear view of what has taken effect

Today, users must check each of the following separately.

- Which value a parameter currently uses.
- Where that value comes from.
- Whether a change has taken effect.
- Which changes are waiting for a restart.
- Whether each process has loaded the latest configuration.

#### Consistency across replicas depends on the deployment environment

Multi-replica deployments rely on external controls to keep settings consistent. Replicas can start successfully even when their configurations differ.

For example, if two API replicas use different recall weights, requests for the same Scope may return different rankings depending on which replica receives them.

#### The risks vary widely by setting

Some changes can safely apply to subsequent requests. Others require rebuilding resources or affect the identity and compatibility of existing data or the ownership of processing work.

There is no common parameter classification to express these differences.

---

## 3. Architecture

### 3.1 System design

```text
                         CLI / Dashboard / Desktop
                                     │
                                     ▼
Parameter definitions (code) ──► Core configuration management
Types, defaults, constraints     Query, validate, modify
                                     │
                                     ▼
                        Two tables in the existing database
                        ├─ pc_config_parameters  Values and explicit assignment flags
                        └─ pc_config_head        Configuration version for the primary database
                                     │
          ┌──────────────────────────┼──────────────────────────────┐
          ▼                          ▼                              ▼
API reads dynamic values    Scheduler checks the version    Processes read static values
per request                 and refreshes settings          at startup
                                     ▼
                       Read task settings at dispatch and pass them to the Worker
```

~~Gateway fetches the parameters Core allows it to receive at startup.~~

Core manages configuration. Each module decides when it can safely adopt a new value. Server and background processes access the existing database directly. Desktop and Dashboard read and write shared settings through Core. Gateway retains its independent configuration as described in Section 11.4.

Processes continue to read startup parameters and required credentials from the original deployment environment. Credentials stay outside the management path shown above. Existing domain APIs continue to handle domain settings. The design requires no separate configuration service or other external service.

### 3.2 Storage responsibilities

Settings fall into four categories based on who manages them.

| Category | Authoritative storage | Examples | Where to make changes |
|---|---|---|---|
| Startup and deployment settings | Environment variables, `.env` | Database connection, listen address, process role | Deployment environment, local Ops |
| Centrally managed parameters | Parameter table | Recall weights, background concurrency, queue capacity | Core configuration API |
| Sensitive settings | Protected `.env`, environment variables, Secrets | API keys, tokens, signing keys | Deployment environment, protected local management interface |
| Domain settings | Existing domain tables | Prompts, Profile Policy, collection targets | Respective domain APIs |

The parameter table can also mirror shared, non-sensitive read-only settings so users can query them in one place.

Mirrors serve only for display and consistency checks. The deployment environment remains authoritative.

### 3.3 How `.env` and the database interact

Authority transfers once for each parameter as it comes under management. The examples below show subsequent behavior.

| Parameter | Authoritative source | Behavior in the unified interface |
|---|---|---|
| Database backend type | Deployment settings | Can show shared read-only information. Connection strings stay out of the parameter table |
| HTTP port | Deployment settings or local Ops | Shows only the current process's runtime value |
| Log level, recall weights, Worker concurrency | Parameter table | Editable at the scope in the parameter definition |
| Model usage queue capacity | Parameter table | Waits for the relevant processes to restart after a save |
| Generation, Rerank, and Decision model selection | Parameter table | Store each full model identifier separately as a Server-level `static` parameter |
| Embedding Profile | `pc_server_storage_profile.embedding_profile` in the managed vector database | Read-only in the unified interface. Server reuses the existing declaration at startup |
| Model service endpoints and credentials | Deployment environment or protected local settings | The unified interface does not import, display, or modify them |

**Server reads initial values for managed writable parameters from startup settings only when it first initializes the configuration tables.** From then on, Server silently ignores the corresponding environment variables, file assignments, and aliases without validating their values. It fills missing records only with the current release's defaults.

For example, a file still contains `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=8` when an administrator changes Memory's `max_workers` to 3. A routine restart still uses 3.

Fields outside unified management retain the precedence and validation rules of each existing entry point. A JSON object that also contains deployment settings must still be parseable so that those fields can be read. File identity and format requirements remain unchanged. Chapter 12 covers initial setup and how subsequent startups fill gaps.

---

## 4. Parameter model

### 4.1 Common parameter definitions

Parameter definitions live in product code and ship with each PC release. They describe each parameter's name, type, default, scope, update behavior, and validation rules.

Every parameter covered by unified configuration management must specify the following attributes.

| Attribute | Description |
|---|---|
| `name` | Globally unique parameter name |
| `section` | Owning module |
| `description` | Meaning and usage |
| `data_type` | Type of the parameter value |
| `default_value` | Default value |
| `edit_level` | How to change the parameter and when changes take effect |
| `allowed_levels` | Permitted scope types. Each writable parameter specifies exactly one, initially either `server` or `artifact` |
| Management responsibility | Managed in the parameter table or displayed read-only from deployment settings or a declaration in the managed database |
| Legacy names and applicable versions | Recognize aliases in startup settings when first initializing the configuration tables |
| Consumers and read points | Identify uses by requests, Supervisors, Workers, or startup procedures. A parameter can have multiple consumers |
| `constraints` | Value ranges, dependencies, and other constraints |
| `unit` | Unit of measurement for time, capacity, and similar quantities |

The definitions in code also specify which parameters come under unified management and who can change them.

For managed writable parameters, the parameter table in the primary database stores values and explicit assignment flags by scope.

If the classification, type, or update behavior of a managed parameter changes, the upgrade must check existing records against the definitions in code to keep them consistent.

### 4.2 Parameter names

Parameters use **flat, globally unique names** consisting of lowercase letters, digits, and underscores.

| Parameter name | Module | Meaning |
|---|---|---|
| `logging_level` | server | Log level |
| `source_content_max_chars` | server | Character limit for the content of a single Source |
| `recall_fts_weight` | runtime | Full-text recall weight |
| `recall_vector_weight` | runtime | Vector recall weight |
| `max_workers` | runtime | Background Worker concurrency limit |
| `profile_schedule_enabled` | runtime | Enables or disables automatic scheduling for Profile only. Off by default |
| `memory_schedule_seconds`, `topic_memory_schedule_seconds`, `experience_schedule_seconds` | runtime | Scheduling interval in seconds for the corresponding Family. A value of `null` disables automatic scheduling |
| `profile_cron`, `profile_timezone` | runtime | Schedule and time zone for Profile |
| `worker_timeout_seconds` | runtime | Worker execution timeout |
| `model_usage_queue_capacity` | runtime | Model usage queue capacity |
| `generation_model`, `rerank_model`, `decision_model` | inference | Models used for generation, reranking, and decisions, respectively |
| `embedding_profile` | inference | Read-only vector space declaration recorded in the managed vector database |
| `generation_timeout_seconds` | inference | Generation request timeout |
| ~~`gateway_max_concurrent`~~ | ~~gateway~~ | ~~Gateway concurrency limit~~ |

Names contain no hierarchical path. A parameter shared by several Families has one name and an independent value for each Family.

For example, both Memory and Profile use `max_workers` for background concurrency. The `artifact_family` in the scope identifies which one it applies to.

Parameters with different meanings must have distinct names even when they belong to different modules.

### 4.3 Parameter categories

A single `section` column classifies parameters.

| section | Coverage |
|---|---|
| `server` | Server operation, access, logging, networking, and runtime limits |
| `runtime` | Recall, context assembly, Artifact processing, and background scheduling |
| `inference` | Model selection, the read-only Embedding Profile, and independently manageable inference timeouts, batch sizes, and request budgets |
| ~~`gateway`~~ | ~~Shared Gateway runtime parameters~~ |
| `desktop` | Reserved for shared Desktop policies distributed by Server |

`section` serves only to categorize parameters, filter queries, and route settings to modules. Scope determines where a parameter applies.

Desktop keeps window size, theme, and personal preferences locally.

### 4.4 Parameter edit levels

First determine whether Core manages a parameter. Then use `edit_level` to describe how it can change and when it takes effect.

| edit_level | Actions in the unified interface | When changes take effect |
|---|---|---|
| `dynamic` | Change the configured value | The component using the parameter adopts the new value while running, without a restart |
| `static` | Change the value of a managed parameter | The next time the relevant process starts successfully and loads the value |
| `readonly` | View deployment information or database declarations approved for disclosure | Determined by the deployment environment or existing maintenance procedure |

#### dynamic

`dynamic` means a change can take effect online. The consuming component determines how to load it, as described in Section 8.3. Candidates include recall weights, context assembly limits, and background concurrency limits. A parameter qualifies as `dynamic` only after passing the checks in Chapter 14 for loading, switching values, protecting in-flight work, and recovering from failures.

#### static

Parameters that require rebuilding queues, connections, or similar resources initially use `static`. Running processes retain their previous values after a save. A query reports a pending restart only when the actual value in that process is confirmed to differ from the desired value.

Generation, Rerank, and Decision model selection is `static`. See Section 11.3 for details. Static classification only rules out live updates. Server will still refuse to start if the new settings are incompatible with existing data. A separate RFC will cover switching and migration.

#### readonly

Read-only parameters can come from the deployment environment or the managed database. Examples include the database backend type, process role, background processing mode, and Embedding Profile.

Unified configuration management defines no credential parameters and creates no read-only entries for credentials.

---

## 5. Configuration scopes

### 5.1 Scope definition

**Scope determines where a setting applies. Each writable parameter belongs to exactly one scope type. Values never inherit across scopes.** `level` identifies the type and `dimensions` identifies the specific object. Together with the parameter name, they identify a record.

| level | Example dimensions | Meaning |
|---|---|---|
| `server` | `{}` | Shared across the Server deployment |
| `scope` | `{"scope_id":"project_a"}` | A specific Scope, reserved |
| `artifact` | `{"artifact_family":"memory"}` | A specific Artifact Family |
| `scope_artifact` | `{"artifact_family":"memory","scope_id":"project_a"}` | A specific Artifact Family in a specific Scope, reserved |

Initially, only `server` and `artifact` are available. `scope` and `scope_artifact` illustrate possible extensions. The interface does not accept assignments at either level.

The management interface determines the scope type from the parameter definition. For Family parameters, the user selects the Family and the system checks the required identifiers. Users need not construct `dimensions` by hand.

`server` covers the entire deployment. Instance-specific settings such as listen addresses and process roles remain in each instance's startup environment. A future scope type for individual instances could use a stable instance identifier in `dimensions` without adding an instance column. Before introducing a new type, define the source of its identifiers, applicable parameters, permissions, and read and write rules.

### 5.2 Examples of parameter scopes

A request may read the primary Scope and several referenced Scopes. Recall weights, recall thresholds, and context assembly limits apply across the deployment. All Scopes in a request use the same settings.

The table uses representative parameters to illustrate the scoping rules. Each parameter's `allowed_levels` definition specifies where it can apply. Chapters 11 and 14 describe which parameters come under unified management and the delivery plan.

| Parameter | Server | Scope | Artifact Family | Scope + Artifact |
|---|:---:|:---:|:---:|:---:|
| `logging_level` | ✓ | — | — | — |
| `recall_fts_weight` | ✓ | — | — | — |
| `recall_vector_weight` | ✓ | — | — | — |
| Recall thresholds and expansion rounds | ✓ | — | — | — |
| `context_assembly_max_entries` | ✓ | — | — | — |
| `max_workers` | — | — | ✓ | — |
| `profile_schedule_enabled` | — | — | ✓ | — |
| `memory_schedule_seconds`, `topic_memory_schedule_seconds`, `experience_schedule_seconds` | — | — | ✓ | — |
| `profile_cron`, `profile_timezone` | — | — | ✓ | — |
| `worker_timeout_seconds` | — | — | ✓ | — |
| `model_usage_queue_capacity` | ✓ | — | — | — |
| `generation_model`, `rerank_model`, `decision_model` | ✓ | — | — | — |
| ~~`gateway_max_concurrent`~~ | ~~✓~~ | ~~—~~ | ~~—~~ | ~~—~~ |

A scope that conflicts with a parameter definition causes the entire batch to fail.

Scheduling parameters retain their existing names and scopes. Each interval applies only to the Family in its name. `profile_schedule_enabled`, `profile_cron`, and `profile_timezone` apply only to Profile.

Worker concurrency and timeouts can be set only per Family. Both `global` and `dedicated` scheduling use each Family's own concurrency limit and timeout.

### 5.3 Reading and writing by scope

The management interface supports only queries and changes. It locates a record directly by parameter name and the object it applies to. For example, when an administrator raises Memory's concurrency limit from 1 to 3, the other Families keep their limits.

| name | level | dimensions | Before | After |
|---|---|---|---:|---:|
| `recall_vector_weight` | `server` | `{}` | 1.5 | 1.5 |
| `max_workers` | `artifact` | `{"artifact_family":"memory"}` | 1 | 3 |
| `max_workers` | `artifact` | `{"artifact_family":"topic-memory"}` | 10 | 10 |
| `max_workers` | `artifact` | `{"artifact_family":"profile"}` | 4 | 4 |

To update multiple Families together, specify each Family and its value in one submission under the batch rules in Section 7.3.

### 5.4 Default and explicit assignments

`is_explicit` records the source of the assignment so queries and upgrades can distinguish default assignments from explicit ones. In both cases the desired value comes from the record's `value`.

| Assignment | `is_explicit` | How it is determined |
|---|---|---|
| Default | `false` | No value was specified during initial setup, or a later startup filled a missing record with the current release's default |
| Explicit | `true` | A user specified the value during initial setup or an administrator set it through the unified interface |

For example, Profile's default concurrency is 4. If an administrator explicitly sets it to 4, `value` stays at 4 and `is_explicit` changes to `true`. A later upgrade that adjusts only default assignments preserves this explicit setting.

**An explicit setting can also be `null` where the domain permits it.** For example, the automatic processing interval for Memory can change as follows.

| Action | Stored record | Behavior after refresh |
|---|---|---|
| Set `memory_schedule_seconds=60` | 60 | Enable automatic scheduling every 60 seconds |
| Change to 120 | 120 | Schedule every 120 seconds |
| Set to `null` | Keep the record with a value of `null` | Disable automatic scheduling |

Profile uses `profile_schedule_enabled` to control scheduling. Setting it to `false` preserves the Cron expression and time zone.

See [Existing Runtime parameters and Family defaults](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py).

---

## 6. Configuration storage

**Each managed Server primary database holds one set of shared parameters and one configuration revision.** All replicas connected to the same primary database read the same settings. The design does not partition settings by deployment identifier within a primary database.

| Table | Responsibility |
|---|---|
| `pc_config_parameters` | Stores writable parameter values and assignment flags by scope, plus mirrors of shared read-only settings |
| `pc_config_head` | Holds one revision record per database. At startup, Server checks it alongside the parameter records to determine initialization status. Background scheduling processes use the revision number to detect changes |

Neither table uses `deployment_id`. Access control uses `access.deployment_id` to identify resources for authorization. The persisted `server_id` identifies the Server. Neither participates in configuration lookups. After a Server identity rotation through the existing maintenance procedure, the configuration in the primary database remains available. Access control always performs its own identity and permission checks.

The design reuses managed storage in persistent SQLite, embedded SeekDB, and OceanBase. Temporary in-memory databases offer no persistence guarantee across restarts.

See [Deployment identifiers in access control](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/configuration.md), [Persisted Server identity](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/identity.py), and [Identity rotation interface](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py).

### 6.1 Parameter table `pc_config_parameters`

| Field | Description |
|---|---|
| `name` | Globally unique parameter name |
| `section` | Owning module |
| `level` | Scope type |
| `dimensions` | Canonical scope identifier, always `{}` for deployment-wide settings |
| `value` | Configured value for this object or a read-only mirror value approved for display |
| `is_explicit` | Boolean indicating an explicit assignment. Does not apply to read-only mirrors |
| `data_type` | Parameter type |
| `edit_level` | Parameter edit level |
| `updated_at` | Time of the last update |
| `updated_by` | Who last updated the record |

The composite unique key orders its columns as `level`, `dimensions`, and `name`. The `name` uniquely identifies a parameter, while `level` and `dimensions` identify the object the record applies to.

Each writable Server parameter has one record. Each writable Family parameter has one record per applicable Family. Worker concurrency and timeout settings have only Family records. Concurrency must be a positive integer and timeouts must be positive numbers.

**How to keep one record per parameter and scope**

`dimensions` stores a JSON object as canonical text. Keys are sorted by name, escaping is consistent, and unnecessary whitespace is removed. Identifier values use exact, case-sensitive comparison. Writes reject missing identifiers, duplicate keys, extra fields, invalid combinations, and overly long identifiers. Reads and writes use the same canonicalization rules.

**How to query by index**

Construct complete composite keys from the parameter names and specific objects, then look up the exact records in a batch. For example, reading Memory's `max_workers` looks up only the corresponding Memory record.

New scope types can reuse the composite key. This index cannot efficiently search arbitrary fields inside JSON. Before enabling a scope type, verify valid identifier lengths, exact comparisons, and query plans on all three backends. Domain identifiers must never be truncated.

**Example parameter table**

| name | section | level | dimensions | value | is_explicit | edit_level |
|---|---|---|---|---|---|---|
| `logging_level` | server | server | `{}` | INFO | false | static |
| `recall_fts_weight` | runtime | server | `{}` | 1.0 | false | dynamic |
| `recall_vector_weight` | runtime | server | `{}` | 1.5 | true | dynamic |
| `max_workers` | runtime | artifact | `{"artifact_family":"memory"}` | 3 | true | dynamic |
| `max_workers` | runtime | artifact | `{"artifact_family":"topic-memory"}` | 10 | false | dynamic |
| `max_workers` | runtime | artifact | `{"artifact_family":"profile"}` | 4 | false | dynamic |
| `model_usage_queue_capacity` | runtime | server | `{}` | 512 | true | static |
| `processing_mode` | runtime | server | `{}` | global | — | readonly |

The concurrency records show the result of the change in Section 5.3. The `dynamic` designation depends on passing the live update acceptance checks in Chapter 14.

The type, category, and edit level in the parameter table come from the definitions in code. Callers supply only the parameter, scope, and value. The system determines `is_explicit`. At startup, Server initializes the configuration tables or fills in missing records for writable parameters as described in Chapter 12. During normal operation, a missing required record raises a configuration error. Components neither create the missing record nor fall back to defaults in code.

### 6.2 Version table `pc_config_head`

Each managed primary database has a single revision record shared across processes, Families, and Server identities. During initial setup, Server creates the revision record and all records for managed writable parameters in one transaction.

**The presence of the revision record means initialization is complete.** The numeric value of `revision` does not affect this decision. Missing individual parameter records never trigger reinitialization. Initial setup runs only when both the revision record and all records for managed writable parameters are absent. If any such parameter records exist without a revision record, Server reports a configuration storage error and refuses to start.

| Field | Description |
|---|---|
| `revision` | Current committed configuration revision |
| `updated_at` | Time of the last update |

All Supervisors in a background process share a single revision check. Each Supervisor compares the result with the last revision it successfully applied. Those already up to date keep their rules. Those behind reload. The revision serves only to detect changes. Administrators need not supply it when submitting changes, and it does not indicate that all components have applied them.

- The same transaction saves parameter values, `is_explicit`, and the configuration revision. Even if the value stays the same, the first explicit assignment switches the flag from `false` to `true` and advances the revision.
- A batch advances the revision only once. A repeated submission that changes neither values nor flags, a dry run, failed validation, or a transaction rollback leaves the revision unchanged.

### 6.3 Read-only parameter mirrors

Shared, non-sensitive read-only parameters can be written to the parameter table for a consolidated view.

- Database backend type.
- Artifact processing mode.
- Declared processing capabilities.

Deployment initialization or a controlled maintenance procedure updates read-only mirrors. During routine startup, replicas check for consistency and report any conflict so that a replica starting later cannot overwrite existing deployment information.

The current process supplies local properties such as ports, listen addresses, and process roles at query time. These properties require no per-instance configuration records.

Server reads the Embedding Profile directly from the existing declaration in the managed vector database. The parameter table `pc_config_parameters` stores neither a copy of the declaration nor its individual fields.

### 6.4 Configuration history

The initial design adds no separate configuration history table.

The parameter table records only the time and actor of the last change to each current record. The configuration revision cannot reconstruct past values.

To revert a change, set the known good value again.

The initial design therefore provides no one-click rollback to an arbitrary previous revision.

---

## 7. Unified configuration interface

### 7.1 Management API

Core would provide the following management API.

| Operation | Endpoint | Purpose |
|---|---|---|
| Query settings | `GET /v1/config` | Retrieve parameter definitions and desired values. A query for a specific parameter adds runtime information under Section 8.4 |
| Change settings | `PUT /v1/config` | Update existing parameters in a batch |

The API supports filtering by module, parameter name, and scope.

The CLI commands `config show --live` and `config set` share this contract with Dashboard and Desktop. The existing `config show --env-file` and `config validate --env-file` commands continue to operate on files.

### 7.2 Querying settings

The list shows parameter definitions, configured values, and scopes. Queries for a specific parameter add runtime information according to the permissions in Section 7.4 and the rules in Section 8.4.

| Field | Meaning |
|---|---|
| `name` | Parameter name |
| `section` | Owning module |
| `default_value` | Product default for this Server or Family in the current release, for reference only |
| `desired_value` | Desired value for the object, taken from its configuration record |
| `effective_value` | Verifiable runtime value when querying a specific parameter, marked unknown if it cannot be confirmed |
| `source` | Default assignment, explicit assignment, read-only deployment information, or a declaration in the managed database |
| `level`, `dimensions` | Scope type and object identifier for this record |
| `edit_level` | Edit level |
| `pending_restart` | For a static parameter, assess the need for a restart only when the actual value can be verified |
| `revision` | Configuration revision at read time. Callers need not send it back when saving |

The following example summarizes individual parameter queries by a user with observation permission after the three changes in Section 7.3 have been committed.

| Parameter | Default | Desired value | Verifiable runtime value | Observation scope | Interpretation |
|---|---:|---:|---:|---|---|
| Vector recall weight | 1.0 | 1.5 | 1.5 | New hybrid searches using Server weights | New operations read on demand |
| Memory Worker concurrency | 1 | 3 | 8 | Scheduling process whose state is available | Still dispatching with a limit of 8 |
| Model usage queue capacity | 256 | 512 | 256 | Current process | Pending restart |
| Model usage queue capacity | 256 | 512 | Unknown | Other replicas whose state is unavailable | Cannot determine whether a restart is pending |

For writable parameters, `source` comes from the record's `is_explicit` flag. For example, when the desired value and product default for Profile concurrency are both 4, the query still distinguishes a default assignment from an explicit one.

In a multi-replica deployment, each effective value must identify the process or component it describes. A single process's result cannot establish that the whole deployment is in sync.

### 7.3 Changing settings

A submission can change parameters at different scopes together. These are the three inputs for the example in Section 7.2.

| name | level | dimensions | value |
|---|---|---|---:|
| `recall_vector_weight` | `server` | `{}` | 1.5 |
| `max_workers` | `artifact` | `{"artifact_family":"memory"}` | 3 |
| `model_usage_queue_capacity` | `server` | `{}` | 512 |

1. Check permissions, whether each parameter is managed and writable, its scope, type, and value range. Reject duplicate assignments to the same record within a batch.
2. Validate the complete resulting combination using the current database values and the proposed changes. Check only dependencies with established rules. For example, the Memory active entry limit cannot exceed the manifest entry limit. Combinations that cannot be validated reliably remain unavailable.
3. For a dry run, return the affected scope and restart requirements without writing. For a real submission, validate, save the values and assignment flags, and update the revision under Section 6.2 in one transaction. If any item fails, save none of the batch.
4. A successful save returns only the commit result and desired values. It makes no assessment of what each component has applied. Query the relevant parameter separately for runtime information.

Clients submit only the items to set. Server saves them as explicit assignments and leaves omitted values and flags unchanged. When several users modify the same record, **the last value successfully committed to the database wins**. Callers need no revision number. Existing constraints across records must still hold at commit time.

#### Enforcing existing constraints on writes

**A constraint violation returns an error, rejects the entire batch, and leaves the revision unchanged.** The error identifies the parameter, scope, and specific rule violated. Dry runs, saves, and initialization use the same validation rules.

- The two recall weights can be set separately. Validate their resulting values across the whole batch at commit time. Even concurrent changes by different users must never leave both weights at zero. Apply the necessary concurrency controls only to writes subject to the same constraint.
- If a missed invalid combination surfaces at runtime, new operations that depend on it fail explicitly. Section 8.3 covers background refresh failures. The system must never adjust values on its own or silently fall back to defaults.

Domain settings such as Prompts and Profile Policy retain their existing conditional write and version rules.

### 7.4 Permissions

In PC, `server.admin` does not imply `server.observe` or `scope.read`. The proposal reuses existing permissions and defines which fields the configuration API can disclose without changing authorization for other domain APIs.

| Operation | Proposed permissions |
|---|---|
| Query disclosable Server and Family parameter definitions, current settings, sources, and desired values | `server.observe` or `server.admin` |
| View effective values for components, pending restart information, and runtime diagnostics | `server.observe` |
| Run prechecks and modify managed parameters | `server.admin` |

Users with only `server.admin` can view and change managed parameters in the UI. Viewing effective values for components and runtime diagnostics also requires `server.observe`. Users with only `server.observe` can view disclosable settings and runtime status but cannot modify parameters. Both the UI and write responses return only fields the current user may view.

Initially, there are no Scope-level assignments and the query API lists no Scope IDs. If Scope-level settings become available, queries for specific records must also check `scope.read` for that Scope. Lists, filters, dry runs, and error messages must never reveal inaccessible Scopes. Writes will still require `server.admin`.

Personal deployments with authentication disabled allow writes only through a trusted local management interface. If the system cannot verify that boundary, it rejects the write. The proposal adds no anonymous remote writes.

See [Existing Access permission boundaries](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1396_handoff_access_control.md).

---

## 8. How configuration changes take effect

**A successful save** means Core has committed the entire batch to the primary database. **A change takes effect** when the component using the parameter adopts its new value. Changes in the same batch can therefore take effect at different times.

### 8.1 Where do components read values after a save?

At startup, Server initializes configuration records or fills in missing ones as described in Chapter 12. Components read each record directly by parameter name and the object it applies to. During normal operation, a missing required record or a failed read raises an error. Components do not fall back to defaults in code or old environment variables.

The **desired value** is the value stored in the configuration record. The **effective value** is the value a component actually uses.

Read-only parameters remain under their original management interfaces. Mirrors serve only for viewing and verification. Existing domain settings continue to take effect under their own rules.

### 8.2 Why do static parameters require a restart?

Processes read static parameters when initializing components. For example, a queue's capacity is fixed when the queue is created. Saving a new capacity neither restarts the service automatically nor changes the existing queue. The change takes effect only when the relevant process restarts and successfully creates the queue with its new capacity.

At startup, a process uses deployment settings to connect to the primary database. Once it confirms that the configuration tables are accessible and have the expected schema, it reads or determines parameter values as described in Chapter 12. Startup checks that depend on these values must use the combined configuration. For example, when processing capabilities are not explicitly declared, PC [infers them from the Generation model](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/processing_registry.py#L47-L69). Server must therefore resolve the model before checking the inferred capabilities against [the declaration in the database](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/persistence/migrations/server_resources/server_domain.py#L143-L150). If reading, validation, or initialization fails, affected components cannot become ready.

The deployment environment always supplies the settings needed to connect to the primary database. Other parameters used early in startup qualify for unified management only if they can be adjusted safely once the primary database is ready. For example, PC [initializes logging](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py#L894-L914) before [checking storage readiness](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/factory.py#L223-L235). This proposal uses the product's default log level early in startup and applies the configured level once the primary database is ready.

### 8.3 How do dynamic parameters change at runtime?

**Each component loads new values according to how it uses them.** A request or task uses one set of values throughout an operation. Supervisors use a set of rules across multiple dispatches, so they check periodically for changes to those rules.

#### Reading on demand during request handling and task dispatch

When a request needs dynamic parameters, the API process reads the necessary values from the primary database in a batch and uses them throughout the request. Unrelated requests skip the parameter table. The API process neither caches these values across requests nor polls the configuration revision.

For example, the two recall weights cannot both be zero. Section 7.3 covers validation on write. When a request or task needs both weights, it reads them at the same revision in a single transaction and uses that pair throughout the operation.

Today, PC fixes the configuration passed to Workers when [assembling background processors](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L1098-L1119). This proposal moves the read of dynamic business parameters to task dispatch. The dispatching process reads the settings needed for that task from the primary database and passes them to the Worker with the task. The Worker uses them for the entire execution without polling.

If reading or validation fails, dependent requests return an error and affected tasks wait for dispatch. Accepted tasks and their remaining retry budgets must be preserved. Section 9.3 covers recovery.

#### Refreshing Supervisor rules by configuration revision

A Supervisor keeps its current rules across dispatches. For example, when dispatching a task that uses default hybrid search, it first uses its loaded concurrency limit to decide whether it can dispatch the task. It then reads the recall weights for that task.

1. **Initial load.** Each time a Supervisor acquires processing ownership, it reads the full set of rules and the corresponding revision. It starts admitting and dispatching new tasks only after validating and applying those rules.
2. **Revision check.** The background process periodically queries the configuration revision in the primary database. Supervisors in that process share the result. Each compares it with the last revision it applied successfully. If the revisions match, it keeps using its current rules.
3. **Reload.** If the revisions differ, the Supervisor reads the full set of rules and the corresponding revision again.
4. **Switch or retry.** After validation, the Supervisor switches the entire set before its next work cycle. It records the corresponding revision only after a successful switch or confirmation that the rules have not changed. A Supervisor whose refresh fails retains its last successful revision and retries independently at the next check.

**Refreshing rules affects only subsequent scheduling decisions.** It must preserve queues, in-flight tasks, retry counts and delays, remaining budgets, and processing progress. PC's existing [processing binding replacement procedure](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/artifact_processing.py#L890-L920) terminates in-flight Workers, so it cannot be used directly for rule refreshes.

If a refresh fails, a Supervisor that retains processing ownership may continue with the last rules it loaded successfully. Without usable rules, it suspends admission and dispatch of new tasks. On losing ownership it stops the relevant work under Section 9.4.

Configuration checks run independently of business scheduling. Each background process checks the revision periodically even while idle. The check itself never triggers a business scan. This adds idle revision queries to [the current SQLite scheduling behavior](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1515_artifact_processing_supervisor.md#L464-L474). Section 15.1 covers the interval and overhead.

### 8.4 What can Server verify when queried about a specific parameter?

A successful save returns only the commit result and desired values. For a query about a specific parameter, Server reports the following information based on how components actually use it.

| Edit level | What the query can verify | Example |
|---|---|---|
| `dynamic` | The value new operations will read or the value a specified component currently uses | A new search using Server weights can read the new value while a Supervisor may still dispatch under the previous concurrency limit until it refreshes |
| `static` | The value a specified process actually uses and whether it needs a restart | A queue has capacity 256 and a desired capacity of 512. The process needs a restart |
| `readonly` | Deployment information the original management interface permits disclosing | Database backend type |

In-flight operations keep the values they already obtained. A process's runtime value describes only that process. If the specified component's runtime value cannot be verified, the query marks it as unknown.

---

## 9. Consistency across processes and replicas

### 9.1 Configuration synchronization

**Server replicas connected to the same primary database share desired values for managed parameters. Processes can apply changes at different times.** Chapter 11 lists the parameters under unified management by module. Chapter 8 explains how changes take effect.

SQLite and embedded SeekDB use a single host with the `all` role. The same Server process handles API requests and background scheduling. OceanBase also supports separate `api` and `background` processes. Splitting these responsibilities across processes leaves parameter scopes unchanged. Process roles are independent of the `global` and `dedicated` scheduling modes.

Multiple Server replicas may start concurrently during initial setup. Database transactions and uniqueness constraints ensure that only one replica can commit the full set of initial values. Other replicas read the committed configuration and discard their own proposed initial values.

After initialization, if multiple replicas detect the same missing record, only one replica can insert it. Other replicas read the committed value without overwriting it or advancing the revision again.

Each parameter has a single desired value per scope. Subsequent changes go through the unified configuration interface. This proposal does not support per-replica assignments. A future extension could distinguish instances by adding a stable instance identifier to `dimensions`, as described in Section 5.1.

**TODO — Configuration differences between separate API and Background deployments**  Determine whether the two roles can have different startup settings. If only one role explicitly sets a parameter, clarify how to prevent the other role from writing the default first during initialization.

For example, an administrator changes the Server-level recall weights in Runtime once. After the change commits, each new hybrid search that uses the default weights reads the new values from the primary database, regardless of which API replica handles the request. When dispatching a task that needs these weights, the background process reads the same settings and passes them to the Worker. Requests and tasks in progress keep the values they already received.

When an administrator changes the Generation model, all replicas connected to the same primary database share the new desired value. Each API or background process that uses the model adopts it after restarting and loading it successfully. Replicas may use different models during a staged restart.

Dashboard and Desktop submit changes through Core and query individual parameters as needed to check what has taken effect. ~~Gateway reads approved shared parameters from Core at startup and applies changes on restart.~~ Gateway retains its own deployment settings (Section 11.4).

### 9.2 Configuration revision and effective values

The revision number in `pc_config_head` identifies the committed configuration revision in the primary database. Each Supervisor remembers the scheduling revision it applied successfully only while it holds its current Lease. The API keeps no dynamic configuration revision across requests. For static parameters, compare the actual value used at process startup with the current desired value.

For example, the primary database advances from revision 10 to 11. New requests can already use new recall weights, while the queue keeps its pre-restart capacity. In `dedicated` mode, the following states can coexist in a single process.

| Supervisor | Last successfully applied scheduling revision | Next cycle |
|---|---:|---|
| Memory | 11 | Continue dispatching under the new concurrency limit |
| Profile | 11 | Rules are unchanged. Keep checking on the original schedule |
| Topic Memory | 10 | Refresh failed. Keep the old rules, compare against 11 again at the next check, and retry |

In `global` mode, one Supervisor manages all bindings. It either applies the full set of scheduling rules or retains the entire previous set. Neither mode needs a database revision row for each Family.

Queries use runtime information already available from the components themselves. The design adds no instance status table. When a query cannot verify the state of a separate background process or another replica, it marks the runtime value as unknown. It never infers that value from the configuration revision.

### 9.3 Worker consistency

A newly dispatched Worker may retrieve historical candidates for Topic Memory or run other tasks that depend on the recall policy. Updating the API request path alone could leave background work using weights fixed at startup.

| Required settings | Value used at dispatch |
|---|---|
| Scheduling limits and Worker timeouts | Rules successfully applied by the current Supervisor |
| Dynamic business parameters such as recall weights | The scheduling process reads the applicable committed values from the primary database in one batch at dispatch according to the task's needs. Initially, recall weights come only from the Server level |
| Static parameters such as queue capacity and model selection | The value actually in use by the process that owns the resource. Values pending restart cannot be used early |

In the example from Section 7.2, a new Topic Memory task that needs default hybrid search uses a vector weight of 1.5 if it reads that new value at dispatch. It need not wait for the next scheduling revision check. Previously dispatched tasks keep their original values. Even if scheduling rules are temporarily behind, the process cannot substitute old startup settings for the dynamic business parameters needed by this task.

The Worker keeps its settings stable throughout that execution. Retries, recovery, and takeover across processes must first honor persisted inputs, budgets, progress, and task commitments. Only dynamic parameters left open by the task contract are read again at redispatch. A failed read or validation suspends dispatch and preserves the task and its existing budget. The failed read does not count as a Worker execution.

See [Topic Memory background processing](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/topic_memory_processing.py) and [Search fusion rules](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/persistence/topic_memory.py).

### 9.4 Leases and processing ownership

Both `global` and `dedicated` modes reuse the existing Lease and ownership checks. Changing a scheduling interval, concurrency limit, or timeout does not reassign a Lease.

On failover, the new owner first verifies ownership and loads current settings. It then resumes scheduling from persisted progress. A process that loses its Lease stops the corresponding work under the existing rules. Stale local settings cannot extend ownership. Changes to processing mode, capabilities, and bindings remain subject to existing maintenance requirements.

See [Background processing and scheduling contract](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1515_artifact_processing_supervisor.md).

### 9.5 Failures when applying parameters

- If the API cannot read the table, operations that depend on those settings fail. The read failure does not directly affect other requests.
- If a Supervisor's refresh fails, it can keep using its previous rules only while it holds the Lease and has valid rules. Failure on initial load or takeover suspends new admissions and dispatches for that Supervisor. Other Supervisors with valid Leases and loaded rules continue to run.
- If the system cannot read dynamic business parameters required for dispatch, affected tasks wait for a retry. Defaults cannot substitute for settings that failed to load.
- If static parameters required at startup cannot load, the relevant components cannot become ready.
- Each component reports the causes and status it can establish. A failure in one component must never write its old local values back to the database or roll back other replicas.

---

## 10. Sensitive settings

### 10.1 Processes read credentials as needed

Deployment operators or existing protected local interfaces continue to manage provider API keys, Server and Gateway authentication credentials, signing and verification keys, database passwords, authentication headers, and similar settings. Personal deployments can use protected environment files. Clusters can use existing infrastructure such as Kubernetes Secrets.

Running processes read only the credentials they need from existing sources. Unified configuration management introduces no new keys and provides no credential storage, cross-replica key comparison, or rotation. Deployment operators remain responsible for ensuring shared credentials meet existing usage requirements.

### 10.2 Boundaries of the unified configuration API

- Parameter definitions in code, the parameter table, and the version table exclude credentials and values derived from them.
- The Core configuration API never accepts, stores, or returns credentials. Query results omit credential names, masked placeholders, configuration status, and availability status.
- Initial setup and subsequent backfills write only non-sensitive fields explicitly allowed by the parameter definitions. Dry runs, error messages, logs, and metrics must exclude credentials.
- Arbitrary JSON, request headers, and service URLs containing authentication information cannot be used to write credentials indirectly.

Section 11.5 describes the existing management paths for Desktop connection credentials and local model credentials.

### 10.3 Why defer unified management of model service endpoints?

**Current behavior**　Core has no remote API for changing model service endpoints. Operators configure endpoints and credentials. When checking or updating Generation or Embedding connections, local Ops [allows reuse of existing credentials only for the original endpoint](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/ops/model_configuration.py#L584-L645).

**Scope and risks**　The unified interface leaves endpoints and credentials under their existing management. If configuration administrators could change an endpoint directly, the new service could receive the original credentials even if it rejected authentication.

Model selection can change the actual request destination even when the endpoint fields stay unchanged. For example, when [Rerank](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L1945-L1968) switches from reusing Generation to a model of its own without a separate endpoint, requests may move from the custom Generation endpoint to the provider's default endpoint. The same applies to [Decision](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L2074-L2096).

**Future option**　If replicas need to share centrally managed model service endpoints, operators could bind credentials to permitted endpoints. The process would check the actual destination before sending a request and refuse to send it on a mismatch. This mechanism is outside the scope of this proposal.

---

## 11. Configuration by module

### 11.1 Server

The “Proposed behavior” column describes the changes under consideration. Parameters marked as dynamic candidates can support live updates only after the acceptance checks in Chapter 14. Until a parameter comes under management, its existing behavior stands.

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Database backend, data directory | Environment settings | readonly | Show only information approved for disclosure. Omit connection strings and sensitive paths |
| HTTP listener, UDS | Startup settings | readonly | Reuse deployment and local service management |
| Authentication mode | Environment settings | readonly | Disclose only permitted information about the mode |
| Log level | Loaded at startup | Initially static | Revisit live updates when all processes that emit logs can reliably adjust their levels |
| Request concurrency and capacity limits | Loaded at startup | static | Read from the parameter table and report pending restarts |
| Source content limits | Loaded at startup | static | Keep write validation consistent with published limits |
| Dashboard toggle | Startup settings, local Ops | readonly | Preserve existing local service management |
| Log output, metrics and tracing endpoints | Startup settings | readonly | Present non-sensitive information in one place |

The built-in Server supports HTTP and UDS. External infrastructure such as a proxy terminates HTTPS. See [Deploy Server](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md).

### 11.2 Runtime

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Full-text and vector recall weights | Loaded at startup | Server only, dynamic candidate | Respect explicit request fusion policies and cover reads by both requests and background tasks |
| Recall thresholds and expansion rounds | Loaded at startup | Server only, dynamic candidate | Use one set throughout a request and preserve existing constraints |
| Context assembly limits | Loaded at startup | Server only, dynamic candidate | Share the overall request limit across all Scopes |
| Memory reranking toggle | Loaded at startup | static | Validate model dependencies and runtime resources |
| Memory write gate | Loaded at startup | static, enable individual settings later | Keep decision and privacy boundaries consistent |
| Memory and Tag capacity limits | Loaded at startup | static, enable individual settings later | Define behavior for existing data and new writes |
| Worker concurrency limit | Configured per Family and loaded at startup | Family only, dynamic candidate | Adjust only subsequent dispatches and preserve existing queues and in-flight tasks |
| Automatic Artifact processing schedule | Memory, Topic Memory, and Experience use intervals. Profile has its own toggle, Cron expression, and time zone | Keep existing parameters, dynamic candidates | Reuse existing processing capability checks, checkpoints, and Profile Policy |
| Worker timeout | Configured per Family and loaded at startup | Family only, dynamic candidate | Keep existing deadlines for in-flight tasks |
| Dream budgets and processing windows | Loaded at startup | static, enable individual settings later | Protect accepted tasks and persisted budgets |
| Cache and queue capacity | Loaded at startup | static | Reinitialize resources on restart |
| Background processing mode and declared capabilities | Deployment and maintenance settings | readonly | Reuse processing migration procedures |

**Recall and context assembly**

An explicit `fusion` option in an Atomic Memory or Topic Memory search request fully replaces the Server's default weights. Only hybrid search uses the default weights, including when `auto` selects hybrid search. A zero weight only removes the corresponding channel's contribution to fusion. It does not establish that retrieval or vector computation is disabled.

A cross-Scope request shares one set of Server parameters and checks access to each Scope separately. `context_assembly_max_entries` limits the total number of entries across all Sections in an explicit assembly request. `recall_gate_max_rounds` limits the additional rounds permitted when recall gating is enabled.

See [Recall weights and request fusion rules](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/configuration.md) and [Context assembly and Scope references](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/application.py).

**Automatic Artifact processing**

These parameters determine when automatic Artifact processing runs in the background. Section 8.3 separately defines configuration revision checks.

- Memory, Topic Memory, and Experience keep their own intervals. A positive number enables scheduling, `null` disables it, and both `0` and `false` are invalid intervals. See the example in Section 5.4.
- Profile keeps its own toggle, Cron expression, and time zone. Automatic processing for a Scope is permitted only when that Scope already has a Profile Policy with `generation_enabled=true`.
- Enabling scheduling requires the corresponding processing capability and binding. Otherwise the system rejects the change. Changes to capabilities or bindings still require maintenance.
- After an interval, Cron expression, or time zone changes, use the existing checkpoint to compute the next trigger time. While Profile scheduling is off, only store the Cron expression and time zone. Resume from the checkpoint when reenabled. Disabling scheduling stops only new automatic admissions. Accepted tasks, retries, and explicit requests continue under their existing contracts.

See [Existing scheduling parameters](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L225-L306), [Automatic scheduling and processing capabilities](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py), and [Requirements for automatic Profile admission](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/use-profiles.md).

### 11.3 Inference

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Generation, Rerank, and Decision model selection | Deployment settings. Local Ops also supports Generation | Server-level `static` parameters editable through Core | Load model identifiers from the parameter table and adjust the order of startup validation |
| Model service endpoints and credentials | Deployment settings, with partial support in local Ops | Keep existing interfaces and exclude these settings from unified management | Retain existing resolution rules. Model selection can change the actual request destination (Section 10.3) |
| Embedding Profile | Server compares the Profile from deployment settings or an externally supplied model with the declaration in the managed vector database | `readonly`, display the existing declaration directly | When connecting to an initialized managed vector database, Server reads model settings from its declaration |
| Other options affecting vector computation | Deployment and maintenance settings | Keep existing interfaces | No changes through the unified interface or live updates |
| Inference timeouts, batch sizes, request budgets | Initialized with model resources | Only independently manageable items, as Server-level static settings | Preserve internal Inference value and budget rules. Admit only items that leave model identity, vector computation results, and accepted task budgets unchanged |
| Inference privacy policies | Deployment settings | Keep existing interfaces for now | Allow changes only when protection policies can take effect consistently across components |

#### Model selection and startup validation

**Current behavior**　Before reading the primary database, Server [checks that models, endpoints, and request headers are configured consistently](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L803-L885). For example, specifying a Generation endpoint requires a Generation model. Rerank and Decision each use the Generation model unless configured with a model of their own.

**Proposed change**　The parameter table stores the full model identifier for each of `generation_model`, `rerank_model`, and `decision_model`. There is no separate provider parameter. Rerank and Decision settings without an explicit model remain `null` and follow the existing resolution rules.

Once these settings come under management, Server must combine model settings from the database with connection settings from the deployment environment before running the full set of existing Inference checks at startup. Operators no longer need to repeat managed model identifiers in the environment.

#### Storing and using the Embedding Profile

**Current behavior**　The [managed vector database](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md#L107) already records the Profile ID, model, dimension, distance metric, and normalization method. Service endpoints and credentials are outside the Profile.

**Proposed change**　On routine startup, each replica reads the same declaration directly. Operators no longer need to repeat these five settings in the deployment environment. The unified interface displays the full declaration as read-only. It cannot change the Embedding model or any other Profile field.

**Recall weights change the ranking of search results. Embedding parameters can change the vectors themselves.** Section 11.2 covers recall weights. Server will still refuse to start if the new settings are incompatible with existing data. A separate RFC will cover vector space changes and migration of existing data.

This proposal provides no model migration, vector recomputation, or credential management. Section 11.5 explains how existing local model settings interact with Server startup checks.

### 11.4 Gateway

**Gateway remains independently deployed. Unified management of Gateway settings is deferred.** One Core can serve several Gateways with different default Scopes, concurrency limits, and collection toggles. A request without an explicit Scope uses the default of the Gateway that receives it. Consolidating these settings into one Server configuration could change request attribution and collection behavior.

~~Core centrally provides the manageable Gateway parameters.~~

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Listen address and port | Gateway environment | ~~readonly~~ Keep existing interface for now | Preserve independent startup |
| Core endpoint | Gateway environment | Keep existing interface | Use local deployment inputs at startup |
| Default Scope | Gateway environment | ~~static~~ Keep existing interface for now | Keep the Scope consistent throughout the request |
| Request concurrency limit | Gateway environment | ~~static~~ Keep existing interface for now | Initialize capacity limits on restart |
| Retry count and related runtime parameters | Gateway environment | ~~static, enable individual settings later~~ Keep existing interface for now | Preserve existing retry safety constraints |
| Context injection and collection toggles | Gateway environment | ~~static, enable individual settings later~~ Keep existing interface for now | Keep behavior consistent throughout request processing |

#### Gateway startup and capability discovery

Gateway queries Core for service capabilities at startup.

In deployments with mandatory target binding, Gateway refuses to start if it cannot verify the required capabilities and identities. In other compatible deployments, failed capability discovery at startup can leave model routes unavailable until a restart and successful discovery.

**How Core configuration changes affect Gateway**

Gateway discovers a subset of Core capabilities and capacity limits at startup. It does not repeat discovery while running. If a Core configuration change affects these values, Gateway must restart to retrieve the updated values.

Request parameters configured independently in Gateway must still satisfy the limits currently in effect in Core. For example, if Core lowers the context assembly entry limit below the number of entries Gateway requests, Core rejects that assembly request.

This proposal adds no mechanism for synchronizing Gateway configuration.

See [Gateway request scope](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/gateway/README.md), [Install Gateway](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/install-gateway.md), and [Deploy Server](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md).

~~Add a step to fetch shared Gateway settings during the existing startup procedure.~~

~~Gateway reads only the non-sensitive configuration it needs, with restricted read permissions.~~

~~The initial parameters are `static`. A running Gateway does not poll the configuration revision. After changes, restart Gateway to fetch the permitted parameters in the `gateway` section again from Core. If required settings are unavailable, existing startup and readiness constraints apply. Old environment values must never bypass these checks.~~

Gateway continues using its own environment settings. It does not query the unified configuration API or participate in import or revision synchronization. The following constraints always apply.

- Never connect directly to the configuration database.
- Leave Core's policy decisions to Core.
- Never transmit upstream credentials through the unified configuration API.
- Never bypass the two-phase checks before sending and before releasing.
- Never resend a model request with an indeterminate outcome because of a configuration update.

### 11.5 Desktop and local Ops

#### What Desktop can do today

Desktop already has two local paths involving credentials, one for client connections and one for managed local services.

| Existing action | Where it is handled | Boundary |
|---|---|---|
| Edit a connection name, Server address, or Bearer Token | Desktop's local connection and credential stores | Changes only how this client connects to Server |
| Check generation and Embedding services, credentials, and returned dimensions | Local Ops | Tests model endpoints. This cannot establish compatibility with an existing database |
| Enter models, endpoints, dimensions, and API keys for a managed local service | Local Ops and a protected environment file | Only after the candidate passes preflight checks does the service controller switch settings and restart according to the operation plan |
| Change model credentials through a remote Server configuration API | No such unified interface exists | This proposal adds no such capability |

#### Why an Embedding change can fail even when Desktop allows edits

**Model service availability and database acceptance of new settings are separate checks.** Suppose an existing database uses model A and model B returns vectors of the same dimension. Even after a successful endpoint test, a different model or Profile ID may violate the vector space declaration stored in that database.

1. For a managed local service, Ops checks the target database with the candidate settings before switching, even if the user has deferred the restart. An existing managed database requires matching Profile ID, model, dimensions, distance, and normalization method. If the settings are incompatible, Ops rejects the change and keeps the original settings.
2. Editing the deployment environment directly cannot bypass database constraints. Server still checks compatibility at startup and refuses to start if the check fails. Enabling Embedding alone cannot add vector support to an existing managed database without vectors.
3. If the configuration has switched and the service then fails to start, the existing service controller attempts to restore the old settings when recovery conditions are met. The local operation result indicates whether recovery succeeded.

See [Desktop model settings](https://github.com/oceanbase/powercontext/pull/3082), [Local Ops preflight checks and service switching](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/ops/runtime.py), [Local model checks](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/ops/model_configuration.py), and [Vector compatibility requirements for managed databases](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md).

#### Responsibilities under unified management

- Desktop and Dashboard use Core to manage shared runtime parameters brought under management for Server, Runtime, Inference, ~~and Gateway~~.
- Once the parameters come under management, Desktop uses Core to change the Generation, Rerank, and Decision model selections. Model service endpoints, credentials, service ports, and startup options remain under local management.
- Local Ops currently handles model names, endpoints, and credentials together. After the transition, Ops runs preflight checks using model settings from the database and local connection settings. Switching or restoring the local environment file must leave managed parameters unchanged.
- Connections and personal preferences stay on the local machine. The `desktop` section is reserved for shared policies.
- New deployments can set initial values in `.env` with `config init`. Once management begins, edits made to the file by the wizard or local tools do not update managed parameters in the database. Subsequent changes go through Core.

### 11.6 Existing domain settings

The following settings retain their existing management mechanisms.

| Category | Management mechanism |
|---|---|
| Prompt | Artifact and immutable Revisions |
| Profile Policy | Profile Policy API for a Scope |
| Collection targets | Source management API |
| Scope associations and bindings | Existing Scope management |
| Roles and access permissions | Existing access control system |
| Artifact processing state | Existing domain persistence and Lease mechanisms |

The unified UI can provide links and status summaries to avoid duplicating storage and rules for applying changes.

See [Manage Prompts](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/manage-prompts.md) and [Use Profiles](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/use-profiles.md).

---

## 12. Upgrades, restarts, and maintenance migrations

**Server initializes the configuration tables at startup.** Database migrations for unified configuration management only create or change the table schema. At every startup, Server checks the revision record and the records for managed writable parameters to determine whether to initialize them or fill in gaps under Section 12.2. No separate import or export command or intermediate file is required.

### 12.1 New installations

1. **Prepare deployment settings.** Continue using `config init` offline to generate `.env` or inject settings directly through the deployment environment. The wizard needs no advance database connection.
2. **Initialize the database.** The first local startup can initialize an empty persistent SQLite or embedded SeekDB database. OceanBase retains its explicit `server db-migrate` maintenance procedure. When creating a vector database, follow the existing procedure to validate and register the Embedding Profile.
3. **Initialize the configuration tables.** After confirming that the tables are accessible and have the expected schema, Server determines the initial values from explicit startup settings and product defaults. It combines these values with deployment settings, runs the required startup checks, commits the initial values, and then initializes the components that depend on them.
See [Configuration wizard](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md) and [Database initialization and readiness checks](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md).

### 12.2 Upgrading from an older version

When the existing database requires migration, follow the established procedure to suspend writes and run an explicit upgrade. `server db-migrate` does not write initial values for managed writable parameters. After upgrading from a release without unified configuration management, the first Server startup initializes the configuration tables using the same rules as a new installation.

Subsequent upgrades of an initialized deployment preserve existing values and assignment flags. Server uses the current release's defaults for new product parameters and other missing records. Changes to product defaults never rewrite existing records automatically. If a release needs to update existing default assignments, it must explicitly identify the parameters and scopes and update only writable records with `is_explicit=false`, preserving explicit assignments.

**Preserve custom values when taking over existing settings.** During initial setup, the first release of unified configuration management must preserve the deployment values of all applicable parameters covered by this RFC. Any later release that brings other existing settings under management must define a compatibility policy before taking them over. It must never simply replace custom values with product defaults.

#### Rules for every Server startup

1. **Check the configuration tables.** Connect to the primary database and confirm that the tables are accessible and have the expected schema. Read the revision record in `pc_config_head` and the records for managed writable parameters from the same database snapshot. Report query failures as errors. A failed read never establishes that a record is missing.
2. **Determine parameter values.** Apply the current release's parameter definitions and scopes according to the table below. Preserve existing values and assignment flags. A record with a value of `null` counts as an existing record.
3. **Validate and commit.** Combine these values with the deployment settings. Validate proposed values and existing constraints on combinations under Section 7.3 and perform the startup checks that depend on these settings, including model, vector space, and processing ownership checks. Once validation succeeds, commit the parameter values, assignment flags, and configuration revision in one transaction. If another replica has already committed, read the committed configuration under Section 9.1 and validate it again. If validation or writing fails, leave this batch uncommitted and keep Server from becoming ready.
4. **Initialize components.** Each process initializes its components with the validated, committed configuration.

| Revision record | Records for managed writable parameters | Action | Configuration revision |
|---|---|---|---|
| Absent | None | Initialize using explicit startup settings with `is_explicit=true` where provided. Use current release defaults with `is_explicit=false` for the rest | Create together with all initial parameter records |
| Absent | Some or all present | Report a configuration storage error, refuse to start, and preserve existing records | Do not create |
| Present | Incomplete | Ignore startup settings for managed parameters. Fill only the missing records with the current release's defaults and set `is_explicit=false` | Advance once for the batch only if records were inserted |
| Present | Complete | Use stored values directly without writing to the tables | Unchanged |

The startup result lists the parameter name, scope, and assignment source for each newly created record. It excludes the raw environment and credentials.

#### Configuration sources for initial setup

| Scenario | Source used when first initializing the configuration tables |
|---|---|
| `server run` | For applicable parameters, startup options take precedence over the process environment, which takes precedence over the selected `.env` |
| Native personal service and local Ops | Use the protected file referenced by the service registration. Retain file identity checks and leave the original file unchanged |
| `db-migrate` | Command inputs serve only the existing maintenance procedure. They never supply initial values for the parameter table |
| Container or Kubernetes deployment without an environment file | Use the explicit settings the deployment system injects into the current Server process |
| ~~Gateway~~ | ~~The process's own environment inputs~~. ~~Export only Gateway parameters coming under Core management in this step~~ |
| Gateway | ~~Gateway exports from its own source.~~ Keep the existing independent configuration |
| SDK settings supplied directly by an application | Other processes cannot infer them from deployment files. No automatic import |

Initial setup follows the precedence rules and aliases of each startup entry point. Values written to a file by the wizard, entered manually, or injected by the deployment environment count as explicit settings. After initialization, these sources no longer supply values for managed writable parameters.

Initial setup and subsequent backfills leave the original file intact. Users need not register a personal service again just because old keys remain. Existing service registration requirements still apply to software upgrades and other deployment changes.

See [Personal service registration and updates](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md), [Configuration switching in local Ops](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/local-server-ops.md), and [Unified database migration contract](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1771-unified-database-migrations.md).

#### Examples of initial setup and subsequent backfills

Unless otherwise stated, these examples describe initial setup.

| Scenario | Result |
|---|---|
| `memory_max_workers` explicitly set to 8 | Write 8 to `max_workers` for `memory` |
| After initialization, `max_workers` for `memory` is 3 and startup settings specify `memory_max_workers=8` | Keep 3 and its existing assignment flag |
| After initialization, the `max_workers` record for `memory` is missing and startup settings specify `memory_max_workers=8` | Ignore 8 and write the current release's default with `is_explicit=false` |
| Aliases `artifact_processing_max_workers` and `artifact_processing_worker_timeout_seconds` | Map to `max_workers` and `worker_timeout_seconds` for `topic-memory` respectively. Other Families are unaffected |
| Old `memory_schedule_seconds` or alias `schedule_seconds` explicitly set to 60 | Write `memory_schedule_seconds=60` for Memory |
| Old Topic Memory or Experience scheduling interval explicitly set to a positive number | Preserve the original parameter name and interval for that Family |
| An interval explicitly set to `null` in a form recognized by the original entry point | Write `null` with `is_explicit=true` and disable automatic scheduling for that Family |
| Interval unspecified | Write the default `null` with `is_explicit=false`. Automatic scheduling for that Family is off by default |
| Explicit assignment to `profile_schedule_enabled`, `profile_cron`, or `profile_timezone` | Apply only to `profile`. Leave other Families unaffected |
| `profile_max_concurrency` explicitly set to 4, equal to the old default | Write 4 to `max_workers` for `profile` with `is_explicit=true` |
| After initialization, a release introduces a product parameter with a default of 1.5 | Write 1.5 with `is_explicit=false` |
| Startup settings specify only the Generation model | Write the full `generation_model` identifier and the default `null` for `rerank_model` and `decision_model`. Exclude endpoints and credentials |
| Existing managed vector database | Retain the existing Profile compatibility checks. Refuse to start on incompatibility and never overwrite the declaration with deployment inputs |
| Two background replicas attempt initial setup concurrently with Memory concurrency limits of 8 and 3 | If the replica specifying 3 commits the full set of initial values first, both replicas read 3 |
| Old and new names in the same source have conflicting values during initial setup | Follow the startup entry point's validation rules and require the ambiguity to be resolved first |

For the existing precedence rules, see [Server startup](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py#L848-L868), [Server configuration loading](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/configuration.py#L166-L217), [Database maintenance interface](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/database_migration.py#L185), [Configure the Server environment](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md), and [Runtime aliases](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L125-L151).

### 12.3 Routine restarts

After initialization, a routine restart reads only the settings still managed by deployment operators from the deployment environment. Server silently ignores old environment variables, file assignments, and aliases for managed writable parameters without validation or warnings. It fills gaps only with the current release's defaults.

For example, the environment still contains `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=0`. During initial setup, 0 fails validation. After initialization, Server ignores the variable. It keeps a stored value of 3 or inserts the current release's default if the record is missing.

Startup retains existing checks for storage readiness, vector space compatibility, and processing ownership. Processes read static parameters from the table to initialize resources. The API reads dynamic parameters per request, long-running background processes load and refresh settings under Section 8.3, and Workers receive dynamic business parameters at dispatch under Section 9.3.

For an initialized managed vector database, the stored Embedding Profile is authoritative. Server still checks that the vector index is compatible with the declaration. If an external application supplies a model, Server also compares that model's Profile with the declaration. Server refuses to start if the required declaration is missing or invalid, or if a compatibility check fails.

These checks cannot determine whether the remote service has changed the vector space it actually provides. Operators must ensure that the Embedding service each replica uses remains consistent with the existing vector space.

~~Gateway obtains the settings it needs from Core under Section 11.4.~~ Gateway starts independently and takes no part in Server configuration loading.

### 12.4 Which operations still require existing maintenance procedures?

This section defines the limits of the unified configuration API. **Importing legacy parameters changes only where settings are stored. It moves no data, changes no vector space, and transfers no ownership of accepted tasks.** The unified interface continues to reject changes that Server explicitly rejects today.

| Intended action | Handling under this proposal |
|---|---|
| Switch database backend or storage location | The parameter table cannot switch databases or move data. Use the existing deployment, backup, and recovery procedures |
| Change the Embedding model, Profile, or dimensions | Exclude from unified writes and preserve existing compatibility checks. A separate RFC will cover vector space switching and existing data |
| Switch between `global` and `dedicated` | Coordinate downtime and migrate processing state under existing requirements. Mixed-mode rolling operation remains unsupported |
| Change Artifact processing capabilities, bindings, or deployment identity | Honor admission and maintenance restrictions at the original entry point. Provide no setting to bypass them |

Changing only supported scheduling intervals, Worker concurrency, or timeouts leaves ownership unchanged and requires no processing mode migration.

See [Database migrations](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md), [Migrate Artifact background processing state](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/artifact-processing-migration.md), and [Configure vector search](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/configure-vector-search.md).

---

## 13. Failure handling and configuration recovery

The initial scope covers only failures that explicit rules can identify and that affect configuration reads, writes, or application.

| Failure | Handling |
|---|---|
| Unmanaged or unwritable parameter, invalid type or range, or incorrect scope | Reject the entire batch and identify the offending item |
| Resulting values or combinations violate existing constraints | Report the parameter, visible scope, and rule directly and reject the batch. For example, the two recall weights cannot both be zero |
| Transaction failure during a save | Roll back the parameter records and configuration revision together |
| Indeterminate commit result | Query the specified records again and check the current values before deciding whether to retry |
| Failed query, initialization, or backfill at startup | Report the error and keep Server from becoming ready. Recheck the revision and parameter records on the next startup |
| Required record missing or read failed during normal operation | Report an error without substituting defaults. Requests that depend on the read fail. The rules below apply to background refresh failures |
| Invalid combination discovered at runtime | Fail dependent operations explicitly without silently switching to defaults |
| Scheduling refresh failure | If the affected Supervisor still holds its Lease, it keeps the last usable rules and retries independently. If initial load or takeover fails, it pauses new work |
| Failed business parameter read before Worker dispatch | Preserve the task and wait for a retry. Never dispatch a Worker without required settings |
| A managed static parameter prevents startup | Stop the service and correct the setting through the offline interface in Section 13.2 |

The design includes no general mechanism for inferring conflicts. Complex changes that cannot be reliably checked in advance remain with the original modules. Existing storage, model, and processing ownership checks stay in force.

### 13.1 Reverting configuration changes

To revert a change, set a known good value on the original record again. This counts as an explicit assignment.

For example, a user changes a parameter from 10 to 20 and then sees unexpected behavior. The user can set the parameter back to 10.

This creates a new configuration revision.

For a static parameter, if the original change is still pending restart, restoring the desired value to the current effective value automatically clears the pending restart.

If some replicas have already loaded the new value, those replicas must complete the rollback according to the parameter's update behavior.

### 13.2 Recovering from startup failure

If a managed static parameter prevents Server startup, an administrator can stop the service, inspect settings through the proposed offline CLI maintenance interface, and use `config set` to restore a known good value. Validate again and start the service after correcting the setting.

The offline interface reuses local and database permissions for existing stopped-service maintenance. It follows the same parameter validation and revision rules as online changes. Storage readiness failures and incompatible vector spaces remain subject to existing maintenance requirements. Configuration recovery must leave existing domain data untouched.

This proposal adds no separate emergency diagnostic mode. A future design can address it if a concrete need arises.

---

## 14. Rollout plan

The four milestones follow development dependencies and can ship together. **The first release of unified configuration management must initialize all writable parameters covered by this RFC that need to retain their existing deployment values, including model selection.** Management transfers only when a parameter's read, write, upgrade, and application paths are ready. Live updates can ship in stages. Managed parameters remain `static` until they pass live update acceptance checks.

### Milestone 1 — Common parameter definitions and runtime queries

Establish the foundations for managing parameters.

**Deliverables**

- Common parameter definitions maintained in product code.
- Rules for parameter names, categories, scopes, and edit levels.
- Queries for runtime settings.
- Display of sources and defaults.
- Exclusion of credentials from the parameter catalog, queries, dry runs, and error messages.
- Read-only queries through the CLI and Dashboard.

**Acceptance criteria**

Users can see current runtime settings, what parameters mean, where their values come from, and how to change them through a single interface.

Verify access for users with observation permission only, administration permission only, and both. Return unknown when runtime evidence is unavailable. Preserve compatibility with existing service configuration behavior.

### Milestone 2 — Unified storage and configuration changes

Provide complete support for persisting and changing parameters.

**Deliverables**

- Parameter and version tables.
- Configuration queries and batch changes.
- Scope validation and independent reads and writes for each object.
- Dry runs, batch transactions, and configuration revision updates.
- At startup, Server checks the revision record and the records for managed writable parameters. It reads explicit startup settings for managed parameters only during initial setup.
- Concurrent initialization and backfills across replicas preserve existing records and advance the configuration revision only for actual writes.
- Pending restart information for static parameters.
- A configuration recovery interface for startup failures.

**Acceptance criteria**

Verify exact lookups, batch writes, isolation between Families, and routine restarts on persistent SQLite, embedded SeekDB, and OceanBase. Verify that invalid combinations reject the entire batch, the last successful commit wins when administrators edit the same record, and settings remain readable after Server identity rotation.

- Verify direct use of a wizard-generated `.env` and the native service's protected file, leaving the original files unchanged. Without an environment file, verify explicit settings injected by the deployment environment.
- Verify that database migration does not write the initial values of managed writable parameters. On new installations and upgrades from releases without unified management, verify that Server commits all initial parameters together with the revision record. Even without explicit inputs, Server must write all defaults. Check parameter names, scopes, and assignment sources. Credentials must stay out of the parameter table, migration plan, and startup result.
- Verify that Server refuses to start when managed writable parameter records exist without a revision record. It must neither reinitialize the configuration nor modify existing records.
- Verify the concurrency example in Section 5.3. Changing Memory concurrency or timeout must leave other Families unchanged. Attempts to set either at the Server level must reject the whole batch. Aliases affect only the corresponding Family.
- Verify the equal-value assignment example in Section 5.4. The first explicit assignment of the default value must advance the revision. A repeated submission must leave it unchanged. Default and explicit assignments remain distinguishable after restart. Upgrades preserve existing explicit assignments.
- Verify that after initialization Server fills records for new parameters and other gaps only with the current release's defaults. It must silently ignore environment variables, file assignments, and aliases for managed writable parameters even when their values are invalid. Existing records, including those with `null` values, must remain unchanged. The revision must stay unchanged when all records are present.
- Verify that concurrent replicas commit only one complete set of initial values. Concurrent backfills of the same missing record must insert it only once and advance the revision only once. A failed transaction must leave no partial writes and allow a retry on the next startup. A missing record during normal operation must raise an error without automatic backfill.
- Verify that concurrent updates cannot leave both recall weights at zero. Requests and tasks must always read a complete committed pair. Verify that save responses and the runtime queries in Section 8.4 are independent.

### Milestone 3 — Live updates for core parameters

Prioritize runtime parameters where live updates have clear benefits and a well-defined impact.

**Proposed initial parameters**

- Server-level full-text and vector recall weights, recall thresholds, and expansion rounds.
- Server-level context assembly limits.
- Independent Worker concurrency and timeouts for each Family.
- Scheduling intervals for Memory, Topic Memory, and Experience, plus the Profile scheduling toggle, Cron expression, and time zone.

Deliver request consistency, background revision polling, Worker dispatch, and failure recovery together. Include log levels in dynamic updates only after verifying reliable adjustment in all relevant processes.

**Acceptance criteria**

Dynamic parameters take effect without a restart. Focus verification on the following scenarios.

- Reject Scope-level recall weights and context assembly limits. Multi-Scope requests share Server limits. Explicit `fusion` takes precedence and single-channel behavior stays unchanged.
- In-flight requests and Workers retain their original values. New requests and newly dispatched real Workers use the latest applicable dynamic business parameters. Failed configuration reads neither lose tasks nor reset budgets.
- Verify that Families scheduled in seconds use positive numbers and `null` to enable and disable scheduling. The configuration record remains after scheduling is disabled. The Profile toggle affects only Profile, and Scope Policy still governs automatic admission.
- Verify idle polling, shared revision queries within a process, switching all rules together in `global` mode, and independent retries in `dedicated` mode. A Supervisor must recover from failure even if the database revision stops changing. Use OceanBase to verify separate API and background deployments, Lease takeover, and preservation of persisted progress.

### Milestone 4 — ~~Gateway,~~ Desktop and inference parameters

**Deliverables**

- ~~Gateway retrieves managed shared static parameters from Core at startup.~~
- Desktop and Dashboard share configuration query and modification capabilities. Keep the existing local Ops management path.
- Bring Generation, Rerank, and Decision model selection under unified management before the first release. Support read-only queries for the Embedding Profile and reuse the existing declaration on routine startup.
- Bring independent inference timeouts, batch sizes, and budgets under management individually. This proposal excludes management of model service endpoints and credentials, vector space migration, and replacement of model resources at runtime.

**Acceptance criteria**

- Use a real Core and the corresponding host to verify that each replica adopts the new model after restart and that Workers use the model loaded by the dispatching process. Cover both independent model selection and reuse of Generation for Rerank and Decision.
- Verify that Server loads model settings from the database and validates the combined configuration when the deployment environment supplies only connection details for those models. Local Ops preflight checks and configuration changes must leave managed parameters unchanged.
- When upgrading from a release without unified configuration management, verify that initial setup preserves model identifiers explicitly configured in the deployment. If processing capabilities are not declared explicitly, Server must infer them from these model settings and compare them with the stored declaration. Failed validation must leave initial values uncommitted.
- Verify that the unified interface displays the existing Embedding Profile as read-only. Local Ops must reject incompatible changes before switching. Server must refuse to start if the vector index or an externally supplied model is incompatible with the declaration.

~~Verify Gateway behavior when required settings are missing and verify the two-phase checks.~~

---

## 15. Design tradeoffs

This proposal draws on how OceanBase parameter management separates parameter definitions, persisted settings, and actual effective values. It simplifies that approach to fit current PowerContext deployments.

| Area | Choice | Rationale |
|---|---|---|
| Storage | One set of settings and a single revision record per managed primary database | Avoid dependence on a separate configuration service or an identifier subject to rotation |
| Categories | One `section` column | Simplify management and queries |
| Names | Flat, globally unique names | Simplify queries and user operations |
| Scope | One scope type per writable parameter, with exact lookup by `level`, `dimensions`, and `name` | Share Server settings across a deployment while keeping concurrency and timeouts independent for each Family |
| Per-instance configuration | Unavailable through this interface | Simplify configuration across replicas |
| Reads | API reads per request. Background processes refresh scheduling rules by revision and read required dynamic business parameters at dispatch | Supervisors share revision queries and check progress independently. Workers never poll |
| History | No separate history table for now | Limit the complexity of storage and recovery |
| Sensitive credentials | Excluded entirely from unified management | Reuse existing deployment and local credential paths |
| Live updates | Enable one parameter at a time | Manage resource lifecycles and operational risks |
| Domain settings | Reuse existing domain management mechanisms | Preserve existing version and permission contracts |

### 15.1 Why keep a version table for background processes?

Settings change infrequently, but background scheduling processes need to keep checking. Consider one process responsible for 24 scheduling records. It checks every 5 seconds, detects one change per day, and needs just one extra query to refresh. The table compares only periodic checks and scheduling rule refreshes. It excludes startup, takeover, failure retries, and reads of business parameters during actual dispatch.

| Approach | Read per check without changes | Daily queries | Records returned per day |
|---|---|---:|---|
| A. Read `pc_config_head` first | 1 revision record | 17,281 | 17,280 revision records plus 24 scheduling records |
| B. Read scheduling parameters directly | 24 scheduling records | 17,280 | 414,720 scheduling records |

**The design adopts approach A.** Both approaches have the same regular polling frequency. A reduces the volume of data usually returned and parsed at the cost of one extra read per change and maintaining the revision in the write transaction. The difference in record counts cannot be translated directly into a latency improvement.

A local comparison used persistent databases and simulated configuration tables with 100,000 unrelated Scope records and 24 scheduling parameters. Each database was closed and reopened after the writes, with normal caching enabled. Each approach used 4 staggered tasks querying every 5 seconds, collecting 48 samples per approach on each backend.

| Single read with no configuration change | Median latency for A | Median latency for B |
|---|---:|---:|
| Persistent SQLite | 2.85 ms | 3.37 ms |
| embedded SeekDB | 5.19 ms | 6.22 ms |

A had lower median latency on both backends, with no consistent advantage in tail latency. For example, SQLite P95 was 11.37 ms for A and 9.29 ms for B. This small sample illustrates the tradeoff only. It does not cover cold caches, a real OceanBase cluster, or concurrent production workloads. Actual overhead still needs verification under the deployment's connection and storage conditions. The test used simulated tables. It was not rerun with the three-column unique key in this proposal.

### 15.2 Why does the API query the table directly?

The API reads dynamic parameters in a batch only when an operation needs them. Cost scales with the number of requests that actually use those parameters. Direct reads make it easier to give new requests consistent results after a commit and avoid in-process cache invalidation and synchronization across replicas. The tradeoff is dependence on database availability. If deployments show significant overhead, use measurements to evaluate caching.

---

## 16. Summary

Unified configuration management in PowerContext establishes three paths.

**The environment manages deployment settings.**

Database connections, listeners, process roles, sensitive credentials, and settings that require maintenance migrations remain under protected deployment environments and maintenance procedures. Gateway retains its independent configuration management.

**The parameter table manages system runtime parameters.**

All parameters brought under management share naming rules and a single interface for changes. Each takes its value independently at the scope in its definition. A save confirms the commit result. A query for a specific parameter verifies runtime behavior. Parameters that support live updates take effect online. Relevant processes load changes to static parameters on restart.

**The owning domain modules manage their settings.**

Prompts, Profile Policy, collection targets, and access control retain their existing persistence, permission, and version mechanisms.

Each managed Server primary database adds only two configuration tables. The API reads per request. Background scheduling processes share one revision check among the Supervisors in each process, and each Supervisor applies rules independently. New Workers receive the business parameters they need at dispatch. Initially, recall weights are available only at the Server level. Changes to models and vector spaces remain subject to existing compatibility constraints.
