---
title: Configuration options
description: Manage Server parameters through the Dashboard or CLI and learn about configuration scopes, when changes take effect, and deployment environment variables.
---

# Configuration options

Windows support is `experimental`.

Use an environment file or process environment variables for deployment settings such as the database connection,
listener address, port, and credentials. The Server stores managed parameters in the primary database.
After initialization, use the Dashboard or CLI to change them.

`server run` loads `.env` from the current working directory by default. Pass `--env-file <path>` to select a
different file or `--no-env-file` to skip file loading. For deployment settings and initial parameter values,
**CLI options take precedence over process environment variables, then the selected file, then defaults**.
On subsequent starts, the Server uses the values saved in the primary database for initialized parameters.
To [add Generation to an existing deployment for the first time](../get-started/configure-models.md#add-generation-models-to-an-initialized-deployment),
use the offline maintenance command. Agent hosts can load their own environment files according to their host-specific rules.

For the configuration-file workflow, including generation, redacted inspection, validation, and launch, see
[Configure a Server environment](../get-started/configure-server-environment.md). Treat every environment file as a
secret-bearing deployment artifact.

`service install` additionally requires the file to be a regular, non-symlink file owned by the current user with no
group or other permissions. The service records its identity and refuses to launch if the file is replaced or its
ownership, permissions, or contents change; run `service install` again after an intentional update.

## Manage Server configuration

Servers using persistent SQLite, embedded seekDB, or OceanBase support unified configuration management.
In-memory SQLite does not support it.

### First startup and multiple replicas

Servers that share a primary database have two configuration scopes. Each writable parameter belongs to exactly one scope.

| Scope | Processes that share the value | Examples |
| --- | --- | --- |
| `global` | All Servers | Generation model `generation_model`, full-text retrieval weight `recall_fts_weight` |
| `server` | Servers with the same `config_id` | Memory Worker concurrency limit `memory_max_workers`, log level `logging_level` |

For a single Server, you can omit `POWERCONTEXT_SERVER_CONFIG_ID`. It defaults to `default`. If replicas need
different instance settings, assign stable IDs such as `worker-a` and `worker-b` before their first start.
Keep the same ID across restarts. A new ID initializes a separate set of instance parameters without copying the old values.

At startup, the Server initializes the shared configuration and the instance configuration for its ID separately.
The first process to successfully write each scope determines its initial values. Other replicas reuse the saved
values. If the replicas start with different shared settings, start the one with the intended values first and
confirm the saved configuration before starting the rest. Before upgrading an existing deployment, see
[Database migrations](database-migrations.md#stopping-starting-and-upgrading-services).

### View and change parameters

In the Dashboard, open **Runtime state**, expand **Configuration**, and find the row by scope and parameter name.
Enter the value as JSON, such as `4` for a concurrency limit or `"INFO"` for the log level. Select **Save** to update
that row only.

The CLI connects to the Server using the [client connection settings](#cli-server-connection). This example lists
saved parameters, sets the Memory Worker concurrency limit for `default` to 4, and checks the saved result.

```bash
powercontext config show --live
powercontext config show --live --name memory_max_workers --config-id default
powercontext config set memory_max_workers 4 --config-id default
powercontext config show --live --name memory_max_workers --config-id default
```

Omit `--config-id` on a query to see matching records for all initialized instances. When changing a `server`
parameter, omitting `--config-id` targets `default` even if you connect to another instance. The update fails if
the target ID has not been initialized. Omit `--config-id` when changing a `global` parameter.

Use `--batch` to change both retrieval weights together. The Server checks the resulting combination.
The two weights cannot both be zero. If any change fails validation, the entire batch is rejected.

```bash
powercontext config set --batch '[{"name":"recall_fts_weight","value":2},{"name":"recall_vector_weight","value":1}]'
```

The Dashboard and CLI both use `GET /v1/config` and `PUT /v1/config`. With access control enabled, reading
requires `server.observe` or `server.admin` and writing requires `server.admin`. Only administrators can see the
lists of Scopes eligible for automatic Experience and Skill approval. With authentication disabled, only trusted
local connections can manage configuration.

### When changes take effect

The Dashboard and `config show --live` show saved values. Processes may adopt them at different times.
Check `edit_level` to see how each parameter takes effect.

| Edit level | What happens after a change |
| --- | --- |
| `dynamic` | No restart is required. Each Server process checks the configuration version every 5 seconds by default. After a refresh, new requests and newly dispatched tasks use the new value. Work in progress keeps the old value. |
| `static` | Each process that uses the parameter picks up the new value on restart. For shared parameters, restart every replica that uses them. |
| `readonly` | Available for inspection only. Examples include the database type and Embedding Profile. |

For example, lowering `memory_max_workers` from 4 to 2 lets all 4 running Workers finish. The scheduler dispatches
new Memory tasks only when fewer than 2 Workers are running. This limit applies per process.

Query a static parameter by name to see whether the process answering the request needs a restart. For instance
parameters, specify the `--config-id` of that process. With access control enabled, viewing restart status also
requires `server.observe`.

```bash
powercontext config show --live --name logging_level --config-id default
```

If `pending_restart` is `true`, the process still needs a restart. If it is `false`, this change requires no
further restart. If the field is absent or `null`, the status is unknown. Check other replicas separately.

## Deployment system prompts

| Variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_SYSTEM_PROMPTS` | `{}` | JSON object mapping binding IDs to a positive integer `version` and a `keys` object containing replacement default guidance keyed by supported Prompt operations |

See [Configure deployment-owned system prompts](../workflows/manage-prompts.md#deployment-system-prompts) for
a JSON example and the Scope binding workflow.

## Atomic Memory

See [Use Atomic Memory](../workflows/atomic-memory.md) for creation, search, lifecycle and restoration examples,
and [offline migration](atomic-memory-migration.md) for existing databases.

Restoration previews require an explicit shared signing key. Every process that generates or validates tokens must
use the same secret and key ID:

| Variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PREVIEW_SIGNING_SECRET` | unset | Secret of at least 32 characters; without it, previews and token validation return `422 invalid_preview`, while direct restoration remains available |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PREVIEW_SIGNING_KEY_ID` | `atomic-memory-v1` | Current key ID, 1–128 characters; deployment configuration loads only this one key |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PREVIEW_TTL_SECONDS` | `300` | Preview lifetime, 1–3600 seconds |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_RESTORE_RETRY_BUDGET` | `3` | Re-read and preparation retries after `atomic_memory_changed` during restoration without a token, 0–10; the default permits the initial attempt plus 3 retries |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_RELATED_MODE` | `auto` | Related-memory recall during Source processing, also applied to earlier candidates of the same window under built-in Prompts: `auto`, `fts`, `vector` or `hybrid`; auto selects fts without a profile and hybrid with one |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_RELATED_MAX_DISTANCE` | `1.0` | Maximum exact L2 distance for complete related-vector enumeration and for earlier candidates of the same window, nonnegative; does not apply to ordinary searches with a limit |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_RELATED_FTS_FALLBACK` | `false` | Explicitly permit full-text enumeration when the related query vector is unavailable, profiles mismatch or vector projections are incomplete; ordinary search error handling is unchanged |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_COMPARISON_BATCH_SIZE` | `20` | Maximum related objects per comparison call, positive integer; it is not a total candidate limit |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_INPUT_TOKENS_LIMIT` | `64000` | Estimated tokens per extraction/comparison input, including instructions and complete input, positive integer |
| `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE` | `per_candidate` | How Atomic Memory processes a Source window. `per_candidate` extracts candidates and compares each with its related memories; `one_pass` lists the memories to write and then returns every operation in one model conversation, which costs fewer model tokens. A window whose conversation input exceeds the token limit is still processed as `per_candidate` |

An unset secret never generates a random process key. Changing the secret or key ID invalidates old tokens; preview
again. A restoration with a token returns `preview_stale` on changes instead of reinterpreting the intent. The retry
budget does not replay a write whose commit outcome is unknown after a connection failure.

Source processing generates candidates, then enumerates related active memories satisfying permission, tag and
retrieval eligibility. Fts enumerates all qualifying matches; vector enumerates all results within its threshold;
hybrid combines both. Lexical relatedness counts both sides: a memory qualifies when the distinct candidate terms it
contains meet the lexical admission threshold for the candidate's distinct terms, or number at least the minimum match
count and cover the coverage fraction of the memory's own indexed words, including its kind. A long candidate therefore
still finds a short memory of the same fact. Ordinary search and `prepare_context` keep the query-only threshold.
Neither comparison batch size nor token budget truncates the total candidates. Oversized
comparison input reduces the batch until every candidate is processed. A single object or complete extraction input
that exceeds the budget fails the window without partial publication or cursor advancement. Fallback changes recall
evidence and requires an explicit choice; by default errors retain the window for diagnosis and retry.

Atomic Memory has no legacy collection capacity budget or compact operation. `MEMORY_MAX_ACTIVE_ENTRIES`,
`MEMORY_MAX_MANIFEST_ENTRIES`, `MEMORY_MAX_MANIFEST_BYTES` and `MEMORY_COMPACTION_*` settings remain parseable but do not
limit new memories or enable compaction. MemoryWriteGate is fail-open and only governs the write decision; it never
changes authoritative history. For a hosted decision backend, set `MEMORY_WRITE_GATE_PRIVACY_BOUNDARY=hosted_redacted`
and explicitly select `MEMORY_WRITE_GATE_SANITIZER=known_secrets`. The sanitizer covers known sensitive environment/Codex
values and a bounded set of provider-key prefixes; it is not a general PII or password detector. The sanitizer selection
defaults to `none`, and hosted-redacted composition fails with a named configuration error until one is selected.
The **tag limit per Artifact**, `tag_max_per_artifact`, defaults to 32 and can be raised to 256. Reading or writing
more than 32 labels requires a client built from the current contract. The query-label limit, `tag_max_query_labels`,
defaults to 16 and can be raised to 64. Both are shared static parameters. Restart the affected processes after
changing them. When a merge's inputs carry more normalized labels than the effective
limit, the result keeps a deterministic selection of that size, and the merge and its Source window commit normally. See [Organize with tags](../workflows/manage-artifact-tags.md#label-rules-and-storage) for the selection order.

## User data

`POWERCONTEXT_HOME` overrides the directory used by the installed Server:

```bash
export POWERCONTEXT_HOME=/srv/powercontext
```

Without an override, the default is:

- Linux: `$XDG_DATA_HOME/powercontext`, or `~/.local/share/powercontext`;
- macOS: `~/Library/Application Support/powercontext`;
- Windows: `%LOCALAPPDATA%\\powercontext`.

The default SQLite database is `powercontext.db` in this directory. Built-in background processors persist
intents and scheduling checkpoints in the same database. Existing installations require [offline migration](artifact-processing-migration.md).

The built-in SQLite backend requires Python's linked SQLite library (`sqlite3.sqlite_version`) to be **3.38.0 or newer**,
with FTS5, JSON functions, and loadable sqlite-vec for vector search. This retains the backend minimum specified in
[the Memory design](../../rfcs/0014_memory_layer_design.md#sqlite-adapter), including native vector `IN` filtering.
Older libraries are rejected before database initialization or accepting writes.

## Server

Server settings use the `POWERCONTEXT_SERVER_` prefix.

Each Server process admits at most 64 concurrent external HTTP requests, including REST, MCP, Dashboard, and health
requests. A request occupies a slot while its body is read and until its response finishes, including streaming
responses. Saturation returns `503` with error code `server_overloaded` and `Retry-After: 1` immediately, without
queueing or reading the rejected request body. Exceptions and cancellation release the slot. Trusted in-process
MCP-to-HTTP projections reuse the external request's admission.

Before downstream parsing, the Server checks the actual body against a 16 MiB limit, including chunked uploads.
An oversized declared `Content-Length` is rejected early; an absent or smaller declared length cannot bypass the
actual-byte check. Oversized requests return `413` with error code `request_too_large`, and reading stops at the
first excess chunk. This deployment-level cap is configurable and does not change domain field limits. The default
fits the current 5 MiB Skill archive limit, whose base64 representation takes at most 6,990,508 characters, plus its
JSON envelope. Lower caps can reject otherwise valid operations. Both HTTP limits must be positive integers.
Size them for available memory: 64 requests retaining 16 MiB each already represent 1 GiB of body data, before
parsing and application overhead; replay briefly copies each accepted body once before releasing its input buffer.

Public routes that do not use a request body, such as health probes and enabled Dashboard assets, still check a
declared `Content-Length` and skip buffering. Dashboard login uses the smaller of the configured limit and 32 KiB.
Remote Skill enrollment accepts only `POST`. Before reading the JSON body, the Server requires HTTPS or a loopback
peer unless `POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP` is enabled. The enrollment body limit is the smaller of
8 KiB and the configured request body limit.
Remote Skill reconciliation, Receipts, and package downloads require a valid Receiver credential before the Server
reads the body.

Reverse proxies own request-rate quotas, upload timeouts, connection limits,
and aggregate limits across Server processes.

MCP uses stateless Streamable HTTP so each tool execution receives the current request's authenticated identity.
It does not issue transport session IDs or retain resumable cross-request SSE sessions. Reconnect clients after
upgrading from a stateful Server. Persisted Scope, Memory and Handoff data are unaffected. A long-lived response
still occupies an HTTP slot until it finishes; reserve other slots for concurrent requests.

| Variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_CONFIG_ID` | `default` | Selects the [instance configuration](#first-startup-and-multiple-replicas) for this process |
| `POWERCONTEXT_SERVER_HTTP_HOST` | `127.0.0.1` | TCP listener address; ignored when `HTTP_UDS` is set |
| `POWERCONTEXT_SERVER_HTTP_PORT` | `8000` | TCP listener port; ignored when `HTTP_UDS` is set; the configuration wizard suggests `17429` for new setups |
| `POWERCONTEXT_SERVER_HTTP_UDS` | unset | HTTP Unix socket path for `server run` on Linux/macOS; selects UDS only, with no TCP listener; absolute path, at most 103 filesystem-encoded bytes, without `..` or NUL |
| `POWERCONTEXT_SERVER_HTTP_UDS_EXTERNAL_SCHEME` | unset | Operator-declared external `http` or `https` scheme for a trusted proxy on the private UDS; requires `HTTP_UDS`. Set `https` only with trusted TLS termination. Forwarded scheme and client-IP headers remain ignored |
| `POWERCONTEXT_SERVER_HTTP_MAX_REQUEST_BODY_BYTES` | `16777216` | Maximum external HTTP body bytes before parsing, including chunked uploads |
| `POWERCONTEXT_SERVER_PLUGINS_DIR` | unset | Plugin directory; each subdirectory is a plugin. See [Write a plugin](../develop/plugins.md) |
| `POWERCONTEXT_SERVER_PLUGINS_RESCAN_SECONDS` | `60` | Seconds between each Server process's scans of the plugin directory; added, changed, and removed plugins take effect within two intervals. `0` turns scanning off, so plugins load only at startup |
| `POWERCONTEXT_SERVER_PLUGIN_API_MAX_BODY_BYTES` | `33554432` | Request and response body limit of plugin routes (`/v1/plugins/{name}/api/...` and their Dashboard page forwarding), in place of the previous setting; a plugin route may declare a lower limit, never a higher one |
| `POWERCONTEXT_SERVER_PLUGIN_HOST_PROCESSES` | `{}` | JSON object overriding plugins' declared `host_processes` by plugin name, such as `{"knowledge-base": 4}`; each value is the most host processes of that plugin in each Server process |
| `POWERCONTEXT_SERVER_PLUGIN_TOTAL_HOST_PROCESSES` | unset | The most host processes of all plugins in each Server process; at the limit, no process is added for load and requests queue on existing ones. Each plugin's first, always-running process is exempt |
| `POWERCONTEXT_SERVER_SOURCE_CONTENT_MAX_CHARS` | `200000` | Effective maximum characters accepted in one Content Source write, including capture, batch, Working Note and content Source creation; `1` to `1000000`. Lowering it keeps existing Sources readable and only rejects new captures over the new limit. Built-in integrations and the Gateway still size captures for 200,000 characters and do not read this endpoint yet, so lowering the limit can reject their writes between the new value and 200,000. `GET /v1/source-limits` reports the effective value as `source_content_max_chars` |
| `POWERCONTEXT_SERVER_HTTP_MAX_CONCURRENT_REQUESTS` | `64` | Per-process external HTTP requests in flight, including full streaming responses |
| `POWERCONTEXT_SERVER_WORKSPACE` | Server startup directory | Resolution root for local project Agent Skill folders |
| `POWERCONTEXT_SERVER_MCP_ENABLED` | `true` | Enable Streamable HTTP MCP |
| `POWERCONTEXT_SERVER_MCP_PATH` | `/mcp` | MCP path |
| `POWERCONTEXT_SERVER_DASHBOARD_ENABLED` | `false` | Personal and demonstration Dashboard; local `ACCESS_MODE=disabled` needs no token, while `enforced` requires a static Bearer token; injected authentication or authorization Providers are unsupported |
| `POWERCONTEXT_SERVER_AUTH_ENABLED` | `false` | Legacy static bearer switch; `true` maps to `ACCESS_MODE=enforced` and requires `AUTH_TOKEN` |
| `POWERCONTEXT_SERVER_AUTH_TOKEN` | unset | Legacy static bearer token; used as compatibility authentication and mapped to the built-in administrator when no Authentication Provider is injected |
| `POWERCONTEXT_SERVER_ACCESS_MODE` | `disabled` | The only supported Access switch: `disabled` or `enforced` |
| `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID` | `powercontext` | Stable deployment identity used by the `server` Access Resource |
| `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID` | unset | Explicit service Principal for scheduled jobs in a multi-user enforced deployment |
| `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_DESCRIPTION` | unset | Optional display-only description for the scheduled service Principal |
| `POWERCONTEXT_SERVER_PUBLIC_URL` | unset | Remotely reachable base URL used by remote Skill enrollment guidance; HTTPS is required by default |
| `POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP` | `false` | Explicitly allow cleartext HTTP for remote Skill Receiver endpoints and guidance |
| `POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK` | `false` | Opt in to a non-loopback bind while authentication is disabled |
| `POWERCONTEXT_SERVER_HANDOFF_REPORT_ENABLED` | `true` | Enable Handoff Report and its API routes |
| `POWERCONTEXT_SERVER_LOGGING_LEVEL` | `INFO` | Operational log level |
| `POWERCONTEXT_SERVER_LOGGING_FORMAT` | `console` | `console` or structured `json` output |
| `POWERCONTEXT_SERVER_LOGGING_ACCESS` | `true` | Log external HTTP and logical MCP request completion |
| `POWERCONTEXT_SERVER_LOGGING_FILE` | `false` | Write managed files instead of stdout; enabled by default for macOS/Windows personal services |
| `POWERCONTEXT_SERVER_LOGGING_DIRECTORY` | User data directory + `logs/` | Managed log directory; an explicit directory with `LOGGING_FILE=false` adds per-process JSON files alongside stdout |
| `POWERCONTEXT_SERVER_LOGGING_MAX_BYTES` | `20971520` | Positive size threshold for rotation |
| `POWERCONTEXT_SERVER_LOGGING_BACKUP_COUNT` | `10` | Positive maximum archive count per active file |
| `POWERCONTEXT_SERVER_LOGGING_COMPRESSION` | `gzip` | Archive compression: `gzip` or `none` |
| `POWERCONTEXT_SERVER_METRICS_ENABLED` | `true` | Expose Prometheus metrics at `/metrics` |
| `POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT` | `8001` | Background-role infrastructure listener port; uses `HTTP_HOST` and is disabled with metrics |
| `POWERCONTEXT_SERVER_TRACING_ENABLED` | `false` | Enable span recording and OTLP export |
| `POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET` | local persisted key | Shared secret of at least 32 bytes for signing REST pagination cursors |
| `POWERCONTEXT_SERVER_DATABASE_KIND` | `sqlite` | Storage backend: `sqlite`, `seekdb`, or `oceanbase` |
| `POWERCONTEXT_SERVER_DATABASE_URL` | user data SQLite file | SQLAlchemy async URL for SQLite or OceanBase; do not set for seekdb |
| `POWERCONTEXT_SERVER_DATABASE_PATH` | user data `seekdb` directory | Embedded seekdb path; used only when `DATABASE_KIND=seekdb` |
| `POWERCONTEXT_SERVER_DATABASE_DATABASE` | `powercontext` | seekDB database name; explicitly set `test` to retain legacy data |
| `POWERCONTEXT_SERVER_DATABASE_POOL_SIZE` | `32` | Maximum connections each OceanBase or seekDB engine keeps for reuse (positive integer) |
| `POWERCONTEXT_SERVER_DATABASE_MAX_OVERFLOW` | `0` | Additional connections each engine may open when its pool is full (nonnegative integer) |
| `POWERCONTEXT_SERVER_DATABASE_POOL_TIMEOUT` | `30` | Seconds to wait for a free OceanBase or seekDB connection when all slots are busy (positive, finite, fractional seconds allowed) |
| `POWERCONTEXT_SERVER_DATABASE_BUSY_TIMEOUT_MS` | `5000` | Milliseconds a business connection waits for SQLite's single write lock before raising; it does not govern usage accounting, which has its own bounded budget |
| `POWERCONTEXT_SERVER_RUNTIME_SCOPE_CACHE_SIZE` | `128` | Inactive scope compositions retained by the Runtime; in-flight scopes are never evicted |
| `POWERCONTEXT_SERVER_RUNTIME_SOURCE_WINDOW_LIMIT` | `100` | Maximum Source journal positions per activation; Memory reduces its window after generation timeouts |
| `POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_PER_ARTIFACT` | `32` | Effective maximum labels on one Artifact tag set; `1` to `256`. Applies to tag replacement, Dream/catalog approval and merge selection |
| `POWERCONTEXT_SERVER_RUNTIME_TAG_MAX_QUERY_LABELS` | `16` | Effective maximum labels in one tag query or filter; `1` to `64`. Applies to tag queries and Artifact or Memory tag filters |
| `POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES` | `8` | Maximum sum of explicit `assembly.sections[].limit`; positive integer. Per-family limits still apply. |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_EXTRACTION_PROFILE` | `coding` | Memory selection policy: `coding` or `conversation` |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_ENABLED` | `false` | Apply listwise reranking after coarse Memory retrieval |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_CANDIDATE_LIMIT` | `30` | Coarse candidate pool supplied to the reranker |
| `POWERCONTEXT_SERVER_RUNTIME_DECISION_ASSISTANCE_ENABLED` | `false` | Enable decision-model assistance; requires a decision or generation model |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_ENABLED` | `false` | Enable the fail-open Memory write decision gate |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_HOLD_ON` | `yes` | Decision outcome that means evidence is insufficient: `yes` or `no` |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_THRESHOLD` | unset | Optional confidence threshold from `0` to `1`; a hold-direction verdict below it is flagged instead of held |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_PRIVACY_BOUNDARY` | `no_external_call` | Decision egress boundary: `no_external_call` or `hosted_redacted` |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_SANITIZER` | `none` | Required for `hosted_redacted`; choose `known_secrets` to install the built-in projection sanitizer |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_ACTIVE_ENTRIES` | `5000` | Legacy collection setting; does not limit Atomic Memory, but parsing still validates it against the manifest limit |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_MANIFEST_ENTRIES` | `10000` | Legacy collection setting; Atomic Memory has no collection manifest |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_MANIFEST_BYTES` | `4194304` | Legacy collection setting; does not limit total Atomic Memory content |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_COMPACTION_ENABLED` | `false` | Legacy collection setting; Atomic Runtime has no compact operation |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_COMPACTION_MIN_TOMBSTONE_REVISIONS` | `10` | Legacy collection setting; Atomic Runtime has no compact operation |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_HISTORY_REVISIONS` | `100` | Maximum Memory history Revisions read by the Runtime |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ENABLED` | `false` | Enable the optional recall-sufficiency gate; disabling it keeps recall identical to a deployment without the feature |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MAX_ROUNDS` | `2` | Most expansion rounds after the first recall; `0` to `2`, where `0` assesses without expanding |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MIN_CANDIDATES` | `2` | Fewest candidates a recall needs to count as sufficient |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MIN_TOP_SCORE` | `0.35` | Lowest top-candidate score still accepted as sufficient |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MIN_TOP_GAP` | `0.02` | Smallest family-local top-minus-mean score gap required; the gate uses the maximum across scoring families |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_MIN_LEXICAL_OVERLAP` | `0.5` | Lowest lexical coverage still accepted as sufficient |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ROUND1_MIN_SEMANTIC_SIMILARITY` | `0.15` | Semantic-similarity admission floor for the first expansion round; must not exceed the round-zero `0.3` |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ROUND2_MIN_SEMANTIC_SIMILARITY` | `0.10` | Semantic-similarity admission floor for the second expansion round; must not exceed the first round's value |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ALLOW_WITH_RERANK` | `false` | Whether expansion may still run when `MEMORY_RERANK_ENABLED` is set; by default reranking ends the expansion |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_FTS_WEIGHT` | `1.0` | Relative FTS contribution in hybrid Atomic Memory and Topic Memory RRF; `0` excludes FTS-only matches from hybrid results |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_VECTOR_WEIGHT` | `1.0` | Relative vector contribution in hybrid Atomic Memory and Topic Memory RRF; `0` excludes vector-only matches from hybrid results |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_EMBEDDING_TIMEOUT_SECONDS` | `0.5` | Seconds one context preparation waits for query embeddings in total, at most `60`. The Atomic Memory searches of the Scope and each of its context references and the Topic Memory search share this budget, and only the time spent waiting for an embedding is charged to it: each search waits only for what the earlier ones left, so the preparation's wait stays within it however many Scopes are searched, while database reads and reranking between the searches do not use it up. The search whose embedding wait spends the budget logs `memory.search.embedding_fallback` or `topic_memory.search.embedding_fallback` once. A later search in the same preparation sends no new embedding request and logs no fallback event: it still uses a query vector an earlier search obtained, and otherwise continues with lexical matching only. The default covers a typical remote embedding round trip; keep it below the prepare request timeout of the hosts in use. The shortest default is Cindy's prompt hook, which gives preparation at most 1.3 seconds of its 1.8-second hook budget; OpenClaw allows 2.5 seconds per request, and Kimi Code, ZCode, and DSH allow 3 seconds per request within a 4-second total budget |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_SCHEDULE_SECONDS` | unset | Memory automatic admission interval; `SCHEDULE_SECONDS` remains a compatibility alias |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SCHEDULE_SECONDS` | unset | Topic Memory automatic admission interval; unset disables new automatic admission |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SOURCE_WINDOW_LIMIT` | `10` | Maximum Sources per Topic Memory Window, capped at 100; one Scope invocation can finish several Windows |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_MAX_CANDIDATES` | `20` | Maximum historical Topic candidates considered while processing |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_RRF_THRESHOLD` | `70` | RRF acceptance threshold normalized to `0..100` |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_MIN_CANDIDATES` | `5` | Minimum historical recall count when the threshold returns too few candidates |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_MAX_WORKERS` | `10` | Topic Worker quota; `ARTIFACT_PROCESSING_MAX_WORKERS` is its compatibility alias |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_GENERATION_CONCURRENCY` | `1` | Per-Worker concurrent Topic generation requests (`1..64`). Defaults to `1` so `TOPIC_MEMORY_MAX_WORKERS` bounds background provider concurrency; raising it allows up to `TOPIC_MEMORY_MAX_WORKERS × TOPIC_MEMORY_GENERATION_CONCURRENCY` concurrent Topic model calls |
| `POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_WORKER_TIMEOUT_SECONDS` | `600` | Total Scope invocation timeout, including child startup; old `ARTIFACT_PROCESSING_WORKER_TIMEOUT_SECONDS` is its alias |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_ROLE` | `all` | Process role: `all`, `api`, or `background` (see [Deployment layouts](#deployment-layouts)) |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SUPERVISOR_MODE` | `global` | `global` owns one Lease; `dedicated` owns one Lease per registered Family |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES` | inferred from models | JSON Family list; API-only instances can declare capabilities without model credentials |
| `POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE` | `false` | Linux only. When enabled, an eligible built-in Worker process handles up to 128 assignments for the same binding, artifact family and Supervisor group. Other platforms still start a fresh process per assignment. Worker concurrency limits are unchanged. Server tracing supports reuse and captures fresh trace context for each assignment. |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS` | `1` | Independent Memory Worker quota |
| `POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_MAX_WORKERS` | `1` | Independent Experience Worker quota |
| `POWERCONTEXT_SERVER_RUNTIME_SKILL_MAX_WORKERS` | `1` | Skill Worker quota for Dream derivation |
| `POWERCONTEXT_SERVER_RUNTIME_SKILL_WORKER_TIMEOUT_SECONDS` | `600` | Total Skill Scope invocation timeout |
| `POWERCONTEXT_SERVER_RUNTIME_DREAM_ENABLED` | `true` | Accept explicit Dream requests for declared Experience/Skill Families; no automatic artifact selection |
| `POWERCONTEXT_SERVER_RUNTIME_DREAM_MAX_PENDING_PER_SCOPE` | `32` | Combined queued and running DreamRun limit per Scope |
| `POWERCONTEXT_SERVER_RUNTIME_DREAM_BUDGET` | `{}` | JSON budget; may tighten evidence limits, at most 2 model calls and 120 seconds from first execution |
| `POWERCONTEXT_SERVER_RUNTIME_GENERATION_CONCURRENCY` | `4` | Foreground Runtime generation concurrency; background Workers use per-Family quotas |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_WORKERS` | `4` | Independent Profile Worker quota; alias `PROFILE_MAX_CONCURRENCY` |
| `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WORKER_TIMEOUT_SECONDS` | `600` | Total Memory Scope timeout |
| `POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_WORKER_TIMEOUT_SECONDS` | `600` | Total Experience Scope timeout |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_WORKER_TIMEOUT_SECONDS` | `600` | Total Profile Scope timeout |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE` | `memory` | Implementation of the processing queue. `memory`: the queue lives in the process that holds the Lease, and only that process runs Workers. `database`: the queue is a database table, and every background process pops from it and runs Workers. `redis`: the same, with the queue in Redis (see [Processing in several processes](#processing-in-several-processes)) |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL` | unset | Redis URL of the `redis` queue, such as `redis://:<password>@redis.internal:6379/0`, or `rediss://` for TLS. Required when the queue is `redis` |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_SCAN_INTERVAL_SECONDS` | `1` | Seconds between two scans of the Leader for pending Scopes |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_POP_INTERVAL_SECONDS` | `1` | Seconds between two pops of a node from the processing queue; a node pops at once when one of its Workers ends |
| `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_LIMIT` | `100` | Maximum length of each artifact's processing queue; the Leader stops putting at the limit and continues at the next scan |
| `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_QUEUE_CAPACITY` | `256` | Queued model-usage records per Runtime, excluding its in-flight batch; further records are dropped with a diagnostic |
| `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_WRITE_TIMEOUT_SECONDS` | `1` | Total write budget per usage batch; only provably unapplied attempts may retry within it |
| `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_FLUSH_TIMEOUT_SECONDS` | `0.5` | Bounded wait for already-accepted local usage at statistics reads and explicit flush boundaries; ordinary requests do not wait |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_TOKEN_QUEUE_CAPACITY` | `256` | Queued recall-token jobs per Runtime, excluding its in-flight batch of up to 128; further jobs are dropped with a diagnostic |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_TOKEN_WRITE_TIMEOUT_SECONDS` | `1` | Write budget per recall-token batch; recall-token evidence reads have a separate budget of the same duration. A budget that runs out drops at most one job, and the others get a new one; a write whose commit may have been applied is not repeated |
| `POWERCONTEXT_SERVER_RUNTIME_RECALL_TOKEN_FLUSH_TIMEOUT_SECONDS` | `0.5` | Bounded wait for already-accepted local recall-token jobs at statistics reads; ordinary requests do not wait |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL` | unset | Pydantic AI model used by configured extraction, generation, Handoff, and reranking operations |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL` | provider default | Custom generation provider base URL |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS` | `{}` | JSON object of static generation client headers; values are secrets |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS` | `{}` | JSON object of Pydantic AI generation model settings |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_TIMEOUT_SECONDS` | `30` | Timeout in seconds for one structured generation operation |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MAX_REQUESTS` | `2` | Maximum provider requests for one structured generation operation, including retries |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_STREAMING` | `disabled` | When `auto`, only generation models whose provider prefix is `anthropic`, `openai`, `openai-chat`, or `openai-responses` use a streamed request aggregated locally into one complete response. Other prefixes stay on non-streaming requests. `disabled` keeps every model on non-streaming requests |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_STREAM_IDLE_TIMEOUT_SECONDS` | `60` | Maximum idle seconds while aggregating a streamed request: while the stream opens and waits for its first model event, and between model events (text, thinking, or tool-call parts). Provider heartbeat frames do not reset this timer; a longer gap fails as a timeout |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_CONTEXT_WINDOW_TOKENS` | `125000` | Total generation-model context window used to budget Topic processing |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_REQUEST_BUDGET` | `{}` | JSON object for the deployment generation budget: `context_semantics` (`joint_window` or `separate_limits`), `input_tokens_limit`, `output_tokens_limit`, `output_reserve_tokens`, `safety_margin_ratio`, `safety_margin_tokens`, `estimator_id`, and `estimator_version`. Unset derives a 125000-token window, a 4096-token output reserve, and a 5% safety margin; the context window is declared by `GENERATION_MODEL_CONTEXT_WINDOW_TOKENS` |
| `POWERCONTEXT_SERVER_INFERENCE_GENERATION_OPERATION_BUDGETS` | `{}` | JSON object of per-operation generation allowances; keys must be registered operations (`atomic_memory.extract`, `atomic_memory.reconcile`, `experience.incubate`, `experience.generate`, `handoff.generate`, `memory.rerank`, `memory.write-gate`, `profile.generate`, `prompt_demonstrations`, `skill.generate`, `topic_memory.<stage>`). Each entry accepts `input_tokens_limit`, `output_tokens_limit`, `max_requests`, and `timeout_seconds`; values can only narrow the deployment ceiling, and widening fails at startup |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_CONTEXT_WINDOW_TOKENS` | unset | Context window (positive integer) of a separate decision endpoint. Must be declared together with `DECISION_REQUEST_BUDGET` and requires `DECISION_MODEL` |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_REQUEST_BUDGET` | unset | Capacity JSON object for a separate decision endpoint, same fields as `GENERATION_REQUEST_BUDGET`; when set, `memory.write-gate` admits against that capacity |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_CONTEXT_WINDOW_TOKENS` | unset | Context window (positive integer) of a separate rerank endpoint. Must be declared together with `RERANK_REQUEST_BUDGET` and requires `RERANK_MODEL` |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_REQUEST_BUDGET` | unset | Capacity JSON object for a separate rerank endpoint; when set, `memory.rerank`'s demonstration generation admits against that capacity |
| `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL` | unset | Base URL of a gateway on the same host; extracts Atomic Memory for a single gateway turn over its cached prefix and falls back to normal extraction. Requires `GENERATION_MODEL`. See [Memory extraction over the cached prefix](deploy-server.md#memory-extraction-over-the-cached-prefix) |
| `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_CACHED_INPUT_RATIO` | `0.1` | Price of a cached input token relative to an uncached one for the agent's target, greater than 0 and at most 1; the prefix is reused only when it is estimated to cost less than normal extraction |
| `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS` | `{}` | JSON object of static headers for the gateway, such as its `Authorization` key; values are secrets |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL` | unset | Pydantic AI embedding model; requires profile ID and dimension |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL` | provider default | Custom OpenAI-compatible embeddings base URL |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_HEADERS` | `{}` | JSON object of static embedding client headers; values are secrets |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL_SETTINGS` | `{}` | JSON object of Pydantic AI embedding model settings |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID` | unset | Stable identity for the model, dimension, and normalization used by the vector index |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION` | unset | Positive output dimension stored and validated. Also sent as the `dimensions` request field by default |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_SEND_DIMENSIONS` | `true` | Whether embedding requests include `dimensions`. When false, returned vectors are still checked against the configured dimension. Set false for fixed-dimension models such as SiliconFlow `BAAI/bge-m3` |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_NORMALIZATION` | `unit` | Vector normalization: `unit` or `none` |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_TIMEOUT_SECONDS` | `30` | Timeout in seconds for one embedding request |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BATCH_SIZE` | `10` | Maximum texts sent in one embedding request |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_INPUT_TOKENS_PER_TEXT_LIMIT` | unset | Estimated token ceiling for one text; exceeding it rejects before any request is sent. Context preparation and default searches then answer an overlong query from text |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_INPUT_TOKENS_PER_BATCH_LIMIT` | unset | Estimated token ceiling for one embedding request batch; adapters slice contiguous inputs to fit and reject any single text that exceeds it before sending |
| `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_ESTIMATOR` | `character:weighted` | Estimator identity used for embedding budgets; unknown identities fail at startup |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_MODEL` | generation model | Optional dedicated Pydantic AI model for LLM reranking |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_BASE_URL` | inherited/provider default | Custom LLM reranker provider base URL |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_HEADERS` | `{}` | JSON object of static LLM reranker client headers; values are secrets |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_MODEL_SETTINGS` | `{}` | JSON object of Pydantic AI reranker model settings |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_TIMEOUT_SECONDS` | generation timeout | LLM reranker timeout |
| `POWERCONTEXT_SERVER_INFERENCE_RERANK_MAX_REQUESTS` | generation request limit | Maximum model requests in one rerank operation |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_MODEL` | generation model | Optional dedicated Pydantic AI model for decision assistance and the Memory write gate |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_BASE_URL` | inherited/provider default | Custom decision-model provider base URL; requires `DECISION_MODEL` |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_HEADERS` | `{}` | JSON object of static decision client headers; values are secrets and inherit generation headers when no dedicated model is set |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_MODEL_SETTINGS` | `{}` | JSON object of decision model settings; merged with generation settings when no dedicated model is set |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_TIMEOUT_SECONDS` | generation timeout | Timeout in seconds for a decision operation |
| `POWERCONTEXT_SERVER_INFERENCE_DECISION_MAX_REQUESTS` | generation request limit | Maximum model requests for one decision operation, including model-output validation retries; excludes provider SDK HTTP retries |
| `POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_SCHEDULE_SECONDS` | unset | Experience automatic admission interval; unset preserves accepted work and stops new automatic admission |
| `POWERCONTEXT_SERVER_EXTERNAL_SKILLS` | automatic local project targets | JSON override containing the host identity and explicit Agent Skill targets |

The recall channel weights are a ratio and apply to Atomic Memory and Topic Memory only after hybrid candidates pass
their channel admission floors. Single-channel searches remain unweighted; `auto` applies the weights only when it
selects hybrid search. Atomic Memory excludes zero-weight channels from `matched_by` and recall-gate relevance.
Topic Memory retains their evidence for Topics selected by a positive-weight channel.
Scaling both values equally has no effect. Setting one value to `0` excludes that channel from hybrid fusion, but a
higher weight cannot restore a candidate rejected before fusion. A zero weight does not disable that channel's
retrieval or admission work: vector embeddings may still be generated, and retrieval/admission counts still include
the zero-weight channel. A Topic or Atomic Memory Artifact search request that supplies its own `fusion` parameters replaces the
deployment recall weights entirely. The deployment weights apply only when the request does not specify `fusion`
parameters. After normalization, each non-zero channel weight must be at least the smallest normal IEEE 754 binary64
value (`2.2250738585072014e-308`); smaller values are rejected at startup. Only an explicit `0` disables a channel's
fusion contribution. Evaluate weight changes together with recall-gate rounds, semantic admission floors, and
historical Topic candidate selection instead of treating the knobs independently. In particular, weighting FTS more
heavily can move a Topic's normalized score across
`POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_RRF_THRESHOLD` (default `70`) and change which historical Topics
are sent to the planner.

The recall-sufficiency gate is disabled by default. When enabled, the Runtime assesses the first recall's candidate
count, family coverage, top-candidate score, and lexical coverage during `prepare_context`; when it judges the result
insufficient, it may expand up to two more rounds and relaxes the semantic-similarity admission floor each round. The
assessment calls no model, and expansion reuses the same request's Scope, families, limits, and context budget along
with the query vectors already produced. The round-one and round-two similarity floors must stay in decreasing order, or
startup fails. Enabling the gate can add search rounds and latency, so evaluate retrieval results and latency on your own
data.

When the gate produces a `RecallEffort`, the relational Runtime adds one observation to `pc_recall_effort_daily`, keyed by
`(scope_id, usage_date, policy_id, assessment)`. Dates use UTC. The additive counters describe committed search rounds,
expansion actions, candidate-pool sizes, search-reported additional inference calls, and final byte-budget truncations and
drops. The two drop subclasses sum to `dropped_items`; invalid counts are rejected before persistence. The table contains
only its key dimensions and counters, without entry identities, queries, prompts, citations, or content bodies. It is an
internal aggregate and is not included in the statistics overview or HTTP/MCP responses.

Recall-effort recording makes one write attempt within `POWERCONTEXT_SERVER_RUNTIME_MODEL_USAGE_WRITE_TIMEOUT_SECONDS`.
A failed write logs a safe diagnostic and preserves the prepared context. Request cancellation waits for the owned
transaction's native cleanup before propagating, preserving a shared in-memory SQLite database. A caller-supplied
`recall_effort_sink` replaces the relational recorder; a disabled gate invokes neither. Existing SQLite and OceanBase
databases gain the missing relation through the normal additive table-creation path.

Model usage accounting is best-effort and never gates a model call. Each Runtime owns one bounded recorder that accepts a
record without I/O. Its consumer takes up to 32 already-queued records into one independent transaction, without delaying
an idle queue to fill a batch. Matching Scope/date/purpose/operation records are coalesced while preserving known token
subtotals and incomplete-usage flags. A statistics outage, a full queue, or an expired batch budget produces a safe diagnostic
instead of failing the business operation. Failed or indeterminate batches are counted by their original record count;
transactions whose commit outcome is unknown are not retried.
OceanBase gives the initial transaction the full write budget because a deadline can lose the commit acknowledgement.
SQLite starts with a shorter attempt and may retry a proven rollback within the remaining budget.

Ordinary Scope operations, including HTTP queries and Source captures, return without waiting for usage persistence.
Statistics reads drain the already-accepted local prefix within the flush budget before opening their read snapshot;
explicit worker flushes and shutdown retain bounded draining. A timed-out flush can return incomplete statistics, and a
read on one Server does not flush another Server's queue. Shutdown stops producers first and allows one write budget plus
one flush budget to drain, then drops queued records and waits up to one more write budget for native cleanup. Queue
gauges exclude the in-flight batch; drop and write-failure counters describe original records, not coalesced groups.

Business writes still share database resources with the consumer. SQLite admits one writer at a time; a competing writer
holding its lock past the business busy timeout can make that business write report `database is locked`. Configure
`POWERCONTEXT_SERVER_DATABASE_BUSY_TIMEOUT_MS` for the deployment's contention budget independently of usage flushing.

Topic Workers enforce a durable allowance per unadvanced Scope Cursor: 3 attempts, 512 reserved provider requests,
and 64,000,000 estimated token-capacity units across all retries. A Window admits at most 4,194,304 canonical evidence
characters including metadata; nested input is also bounded. Exhaustion preserves Sources, Cursor, Pending, and the
same-Scope tail, and stops further provider calls. Flush and restart do not reset it; inspect
`pc_topic_memory_work_budgets` and structured errors for operator remediation. A head conflict, where a concurrent
replace or Dream moves a Topic head after the Worker read it, does not spend an attempt: the Worker records
`head_conflict` as that attempt's last error, rereads the head and recomputes. Its reserved requests and token capacity
stay charged, so a head that keeps moving stops at `window_provider_budget_exceeded` instead of retrying indefinitely.

Topic generation accepts `max_tokens`, `temperature`, `top_p`, `top_k`, `seed`, `presence_penalty`, `frequency_penalty`,
`timeout`, `openai_reasoning_effort`, `openai_text_verbosity`, `service_tier`, `openai_service_tier`,
`anthropic_service_tier`, and `anthropic_effort` as bounded scalar settings. Topic Embedding accepts only `dimensions`
and `truncate`. For generation with `openai-chat:<model>`, the sole `extra_body` exception is
`{"chat_template_kwargs":{"enable_thinking":false}}`, with a strict boolean and no extra keys at either level.
Background/hidden-history/native-tool settings and all other `extra_body` forms disable Topic processing while ordinary
inference continues; explicitly configured automatic Topic scheduling fails startup instead. Supported
provider prefixes are `openai`, `openai-chat`, `openai-responses`, `anthropic`, `azure`, `azure-responses`, `deepseek`,
and `openrouter`, plus the local `test` model; Embedding must also be supported by its SDK adapter. Topic SDK transport
retries and automatic continuations are disabled. Non-Topic inference keeps its existing settings behavior.

When the cursor signing secret is unset, a file-backed SQLite Server creates a private key beside its database;
other persistent backends create one in the PowerContext user data directory. In-memory SQLite uses a process-local
key. Configure the same `POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET` on every replica so a cursor remains valid after
restart or when the next request reaches another replica. Never expose or rotate this value while issued cursors
must remain valid.

Set `HttpConfig.uds`, `POWERCONTEXT_SERVER_HTTP_UDS`, or `server run --uds /absolute/path/core.sock` to select UDS.
The JSON form `POWERCONTEXT_SERVER_HTTP='{"uds":"/absolute/private/core.sock"}'` also selects UDS.
Flat `HTTP_UDS` values override JSON within one source; for `server run` and Agent setup, process HTTP settings
override environment-file settings. The wizard/template reject UDS in the edited file or effective process configuration,
and Agent setup never infers a TCP URL from a UDS listener.
The CLI option takes precedence; explicit `--host` or `--port` options conflict with an effective UDS setting. UDS is
supported for roles `all` and `api` (the latter still requires OceanBase), and rejected for `background`. Personal
services and local ops/Desktop management require TCP. See [Listen on a Unix domain socket](deploy-server.md#listen-on-a-unix-domain-socket)
for directory ownership, permissions, safe restart behavior, and authenticated clients. UDS does not enable the proposed
Rust Gateway or change API authorization.

Access Control is disabled by default. In `enforced` mode, API and MCP requests must establish a Principal through the
selected Authentication Provider; the liveness and readiness endpoints remain public. The built-in `static-bearer`
Provider accepts `Authorization: Bearer <token>`, including over UDS. Plain HTTP over TCP is trusted only on a
loopback address (`localhost`, `::1`, or any address in `127.0.0.0/8`). The Server refuses to start when it binds to a
non-loopback address while authentication is disabled; either enable authentication, keep the bind on loopback, or,
when TLS is terminated upstream or the network is otherwise controlled, set
`POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK=true` to opt in explicitly. Use TLS before exposing an
authenticated Server over a network.

`POWERCONTEXT_SERVER_ACCESS_MODE` is the only supported switch. `disabled` bypasses authorization decisions inside the
trusted local boundary. `enforced` enables one policy enforcement point plus Binding and audit behavior. Authorization
defaults to the built-in implementation and can be replaced through `create_server_app(access_control=...)`;
Authentication is supplied through `create_server_app(authentication_provider=...)`. Without an injected Authentication
Provider, the Server accepts only the legacy `AUTH_TOKEN` fallback and bootstraps its fixed `server-token` Principal as a
built-in administrator. Startup fails when neither is available. The old `AUTH_ENABLED=true` plus `AUTH_TOKEN`
configuration maps automatically to `ACCESS_MODE=enforced`.

Authentication establishes a Principal; Access Control decides what that Principal may do. Principal IDs are
deployment-wide unique, non-reused identifiers; `description` is display metadata and is not part of identity. The
built-in static token always represents one service Principal, so it cannot distinguish user A from user B. The
compatibility token materializes explicit Server and per-scope roles for that Principal. Inject the deployment
Authentication Provider and corresponding AccessControlService when different users or groups need different access.

Source-driven background Memory, Topic Memory, Experience, and Profile processing use the service Principal selected by
`ACCESS_BACKGROUND_PRINCIPAL_ID`, falling back to the fixed static Principal. That Principal must have
`scope.contribute` for each processed scope and write permission on existing Artifacts it changes. New entries,
Artifacts, and Candidates retain its ownership or owner attestation in the same transaction as processing completion.
An enforced deployment with background capabilities fails startup if its identity or authorization provider cannot
be reconstructed in a child process, even when automatic schedules are disabled: accepted work still needs recovery.
The built-in provider supports this reconstruction. Injected providers and model objects remain usable by synchronous
SDK/Server operations with background capabilities disabled (`ARTIFACT_PROCESSING_FAMILIES=[]`).

Dream reconstructs the original requester's current permissions inside Experience/Skill Workers, and Candidate ownership
remains with that requester. Background service Principal permissions do not replace that identity. An OceanBase split
deployment can declare `ARTIFACT_PROCESSING_FAMILIES=["experience","skill"]` on a model-free API process and declare the same
capabilities with model configuration on the background process; automatic schedules may reference only declared Families.
SQLite uses `all`. Dream pins its model identity on first execution, and disabling automatic schedules does not prevent
accepted explicit Dream requests from completing.

SDK workers without a Server identity do not require Server authorization dependencies. Built-in background workers
use the built-in Source definitions. A custom Source registry requires custom processing bindings for every enabled
family, or disabling built-in background families with `ARTIFACT_PROCESSING_FAMILIES=[]`; otherwise startup fails
before accepting work. Turning off schedules alone is insufficient because explicit requests still start workers.
Custom Source registries remain available to synchronous SDK contexts and API-only composition.

The authenticated `/metrics` endpoint exposes `powercontext_server_artifact_processing_*` observations with a bounded `family`
label and, where applicable, `state`, `outcome`, `category`, or `reason`: Worker capacity, ready/retry queues,
unacknowledged Scopes, discovery and invocation duration, completions,
failures, and timeouts. Unacknowledged counts reflect the latest discovery; counters reset with the Supervisor instance.
See [Logs, metrics, and tracing](observability.md) for freshness, state, attempt/acknowledgement, and alert semantics.

The `extraction` object in `GET /v1/capabilities` separates configuration, background execution, and local observations.
Reading this snapshot does not query the database or call a model, and does not produce an overall health verdict.
`powercontext capabilities` prints the same facts. Missing diagnostics print `unavailable`, a null supervisor role
prints `absent`, and unknown values print `unknown`. Success and failure times are historical observations, not a
current health verdict. `--json` returns the Server payload unchanged.

- `configuration` is `configured` when a local extraction model or custom pipeline is assembled, or a local Memory
  worker is registered. It is `unconfigured` when none is available. Registration does not verify credentials or
  connectivity. External execution reports `unknown`.
- `background.location` is `local`, `external`, or `none`. The local Supervisor's `role` (`leader` or `standby`) is
  separate from its `state` (`running`, `degraded`, or `stopped`); standby is normal. A worker crash can coexist with a
  running Supervisor that arranges retries. `automatic_processing_enabled=false` still permits explicit work.
  External execution has unknown state and schedule; no running local Supervisor means a null role.
- `observation.since` marks the start of this Runtime's local observation window, including its child Memory workers.
  `status=unverified` means no execution outcome or control failure has been observed; `observed` means evidence exists.
  `last_success_at` records a successful nonempty flush or acknowledged worker invocation. `last_failure` records a safe
  `code`, `stage`, and `occurred_at`, such as `model_timeout` at `inference` or `worker_crash` at `worker`.
  Generic failures retain the observing boundary (`flush` or `worker`) without assuming a model failure.
  Worker authorization failures and Worker results without a durable acknowledgement also report `worker`;
  `code` names the category, such as `access_denied` or `missing_durable_acknowledgement`.

Success and failure records are independent: Scope B succeeding does not clear Scope A's failure or prove its recovery.
A historical failure also does not mean an incident is still unresolved. Observations reset on Runtime restart and do
not prove model connectivity or remote worker health. Use structured logs for Scope-specific failures and retries, and
the existing metrics for queue and progress observations; local ready counts are not a global Source backlog.

Remote and multi-user deployments must use `enforced`. In that mode, HTTP, MCP, and metrics share one Server PEP.
`/v1/access/me` reports the `server`/`scope`/`artifact` Resource Kinds,
Provider batch/list/relationship capabilities and Artifact Family profiles. Managed Skill export and installation do
not introduce separate Access actions: the recipient first needs `artifact.read` on the logical Skill identity, then
chooses whether and how to install an exact Revision.

The built-in Access schema uses the configured SQLite, seekdb, or OceanBase backend, but remains Server-owned rather
than becoming a Runtime domain. A custom deployment can inject an `AccessControlService` into `create_server_app`.
`CasbinAuthorizationProvider` is the included writable external adapter: it evaluates the fixed action vocabulary in
embedded Casbin while using the canonical Binding Store as its persistent adapter, so it supports point/batch checks,
safe resource filters, create/revoke, expiry, and CAS without a second policy shadow. Pass that provider as both the
decision provider and `relationships`, and retain the relational repository as the audit store.

`AuthZenAuthorizationProvider` is an included decision-only adapter for the OpenID AuthZEN Authorization API 1.0
`evaluation` and `evaluations` endpoints. Configure its capabilities with `multi_requirement_check=true`,
`relationship_management=false`, and `safe_resource_filtering=false`; self-service Binding mutation and authorized
resource listing then return 503 instead of claiming an unsafe capability. The adapter accepts HTTPS endpoints or
loopback HTTP, rejects credentials embedded in URLs, and does not expose PDP response bodies or errors. An
authentication middleware must still bind an opaque `PrincipalRef`; `scope_id` is only a resource partition and never
establishes identity.

The Python Client and CLI apply the matching rule for general outbound requests: a configured unencrypted `http://`
Server URL is accepted only for loopback hosts. The explicit remote Skill Receiver PoC exception is documented below.
Code whose `http://` base URL is only a routing label for a transport that is secure in practice, such as an in-process
ASGI app, Unix-domain socket, or TLS-terminating proxy, must supply its own `http_client` and pass
`trust_transport_security=True` explicitly. See
[Deploy the Server](deploy-server.md) for a safe Docker and remote-access setup.

By default, the Server treats its startup directory as the workspace and exposes two writable local project targets:
`<workspace>/.agents/skills` for Codex and `<workspace>/.claude/skills` for Claude Code. Missing directories are harmless
and are created only by an explicit publication operation. Set `POWERCONTEXT_SERVER_WORKSPACE` once for systemd,
containers, or other launchers whose working directory is not the project.

Configure `POWERCONTEXT_SERVER_PUBLIC_URL` when remote Skill Receivers should connect through a stable externally
reachable origin. Enrollment commands may otherwise use the remote CLI's configured Server URL.

For a first-phase PoC on a protected internal test network, direct HTTP requires explicit consent on both sides. Set
`POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP=true`, advertise an `http://` `POWERCONTEXT_SERVER_PUBLIC_URL`, and bind the
listener to an address reachable by the target. The enrollment command must include
`remote-enroll --allow-insecure-http`. Without the
Server setting, the remote endpoints reject non-loopback HTTP. Without the Receiver option, the CLI rejects the URL
before transmitting the one-time enrollment code. The permission is stored in the owner-only Receiver configuration so
`remote-watch` and its systemd user service keep the same policy without embedding credentials or extra flags in the
unit. This switch adds no TLS, network isolation, or protection against interception: do not use it on the public
Internet or an untrusted network, and prefer HTTPS for persistent deployments.

```bash
export POWERCONTEXT_SERVER_HTTP_HOST=0.0.0.0
export POWERCONTEXT_SERVER_PUBLIC_URL=http://powercontext.internal.example:8765
export POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP=true
export POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK=true
powercontext server run

# On the target project:
powercontext --server-url http://powercontext.internal.example:8765 \
  skill remote-enroll --workspace "$PWD" --install-service --allow-insecure-http
```

The non-loopback opt-in in this example is independent of the Receiver transport exception: it acknowledges that all
Server routes on this listener are reachable without the Server-wide bearer token. Prefer enabling authentication or
terminating TLS in front of a loopback-bound Server whenever the deployment permits it.

Handoff Report API routes are independently enabled by default. See
[Use Handoff Report](../workflows/use-handoff-report.md) for selection, inspection, and export.

The Artifact Processing Supervisor is enabled by the default `all` role. OceanBase deployments may run `api` and
`background` separately. When metrics are enabled, `powercontext server run --role background` exposes `/metrics` and
public `/health/live` using `POWERCONTEXT_SERVER_HTTP_HOST` and `POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT`
(default `8001`); it does not serve business APIs, MCP, Dashboard, OpenAPI, or `/health/ready`.
`/metrics` uses the same authentication and `server.observe` authorization as the API host.
Use distinct ports for API and background processes on the same host. `POWERCONTEXT_SERVER_METRICS_ENABLED=false`
opens no background listener. Multiple background candidates use the database Lease to elect one active Leader.
SQLite and embedded seekdb support only the single-process `all` role. Automatic Topic Memory waves remain disabled until a positive interval is set;
explicit flush work remains recoverable regardless of that interval. Topic workers need file-backed SQLite: configuring
a generation model with an in-memory SQLite database is rejected before processing is advertised. Use a persistent
`POWERCONTEXT_SERVER_DATABASE_URL`, such as `sqlite+aiosqlite:////srv/powercontext/runtime.db`.

A Scope whose processing fails is retried after a backoff that starts at 30 seconds, doubles with each consecutive
failure, and stops growing at 30 minutes. A Scope that a domain check reports as blocked is checked again every
5 minutes; new requests do not shorten the wait, and only a manual disposition such as the Topic Memory administrator
retry, or the acceptance of a Dream request for the Scope, lifts the block earlier. A failure recorded before the
block keeps its count and backoff when the block is lifted. The failure count and time are
stored with the Scope's processing intent, so a restart or a change of Leader continues the backoff instead of
retrying at once. The Leader scans for pending Scopes at the scan interval (every second by default), also when
nothing is pending; an idle scan only reads.

Memory, Topic Memory, Experience, and Profile all use the Supervisor. OceanBase permits their schedules in split roles.
SQLite and embedded seekdb retain one `all` host. Every Family has its own quota and timeout in both modes; spare quota
is not shared. Disabling automatic admission preserves already accepted requests. The API and background instances must
agree on mode, registered Families and trigger capabilities. Model resources are only required by workers. Changing modes
requires [coordinated offline migration](artifact-processing-migration.md); mixed modes cannot start.
Conflicting explicit old/new configuration aliases fail startup; equal values are accepted.

Normal Runtime startup initializes and recovers the configured search indexes. Topic Workers reuse that database
without rebuilding the unrelated Memory/Experience search projections for each Window; Topic index validation and
publication guards still apply. If an empty database is reconfigured to another Topic retrieval shape or embedding
profile, reopen existing Runtimes with the same configuration: stale Runtimes reject Topic search, exact get, and
current-head browsing with a retrieval-shape error instead of reading another vector space.

Normal Runtime startup initializes and recovers the configured search indexes. Topic Workers reuse that database
without rebuilding the unrelated Memory/Experience search projections for each Window; Topic index validation and
publication guards still apply. If an empty database is reconfigured to another Topic retrieval shape or embedding
profile, reopen existing Runtimes with the same configuration: stale Runtimes reject Topic search, exact get, and
current-head browsing with a retrieval-shape error instead of reading another vector space.

This example selects a SQLite file and enables scheduled extraction on the first start.

```bash
export POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:////srv/powercontext/runtime.db
export POWERCONTEXT_SERVER_RUNTIME_SCHEDULE_SECONDS=30
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
powercontext server run
```

Provider credentials, such as `OPENAI_API_KEY`, are read by the configured inference provider. Do not place secrets in
command-line arguments, documentation, or Memory. Replace `provider:model-name` with a model identifier supported by
Pydantic AI. Scheduled extraction requires both a generation model and
`POWERCONTEXT_SERVER_RUNTIME_SCHEDULE_SECONDS`. An explicit Memory write does not require either.

The default `coding` extraction profile keeps cross-task work context such as preferences, decisions, constraints,
expensive facts, and unfinished progress. Select `conversation` when the product must preserve independently
answerable personal facts, relationships, events, exact dates, lists, and historical states from dialogue evidence:

```bash
export POWERCONTEXT_SERVER_RUNTIME_MEMORY_EXTRACTION_PROFILE=conversation
```

The profile affects future Source processing only. It does not reinterpret existing Memory revisions.

Enable answer-oriented Memory reranking when broad Hybrid recall is more important than the latency and token cost of
one additional structured generation request:

```bash
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
export POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_ENABLED=true
export POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_CANDIDATE_LIMIT=30
```

Reranking is disabled by default. When enabled, the Runtime retrieves and fuses the configured candidate pool, then uses the generation model at temperature zero to select up to the search request's final `limit`. Claude CLI uses its own sampling settings. Reranking leaves stored Memory and indexes intact. Provider and structured output failures surface as inference errors. Disable reranking when search must work independently of model availability. See [RFC 0080](/en/rfcs/0080_memory_search_reranking/) for the algorithm, concurrency, and API boundaries.

The built-in reranker is an LLM listwise reranker, not a dedicated cross-encoder protocol. By default it reuses the
generation model and its provider settings. Set `POWERCONTEXT_SERVER_INFERENCE_RERANK_MODEL` to give that LLM operation
an independent model, base URL, headers, settings, timeout, and request limit.

Python deployments can inject the optional `JevMemoryReranker` with a
`JevRerankConfig` and a caller-owned HTTPX client into
`open_builtin_runtime(memory_reranker=...)`. It requires a dedicated API key,
System One endpoint, and pinned model such as `jev-1.13.0`. Its total deadline
and concurrency/request-size bounds are explicit. Provider failures propagate as
inference errors under RFC 0080, including timeouts, unavailable providers, invalid
scores, missing usage receipts, and model-version drift. Injected rerankers also
disable recall expansion unless the existing `RECALL_GATE_ALLOW_WITH_RERANK`
setting enables it. The Server environment switch above selects the existing LLM
reranker. See `evaluation/memory/locomo/README.md` in the repository for Jev
configuration, the three-arm comparison, and execution coverage.

The same configured generation model gates explicit Experience generation, managed Skill generation, and semantic
Skill fork/evolution. Exact external Skill import and complete package upload do not use a model: PowerContext validates
and stores the canonical package bytes, then creates a pending Candidate with the same package digest. Without a
generation model, semantic generation returns a capability error before persisting a Candidate; Review, package
inspection and download, exact import, usage recording, and external Skill scan/list/resolve continue to work.

Experience incubation has its own Supervisor binding and persisted Source cursor. Each invocation inspects a
finite window controlled by `SOURCE_WINDOW_LIMIT`, at most 100 Sources, and exposes only Content Sources whose
metadata contains `"kind": "task-outcome"` to the model. When the waiting Task Outcomes do not fit into one model
request, the invocation handles the first ones that fit and leaves the rest to the next one. Memory and Experience use independent scheduling intervals, Worker quotas and cursors. Unsetting an interval stops new admission and preserves accepted work.

### Deployment layouts

All processes of a deployment use one database, and each process has a role: `all` (the default) serves the API and
runs background processing, `api` only serves the API, and `background` only runs background processing. SQLite and
embedded seekdb support one `all` process. The `oceanbase` database kind, which also connects to a standalone seekdb
server, supports any number of processes in each role. The processing queue decides which processes run Workers:

| Layout | Database kind | Queue | Processes that run Workers |
| --- | --- | --- | --- |
| Single process | Any | `memory` (default) | The `all` process |
| Leader and standbys | `oceanbase` | `memory` (default) | The `all` or `background` process that holds the Lease; the others stand by and take over when it stops |
| Shared database queue | `oceanbase` | `database` | Every `all` and `background` process |
| Shared Redis queue | `oceanbase`, plus a Redis server | `redis` | Every `all` and `background` process |

The table assumes the default `global` Supervisor mode. In `dedicated` mode each Family has its own Lease, so with the
`memory` queue the Workers of each Family run in the process that holds that Family's Lease.

Processes can share an environment file or use separate files. Keep the following settings consistent.

- **Database.** `DATABASE_KIND=oceanbase` and the same `DATABASE_URL`. Before the first start, prepare the database and
  run `server db-migrate` with this file; see [Use OceanBase](../get-started/install-and-run.md#use-oceanbase).
- Each process must use the **Supervisor mode and processing Families** recorded in the database or startup fails.
  After initialization, replicas infer processing capabilities from the shared model saved in the primary database.
  If you explicitly set `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES`, use the same list on all replicas.
  Changing the mode or Families requires [Processing configuration maintenance](database-migrations.md#processing-configuration-maintenance).
- **Cursor signing secret.** Set `CURSOR_SIGNING_SECRET`. Without it, each host creates its own key, and a pagination
  cursor issued by a process on one host is rejected by the processes on other hosts.
- **Queue.** `ARTIFACT_PROCESSING_QUEUE` and its Redis URL are read only by `all` and `background` processes, which
  must all use the same value.

You can specify the following settings per process.

- Use `POWERCONTEXT_SERVER_CONFIG_ID` to select the [instance configuration](#first-startup-and-multiple-replicas).
  Separate IDs let you set different Worker concurrency limits and other instance parameters.
- **Role.** `server run --role all|api|background`, or `ARTIFACT_PROCESSING_ROLE`.
- **Ports, when processes share a host.** Each `all` or `api` process listens on its own `--port` (`HTTP_PORT`, default
  `8000`). While metrics are enabled, each `background` process serves `/metrics` and `/health/live` on its own
  `METRICS_BACKGROUND_PORT` (default `8001`).

**Single process.** `powercontext server run` starts one `all` process with the `memory` queue, on SQLite in the user
data directory. Background processing runs once a generation model is configured. An `oceanbase` database works with a
single process too.

**Leader and standbys.** The shared environment file:

```dotenv
POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase
POWERCONTEXT_SERVER_DATABASE_URL='mysql+aoceanbase://user%40tenant:encoded-password@host:2881/powercontext?charset=utf8mb4'
POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET='<random secret of at least 32 bytes>'
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
# Plus the provider's credentials, such as OPENAI_API_KEY
```

One API process and two background processes on one host:

```bash
powercontext server run --env-file deployment.env --role api --port 8000
POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT=8001 powercontext server run --env-file deployment.env --role background
POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT=8002 powercontext server run --env-file deployment.env --role background
```

The process environment takes precedence over the file, so each background process gets its own port. More `api`
processes behind a load balancer add request capacity. More `background` processes add standbys but no Workers.

**Shared database queue.** Add one line to the environment file and start the same processes:

```dotenv
POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE=database
```

Every background process now runs Workers up to its own `*_MAX_WORKERS`, so each one added raises the deployment's
Worker capacity.

**Shared Redis queue.** Instead of `database`:

```dotenv
POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE=redis
POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL='redis://:<password>@redis.internal:6379/0'
```

Install the `redis` extra wherever `all` and `background` processes run; the Docker image includes it.

To move between the last three layouts, stop every `all` and `background` process and start them with the new queue;
no database maintenance is needed. [Processing in several processes](#processing-in-several-processes) describes how
the shared queues behave and how to tune them. On Kubernetes, the Helm chart runs `api` and `background` Pods on
OceanBase and selects the queue with `background.queue`; see [Deploy on Kubernetes](kubernetes.md).

### Processing in several processes

`POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE=database` or `redis` lets every `all` or `background` process
of a deployment run Workers. There is still one Leader: it scans for pending Scopes and puts them into the queue, the
database table `pc_artifact_processing_queue` or one Redis sorted set per binding. Every background process pops from
the queue at the pop interval, claims the Scope on its processing intent, and starts a Worker. One Scope is processed by
one process at a time.

- **All background processes use the same value.** To switch the queue implementation, stop every `all` and
  `background` process and start them with the new setting. Queue contents need no migration: the Leader puts the
  pending Scopes again from their processing intents.
- **Kubernetes.** The Helm chart sets the queue of its background Pods from `background.queue`; see
  [Deploy on Kubernetes](kubernetes.md).
- **Worker quotas are per process.** `*_MAX_WORKERS` limits each process, and the deployment runs the sum. Lower the
  quota by the number of background processes when the model provider limits your request rate.
- **Takeover after a crash.** The claim of a crashed process expires after the Worker timeout plus 60 seconds, and
  another process then takes the Scope. A process that stops normally releases its claims at once.
- **Single-process deployments.** SQLite and embedded seekdb accept `database` too, but with one process it brings
  nothing: after a crash and restart, an interrupted Scope resumes only when its claim expires, while `memory` resumes
  it at once.
- **Database or Redis.** The database table needs no other service. A pop reads the oldest rows and then deletes them,
  so processes that pop at the same moment compete for the same rows, and one of them can come away empty and pop
  again at its next interval. Redis takes the queue traffic off the database, and a pop is one atomic command, so
  processes never compete for a message. In Redis, a Scope whose processing state changes while it waits can be queued
  twice; the older message is discarded when a process claims it.

The Redis queue:

- **Installation.** Install the `redis` extra, for example `uv tool install "powercontext[cli,server,redis]"`. The
  Docker image includes it. Without the extra, a process that runs background processing on `redis` fails to start
  and names the extra.
- **Keys.** Each binding has one sorted set, `powercontext:processing-queue:<binding>`. Deployments that share a Redis
  server need different database numbers in the URL.
- **No persistence needed.** Messages lost to a Redis restart, a flush, or an eviction are put again by the Leader from
  the processing intents, so Redis can run without AOF or RDB.
- **Outages.** While Redis cannot be reached, running Workers continue, and new work waits until Redis is back.
  Opening a connection and waiting for each reply time out separately, after 2 seconds each by default
  (`socket_connect_timeout` and `socket_timeout`). These limits apply to each step, not to a whole call: on a new
  connection, a call also waits for the connection setup before its command, so it can take longer than 2 seconds to
  fail. A failed call is tried again at the next interval. Both options can be set in the URL's query string, for
  example `?socket_timeout=1`.

Tuning:

| Symptom | Adjustment |
| --- | --- |
| New work starts slowly while Workers are free | Lower `ARTIFACT_PROCESSING_SCAN_INTERVAL_SECONDS` or `ARTIFACT_PROCESSING_POP_INTERVAL_SECONDS`. While Workers are free, shorter intervals shorten the wait for the scan and the pop that pick accepted work up. A backlog, or several processes popping the same queue entries, can add further waiting. When every Worker is busy, queued work waits for a Worker to end, and lower intervals do not start it sooner |
| The Leader's scan query takes a visible share of the database | Raise `ARTIFACT_PROCESSING_SCAN_INTERVAL_SECONDS`; the pop interval need not follow |
| Many background processes access the queue table too often | Raise `ARTIFACT_PROCESSING_POP_INTERVAL_SECONDS`, or move the queue to Redis |
| The model provider limits the request rate | Lower the `*_MAX_WORKERS` concerned by the number of background processes |
| Work of a crashed process is taken over late | Lower the `*_WORKER_TIMEOUT_SECONDS` concerned; takeover waits for about that timeout plus 60 seconds |

The metrics to watch are in [Logs, metrics, and tracing](observability.md): `discovery_seconds`,
`unacknowledged_requests`, `ready`, and `used_workers` of each process.

### Automatic approval by Scope

Each setting lists the exact Scope IDs eligible for one family. Both lists default to empty. Before enabling automatic approval, update clients that read candidates or generation results to support the approval identity and the `approved` generation status. Replace the example ID with an existing Scope ID. Each update replaces the entire list, so include all IDs that should retain automatic approval. Restart all affected API and background processes after saving.

```bash
powercontext config set experience_auto_approve_scopes '["SCOPE_ID"]'
powercontext config set skill_auto_approve_scopes '["SCOPE_ID"]'
```

The Experience setting covers new Experience from explicit generation and scheduled incubation. The Skill setting covers new Skills generated from approved Experience. The service applies the existing approval checks, publishes in the candidate creation transaction, and records `auto_approved_by`. Enabling a setting accepts publication without human review or independent validation of effectiveness. Skill export, installation and execution remain explicit operations.

With enforced access, approval uses the existing background principal (or the static identity in a local static administrator deployment). It needs Scope review and evidence read access. Candidates stay pending when the principal lacks permission or ownership cannot be confirmed in the same transaction. Existing pending candidates, replacements, manual proposals, Dream proposals, imports and Skills generated directly from Sources stay on their explicit review paths.

### Agent Skill targets

The zero-configuration flow uses the Codex and Claude Code project folders under the workspace. Provide a JSON override
only for custom paths, user-level targets, environment compatibility facts, or to explicitly disable local discovery.
For a basic JSON shape and verification flow, see
[Configure Agent Skill targets](../workflows/configure-agent-skill-targets.md). A compatibility-aware override looks like:

```bash
export POWERCONTEXT_SERVER_EXTERNAL_SKILLS='{
  "host_id": "workstation-1",
  "targets": [
    {
      "target_id": "codex-project",
      "agent_kind": "codex",
      "installation_scope": "project",
      "path": "/srv/project/.agents/skills",
      "allow_managed_publish": true,
      "environment": {
        "operating_system": "linux",
        "architecture": "x86_64",
        "commands": {"python": "3.13.2", "bash": "5.2"},
        "network_policy": "restricted",
        "writable_roots": ["workspace"],
        "dependency_install_policy": "denied",
        "environment_names": ["CI"]
      }
    },
    {
      "target_id": "claude-project",
      "agent_kind": "claude_code",
      "installation_scope": "project",
      "path": "/srv/project/.claude/skills",
      "allow_managed_publish": true
    }
  ]
}'
```
Setting `POWERCONTEXT_SERVER_EXTERNAL_SKILLS` replaces both automatically generated project targets in full; use
`{"host_id": null, "targets": []}` to disable local discovery and publication. Target IDs must be unique. `agent_kind`
supports `codex` and `claude_code`; installation scopes are `user`, `project`, and `plugin`. PowerContext scans only the
immediate Skill package directories under default or explicit targets; it does not infer a user home directory, install
packages, or grant execution authority. Custom targets default `allow_managed_publish` to `false`; when true, an
explicit publication operation may safely create or update an approved managed Skill in that target. Publication
materializes the exact reviewed package, including scripts and references, without executing it or injecting a sidecar
into the package. Unpublication succeeds only for an intact package whose binding and tree digest still match; local
drift and foreign content remain untouched. Publication cannot submit an arbitrary path or overwrite a foreign or
modified package. The
`host_id`, locator, and registration are local-environment state, not a cross-host contract. Existing `codex_roots`
configuration remains accepted as a Codex-only compatibility form; new configuration should use `targets`.

The optional `environment` object contains only observed, secret-free compatibility facts. Command values are version
labels, and `environment_names` records names only, never values. PowerContext does not probe or execute package scripts
to construct this profile. When it is absent, packages containing scripts report unknown compatibility; when present,
the Skills Library compares known script interpreters with the observed command names and returns a reasoned assessment.
The assessment does not grant network, filesystem, dependency-install, or environment access.

The Server always creates non-recording OpenTelemetry request context so `X-PowerContext-Request-ID` can be derived from the
inbound span. To enable recording and export for a CLI-managed Server, install
`powercontext[cli,server,tracing-otlp]`, enable tracing, and configure standard OpenTelemetry variables such as
`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS`, and `OTEL_SERVICE_NAME`. Programmatic Server integrations
that do not use the `powercontext` command may omit the `cli` extra.

Enabling tracing also produces spans for the generation and embedding calls that PowerContext constructs, without
recording prompts, model responses, Memory content, or vectors. See
[Trace with Phoenix](trace-with-phoenix.md) for a working configuration, and
[Trace with Langfuse](trace-with-langfuse.md) for a backend that authenticates the exporter through
`OTEL_EXPORTER_OTLP_HEADERS`.

To use OceanBase, provide its URL through your environment or secret manager:

```bash
export POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase
export POWERCONTEXT_SERVER_DATABASE_URL="$OCEANBASE_URL"
```

The URL must use the `mysql+aoceanbase` driver, include an explicit port, and set `charset=utf8mb4`. An omitted database
defaults to `powercontext`; an explicit database is preserved. The tenant must use MySQL compatibility mode.

Atomic Memory uses native `minimum_should_match` filtering when the connected OceanBase or seekDB engine supports it.
Older engines retain the whole-word `LOCATE` coverage check. Capability detection does not treat query timeouts,
permission failures, or connection errors as an unsupported feature. Both paths keep the same analyzed, deduplicated
query terms and admission threshold, including recovery probes and complete related-memory enumeration.
For related-memory enumeration, the native path also matches memories that share at least the minimum match count of
terms and are short enough to qualify below the candidate's threshold, then applies whole-word coverage to them. For a
long candidate almost every memory is that short, so the whole-word check runs on nearly every memory sharing that
many terms.
Queries with more than 256 distinct terms use native filtering only on identified OceanBase 4.6 or newer engines.
Earlier OceanBase versions, seekDB, and unrecognized version strings retain whole-word coverage for these queries:
OceanBase CE 4.4.2.1 accepts the native syntax but can ignore the threshold above that term count.
Queries containing Analyzer terms omitted by the SPACE parser, such as `com`, also retain whole-word coverage
for search, complete enumeration, and recovery. The threshold still counts every distinct Analyzer term.
This selection requires no new setting, table, or index migration; the existing `SPACE` full-text index is reused.

seekDB startup and OceanBase Python SDK initialization create a missing selected database before initializing tables and reuse existing databases
without issuing a database-creation statement. Missing-database creation failures include manual provisioning guidance;
other connection errors do not trigger fallback. seekDB detects PowerContext-named tables in the old `test` database
when no name was explicitly configured and requires an explicit choice before initializing a new database.
Both backends reject database names containing backticks during configuration validation, before any database writes.
Choose a name without backticks, such as `team_context`.
Full OceanBase Server deployments require a prepared database and explicit Server schema maintenance before startup;
database auto-provisioning does not replace that admission contract.
See [Install and run](../get-started/install-and-run.md) for custom names, permissions, and old seekDB data handling.

### OceanBase and seekDB connection pools

Parallel retrieval can use several connections per request. Each OceanBase or seekDB engine that PowerContext creates
opens connections on demand, up to `pool_size + max_overflow` (32 by default). When sizing the deployment, add the
limits of all engines across all processes, including background workers. SQLite and externally supplied engines keep
their own pool settings.

Estimate pool capacity from the target request rate (QPS) and mean request latency in seconds.

1. **Estimate concurrent requests per worker.** At 600 QPS spread evenly across 3 replicas with 2 workers each,
   each worker receives `600 ÷ (3 × 2) = 100` QPS. At 0.08 seconds per request, expect `100 × 0.08 = 8`
   requests in flight on average.
2. **Allow for overlapping reads.** With two overlapping reads per request, budget for 16 connections.
   Allow 2 more for background work sharing that pool. Starting with 20 reusable connections and no overflow
   leaves 2 spare.
3. **Check the deployment total.** With one engine per worker, the ceiling is `20 × 2 × 3 = 120` connections.
   Two separate background engines capped at 10 each bring the total to 140. If the database allows 160
   connections, that leaves 20 for other clients and administration.

Averages do not predict bursts. Under representative peak load, check pool wait times, the rate of new
connections and p95 request latency before changing the limits.

For a short request deadline, reserve time for queries and response delivery. For example, set a 250 ms pool
wait before starting the Server as shown below. In the Python SDK, set `pool_size=20`, `max_overflow=0` and
`pool_timeout=0.25` on `OceanBaseConfig` or `SeekDBConfig`. This timeout covers each wait for a free slot.
Connection establishment, SQL execution and the overall request need separate deadlines.

```bash
export POWERCONTEXT_SERVER_DATABASE_POOL_SIZE=20
export POWERCONTEXT_SERVER_DATABASE_MAX_OVERFLOW=0
export POWERCONTEXT_SERVER_DATABASE_POOL_TIMEOUT=0.25
```

To use SQLAlchemy's standard pool limits, set `pool_size=5`, `max_overflow=10` and `pool_timeout=30`.

### Embeddings and SQLite vector search

Vector search requires all three embedding identity variables: model, stable profile ID, and positive dimension.
Normalization defaults to `unit`; timeout and batch size are optional controls. SQLite vector and hybrid search use the
bundled sqlite-vec extension. The Server probes it when opening the database, and startup fails if the installed library
is incompatible with the platform or SQLite build. Full-text search remains available without an embedding profile.
For configuration and capability verification, see [Configure vector search](../workflows/configure-vector-search.md).

## CLI Server connection

| Variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_CLIENT_SERVER_URL` | `http://127.0.0.1:8000` | Server base URL |
| `POWERCONTEXT_CLIENT_API_TOKEN` | unset | Bearer token sent to an authenticated Server |
| `POWERCONTEXT_CLIENT_TIMEOUT` | `10` | HTTP timeout in seconds |

Equivalent one-off flags are available for the Server URL and timeout on `powercontext`. The token is accepted
only through the environment so it does not appear in command-line arguments.

## Agent integrations

For installation, connection, authentication, and environment variables, use the [guide for your integration](../integrations/index.md).
