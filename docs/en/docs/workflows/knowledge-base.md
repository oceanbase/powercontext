---
title: Knowledge-base plugin
description: Import Markdown, HTML and images, maintain document revisions, and search across knowledge-base Scopes.
---

# Knowledge-base plugin

The `knowledge-base` plugin implements [RFC #2570](https://github.com/oceanbase/powercontext/pull/2570).
It owns the `document` Artifact family and supports SQLite, embedded SeekDB and OceanBase MySQL tenants.
The plugin provides ingestion, parsing, immutable chunk results, hybrid retrieval and Dashboard pages.

Requires a Server version containing the framework contracts from RFC [#2659](https://github.com/oceanbase/powercontext/pull/2659)
and implementation [#2660](https://github.com/oceanbase/powercontext/pull/2660). The plugin contains no core/framework patches.
Dashboard document operations use the framework `client.artifacts` bridge.

## First retrieval

This walkthrough uses the local Dashboard in single-identity mode (`POWERCONTEXT_SERVER_ACCESS_MODE=disabled`) and one
Markdown file. Confirm the supported input types before uploading: Markdown (`.md`), HTML (`.html`, `.htm`), and PNG, JPEG,
or WebP images. PDF, Office, and EPUB files are not parsed in this release.

1. Open `/dashboard/plugins/knowledge-base`, choose a space, then create or select a knowledge base. The local walkthrough
   can use the personal space created on first access.
2. Create `restart.md` containing `Check the backup timestamp before restarting.` and upload it. Drag-and-drop works when
   the browser can read the file; for a Server-directory import, the path must be under `POWERCONTEXT_KB_IMPORT_ROOTS`.
3. Wait until the document's processing record reports `completed` and the document shows a current revision. Upload only
   accepts the request; parsing, embedding, and index publication run in the Worker.
4. Open **Retrieval test**, keep the knowledge base selected, choose **full-text** (`fts`), and search for
   `backup timestamp`.
5. The hit shows the matching passage, the knowledge base, the document revision, and the original source path (`restart.md`).
   Click **Locate chunk** (shown as **定位分块**) to open that revision in the reader. The reader shows the chunk number
   (for example, `#1`) and the source line range. Use the [authenticated HTTP example](#access-and-permissions) if you need
   the raw `chunk_id`. Full-text queries do not call an embedding model; document processing and hybrid or vector queries
   do. The result is a matching passage, not a generated answer.

## Enable on an existing Server

The plugin is copy-installed: installing the Python extra alone does not enable it. Server and Workers must use
the same Python environment, plugin files, and local filesystem.

1. Identify the running release. Set `SERVER_URL` to your existing Server's address and use it throughout these steps.

   ```bash
   SERVER_URL=http://127.0.0.1:8000
   ```

   With enforced authentication, set `POWERCONTEXT_TOKEN` in your shell to the deployment's Bearer token with
   `server.observe` permission:

   ```bash
   curl --fail -H "Authorization: Bearer $POWERCONTEXT_TOKEN" "$SERVER_URL/v1/server-info"
   ```

   If `POWERCONTEXT_SERVER_ACCESS_MODE=disabled`, omit the authorization header:

   ```bash
   curl --fail "$SERVER_URL/v1/server-info"
   ```

2. Set `SERVER_VERSION` in your shell to `package_version` from that response (for example, `SERVER_VERSION=1.6.2`).
   The local CLI may report a different version. Use the matching release tag and install the same package version
   with the extra into the environment used by the Server and Workers:

   ```bash
   git clone --depth 1 --branch "powercontext-v${SERVER_VERSION}" https://github.com/oceanbase/powercontext.git
   cd powercontext
   uv pip install "powercontext[server,knowledge-base]==${SERVER_VERSION}" --python /path/to/server/python
   ```

   For a `uv tool` installation, reinstall the same version with the extra instead:

   ```bash
   uv tool install --force "powercontext[cli,server,knowledge-base]==${SERVER_VERSION}"
   ```

   The [v1.6.2 plugin README](https://github.com/oceanbase/powercontext/blob/powercontext-v1.6.2/plugins/knowledge-base/README.md)
   lists the same dependency and directory steps.

3. Stage the plugin contents under the configured plugin directory, keeping the directory name `knowledge-base`:

   ```bash
   export POWERCONTEXT_SERVER_PLUGINS_DIR=/srv/powercontext/plugins
   mkdir -p "$POWERCONTEXT_SERVER_PLUGINS_DIR/knowledge-base"
   cp -R plugins/knowledge-base/. "$POWERCONTEXT_SERVER_PLUGINS_DIR/knowledge-base/"
   ```

   Use the original plugin directory if it is already configured. Copying the contents rather than the directory itself
   avoids creating `knowledge-base/knowledge-base/` on repeat runs.

4. Prepare a persistent local directory for the knowledge base. For example:

   ```bash
   export POWERCONTEXT_KB_DATA_DIR=/srv/powercontext/kb-data
   mkdir -p "$POWERCONTEXT_KB_DATA_DIR"
   ```

   Set `POWERCONTEXT_KB_DATA_DIR` to the same absolute path in the Server and Worker environment files or service
   definitions, and set `POWERCONTEXT_SERVER_PLUGINS_DIR` there to the plugin directory from step 3. Keep the data directory
   writable by both processes and preserve it across restarts: it holds the uploaded snapshots and embedding model cache.
   If the plugin already has data, keep its existing data directory. For containers, mount the same persistent local
   directory at the same path in both. Restart the existing Server and all Workers so they pick up the environment changes.
   A shell export or a plugin rescan does not update the environment of a running process.

5. Verify plugin discovery and a working plugin request on the original Server address. Use the deployment's admin token,
   or omit the authorization header when access mode is disabled.

   ```bash
   curl --fail -H "Authorization: Bearer $ADMIN_TOKEN" "$SERVER_URL/v1/plugins"
   curl --fail -H "Authorization: Bearer $ADMIN_TOKEN" "$SERVER_URL/v1/plugins/knowledge-base/api/me/default-space"
   ```

   Check that `knowledge-base` is loaded without `last_check_failure` and that the second request returns HTTP 200 with a
   `space_scope_id`. A loaded listing alone does not verify plugin setup. If the plugin route returns HTTP 503
   `plugin_unavailable`, check the shared directory and its permissions in the actual service environments.

   To verify processing as well, follow [First retrieval](#first-retrieval) on that same Server where the Dashboard is
   supported. Wait for the Worker to publish `restart.md`, then confirm that a full-text search for `backup timestamp`
   returns the sample passage and identifies `restart.md` as its source. With the Dashboard disabled, once the sample
   document is published, verify the hit and its source using the [authenticated HTTP example](#access-and-permissions)
   with the same Server address. You can [upload the sample over HTTP](#import-and-process) without the Dashboard.

## Install and start a local demo

Run from a repository checkout. These commands create a separate local instance, install optional model/OCR dependencies,
and bind the Server to loopback. The first embedding call downloads the pinned public model; provision its cache before
using an offline deployment. Server and Worker must use the same Python environment, plugin code and local data directory.
The plugin uses `.pluginignore` to keep `frontend/` out of plugin discovery, fingerprinting and the runtime snapshot.
You can stage the whole `plugins/knowledge-base/` directory as below, or point the Server directly at the checkout's
`plugins/` during development; deploy from a clean checkout or exclude `node_modules` when copying.

```bash
uv sync --locked --extra knowledge-base --extra server --extra cli
mkdir -p "$PWD/.powercontext/kb-demo/plugins/knowledge-base"
cp -R plugins/knowledge-base/. "$PWD/.powercontext/kb-demo/plugins/knowledge-base/"
export POWERCONTEXT_KB_DATA_DIR="$PWD/.powercontext/kb-demo/data"
export POWERCONTEXT_KB_IMPORT_ROOTS="$PWD/docs"
export POWERCONTEXT_SERVER_PLUGINS_DIR="$PWD/.powercontext/kb-demo/plugins"
export POWERCONTEXT_SERVER_WORKSPACE="$PWD/.powercontext/kb-demo"
export POWERCONTEXT_SERVER_DATABASE='{"kind":"sqlite","url":"sqlite+aiosqlite:///.powercontext/kb-demo/core.db"}'
export POWERCONTEXT_SERVER_RUNTIME='{"artifact_processing_families":[]}'
export POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true
uv run --no-sync powercontext server run --host 127.0.0.1 --port 8765
```

## Access and permissions

The Dashboard walkthrough uses a single-identity deployment: `POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true` and
`POWERCONTEXT_SERVER_ACCESS_MODE=disabled`, so it needs no sign-in or per-user grants. With enforced authentication, every
holder of the static Server token shares one administrator identity; the Dashboard provides no multi-user RBAC, accounts,
or invitations. Deployments injecting an Authentication Provider or AccessControlService must keep the Dashboard disabled.
See [Deploy the Server](../operate/deploy-server.md#enable-authentication) for shared-token and multi-member access
restrictions.

Use the deployment's normal authentication and authorization configuration. After signing in, open
`/dashboard/plugins/knowledge-base` and select a space and knowledge base in the plugin's navigation.
Plugin-created Scopes are hidden from the host Scope picker's default listings. An explicit
`?scope=<knowledge-base-scope-id>` URL opens that knowledge base in its owning space without changing the user's default
space. An ordinary or inaccessible knowledge-base Scope shows a notice and lets the user choose a knowledge base from
the default space or switch spaces.

Space creation/renaming, knowledge-base creation and processing configuration require `server.admin`;
imports require Scope contribution and searches require Scope read. Editing and forgetting also enforce Artifact authority.
New replacement requests for an existing document, including changed-file uploads, retries and explicit reprocessing, also
require its Artifact write authority. Replaying an already accepted request retains its original fixed base and receipt.
Plugin pages receive no session credentials; the Dashboard bridge forwards only declared plugin routes and explicitly
enabled operations for this plugin's own Artifact family, preserving caller identity and version preconditions.

A caller with Scope read access to one knowledge base can retrieve without changing the default space. Set
`SERVER_URL` to the target Server address, or leave it unset to use the loopback address below:

```bash
curl --fail \
  -H "Authorization: Bearer $POWERCONTEXT_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{"query":"backup timestamp","mode":"fts","limit":5}' \
  "${SERVER_URL:-http://127.0.0.1:8000}/v1/plugins/knowledge-base/api/scopes/$KNOWLEDGE_BASE_SCOPE_ID/retrieve"
```

Each `hits` entry contains `text`, `chunk_id`, `heading_path`, `locator`, and `source`; `scope_id` and `document`
identify the knowledge base and exact revision. For a Markdown hit, `locator` gives the source line range; `source` is a
reference, not a filename. To check the filename, use `GET /v1/plugins/knowledge-base/api/scopes/{scope_id}/documents` and
match the hit's `document.artifact_id` to an item's `ref.artifact_id`. Its `content.relative_path` is the original path
(`restart.md` in this walkthrough). Omit the `Authorization` header when `ACCESS_MODE=disabled`.

For SeekDB, also install `--extra seekdb` and configure the core SeekDB database. For OceanBase, provision a MySQL user tenant
and core database according to the Server deployment guide. The plugin uses the same backend/account but a separate database,
`powercontext_plugin_knowledge_base`. An administrator may pre-provision it if the
application account cannot create databases; the startup error reports the exact database. No core table columns are added.
SQLite stores a separate plugin database in the framework-managed plugin storage directory. SQL namespaces depend on the plugin
name, not the core database: isolate plugin databases/accounts for independent deployments sharing a SQL tenant.

`POWERCONTEXT_KB_IMPORT_ROOTS` contains allowed local roots separated by the operating system's path separator. An empty value
disables Server-directory imports, while browser uploads remain available. File size is limited to 16 MiB, images to 25 million
pixels, imports to 100 explicit paths per request, and parsed documents to 2,000 chunks by default. Set `max_chunks_per_doc`
to a value from 100 to 20,000 to change this limit. Server and Worker must share the same local filesystem. Remote object
stores, PDF/Office/EPUB files, restoration, permanent cleanup and generated answers are outside this release.

## Spaces, creation and retries

A space is a plugin-local organizational Scope, not a core parent Scope or an authorization tenant. Each knowledge-base Scope
belongs to one space. A personal space is initialized on first default resolution. Defaults are keyed by authenticated principal;
changing a default requires its current version. Space visibility does not grant access to its knowledge bases.

Let `P=/v1/plugins/knowledge-base/api`. The principal's default comes from `GET P/me/default-space`. If access was revoked, this endpoint still returns the caller's
saved ID/version with `available=false`, and `GET P/spaces` lists other visible spaces. Select a space explicitly and update the
default with its saved version; implicit lists/searches fail until a visible default is selected, without automatic fallback.
Create a knowledge base with an explicit space and a stable request key:

```json
{"space_scope_id":"<space ID>","title":"Operations","idempotency_key":"operations-create-1"}
```

Send this to `POST P/knowledge-bases`. The response includes `scope_id`, plugin settings and their `version`.
The creation identity includes principal, explicit space and request key. Retry the **same body/key**, even after changing the
default space: an interrupted core-Scope/plugin-membership registration repairs the same knowledge base. Missing space is 422;
reusing an identity with different creation parameters is a conflict. Unregistered Scopes cannot accept imports or enter search.

`GET/POST P/spaces` lists/creates spaces; `PATCH P/spaces/{space_id}` renames with `{title,version}`.
`PUT P/me/default-space` accepts `{space_scope_id,version}`. `GET P/knowledge-bases?space_scope_id=...` returns only readable bases.

## Import and process

Choose a space and knowledge base from the plugin’s top navigation. Create a knowledge base beside the selectors;
its documents, retrieval tests and settings share the full content area. The host Dashboard navigation is unchanged.

The Dashboard supports selecting or dragging files, and explicit Server-directory imports. Markdown references to embedded images
remain references; independently imported PNG/JPEG/WebP images use RapidOCR with ONNX Runtime. OCR produces Markdown text blocks
with original polygons, reading order and confidence. HTML is extracted with trafilatura, which removes navigation, ads and
footers and emits structured blocks for headings, paragraphs, lists, tables, code and quotes, each carrying the path of the
node it was mapped from.
HTML blocks publish `source_locator` next to `locator`: `kind` is `markup`, `path` is the node the block was mapped
from, and `block` names its kind. `block`, `language`, `rows` and `columns` describe the whole chunk only while it still maps
to one node; packing clears them when it no longer does.

`block_char_start` and `block_char_end` are zero-based, half-open offsets into the rendered block after packing and before splitting. For a long prose block, `rendered_block[start:end]` gives the chunk text. When a long code block is split, the offsets select its code payload; each returned fragment adds its own opening and closing fences within `max_chars`. These added fences are outside the locator range. The offsets do not address the original HTML or the returned chunk string.

The node path is replayable
because the parse result stays bound to the recorded `parser_profile`, which digests the trafilatura version, the
extraction output settings and the mapping source, so changing any of them requires an explicit reprocess before the
document is republished. Prepared Context
carries only the block kind. Markdown keeps `line_start` and `line_end` over the stored file, and Prepared Context
projects them into its bounded `source_locator`.
Markdown and HTML use heading-aware block packing, and OCR text keeps its reading order. Splitting prefers sentence and line boundaries within the configured length. HTML also preserves complete code fences in every fragment and keeps Markdown escapes intact at prose boundaries. Default limits are 360 characters and 40-character overlap; complete embedding input is checked against the tokenizer limit.
Markdown HTML blocks, including HTML tables, retain their literal content and source lines in chunks.

If the Dashboard cannot read a file before its first upload, select the file again. Once an upload has been sent without a definitive receipt, it stays unconfirmed even if a retry cannot read the file. Retry those files in the open import dialog to reuse their original bytes and idempotency keys. Files with definitive receipts are skipped.

For browser uploads, send file bytes to:

```text
POST P/scopes/{scope_id}/uploads?relative_path=runbooks/restart.md&idempotency_key=upload-1
Content-Type: application/octet-stream
```

For local import, send this to `POST P/scopes/{scope_id}/imports`:

```json
{"root":"/allowed/runbooks","paths":["restart.md","checklist.png"],"idempotency_key":"batch-1"}
```

Directory import returns one item per path. A deterministic file error, request conflict or missing document write authority
sets that item's `accepted` to false; conflicts and permission failures include `status` and `error`. Other files continue,
and successful items retain their request/Source receipts. Infrastructure failures still fail the request.

The local importer rejects traversal and symlink replacement of the file, allowed root, or its ancestors; directory-descriptor
traversal binds file access after validation. OpenDAL manages immutable, content-addressed local snapshots; Workers
verify their digest before reading. Browser and directory collections have separate stable identities. Same collection/path means
the same document, changed bytes create a new original Source, and renames create a new document. Unchanged bytes/configuration
can reuse the published document without another parse. Reusing a request key with different bytes/explicit parameters is a conflict. Replaying the same request key keeps the original settings.

Acceptance pins the snapshot, original Source, processing settings, embedding profile and expected document revision. Only
`knowledge-base-process` Sources enter the framework cursor/Supervisor; immutable `knowledge-base-file` Sources are evidence.
No independent plugin task queue or scheduler is added. Deterministic input failures are recorded without blocking later files;
infrastructure failures use the framework's window retry/backoff and can block that Scope until repaired.

### Upgrading image imports

The OCR `parser_profile` includes the Pillow version. Before changing it, pause new PNG, JPEG and WebP imports
and let the current Workers finish all pending and processing image requests.

- **Queued imports.** If a Worker receives a request pinned to a different profile, the request ends in `failed`
  with `Processing request uses a different parser profile`. It will not retry automatically. Once the Server and
  Workers use the same profile, call `POST P/scopes/{s}/imports/{request_id}/retry` with a new `idempotency_key`.
  The new request uses the saved snapshot and the current profile. Check the new request ID for completion.
- **Published images.** Existing revisions remain available. If the current revision records a different
  `parser_profile`, importing the same bytes into the same document fails with
  `Parser profile changed; explicitly reprocess the document`. To apply the new profile, review any manual edits
  and call `POST P/scopes/{s}/documents/{d}/reprocess` with a new `idempotency_key` and the current `expected_revision`.
  Set `manual_edits_policy` to `replace` only if you intend to overwrite those edits.

### Checking status, retrying and reprocessing

`GET P/scopes/{s}/imports/{request_id}` reports pending/processing/failed or a publication verified against core history, separately
from the usable revision. `POST .../imports/{request_id}/retry` accepts a **new** `idempotency_key` and creates a new request.
The recent requests returned by `GET P/scopes/{s}/documents` use the same publication check, so committed work is reported as
completed even if its processing observation still says processing.
The status and recent-request entries include `published_revision` when the request published a revision, or null otherwise. A successful unchanged import keeps its current revision. When a selected knowledge base publishes a change or a document read returns HTTP 403, the Dashboard clears the displayed search results and keeps the search criteria. Run the search again to see current results.
`POST P/scopes/{s}/documents/{d}/reprocess` reparses with current settings. Its optional `manual_edits_policy:"replace"` explicitly
permits replacing manual edits; otherwise conflicting reprocessing fails. Optional `expected_revision` rejects a new request
with HTTP 409 if the document has changed since selection; the Dashboard always supplies it. Reprocessing pins the original snapshot and its
document revision together. A concurrent upload, edit or forget prevents stale publication, including changes while the snapshot
is being read; submit a new reprocessing request to use the latest original.
Replaying the same reprocessing key and explicit document/policy/revision condition returns the accepted request's receipt, even if the document's
original file or processing settings have since changed. Interrupted Source registration resumes from the original pinned input
and base; it never rebases onto the current revision. Reusing the key for another document, policy, revision condition or operation is a conflict.
Synchronous chunk edits also check the governance version at publication, so forgetting during embedding preparation rejects the edit.

`PATCH P/scopes/{s}/settings` accepts `{version,chunking:{max_chars,overlap,table_row_mode,max_chunks_per_doc}}` (partial updates preserve omitted chunking options; `table_row_mode` accepts `packed` or `per_row`, and `max_chunks_per_doc` accepts 100–20,000); existing documents change only after reprocessing.
If reference links cannot fit within the chunk size, parsing fails without replacing the published document. Increase `max_chars` and retry the failed processing request.
The deployment owns one pinned local embedding profile; see [Choose an embedding model](#choose-an-embedding-model).
Additional parsers can implement the internal parser contract and register extensions in `pc_knowledge_base/content.py`
without adding another Artifact plugin.

### Choose an embedding model

Each deployment embeds documents and queries with one local FastEmbed model. It does not inherit Server models or call
remote providers. Set `POWERCONTEXT_KB_MODEL` to the same value in the Server and every Worker environment, then restart them:

| `POWERCONTEXT_KB_MODEL` | Suited to | Hugging Face repository at pinned revision | Dimensions |
| --- | --- | --- | --- |
| Unset, empty or `BAAI/bge-small-zh-v1.5` | Chinese and mixed documents (default) | `Qdrant/bge-small-zh-v1.5` at `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59` | 512 |
| `BAAI/bge-small-en-v1.5` | English documents | `Qdrant/bge-small-en-v1.5-onnx-Q` at `aa8f8b060edb00e03bfdd08813a2949946c8ba55` | 384 |

The first embedding call downloads only `config.json`, `tokenizer.json`, `tokenizer_config.json`, `special_tokens_map.json` and
`model_optimized.onnx` at the pinned revision into `$POWERCONTEXT_KB_DATA_DIR/models`, and checks each file against its pinned
SHA-256 before loading it. A file with another digest is never loaded; remove that model snapshot from the cache and retry.
For an offline deployment, copy a prepared `models` directory into the data directory. Documents and queries use the same
unprefixed input. Input over the model's 512-token limit is rejected rather than truncated: an overlong query returns HTTP 422
and an overlong chunk body fails its processing request. Only a chunk's synthetic path and heading prefix may be shortened.

The embedding profile identifies the model, revision, dimensions, FastEmbed version and input rules. Leaving the variable unset
or naming the default keeps the profile of earlier releases, so a populated index is reused without rebuilding. Any value not in
the table stops plugin setup without using another model: the Server log lists the supported values, and plugin routes return
HTTP 503.

All knowledge bases in one plugin storage share its chunk and vector tables, so a deployment has exactly one profile, recorded
when its first knowledge base is created. Start the additional model on fresh plugin storage: a new Server workspace with
SQLite, or a SeekDB/OceanBase account whose `powercontext_plugin_knowledge_base` database no other deployment uses. Creating
another knowledge base does not isolate a model. On populated storage, a different profile is rejected even when the dimensions
match: search in every mode, settings, uploads, reprocessing, processing and knowledge-base creation return HTTP 409 with the
stored and configured models. Existing vector columns and rows are never altered, rebuilt or migrated. Restoring the original
`POWERCONTEXT_KB_MODEL` and FastEmbed release makes the original index usable again unchanged. Switching or migrating a
populated index is not supported.

The English configuration is tested with SQLite plugin storage and FastEmbed 0.9.1: two English manuals are indexed on fresh
storage, the Server and Worker restart with the same setting, and vector, hybrid and full-text searches return the expected
document and source. Full-text search makes no embedding call.

```bash
# Server and every Worker, on fresh plugin storage
export POWERCONTEXT_KB_MODEL=BAAI/bge-small-en-v1.5
```

## Read, edit and forget

Generic Artifact GET/history returns a compact manifest, including title, result identity, chunk count, original reference and
processing profile. Chunk text lives in separate immutable rows and is fetched through these plugin routes:

| Operation | Route |
| --- | --- |
| Document tree | `GET P/scopes/{s}/tree?prefix=...&collection_id=...&cursor=...&limit=100` (`limit` 1–200, cursor pagination, reports `index_coverage`) |
| Document outline & link counts | `GET P/scopes/{s}/documents/{d}/outline` (optional `?revision=N`; omits to read the current active revision) |
| Section chunks | `GET P/scopes/{s}/documents/{d}/revisions/{rev}/sections?section_key=...&offset=0&limit=50` (`limit` 1–100, bounded to 64 KiB per page) |
| Outgoing & incoming links | `GET P/scopes/{s}/documents/{d}/revisions/{rev}/links?direction=both&cursor=...&limit=50` (`direction`: `in`/`out`/`both`, `limit` 1–100) |
| Chunk directory | `GET P/scopes/{s}/documents/{d}/revisions/{rev}/chunks?offset=0&limit=50` (metadata only, at most 100) |
| One chunk | `GET P/scopes/{s}/documents/{d}/revisions/{rev}/chunks/{chunk_id}` |
| Batch text | `POST P/scopes/{s}/documents/{d}/revisions/{rev}/chunks/batch-get` with `{"chunk_ids":["..."]}` (at most 100) |

The tree reports `partial` if the knowledge base contains unindexed chunks, unfinished lexical postings, or an active empty revision with no document index. This can happen when an older worker removes the last chunk during a rolling upgrade. Coverage includes retained historical chunks. Reprocessing an active document creates or reuses its result and leaves missing indexes on older results visible as `partial`. Directory reads check coverage without writing to the database. When coverage is partial, an exact identifier probe can return `unverified`. Vector-only retrieval skips the exact probe.

Collection and path filters and automatic link expansion use the document index. Reprocess older documents that have no document index before relying on these features. Review any manual edits before replacing them.

An exact revision never falls back to the current revision. To edit, use the generic
`PUT /v1/scopes/{s}/artifacts/document/{d}` with `If-Match: "revision:3"`:

```json
{"content":{"operation":"edit_chunk","chunk_id":"<ID>","text":"Verify the latest backup before restarting."}}
```

Use `operation:"remove_chunk"` and omit `text` to remove a chunk. Edits and removals are synchronous and create one new document
revision plus a lineage-only Source containing the original command. Manual text replacement preserves the logical chunk ID;
rechunking generates new IDs. Removing the last chunk creates a valid empty revision. Historical chunks and their indexes remain.
For bulk removal, use `{"content":{"operation":"remove_chunks","chunk_ids":["<ID1>","<ID2>"]}}`
with the same revision precondition. A request accepts 1–100 unique chunk IDs belonging to that revision; an invalid ID or
revision conflict rejects the whole operation. One successful batch creates one document revision and one edit evidence Source.
The document overview supports multi-selection for batch forget and reprocessing. Select-all includes only active documents
matching the current filter among loaded rows. Changing the space, library or filter clears selection; changed revisions are
removed from selection. Confirmation captures each document's Scope and revision. Operations run sequentially through the
single-document APIs and report per-document results; a failure does not roll back successful items. Reprocessing protects
manual edits unless explicitly allowed in the confirmation dialog. A submitted request is not a completed parse: follow its
final state in processing records. Refresh after errors before selecting items again; batches are not automatically retried.

The Dashboard supports selection across loaded chunk pages, clears selection when switching revisions, and disables editing
of historical versions. Use **Settings** to change chunking parameters, then **Document → More → Reparse** to rebuild chunks
from the saved original snapshot. This also rebuilds the new result's search projections; manual edits require replacement confirmation.

New results/indexes are durable before the manifest is committed. Failed publication leaves only invisible, unreferenced results.

`POST /v1/scopes/{s}/artifacts/document/{d}/forget` takes `{revision,state_version}`. Forget changes lifecycle to deprecated,
without adding a document revision or edit Source. Ordinary retrieval immediately excludes it; authorized exact history remains
available. Original Sources and snapshots are retained. Source deletion, cascade deletion and restoration are not implemented.

## Search and storage

```json
{"space_scope_id":"<space ID>","scope_ids":["<operations Scope>","<development Scope>"],"query":"restart prerequisites","mode":"hybrid","limit":10}
```

Send this to `POST P/retrieve`. Omitting the space resolves the current default. Omitting `scope_ids` selects readable knowledge
bases in that space; an explicit empty list selects none. Explicit unreadable/out-of-space IDs fail the whole request. Select at most
20 bases and 50 hits. `POST P/scopes/{s}/retrieve` selects one base independently of the default space. Generic document search and
Prepared Context use the same current-revision filtering.
By default, plugin retrieval also reruns the original query within up to two document revisions among the first three hits. The first hit for each selected document may carry up to two additional passages from other sections in `document_matches`, each with its own heading and locator. Set `expand_document: false` to disable this step. The global hit order and limit are preserved.

Link expansion is off by default (`expand_links: 0`). Use `1` for up to ten outgoing and incoming links per document, including available target summaries. Use `"auto"` for outgoing citations whose source heading shares a search term of at least two letters or Chinese characters with the question. It considers the first two documents plus hits whose filename or top heading contains a delimited query identifier such as `v2_core`. It gives those matches priority for expansion only. At most two documents with matching headings receive up to ten outgoing citations each, on their first hit. When the list is complete and references at most two different paths, each resolved target can supply its summary once per source document. For example, a question about “owners” can bring in a link under “Service owners”. The compact `related_links[].evidence_text` shows the source heading and anchor. It omits the destination path when the anchor already names the filename stem as a separate word and the link has no fragment. Use the structured link fields for exact paths. A link is evidence from its source, even if its target is missing. Check `target_revision` before treating an outgoing target as resolved.

The plugin retrieval endpoints return individual chunks. The generic Artifact search adapter recalls at most 50 ranked chunks,
groups them by document revision and applies its limit to documents; each document's score is its best matching chunk's score.
Prepared Context receives the grouped passages with chunk IDs, headings, original Source references, locations and manual-edit
markers in the text, so Artifact-level deduplication retains distinct matches from the same document. Its output byte budget still applies.

SQLite uses FTS5 and sqlite-vec cosine distance; SeekDB/OceanBase use native FULLTEXT and VECTOR storage/distance. Retrieval fuses
lexical/vector ranks, then verifies current active document/result/profile and refills candidates. It never compares raw per-library
BM25 scores. Results include Scope, exact document revision, chunk ID, original Source and location. Candidate work is bounded at
5,000 per channel; many retained historical results can reduce recall, so this is not a large-corpus performance guarantee.

Native full-text indexes use the space parser with `min_token_size=1` to retain the plugin tokenizer's short Chinese tokens.
On startup, existing native projections are upgraded by building `kb_tokens_v2` from stored tokens before removing the old
`kb_tokens` index. Interrupted upgrades can be retried; chunk identities, text, vectors and document revisions remain unchanged.
Allow index-build time during a plugin upgrade; initialization must finish before the process serves knowledge-base requests.

Plugin identity columns preserve the full canonical caller, including the `user:` or `service:` prefix and up to 255
principal-ID characters. Initialization widens existing SeekDB/OceanBase identity columns to 263 characters without changing
stored identities, defaults or ownership. Interrupted widening is resumable; SQLite needs no column widening.

The plugin domain tables are `pc_knowledge_base_spaces`, `pc_knowledge_base_space_defaults`, `pc_knowledge_base_resources`,
`pc_knowledge_base_chunks`, `pc_knowledge_base_doc_index` and `pc_knowledge_base_links`. Fulltext/vector projections are derived structures. Core owns Artifact revisions, lifecycle,
lineage-only edit evidence, Sources, cursors, leases and retries. Keep the core database, plugin database and snapshot directory
together when backing up an instance.

## Troubleshooting

| Symptom | First check |
| --- | --- |
| The plugin is missing from the Dashboard | Confirm the knowledge-base extra is installed in the exact Server/Worker environment, `POWERCONTEXT_SERVER_PLUGINS_DIR` points at the parent directory containing `knowledge-base/plugin.py`, and the Server release contains the framework contracts above. Inspect `last_check_failure` in `GET /v1/plugins`; a new directory normally loads within two 60-second scans, and changing the environment requires a restart. |
| The user cannot create a knowledge base | Knowledge-base creation and processing configuration require `server.admin`. In the single-identity Dashboard, the static token is that administrator. In a multi-user deployment, grant `server.admin` through its access provider or create the knowledge base with an authorized Principal. |
| A Server-directory import is rejected | Check that the path is under one of the roots in `POWERCONTEXT_KB_IMPORT_ROOTS` (an empty or unset variable disables directory imports), that Server and Worker see the same local filesystem, that the file is not reached through a symlink or `..`, and that the request stays within the 100-file and 16 MiB limits. Use a browser upload when directory import is disabled. |
| Knowledge-base requests return HTTP 409 after a model change | The stored index uses another embedding profile. Restore the original `POWERCONTEXT_KB_MODEL` and FastEmbed release in the Server and all Workers, or start the new model on fresh plugin storage. See [Choose an embedding model](#choose-an-embedding-model). |
| An uploaded file produces no search results | Start with the selected knowledge base and the document's processing status. The selected Scope must contain the file, processing must reach `completed` with a published revision, and a forgotten or failed document is not searchable. Search `backup timestamp` in full-text mode; if the full-text query is empty, inspect the processing error and retry the import. |

## Validation

```bash
uv run --locked --extra knowledge-base pytest tests/knowledge_base tests/e2e/test_knowledge_base.py
```

The default end-to-end test uses deterministic embeddings only in its temporary plugin copy; the installed plugin has no mock
embedding fallback. Set `POWERCONTEXT_TEST_KB_MODELS` to a prepared local data directory whose `models` directory holds both pinned models to also run
real embedding acceptance.
Set `POWERCONTEXT_TEST_KB_SQL` to an isolated OceanBase/SeekDB configuration for native projection tests, and
`POWERCONTEXT_TEST_KB_SERVER_DATABASE` to an isolated core database configuration for the full Server/Worker workflow.

## Scope navigation and processing retries

`GET P/scopes/{s}/settings` requires Scope read permission and returns the knowledge base's owning space,
configuration and configuration version. Processing status responses and the document list's `requests` include
`relative_path`, so a file remains identifiable even when it has no published document revision.

The Dashboard's processing retry dialog uses the original snapshot saved for that request and a new idempotency key.
Manual edits are protected by default. Only explicit confirmation sends `manual_edits_policy:"replace"`, including
when uploading new file bytes conflicts with an existing manual edit. Historical revisions remain available.

For `POST P/scopes/{s}/retrieve`, an optional `scope_ids` must contain only the Scope in the path. An empty list or
another knowledge base returns 422 rather than silently ignoring the caller's selection.
