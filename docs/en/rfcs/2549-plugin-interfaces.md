---
title: Plugin interfaces
description: Artifact plugins implement a few interfaces that PC Server calls when needed, with background calls in Supervisor Workers and synchronous calls in plugin host processes that core manages; callers use only the existing Source and Artifact APIs, and core manages only the two core data kinds and their consumption progress, without managing plugin lifecycle.
---

- Proposal Name: `plugin_interfaces`
- Start Date: 2026-11-08
- RFC PR: [oceanbase/powercontext#2549](https://github.com/oceanbase/powercontext/pull/2549)

# Summary

This proposal redefines PowerContext's third-party plugin model: plugins implement only a few fixed interfaces, and
PC Server calls them when it needs them. Callers never call plugins directly; they use the existing Source and Artifact
APIs exactly as they do for built-in capabilities.

- **Artifact plugins**: a plugin owns one Artifact family, implements `generate` to turn unconsumed Sources into
  Artifacts and `render_artifact` to give the default presentation, and may implement search and user changes. A plugin
  may bring its own Source types to record what users submit to it.
- **Plugin shape**: a plugin is a directory containing `plugin.py`, which assigns an `ArtifactPlugin` declaration object
  to `plugin`. The declaration lives in code; there is no separate manifest file. The plugin reads
  deployment-specific settings from environment variables.
- **How callers use plugins**:
  - Writing Sources of a plugin's own types uses the existing Source write API.
  - Reading and searching Artifacts use the existing Artifact APIs.
  - Creating, editing, merging, forgetting, and restoring plugin Artifacts also use the existing Artifact APIs. Core
    handles authorization, version checks, and provenance, then synchronously calls the matching plugin method; the plugin
    validates the content, maintains its own storage, and writes through the writer. An operation the plugin does not
    implement returns 422.
- **Execution**:
  - `generate` is a background call. It runs in Worker child processes managed by the Supervisor, reusing its existing
    isolation, timeouts, concurrency budgets, leader lease, and failure backoff.
  - `resolve` and Projections during Source writes, presentation, search, and user changes to plugin Artifacts are
    synchronous calls. They run in a long-lived **plugin host process** that core manages: each Server process starts one
    host process for each loaded plugin, and deployers do not manage it.
- **Writes**: an Artifact plugin performs its writes inside an `async with writer.transaction()` block. When the block
  ends, core commits the writes, the consumption cursor, and the completion acknowledgment together; an exception rolls
  everything back. Plugins can neither read nor change the cursor.
- **What core owns**: only `pc_sources`, `pc_artifacts` (including heads, lineage, merge records, lifecycle, handles, and
  tags), and their consumption progress. Plugins may have their own indexes and storage and manage them themselves. Core
  gives each plugin a dedicated storage area on the database backend the deployment uses, and lets plugins use the models
  Server has configured.
- **Lifecycle**: plugins load from a directory at Server startup, and changes require a restart. Each Server process
  records its active plugins only in memory and persists no plugin enabled state, registration generation, or
  management phase.

This proposal replaces the plugin contracts and management mechanisms of the
[Artifact plugin framework RFC #2175](2175-artifact-plugin-system.md). The old framework shipped in v1.5, but no plugins
for it have been published, so this proposal keeps no compatibility: the old plugin manifests, management APIs, and
plugin-management tables are removed, and custom Artifact data written by old plugins is not migrated. So that no data is
lost silently, the migration preflight refuses to upgrade while the old framework still holds data, and the deployer
exports and cleans it up on the old version first (reference section 10).

Standalone Source plugins, which only provide Source types or collect continuously from external systems (collection
targets, checkpoints, collecting on a device and reporting to a central Server), are out of scope. A follow-up proposal
defines them and replaces the [Source plugin framework RFC #2012](2012-source-plugin-system.md); until then the old Source
plugin framework stays unchanged.

This document describes the target design; it does not mean the mainline or a release already provides it. Interface
names and code examples illustrate the contract; the implementation determines the final syntax.

# Motivation

The existing Artifact plugin framework makes PowerContext carry a large amount of lifecycle management for third-party
plugins:

| Framework | Work Server carries for plugins |
| --- | --- |
| Artifact plugins (#2175) | `desired_state`, `phase`, `binding_generation`, and `last_error` in `pc_artifact_processing_binding_states`; seven management states and their transitions; the `enable-all / reload / enable / disable / unload` management APIs with `expected_generation` concurrency checks; registration generations that fence old Worker commits; content schemas and index definitions pinned in `pc_artifact_family_schemas`, with 409 on change; the framework builds, rebuilds, and tracks availability of custom declarative indexes |

Everyone pays for these mechanisms:

- **Plugin authors** must understand framework concepts such as bindings, generations, schema pinning rules, and index
  declarations before they can write a plugin.
- **Deployers** must write manifest files and use management APIs to get plugins into a runnable state.
- **Callers** must tell built-in capabilities from plugin capabilities and use different APIs for them.
- **Maintainers** must maintain state machines, concurrency fencing, schema and index governance, and recovery paths for
  third-party code; this code and its test surface are already larger than the plugins' own business logic.

What a plugin actually needs is to be called at the right time, receive the input it needs, and hand its results back to
core. Scheduling, isolation, consumption progress, and transactional commits are capabilities core already has; the
Supervisor already provides them for built-in Artifacts. Plugin models such as Dify's also show that letting the host
define the interfaces and when to call them, while plugins only implement the interfaces, is enough to support a large
number of third-party extensions.

Goals:

1. A plugin author writes only `plugin.py`: one declaration object and a few methods, without learning the internals of
   plugin management.
2. Callers are unaware of plugins: the existing Source and Artifact APIs apply equally to data plugins produce.
3. Plugin code runs only in child processes core manages (Workers or plugin host processes), so a plugin failure does
   not affect Server or other plugins.
4. Plugin results go into `pc_sources` / `pc_artifacts` and commit atomically with consumption progress.
5. Core manages only these two core data kinds and their consumption progress; content structure, indexes, and other
   storage belong to the plugin.
6. Plugin writes to core data go only through a writer core provides, which covers every generic Artifact write
   operation and keeps core's existing validation rules.
7. User changes to plugin Artifacts go through the plugin, so plugin-owned storage is updated together with the change.
8. Artifact generation can run on a schedule or be triggered by new Sources.
9. Users deploy a single Server; plugins load when Server starts.

# Guide-level explanation

## 1. Overall design

```mermaid
flowchart LR
    Caller["Application / Agent / Host"]
    subgraph Server["PC Server (core)"]
        SourceAPI["Existing Source APIs<br/>write Sources"]
        ArtifactAPI["Existing Artifact APIs<br/>read, search, change"]
        Sup["Supervisor<br/>schedules / triggers / budgets / backoff"]
        Core[("Core data<br/>pc_sources / pc_artifacts / cursors")]
    end
    subgraph Host["Plugin host process (long-lived, managed by core)"]
        Sync["resolve / Projections / render_artifact<br/>search_artifacts / create_artifact / ..."]
    end
    subgraph AW["Worker: Artifact plugin"]
        Generate["generate(request, writer)"]
        Tx["writer.transaction()"]
        Generate --> Tx
    end
    Caller --> SourceAPI
    Caller --> ArtifactAPI
    SourceAPI -->|"synchronous call"| Sync
    ArtifactAPI -->|"reads"| Core
    ArtifactAPI -->|"presentation, search, synchronous call"| Sync
    ArtifactAPI -->|"changes, synchronous call"| Sync
    Sync -->|"Source or Artifact writes, one commit"| Core
    Sync -.-> Own
    Core -->|"new Sources trigger"| Sup
    Sup -->|"unconsumed Source window"| Generate
    Tx -->|"Artifact writes, cursor, acknowledgment, one commit"| Core
    Generate -.-> Own[("Plugin-owned storage / models")]
```

The diagram has two paths, and one call runs only one plugin:

- **Generation path**: when new Sources enter the journal, Artifact plugins that consume them are marked as pending. The
  Supervisor dispatches a Worker with the Scope's unconsumed Source window and a writer; the plugin writes Artifacts in a
  write transaction block, and core commits them together with the cursor and the acknowledgment.
- **Synchronous path**: when a caller writes a Source of a plugin type, presents or searches plugin Artifacts, or
  changes a plugin Artifact, Server
  checks authorization and versions and then hands the request to the plugin's host process. The plugin performs the
  conversion or write there, and the result is committed in one transaction and returned to the caller.

Callers deal only with core's existing APIs:

| What the caller does | API | How the plugin takes part |
| --- | --- | --- |
| Submit a Source of a plugin type | Existing Source write API | The host process runs the plugin's `resolve` and Projections |
| Browse or read Artifacts | Existing Artifact read APIs | Not involved |
| Present or search plugin Artifacts | The presentation endpoint, the existing search API, Prepared Context | The host process runs `render_artifact` or `search_artifacts` |
| Create, edit, merge, forget, restore, undo a merge | Existing Artifact create and edit APIs, and the generic merge APIs | The host process runs the matching plugin method; an unimplemented one returns 422 |
| Tag, query by tag | Existing tag APIs | Not involved; tags are core data |

Responsibilities:

| Responsibility | Owner |
| --- | --- |
| Authentication, Scope authorization, public HTTP / MCP APIs, version checks and provenance for user changes | Core |
| When to call: schedules, trigger coalescing, Worker budgets, timeouts, backoff, leader lease | Core (the existing Supervisor) |
| Starting, reusing, terminating on timeout, and restarting host processes | Core |
| Reading inputs, providing the constrained write transaction, committing core data / cursor / acknowledgment in one transaction | Core (the plugin executor in the Worker or host process) |
| Allocating dedicated plugin storage, wrapping the models Server has configured | Core |
| Definitions and Projection computation for the plugin's own Source types; Artifact content structure, generation algorithm, presentation, search, validating user-submitted content, plugin-owned indexes and storage and their consistency | Plugin |
| Deploying plugin code, dependencies, and environment variables | Deployer |

Plugin code does one thing: given an input, produce a result or raise. Raising means failure and core commits no core
data; a background call retries the same input next time, and a synchronous call returns the error to the caller.

## 2. Plugin shape

Each first-party Server plugin in the PowerContext repository keeps its source under `plugins/<plugin-name>/` at the
repository root. A Python-only plugin may place `plugin.py` directly there. A plugin with a separately built Dashboard
keeps its frontend sources and build tools in `frontend/` and its `plugin.py`, Python modules, and built static assets
in `runtime/`. To install it, copy the contents of `runtime/` into the `<plugin-name>` subdirectory of the configured
plugins directory.

Server loads plugins from `POWERCONTEXT_SERVER_PLUGINS_DIR`. Each direct subdirectory is one plugin, and the directory name
is the plugin name. The directory must contain `plugin.py` and may contain other modules:

```text
/opt/powercontext/plugins/
├── knowledge-base/
│   ├── plugin.py
│   └── parsers.py
└── incident-report/
    └── plugin.py
```

`plugin.py` assigns a declaration object to the module-level variable `plugin`:

```python
plugin = ArtifactPlugin(family="incident-report", ..., setup=setup)
```

The declaration answers what core needs to know before it runs any plugin code: what the plugin provides (an Artifact
family and its own Source types), what it consumes, when to call it, and its resource limits. It is an ordinary Python object validated
by Pydantic; there is no YAML or other manifest file.

- **Deployment settings**: the plugin's own values that vary by deployment, such as credentials and external service
  addresses, are read by the plugin from environment variables in `setup`. Server neither stores, passes, nor logs them.
- **Resources core provides**: a plugin that needs a database or models does not configure them separately; it uses
  objects core wraps for it through the context (see reference 1.2):
  - `ctx.storage`: a dedicated area for the plugin on the database backend the deployment uses. On SQLite it is a
    separate file in the data directory; on OceanBase and seekdb it is a separate database. The connection the plugin
    gets points only to this area, not to core's tables.
  - `ctx.models`: the generation and embedding models Server has configured. The plugin can only call them; it never
    sees model addresses or credentials. Calls count toward the existing model usage statistics.
- **Enabling and disabling**: if the directory exists and passes the check, the plugin is available; to disable it, move
  it out of the directory and restart Server.
- **Check**: at startup, Server imports `plugin.py` in a time-limited child process and validates the declaration without
  calling `setup`. A failed check affects only that plugin.

## 3. A plugin's own Source types

An Artifact plugin can provide its own Source types in the `definitions` of its declaration (see 4.2). The plugin uses them
to record what users asked for, such as uploading a document or rewriting a chunk, and then turns those Sources into
Artifacts in `generate`. Every change thus has a matching Source and traceable provenance, without a separate Source
plugin.

```python
plugin = ArtifactPlugin(
    family="knowledge-base",
    definitions=(DocumentUploadDefinition(),),       # Source type kb-document
    inputs=Inputs(source_types=("kb-document",), projection="knowledge-base.upload@1"),
    on_sources=True,
    setup=setup,
)
```

- **Definitions**: the existing `SourceDefinition` applies: `input_class` validates the input, `resolve` turns it into a
  Source, and Projections give the shapes consumers read.
- **Writes**: callers submit through the existing Source write API (`POST /v1/scopes/{scope_id}/sources` with the plugin's
  type as `source_type`), and the plugin's own code submits with `ctx.sources.submit`. Validation, `resolve`, and
  Projections run in the plugin's host process, and saving follows the same semantics as built-in Sources.
- **Append-only**: like every built-in Source, these have no updates or deletes; to correct content, submit a new Source.
- **Large content**: `resolve` must be a pure function, and the existing Source write APIs accept only JSON. Files and
  images come in through plugin-defined routes (see [RFC #2579](https://github.com/oceanbase/powercontext/pull/2579)); the
  plugin stores them in its own storage, and the Source records only metadata such as the location, digest, and media type.
- **Consumption**: the plugin consumes these types by listing them in `inputs.source_types`; other Artifact plugins can
  consume them too.

## 4. Artifact plugins

### 4.1 Interfaces to implement

| Interface | Required | Description |
| --- | --- | --- |
| `setup(ctx) -> ArtifactGenerator` | Yes | The factory of the plugin object (not an Artifact create); run once per invocation in a Worker, and only once and then reused in the host process |
| `generate(request, writer) -> None` | When `schedule` or `on_sources` is set | Reads `request.sources` (the unconsumed Source window) and writes Artifacts in the write transaction block |
| `render_artifact(request) -> Rendering` | Yes | The default presentation (Markdown or plain text) of an exact revision; see reference section 7 |
| `search_artifacts(request) -> SearchResult` | No | Searches with the plugin's own indexes and returns the revisions and passages it matched; the generic search API and Prepared Context call it |
| `create_artifact(request, writer) -> None` | No | A user create; core allocates `request.artifact_id` |
| `update_artifact(request, writer) -> None` | No | A user edit of the given Artifact; `request.expected_revision` is the revision the caller saw |
| `merge_artifacts(request, writer) -> None` | No | A user merge; core allocates the result ID |
| `forget_artifact(request, writer) -> None` | No | A user forget |
| `restore_artifact(request, writer) -> None` | No | A user restore, restore to an earlier revision, or undo of a merge |

The last five methods handle user changes (see 4.4), and each is optional: for an operation the plugin does not
implement, the matching API returns 422, meaning the family does not support it. In these methods the plugin validates
the content the user submitted, updates its own storage, and performs through the writer the one write operation core
requires.

Core builds no index for plugin families and does not understand the structure of `content`: only the plugin knows how
its content is chunked, whether it suits full-text or vector search, and how to present it. Presentation and search
therefore belong to the plugin: `render_artifact` is required, `search_artifacts` is optional, and without it the generic
search API and Prepared Context return 422 for the family.

### 4.2 Declaration

| Field | Default | Description |
| --- | --- | --- |
| `family` | Required | The Artifact family the plugin owns; must not duplicate a built-in family or another plugin's |
| `inputs` | `None` | `Inputs(source_types=..., projection=..., projections={...}, max_sources=50)`: the Source types consumed, the Projection each Source is delivered in, and the maximum Sources per window; empty means the plugin consumes no Sources. `projection` applies to every type, `projections` names a different Projection per Source type, and every type needs one or the other |
| `on_sources` | `False` | Trigger after new Sources arrive; requires `inputs` |
| `schedule` | `None` | `Interval(seconds=...)` or `Cron(expression=..., timezone=...)`. With neither `schedule` nor `on_sources`, the plugin has no background generation and need not implement `generate`; its Artifacts are written only by user changes and plugin APIs (notes, for example) |
| `scopes` | `None` | Scopes the plugin may serve; required for plugins that set `schedule` but consume no Sources |
| `timeout_seconds` | 300 | Time limit for the whole invocation |
| `transaction_timeout_seconds` | 30 | Time limit for the write transaction block, at most `timeout_seconds` |
| `max_workers` | 1 | Concurrency limit across Scopes |
| `host_processes` | 1 | Suggested limit on this plugin's host processes in each Server process; deployers can override it per plugin, and plugins with heavy API requests can raise it |
| `change_timeout_seconds` | 30 | Time limit for one user-change call, including its write transaction block |
| `definitions` | `()` | The plugin's own Source types, registered when the plugin loads; see section 3 and reference section 2 |
| `setup` | Required | See the table above |

### 4.3 Example

The plugin below generates one report per ticket Source: it first uses its own vector index to find a similar existing
report and revises it on a match, otherwise it creates a new one; it also writes the report into its own vector index.
It also supports user edits of reports; create, merge, forget, and restore are not implemented and return 422 for this
family. The vector index lives in the dedicated storage core allocates, and the models are the ones Server has
configured.

```python
from powercontext.plugins import (
    ArtifactPlugin, ArtifactWriter, GenerateRequest, Inputs, InvalidContent, PluginContext, Rendering, RenderRequest,
    SearchHit, SearchRequest, SearchResult, UpdateRequest,
)
from powercontext.sources import TextEvidence


class IncidentReports:
    def __init__(self, index: VectorIndex, model: Summarizer) -> None:
        self.index, self.model = index, model

    async def generate(self, request: GenerateRequest, writer: ArtifactWriter) -> None:
        # 1. Slow work outside the write transaction: model calls, vector computation
        planned = []
        for source in request.sources:
            evidence = TextEvidence.model_validate(source.projection)
            summary = await self.model.summarize(evidence.content)
            planned.append((source, summary, await self.model.embed(summary)))

        # 2. A short write transaction: reads inside the block see what the block has written
        async with writer.transaction() as tx:
            for source, summary, vector in planned:
                match = await self.index.nearest(request.scope_id, vector, threshold=0.92)
                current = await tx.get(match.artifact_id) if match else None
                artifact_id = current.ref.artifact_id if current else writer.stable_id(
                    "report", source.ref.source_type, source.ref.source_id)
                written = await tx.put(artifact_id, content={"title": "Incident report", "summary": summary},
                                       source_refs=[source.ref])
                # Write the owned index once the real artifact_id and revision are known, keyed by (artifact_id, revision)
                await self.index.upsert(request.scope_id, written.ref.artifact_id, written.ref.revision, vector)
        # The block ended normally: core commits the Artifact writes, the cursor advance, and the acknowledgment

    async def update_artifact(self, request: UpdateRequest, writer: ArtifactWriter) -> None:
        # A user edit: validate the content, recompute the vector, then write to core and the owned index
        report = Report.model_validate(request.content)          # raise InvalidContent on bad input; the API returns 422
        vector = await self.model.embed(report.summary)
        async with writer.transaction() as tx:
            written = await tx.put(request.artifact_id, content=report.model_dump(),
                                   expected_revision=request.expected_revision)
            await self.index.upsert(request.scope_id, written.ref.artifact_id, written.ref.revision, vector)

    async def render_artifact(self, request: RenderRequest) -> Rendering:
        report = Report.model_validate(request.artifact.content)
        return Rendering(text=f"# {report.title}\n\n{report.summary}")

    async def search_artifacts(self, request: SearchRequest) -> SearchResult:
        # The generic search request arrives unchanged; this plugin supports vector search only
        if request.search.mode not in (None, "vector"):
            raise InvalidContent("only vector search is supported", field="mode")
        vector = await self.model.embed(request.search.query)
        hits = await self.index.nearest_many(request.scope_id, vector, limit=request.search.limit)
        return SearchResult(hits=[SearchHit(ref=hit.ref, text=hit.summary, score=hit.score) for hit in hits])


async def setup(ctx: PluginContext) -> IncidentReports:
    index = await ctx.enter_async_context(VectorIndex.connect(ctx.storage.engine()))
    return IncidentReports(index, Summarizer(ctx.models))


plugin = ArtifactPlugin(
    family="incident-report",
    inputs=Inputs(source_types=("example-ticket",), projection="powercontext.text-evidence@1"),
    on_sources=True,
    setup=setup,
)
```

If the block raises, core rolls back every Artifact write in it, the cursor stays put, and the same window is retried.
The plugin's own index is not part of core's transaction: the plugin writes under `(artifact_id, revision)` and keeps
older revisions' entries until it cleans them up; core filters search results to current revisions, so entries left by
a rollback are never returned (see reference 3.5).

### 4.4 How callers use it

Callers access plugin families through the existing Artifact APIs. Read APIs read `pc_artifacts` directly and run no
plugin code; for presentation, search, and change APIs, core checks authorization and then synchronously calls the
matching plugin method:

| Purpose | API | Plugin method |
| --- | --- | --- |
| Browse | `GET /v1/scopes/{scope_id}/artifacts/{family}` | None |
| Read the current content, a given revision, revision history, tags | `GET .../{artifact_id}`, `GET .../{artifact_id}/revisions/{revision}`, `GET .../{artifact_id}/revisions`, `GET .../{artifact_id}/tags` | None |
| Default presentation | `GET .../{artifact_id}/rendering` (optionally with `revision`) | `render_artifact` |
| Search (the request is passed on unchanged; the plugin interprets the search controls) | `POST /v1/scopes/{scope_id}/artifacts/{family}/search` | `search_artifacts` |
| Prepare context for an Agent | List the plugin family in `assembly.sections` of `POST /v1/context/prepare` | `search_artifacts` |
| Create (submit only content; core allocates the ID) | `POST /v1/scopes/{scope_id}/artifacts` with body `{"family": ..., "content": {...}}` | `create_artifact` |
| Edit (submit complete content; `If-Match` checks the current revision) | `PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` | `update_artifact` |
| Read the governance state (the `state_version` needed to forget or merge) | `GET .../{artifact_id}/governance` | None |
| Merge | `POST /v1/scopes/{scope_id}/artifacts/{family}/merges` | `merge_artifacts` |
| Forget | `POST .../{artifact_id}/forget` | `forget_artifact` |
| Restore, restore an earlier revision, undo a merge | `POST .../{artifact_id}/restorations` | `restore_artifact` |
| Change tags | `PUT .../{artifact_id}/tags`; query by tag with `POST /v1/scopes/{scope_id}/artifact-tags/query` | None; handled by core |

Changes return their result synchronously. A plugin rejecting the content or request returns 422, a plugin that does not
implement the method also returns 422, and a host process that times out or is unavailable returns 503.

### 4.5 Methods at a glance

| Method | Applies to | Required | When core calls it | Where it runs |
| --- | --- | --- | --- | --- |
| `setup(ctx)` | Every plugin | Yes | Once when the host process starts; once per Worker invocation | Host process, Worker |
| Source Definitions: `input_class`, `resolve`, a Projection's `project`, `read` | Plugins that declare `definitions` | Yes | Source writes (the generic write API, `ctx.sources.submit`); computing Projections when delivering Sources to `generate` | Host process, Worker |
| `generate` | Artifact plugins | When `schedule` or `on_sources` is set | On schedule, or when new Sources arrive | Worker |
| `render_artifact` | Artifact plugins | Yes | The default presentation API | Host process |
| `search_artifacts` | Artifact plugins | No | The generic search API; Prepared Context sections that list the family | Host process |
| `create_artifact`, `update_artifact`, `merge_artifacts`, `forget_artifact`, `restore_artifact` | Artifact plugins | No | The matching generic change APIs | Host process |

Listing, reading the current content or a given revision, revision history, the governance state, and tags call no
plugin method; core serves them from the data it stores. The host process checks the required methods after running
`setup`; a plugin missing one fails to load and is `failed`.

## 5. Scheduling and triggers

Scheduling and triggering of plugins' background calls (`generate`) are delegated to the existing Artifact
processing Supervisor; synchronous calls are triggered by requests and do not go through the Supervisor. At startup each
plugin registers as one Supervisor binding named `plugin:<name>`, and the scheduling key is `(binding, Scope)`.

Artifact plugins:

| Declaration | When a Worker is dispatched | `request.reason` |
| --- | --- | --- |
| `schedule=Interval(...)` or `schedule=Cron(...)` | When due, for Scopes with pending work | `sources` when there are new Sources, otherwise `schedule` |
| `on_sources=True` | When the Scope's Source journal passes the plugin's cursor, within about 2 seconds | `sources` |

- A plugin with `inputs` receives the Scope's unconsumed Source window in every invocation; when the window has no matching
  Source, the plugin is not called and the cursor is advanced and acknowledged directly.
- A plugin without `inputs` (for example, one that tidies existing Artifacts once a day) consumes no Sources and is called
  once for each Scope in `scopes` when due; the first version supports only `Interval`.
- `Cron` is allowed only for plugins with `inputs` and cannot be combined with `on_sources`: each Supervisor binding
  accepts a single interval or cron policy.

At most one Worker runs per plugin per Scope. Triggers that arrive during a run are coalesced by the Supervisor into one
invocation after it finishes.

## 6. Operations

- **Startup**: Server checks each plugin directory in turn. A failed check (no `plugin.py`, import failure, an invalid
  declaration, or a family or Source type that conflicts with a built-in or another plugin) affects only that plugin;
  Server and the other plugins start normally.
- **Inspection** (all require `server.admin` and are read-only): check results come from the startup check and are the
  same on every Server role; failures found only after `setup` (such as a missing required method) appear only on
  instances that start host processes, not on `background` instances:
  - `GET /v1/plugins`, `GET /v1/plugins/{name}`: each plugin's check result, kind, family or Source types, consumed Source
    types, triggers, and Scope range.
  - `GET /v1/plugins/{name}/scopes`: for each Scope, whether work is pending, the journal position consumed through, and
    the current journal position.
  - Reasons for failed calls are diagnosed through logs and metrics; the API does not store them.
- **Changes**: restart Server after changing code. Server does not watch files or reload plugins at runtime.
- **Disabling**: move the plugin out of the directory and restart. Saved Sources, Artifacts, and cursors are all kept, but the plugin's family and Source types are no longer registered: reading, searching,
  or changing that family through the generic APIs returns 404, as for a family that does not exist. A plugin
  Artifact's content usually records only digests or locations, while bodies, chunks, and files live in the plugin's own
  storage and cannot be interpreted without the plugin, so there are no reads without the plugin. New writes of the plugin's
  Source types return 404, as for an unknown Source type. Redeploying a plugin with the same name
  restores reads and continues generation from the existing cursor. The plugin's dedicated storage is not deleted with
  it; the deployer keeps or cleans it up.
- **Host processes**: core starts them once a plugin loads, adds and removes them with load, and restarts them when they
  stop responding. Deployers can tune each plugin's process limit and the total limit (see reference section 6) without
  managing individual processes. Host process starts, terminations, and restarts appear only in logs and metrics.

# Reference-level explanation

## 1. Shared contract

The public interfaces live in a new module, `powercontext.plugins`, replacing the existing
`powercontext.artifact_plugins`. Interfaces are expressed as `typing.Protocol` and
Pydantic models.

### 1.1 Declarations and loading

```python
class Interval(BaseModel):
    seconds: float                        # > 0

class Cron(BaseModel):
    expression: str
    timezone: str | None = None           # defaults to the time zone of the machine running Server

class ArtifactPlugin(BaseModel):          # fields in guide 4.2
    family: str
    inputs: Inputs | None = None
    ...
    setup: Callable[[PluginContext], Awaitable[ArtifactGenerator]]
```

- The plugin name comes from the directory name and must match `^[a-z][a-z0-9-]{0,63}$`.
- A declaration is validated when constructed, including schedule combinations, the dependency between `inputs` and
  `scopes`, time-limit relations, and family naming. `setup` must be an async function.
- The parts of a declaration other than code objects such as `setup` and `definitions` are
  serializable. Server obtains them from the check child process to register bindings and answer operational queries.
- During the check, core records the plugin directory's **code fingerprint** (computed from file contents). Workers
  and host processes check it before importing the plugin, and a mismatch fails the call and asks for a Server restart,
  so calls in one Server process never mix old and new code.

### 1.2 Context

```python
class PluginContext:
    name: str                          # plugin name
    scope_id: str | None               # Scope of a Worker invocation; None in the host process, where each request carries it
    plugin_dir: Path                   # plugin directory (read-only by convention)
    logger: logging.Logger             # logger bound to the plugin name
    storage: PluginStorage             # the plugin's dedicated storage
    models: PluginModels | None        # models Server has configured; None when none are configured

    async def enter_async_context(self, cm: AbstractAsyncContextManager[T]) -> T: ...

class PluginStorage(Protocol):
    backend: Literal["sqlite", "oceanbase", "seekdb"]
    def engine(self) -> AsyncEngine: ...   # points only to this plugin's dedicated area

class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str

class PluginModels(Protocol):
    embedding_available: bool                    # whether Server has an embedding model
    embedding_dimension: int | None              # vector dimension; None without an embedding model
    generation_available: bool                   # whether Server has a generation model
    async def embed(self, texts: Sequence[str], /) -> Sequence[Sequence[float]]: ...
    async def generate(self, messages: Sequence[ChatMessage], /, *, max_tokens: int | None = None) -> str: ...
    # Calling a model Server lacks raises ModelUnavailable; synchronous calls return 503
```

- The factory runs once per Worker invocation, and instances are not reused across invocations; in the host process it
  runs only once, and the instance serves requests for every Scope for as long as the host process lives, so resource use
  does not grow with the number of Scopes. Each request in the host process carries its `scope_id`. Resources that need closing
  (including connections to plugin-owned storage) are registered through `ctx.enter_async_context` and released by the
  executor when the Worker invocation ends or the host process stops.
- **Dedicated storage**: core uses Server's existing database connection settings to allocate an area for the plugin on
  the same backend, with no additional database login:
  - SQLite: `plugins/<plugin name>.sqlite3` in the data directory.
  - OceanBase / seekdb: a database named `powercontext_plugin_<plugin name>` (with `-` replaced by `_`) on the same tenant
    or instance, created by core when the plugin loads and reused when it exists. When Server's database login cannot
    create databases, the deployer creates it in advance. If the database is missing and cannot be created, or its name
    exceeds 64 characters (a plugin name longer than 44), the plugin still loads, and accessing `ctx.storage` raises an
    error that states the reason. A tenant or instance carries one deployment, so the name does not identify the
    deployment.
  - The plugin manages its own tables and migrations; core does not read, migrate, or back up this area. It is not part
    of core's transactions, and its consistency with core data follows 3.5.
  - This area belongs to the whole plugin and is not isolated by Scope. The plugin partitions its data by `scope_id` and,
    when reading, confirms that the data belongs to the request's Scope instead of returning data on a caller-supplied
    ID alone.
  - The plugin and Server use the same database login, so this split prevents a plugin from writing core's tables by
    mistake but does not stop a malicious plugin; the plugin directory is treated as trusted code.
- **Models**: `models` wraps Server's inference configuration; the plugin never sees model addresses, headers, or
  credentials. `models` is None when Server configures neither model; when only one is configured, the plugin checks
  `embedding_available` and `generation_available`. Plugins should record the embedding configuration, such as
  `embedding_dimension`, with their indexes and rebuild them when it changes, so vectors from different models are never
  compared. Calls
  follow Server's timeout settings and count toward the existing model usage statistics. A plugin may also read its own
  model configuration from environment variables and create its own clients.
- Plugins get no connection to core's database and no interface for writing cursors. Plugins write core data through
  exactly two paths: the return value of `resolve` in the host process, and the `ArtifactWriter`.

## 2. Plugin Source type contract

- **Definition registration**: the Source types and Projections in `definitions` are registered in the existing Source
  definition manifests (`pc_source_definition_manifests`) when the plugin loads. A conflict with a built-in type, a type
  registered by the old Source plugin framework, or another plugin fails the check.
- **Writes**: core validates the input with `definition.input_class`, calls `resolve` to get the Source, computes each
  Projection, and saves it, with the same semantics as built-in Source writes. Validation, `resolve`, and Projections run
  synchronously in the plugin's host process under Server's synchronous call limit. `resolve` must be a pure function with
  no side effects such as copying files.
- **Source identity**: determined by `resolve`. Resubmitting the same content yields the same identity and follows the
  existing deduplication rules, so no duplicate Source is created; the same identity with different content is a conflict.
- **Permissions**: writes require Source write permission on the Scope, and the Scope must be within the plugin's
  `scopes`.
- **Discovery**: `GET /v1/capabilities` and `pc_source_capabilities` list the Source types of loaded plugins.

## 3. Artifact plugin contract

### 3.1 Request

```python
class ArtifactGenerator(Protocol):
    # required when schedule or on_sources is set
    async def generate(self, request: GenerateRequest, writer: ArtifactWriter, /) -> None: ...

class GenerateRequest(BaseModel):
    scope_id: str
    reason: Literal["schedule", "sources"]
    sources: Sequence[GenerationSource]   # this window; empty when inputs is not declared

class GenerationSource(BaseModel):
    ref: SourceRef                        # exact Source reference
    position: int                         # the Source's journal position, for processing in write order
    projection: JsonValue                 # the Projection declared for this Source type
```

### 3.2 Writer and write transaction

```python
class ArtifactWriter(ArtifactReads):
    family: str                           # fixed to the declared family
    def stable_id(self, *parts: str) -> str: ...
    def transaction(self) -> AbstractAsyncContextManager[ArtifactTransaction]: ...

class ArtifactTransaction(ArtifactReads):
    ...                                   # reads (see 3.4) plus write operations (see the table below)
```

`generate` runs in two parts:

- **Outside the transaction**: the plugin reads committed data through `writer` (each read uses its own short read-only
  transaction) and does slow work such as model calls and vector computation.
- **The write transaction block**: `async with writer.transaction() as tx:`.
  - When the block starts, core opens a write transaction and re-checks the Supervisor lease and the invocation intent.
  - Writes inside the block execute directly in that transaction and immediately return the written `ArtifactSnapshot`
    (with the exact revision); reads inside the block see what the block has written.
  - When the block ends normally, core advances the cursor by CAS, acknowledges the invocation, and commits, all in the
    same transaction.
  - If the block raises, exceeds `transaction_timeout_seconds`, or hits a commit conflict, the whole transaction rolls back
    and the invocation fails.

Rules:

- Each invocation opens at most one write transaction block; opening a second one raises. The cursor and the
  acknowledgment commit only with this transaction, so a window's core data is never partially committed.
- If the plugin returns normally without opening a write transaction block, the window produces nothing, and the executor
  commits the cursor advance and the acknowledgment on its own.
- Once the write transaction block has committed, exceptions raised by later code in `generate` no longer affect the
  committed result; the executor records them as post-commit errors and does not retry the window. Plugins should make the
  write transaction block the last step of `generate`.
- The block's time limit counts toward the invocation's `timeout_seconds`. Inside the block, plugins should only read,
  write, and write their own storage, never call a model.

### 3.3 Write operations

The write transaction covers every generic Artifact write operation. Each reuses core's existing implementation and
validation and raises immediately when a rule is violated:

| Operation | Semantics |
| --- | --- |
| `put(artifact_id, *, content, source_refs=(), artifact_refs=(), expected_revision=None)` | Creates revision 1 if absent; otherwise appends a revision on the current head. With `expected_revision`, a different current revision is a conflict; without it, the revision this invocation read outside the transaction is used (see 3.5), and nothing is checked if it was not read. An Artifact read outside the transaction is also checked against the governance state version that was read (see 3.5). Identical content to the current revision writes nothing and returns the current snapshot, and the supplied `source_refs` and `artifact_refs` are not recorded (see the write constraints below). `put` in user changes is the exception, see 4.1 |
| `revert(artifact_id, *, to_revision)` | Appends a new revision with a historical revision's content and records `restored_from_revision`; a forgotten or merge-frozen target is restored as well. Returns an `ArtifactChange`: the target's new snapshot plus exact references to the other Artifacts restored and retired with it |
| `set_lifecycle(artifact_id, state, *, replacement_artifact_id=None)` | `deprecated` forgets, `active` restores, and `retired` is irreversible. Restoring uses shared restoration: it records a new revision with the same content, and an input frozen by a merge undoes that merge as one group. Forgetting and retiring append no revision. Returns the same as `revert`, so the plugin can update entries in its own index affected by the cascade |
| `merge(inputs, *, into, content, source_refs=(), artifact_refs=())` | Follows the shared merge method ([RFC #1859](1859_artifact_merge.md)): takes the current revisions of `inputs`, creates `into`, records the merge, and freezes the inputs. `into` must be a new ID; when the same inputs are merged again after an undo, the plugin should include the input revisions in `stable_id` to avoid colliding with the retired result |
| `preview_undo_merge(artifact_id)` / `undo_merge(artifact_id)` | Undoes the merge that produced the Artifact, restoring its inputs and retiring the result, and returns exact references to what was restored and retired |
| `bind_handle(handle_key, ref)` | Binds a stable handle to the given revision |
| `set_tags(artifact_id, tags)` | Replaces the Artifact's tags as a whole |

Write constraints:

- Writes apply only to Artifacts of the declared `family` in this Scope; plugins cannot write another family or Scope.
- In `generate`, `source_refs` may only reference Sources in this invocation's window; in user changes they may only
  reference Sources already in the target Artifact's current lineage (to keep the original inputs). `artifact_refs` may
  reference existing revisions of any family in this Scope; `to_revision` and the target of `bind_handle` must be
  revisions that exist in this family.
- Unchanged content produces no revision, as in built-in Atomic Memory: when the model finds that an existing memory
  already expresses a new Source, that memory gets no new revision and the new Source does not enter its lineage. A
  plugin that needs a new Source recorded as evidence for an Artifact should change its content as well.
- Core extracts no search text and builds no index for plugin families; plugins search with their own indexes (see
  section 7).
- Core records, in each revision's metadata, the name and version digest of the plugin that wrote it, so when several
  Servers load different versions each revision can be traced to the version that wrote it (see section 10).
- Each write transaction block has limits on operations, single content size, and total bytes; exceeding one raises and
  rolls back, with no truncation or partial commit.
- Core does not validate the business structure of `content`, nor store or pin a schema. The plugin owns how its content
  structure evolves and may keep a version field in `content`.

### 3.4 Reads

`ArtifactWriter` (outside the transaction, committed data only) and `ArtifactTransaction` (inside the transaction, also
seeing what the block has written) offer the same read methods, scoped by default to this Scope and this family.
`reads(family)` returns a read-only view of another family in the same Scope with the same methods; it can read built-in
families and other plugins' families (content is returned as JSON, as is) but cannot write. This lets one plugin work
from another plugin's results, for example a knowledge base plugin reading the Artifacts a document plugin writes:

```python
class ArtifactSnapshot(BaseModel):
    ref: ArtifactRef                      # exact revision
    content: dict[str, JsonValue]
    lineage: ArtifactLineage              # directly referenced Sources and Artifacts
    lifecycle_state: LifecycleState       # active / deprecated / retired
    merged_into_id: str | None            # the merge result when frozen by a merge
    replacement_artifact_id: str | None
    governance_generation: int            # governance state version, to detect changes after a read

class ArtifactChange(BaseModel):          # returned by revert / set_lifecycle
    artifact: ArtifactSnapshot            # the target's new snapshot
    restored: Sequence[ArtifactRef]       # other Artifacts restored with it
    retired: Sequence[ArtifactRef]        # other Artifacts retired with it

class ArtifactReads(Protocol):
    async def get(self, artifact_id: str, *, revision: int | None = None) -> ArtifactSnapshot | None: ...
    async def revisions(self, artifact_id: str, *, cursor: str | None = None, limit: int = 50) -> ArtifactPage: ...
    async def list(self, *, states: Collection[LifecycleState] = ("active",), tags: Collection[str] = (),
                   cursor: str | None = None, limit: int = 50) -> ArtifactPage: ...
    async def by_source(self, ref: SourceRef) -> Sequence[ArtifactSnapshot]: ...
    async def merge_inputs(self, artifact_id: str) -> Sequence[ArtifactRef]: ...
    async def tags(self, artifact_id: str) -> Sequence[str]: ...
    async def resolve_handle(self, handle_key: str) -> ArtifactRef | None: ...
    def reads(self, family: str) -> ArtifactReads: ...   # read-only view of another family in the same Scope
```

- A snapshot carries the exact revision, lineage, and current governance state together, so plugins need not read lineage
  and lifecycle separately.
- `get` reads the current content or a given revision; `revisions` lists the full history; `merge_inputs` reads the exact
  inputs of a merge result.
- `list` filters by lifecycle state and tags, including deprecated, retired, and merge-frozen Artifacts, for finding data
  that already existed.
- `by_source` finds the Artifacts whose lineage references a given Source, for locating Artifacts to revise after a Source
  changes.
- Every returned snapshot carries an exact revision and can be used directly as `artifact_refs` or `to_revision` in writes.

### 3.5 Consistency and idempotency

- **Core data**: each window's Artifact writes, cursor advance, and invocation acknowledgment commit in one transaction. On
  failure core data is unchanged and the retry starts clean; on success the cursor has passed the window, so the same
  window is never delivered again. Conflicts (for example, a head changed by a user after it was read) are reported when
  the operation runs or at commit; the whole transaction rolls back, the Supervisor reschedules, and the next invocation
  reads the changed state.
- **Processing the same business object again**: scenarios such as scheduled tidying without Source inputs process objects
  that were already processed. Plugins derive Artifact IDs from business identity with `writer.stable_id(...)`; `put` is a
  no-op for identical content, `set_lifecycle` is a no-op when the target state equals the current one, and `merge` is a
  no-op when every input is already merged into the same result. No duplicate Artifacts or meaningless revisions result.
- **Writing after a read outside the transaction**: when a plugin reads an Artifact outside the transaction and then
  `put`s it in the write transaction block without `expected_revision`, core uses the revision read outside the
  transaction as the expected value. If a user changed the Artifact after the read, the write conflicts, the invocation
  rolls back, and it is rescheduled. This matches built-in Atomic Memory, which checks before committing whether the
  memories it read have changed, so a plugin write based on old content never silently overwrites a user change.
  Forget, restore, and merge do not always change the revision, so core also checks the governance state version
  (`governance_generation`) read outside the transaction: if the Artifact was forgotten, restored, or merged after the
  read, the write conflicts in the same way. Core does this check automatically and the plugin passes no parameter; it
  also applies when `expected_revision` is given. Changing tags does not change the governance state version and causes
  no conflict.
- **Plugin-owned storage**: the plugin's indexes and other storage (the dedicated storage core allocates, or any database,
  object store, or vector store the plugin connects to itself) are outside core's transaction. The plugin writes and
  commits owned storage with its own clients; core takes no part and does not guarantee their consistency. Core's
  transaction is the only commit point for core data: data in owned storage takes effect only once a committed revision
  in core references it. This needs no two-phase commit; the following practice keeps them consistent:
  1. Write owned storage inside the write transaction block after receiving the `ArtifactSnapshot`, keyed by
     `(artifact_id, revision)`, without overwriting other revisions' entries. A failed write to owned storage then rolls
     back the core writes too.
  2. If the write transaction fails to commit, owned storage keeps an entry for an uncommitted revision while the current
     revision's entry is still there. A background retry writes the same key again; user changes are not retried, and the
     leftover entry is overwritten when that revision number is next written, or removed by periodic cleanup.
  3. In search, the plugin returns the exact revisions it matched, and core keeps only current, active revisions the
     caller may read (reference section 7), so neither rollback leftovers nor older revisions' entries reach results.
     Elsewhere, a plugin reading its owned storage defers to core's current snapshot. Plugins clean up older revisions'
     entries periodically and may rebuild their index from core data.
  4. Store large content (bodies, chunks, file bytes) as immutable records keyed by content digest: write and commit them
     to owned storage first, then commit an Artifact whose content carries that digest in the write transaction block.
     Do not key them by `(artifact_id, revision)`: after a write transaction rolls back, the same revision number is
     allocated again to a write with different content. With content-digest keys, a retry that writes the same content
     gets the same key, and a failed commit leaves only records that no revision references, which the plugin cleans up
     periodically as unreferenced.
- **Requirements on plugin-owned storage**: the practice above does not depend on the kind of storage, but the storage
  must meet three conditions, which the plugin confirms when choosing it and core does not check:
  - It can write idempotently under a key the plugin chooses (upsert or insert-if-absent). With a system that only
    assigns IDs itself, the plugin must settle the ID before writing.
  - Data is durable when a write returns.
  - Data is readable right after a write. With systems that have a refresh delay (for example, Elasticsearch's refresh
    interval or vector stores that index asynchronously), core may already reference a record that owned storage cannot
    yet return, and the plugin retries or treats it as temporarily missing when reading.
- `generate` itself may run several times because of retries; model calls and external requests a plugin makes are not
  exactly-once.

## 4. User changes to plugin Artifacts

Users change plugin Artifacts through core's generic Artifact APIs. After authorization and a version precheck, Server
hands the request to the plugin's host process; the plugin method runs there and writes through the writer, and the
result is committed in a short transaction and returned synchronously. User changes neither go through the Supervisor
nor wait in a queue.

### 4.1 Requests and methods

```python
class CreateRequest(BaseModel):
    scope_id: str
    artifact_id: str                      # allocated by core; the caller does not submit it
    content: dict[str, JsonValue]

class UpdateRequest(BaseModel):
    scope_id: str
    artifact_id: str
    expected_revision: int
    content: dict[str, JsonValue]

class MergeRequest(BaseModel):
    scope_id: str
    inputs: Sequence[MergeInput]          # each is artifact_id, revision, state_version
    into: str                             # result ID allocated by core
    content: dict[str, JsonValue]

class ForgetRequest(BaseModel):
    scope_id: str
    artifact_id: str
    expected_revision: int
    expected_state_version: int

class RestoreRequest(BaseModel):
    scope_id: str
    artifact_id: str
    operation: Literal["restore", "undo_merge"]
    revision: int | None = None           # for restore, the revision to restore to

class InvalidContent(Exception):          # the plugin rejects the content; the API returns 422 with the message and field
    def __init__(self, message: str, *, field: str | None = None) -> None: ...
```

| Method | Write operation the plugin must perform |
| --- | --- |
| `create_artifact(request, writer)` | Exactly one `put(request.artifact_id, ...)` on an Artifact that did not exist |
| `update_artifact(request, writer)` | Exactly one `put(request.artifact_id, ..., expected_revision=request.expected_revision)` |
| `merge_artifacts(request, writer)` | Exactly one `merge(input IDs, into=request.into, ...)` with the inputs from the request |
| `forget_artifact(request, writer)` | Exactly one `set_lifecycle(request.artifact_id, "deprecated")` |
| `restore_artifact(request, writer)` | For `restore`, exactly one `revert` or `set_lifecycle(..., "active")`; for `undo_merge`, exactly one `undo_merge(request.artifact_id)` |

- The write transaction in these calls allows only the matching write operation from the table, plus `set_tags` on the
  same Artifact; writing any other Artifact raises immediately. If the method returns normally without performing the
  required write, core rolls back and returns 502, meaning the plugin did not complete the contract.
- The plugin interprets the request's `content`. It may normalize the content (for example, by filling default fields),
  or treat it as a description of one change and compute the content to write from it. The written content is what the
  plugin passes to the writer.
- `put` in `create_artifact` and `update_artifact` always appends a revision, even when the content equals the current
  revision. This matches edits to built-in families: every user edit has a new `lineage_only` Content Source (see 4.2),
  which needs a new revision to record it.
- The plugin should update its own storage inside the write transaction block after receiving the snapshot, as in 3.5.

### 4.2 What core does

- **Authorization**: the same as for built-in families. Creating an Artifact or a merge result needs the Scope contribute
  permission, and the caller owns the result; changing an existing Artifact needs write permission on it
  (`artifact.write`). In these calls the plugin gets only the write scope the request needs.
- **Version checks**: before calling the plugin, core checks `If-Match`, `revision`, and `state_version`, and returns 412
  or 409 without calling the plugin when they differ. At commit it checks again inside the write transaction; if another
  write changed the state in the meantime, it rolls back and returns 409.
- **Provenance**: as for built-in families, on create, edit, restore, and undo merge core stores the submitted content as
  an internal Content Source in the same transaction (`lineage_only`, with operation `artifact_create`,
  `artifact_replace`, `artifact_restore`, or `artifact_undo_merge`) and records it in lineage as the new revision's
  direct source. On create and edit, core stores the request's `content` as submitted; when the plugin writes different
  content, this Source is still what the caller submitted, and the content the plugin wrote is in the new revision. Core
  writes these Sources, and they never enter a plugin's input window.
- **Merge registry**: the generic merge, forget, and restoration APIs sit on the registry of the shared merge engine
  ([RFC #1859](1859_artifact_merge.md)) and work for every registered family. Experience and
  Atomic Memory are the registered built-in families and use their own adapters; a plugin family is registered at load
  and handed to the matching plugin method. Unregistered families return 422.
- **No preview**: Atomic Memory's dedicated APIs can preview a restoration's effect and then execute it with a signed
  token. The generic APIs offer no preview and therefore need no signing key; restoration and undo merge act on the state
  at execution time, while merge and forget are checked by `revision` and `state_version`.
- **Tags**: `GET` / `PUT .../{artifact_id}/tags` and `POST /v1/scopes/{scope_id}/artifact-tags/query` behave the same for
  plugin and built-in families. Core handles them directly, without calling the plugin and without creating a content
  revision.

### 4.3 APIs

| API | Rules |
| --- | --- |
| `POST /v1/scopes/{scope_id}/artifacts` | The body gains a plugin branch `{"family": "<plugin family>", "content": {...}}`, where family must not be a built-in family name; core allocates the ID; the response matches built-in creation, including `Location` and `ETag` |
| `PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` | The body is `{"content": {...}}`; `If-Match` that differs from the current revision returns 412; the Artifact must exist |
| `GET .../{artifact_id}/governance` | Returns the current revision, lifecycle state, `state_version`, and merge target; handled by core |
| `POST /v1/scopes/{scope_id}/artifacts/{family}/merges` | Takes at least two current Artifacts as `artifact_id`, `revision`, and `state_version`, plus the result's complete content; creates the result Artifact and freezes every input |
| `POST .../{artifact_id}/forget` | Takes `revision` and `state_version`; marks the Artifact deprecated with no replacement, appends no revision, and removes it from search |
| `POST .../{artifact_id}/restorations` | `operation` is `restore` (default; `revision` restores earlier content) or `undo_merge`; restores and retires as one group |

| Situation | Response |
| --- | --- |
| The plugin does not implement the method | 422, saying the family does not support the operation |
| The plugin raises `InvalidContent` | 422, with the plugin's message and field |
| A version mismatch | 412 (`If-Match`) or 409 (`revision`, `state_version`) |
| The plugin raises any other exception | 500; only the exception type is logged, and its message is not returned |
| The plugin did not perform the required write | 502 |
| `change_timeout_seconds` is exceeded, or the host process is unavailable or in restart backoff | 503 |

- The plugin branch of the create request has no discriminator mapping: OpenAPI cannot map arbitrary plugin families. The
  built-in branch keeps its discrimination by family, the plugin branch sits beside it, and the family name selects the
  branch, so a built-in family's request is never accepted by the plugin branch. This matches the tag APIs, whose family
  became a string.
- A need that only means removal (for example, taking down a document) uses forget; core provides no physical delete. In
  `forget_artifact` the plugin can clean the body and indexes out of its own storage, while the revisions and Sources in
  core are kept.
- **Concurrency**: user changes and background `generate` calls can overlap. When a `generate` writes an
  Artifact it read outside the transaction, core checks the revision it read (see 3.5); a conflict rolls the whole
  invocation back, and the next invocation decides again from the changed state, so a user change is never silently
  overwritten by a plugin write based on old content.

## 5. Consumption cursor

Each background call of an Artifact plugin processes one Source window after the cursor in that Scope:

- The window holds at most `inputs.max_sources` Sources. When it has no matching Source, the plugin is not loaded and the
  cursor advances with an acknowledgment.
- Sources in the window whose type does not match are filtered out, but the cursor still advances past the whole window;
  a matching Source that lacks the required Projection fails the invocation instead of being skipped.
- The cursor advances only by CAS in the executor's commit transaction; plugins never see its value and have no way to
  write it. Even if leadership changes or the invocation is dispatched twice between reading the window and committing,
  the same window commits only once.
- Whether work is pending is decided from persisted data (the gap between the Source journal position and the cursor), so
  pending input is not lost when Server restarts. Plugins with `on_sources` are dispatched within about 2 seconds of a new
  Source write.
- Without `scopes`, automatic scheduling covers every Scope whose journal is past the cursor; with `scopes`, only Scopes
  on the list are accepted.

## 6. Plugin host process

Synchronous calls must return within the request's time limit, so they cannot start a Worker each time: every Worker is a
fresh Python process, and importing core's execution modules takes seconds. Synchronous calls therefore go to a
long-lived host process:

| Call | Where it runs |
| --- | --- |
| Input validation, `resolve`, and Projections for Source writes | Host process |
| `create_artifact`, `update_artifact`, `merge_artifacts`, `forget_artifact`, `restore_artifact` | Host process |
| `render_artifact`, `search_artifacts` | Host process |
| `generate` | Supervisor Worker |

- **A group of processes per plugin**: each Server process keeps a group of host processes for each loaded plugin, and
  plugins never share a process. One plugin blocking, crashing, or being terminated does not affect the others, and
  per-plugin dependency isolation later needs a separate interpreter per plugin anyway.
- **Count**: once a plugin loads, one host process starts and stays. Every plugin implements `render_artifact`, so every
  loaded plugin has at least one. When all of the plugin's processes are busy and requests are queuing, core starts
  another, up to the plugin's limit; extra processes stop after 5 idle minutes. The plugin's limit is its declared
  `host_processes`, which deployers can override with `POWERCONTEXT_SERVER_PLUGIN_HOST_PROCESSES` (JSON keyed by plugin
  name). Host processes of all plugins together stay within `POWERCONTEXT_SERVER_PLUGIN_TOTAL_HOST_PROCESSES`; at that
  limit no process is added for load and requests queue on the existing ones. Each plugin's first, always-running
  process is exempt from the total. A new process takes seconds to start, so extra
  processes help only with sustained load.
- **Execution**: the host process imports `plugin.py` once at startup and compares the declaration, and the writer runs
  inside the host process. One host process can serve several requests concurrently, up to a limit set in the Server
  configuration; requests go to the process with the fewest in flight.
- **Timeouts**: each call has its own time limit (Source writes, presentation, and search use Server's synchronous call
  limit; user changes use `change_timeout_seconds`). When a request exceeds its limit, core cancels only that request:
  while the plugin awaits I/O the cancellation takes effect at once, the write transaction rolls back, the request returns
  504, and other requests in the same process are unaffected.
- **Loss of response**: host processes report a heartbeat to Server. When a plugin blocks the event loop (CPU-heavy work,
  or a blocking call without `await`), cancellation cannot take effect and the heartbeat stops; past the heartbeat limit
  core terminates the process. Requests that passed their own time limit before then return 504; requests still in
  flight at termination, including the one that blocked, return 503. A crash also returns 503 for in-flight requests. Plugins should move CPU-heavy work into `asyncio.to_thread` or into
  background `generate`.
- **Restarts**: when the plugin has no usable host process, core restarts one after a backoff; during the backoff the
  plugin's synchronous calls return 503, and background calls are unaffected.
- **Long work belongs in the background**: more processes only help requests that are slow but finish within their limit.
  Work measured in minutes, such as parsing large files or embedding in bulk, should save its input, submit a Source, and
  return at once from the API, leaving `generate` to process it in a Worker while the page polls for status.
- **Code changes**: a host process does not re-import the plugin while it lives, and checks the code fingerprint when it
  starts. Restart Server after changing a plugin, the same rule as for Workers.
- **Isolation**: as with Workers, the host process isolates ordinary failures and is not a sandbox for untrusted code.

**In-memory record of active plugins**: each Server process records in memory the plugins it has loaded: name,
directory, kind, declaration digest, check result, and the current host process state (not started, running, or in
restart backoff). Routing user requests, starting host processes, and dispatching Workers all use this record. It is not
persisted or synchronized across processes, and is rebuilt from the plugin directory when Server restarts. The
operational APIs return check results, declarations, and permanent failures reported by this instance's host processes;
host process runtime state is visible through logs and metrics.

## 7. Public reads, presentation, and search

Core serves reads directly, without running plugin code:

- list / get / revisions / governance / tags reuse the existing generic Artifact read paths. Plugin family `content` is
  returned as the JSON the plugin wrote, without a schema in `pc_artifact_family_schemas`. Merge-frozen, deprecated, and
  retired Artifacts are presented under the shared merge and lifecycle rules.
- List items carry only metadata; `title` and `summary` are empty for plugin families, and content is read with get.

A plugin may keep only digests or references in `content` and store large content in its own storage (a knowledge base
document, for example, records only the digest of its chunk set). The `content` returned as is then cannot be presented.
Presentation and search therefore belong to the plugin:

```python
class RenderRequest(BaseModel):
    scope_id: str
    artifact: ArtifactSnapshot            # the exact revision to present
    caller: Caller | None

class Rendering(BaseModel):
    format: Literal["markdown", "text"] = "markdown"
    text: str

class SearchRequest(BaseModel):
    scope_id: str
    search: dict[str, JsonValue]          # the complete request of the generic search API as JSON, unchanged
    max_bytes: int | None = None          # from Prepared Context: the request's byte budget
    caller: Caller | None

class SearchHit(BaseModel):
    ref: ArtifactRef                      # the exact revision matched
    text: str                             # a passage to use as context, such as one chunk
    score: float | None = None
    locator: dict[str, JsonValue] | None = None   # where the passage sits in the Artifact, such as a page or chunk number

class SearchResult(BaseModel):
    hits: Sequence[SearchHit]
```

- **Presentation**: `GET .../{artifact_id}/rendering` calls `render_artifact` and returns the plugin's default presentation;
  read APIs still return the original `content` for programs. A revision's presentation does not change under the same
  plugin version, so core may cache it by family, ID, revision, and plugin version. Built-in families do not offer this API.
- **Search**: the generic search API passes every field of `SearchArtifactsRequest` (`query`, `query_vector`, `indexes`,
  `mode`, `filters`, `admission`, `fusion`, `rerank`, `min_score`, and so on, except `include_scores`, which only decides
  whether core returns scores) unchanged to `search_artifacts`, which
  interprets them against the plugin's own indexes; a plugin raises `InvalidContent` for controls it does not support, and
  the API returns 422. Core keeps only matches that are active current revisions the caller may read, returns the exact
  revisions in the plugin's order, and adds the plugin's scores when `include_scores` is set. A plugin therefore cannot
  return data the caller cannot see through search. After filtering, results may number fewer than requested; core
  does not fetch more.
- **Prepared Context**: `assembly.sections` may list plugin families. Core calls `search_artifacts` with Prepared Context's
  `query`, the section's `limit`, and the request's byte budget, and fills the matched passages in section order as
  context entries that, like built-in entries, cite exact revisions and count toward the byte budget and the receipt;
  entries beyond the budget are truncated or left out. When the plugin is unavailable (no usable host process, a
  timeout, or a failed search), core omits that section and records why in the receipt, and the other sections are
  returned as usual. A section may carry an optional `search` with the fields of a search request other than `query`
  and `limit`, passed on to the plugin unchanged; built-in families that carry `search` return 422.
- Review and Recall are not open to plugin families; those APIs return an explicit "not supported" error, and
  `GET /v1/capabilities` lists plugin families.

## 8. Loading and lifecycle

- At startup, Server checks each direct subdirectory of `POWERCONTEXT_SERVER_PLUGINS_DIR` (no plugins load if it is
  unset): it imports `plugin.py` in a time-limited child process and validates the declaration without calling `setup`.
  Once the check passes, Server registers the Source types or family the plugin provides (reads, search, and the generic
  merge APIs), registers a Supervisor binding when there is a schedule or trigger, and adds the plugin to this process's
  record of active plugins. A failed check affects only that plugin.
- When Server stops, it stops accepting synchronous calls and ends host processes first, then stops the Supervisor and
  reclaims Workers through the existing flow.

- A plugin has only two outcomes, `loaded` and `failed`, kept only in process memory. Server persists no plugin enabled
  state, registration generation, or configuration snapshot; each startup re-checks the directory as it is. Plugin code
  is imported only in the check child process, host processes, and Workers, never in the Server process.
- With no hot reload, no registration generation is needed to fence old Workers; the existing Supervisor lease fence is
  enough to fence stale commits after a leadership change.
- A Worker re-imports plugin code on every invocation and checks the code fingerprint before importing (see 1.1). Once
  the plugin directory is modified while Server runs, new Worker invocations and newly started host processes fail and
  ask for a restart, so one Server never mixes old and new code. Deployers should restart Server after a change.
- Server instances in the `api` role run no background work, but they also check plugins and register families and
  Source types for reads, search, Source writes, and user changes; they start host processes and do not
  dispatch Workers. Instances in the `background` role receive no requests and start no host processes.
- Adding or removing plugins at runtime (hot reload) and plugin-defined APIs are covered by
  [RFC #2579](https://github.com/oceanbase/powercontext/pull/2579), built on host processes.

## 9. Execution constraints

- **Isolation**: `generate` runs in Worker child processes started by the Supervisor and synchronous calls run in
  host processes, so crashes, memory leaks, and blocking do not affect Server. Child processes isolate ordinary failures;
  they are not a sandbox for untrusted code: a plugin runs with the child process's operating-system privileges and can
  access its files, network, and environment variables.
- **Timeouts and budgets**: `timeout_seconds` is the total Worker limit, `transaction_timeout_seconds` is the write
  transaction block limit, and `max_workers` is the plugin's concurrency limit across Scopes; each maps to an existing
  Supervisor binding parameter or is enforced by the executor.
- **Lock impact of the write transaction**: while the block is open it locks the heads and cursor rows involved; on SQLite a
  write transaction blocks all other writes to the database. The block must therefore be short, and exceeding its limit
  rolls it back.
- **Leftover invocation intents**: after a plugin is removed, the invocation intents it left behind are no longer
  processed and do not block the database readiness check.
- **Failure and backoff**: a failed call commits no core data, and that plugin in that Scope enters the Supervisor's
  existing backoff without affecting other Scopes or plugins. Core never skips input automatically because of repeated
  failures; persistent failures require fixing the plugin or the data and restarting.
- **Multi-instance deployments**: with several Server instances on OceanBase, dispatch happens only on the instance holding
  the Supervisor leader lease; Source writes, reads, presentation, search, and user changes can run on any instance, each using
  its own host processes. Plugin-owned storage must be reachable from every instance; the dedicated storage core allocates
  lives on the shared database backend and meets this naturally. A SQLite deployment has a single Server process.

## 10. Persistence

| Data | Handling |
| --- | --- |
| `pc_sources`, Projections, the Source journal, `pc_source_definition_manifests` | Kept; definitions and written results of plugin Source types |
| `pc_artifacts`, `pc_artifact_heads`, `pc_artifact_lineage_*`, merge records, handles, tags | Kept; Artifact plugin results |
| `pc_source_cursors` | Kept; Artifact plugin consumption cursors, keyed by `(scope_id, plugin:<name>)` |
| Supervisor invocation intent, pending, and lease tables | Kept; plugin bindings share them with built-in bindings, and they back `GET /v1/plugins/{name}/scopes`. Plugin bindings start with `plugin:` and are not registered in the database |
| The new `metadata` column of `pc_artifacts` | Added; nullable, stored as canonical JSON bytes like `content`, for additional information that is never searched. Revisions plugins write record the plugin name and version digest; built-in families leave it empty. It does not take part in content digests |
| `pc_artifact_fts` and `pc_artifact_heads.searchable_text` | Used only by built-in families; plugin families do not write them |
| Columns the old plugin frameworks added to `pc_artifact_processing_binding_states` (desired state, management phase, registration generation, and so on) | Removed |
| `pc_artifact_family_schemas` | Removed |
| Search state and vector index data for custom family declarative indexes | Removed; the implementation PR confirms built-in families do not depend on them before dropping the tables |
| Artifacts, heads, and lineage written by old Artifact plugins | Not migrated; the upgrade is refused while any remain, see below |
| Dedicated plugin storage (`plugins/<plugin name>.sqlite3` or the `powercontext_plugin_<plugin name>` database) | Not part of core's schema; core only allocates it, and the plugin and the deployer own its tables, migrations, and cleanup |
| Other plugin-owned indexes and storage | Not part of core; managed by the plugin and the deployer |

Additions and removals ship as **one new migration revision**; the migration resources of released versions stay
unchanged. Its notes list the tables, columns, and data ranges added and removed. The migration preflight first confirms the old Artifact plugin
framework left no data behind: Artifacts of old plugin families, and old plugin registrations and invocation intents.
If it finds any, it refuses the upgrade, identifies the retained storage, and leaves the database unchanged.
There is currently no supported in-place upgrade path for these databases. Unloading plugins, deleting plugin directories, or exporting archives does not clear the retained framework records, even when no Artifacts were generated. Keep the database on the previous version until a supported migration is available. A separate fresh database can use the new version, but this does not migrate old plugin data; do not manually delete framework records to bypass the check. The migration drops these tables only when they are empty.

The readiness check of this revision,
which Server runs against the current database at every startup, differs from the previous one in two ways:

- Bindings of invocation intents that start with `plugin:` count as plugin bindings and need no database registration.
  Intents a removed plugin left behind are not processed, are visible in the operational APIs, and do not stop Server
  from starting; they are processed again once a plugin with the same name returns.
- The full-text index check covers only built-in family data.

The format version of Artifact revision records in export and restore (portable archives) increases by one and includes
`metadata`. Restoring an export of the old format leaves `metadata` empty; older Servers cannot restore exports of the
new format.

## 11. API changes

| Change | Content |
| --- | --- |
| Removed | `/v1/admin/artifact-plugins` and its subpaths; the old Artifact plugins' `plugin.yml` manifest |
| Removed | Custom family declarative indexes (`ArtifactSearchDeclaration`, `TextIndex`, and so on), `ArtifactFamily` schema declarations, `ArtifactDraft`, and the old Worker plugin executor |
| Added | `powercontext.plugins`: `ArtifactPlugin`, `Inputs`, `Interval`, `Cron`, `PluginContext`, `PluginStorage`, `PluginModels`, the writer and read interfaces, and the user-change request models and `InvalidContent`, and the presentation and search request and result models |
| Changed | The body of `POST /v1/scopes/{scope_id}/artifacts` gains a plugin branch `{"family", "content"}`; core allocates the ID, and the plugin's `create_artifact` handles it. `CreateArtifactRequest` becomes a choice between the built-in branch `CreateBuiltinArtifactRequest` (the former union discriminated by family) and the plugin branch `CreatePluginArtifactRequest`, selected by family name: built-in names take the built-in branch with unchanged validation; other names take the plugin branch, and a family no plugin provides returns 422. In the generated Python client, built-in requests gain one wrapping level, and `ArtifactCreated.family` changes from the built-in family enum to a string |
| Changed | The `source_type` of `POST /v1/scopes/{scope_id}/sources` changes from an enum allowing only `content` to a string (still defaulting to `content`). It may name a Source type a plugin defines; `content` is then that type's input, which the plugin validates and resolves into a Source. Unknown types return 404. The `SourceType` enum remains |
| Added | `GET /v1/plugins`, `GET /v1/plugins/{name}`, `GET /v1/plugins/{name}/scopes` (`server.admin`, read-only) |
| Added | `GET .../{artifact_id}/governance`, `POST /v1/scopes/{scope_id}/artifacts/{family}/merges`, `POST .../{artifact_id}/forget`, `POST .../{artifact_id}/restorations`: generic APIs on the shared merge engine registry that work for every registered family (Experience and Atomic Memory among built-ins, plus loaded plugin families, which the matching plugin methods handle). Atomic Memory's dedicated APIs are unchanged |
| Changed | `PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` accepts plugin families with a `{"content": {...}}` body, handled by the plugin's `update_artifact` |
| Changed | The tag APIs accept plugin families: `TaggableArtifactFamily` changes from an enum to a string in the `ArtifactReadFamily` format, and Server accepts built-in families or loaded plugin families. The wire format is unchanged; generated clients lose the enum type |
| Changed | The generic Artifact read APIs support plugin families; for plugin families, the generic search API passes the complete request to the plugin's `search_artifacts` and returns 422 when it is not implemented; `GET /v1/capabilities` lists plugin families |
| Added | `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/rendering`: the default presentation of a plugin family Artifact, provided by the plugin's `render_artifact` |
| Changed | `POST /v1/context/prepare`: `ContextAssemblySection.family` changes from an enum to a string that may name a loaded plugin family; an optional `search` (the fields of a search request other than `query` and `limit`) applies to plugin families only; the family of receipt entries changes from an enum to a string that may name a plugin family |
| Changed | The format version of Artifact revision records in export and restore increases by one and adds `metadata` |
| Changed | The environment variable `POWERCONTEXT_SERVER_PLUGINS_DIR` replaces `POWERCONTEXT_SERVER_ARTIFACT_PLUGINS_DIR` |
| Added | Environment variables `POWERCONTEXT_SERVER_PLUGIN_HOST_PROCESSES` (JSON overriding host process limits by plugin name) and `POWERCONTEXT_SERVER_PLUGIN_TOTAL_HOST_PROCESSES` (total host process limit in each Server process) |

After `openapi/powercontext.yaml` is updated per the table, `src/powercontext/http/_generated/` and each integration's
operation table are regenerated.

## 12. Observability

Plugin calls reuse the Supervisor's and Worker's existing operation vocabulary, execution identities, and outcome fields,
and no request ID is generated for scheduled calls. New fields identify the plugin name, the method called, where it ran
(Worker or host process), the trigger, and the size of the writes; host process starts, terminations, and restarts each
record one event.

- Metric labels may use the plugin name, method, and execution location, never Scope IDs.
- Logs go through `log_safely` and exclude Source content, Projections, Artifact content, and environment variable
  values; plugin exceptions are logged only by type and known error category, never by message.
- New fields are registered in the allowlists per the developer guide and documented in both locales' observability docs.
- Call outcomes go only to logs and metrics and are not persisted, so the operational APIs report no "last call result".

# Drawbacks

- **Host processes hold resources**: each Server process gets at least one more long-lived process for each loaded
  plugin, more under load, and the count grows with instances in multi-instance deployments. Each host process is a
  full interpreter with the core runtime and the plugin loaded, so its memory is of the same order as a Server
  process's, and more for plugins with heavier dependencies. Synchronous calls add one inter-process round trip and
  serialization.
- **Synchronous calls depend on the plugin being available**: while a host process is crashed or in restart backoff, the
  plugin's Source writes and user changes return 503; defects in plugin code show up directly as failed user requests. A
  plugin that blocks the event loop makes other requests in the same process fail with it.
- **The write transaction holds locks**: the block holds database locks, which on SQLite block other writes. A plugin that
  does slow work in the block slows every write in Server until the block times out and rolls back.
- **Plugin-owned storage is not guaranteed consistent with core data**: they are not in the same transaction, so a failed
  commit can leave entries in owned storage. Plugins must overwrite by stable ID, keep immutable records keyed by
  content digest, clean up unreferenced records, and defer to core's current data; owned storage must also support
  idempotent writes, be durable on write, and be readable right after a write.
- **Every background call starts a Worker and loads the plugin**: process startup and factory initialization have a fixed
  cost that rules out second-level high-frequency background calls, and plugins cannot reuse connections or caches across
  Worker calls.
- **Dedicated storage is isolated only by convention**: the plugin and Server use the same database login, so a plugin can
  technically reach core's tables.
- **Old and new ways to add Source types coexist**: until the follow-up proposal lands, Source types can come from a
  plugin's own definitions in this proposal or from write plugins of the old Source plugin framework. Both register in
  the same definition manifests, and names must not collide.
- **Not a security sandbox**: Workers isolate ordinary failures but do not restrict a plugin's access to files, network, or
  credentials, nor impose hard memory or CPU quotas.
- **Dependencies must be compatible**: every plugin shares one Python environment with Server, and deployers resolve
  dependency conflicts.
- **Deploying the same code twice takes extra care**: the family is part of the declaration, so copying the same code into
  two directories fails the check with a family conflict. A plugin that needs several deployments should read identifiers
  such as its family from environment variables.
- **Content structure is not governed by core**: core does not validate a `content` schema, and plugins validate
  user-submitted content; plugins and applications must keep historical revisions interpretable.
- **Presentation and search depend on the plugin**: presentation, search, and Prepared Context for plugin families go
  through the host process; when the plugin is unavailable, presentation and search return 503 and Prepared Context
  omits the section; without `search_artifacts`, a plugin's data cannot
  be used through generic search or Prepared Context.
- **Servers may load different plugin versions**: core records which plugin version wrote each revision but does not stop
  instances from loading different versions; whether old and new versions can read and write the same data at once is the
  plugin's responsibility. Summarizing the versions each instance has loaded needs an instance registry table, which is
  left to the follow-up plugin installation proposal.
- **Code changes require a restart**: without hot reload, Server is briefly unavailable while plugins update.

# Rationale and alternatives

| Option | Trade-off |
| --- | --- |
| Keep the current design and only simplify the interfaces | Limited improvement for plugin authors; the cost of maintaining lifecycle state machines, the management service, and schema pinning remains |
| Describe plugins in a manifest file (YAML) | Plugins must maintain a manifest alongside code and keep their fields in sync, and variable substitution, config models, and export conventions in the manifest are another set of rules. Declarations in code are validated by the same Pydantic model, and plugin authors write only Python |
| Run plugins in the Server process | Simplest to deploy and call, but a plugin failure can take Server down; the Supervisor already provides isolation and scheduling, so there is no reason to build another |
| Plugins manage their own storage and cursors entirely | Core's read APIs could not be used directly, every plugin would reimplement window reads and idempotency, and cursors would be hard to commit atomically with results |
| Plugins return drafts, or the writer stages operations in memory and commits at the end | Atomic, but plugins cannot see real revisions before the commit and struggle to write their own index; merge, undo merge, and lifecycle semantics would need reimplementing in memory; search would not see staged content |
| Wrap the whole `generate` in one transaction | Model calls can take minutes, and holding locks that long blocks other writes, the whole database on SQLite; plugin-owned storage is another database that one transaction cannot cover anyway |
| A short write transaction block inside `generate` (this proposal) | Slow work stays outside the block; inside it, core's write operations and validation are reused directly, real revisions are returned, and reads see the block's writes; at the end it commits with the cursor and acknowledgment, and an exception rolls back. The cost is holding locks inside the block, bounded by a time limit |
| Queue user changes for the plugin's next background call | Callers can only wait asynchronously; a change that always fails blocks later generation in the Scope; and the request queue must be persisted, while core has no task management today |
| Core executes user changes directly, without the plugin | Simple to implement, but the plugin never sees the submitted content: it cannot validate it, and its own storage and indexes catch up only after a later rebuild. Storage belongs to the plugin, so changes should go through the plugin too; built-in families likewise create and edit through their own family code |
| One `write` method for both create and edit | A create carries no ID and core allocates one, while an edit must name the ID and the expected revision; the inputs and checks differ, and one method would make the plugin tell them apart itself |
| Dispatch a Worker for each synchronous call | Reuses the existing mechanism, but each Worker starts a new Python process, and importing core modules alone takes seconds, which cannot sit on a user request path |
| Run Source `resolve` and similar code in the Server process | Saves an inter-process round trip, but a blocking or crashing plugin affects Server; a plugin's sibling modules enter `sys.modules` under top-level names, so same-named modules of different plugins collide and cannot later be reloaded reliably |
| A long-lived host process for synchronous calls and Workers for background calls (this proposal) | Synchronous calls need no process start each time, and the Server process imports no plugin code; background calls keep the Worker's per-call isolation and budgets. The cost is the resources and management of long-lived processes |
| Plugin storage inside core's transactions (plugins create tables in core's database) | Atomic commits, but core would manage plugin migrations, upgrades, and permissions on three backends, and plugin data would mix into core's schema. Plugin storage belongs to the plugin and stays out of core |
| Two-phase commit between plugin storage and core | Most plugin storage, such as object and vector stores, does not support XA, and core would need a coordinator for each kind of storage. Writing immutable content-addressed records first and making core's commit the only point where they take effect gives the consistency needed |
| One plugin declaring several families | Could write several families in one transaction, but declarations, permissions, and merge registration would all need a multi-family design. Cooperating cases are served by two plugins plus cross-family reads |
| Hand core's environment variables or database settings to plugins | Core's configuration does not all come from environment variables, and a plugin with core's database credentials could bypass the writer. Core provides the wrapped `ctx.storage` and `ctx.models` instead |
| Plugin-specific trigger and management APIs | Callers would have to tell plugins from built-ins; the existing Source and Artifact APIs already cover the operations callers need |
| Generic merge APIs for plugin families only | Needs a separate family allowlist in the APIs. The registry already decides which families can be changed, and a family without an adapter cannot register; built-in permission checks live in the engine, so both entry points apply the same checks |
| Core builds a full-text index for plugin families from declared fields | Plugin authors need no index of their own, but core does not know how content is chunked or whether it suits full-text or vector search, so the index is often useless; it would also share index tables with built-in families, and the readiness check would have to tell them apart. Search belongs to the plugin, and core only filters by permission |
| Reads also go through the plugin (for example a `read_artifact` that expands content) | Generic reads would return complete content, but the most frequent read path would enter the host process every time, and reads would fail whenever the plugin is unavailable. Reads stay with core, and presentation has its own API |
| Register plugin bindings and families in the database (the old Artifact plugin framework's approach) | Detects another plugin taking over an existing family and leftover invocation intents, but core must store and maintain plugin state and provide a management operation to resolve conflicts. The new framework has no stable plugin identity, so a registry would catch little more; it is left to the proposal on plugin installation and distribution, to be designed with plugin identity |
| Record the plugin version in a separate table, in `created_by`, or under a reserved key of `content` | A separate table must also join export and restore; changing `created_by` or `content` alters the meaning of existing fields and the content digest. A `metadata` column needs only one added column and an export format upgrade |
| Hot reload in this proposal | Requires each instance to rescan on its own, fencing commits from old Workers, and switching host processes; a separate proposal is clearer |

Reasons for this choice:

- A plugin author writes only `plugin.py`: one declaration, one factory, and one or two methods.
- Callers use only the existing Source and Artifact APIs and are unaware of plugins.
- Isolation, scheduling, triggers, backoff, and leadership all reuse the Supervisor already in production.
- Writes reuse core's existing implementation, so plugin writes and user changes follow the same semantics; user changes
  go through the plugin, so plugin storage stays in step.
- Sources and Artifacts stay in core's unified storage, so the existing read APIs, lineage, merge records, and access
  control apply directly.
- Core manages only the two core data kinds and their progress and leaves everything else to plugins.

# Prior art

- **Dify plugins**: interfaces are defined per plugin type, plugins implement the matching methods, and Dify calls them
  when a workflow or application needs them; plugins run in a separate plugin daemon. This proposal keeps the idea that the
  host defines the interfaces and when to call them: synchronous calls use long-lived host processes that core manages,
  and background calls reuse PowerContext's existing Supervisor Workers.
- **pytest plugins and setuptools entry points**: plugins declare what they provide as Python objects that the host reads
  after importing them, with no separate manifest file.
- **Transaction context managers**: interfaces such as SQLAlchemy's `async with engine.begin()` open a transaction when the
  block starts, commit when it ends normally, and roll back on an exception. `writer.transaction()` follows the same usage
  and also commits the cursor and acknowledgment.
- **Existing PowerContext foundations**: scheduling, invocation intents, Workers, and lease fences of the
  [Artifact processing Supervisor](1515_artifact_processing_supervisor.md); the [shared merge methods](1859_artifact_merge.md);
  the generic Artifact read and write APIs and the `lineage_only` Content Source built-in families record on edits;
  `SourceDefinition` / `SourceProjection`, the Source journal, and consumption cursors.

# Unresolved questions

| Question | Notes |
| --- | --- |
| Default limits for the write transaction block | Whether 30 seconds is right; whether SQLite and OceanBase need different defaults; per-block operation and byte limits |
| Host process defaults | Default synchronous call limit, per-host-process concurrency limit, heartbeat limit, idle stop time, total host process limit, and restart backoff |
| Permission to create the dedicated database | When Server's database login cannot create databases, whether to allow falling back to tables prefixed by plugin name in core's database, besides the deployer creating the database in advance |
| Plugin families in Recall | Prepared Context is covered; whether Recall should be, and how its candidates are defined |
| Passages in generic search results | The generic search API returns only exact revisions, and the passages a plugin returns are used only by Prepared Context. Whether search results should add passages and their locations |
| Naming families and Source types | Whether they must start with the plugin name, so naming alone keeps plugins from taking over each other's families. With the prefix, core can map a family to its plugin directory even when `plugin.py` fails to import, and return 503 for that family instead of 404, distinguishing it from a removed plugin |
| Search controls in Prepared Context | Letting built-in families accept a section's `search` too is a new optional field that leaves existing calls unaffected; a separate proposal is recommended. Removing or renaming Prepared Context's other feature-specific parameters is a breaking change that needs a new API version, so v1 leaves them as they are |
| Shrinking the window | Built-in Atomic Memory shrinks the next Source window when the model times out. Plugins cannot affect the window size, so an oversized window keeps timing out. Whether plugins may request a smaller window for the Scope with an agreed exception |
| Windows that keep failing | A Source window that always fails blocks later invocations in the Scope. Whether to offer an operation that skips it or moves it to a dead letter, and how to record skipped input |
| Consuming every Source type | `inputs.source_types` must list each type; built-in Atomic Memory consumes every Source usable for generation. Whether to support `"*"` for all types |
| Built-in-only capabilities | Scope Prompt management, the write gate with decision observations, and model usage statistics serve only built-in families today, and plugins cannot use them. Whether and how to open them to plugins |
| Atomic Memory's dedicated APIs | With the generic merge APIs, Atomic Memory merge, forget, and restoration have a dedicated and a generic entry point that behave the same. Whether to keep the dedicated APIs or make them aliases of the generic ones |

# Future possibilities

- Hot reload and plugin-defined APIs (including plugin pages): built on host processes, see [RFC #2579](https://github.com/oceanbase/powercontext/pull/2579).
- Standalone Source plugins and collection: plugins that only provide Source types; central configuration of collection
  targets that devices pull and sync; running collection on a device and reporting Sources to a central Server; moving
  large files. A follow-up proposal defines them and replaces the old Source plugin framework.
- Long-lived processes for background calls too, reusing connections and initialization while keeping the interfaces
  unchanged.
- More plugin types, such as candidate content for Recall or text fragments for Prepared Context.
- Plugin installation and dependencies: installing plugins from PyPI, a Git URL, or a wheel, a separate dependency
  environment per plugin, and a registry of the plugin versions each instance has loaded.
