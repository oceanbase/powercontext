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

Administrators can use one interface to see where a setting comes from, which processes a change affects, and when the new value takes effect. For example, one save can change the deployment-wide vector recall weight along with Memory background concurrency and model usage queue capacity for `server-a`. New hybrid searches that use the default weights and newly dispatched tasks that need them read the new weight. Scheduling processes using `server-a` apply the new concurrency limit after a refresh. The new queue capacity takes effect when the relevant processes restart.

The design makes the following choices.

| Area | Decision |
|---|---|
| Parameter definitions | Product code defines each parameter's name, type, default, scope, and how changes take effect |
| Storage | Each managed primary database stores one shared configuration and separate instance configurations identified by `config_id`. The parameter table stores values, and the version table holds one revision record per configuration |
| Management | Core provides one interface for the CLI, Dashboard, and Desktop |
| Naming | Flat, globally unique names. Each Artifact Family keeps its existing parameter names |
| Classification | A separate `section` column identifies the owning module |
| Scope | The whole deployment shares `global` settings. Each `config_id` has independent `server` settings. Each writable parameter has exactly one scope, with no inheritance or overrides |
| Update behavior | `dynamic`, `static`, `readonly` |
| Reads | The API reads the table per request. The scheduling process checks the version once for all Supervisors, which apply their rules independently. New Workers receive the applicable dynamic business settings at dispatch |
| Sensitive information | Processes read it as needed from existing protected sources. The unified interface never accepts, stores, or displays it |
| Compatibility | The shared configuration and each instance configuration initialize independently. Each uses explicit settings on first initialization and product defaults for the rest. Subsequent startups ignore the corresponding deployment inputs, preserve existing records, and fill gaps with the current release's defaults |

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
                        └─ pc_config_head        Revisions for the shared and individual instance configurations
                                     │
          ┌──────────────────────────┼──────────────────────────────┐
          ▼                          ▼                              ▼
API reads dynamic values    Scheduler checks the version    Processes read static values
per request                 and refreshes settings          at startup
                                     ▼
                       Read task settings at dispatch and pass them to the Worker
