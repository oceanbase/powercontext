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

> Chapter 2 and the descriptions of current behavior for each module cover capabilities available at the baseline. This proposal introduces the parameter and version tables, the Core configuration API, configuration initialization at Server startup, and live updates. The proposed interval for checking configuration revisions is 5 seconds. The time it takes changes to take effect needs verification in the deployment environment.
>
> Strikethrough indicates that the proposal to manage Gateway settings through Core was not adopted. Gateway keeps its own deployment configuration. Its existing capability discovery, access control, and request handling rules continue to apply.

**Contents**

| Design | Management and application | Deployment and operations | Recovery and summary |
|---|---|---|---|
| [1. Design overview](#1-design-overview) | [5. Configuration scopes](#5-configuration-scopes) | [9. Consistency across processes and replicas](#9-consistency-across-processes-and-replicas) | [13. Failure handling and configuration recovery](#13-failure-handling-and-configuration-recovery) |
| [2. Background and current behavior](#2-background-and-current-behavior) | [6. Configuration storage](#6-configuration-storage) | [10. Sensitive settings](#10-sensitive-settings) | [14. Design tradeoffs](#14-design-tradeoffs) |
| [3. Architecture](#3-architecture) | [7. Unified configuration interface](#7-unified-configuration-interface) | [11. Configuration by module](#11-configuration-by-module) | [15. Summary](#15-summary) |
| [4. Parameter model](#4-parameter-model) | [8. How configuration changes take effect](#8-how-configuration-changes-take-effect) | [12. Upgrades, restarts, and maintenance migrations](#12-upgrades-restarts-and-maintenance-migrations) |  |

---

## 1. Design overview

Administrators can use one interface to see where a setting comes from, which processes a change affects, and when the new value takes effect. For example, one save can change the deployment-wide vector recall weight along with Memory background concurrency and model usage queue capacity for `server-a`. Once a process refreshes its dynamic configuration, new hybrid searches and newly dispatched tasks that rely on the default weights use the new weight. Supervisors using `server-a` dispatch tasks under the new limit once they apply the new rules. The new queue capacity takes effect when the relevant processes restart.

The design makes the following choices.

| Area | Decision |
|---|---|
| Parameter definitions | Code defines each parameter's name, type, default, scope, and how changes take effect |
| Storage | Each managed primary database stores one shared configuration and separate instance configurations identified by `config_id`. The parameter table stores values, and the version table holds one revision record per configuration |
| Management | Core provides one interface for the CLI, Dashboard, and Desktop |
| Naming | Flat, globally unique names. Each Artifact Family keeps its existing parameter names |
| Classification | A separate `section` column identifies the owning module |
| Scope | The whole deployment shares `global` settings. Each `config_id` has independent `server` settings. Each writable parameter has exactly one scope, with no inheritance or overrides |
| Update behavior | `dynamic`, `static`, `readonly` |
| Reads | In each Server process, ConfigManager refreshes a snapshot of the dynamic configuration. Ordinary business requests and task dispatch use that snapshot. Each Supervisor applies scheduling rules independently |
| Sensitive information | Processes read it as needed from existing protected sources. The unified interface never accepts, stores, or displays it |
| Compatibility | The shared configuration and each instance configuration initialize independently. Each uses explicit settings on first initialization and product defaults for the rest. Subsequent startups ignore the corresponding deployment inputs and preserve existing records |

The parameter table is the source of truth for all managed writable parameters. Deployment inputs and credentials retain their existing management interfaces. Domain settings keep the storage and permissions of the modules that own them. Existing request options apply only to that operation.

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
                     ┌───────────────┴───────────────────────────┐
                     ▼                                           ▼
  ConfigManager refreshes the dynamic snapshot     Processes load static settings at startup
                     │
        ┌────────────┴───┬─────────────────┐
        ▼                ▼                 ▼
Business requests    Supervisor      Task dispatch ──► Worker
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

The parameter table stores read-only mirrors of the database backend type, background processing mode, and processing capabilities so users can query them in one place. The values come from deployment settings or the existing processing declaration in the primary database. See Section 6.3.

### 3.3 How `.env` and the database interact

Each parameter transfers to unified management once, when it is onboarded. At every startup, the process reads `config_id` from the deployment environment, using `default` if omitted. This identifier selects the instance configuration for the process. The unified configuration API cannot change it. The examples below show how each parameter works after onboarding.

| Parameter | Authoritative source | Behavior in the unified interface |
|---|---|---|
| Database backend type | Deployment settings | Store a read-only mirror when initializing the shared configuration. Omit the connection string |
| Log level, recall weights, Worker concurrency | Parameter table | Editable at the scope in the parameter definition |
| Model usage queue capacity | Parameter table | Waits for the relevant processes to restart after a save |
| Generation, Rerank, and Decision models and the Generation endpoint | Parameter table | Shared across the deployment (`global`, `static`) |
| Independent Rerank and Decision endpoints | Parameter table | Set separately for each `config_id` (`server`, `static`). See Section 11.3 |
| Embedding Profile | `pc_server_storage_profile.embedding_profile` in the managed vector database | Read-only in the unified interface. Server reuses the existing declaration at startup |
| Model credentials | Deployment environment or protected local settings | The unified interface does not import, display, or modify them |

**Server checks separately whether the shared configuration and the instance configuration for the current `config_id` need initial setup.** Only when initializing a configuration for the first time does Server read its managed writable parameters from startup settings. From then on, Server ignores the corresponding environment variables, file assignments, and aliases without validating old values or issuing warnings.

For example, if an administrator has changed Memory concurrency for `server-a` to 3 in the database, a restart ignores `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=8` in the file. On its first startup, `server-b` can still initialize concurrency from its own explicit setting.

Fields outside unified management retain the precedence and validation rules of each existing entry point. A JSON object that also contains deployment settings must still be parseable so that those fields can be read. File identity and format requirements remain unchanged. Chapter 12 covers initial setup and upgrades.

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
| `generation_base_url`, `rerank_base_url`, `decision_base_url` | inference | Model service endpoints for generation, reranking, and decisions, respectively |
| `embedding_profile` | inference | Read-only vector space declaration recorded in the managed vector database |
| `generation_timeout_seconds` | inference | Generation request timeout |
| ~~`gateway_max_concurrent`~~ | ~~gateway~~ | ~~Gateway concurrency limit~~ |

Parameter names contain no hierarchical paths. Each Artifact Family keeps its distinct Runtime parameter names. For example, `memory_max_workers` and `profile_max_workers` control the concurrency limits for Memory and Profile, respectively.

Use these names directly to query and change settings without selecting a Family separately. Initial setup follows the existing alias resolution rules for the startup entry point, as described in Section 12.3.

Parameters with different meanings must have distinct names even when they belong to different modules.

### 4.3 Parameter categories

A single `section` column classifies parameters.

| section | Coverage |
|---|---|
| `server` | Server operation, access, logging, networking, and runtime limits |
| `runtime` | Recall, context assembly, Artifact processing, and background scheduling |
| `inference` | Model selection, model service endpoints, the read-only Embedding Profile, and independently manageable inference timeouts, batch sizes, and request budgets |
| ~~`gateway`~~ | ~~Shared Gateway runtime parameters~~ |
| `desktop` | Reserved for shared Desktop policies distributed by Server |

`section` identifies the module that owns a parameter. `level` identifies which Servers it applies to. For example, `logging_level` belongs to the Server module and can vary by instance. `recall_vector_weight` belongs to the Runtime module and is shared across the deployment.

### 4.4 Parameter edit levels

First determine whether Core manages a parameter. Then use `edit_level` to describe how it can change and when it takes effect.

| edit_level | Actions in the unified interface | When changes take effect |
|---|---|---|
| `dynamic` | Change the configured value | The component using the parameter adopts the new value while running, without a restart |
| `static` | Change the value of a managed parameter | The next time the relevant process starts successfully and loads the value |
| `readonly` | View deployment information or database declarations approved for disclosure | Determined by the deployment environment or existing maintenance procedure |

#### dynamic

`dynamic` means a change can take effect online. ConfigManager loads dynamic parameters for all components. Each component applies new values as described in Section 8.3. Candidates include recall weights, context assembly limits, and background concurrency limits. A parameter qualifies as `dynamic` only after passing the checks for loading, switching values, protecting in-flight work, and recovering from failures.

#### static

Parameters that require rebuilding queues, connections, or similar resources initially use `static`. When a static parameter value changes, each process that uses it is marked as pending restart until it successfully restarts and loads the new value. Changing the assignment flag alone does not require a restart.

Model selection and service endpoints for Generation, Rerank, and Decision are all `static`. See Section 11.3 for details. Static classification only rules out live updates. Server will still refuse to start if the new settings are incompatible with existing data. A separate RFC will cover switching and migration.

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

The table shows representative parameter scopes. Each parameter's `level` definition determines its scope. Chapter 11 describes which settings each module brings under unified management.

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
| `generation_model`, `rerank_model`, `decision_model` | ✓ | — |
| `generation_base_url` | ✓ | — |
| `rerank_base_url`, `decision_base_url` | — | ✓ |
| `embedding_batch_size` | — | ✓ |
| ~~`gateway_max_concurrent`~~ | ~~✓~~ | ~~—~~ |

“Candidate” marks a proposed scope that must pass compatibility checks. Existing management paths remain in place until those checks pass. A submitted scope that conflicts with a parameter definition causes the entire batch to fail.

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

`is_explicit` records the source of the assignment so queries and upgrades can distinguish default assignments from explicit ones. Both kinds of assignment store the configured value in `value`.

| Assignment | `is_explicit` | How it is determined |
|---|---|---|
| Default assignment | `false` | No explicit value was provided when the configuration was first initialized, or an upgrade assigned the default value to a new product parameter |
| Explicit assignment | `true` | The user provided an explicit value when the configuration was first initialized, or an administrator set the value through the unified interface |

For example, Profile's default concurrency is 4. If an administrator explicitly sets it to 4, `value` stays at 4 and `is_explicit` changes to `true`. A later upgrade that adjusts only default assignments preserves this explicit setting.

**An explicit setting can also be `null` where the domain permits it.** For example, the automatic processing interval for Memory can change as follows.

| Action | Stored record | Behavior after refresh |
|---|---|---|
| Set `memory_schedule_seconds=60` | 60 | Enable automatic scheduling every 60 seconds |
| Change to 120 | 120 | Schedule every 120 seconds |
| Set to `null` | Keep the record with a value of `null` | Disable automatic scheduling |

Profile uses `profile_schedule_enabled` to control scheduling.

See [Existing Runtime parameters and Family defaults](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py).

---

## 6. Configuration storage

**Each managed primary database stores one shared configuration for the deployment and one instance configuration per initialized `config_id`.** At runtime, each Server uses only the shared configuration and the instance configuration it selected.

| Table | Responsibility |
|---|---|
| `pc_config_parameters` | Stores writable parameter values and assignment flags by scope, plus mirrors of shared read-only settings |
| `pc_config_head` | Holds one shared revision record and one instance revision record per initialized `config_id`. At startup, Server checks whether it needs to initialize or upgrade the configuration. Background processes detect changes at runtime |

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
| `value_revision` | Revision of the configuration when this writable parameter's `value` last changed. Section 8.4 explains how Server uses this revision to check whether a restart is pending for a static parameter |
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
| `artifact_processing_supervisor_mode` | runtime | global | — | global | — | readonly |

The concurrency records show the result of the change in Section 5.3. A parameter qualifies as `dynamic` only after passing the checks in Section 4.4.

The type, category, scope, and edit level in the parameter table come from the definitions in code. Callers specify the parameter, scope, and value under Section 7.3. The system determines `is_explicit`. Server writes all managed writable parameters when it first initializes each configuration, as described in Section 12.3.

### 6.2 Version table `pc_config_head`

The version table has a composite unique key on `level` and `config_id`. All `global` parameters share one revision record. The `server` parameters for each `config_id` share one revision record. Families need no separate revisions.

| `level` | `config_id` | Example `revision` | Example `software_version` |
|---|---|---:|---|
| `global` | — | 10 | 1.7.1 |
| `server` | `server-a` | 4 | — |
| `server` | `server-b` | 7 | — |

When initializing a configuration for the first time, Server creates its revision record and all its managed writable parameter records in one transaction. The presence of a revision record means that configuration has been initialized.

| Field | Description |
|---|---|
| `level` | `global` or `server`, as in the parameter table |
| `config_id` | Same meaning and value rules as in Section 6.1 |
| `revision` | Current committed revision of this configuration. Revision numbers are never compared across configurations |
| `software_version` | Only the `global` record stores the PC software version that last initialized the shared configuration or completed a configuration upgrade check. This field is empty in `server` records |
| `updated_at` | Time of the last update |

In each Server process, ConfigManager reads the `revision` of the shared configuration and the instance configuration for the current `config_id` in one query. The API and all Supervisors in that process share the result. Administrators need not supply revision numbers when submitting changes. The numbers do not indicate whether all components have applied the changes.

- The same transaction saves parameter values, `is_explicit`, and the configuration revision. Even if the value stays the same, the first explicit assignment switches the flag from `false` to `true` and advances the revision.
- A batch commits in one transaction. Each configuration that actually changes advances by one revision. For example, changing the deployment's recall weights and two parameters for `server-a` advances the shared revision from 10 to 11 and the revision for `server-a` from 4 to 5. The revision for `server-b` stays at 7. Resubmitting identical values and flags, failed validation, and transaction rollbacks leave revisions unchanged.

### 6.3 Sources of read-only parameters

The unified interface exposes six read-only parameters.

| Parameter | Read method | Source |
|---|---|---|
| `database_kind` | Read-only mirror | Database backend type from deployment settings |
| `artifact_processing_supervisor_mode` | Read-only mirror | Background processing mode registered in the primary database |
| `artifact_processing_families` | Read-only mirror | Processing capabilities registered in the primary database, including Families inferred before registration |
| `config_id` | Direct read | Instance configuration identifier selected by the current process |
| `artifact_processing_role` | Direct read | Role of the current process |
| `embedding_profile` | Direct read | Full `pc_server_storage_profile.embedding_profile` declaration in the managed vector database |

When Server first initializes the shared configuration, it writes the three mirrors to `pc_config_parameters` as `global` records. When the processing mode or capabilities change, the existing maintenance procedure updates the corresponding mirrors. Routine startup uses the existing processing compatibility checks without any additional checks or updates to the mirrors.

The parameter table omits the three parameters read directly from their sources. `config_id` and `artifact_processing_role` describe only the process handling the query.

---

## 7. Unified configuration interface

### 7.1 Management API

Core would provide the following management API.

| Operation | Endpoint | Purpose |
|---|---|---|
| Query settings | `GET /v1/config` | Retrieve parameter definitions and configured values. Queries for a specific static parameter can also report whether a restart is pending under Section 8.4 |
| Change settings | `PUT /v1/config` | Update existing parameters in a batch |

The management API supports filtering by module, parameter name, `level`, and `config_id`. Users can list initialized instance configurations. The management interface can modify only existing records. It cannot create identifiers or change the identifier a process selects.

When querying a `server` parameter, omit `config_id` to list its values across instance configurations. To check whether a restart is pending for a specific instance parameter, specify `config_id`.

A write to a `server` parameter targets `default` when the caller omits `config_id`. If the target configuration has yet to be initialized, the entire batch fails. Server neither creates `default` automatically nor substitutes the configuration selected by the API replica handling the request. A `global` parameter does not accept `config_id`.

The CLI commands `config show --live` and `config set` share this contract with Dashboard and Desktop.

`config show --env-file` continues to display file assignments and redact recognized credentials. `config validate --env-file` continues to validate both deployment and managed parameters using the file contents. Both commands remain available offline and include the following notice in their output.

> These results apply only to the file. The shared configuration and each instance configuration initialize separately. Once a configuration is initialized, Server ignores file assignments for its managed writable parameters. Use `config show --live` to view the saved settings.

### 7.2 Querying settings

Queries return parameter definitions and configured values. `GET /v1/config` reads the saved values of managed writable parameters directly from the primary database. The management API returns newly committed values even if the current process has yet to refresh its dynamic configuration snapshot. Queries for a single static parameter also report whether a restart is pending, subject to the permissions in Section 7.4 and the rules in Section 8.4.

| Query | Filters | Example result |
|---|---|---|
| View deployment-wide settings | `level=global` | Shared parameters such as `recall_vector_weight` |
| View instance settings for `server-a` | `level=server`, `config_id=server-a` | Log level and concurrency limits for `server-a` |
| Compare Memory concurrency across instance configurations | `name=memory_max_workers` | 3 for `server-a` and 8 for `server-b` |

The following table explains each field in the query results and where its value comes from.

| Field | Meaning |
|---|---|
| `name` | Parameter name |
| `section` | Owning module |
| `default_value` | Default defined in the current release's code, for reference only |
| `value` | For writable parameters, read `value` directly from the parameter table. For read-only parameters, use the original source or a read-only mirror as described in Section 6.3 |
| `is_explicit` | Assignment flag from the parameter table for writable parameters. See Section 5.4 |
| `level` | Writable parameters use the `global` or `server` scope in their definitions. Read-only mirrors use `global`. This field does not apply to read-only parameters read directly from their sources |
| `config_id` | Instance configuration identifier. Does not apply to `global` parameters |
| `edit_level` | Edit level |
| `pending_restart` | For static parameters only. Indicates whether a restart is pending for the process handling the query. Unknown if unverifiable |
| `revision` | Revision from the corresponding configuration record in `pc_config_head`. Omit this field for read-only settings with no corresponding revision |

For example, `memory_max_workers` for `server-a` defaults to 1. An administrator sets it to 3. The query returns `default_value=1`, `value=3`, and `is_explicit=true`. The refresh rules in Section 8.3 determine when the scheduler starts using 3.

### 7.3 Changing settings

One submission can change parameters in different scopes. The parameter definition determines the scope. Submitting a different `level` cannot change it. A dash (—) means the caller omits `config_id`.

| name | level | config_id | value |
|---|---|---|---:|
| `recall_vector_weight` | `global` | — | 1.5 |
| `memory_max_workers` | `server` | `server-a` | 3 |
| `model_usage_queue_capacity` | `server` | `server-a` | 512 |

The client submits changes in a single `PUT /v1/config` request without supplying a revision number. Server checks permissions and writability. It accepts only managed parameters with a valid scope, type, and value range. Once Server resolves `config_id` under Section 7.1, each record may appear only once in the batch.

Server checks existing dependencies and constraints against the current database values and the proposed changes, rejecting invalid combinations.

Validation, writes, and revision updates for the entire batch take place in one transaction. Server saves submitted parameters as explicit assignments and leaves all other parameters unchanged. When several users modify the same record, **the last value successfully committed to the database wins**.

A successful save returns the commit result and the `value` saved for each submitted parameter. Components apply the new values as described in Chapter 8.

#### Enforcing existing constraints on writes

**A constraint violation returns an error, rejects the entire batch, and leaves the revision unchanged.** The error identifies the parameter, scope, and specific rule violated. Saves and initialization use the same validation rules.

- The two recall weights can be set separately. Validate their resulting values across the whole batch at commit time. Even concurrent changes by different users must never leave both weights at zero. Apply the necessary concurrency controls only to writes subject to the same constraint.
- If a missed invalid combination surfaces at runtime, new operations that depend on it fail explicitly. Section 9.5 covers configuration refresh failures. The system must never adjust values on its own or silently fall back to defaults.

Domain settings such as Prompts and Profile Policy retain their existing conditional write and version rules.

### 7.4 Permissions

In PC, `server.admin` does not imply `server.observe` or `scope.read`. The proposal reuses existing permissions and defines which fields the configuration API can disclose without changing authorization for other domain APIs.

| Operation | Proposed permissions |
|---|---|
| Query parameter definitions approved for disclosure, scopes, `config_id`, configured values, and assignment flags | `server.observe` or `server.admin` |
| View pending restart information and runtime diagnostics | `server.observe` |
| Modify managed parameters | `server.admin` |

Users with only `server.admin` can view and change managed parameters in the UI. Viewing pending restart information and runtime diagnostics also requires `server.observe`. Users with only `server.observe` can view disclosable settings and runtime status but cannot modify parameters. Both the UI and write responses return only fields the current user may view.

With access control enabled, only users with `server.admin` can view or change the Scope lists for automatic approval of Experience and Skill (`experience_auto_approve_scopes` and `skill_auto_approve_scopes`). For users with only `server.observe`, both list and name-filtered queries omit these parameters. Error messages must not reveal the Scope IDs in either list.

Managing these lists grants no read access to the listed Scopes. With access control enabled, automatic approval still requires the background principal to have permission to review the Scope and read the evidence. Candidates remain pending if those permissions are missing.

Personal deployments with authentication disabled allow users to view these lists or write configuration only through a trusted local management interface. If the system cannot verify that boundary, it rejects these operations. The proposal adds no anonymous remote writes.

See [Existing Access permission boundaries](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1396_handoff_access_control.md).

---

## 8. How configuration changes take effect

**A successful save** means Core has committed the entire batch to the primary database. **A change takes effect** when the component using the parameter adopts its new value. Changes in the same batch can therefore take effect at different times.

### 8.1 Where do components read values after a save?

Server uses the shared configuration and the instance configuration for the current `config_id` as described in Section 12.3. Each parameter takes its value only from its defined scope. Business requests cannot specify a different `config_id`. If configuration loading fails, follow Section 9.5. Never substitute another instance's values, defaults, or old environment variables.

Read-only parameters remain under their original management interfaces. Mirrors serve only for viewing and verification. Existing domain settings continue to take effect under their own rules.

### 8.2 Why do static parameters require a restart?

Processes read static parameters when initializing components. For example, a queue's capacity is fixed when the queue is created. Saving a new capacity neither restarts the service automatically nor changes the existing queue. The change takes effect only when the relevant process restarts and successfully creates the queue with its new capacity.

### 8.3 How do dynamic parameters change at runtime?

**ConfigManager maintains an immutable snapshot in memory in each Server process.** The snapshot contains only the dynamic parameters that apply to that process. Business requests, Supervisors, and task dispatch share it. Static parameters still take effect as described in Section 8.2.

#### How a process refreshes its snapshot

1. **Initial load.** At startup, ConfigManager reads the applicable dynamic parameters and both revisions from the primary database in one batch. The read covers `global` and the current `config_id`. It creates the first snapshot after validation succeeds.
2. **Revision check.** The proposed interval for checking the shared and current instance revisions is 5 seconds. If neither revision has changed, the process keeps its current snapshot. Changes to other `config_id` values do not trigger a refresh in this process.
3. **Snapshot replacement.** If either revision changes, ConfigManager reloads all applicable dynamic parameters in one batch and replaces the entire snapshot. Each load must read the parameters and both revision numbers from the same database snapshot.

#### When components adopt new values

- **Ordinary business requests** use the snapshot held by the process when the request begins, without querying the parameter table. For example, a single `prepare` request uses the same snapshot across Scopes and rounds of recall. If a refresh occurs during the request, only subsequent requests use the new snapshot.
- **When creating a Dream task**, the Server reads `dream_max_pending_per_scope` and `dream_budget` from the same snapshot taken at the start of the request. The admission transaction still counts pending tasks per Scope and saves the budget with the task on acceptance. Repeated requests return the original task. Accepted tasks keep their original budgets.
- **At task dispatch**, the scheduling process reads the required dynamic business parameters from its current snapshot and passes them to the Worker with the task. Later refreshes have no effect on that execution.
- **Supervisors** start work only after applying their initial rules. After a snapshot refresh, each Supervisor independently applies the new rules before its next scheduling cycle. It updates its recorded revisions only after successfully applying the rules or confirming they are unchanged. A Supervisor that fails to apply the rules keeps retrying even if the snapshot stays the same.

**Refreshing rules affects only subsequent scheduling decisions.** It must preserve queues, in-flight tasks, retry counts and delays, remaining budgets, and processing progress. PC's existing [processing binding replacement procedure](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/artifact_processing.py#L890-L920) terminates in-flight Workers, so it cannot be used directly for rule refreshes.

Section 9.5 covers failures during the initial load, snapshot refresh, or application of scheduling rules.

Configuration checks run independently of business scheduling. Each Server process checks configuration revisions periodically even while idle. The check itself never triggers a business scan. This adds idle revision queries to [the current SQLite scheduling behavior](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1515_artifact_processing_supervisor.md#L464-L474). Section 14.1 covers the interval and overhead.

#### How to avoid deleting decision observations prematurely

When appending an observation, first use `decision_observation_retention_days` from the snapshot to check for expired records in the current Scope. If the value is `null`, skip pruning immediately. If no records have expired, there is no need to query the configuration table either.

Only if the check finds expired records does the same transaction that appended the observation lock and read the latest retention period from the primary database. Recalculate the deletion cutoff using that value. If the latest value is `null` or cannot be confirmed, skip pruning and keep the new observation.

### 8.4 How does Server determine whether a restart is pending for a static parameter?

When Server first writes or changes `value`, it records the new revision of the corresponding configuration in the parameter's `value_revision` in the same transaction. If only `is_explicit` changes, `value_revision` stays the same.

At startup, the process reads static parameters and their configuration revisions from the same database snapshot. It records the shared and instance revisions it successfully loaded. For a `global` parameter, a query uses the shared revision loaded at startup. For a `server` parameter, it uses the instance revision loaded at startup. A restart is pending if `value_revision` is higher than the corresponding startup revision. Otherwise, no restart is required.

For example, a process starts with instance configuration revision 4. The queue capacity changes from 256 to 512 at revision 5 and back to 256 at revision 6. The parameter's `value_revision` is now 6, so a restart is still pending. If revisions 5 and 6 had changed only other parameters, the queue capacity's `value_revision` would have stayed the same.

`pending_restart` describes only the process handling the query. The result is unknown if that process does not use the parameter, the queried `server` parameter belongs to another `config_id`, or the process cannot verify the revision it loaded at startup.

---

## 9. Consistency across processes and replicas

### 9.1 Configuration synchronization

**Replicas connected to the same primary database share the `global` configuration. Replicas using the same `config_id` also share the same `server` configuration.** Each process refreshes its own snapshot from the primary database without having to notify other processes. Dynamic configuration is eventually consistent by default. Before deleting decision observations, confirm the latest retention policy as described in Section 8.3.

SQLite and embedded SeekDB use a single host with the `all` role. API requests and background scheduling share a single snapshot in that process. OceanBase also supports separate `api` and `background` processes, each with its own snapshot. Splitting these responsibilities across processes leaves parameter scopes unchanged. Process roles are independent of the `global` and `dedicated` scheduling modes.

When multiple replicas start concurrently, only one can commit the full set of initial values for each configuration. Database transactions and uniqueness constraints prevent duplicate initialization. If another replica commits first, the current replica reads and validates the committed values again. If only the shared configuration has been initialized, the replica still needs to initialize its selected instance configuration.

For example, two `all` replicas select `server-a` and `server-b` and set `memory_max_workers` to 3 and 8, respectively. The replicas keep 3 and 8 respectively, regardless of which commits the shared configuration first. If both use `default`, both use the instance configuration that was successfully committed first.

Subsequent changes go through the unified management interface.

**TODO　Verify upgrade inputs for deployments with separate processes.** When API and Background use different identifiers, each initializes its own instance parameters. Determine which deployment-wide parameters might be explicitly set on only one side. If the other side commits shared defaults first, the replica starting later will not automatically add its explicit settings.

For example, after an administrator changes the global recall weights, API replicas that have refreshed their snapshots use the new weights for hybrid searches that rely on defaults. Replicas still awaiting a refresh use the old weights. Once all processes have refreshed, new requests and newly dispatched tasks that rely on those defaults use the same weights.

For example, after a change to the shared Generation model, all API and background processes that use it must restart and pass validation. During a rolling restart, replicas that have restarted use the new model, while the others still use the old one. If only the independent Rerank endpoint for `server-a` changes, only the affected processes using that instance configuration need to restart.

**Coordinating restarts for static parameters.** All API and background processes must use the same automatic approval lists. Processes that issue or verify Memory restoration preview tokens must share the same signing key and key ID. Operators should coordinate restarts of the affected processes to avoid applying different rules concurrently.

Operators should also coordinate restarts when the deployment cannot tolerate temporary differences in the Source content limit, the per-Artifact Tag limit, or the Memory write gate's enabled state, mode, hold decision or threshold. When changing a model, endpoint or credentials, verify the destination and credentials before restarting as described in Section 10.3. Changes to processing capabilities still require the maintenance procedures in Section 12.4.

Unified configuration management does not orchestrate restarts. A Supervisor may cancel in-flight Worker tasks during shutdown. Operators cannot assume that all tasks will finish before shutdown.

Dashboard and Desktop submit changes through Core and query parameter values and pending restart status as needed. ~~Gateway reads approved shared parameters from Core at startup and applies changes on restart.~~ Gateway retains its own deployment settings (Section 11.4).

### 9.2 Configuration revision and effective values

We write the shared and instance configuration revisions as `(shared revision, instance revision)`. A single process can have three different revision pairs.

| Revisions | Purpose |
|---|---|
| Revisions loaded at process startup | Determine whether static parameters require a restart under Section 8.4. Dynamic refreshes leave these revisions unchanged |
| Revisions of the last snapshot ConfigManager successfully loaded | Determine which version of the dynamic business parameters new requests and newly dispatched tasks use |
| Revisions each Supervisor last applied successfully | Identify the rules each Supervisor currently uses. These revisions can lag behind the process's snapshot |

In the example from Section 6.2, the revisions for `server-a` change from `(10, 4)` to `(11, 5)` and those for `server-b` from `(10, 7)` to `(11, 7)`. Each replica can use the new weights for new requests once it refreshes its snapshot. Only the queue capacity change for `server-a` requires a restart. In `dedicated` mode, the Supervisors for `server-a` might be in the following states.

| Supervisor | Last successfully applied scheduling revision | Next cycle |
|---|---:|---|
| Memory | `(11, 5)` | Continue dispatching under the new concurrency limit |
| Profile | `(11, 5)` | The rules are unchanged. Continue checking on the original schedule |
| Topic Memory | `(10, 4)` | The Supervisor could not apply the new rules. Keep the old rules and retry before the next scheduling cycle |

In `global` background processing mode, one Supervisor manages all bindings. It switches the entire set of scheduling rules together or retains all the old values. Neither mode requires a database revision record for each Family.

Replicas using the same `config_id` may restart at different times. Each process determines its own pending restart status under Section 8.4 without a separate instance status table.

### 9.3 Worker consistency

PC currently sets the Worker configuration when [assembling background processors](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L1098-L1119). To let background tasks pick up new values, the dispatching process must determine the dynamic business parameters for each task at dispatch. Workers do not poll configuration revisions.

| Required settings | Value used at dispatch |
|---|---|
| Scheduling limits and Worker timeouts | Instance parameters applied by the dispatching process's Supervisor. For example, Memory concurrency comes from `memory_max_workers` for the current `config_id` |
| Dynamic business parameters such as recall weights | The dispatching process takes the values the task needs from its current snapshot. Recall weights come only from the `global` configuration |
| Static parameters such as queue capacity and model selection | The values actually in use by the dispatching process. Values pending restart cannot be used early. Workers never select a `config_id` or initialize configurations themselves |

In the example from Section 7.3, the default vector weight for hybrid search becomes 1.5 for Topic Memory tasks dispatched after the process refreshes its snapshot. Previously dispatched tasks keep their original values. The relevant Supervisor independently applies the Memory concurrency limit changed in the same batch.

The Worker keeps the task parameters it received at dispatch throughout that execution. To prune decision observations, the Worker first checks for expired records using the retention period received at dispatch, then confirms the latest policy before deletion as described in Section 8.3. Even when reusing a Worker process, the dispatching process obtains the settings for each task at dispatch as described in the table above. Retries, recovery, and takeover across processes must first honor persisted inputs, budgets, progress, and task commitments. At redispatch, only dynamic parameters left open by the task contract take their values from the current snapshot.

See [Topic Memory background processing](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/topic_memory_processing.py) and [Search fusion rules](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/persistence/topic_memory.py).

### 9.4 Leases and processing ownership

Both `global` and `dedicated` background processing modes reuse the existing Lease and ownership checks. Changing a scheduling interval, concurrency limit, or timeout does not reassign a Lease.

Each background process loads and refreshes its configuration independently. The Leader scans for work and adds it to the queue. With the default `memory` queue, the Leader dispatches tasks. With a `database` or `redis` [shared queue](https://github.com/oceanbase/powercontext/blob/8ce80944f27e3622f902bb17ce3a024eaa5969c8/docs/zh/docs/operate/configuration.md#L309-L316), both the Leader and Standby processes can consume tasks. Each process uses its own instance configuration for Worker concurrency limits and timeouts.

When leadership changes, the new Leader checks the configuration revisions in the primary database and refreshes its snapshot if needed. It confirms that it has applied the latest scheduling rules before resuming scanning and queueing from persisted progress. Tasks already claimed continue under the existing rules.

`config_id` leaves the scope of Lease contention unchanged. Changes to processing mode, capabilities, and bindings remain subject to existing maintenance requirements.

See [Background processing and scheduling contract](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1515_artifact_processing_supervisor.md).

### 9.5 Failures when applying parameters

- If ConfigManager fails to load the initial dynamic configuration, Server cannot become ready.
- If a revision check fails, a required record is missing, or a parameter read fails at runtime, ConfigManager keeps the last successfully loaded snapshot and its revisions. It retries periodically and reports the problem until it recovers. Ordinary business requests and newly dispatched tasks continue to use that snapshot.
- If a Supervisor fails to apply its initial rules, it suspends scanning, queueing, and dispatch. If it fails to apply subsequent changes, it keeps its existing rules and applied revisions and retries independently. Other Supervisors are unaffected. A new Leader must still meet the requirements in Section 9.4.
- If the snapshot cannot supply the valid parameters a task requires, suspend dispatch and preserve the task and its remaining budget. This does not count as a Worker execution.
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
- Initial setup and upgrades write only non-sensitive fields explicitly allowed by the parameter definitions. Validation results, error messages, logs, and metrics must exclude credentials.
- Arbitrary JSON, request headers, and service URLs containing authentication information cannot be used to write credentials indirectly.

Section 11.5 describes the existing management paths for Desktop connection credentials and local model credentials.

### 10.3 Permissions and risks when changing model service endpoints

**Current behavior**　Core has no remote API for changing model service endpoints. Operators configure endpoints and credentials. When checking or updating Generation or Embedding connections, local Ops [allows reuse of existing credentials only for the original endpoint](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/ops/model_configuration.py#L584-L645).

**Proposed change**　Administrators with `server.admin` can change the Generation, Rerank, and Decision endpoints, which gives them control over where inference data and existing credentials are sent. Even if the new service rejects authentication, it may already have received the original service's credentials. Deployment operators should grant this permission only to trusted administrators.

Model selection can change the actual request destination even when the endpoint fields stay unchanged. For example, when [Rerank](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L1945-L1968) switches from reusing Generation to a model of its own without a separate endpoint, requests may move from the custom Generation endpoint to the provider's default endpoint. The same applies to [Decision](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L2074-L2096).

Core does not require a new API key when an endpoint changes. Before restarting the affected processes, administrators should verify that the new endpoint is trusted and the credentials are valid for it. If necessary, they should update the credentials through the existing deployment interface.

---

## 11. Configuration by module

### 11.1 Server

The “Proposed behavior” column describes the changes under consideration. Parameters marked as dynamic candidates can support live updates only after passing the checks in Section 4.4. Until a parameter comes under management, its existing behavior stands.

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Database backend type | Deployment settings | `readonly`, read-only mirror | Show only the backend type. Omit the connection string and data directory |
| Instance configuration identifier `config_id` | No such setting today | New deployment parameter, `readonly` | Read `POWERCONTEXT_SERVER_CONFIG_ID` at startup. Use `default` when omitted |
| Log level | Loaded at startup | `server`, initially static | Revisit live updates when all processes that emit logs can reliably adjust their levels |
| HTTP concurrency limit `max_concurrent_requests` | Loaded at startup | `server`, dynamic candidate | Apply the new limit to subsequent requests. Lowering it leaves in-flight requests running |
| Request body limit for regular HTTP requests `max_request_body_bytes` and limit for plugin API request bodies and binary responses `plugin_api_max_body_bytes` | Loaded at startup | `global`, dynamic candidates | Set the two limits separately. Each replica applies the appropriate limit to subsequent requests |
| Plugin host process limits `plugin_host_processes` and `plugin_total_host_processes` | Loaded at startup | `server`, dynamic candidates | Adjust the per-plugin and total process limits for each instance |
| Plugin directory rescan interval `plugins_rescan_seconds` | Loaded at startup | `server`, static | Use the new interval after restart |
| Source content limits | Loaded at startup | `global`, static | Keep write validation consistent with published limits |

HTTP listeners, UDS, access control mode, the Dashboard toggle, log output settings, metrics, and tracing remain under their existing management interfaces. The unified configuration interface does not display these settings.

The built-in Server supports HTTP and UDS. External infrastructure such as a proxy terminates HTTPS. See [Deploy Server](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md).

The deployment environment always supplies the settings needed to connect to the primary database. PC [initializes logging](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py#L894-L914) before [checking storage readiness](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/factory.py#L223-L235). This proposal uses the product's default log level early in startup and applies the configured level once the primary database is ready.

### 11.2 Runtime

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Full-text and vector recall weights | Loaded at startup | `global`, dynamic candidate | Respect explicit request fusion policies and cover reads by both requests and background tasks |
| Recall thresholds and expansion rounds | Loaded at startup | `global`, dynamic candidate | Use one set throughout a request and preserve existing constraints |
| Context assembly limits | Loaded at startup | `global`, dynamic candidate | Share the overall request limit across all Scopes |
| Memory reranking toggle | Loaded at startup | static | Validate model dependencies and runtime resources |
| Memory write gate | Loaded at startup | static, enable individual settings later | Keep decision and privacy boundaries consistent |
| Tag count limits | Loaded at startup | `global`, static | Keep the existing limits on the number of tags per Artifact and per query |
| Worker concurrency limit | Configured per Family and loaded at startup | `server`, dynamic candidate | Adjust only subsequent dispatches and preserve existing queues and in-flight tasks |
| Automatic processing intervals for Memory, Topic Memory, and Experience | Each uses its own interval | `global`, dynamic candidates | Reuse existing processing capability checks and checkpoints |
| Profile scheduling toggle `profile_schedule_enabled` | Loaded at startup | `global`, static | Apply the new toggle after restart. Automatic scheduling still requires the Scope's Profile Policy to allow it |
| Profile schedule `profile_cron` and `profile_timezone` | Loaded at startup | `global`, dynamic candidates | When scheduling is enabled, use the new rules to calculate the next trigger time |
| Worker timeout | Configured per Family and loaded at startup | Proposed for `server`, dynamic candidate | Preserve established deadlines and budgets during takeover and retries |
| Dream pending task limit and budget | Loaded at startup | `global`, dynamic | Read both from the same snapshot taken at the start of the request, as described in Section 8.3 |
| Decision observation retention period `decision_observation_retention_days` | Loaded at startup. Prune when appending records | `global`, dynamic | Use the snapshot to decide whether pruning is needed and confirm the latest policy before deletion, as described in Section 8.3 |
| Source processing window limits for Memory, Experience, Profile, and Topic Memory | Loaded at startup | `global`, dynamic candidates | Apply the limits only to new windows. Preserve existing processing ranges and progress |
| Scope cache capacity `scope_cache_size` | Loaded at startup | `server`, dynamic candidate | Adjust the in-process Scope cache limit for each instance |
| Statistics queue capacity and generation concurrency `generation_concurrency` | Loaded at startup | `server`, static | Initialize resources with the new capacity and concurrency limit after restart |
| Generation concurrency within a Topic Memory Worker `topic_memory_generation_concurrency` | [Added after the design baseline and loaded at startup](https://github.com/oceanbase/powercontext/blob/b48f1089342468e039fd708cafb78b116924ed92/src/powercontext/builtin/runtime/config.py#L329) | `server`, dynamic candidate | Apply the new limit to newly dispatched tasks |
| Vector backfill | [Added after the design baseline and loaded at startup](https://github.com/oceanbase/powercontext/blob/b48f1089342468e039fd708cafb78b116924ed92/src/powercontext/builtin/runtime/config.py#L306-L310) | `server`, static for the concurrency limit. Scan page size, request rate, commit batch size, and write interval are dynamic candidates | Preserve existing backfill progress |
| Background processing mode and declared capabilities | Deployment and maintenance settings | `readonly`, read-only mirrors | Read the processing declaration registered in the primary database. See Section 6.3 |
| Artifact processing queue type and connection settings | Specified at deployment | Keep under deployment management | No changes required |

**Recall and context assembly**

An explicit `fusion` option in an Atomic Memory or Topic Memory search request fully replaces the deployment-wide default weights. Only hybrid search uses the default weights, including when `auto` selects hybrid search. A zero weight only removes the corresponding channel's contribution to fusion. It does not establish that retrieval or vector computation is disabled.

A cross-Scope request shares one set of `global` parameters and checks access to each Scope separately. `context_assembly_max_entries` limits the total number of entries across all Sections in an explicit assembly request. `recall_gate_max_rounds` limits the additional rounds permitted when recall gating is enabled.

See [Recall weights and request fusion rules](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/configuration.md) and [Context assembly and Scope references](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/application.py).

**Automatic Artifact processing**

These parameters determine when automatic Artifact processing runs in the background. Section 8.3 separately defines configuration revision checks.

- Memory, Topic Memory, and Experience keep their own intervals. A positive number enables scheduling, `null` disables it, and both `0` and `false` are invalid intervals. See the example in Section 5.4.
- Profile keeps its own toggle, Cron expression, and time zone. Automatic processing for a Scope is permitted only when that Scope already has a Profile Policy with `generation_enabled=true`.
- Enabling scheduling requires the corresponding processing capability and binding. Otherwise the system rejects the change. Changes to capabilities or bindings still require maintenance.
- After an interval, Cron expression, or time zone changes, use the existing checkpoint to compute the next trigger time. Changes to the Profile scheduling toggle take effect after the relevant processes restart. Scheduling resumes from the checkpoint when reenabled. Disabling scheduling stops only new automatic admissions. Accepted tasks, retries, and explicit requests continue under their existing contracts.

See [Existing scheduling parameters](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L225-L306), [Automatic scheduling and processing capabilities](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py), and [Requirements for automatic Profile admission](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/use-profiles.md).

### 11.3 Inference

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Generation, Rerank, and Decision models and the Generation endpoint | Deployment settings. Local Ops also supports Generation | `global`, static | Changes take effect as each relevant process restarts. See Section 10.3 for permissions and risks associated with endpoint changes |
| Independent Rerank and Decision endpoints | Deployment settings | `server`, static | Load endpoints separately for each `config_id` and keep existing checks for consistency between models and endpoints |
| Embedding service endpoint and credentials for all models | Deployment settings, with partial support in local Ops | Keep existing interfaces and exclude these settings from unified management | Continue reading these settings from their existing sources |
| Embedding Profile | Server compares the Profile from deployment settings or an externally supplied model with the declaration in the managed vector database | `readonly`, display the existing declaration directly. A separate PR will improve Embedding Profile management | When connecting to an initialized managed vector database, Server reads model settings from its declaration |
| Embedding request options | Pydantic AI receives additional request parameters through `embedding_model_settings`. `embedding_send_dimensions` controls whether requests include `dimensions` | Keep these options in deployment settings, with no changes through the unified interface or live updates | Continue validating returned vectors against the dimension declared in the Profile even when requests omit `dimensions` |
| Model call timeouts, request counts, context windows, and token budgets | Initialized with model resources | `global`, static | Preserve existing Inference value and budget rules and the budgets of accepted tasks |
| Embedding batch size `embedding_batch_size` | Initialized with model resources | `server`, static | Set the maximum number of texts per request for each instance. Per-text and per-batch token limits remain shared across the deployment |
| Inference privacy policies | Deployment settings | Keep existing interfaces for now | Allow changes only when protection policies can take effect consistently across components |

#### Model selection, service endpoints, and startup validation

**Current behavior**　Before reading the primary database, Server [checks that models, endpoints, and request headers are configured consistently](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L803-L885). For example, specifying a Generation endpoint requires a Generation model. Rerank and Decision each use the Generation model unless configured with a model of their own.

**Proposed change**　The full model identifiers in `generation_model`, `rerank_model`, and `decision_model` and the endpoint in `generation_base_url` are shared across the deployment. Store `rerank_base_url` and `decision_base_url` separately for each `config_id`. Store `null` for any endpoint that was not explicitly set. Do not write endpoints resolved at runtime to the table.

Existing validation rules require an explicit model for any workload with its own endpoint. Removing an independent Rerank or Decision model requires an empty endpoint for that workload across all `config_id` values. When Rerank or Decision has no explicit model, both its model and endpoint remain `null`. At runtime, it uses the shared Generation model and endpoint.

At startup, Server combines the shared model settings and the independent endpoints for the current `config_id` with credentials and other deployment settings, then runs the full set of existing Inference checks. Each replica must still satisfy the processing capabilities registered in the primary database and the constraints of existing tasks. Operators no longer need to repeat managed model identifiers or endpoints in the environment.

When processing capabilities are not explicitly declared, Server first resolves the Generation model, then [infers the processing capabilities](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/processing_registry.py#L47-L69) and checks them against [the declaration in the database](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/persistence/migrations/server_resources/server_domain.py#L143-L150).

#### Storing and using the Embedding Profile

**Current behavior**　The [managed vector database](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md#L107) already records the Profile ID, model, dimension, distance metric, and normalization method. Service endpoints and credentials are outside the Profile.

**Proposed change**　On routine startup, each replica reads the same declaration directly. Operators no longer need to repeat these five settings in the deployment environment. The unified interface displays the full declaration as read-only. It cannot change the Embedding model or any other Profile field.

**Recall weights change the ranking of search results. Embedding parameters can change the vectors themselves.** Section 11.2 covers recall weights. Server will still refuse to start if the new settings are incompatible with existing data. A separate RFC will cover vector space changes and migration of existing data.

This proposal provides no model migration, vector recomputation, or credential management. Section 11.5 explains how existing local model settings interact with Server startup checks.

### 11.4 Gateway

**Gateway remains independently deployed. Gateway settings are outside the scope of unified configuration management.** One Core can serve several Gateways with different default Scopes, concurrency limits, and collection toggles. A request without an explicit Scope uses the default of the Gateway that receives it. Consolidating these settings into one Server configuration could change request attribution and collection behavior.

~~Core centrally provides the manageable Gateway parameters.~~

| Settings | Current behavior | Proposed behavior | Required changes |
|---|---|---|---|
| Listen address and port | Gateway environment | ~~readonly~~ Keep existing interface | Preserve independent startup |
| Core endpoint | Gateway environment | Keep existing interface | Use local deployment inputs at startup |
| Default Scope | Gateway environment | ~~static~~ Keep existing interface | Keep the Scope consistent throughout the request |
| Request concurrency limit | Gateway environment | ~~static~~ Keep existing interface | Initialize capacity limits on restart |
| Retry count and related runtime parameters | Gateway environment | ~~static, enable individual settings later~~ Keep existing interface | Preserve existing retry safety constraints |
| Context injection and collection toggles | Gateway environment | ~~static, enable individual settings later~~ Keep existing interface | Keep behavior consistent throughout request processing |

#### Gateway startup and capability discovery

Gateway queries Core for service capabilities at startup.

In deployments with mandatory target binding, Gateway refuses to start if it cannot verify the required capabilities and identities. In other compatible deployments, failed capability discovery at startup can leave model routes unavailable until a restart and successful discovery.

**How Core configuration changes affect Gateway**

**Current behavior**　Gateway discovers a subset of Core's service capabilities and capacity limits only at startup. When Core changes these values, Gateway must restart to retrieve them.

Request parameters configured independently in Gateway must still satisfy the limits currently in effect in Core. For example, if Core lowers the context assembly entry limit below the number of entries Gateway requests, Core rejects that assembly request.

**Future improvement**　Gateway should proactively refresh Core's service capabilities and capacity limits at runtime through the existing discovery API. After validation, Gateway would use the updated values for subsequent requests. This improvement will be pursued separately.

See [Gateway request scope](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/gateway/README.md), [Install Gateway](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/install-gateway.md), and [Deploy Server](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md).

Gateway continues using its own environment settings. It does not query the unified configuration API or participate in import or revision synchronization. The following constraints always apply.

- Never connect directly to the configuration database.
- Leave Core's policy decisions to Core.
- Never transmit upstream credentials through the unified configuration API.
- Never bypass the two-phase checks before sending and before releasing.
- Never resend a model request with an indeterminate outcome because of a configuration update.

#### Proposed Core-hosted Gateway configuration (not implemented in this release)

Core would store and return Gateway settings by `config_id`. Multiple replicas could share one configuration. Gateways that need independent settings would use different `config_id` values. Gateway would continue to validate routing rules and select the upstream for each request.

- **Candidates for Core management**　Non-sensitive settings such as model routes, upstream service addresses, the default Scope, request concurrency limits, and context injection and collection toggles.
- **Local settings**　Each replica would supply its own listen address and port, Core endpoint, and all authentication credentials.

**Startup and first-time initialization**

Gateway would continue to authenticate to Core with `PC_GATEWAY_CORE_TOKEN`. Core would look up the `config_id` bound in advance to the authenticated service principal. That principal could only read the associated configuration or initialize it if it does not yet exist.

```text
      Read local Gateway deployment settings
                         │
                         ▼
         Connect to Core and authenticate
                         │
                         ▼
      Query settings for the bound config_id
                         │
                         ├── Initialized ─────────────────┐
                         │ Core confirms no config exists │
                         ▼                               │
 Read local environment variables and config files       │
                         │                               │
                         ▼                               │
Prepare initial managed values without credentials       │
                         │                               │
                         ▼                               │
            Initialize via the Core API                  │
                         │                               │
                         └───────────────┬───────────────┘
                                         ▼
                         Use the settings returned by Core
                                         │
                                         ▼
                       Merge with local deployment settings
                                         │
                                         ▼
                     Validate and initialize runtime resources
```

Gateway would submit initial values only when Core explicitly reports that the configuration is uninitialized. If authentication or the query fails, Gateway must not start initialization. If multiple replicas initialize the same configuration concurrently, the first complete set of values that Core successfully saves takes effect. The other replicas read that same set.

**How configuration changes take effect**

After initialization, Gateway would ignore local environment variables and configuration file entries for managed settings at startup. An administrator would make a single change through the unified configuration interface. Each replica sharing that `config_id` would adopt the new value on its next restart. For example, after an upstream address change, restarted replicas would use the new address while replicas still running would continue to use the old one.

**TODO**　Define which settings Core would host, how to bind a service principal to a `config_id`, how to restrict credential use when upstream addresses change, and how Gateway should handle startup when Core is unavailable.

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
- Once these settings come under management, Desktop uses Core to change the deployment-wide Generation, Rerank, and Decision model identifiers and the Generation endpoint. It also uses Core to set independent Rerank and Decision endpoints for a specified `config_id`. Local interfaces continue to manage the Embedding endpoint, credentials for all models, service ports, and startup options.
- Desktop still requires users to re-enter the API key when changing a local model service endpoint. Local Ops runs preflight checks using the shared model settings, the independent endpoints for the current `config_id`, and local credentials. Switching or restoring a local environment file must preserve managed parameters.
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

**Server writes the initial values for each configuration on first use.** Database migrations for unified configuration management only create or change the table schema.

### 12.1 New installations

1. **Prepare deployment settings.** Continue using `config init` offline to generate `.env` or inject settings directly through the deployment environment. Before first startup, assign a distinct, stable `POWERCONTEXT_SERVER_CONFIG_ID` to each Server that needs independent settings. Servers that omit it share `default`. The wizard needs no advance database connection.
2. **Initialize the database.** The first local startup can initialize an empty persistent SQLite or embedded SeekDB database. OceanBase retains its explicit `server db-migrate` maintenance procedure. When creating a vector database, follow the existing procedure to validate and register the Embedding Profile.
3. **Initialize settings.** Once the tables are accessible and have the expected schema, Server determines separately whether the shared configuration and the current instance configuration need initialization, as described in Section 12.3.

See [Configuration wizard](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md) and [Database initialization and readiness checks](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md).

### 12.2 Upgrading from an older version

When the existing database requires migration, follow the established procedure to suspend writes and run an explicit upgrade. `server db-migrate` does not write initial values for managed writable parameters. When upgrading from a release without unified configuration management, prepare deployment settings as follows before the first startup of the new Server version.

- **Preserving instance differences.** Assign distinct, stable `POWERCONTEXT_SERVER_CONFIG_ID` values to Servers that require different parameter values. Keep their existing explicit settings. Each identifier initializes independently on first use, even if the shared configuration was initialized earlier.
- **Sharing an instance configuration.** Use the same identifier or omit it everywhere to use `default`. The first replica to commit successfully determines the initial values for that identifier. **If instance parameters differ in the old deployment, the system cannot automatically preserve those differences unless the Servers use different identifiers.**
- **Deployment-wide parameters.** Each has just one value even across different identifiers. Choose a common value before upgrading and configure it on every replica that might initialize the shared configuration first. If the first replica to commit leaves the parameter unset, the explicit values on other replicas will never be imported for that parameter.

**For a primary database that already uses unified configuration management, the new Server version checks and upgrades the configuration on first startup.** Even if the database schema is unchanged, Server checks the shared configuration and all initialized instance configurations together, without waiting for each instance to start.

Existing records retain their values and assignment flags. Server writes defaults only for managed writable parameters that the product has introduced since the last check. It marks them with `is_explicit=false` and ignores deployment settings for those parameters. Changes to product defaults never rewrite existing records automatically. If a release needs to update existing default assignments, it must explicitly identify the parameters and scopes and update only writable records with `is_explicit=false`, preserving explicit assignments.

When multiple replicas start concurrently, only one replica commits the upgrade for that primary database. The others read the committed result. Server commits the parameter changes, the corresponding `revision` values, and the `software_version` in the `global` record in one transaction. If the check finds no configuration changes, Server updates only `software_version` and leaves every configuration's `revision` unchanged.

**Preserve custom values when taking over existing settings.** The first official release of unified configuration management must onboard all parameters in this RFC whose deployment values need to be preserved. Each parameter initializes when its configuration is first used. Any later release that brings other existing settings under management must define a compatibility policy before taking them over. It must never simply replace custom values with product defaults.

### 12.3 Server startup and restarts

At each startup, Server determines `config_id` from the deployment environment. Once the primary database is ready, Server uses the composite unique key of `pc_config_head` to look up two revision records, one for the shared `global` configuration and one for the `server` configuration of the current `config_id`. **A revision record indicates that the corresponding configuration has been initialized.**

When initializing the shared configuration, Server writes its own software version to `software_version` in the `global` record. If the shared configuration already exists, Server compares the versions as follows.

| Current Server software version | Behavior |
|---|---|
| Newer than the stored version | Complete the configuration upgrade check in Section 12.2 before using the upgraded configuration |
| Same as the stored version | Skip the upgrade check. There is no need to scan the parameter table or check for missing parameters individually |
| Older than the stored version | Never lower `software_version` or initialize a new `config_id` using the older version's parameter definitions |

When restarting with the same software version and an initialized `config_id`, Server reads parameters as needed without writing to the configuration tables. On first use of a new `config_id`, a Server running the version recorded in the database initializes that instance configuration under the rules below.

#### Initial setup

For every managed writable parameter in this configuration, use the explicit startup setting if provided and mark it with `is_explicit=true`. Otherwise, use the current release's default and mark it with `is_explicit=false`.

Server combines the initial values with existing configuration and deployment settings. It checks values and combinations under Section 7.3 and performs startup checks for models, vector spaces, and processing ownership. Once validation succeeds, Server writes all initial values, assignment flags, and the corresponding revision record in one transaction. When initializing the shared configuration, Server also writes the three read-only mirrors from Section 6.3 in the same transaction. **If any write fails, the entire transaction rolls back.** Section 9.1 covers concurrent initialization by multiple replicas.

The startup result lists the selected `config_id` and the parameter name, scope, and assignment source for each newly created record. It excludes the raw environment and credentials.

#### Configuration sources for initial setup

| Scenario | Source used when each configuration is first initialized |
|---|---|
| `server run` | For applicable parameters, startup options take precedence over the process environment, which takes precedence over the selected `.env` |
| Native personal service and local Ops | Use the protected file referenced by the service registration. Retain file identity checks and leave the original file unchanged |
| `db-migrate` | Command inputs serve only the existing maintenance procedure. They never supply initial values for the parameter table |
| Container or Kubernetes deployment without an environment file | Use the explicit settings the deployment system injects into the current Server process |
| SDK settings supplied directly by an application | Other processes cannot infer them from deployment files. No automatic import |

Initial setup follows the precedence and alias rules of each startup entry point. Values written to the file by the wizard, entered manually, or injected by the deployment environment all count as explicit settings. Once a configuration has been initialized, these sources no longer assign its values. Server still reads `POWERCONTEXT_SERVER_CONFIG_ID` at every startup.

Initial setup leaves the original file intact. Users need not register a personal service again just because old keys remain. Existing service registration requirements still apply to software upgrades and other deployment changes.

See [Personal service registration and updates](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md), [Configuration switching in local Ops](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/local-server-ops.md), and [Unified database migration contract](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1771-unified-database-migrations.md).

#### Examples of initial setup and upgrades

Unless otherwise specified, the examples below describe the first initialization of the configuration that contains the parameter.

| Scenario | Result |
|---|---|
| `memory_max_workers` explicitly set to 8 | Write `memory_max_workers=8` for the current `config_id` |
| The current instance configuration is initialized, `memory_max_workers` is 3, and startup settings specify `memory_max_workers=8` | Keep 3 and its existing assignment flag |
| Aliases `artifact_processing_max_workers` and `artifact_processing_worker_timeout_seconds` | Write `topic_memory_max_workers` and `topic_memory_worker_timeout_seconds` respectively for the current `config_id`. Other Families are unaffected |
| `memory_schedule_seconds` or alias `schedule_seconds` explicitly set to 60 | Write `memory_schedule_seconds=60` in the `global` configuration |
| Old Topic Memory or Experience scheduling interval explicitly set to a positive number | Preserve the original parameter name and interval for that Family |
| An interval explicitly set to `null` in a form recognized by the original entry point | Write `null` with `is_explicit=true` and disable automatic scheduling for that Family |
| Interval unspecified | Write the default `null` with `is_explicit=false`. Automatic scheduling for that Family is off by default |
| Explicit assignment to `profile_schedule_enabled`, `profile_cron`, or `profile_timezone` | Apply only to `profile`. Leave other Families unaffected |
| `profile_max_concurrency` explicitly set to 4, equal to the old default | Write `profile_max_workers=4` for the current `config_id` with `is_explicit=true` |
| Both `server-a` and `server-b` are initialized. Version 1.7.1 introduces a `server` parameter with a default of 1.5. Only the replica using `server-a` starts the new version | Write 1.5 with `is_explicit=false` for both instance configurations. Update `software_version` in the `global` record to 1.7.1 |
| Upgrade from 1.7.1 to 1.7.2 with no configuration changes | After the first check, update only `software_version` to 1.7.2. Restarts on the same version skip the upgrade check |
| Startup settings specify only the Generation model | Write `generation_model` to the `global` configuration. The defaults for `rerank_model`, `decision_model`, and `generation_base_url` are `null`. For the current `config_id`, `rerank_base_url` and `decision_base_url` also default to `null` |
| Startup settings specify the Generation model, service endpoint, and API key | Write `generation_model` and `generation_base_url` to the `global` configuration. Continue reading the API key from the deployment environment and keep it out of the parameter table |
| Existing managed vector database | Retain the existing Profile compatibility checks. Refuse to start on incompatibility and never overwrite the declaration with deployment inputs |
| Two replicas omit `config_id` and specify Memory concurrency of 8 and 3 respectively | Both share `default`. If the replica specifying 3 commits first, both read 3 |
| The shared configuration and `server-a` are initialized. On its first startup, `server-b` specifies Memory concurrency of 8 and different recall weights | Write concurrency of 8 for `server-b`. Ignore the supplied shared recall weights and keep the database weights. Leave `server-a` unchanged |
| Old and new names in the same source have conflicting values during initial setup | Follow the startup entry point's validation rules and require the ambiguity to be resolved first |

For the existing precedence rules, see [Server startup](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py#L848-L868), [Server configuration loading](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/configuration.py#L166-L217), [Database maintenance interface](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/database_migration.py#L185), [Configure the Server environment](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md), and [Runtime aliases](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L125-L151).

#### Routine restarts

When reusing an initialized `config_id`, Server ignores legacy environment variables, file assignments, and aliases for managed writable parameters without validation or warnings.

For example, the environment may still contain `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=0`. On first initialization of the current instance configuration, 0 fails validation. Once the instance configuration for that identifier has been initialized, Server ignores the environment variable. If the table contains 3, Server keeps using 3.

Startup retains existing checks for storage readiness, vector space compatibility, and processing ownership. Processes read static parameters from the table to initialize resources. Each Server process loads and refreshes its dynamic configuration snapshot under Section 8.3. Workers receive dynamic business parameters at dispatch under Section 9.3.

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
| Proposed values or combinations violate existing constraints | Report the parameter, visible scope, and rule directly and reject the batch. For example, the two recall weights cannot both be zero |
| Transaction failure during a save | Roll back the parameter records and configuration revision together |
| Revision lookup, initial setup, or the configuration upgrade check fails at startup | Report the error and keep Server from becoming ready. A failed lookup does not mean a configuration is uninitialized. On the next startup, follow Section 12.3 to determine whether to initialize or upgrade the configuration |
| Failure to load or refresh dynamic configuration, including missing required records | An initial load failure prevents readiness. If a refresh fails, keep the last valid snapshot and retry as described in Section 9.5 |
| Invalid combination discovered at runtime | Fail dependent operations explicitly without silently switching to defaults |
| A Supervisor cannot apply its rules or a task lacks required parameters | See Section 9.5 |
| A managed static parameter prevents startup | Stop the service and correct the configuration records directly in the primary database, as described in Section 13.1 |

Configuration changes follow existing parameter constraints. The modules responsible for storage, models, and processing ownership continue to perform their established checks.

### 13.1 Recovering from startup failure

When a managed static parameter prevents Server from starting, an administrator stops the service and edits `pc_config_parameters` directly in the primary database. Use `level`, `config_id`, and `name` to identify the record to correct.

In one transaction, correct `value`, set `is_explicit` to `true`, and update the corresponding `revision` in `pc_config_head` and the parameter's `value_revision` under Sections 6.2 and 8.4. Restart Server to run the normal startup checks.

Storage readiness failures and incompatible vector spaces remain subject to existing maintenance requirements. Configuration recovery must leave existing domain data untouched.

This proposal adds no separate emergency diagnostic mode. A future design can address it if a concrete need arises.

---

## 14. Design tradeoffs

This proposal draws on how OceanBase parameter management separates parameter definitions, persisted settings, and actual effective values. It simplifies that approach to fit current PowerContext deployments.

| Area | Choice | Rationale |
|---|---|---|
| Storage | Each managed primary database holds one shared configuration and one instance configuration per `config_id`, each with its own revision record | Reuse two tables and detect initialization and changes independently |
| Categories | One `section` column | Simplify management and queries |
| Parameter names | Flat, globally unique names with distinct names for each Family | Query directly by existing names without a separate Family identifier |
| Scope | Each writable parameter has a fixed scope of `global` or `server`. The latter uses `config_id` | No inheritance or override precedence. Revisit storage if Scope-specific assignments become necessary |
| Independent instance settings | Operators specify a stable `config_id`. Omitting it selects the shared `default` instance configuration | Support individual settings and sharing within groups. Assign identifiers to distinct instance configurations before upgrading |
| Reads | Each Server process refreshes its dynamic configuration snapshot when revisions change. Ordinary business requests and task dispatch read directly from that snapshot | Avoid a database query for each request or task. Replicas may briefly use different revisions |
| History | No separate history table for now | Limit the complexity of storage and recovery |
| Sensitive credentials | Excluded entirely from unified management | Reuse existing deployment and local credential paths |
| Live updates | Enable one parameter at a time | Manage resource lifecycles and operational risks |
| Domain settings | Reuse existing domain management mechanisms | Preserve existing version and permission contracts |

### 14.1 Why keep a configuration version table?

Settings change infrequently, but each Server process still checks for changes periodically. Consider a process that uses 24 dynamic parameter records, checks every 5 seconds, and detects one change per day. A refresh takes one extra query to retrieve the parameters and their revisions. The table compares only periodic checks and refreshes. It excludes startup, Leader takeover, and retries after failures.

| Approach | Read per check without changes | Daily queries | Records returned per day |
|---|---|---:|---|
| A. Read `pc_config_head` first | 1 shared revision and 1 instance revision | 17,281 | 34,560 revision records from periodic checks, plus 24 dynamic parameter records and their revisions at refresh |
| B. Read dynamic parameters directly | 24 dynamic parameter records | 17,280 | 414,720 dynamic parameter records |

**The design adopts approach A.** A single query retrieves both revision records. Both approaches have the same regular polling frequency. A reduces the volume of data usually returned and parsed at the cost of one extra read per relevant revision change detected and maintaining revisions in the write transaction. The difference in record counts cannot be translated directly into a latency improvement.

A local comparison used persistent databases and simulated configuration tables. **Approach A read only one revision record per check in that comparison. The timings below do not measure the proposed two-record read.** The tables contained 100,000 unrelated Scope records and 24 scheduling parameters. Each database was closed and reopened after the writes, with normal caching enabled. Each approach used 4 staggered tasks querying every 5 seconds, collecting 48 samples per approach on each backend.

| Single read with no configuration change | Median latency for A | Median latency for B |
|---|---:|---:|
| Persistent SQLite | 2.85 ms | 3.37 ms |
| embedded SeekDB | 5.19 ms | 6.22 ms |

A had lower median latency on both backends, with no consistent advantage in tail latency. For example, SQLite P95 was 11.37 ms for A and 9.29 ms for B. This small sample illustrates the tradeoff only. It does not cover cold caches, a real OceanBase cluster, or concurrent production workloads. Actual overhead still needs verification under the deployment's connection and storage conditions. The test used simulated tables. It was not rerun with the three-column unique key in this proposal.

### 14.2 Why use a snapshot for business requests and task dispatch?

Ordinary business requests and task dispatch share a snapshot within each process. The number of periodic revision queries depends on the process count and the check interval. Creating a Dream task requires no additional configuration queries. Pruning decision observations requires one additional policy query only when the snapshot-based check finds expired records.

The tradeoff is that processes still check revisions while idle, and new requests that arrive after a save may briefly use the previous values. The proposed 5-second check interval does not guarantee that all replicas will apply a change within 5 seconds. This refresh mechanism is unsuitable for parameters that every replica must apply immediately after a commit.

---

## 15. Summary

Unified configuration management in PowerContext establishes three paths.

**The environment manages deployment settings.**

Database connections, listeners, process roles, the instance configuration identifier `config_id`, sensitive credentials, and settings that require maintenance migrations remain under protected deployment environments and maintenance procedures. Gateway keeps its independent configuration.

**The parameter table manages system runtime parameters.**

All onboarded parameters use consistent names and a single management interface. Each parameter takes its value independently according to its defined scope. The deployment shares `global` parameters. Each `config_id` has its own `server` parameter values without inheritance. Saving confirms the commit result. A query for a static parameter can show whether a restart is pending for the current process. Live updates take effect online, and the relevant processes load changes to static parameters on restart.

**The owning domain modules manage their settings.**

Prompts, Profile Policy, collection targets, and access control retain their existing persistence, permission, and version mechanisms.

Each managed Server primary database gains only two configuration tables. ConfigManager refreshes a dynamic configuration snapshot in each Server process. Ordinary business requests and task dispatch share the snapshot within that process. Each Supervisor applies its scheduling rules independently. Recall weights can be set only in the `global` scope. Model and vector space changes remain subject to existing compatibility constraints.