```

~~Gateway fetches the parameters Core allows it to receive at startup.~~

Core manages configuration. Each module decides when it can safely adopt a new value. Server and background processes access the existing database directly. Desktop and Dashboard read and write shared and instance settings through Core. Gateway retains its independent configuration as described in Section 11.4.

Processes continue to read startup parameters and required credentials from the original deployment environment. Credentials stay outside the management path shown above. Existing domain APIs continue to handle domain settings. The design requires no separate configuration service or other external service.

### 3.2 Storage responsibilities

Settings fall into four categories based on who manages them.

| Category | Authoritative storage | Examples | Where to make changes |
|---|---|---|---|
| Startup and deployment settings | Environment variables, `.env` | Database connection, listen address, process role, instance configuration identifier `config_id` | Deployment environment, local Ops |
| Centrally managed parameters | Parameter table | Recall weights, background concurrency, queue capacity | Core configuration API |
| Sensitive settings | Protected `.env`, environment variables, Secrets | API keys, tokens, signing keys | Deployment environment, protected local management interface |
| Domain settings | Existing domain tables | Prompts, Profile Policy, collection targets | Respective domain APIs |

The parameter table can also mirror shared, non-sensitive read-only settings so users can query them in one place.

Mirrors serve only for display and consistency checks. The deployment environment remains authoritative.

### 3.3 How `.env` and the database interact

Each parameter transfers to unified management once, when it is onboarded. At every startup, the process reads `config_id` from the deployment environment, using `default` if omitted. This identifier selects the instance configuration for the process. The unified configuration API cannot change it. The examples below show how each parameter works after onboarding.

| Parameter | Authoritative source | Behavior in the unified interface |
|---|---|---|
| Database backend type | Deployment settings | Can show shared read-only information. Connection strings stay out of the parameter table |
| HTTP port | Deployment settings or local Ops | Shows only the current process's runtime value |
| Log level, recall weights, Worker concurrency | Parameter table | Editable at the scope in the parameter definition |
| Model usage queue capacity | Parameter table | Waits for the relevant processes to restart after a save |
| Generation, Rerank, and Decision model selection | Parameter table | The proposal stores full model identifiers separately for each `config_id` and treats them as `static`, subject to the compatibility requirements in Section 11.3 |
| Embedding Profile | `pc_server_storage_profile.embedding_profile` in the managed vector database | Read-only in the unified interface. Server reuses the existing declaration at startup |
| Model service endpoints and credentials | Deployment environment or protected local settings | The unified interface does not import, display, or modify them |

**Server checks separately whether the shared configuration and the instance configuration for the current `config_id` need initial setup.** Only when initializing a configuration for the first time does Server read its managed writable parameters from startup settings. From then on, Server ignores the corresponding environment variables, file assignments, and aliases without validating old values or issuing warnings. It fills missing records only with the current release's defaults.

For example, if an administrator has changed Memory concurrency for `server-a` to 3 in the database, a restart ignores `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=8` in the file. On its first startup, `server-b` can still initialize concurrency from its own explicit setting.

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
| `level` | Scope of a writable parameter, defined by the product as `global` or `server`. See Section 5.1 |
| Management responsibility | Managed in the parameter table or displayed read-only from deployment settings or a declaration in the managed database |
| Legacy names and applicable versions | Recognize aliases in startup settings when first initializing the configuration that contains this parameter |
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
| `memory_max_workers`, `profile_max_workers`, and others | runtime | Background Worker concurrency limit for each Family |
| `profile_schedule_enabled` | runtime | Enables or disables automatic scheduling for Profile only. Off by default |
| `memory_schedule_seconds`, `topic_memory_schedule_seconds`, `experience_schedule_seconds` | runtime | Scheduling interval in seconds for the corresponding Family. A value of `null` disables automatic scheduling |
| `profile_cron`, `profile_timezone` | runtime | Schedule and time zone for Profile |
| `memory_worker_timeout_seconds`, `profile_worker_timeout_seconds`, and others | runtime | Worker execution timeout for each Family |
| `model_usage_queue_capacity` | runtime | Model usage queue capacity |
| `generation_model`, `rerank_model`, `decision_model` | inference | Models used for generation, reranking, and decisions, respectively |
| `embedding_profile` | inference | Read-only vector space declaration recorded in the managed vector database |
| `generation_timeout_seconds` | inference | Generation request timeout |
| ~~`gateway_max_concurrent`~~ | ~~gateway~~ | ~~Gateway concurrency limit~~ |

Parameter names contain no hierarchical paths. Each Artifact Family keeps its distinct Runtime parameter names. For example, `memory_max_workers` and `profile_max_workers` control the concurrency limits for Memory and Profile, respectively.

Use these names directly to query and change settings without selecting a Family separately. Existing compatibility rules resolve legacy names only during initial setup, as described in Section 12.2.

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

`section` identifies the module that owns a parameter. `level` identifies which Servers it applies to. For example, `logging_level` belongs to the Server module and can vary by instance. `recall_vector_weight` belongs to the Runtime module and is shared across the deployment.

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

**The two configuration scopes are `global` and `server`.** The parameter definition determines `level`. Each writable parameter has exactly one scope, with no inheritance or overrides across scopes.

| `level` | Example `config_id` | Applies to |
|---|---|---|
| `global` | — | All Servers connected to the same primary database share one value |
| `server` | `server-a` | Servers using the same `config_id` share one value. Different identifiers have independent values |

For example, `recall_vector_weight` has one value across the deployment. Administrators can set `memory_max_workers` to 3 for `server-a` and 8 for `server-b`. Both Servers use the same default recall weights when no fusion strategy is specified. Each background process limits Memory concurrency according to its selected configuration.

Omit `config_id` for `global` parameters, shown here with a dash (—). Every `server` parameter belongs to a specific `config_id`. The `global` configuration scope is independent of the `global` and `dedicated` background processing modes.

#### Instance configuration identifier `config_id`

This proposal adds an optional deployment setting, `POWERCONTEXT_SERVER_CONFIG_ID`. Set it through an environment variable or `.env` using the existing precedence rules for the startup entry point. It identifies an instance configuration that multiple processes can share within the same primary database. Assign stable identifiers according to deployment needs. Server never infers them from hostnames, process roles, or parameter values. Servers with the `all`, `api`, and `background` roles select configurations the same way.

| Deployment need | Startup settings | Instance configuration |
|---|---|---|
| Use one configuration | All omit the identifier | All share `default` |
| Configure each Server independently | Specify `server-a` and `server-b` respectively | Each reads and writes its own records |
| Share settings among similar replicas | Two replicas specify `high-spec` and the rest specify `standard` | Replicas share settings within each group. The groups are independent |

If the identifier is omitted, Server selects `default`, just as it would if the operator explicitly specified `default`. Other identifiers do not inherit values from `default`. Identifiers use exact, case-sensitive matching. An explicitly empty value is invalid.

Reuse the same identifier when restarting or replacing an instance. After a change of identifier, the next startup uses its existing configuration or initializes a new one on first use. This leaves the previous configuration in place without copying, renaming, or deleting it. Removing an explicit identifier switches the instance to `default`.

Replicas connected to the same primary database share a [persistent Server identity](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/identity.py#L42-L52). Each process generates its own [telemetry identifier](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/telemetry.py#L24-L28). Neither selects an instance configuration. `config_id` plays no part in authentication, authorization, or Lease elections.

### 5.2 Examples of parameter scopes

A request may read the primary Scope and several referenced Scopes. Recall weights, recall thresholds, and context assembly limits apply across the deployment. All Scopes in a request use the same settings.

The table shows representative parameter scopes. Each parameter's `level` definition determines its scope. Chapters 11 and 14 cover onboarding and rollout.

| Parameter | `global` (deployment-wide) | `server` (per `config_id`) |
|---|:---:|:---:|
| `logging_level` | — | ✓ |
| `recall_fts_weight` | ✓ | — |
| `recall_vector_weight` | ✓ | — |
| Recall thresholds and expansion rounds | ✓ | — |
| `context_assembly_max_entries` | ✓ | — |
| `memory_max_workers`, `topic_memory_max_workers`, `profile_max_workers`, and others | — | ✓ |
| `profile_schedule_enabled` | ✓ | — |
| `memory_schedule_seconds`, `topic_memory_schedule_seconds`, `experience_schedule_seconds` | ✓ | — |
| `profile_cron`, `profile_timezone` | ✓ | — |
| `memory_worker_timeout_seconds`, `topic_memory_worker_timeout_seconds`, `profile_worker_timeout_seconds`, and others | — | Candidate |
| `model_usage_queue_capacity`, `generation_concurrency` | — | ✓ |
| `generation_model`, `rerank_model`, `decision_model` | — | Candidate |
| ~~`gateway_max_concurrent`~~ | ~~✓~~ | ~~—~~ |

“Candidate” marks a proposed scope that must pass the compatibility checks in Chapter 14. Existing management paths remain in place until those checks pass. A submitted scope that conflicts with a parameter definition causes the entire batch to fail.

Parameters for the same Family can have different scopes. For example, the deployment shares `memory_schedule_seconds` so that the processing interval stays the same after a Lease transfer. Each instance configuration sets `memory_max_workers` to match the host's capacity. Worker concurrency must be a positive integer and timeouts must be positive numbers.

### 5.3 Reading and writing by scope

An administrator changes `memory_max_workers` for `server-a` from 1 to 3. All replicas using `server-a` share the new value. The same parameter for `server-b` and all other parameters for `server-a` retain their values.

| name | level | config_id | Before | After |
|---|---|---|---:|---:|
| `recall_vector_weight` | `global` | — | 1.5 | 1.5 |
| `memory_max_workers` | `server` | `server-a` | 1 | 3 |
| `memory_max_workers` | `server` | `server-b` | 8 | 8 |
| `topic_memory_max_workers` | `server` | `server-a` | 10 | 10 |
| `profile_max_workers` | `server` | `server-a` | 4 | 4 |

To adjust concurrency limits across instance configurations or Families, specify the parameter name, `config_id`, and value for each change in one submission under the batch rules in Section 7.3. New identifiers do not inherit values from other instance configurations.

### 5.4 Default and explicit assignments

`is_explicit` records the source of the assignment so queries and upgrades can distinguish default assignments from explicit ones. In both cases the desired value comes from the record's `value`.

| Assignment | `is_explicit` | How it is determined |
|---|---|---|
| Default assignment | `false` | No explicit value was provided when the configuration was first initialized, or a missing record was later filled with the current release's default |
| Explicit assignment | `true` | The user provided an explicit value when the configuration was first initialized, or an administrator set the value through the unified interface |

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

**Each managed primary database stores one shared configuration for the deployment and one instance configuration per initialized `config_id`.** At runtime, each Server uses only the shared configuration and the instance configuration it selected.

| Table | Responsibility |
|---|---|
| `pc_config_parameters` | Stores writable parameter values and assignment flags by scope, plus mirrors of shared read-only settings |
| `pc_config_head` | Holds one shared revision record and one instance revision record per initialized `config_id`. Server checks initialization status at startup, and background processes detect changes at runtime |

Neither table uses `deployment_id`. Access control uses `access.deployment_id` to identify resources for authorization. The persisted `server_id` identifies the Server. Neither participates in configuration lookups. After a Server identity rotation through the existing maintenance procedure, the configuration in the primary database remains available. Access control always performs its own identity and permission checks.

The design reuses managed storage in persistent SQLite, embedded SeekDB, and OceanBase. Temporary in-memory databases offer no persistence guarantee across restarts.

See [Deployment identifiers in access control](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/configuration.md), [Persisted Server identity](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/identity.py), and [Identity rotation interface](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py).

### 6.1 Parameter table `pc_config_parameters`

| Field | Description |
|---|---|
| `name` | Globally unique parameter name |
| `section` | Owning module |
| `level` | Scope defined for this parameter, either `global` or `server` |
| `config_id` | Instance configuration identifier for a `server` parameter. Does not apply to `global` parameters |
| `value` | Configured value for this object or a read-only mirror value approved for display |
| `is_explicit` | Boolean indicating an explicit assignment. Does not apply to read-only mirrors |
| `data_type` | Parameter type |
| `edit_level` | Parameter edit level |
| `updated_at` | Time of the last update |
| `updated_by` | Who last updated the record |

The parameter table has a composite unique key on `level`, `config_id`, and `name`. Each `global` parameter has one record in the primary database. Each `server` parameter has one record per initialized `config_id`.

Both tables store an empty string in `config_id` for `global` records to prevent duplicate records caused by missing identifiers. The management interface omits this field when writing `global` parameters and displays a dash (—) in query results. A `server` record requires a nonempty identifier. The same rules apply to `default` as to any other instance identifier.

Writes check that `level` matches the parameter definition. Identifiers use exact, case-sensitive matching for `config_id`. Writes reject identifiers that exceed the length limit without truncating them.

**Querying settings**

To read Memory concurrency for `server-a`, look up the record identified by `server`, `server-a`, and `memory_max_workers`. To read all managed parameters for that instance, retrieve the `global` records and the `server` records with `config_id=server-a`. The two sets have distinct parameter names, so no precedence rules are needed.

To compare the same parameter across instances, filter by `name`. Filtering by parameter name uses different query conditions from an exact lookup by composite key. Verify the query plans and exact identifier comparisons on all three backends before onboarding.

**Example parameter table**

| name | section | level | config_id | value | is_explicit | edit_level |
|---|---|---|---|---|---|---|
| `logging_level` | server | server | `server-a` | INFO | false | static |
| `recall_fts_weight` | runtime | global | — | 1.0 | false | dynamic |
| `recall_vector_weight` | runtime | global | — | 1.5 | true | dynamic |
| `memory_max_workers` | runtime | server | `server-a` | 3 | true | dynamic |
| `memory_max_workers` | runtime | server | `server-b` | 8 | true | dynamic |
| `topic_memory_max_workers` | runtime | server | `server-a` | 10 | false | dynamic |
| `profile_max_workers` | runtime | server | `server-a` | 4 | false | dynamic |
| `model_usage_queue_capacity` | runtime | server | `server-a` | 512 | true | static |
| `processing_mode` | runtime | global | — | global | — | readonly |

The concurrency records show the result of the change in Section 5.3. The `dynamic` designation depends on passing the live update acceptance checks in Chapter 14.

The type, category, scope, and edit level in the parameter table come from the definitions in code. Callers specify the parameter, scope, and value under Section 7.3. The system determines `is_explicit`. At startup, Server initializes the configuration tables or fills in missing records for writable parameters as described in Chapter 12. During normal operation, a missing required record raises a configuration error. Components neither create the missing record nor fall back to defaults in code.

### 6.2 Version table `pc_config_head`

The version table has a composite unique key on `level` and `config_id`. All `global` parameters share one revision record. The `server` parameters for each `config_id` share one revision record. Families need no separate revisions.

| `level` | `config_id` | Example `revision` |
|---|---|---:|
| `global` | — | 10 |
| `server` | `server-a` | 4 |
| `server` | `server-b` | 7 |

When initializing a configuration for the first time, Server creates its revision record and all its managed writable parameter records in one transaction. The presence of a revision record means that configuration has been initialized. Missing individual parameter records never trigger reinitialization. Section 12.2 describes how to handle missing records.

| Field | Description |
|---|---|
| `level` | `global` or `server`, as in the parameter table |
| `config_id` | Same meaning and value rules as in Section 6.1 |
| `revision` | Current committed revision of this configuration. Revision numbers are never compared across configurations |
| `updated_at` | Time of the last update |

All Supervisors in a background process share one query that reads the shared revision and the instance revision for the current `config_id`. Each Supervisor independently tracks the revisions it has successfully applied. Administrators need not supply revision numbers when submitting changes. The numbers do not indicate whether all components have applied the changes.

- The same transaction saves parameter values, `is_explicit`, and the configuration revision. Even if the value stays the same, the first explicit assignment switches the flag from `false` to `true` and advances the revision.
- A batch commits in one transaction. Each configuration that actually changes advances by one revision. For example, changing the deployment's recall weights and two parameters for `server-a` advances the shared revision from 10 to 11 and the revision for `server-a` from 4 to 5. The revision for `server-b` stays at 7. Resubmitting identical values and flags, dry runs, failed validation, and transaction rollbacks leave revisions unchanged.

### 6.3 Read-only parameter mirrors

Shared, non-sensitive read-only parameters can be written to the parameter table for a consolidated view.

- Database backend type.
- Artifact processing mode.
- Declared processing capabilities.

Deployment initialization or a controlled maintenance procedure updates read-only mirrors. During routine startup, replicas check for consistency and report any conflict so that a replica starting later cannot overwrite existing deployment information.

The current process supplies its port, listen address, process role, and selected `config_id`. These local properties have no configuration records of their own. A `config_id` in the primary database indicates only that the corresponding configuration has been initialized. It cannot tell users which processes are online.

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

The management API supports filtering by module, parameter name, `level`, and `config_id`. Users can list initialized instance configurations. The management interface can modify only existing records. It cannot create identifiers or change the identifier a process selects.

When listing a `server` parameter by name across instance configurations, callers may omit `config_id`. To check the effective value of an instance parameter or change its value, callers must specify `config_id` explicitly, including `default`. Omit `config_id` when querying or changing an individual `global` parameter. These conditions determine the target of a management request regardless of which API replica handles it.

The CLI commands `config show --live` and `config set` share this contract with Dashboard and Desktop. The existing `config show --env-file` and `config validate --env-file` commands continue to operate on files.

### 7.2 Querying settings

The list shows each parameter's name, scope, instance configuration identifier, and value. Queries for a specific record include runtime information subject to the permissions in Section 7.4 and the rules in Section 8.4.

| Query | Filters | Example result |
|---|---|---|
| View deployment-wide settings | `level=global` | Shared parameters such as `recall_vector_weight` |
| View instance settings for `server-a` | `level=server`, `config_id=server-a` | Log level and concurrency limits for `server-a` |
| Compare Memory concurrency across instance configurations | `name=memory_max_workers` | 3 for `server-a` and 8 for `server-b` |

Query results include the following fields.

| Field | Meaning |
|---|---|
| `name` | Parameter name |
| `section` | Owning module |
| `default_value` | Product default for the parameter and applicable object in the current release, for reference only |
| `desired_value` | Desired value for the object, taken from its configuration record |
| `effective_value` | Verifiable runtime value when querying a specific parameter, marked unknown if it cannot be confirmed |
| `source` | Default assignment, explicit assignment, read-only deployment information, or a declaration in the managed database |
| `level` | Parameter scope, either `global` or `server` |
| `config_id` | Instance configuration identifier. Does not apply to `global` parameters |
| `edit_level` | Edit level |
| `pending_restart` | For a static parameter, assess the need for a restart only when the actual value can be verified |
| `revision` | Revision of the shared or instance configuration containing this record. Callers need not send it back when saving |

The following example shows what a user with observation permission sees after the three changes in Section 7.3 have been committed. The deployment shares the vector recall weight. The queries for Memory concurrency and queue capacity target `server-a`. All replicas in the example use that identifier.

| Parameter | Default | Desired value | Verifiable runtime value | Observation scope | Interpretation |
|---|---:|---:|---:|---|---|
| Vector recall weight | 1.0 | 1.5 | 1.5 | New hybrid searches using deployment-wide weights | New operations read on demand |
| Memory Worker concurrency | 1 | 3 | 1 | Scheduling process whose state is available | Still dispatching with a limit of 1 |
| Model usage queue capacity | 256 | 512 | 256 | Current process | Pending restart |
| Model usage queue capacity | 256 | 512 | Unknown | Other replicas whose state is unavailable | Cannot determine whether a restart is pending |

For writable parameters, `source` comes from the record's `is_explicit` flag. For example, when the desired value and product default for Profile concurrency are both 4, the query still distinguishes a default assignment from an explicit one.

Each runtime value must identify the actual process or component. Even two processes using the same `config_id` may apply changes at different times. Mark runtime values for other processes as unknown when they cannot be verified.

### 7.3 Changing settings

One submission can change parameters in different scopes. The table shows the three changes from Section 7.2. The parameter definition determines the scope. Submitting a different `level` cannot change it. A dash (—) means the caller omits `config_id`.

| name | level | config_id | value |
|---|---|---|---:|
| `recall_vector_weight` | `global` | — | 1.5 |
| `memory_max_workers` | `server` | `server-a` | 3 |
| `model_usage_queue_capacity` | `server` | `server-a` | 512 |

1. Check permissions, onboarding status, writability, type, and value range. The submitted `level` must match the parameter definition. Omit `config_id` for `global` parameters and specify an initialized `config_id` for `server` parameters. Reject duplicate assignments to the same record within a batch.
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
| Query parameter definitions approved for disclosure, scopes, `config_id`, current settings, sources, and desired values | `server.observe` or `server.admin` |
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

At startup, Server initializes or fills gaps in the shared configuration and the instance configuration selected by this process under Chapter 12. Business operations read the unique record specified by each parameter definition. Callers cannot select another `config_id`. If a required record is missing or a read fails at runtime, report an error. Never substitute values from another scope or identifier, product defaults, or old environment variables.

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
2. **Revision check.** The background process periodically reads the shared revision and the instance revision for its current `config_id` in one query. Each Supervisor compares both numbers with the last pair it applied successfully. If both are unchanged, it keeps its current rules. A change confined to another `config_id` requires no refresh in this process.
3. **Reload.** If either revision changes, read the full set of applicable rules and both revision numbers from the same database snapshot.
4. **Switch or retry.** After validation, the Supervisor switches the entire set before its next work cycle. It records both revision numbers together only after a successful switch or confirmation that the rules have not changed. If a read fails, a revision record is missing, or the switch fails, the Supervisor keeps the last revisions it applied successfully and retries independently at the next check.

**Refreshing rules affects only subsequent scheduling decisions.** It must preserve queues, in-flight tasks, retry counts and delays, remaining budgets, and processing progress. PC's existing [processing binding replacement procedure](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/artifact_processing.py#L890-L920) terminates in-flight Workers, so it cannot be used directly for rule refreshes.

If a refresh fails, a Supervisor that retains processing ownership may continue with the last rules it loaded successfully. Without usable rules, it suspends admission and dispatch of new tasks. On losing ownership it stops the relevant work under Section 9.4.

Configuration checks run independently of business scheduling. Each background process checks the revision periodically even while idle. The check itself never triggers a business scan. This adds idle revision queries to [the current SQLite scheduling behavior](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1515_artifact_processing_supervisor.md#L464-L474). Section 15.1 covers the interval and overhead.

### 8.4 What can Server verify when queried about a specific parameter?

A successful save returns only the commit result and desired values. For a query about a specific parameter, Server reports the following information based on how components actually use it.

| Edit level | What the query can verify | Example |
|---|---|---|
| `dynamic` | The value a new operation will read or the value a specific component currently uses | New searches using deployment-wide weights can read the new value while a Supervisor may still dispatch under the previous concurrency limit until it refreshes |
| `static` | The value a specified process actually uses and whether it needs a restart | A queue has capacity 256 and a desired capacity of 512. The process needs a restart |
| `readonly` | Deployment information the original management interface permits disclosing | Database backend type |

In-flight operations keep the values they already obtained. A process's runtime value describes only that process. If the specified component's runtime value cannot be verified, the query marks it as unknown.

---

## 9. Consistency across processes and replicas

### 9.1 Configuration synchronization

**Replicas connected to the same primary database share the `global` configuration. Replicas using the same `config_id` also share the same `server` configuration.** Each process applies new values independently as described in Chapter 8.

SQLite and embedded SeekDB use a single host with the `all` role. The same Server process handles API requests and background scheduling. OceanBase also supports separate `api` and `background` processes. Splitting these responsibilities across processes leaves parameter scopes unchanged. Process roles are independent of the `global` and `dedicated` scheduling modes.

When multiple replicas start concurrently, only one can commit the full set of initial values for each configuration. Database transactions and uniqueness constraints prevent duplicate initialization. If another replica commits first, the current replica reads and validates the committed values again. If only the shared configuration has been initialized, the replica still needs to initialize its selected instance configuration.

For example, two `all` replicas select `server-a` and `server-b` and set `memory_max_workers` to 3 and 8, respectively. The replicas keep 3 and 8 respectively, regardless of which commits the shared configuration first. If both use `default`, both use the instance configuration that was successfully committed first.

Concurrent backfills for the same configuration preserve existing records and advance the revision only once for the same backfill. Subsequent changes go through the unified management interface.

**TODO　Verify upgrade inputs for deployments with separate processes.** When API and Background use different identifiers, each initializes its own instance parameters. Determine which deployment-wide parameters might be explicitly set on only one side. If the other side commits shared defaults first, the replica starting later will not automatically add its explicit settings.

For example, an administrator changes Runtime's global recall weights once. After the commit, new hybrid searches using default weights read the new values from the primary database regardless of which API replica handles the request. Background processes read the same settings when dispatching tasks that need the weights and pass them to Workers. In-flight requests and tasks keep the values they already obtained.

For example, once per-instance model selection is available, changing the Generation model for `server-a` affects only processes using that configuration. Each API and background process using the model adopts it after restarting and passing validation. During a rolling restart, even replicas with the same identifier may use different models. Model selections for other `config_id` values remain unchanged.

Dashboard and Desktop submit changes through Core and query individual parameters as needed to check what has taken effect. ~~Gateway reads approved shared parameters from Core at startup and applies changes on restart.~~ Gateway retains its own deployment settings (Section 11.4).

### 9.2 Configuration revision and effective values

Each Supervisor tracks the two revision numbers it has successfully applied only while it holds the current Lease. The examples use `(shared revision, instance revision)`. The API keeps no dynamic configuration revisions across requests. Static parameters still require comparing the values each process actually uses with its corresponding desired values.

In the example from Section 6.2, the revisions for `server-a` change from `(10, 4)` to `(11, 5)` and those for `server-b` from `(10, 7)` to `(11, 7)`. New requests on both replicas can use the new weights. Only the queue capacity setting for `server-a` changes. In `dedicated` mode, the Supervisors for `server-a` might be in the following states.

| Supervisor | Last successfully applied scheduling revision | Next cycle |
|---|---:|---|
| Memory | `(11, 5)` | Continue dispatching under the new concurrency limit |
| Profile | `(11, 5)` | The rules are unchanged. Continue checking on the original schedule |
| Topic Memory | `(10, 4)` | Refresh failed. Keep the old rules and retry at the next check |

In `global` background processing mode, one Supervisor manages all bindings. It switches the entire set of scheduling rules together or retains all the old values. Neither mode requires a database revision record for each Family.

Queries use runtime information already available from the components themselves. The design adds no instance status table. When a query cannot verify the state of a separate background process or another replica, it marks the runtime value as unknown. It never infers that value from the configuration revision.

### 9.3 Worker consistency

A newly dispatched Worker may retrieve historical candidates for Topic Memory or run other tasks that depend on the recall policy. Updating the API request path alone could leave background work using weights fixed at startup.

| Required settings | Value used at dispatch |
|---|---|
| Scheduling limits and Worker timeouts | Instance parameters applied by the dispatching process's Supervisor. For example, Memory concurrency comes from `memory_max_workers` for the current `config_id` |
| Dynamic business parameters such as recall weights | The scheduling process reads the applicable committed values from the primary database in one batch at dispatch according to the task's needs. Recall weights come only from the `global` configuration |
| Static parameters such as queue capacity and model selection | The values actually in use by the dispatching process. Values pending restart cannot be used early. Workers never select a `config_id` or initialize configurations themselves |

In the example from Section 7.2, a new Topic Memory task that needs default hybrid search uses a vector weight of 1.5 if it reads that new value at dispatch. It need not wait for the next scheduling revision check. Previously dispatched tasks keep their original values. Even if scheduling rules are temporarily behind, the process cannot substitute old startup settings for the dynamic business parameters needed by this task.

The Worker keeps its settings stable throughout that execution. Retries, recovery, and takeover across processes must first honor persisted inputs, budgets, progress, and task commitments. Only dynamic parameters left open by the task contract are read again at redispatch. A failed read or validation suspends dispatch and preserves the task and its existing budget. The failed read does not count as a Worker execution.

See [Topic Memory background processing](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/topic_memory_processing.py) and [Search fusion rules](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/persistence/topic_memory.py).

### 9.4 Leases and processing ownership

Both `global` and `dedicated` background processing modes reuse the existing Lease and ownership checks. Changing a scheduling interval, concurrency limit, or timeout does not reassign a Lease.

On failover, the new owner verifies ownership, loads the shared scheduling rules and its own selected instance configuration, and resumes scheduling from persisted progress. For example, Memory concurrency is 8 for `server-b` and 3 for `server-a`. When `server-a` takes over, it uses 3 for new dispatches and preserves accepted tasks and remaining budgets under Section 9.3.

`config_id` leaves the scope of Lease contention unchanged. The Lease holder remains responsible for the same processing scope. Concurrency limits across replicas do not add up. A process that loses its Lease stops the corresponding work under the existing rules. Stale local settings cannot extend ownership. Changes to processing mode, capabilities, and bindings remain subject to existing maintenance requirements.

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
| Instance configuration identifier `config_id` | No such setting today | New deployment parameter, `readonly` | Read `POWERCONTEXT_SERVER_CONFIG_ID` at startup. Use `default` when omitted |
| Authentication mode | Environment settings | readonly | Disclose only permitted information about the mode |
| Log level | Loaded at startup | `server`, initially static | Revisit live updates when all processes that emit logs can reliably adjust their levels |
| Request concurrency and capacity limits | Loaded at startup | `server` for per-process capacity limits, static | Changes to `max_concurrent_requests` take effect when the relevant processes restart |
| Source content limits | Loaded at startup | `global`, static | Keep write validation consistent with published limits |
| Dashboard toggle | Startup settings, local Ops | readonly | Preserve existing local service management |
| Log output, metrics and tracing endpoints | Startup settings | readonly | Present non-sensitive information in one place |

The built-in Server supports HTTP and UDS. External infrastructure such as a proxy terminates HTTPS. See [Deploy Server](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md).

### 11.2 Runtime

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Full-text and vector recall weights | Loaded at startup | `global`, dynamic candidate | Respect explicit request fusion policies and cover reads by both requests and background tasks |
| Recall thresholds and expansion rounds | Loaded at startup | `global`, dynamic candidate | Use one set throughout a request and preserve existing constraints |
| Context assembly limits | Loaded at startup | `global`, dynamic candidate | Share the overall request limit across all Scopes |
| Memory reranking toggle | Loaded at startup | static | Validate model dependencies and runtime resources |
| Memory write gate | Loaded at startup | static, enable individual settings later | Keep decision and privacy boundaries consistent |
| Memory and Tag capacity limits | Loaded at startup | static, enable individual settings later | Define behavior for existing data and new writes |
| Worker concurrency limit | Configured per Family and loaded at startup | `server`, dynamic candidate | Adjust only subsequent dispatches and preserve existing queues and in-flight tasks |
| Automatic Artifact processing schedule | Memory, Topic Memory, and Experience use intervals. Profile has its own toggle, Cron expression, and time zone | `global`, dynamic candidate | Reuse existing processing capability checks, checkpoints, and Profile Policy |
| Worker timeout | Configured per Family and loaded at startup | Proposed for `server`, dynamic candidate | Preserve established deadlines and budgets during takeover and retries |
| Dream budgets and processing windows | Loaded at startup | static, enable individual settings later | Protect accepted tasks and persisted budgets |
| In-process cache and queue capacity, concurrency of generation model calls | Loaded at startup | `server`, static | Read settings for the current `config_id` and reinitialize resources on restart |
| Background processing mode and declared capabilities | Deployment and maintenance settings | readonly | Reuse processing migration procedures |

**Recall and context assembly**

An explicit `fusion` option in an Atomic Memory or Topic Memory search request fully replaces the deployment-wide default weights. Only hybrid search uses the default weights, including when `auto` selects hybrid search. A zero weight only removes the corresponding channel's contribution to fusion. It does not establish that retrieval or vector computation is disabled.

A cross-Scope request shares one set of `global` parameters and checks access to each Scope separately. `context_assembly_max_entries` limits the total number of entries across all Sections in an explicit assembly request. `recall_gate_max_rounds` limits the additional rounds permitted when recall gating is enabled.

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
| Generation, Rerank, and Decision model selection | Deployment settings. Local Ops also supports Generation | Proposed for `server` as `static` parameters editable through Core | Load model identifiers from the parameter table and adjust the order of startup validation |
| Model service endpoints and credentials | Deployment settings, with partial support in local Ops | Keep existing interfaces and exclude these settings from unified management | Retain existing resolution rules. Model selection can change the actual request destination (Section 10.3) |
| Embedding Profile | Server compares the Profile from deployment settings or an externally supplied model with the declaration in the managed vector database | `readonly`, display the existing declaration directly | When connecting to an initialized managed vector database, Server reads model settings from its declaration |
| Other options affecting vector computation | Deployment and maintenance settings | Keep existing interfaces | No changes through the unified interface or live updates |
| Inference timeouts, batch sizes, request budgets | Initialized with model resources | Independently manageable items use `global` scope, static | Preserve internal Inference value and budget rules. Admit only items that leave model identity, vector computation results, and accepted task budgets unchanged |
| Inference privacy policies | Deployment settings | Keep existing interfaces for now | Allow changes only when protection policies can take effect consistently across components |

#### Model selection and startup validation

**Current behavior**　Before reading the primary database, Server [checks that models, endpoints, and request headers are configured consistently](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L803-L885). For example, specifying a Generation endpoint requires a Generation model. Rerank and Decision each use the Generation model unless configured with a model of their own.

**Proposed change**　Store the full model identifiers for `generation_model`, `rerank_model`, and `decision_model` by `config_id`. There is no separate provider parameter. When Rerank or Decision has no explicit model, its value stays `null` and existing rules select the Generation model for the same `config_id`.

Once these settings come under management, Server first combines model settings for the current `config_id` with local connection settings at startup, then runs the full set of existing Inference checks. Different identifiers can select different models. Each replica must still satisfy the processing capabilities registered in the primary database and the constraints of existing tasks. Operators no longer need to repeat managed model identifiers in the environment.

Routing requests to different replicas or transferring background processing ownership can change which model runs, subject to existing task constraints. Replicas that require the same model should select the same instance configuration or use the same model setting for their respective identifiers. The managed vector database continues to hold a single Embedding Profile declaration.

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

- Desktop and Dashboard use Core to manage onboarded shared and instance parameters for Server, Runtime, Inference, ~~and Gateway~~.
- Once model selection comes under management, Desktop uses Core to change the Generation, Rerank, and Decision models for a specified `config_id`. Local interfaces continue to manage model service endpoints, credentials, service ports, and startup options.
- Local Ops currently handles model names, endpoints, and credentials together. After onboarding, Ops runs preflight checks using model settings for the local service's selected `config_id` and local connection settings. Switching or restoring a local environment file must preserve managed parameters.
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

**Server initializes the configuration tables at startup.** Database migrations for unified configuration management only create or change the table schema. At every startup, Server separately checks the `global` configuration and the `server` configuration for the current `config_id` to determine whether to initialize them or fill in gaps under Section 12.2. No separate import or export command or intermediate file is required.

### 12.1 New installations

1. **Prepare deployment settings.** Continue using `config init` offline to generate `.env` or inject settings directly through the deployment environment. Before first startup, assign a distinct, stable `POWERCONTEXT_SERVER_CONFIG_ID` to each Server that needs independent settings. Servers that omit it share `default`. The wizard needs no advance database connection.
2. **Initialize the database.** The first local startup can initialize an empty persistent SQLite or embedded SeekDB database. OceanBase retains its explicit `server db-migrate` maintenance procedure. When creating a vector database, follow the existing procedure to validate and register the Embedding Profile.
3. **Initialize settings.** Once the tables are accessible and have the expected schema, Server determines initial values for the shared configuration and the selected instance configuration only if they still need initialization. It combines them with existing records and deployment settings, performs startup validation, commits the values, and then initializes the components that depend on them.
See [Configuration wizard](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md) and [Database initialization and readiness checks](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md).

### 12.2 Upgrading from an older version

When the existing database requires migration, follow the established procedure to suspend writes and run an explicit upgrade. `server db-migrate` does not write initial values for managed writable parameters. When upgrading from a release without unified configuration management, prepare deployment settings as follows before the first startup of the new Server version.

- **Preserving instance differences.** Assign distinct, stable `POWERCONTEXT_SERVER_CONFIG_ID` values to Servers that require different parameter values. Keep their existing explicit settings. Each identifier initializes independently on first use, even if the shared configuration was initialized earlier.
- **Sharing an instance configuration.** Use the same identifier or omit it everywhere to use `default`. The first replica to commit successfully determines the initial values for that identifier. **If instance parameters differ in the old deployment, the system cannot automatically preserve those differences unless the Servers use different identifiers.**
- **Deployment-wide parameters.** Each has just one value even across different identifiers. Choose a common value before upgrading and configure it on every replica that might initialize the shared configuration first. If the first replica to commit leaves the parameter unset, the explicit values on other replicas will never be imported for that parameter.

Subsequent upgrades preserve existing values and assignment flags for every initialized configuration. Server uses the current release's defaults for new product parameters and other missing records. Changes to product defaults never rewrite existing records automatically. If a release needs to update existing default assignments, it must explicitly identify the parameters and scopes and update only writable records with `is_explicit=false`, preserving explicit assignments.

**Preserve custom values when taking over existing settings.** The first official release of unified configuration management must onboard all parameters in this RFC whose deployment values need to be preserved. Each parameter initializes when its configuration is first used. Any later release that brings other existing settings under management must define a compatibility policy before taking them over. It must never simply replace custom values with product defaults.

#### Rules for every Server startup

1. **Check the configurations.** Connect to the primary database and confirm that the tables are accessible and have the expected schema. Read the revision records and managed writable parameter records for the shared configuration and the current `config_id` from the same database snapshot. Report query failures as errors. A failed read never establishes that a record is missing.
2. **Determine parameter values.** Apply the following table separately to each configuration. Preserve existing values and assignment flags. A record with a value of `null` counts as an existing record. If the shared revision record is missing but the database already contains an instance configuration, report a storage error and refuse to start.
3. **Validate and commit.** Combine the shared configuration, current instance configuration, and deployment settings. Validate values and combinations under Section 7.3 and perform startup checks for models, vector spaces, and processing ownership. Once validation succeeds, commit the new parameter records, assignment flags, and corresponding revisions in one transaction. On a concurrent write conflict, read the committed configurations again, determine which records still need writing, and repeat validation. If validation or writing fails, leave this batch uncommitted and keep Server from becoming ready.
4. **Initialize components.** Each process initializes its components with the validated, committed configuration.

| Revision record for this configuration | Managed writable parameter records for this configuration | Action | Configuration revision |
|---|---|---|---|
| Absent | None | Initialize using explicit startup settings for this configuration with `is_explicit=true` where provided. Use current release defaults with `is_explicit=false` for the rest | Create together with all initial parameter records for this configuration |
| Absent | Some or all present | Report a configuration storage error, refuse to start, and preserve existing records | Do not create |
| Present | Incomplete | Ignore deployment assignments for this configuration. Fill only the missing records with the current release's defaults and set `is_explicit=false` | Advance once for the batch only if records were inserted |
| Present | Complete | Use stored values directly without writing to the tables | Unchanged |

The startup result lists the selected `config_id` and the parameter name, scope, and assignment source for each newly created record. It excludes the raw environment and credentials.

#### Configuration sources for initial setup

| Scenario | Source used when each configuration is first initialized |
|---|---|
| `server run` | For applicable parameters, startup options take precedence over the process environment, which takes precedence over the selected `.env` |
| Native personal service and local Ops | Use the protected file referenced by the service registration. Retain file identity checks and leave the original file unchanged |
| `db-migrate` | Command inputs serve only the existing maintenance procedure. They never supply initial values for the parameter table |
| Container or Kubernetes deployment without an environment file | Use the explicit settings the deployment system injects into the current Server process |
| ~~Gateway~~ | ~~The process's own environment inputs~~. ~~Export only Gateway parameters coming under Core management in this step~~ |
| Gateway | ~~Gateway exports from its own source.~~ Keep the existing independent configuration |
| SDK settings supplied directly by an application | Other processes cannot infer them from deployment files. No automatic import |

Initial setup follows the precedence and alias rules of each startup entry point. Values written to the file by the wizard, entered manually, or injected by the deployment environment all count as explicit settings. Once a configuration has been initialized, these sources no longer assign its values. Server still reads `POWERCONTEXT_SERVER_CONFIG_ID` at every startup.

Initial setup and subsequent backfills leave the original file intact. Users need not register a personal service again just because old keys remain. Existing service registration requirements still apply to software upgrades and other deployment changes.

See [Personal service registration and updates](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md), [Configuration switching in local Ops](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/local-server-ops.md), and [Unified database migration contract](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1771-unified-database-migrations.md).

#### Examples of initial setup and subsequent backfills

Unless otherwise specified, the examples below describe the first initialization of the configuration that contains the parameter.

| Scenario | Result |
|---|---|
| `memory_max_workers` explicitly set to 8 | Write `memory_max_workers=8` for the current `config_id` |
| The current instance configuration is initialized, `memory_max_workers` is 3, and startup settings specify `memory_max_workers=8` | Keep 3 and its existing assignment flag |
| The current instance configuration is initialized, the `memory_max_workers` record is missing, and startup settings specify `memory_max_workers=8` | Ignore 8 and write the current release's default with `is_explicit=false` |
| Aliases `artifact_processing_max_workers` and `artifact_processing_worker_timeout_seconds` | Write `topic_memory_max_workers` and `topic_memory_worker_timeout_seconds` respectively for the current `config_id`. Other Families are unaffected |
| `memory_schedule_seconds` or alias `schedule_seconds` explicitly set to 60 | Write `memory_schedule_seconds=60` in the `global` configuration |
| Old Topic Memory or Experience scheduling interval explicitly set to a positive number | Preserve the original parameter name and interval for that Family |
| An interval explicitly set to `null` in a form recognized by the original entry point | Write `null` with `is_explicit=true` and disable automatic scheduling for that Family |
| Interval unspecified | Write the default `null` with `is_explicit=false`. Automatic scheduling for that Family is off by default |
| Explicit assignment to `profile_schedule_enabled`, `profile_cron`, or `profile_timezone` | Apply only to `profile`. Leave other Families unaffected |
| `profile_max_concurrency` explicitly set to 4, equal to the old default | Write `profile_max_workers=4` for the current `config_id` with `is_explicit=true` |
| The configuration for this parameter is initialized and a release introduces a new parameter with a product default of 1.5 | Write 1.5 with `is_explicit=false` |
| Startup settings specify only the Generation model | Write the full `generation_model` identifier and the default `null` for `rerank_model` and `decision_model`. Exclude endpoints and credentials |
| Existing managed vector database | Retain the existing Profile compatibility checks. Refuse to start on incompatibility and never overwrite the declaration with deployment inputs |
| Two replicas omit `config_id` and specify Memory concurrency of 8 and 3 respectively | Both share `default`. If the replica specifying 3 commits first, both read 3 |
| The shared configuration and `server-a` are initialized. On its first startup, `server-b` specifies Memory concurrency of 8 and different recall weights | Write concurrency of 8 for `server-b`. Ignore the supplied shared recall weights and keep the database weights. Leave `server-a` unchanged |
| Old and new names in the same source have conflicting values during initial setup | Follow the startup entry point's validation rules and require the ambiguity to be resolved first |

For the existing precedence rules, see [Server startup](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py#L848-L868), [Server configuration loading](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/configuration.py#L166-L217), [Database maintenance interface](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/database_migration.py#L185), [Configure the Server environment](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md), and [Runtime aliases](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L125-L151).

### 12.3 Routine restarts

Every restart determines `config_id` from the deployment environment. When reusing an initialized identifier, Server ignores legacy environment variables, file assignments, and aliases for managed writable parameters without validation or warnings. Missing records are filled only with the current release's defaults. Switching to a previously unused identifier initializes its instance configuration under Section 12.2 and preserves existing shared parameters.

For example, the environment may still contain `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=0`. On first initialization of the current instance configuration, 0 fails validation. Once the instance configuration for that identifier has been initialized, Server ignores the environment variable. If the table contains 3, Server keeps using 3. If the record is missing, Server fills it with the current release's default.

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
| Switching background processing modes between `global` and `dedicated` | Coordinate downtime and migrate processing state under the existing requirements. A rolling deployment mixing the two modes is unsupported |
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

When reverting a change, explicitly specify the original parameter's scope. Advance only the revisions of the shared or instance configurations that actually change.

For a static parameter, if the original change is still pending restart, restoring the desired value to the current effective value automatically clears the pending restart.

If some replicas have already loaded the new value, those replicas must complete the rollback according to the parameter's update behavior.

### 13.2 Recovering from startup failure

When a managed static parameter prevents Server from starting, an administrator can stop the service, inspect settings through the proposed offline CLI maintenance interface, and use `config set` to restore a known good value. Restoring an instance parameter requires the corresponding `config_id`. Validate the corrected settings before starting the service.

The offline interface reuses local and database permissions for existing stopped-service maintenance. It follows the same parameter validation and revision rules as online changes. Storage readiness failures and incompatible vector spaces remain subject to existing maintenance requirements. Configuration recovery must leave existing domain data untouched.

This proposal adds no separate emergency diagnostic mode. A future design can address it if a concrete need arises.

---

## 14. Rollout plan

The four milestones follow development dependencies and can ship in one release. **The first official release of unified configuration management must preserve the original deployment values of every writable parameter it takes over under this RFC. Write shared parameters when first initializing the shared configuration and instance parameters when first initializing each `config_id`.** Each parameter transfers to unified management only when its read, write, upgrade, and application paths are ready. Per-instance model selection and Worker timeouts must pass the compatibility checks below before onboarding. Until then, keep their existing interfaces. Live updates can ship in stages. Treat onboarded parameters as `static` until they pass live update acceptance checks.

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
- At startup, Server selects `config_id` and checks the shared configuration and the selected instance configuration separately. Read the corresponding explicit settings only when each configuration is first initialized.
- Protect existing records during concurrent initialization or backfills by multiple replicas. Advance the shared and instance revisions separately according to the actual writes.
- Pending restart information for static parameters.
- A configuration recovery interface for startup failures.

**Acceptance criteria**

Verify exact lookups, queries by parameter name across instances, batch writes, isolation between identifiers, and routine restarts on persistent SQLite, embedded SeekDB, and OceanBase. Verify that invalid combinations cause the entire batch to fail, that the last successful commit wins when administrators edit the same record, and that settings remain readable after Server identity rotation.

- Verify direct use of a wizard-generated `.env` and the native service's protected file, leaving the original files unchanged. Without an environment file, verify explicit settings injected by the deployment environment.
- Verify that database migrations never write initial values. For new deployments and upgrades that first adopt unified management, commit each configuration's full set of initial values and corresponding revision record together. Write all defaults even without explicit inputs. Check identifiers, parameter names, scopes, and assignment sources. Credentials must stay out of the parameter table, migration plans, and startup results.
- Verify that Server refuses to start and preserves existing records in either of two cases. The first is when a configuration being loaded has managed writable parameters but no corresponding revision record. The second is when an instance configuration exists but the shared revision record is missing.
- Verify the example in Section 5.3. Changing only `memory_max_workers` for `server-a` leaves the same parameter for `server-b` and `profile_max_workers` for `server-a` unchanged. Verify that the aliases in Section 12.2 map only to their corresponding canonical parameter names.
- Verify that each `global` parameter has exactly one record in the database and rejects a supplied `config_id`. For changes to `server` parameters, reject requests that omit the identifier or specify one that has yet to be initialized. Reject attempts to change a parameter's scope.
- Verify the equal-value assignment example in Section 5.4. The first explicit assignment of the default value must advance the revision. A repeated submission must leave it unchanged. Default and explicit assignments remain distinguishable after restart. Upgrades preserve existing explicit assignments.
- After each configuration is initialized, verify that new parameters and other missing records use only the current release's defaults. Silently ignore environment variables, file assignments, and aliases for managed writable parameters even when their values are invalid. Preserve existing records, including those with `null` values. Leave the revision unchanged when all records are present.
- Verify concurrent startup of multiple `all` replicas. Replicas with the same identifier, including the implicit `default`, initialize only one instance configuration. Different identifiers retain their own explicit values, and the shared configuration initializes only once. A new identifier starting later can still use local explicit values. An initialized identifier keeps using database values after a restart or host replacement.
- Verify atomic batch changes across identifiers and separate revision advances. Switching identifiers must preserve the original configuration without copying, deleting, or rewriting it. Queries and changes through an API replica using another identifier must still target the identifier in the management request. Concurrent backfills of the same missing record must insert it once and advance the revision only once. A failed transaction leaves no partial writes and can be retried on restart. Missing records at runtime raise errors without automatic backfills.
- Verify that concurrent updates cannot leave both recall weights at zero. Requests and tasks must always read a complete committed pair. Verify that save responses and the runtime queries in Section 8.4 are independent.

### Milestone 3 — Live updates for core parameters

Prioritize runtime parameters where live updates have clear benefits and a well-defined impact.

**Proposed initial parameters**

- Full-text and vector recall weights, recall thresholds, and expansion rounds in the `global` scope.
- Context assembly limits in the `global` scope.
- Worker concurrency and timeouts set independently per `config_id` using each Family's existing parameter names. Before onboarding timeouts, verify that retries and takeover across identifiers preserve existing task deadlines and remaining budgets.
- Scheduling intervals for Memory, Topic Memory, and Experience, plus the Profile scheduling toggle, Cron expression, and time zone.

Deliver request consistency, background revision polling, Worker dispatch, and failure recovery together. Include log levels in dynamic updates only after verifying reliable adjustment in all relevant processes.

**Acceptance criteria**

Dynamic parameters take effect without a restart. Focus verification on the following scenarios.

- Reject Scope-level recall weights and context assembly limits. Multi-Scope requests use the same global limits. Explicit `fusion` takes precedence, and single-channel behavior stays unchanged.
- In-flight requests and Workers retain their original values. New requests and newly dispatched real Workers use the latest applicable dynamic business parameters. Failed configuration reads neither lose tasks nor reset budgets.
- Verify that Families scheduled in seconds use positive numbers and `null` to enable and disable scheduling. The configuration record remains after scheduling is disabled. The Profile toggle affects only Profile, and Scope Policy still governs automatic admission.
- Verify that each idle background process polls only the shared and selected instance revisions in one query. Changes confined to other identifiers must trigger no refresh. Verify that `global` background processing switches all rules together, `dedicated` mode retries independently, and failed refreshes recover even when revisions stop changing.
- Use OceanBase to verify deployments with separate API and background processes and deployments with multiple `all` replicas. After takeover across identifiers, dispatch under the new owner's concurrency limit while preserving Lease constraints, accepted tasks, and persisted progress.

### Milestone 4 — ~~Gateway,~~ Desktop and inference parameters

**Deliverables**

- ~~Gateway retrieves managed shared static parameters from Core at startup.~~
- Desktop and Dashboard share configuration query and modification capabilities. Keep the existing local Ops management path.
- Before the first official release, verify compatibility of per-instance model selection for Generation, Rerank, and Decision. Onboard these settings as `static` once they pass. Support read-only queries of the Embedding Profile and reuse its existing declaration at routine startup.
- Bring independent inference timeouts, batch sizes, and budgets under management individually. This proposal excludes management of model service endpoints and credentials, vector space migration, and replacement of model resources at runtime.

**Acceptance criteria**

- Use a real Core and the corresponding hosts to verify that replicas with the same identifier adopt a new model as each restarts and that other identifiers remain unaffected. Workers use the model loaded by the dispatching process. Takeover must still respect inputs fixed by the task. Cover both independent Rerank and Decision model selections and reuse of Generation under the same identifier.
- Verify that when the deployment environment supplies only model connection information, Server can combine it with model settings for the current `config_id` and complete validation. Local Ops preflight checks and configuration switches must preserve managed parameters.
- Verify that upgrades from a release without unified configuration management preserve explicitly configured model identifiers separately for each `config_id`. When processing capabilities are undeclared, Server infers them from these model settings and checks them against the database declaration. Failed validation leaves initial values uncommitted.
- Verify that the unified interface displays the existing Embedding Profile as read-only. Local Ops must reject incompatible changes before switching. Server must refuse to start if the vector index or an externally supplied model is incompatible with the declaration.

~~Verify Gateway behavior when required settings are missing and verify the two-phase checks.~~

---

## 15. Design tradeoffs

This proposal draws on how OceanBase parameter management separates parameter definitions, persisted settings, and actual effective values. It simplifies that approach to fit current PowerContext deployments.

| Area | Choice | Rationale |
|---|---|---|
| Storage | Each managed primary database holds one shared configuration and one instance configuration per `config_id`, each with its own revision record | Reuse two tables and detect initialization and changes independently |
| Categories | One `section` column | Simplify management and queries |
| Parameter names | Flat, globally unique names with distinct names for each Family | Query directly by existing names without a separate Family identifier |
| Scope | Each writable parameter has a fixed scope of `global` or `server`. The latter uses `config_id` | No inheritance or override precedence. Revisit storage if Scope-specific assignments become necessary |
| Independent instance settings | Operators specify a stable `config_id`. Omitting it selects the shared `default` instance configuration | Support individual settings and sharing within groups. Assign identifiers to distinct instance configurations before upgrading |
| Reads | API reads per request. Background processes refresh scheduling rules by revision and read required dynamic business parameters at dispatch | Supervisors share revision queries and check progress independently. Workers never poll |
| History | No separate history table for now | Limit the complexity of storage and recovery |
| Sensitive credentials | Excluded entirely from unified management | Reuse existing deployment and local credential paths |
| Live updates | Enable one parameter at a time | Manage resource lifecycles and operational risks |
| Domain settings | Reuse existing domain management mechanisms | Preserve existing version and permission contracts |

### 15.1 Why keep a version table for background processes?

Settings change infrequently, but background scheduling processes need to keep checking. Consider one process responsible for 24 scheduling records. It checks every 5 seconds, detects one change relevant to that process per day, and needs just one extra query to refresh. The table compares only periodic checks and scheduling rule refreshes. It excludes startup, takeover, failure retries, and reads of business parameters during actual dispatch.

| Approach | Read per check without changes | Daily queries | Records returned per day |
|---|---|---:|---|
| A. Read `pc_config_head` first | 1 shared revision and 1 instance revision | 17,281 | 34,560 revision records plus 24 scheduling records |
| B. Read scheduling parameters directly | 24 scheduling records | 17,280 | 414,720 scheduling records |

**The design adopts approach A.** A single query retrieves both revision records. Both approaches have the same regular polling frequency. A reduces the volume of data usually returned and parsed at the cost of one extra read per relevant revision change detected and maintaining revisions in the write transaction. The difference in record counts cannot be translated directly into a latency improvement.

A local comparison used persistent databases and simulated configuration tables. **Approach A read only one revision record per check in that comparison. The timings below do not measure the proposed two-record read.** The tables contained 100,000 unrelated Scope records and 24 scheduling parameters. Each database was closed and reopened after the writes, with normal caching enabled. Each approach used 4 staggered tasks querying every 5 seconds, collecting 48 samples per approach on each backend.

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

Database connections, listeners, process roles, the instance configuration identifier `config_id`, sensitive credentials, and settings that require maintenance migrations remain under protected deployment environments and maintenance procedures. Gateway keeps its independent configuration.

**The parameter table manages system runtime parameters.**

All onboarded parameters use consistent names and a single management interface. Each parameter takes its value independently according to its defined scope. The deployment shares `global` parameters. Each `config_id` has its own `server` parameter values without inheritance. Saving confirms the commit result. A query for a specific parameter verifies runtime behavior. Live updates take effect online, and the relevant processes load changes to static parameters on restart.

**The owning domain modules manage their settings.**

Prompts, Profile Policy, collection targets, and access control retain their existing persistence, permission, and version mechanisms.

Each managed Server primary database gains only two configuration tables. The API reads parameters per request. Each background process retrieves the shared revision and its instance revision in one query. Each Supervisor applies its rules independently. New Workers receive the business parameters they need at dispatch. Recall weights can be set only in the `global` scope. Model and vector space changes remain subject to existing compatibility constraints.
