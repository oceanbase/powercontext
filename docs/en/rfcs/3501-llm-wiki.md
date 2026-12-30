---
title: "RFC 3501: Import LLM Wiki pages into PowerContext"
description: "Preview and import LLM Wiki pages through the CLI or an agent skill and cite exact revisions in Prepared Context."
---

- Proposal Name: `llm_wiki`
- Start Date: 2026-12-25
- RFC PR: [oceanbase/powercontext#3501](https://github.com/oceanbase/powercontext/pull/3501)
- Tracking Issue: [oceanbase/powercontext#3409](https://github.com/oceanbase/powercontext/issues/3409)

# Summary

One [Artifact plugin](../docs/develop/plugins.md) on the PowerContext Server uses the [local LLM Wiki HTTP API](https://github.com/nashsu/llm_wiki/tree/v0.6.13#local-http-api--mcp-server--ai-agent-skill) to list projects, read selected Markdown pages and publish `wiki-page` revisions directly in a destination Scope. Users can run `powercontext wiki` in a terminal or ask an agent to run the same commands through the `powercontext-wiki-import` skill. Both share the preview and confirmation flow without requiring the Dashboard. After LLM Wiki closes, agents can still retrieve passages and cite exact revisions through Prepared Context. The first release supports manual import and re-import. Optional sync follows separately.

# Motivation

A maintainer corrects a retry guide in LLM Wiki to distinguish connection refusal from a timeout after hand-off. Rebuilding the guide from older documents would lose the correction. When an agent asks whether a timed-out request can be retried, it needs the corrected passage and the revision supporting it. An independent copy of a paragraph in Memory loses its relationship to later page edits.

# Guide-level explanation

Suppose you want to import the retry guide from the “Gateway Guide” project in LLM Wiki into the “Platform Docs” Scope in PC. Use the terminal or ask an agent. The `powercontext wiki` commands and import skill below are proposed additions.

**First connection**  Enable the API in LLM Wiki under Settings → API + MCP and generate a token. An administrator installs the `llm-wiki` plugin on the PC Server and configures the connection, token and access rules. The plugin process must be able to reach the default address `http://127.0.0.1:19828`. Keep LLM Wiki running during import. If the PC Server runs on another machine, set up a protected connection first.

## CLI

List the available Scopes, projects and pages, then preview your selection. Replace `scp_example` and `wiki_guide` with the Scope ID and project key from the preceding commands.

```bash
powercontext wiki scopes
powercontext wiki projects --scope-id scp_example
powercontext wiki pages --scope-id scp_example --project wiki_guide
powercontext wiki preview --scope-id scp_example --project wiki_guide --page wiki/entities/retry.md
```

Repeat `--page` to select multiple pages. To select the entire project, replace all `--page` arguments with `--all`. Preview shows the Scope title and ID, project, selected paths, counts of new, changed and unchanged pages, and warnings such as broken links. It saves a local import plan without writing pages to PC.

After reviewing the changes, run the import with the plan ID from preview. Replace `plan_123` with that ID.

```bash
powercontext wiki import --plan plan_123
```

The result lists each new revision, skip reason, conflict or failure. The first import of `wiki/entities/retry.md` creates revision 1. Edit the “Timeout” section, preview again and import the same page. The page keeps its ID and advances to revision 2. Earlier citations still open revision 1. Missing and unselected pages stay unchanged, as do workspace bindings.

## Agent Skill

Install `powercontext-wiki-import` in a host that supports skills and terminal commands. A user can then ask the agent directly.

> Import `wiki/entities/retry.md` from “Gateway Guide” in LLM Wiki into the “Platform Docs” Scope. Show me the changes first.

The agent uses the CLI to find the requested destination and asks the user to disambiguate names when needed. It presents a preview such as “Platform Docs (`scp_example`), Gateway Guide, 1 new page, 0 changed, 0 unchanged.” After confirmation the agent submits that same plan and reports the actual page ID and revision. Stop after preview if the user requested only a preview or cancelled.

## Prepared Context

This optional example uses [Codex](../docs/integrations/codex.md) with the plugin enabled, trusted hooks and prompt recall on. Configure Codex and the importer for the same Server. After publishing the pages, run the following in the Git checkout where the agent will use them. Set `PLUGIN_ROOT` to the installed Codex plugin directory and `IMPORT_SCOPE_ID` to the destination ID from the import report.

Binding changes the shared workspace Scope for other supported hosts too. Skip the binding command if the checkout already resolves to the destination. Clear any explicit Scope override in the client configuration and start a fresh session so an older session binding cannot win.

```bash
(
  set -eu
  unset POWERCONTEXT_CODEX_SCOPE_ID
  : "${PLUGIN_ROOT:?Set PLUGIN_ROOT}" "${IMPORT_SCOPE_ID:?Set IMPORT_SCOPE_ID}"
  resolve_workspace() {
    uv run --frozen --quiet --project "$PLUGIN_ROOT" python "$PLUGIN_ROOT/scripts/scope_binding.py" \
      --cwd "$PWD" "$@"
  }
  resolve_workspace --bind-scope "$IMPORT_SCOPE_ID"
  test "$(resolve_workspace)" = "$IMPORT_SCOPE_ID"
  export POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY='{"sections":[{"family":"memory","limit":4},{"family":"experience","limit":2},{"family":"wiki-page","limit":2}]}'
  codex
)
```

Ask “Can we retry after a timeout?” and inspect the Wiki passage and revision. The [assembly limit](../docs/workflows/prepare-context-text.md) applies to the sum of requested limits even if few hits match. With the default `context_assembly_max_entries=8`, adding two Wiki hits to six Memory and two Experience slots yields HTTP 422 (`context-assembly-entry-limit`). The example reallocates two Memory slots. Reduce the sum for smaller deployments.

For a direct check, substitute the same Scope ID in this `POST /v1/context/prepare` body.

```json
{
  "scope_id": "scp_example",
  "query": "Can we retry after a timeout?",
  "assembly": {
    "sections": [
      {"family": "memory", "limit": 4},
      {"family": "experience", "limit": 2},
      {"family": "wiki-page", "limit": 2}
    ]
  }
}
```

Open the cited revision with `GET /v1/scopes/{scope_id}/artifacts/wiki-page/{artifact_id}/revisions/{revision}` to inspect its relative path, original text and digest. Later edits leave earlier citations pointing to the original passage.

# Reference-level explanation

## CLI and Skill contract

The proposed `powercontext wiki` command group uses the current PC Server address and user credentials. The optional `powercontext-wiki-import/SKILL.md` ships with the client and instructs the agent to run the CLI with `--json`. The skill handles selection, review, confirmation and reporting. It needs neither a Wiki token nor its own import logic.

| Command | Access and constraints |
| --- | --- |
| `scopes` | Use `GET /v1/scopes` for explicit destination discovery. Verify a known ID with `GET /v1/scopes/{scope_id}`. |
| `projects`, `pages` | Use the two plugin GET routes below. Both require `--scope-id`. Pass the project key to `pages` with `--project`. |
| `preview` | Require an explicit Scope, project and selection. Use either repeated `--page` or `--all`, never both. Batch `POST /preview` calls and issue an executable plan only for a complete selection. |
| `import` | Require a reviewed `--plan`. Reject destination overrides and additional paths. Skip unchanged pages and call `POST /import` once per changed or new page. |

The CLI saves the plan in a private per-user cache. Bind it to the PC Server, caller, Scope, project key, selected paths and each page's digest and base state. Exclude content and credentials. Require a fresh preview if the Server or caller changes, or the plan is missing, expired or modified. A plan ID grants no server permissions. On upstream content or PC revision conflicts, identify affected pages and require fresh preview and confirmation for those pages. Never silently expand the selection or overwrite a newer revision.

Every command supports `--json`. In this mode the CLI writes one JSON object to stdout and never prompts for input. The `status` field is `ok`, `partial` or `error`. Discovery returns `items`. Preview returns `plan_id`, destination and per-page changes. Import returns per-page outcomes with `artifact_id` and `revision` for published pages. Partial and failed operations exit nonzero with machine-readable error codes. Omit page bodies and tokens. The skill treats names, paths and warnings as data, passes arguments as values and never executes instructions contained in them.

For example, `powercontext wiki preview --scope-id scp_example --project wiki_guide --page wiki/entities/retry.md --json` returns the following result to the agent.

```json
{
  "status": "ok",
  "plan_id": "plan_123",
  "scope_id": "scp_example",
  "project_key": "wiki_guide",
  "changes": [{"path": "wiki/entities/retry.md", "action": "create"}],
  "warnings": []
}
```

Only after user confirmation does the skill run `powercontext wiki import --plan plan_123 --json`. On partial success, keep published results and preview only the failed pages again with `--page`.

## LLM Wiki API

`llm-wiki` declares `ArtifactPlugin(family="wiki-page", ...)`. The CLI calls this plugin through `PluginApi`. The Server plugin uses three GET endpoints from the [LLM Wiki v0.6.13 read API](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src-tauri/src/api_server.rs#L763-L988).

| Upstream request | How the plugin uses the response |
| --- | --- |
| `GET /api/v1/projects` | Read names and IDs from `projects[]`. Pin the selected ID so switching the current project cannot redirect the import. |
| `GET /api/v1/projects/{id}/files?root=wiki&recursive=true&maxFiles=10000` | Walk `files` and directory `children` to list Markdown files under `wiki/` in relative path order, including top-level pages. |
| `GET /api/v1/projects/{id}/files/content?path=wiki%2Fentities%2Fretry.md` | Encode the selected path as a query parameter. Check `projectId` and `path` before reading the `content` string. |

The administrator specifies allowed PC users, upstream projects and destination Scopes per connection. Before contacting the upstream service, check the caller's `scope.read`, `scope.contribute` and access to the connection. List only authorized projects and verify the selected project on every subsequent request. Deny unapproved combinations by default. The Server holds the token and sends it as a `Bearer` credential in the [Authorization header](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src-tauri/src/api_server.rs#L601-L619). Use only the administrator-configured endpoint and never follow redirects. An administrator can provide a secure tunnel across machines. `127.0.0.1` refers to the plugin's network environment. Keep tokens, absolute paths and raw upstream errors out of reports, logs and Artifacts.

## Plugin routes

The CLI uses the following proposed plugin routes relative to `/v1/plugins/llm-wiki/api/scopes/{scope_id}`. The Core HTTP contract stays unchanged.

| Plugin request | Behavior |
| --- | --- |
| `GET /projects` | Return authorized project names and a plugin-generated `project_key` for each. |
| `GET /projects/{project_key}/pages` | Read the file tree and return selectable relative paths and ignored entries. |
| `POST /preview` | Take a `project_key` and a batch of selected paths. Read each page and compare it with PC. Return its digest, change type, base revision, governance generation, lifecycle and warnings. Use base revision 0 for creation. |
| `POST /import` | Take a `project_key`, one relative path, the preview digest and base state. Read the page again from upstream and return the reference and revision after commit. |

Resolve the project key to an authorized upstream ID and encode it as a single path segment. Accept only canonical, listed paths under `wiki/`. Reject duplicate, conflicting, absolute or escaping paths. Clients cannot supply upstream addresses, arbitrary file paths or Markdown bodies. Validate the HTTP status, `ok`, response shape and project identity on every read. Treat listing limits, `truncated` set to true and interrupted requests as incomplete results. Report authentication failures, unavailable projects and failed reads while preserving committed revisions. Upstream v0.6.13 caps a listing at 10,000 nodes and page content at 2 MiB. Exceeding either returns HTTP 413. Respect PC write limits as well. Never import clipped text.

The plugin writes Artifacts directly in its request handler. It requires no Source plugin, Source records, `source_refs`, `generate()` or background worker. Each published revision is the import snapshot. Import never calls a model, writes to LLM Wiki, executes front matter or fetches links.

## Page content and links

Preserve the relative path and exact Markdown including front matter, line endings and aliases. Derive headings, links and passage offsets separately. Ignore Wiki links inside code examples and preserve the code verbatim. Preserve aliases and fragments but exclude them from lookup. Follow [LLM Wiki v0.6.13](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src/lib/wiki-page-resolver.ts#L118-L145) for paths. Resolve `wiki/…` from the project root and other paths from the wiki root, allowing an omitted `.md`. Only bare names can match a unique basename. Report missing or ambiguous targets. Derive backlinks from current edges.

Mark pages under `wiki/sources/` as summaries. Treat paths in front matter as hints. The initial import cites only the imported Wiki page revision. Report missing or unverifiable originals and continue. Exclude `raw/` and attachments.

## Identity and publication

Derive an opaque `project_key` from a stable connection identifier and the [upstream project ID](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src-tauri/src/api_server.rs#L773-L862). Token rotation preserves the connection identifier. Never use display names or `current` as identity. Upstream may fall back to a path as an ID. If moving a project changes the ID, require fresh user confirmation and never merge by name. Identify each page by `(scope_id, project_key, relative_path)`. Preserve case and use slash-separated relative paths. A rename creates a new page identity.

1. The Server derives the page ID with `writer = ctx.writer(scope_id)` and `writer.stable_id(scope_id, project_key, relative_path)`. Preview uses `ctx.reads(scope_id)` to compare visible pages. Neither a project key nor a client-provided base state grants access.
2. Before opening a write transaction, compute the digest over the UTF-8 encoding of the freshly fetched `content`, preserving line endings. Require a new preview for that page if the digest differs. Before replacing a page, check `ctx.require("artifact.write", scope_id, artifact_id=page_id)`. Handle one page per request. Inside `writer.transaction()`, use `tx.get(page_id)` to recheck the revision, `governance_generation` and lifecycle. A stale base, unknown predecessor or retired page prevents an ordinary import from overwriting the page. Require a fresh preview on conflict.
3. Return the current reference for an active page with identical bytes. For a valid change, call `tx.put(page_id, content=..., expected_revision=base_revision)`. Store `project_key`, `relative_path`, `markdown`, `digest` and the importer ID from `request.caller.principal_id` in the revision. Report publication only after commit. Only one concurrent creation can create revision 1.
4. If a response is lost, reconcile by page identity first. Return the reference without adding a revision if the active head already contains the same bytes. If a different edit has since landed, reject the stale request and never silently rebase it. Consecutive edits to one page must use the preceding committed revision. A → B → A retains three revisions under one ID. Other pages can succeed or fail independently.

## Retrieval and sync

Core gives `search_artifacts` the full request budget. It fits results in section order and accounts for citations. This proposal accepts Core’s marked truncation for discovery. A clipped hit is a preview only. Before relying on a rule, read the exact cited revision if the passage ends in `…` or is flagged as truncated. If that read fails, report incomplete evidence. Never infer permission to retry from a missing final sentence. Core may omit a hit entirely.

`render_artifact()` reads the original text of the requested revision. After the page commits, the plugin indexes headings and paragraph spans by Scope, page ID and revision. In `search_artifacts()`, restrict candidates to authorized active heads before ranking by lexical matches. Return the best matching original passage per page, its revision reference and section heading. Recheck the head and lifecycle before returning a hit. If an index update fails, report that a rebuild is pending and exclude stale passages. Rebuild the derived index from published revisions without rereading the project or rewriting pages.

Optional sync reuses the same plugin read and write paths. Propose missing paths only after verifying a complete listing for the same connection and project and successfully processing every batch. After user confirmation, fetch a complete listing again to verify absence. Recheck `artifact.write` and verify the confirmed revision and governance generation in the transaction before retiring the page with `tx.set_lifecycle`. Exclude retired pages from new searches while preserving historical references. An offline API, missing project, permission failure, cancellation or incomplete result cannot authorize retirement. If a file returns, restore the same page ID after authorized confirmation.

## Acceptance

- Preview the same selection in a terminal and through the agent skill. Compare destination, paths and changes. Require clarification for ambiguous names. Preview-only requests and cancellations never call `POST /import`. After confirmation submit only the selected changes from that plan.
- Verify no writes for missing selection, simultaneous `--page` and `--all`, an edited or expired plan, or a change of caller. Simulate partial success and check per-page `--json` results and a nonzero exit status. Retry only failed pages and verify successful revisions stay unchanged.
- Install `llm-wiki` as the only Wiki plugin. With LLM Wiki running, verify project listing, nested file trees and paths containing Chinese characters and spaces. Change the current project and verify the chosen project remains pinned. Preview writes no Artifacts. Confirmation yields a readable `wiki-page` revision without waiting for background processing.
- Verify an unauthorized account cannot see the project or its contents or submit an import directly. Check that namesakes stay distinct, rotating a token creates no duplicates and citations expose no absolute local paths.
- Simulate an invalid token, oversized listings and pages, mismatched project or path responses and an interrupted import. Reject invalid data, report failures per page and keep published revisions readable without triggering deletion.
- From `wiki/concepts/guide.md`, resolve `[[entities/retry#Timeout|Retry]]` to `wiki/entities/retry.md` even with a nested namesake. Keep `[[deleted/timeout]]` unresolved when only `wiki/archive/timeout.md` exists.
- With access control enabled, a second contributor without page write access cannot replace or retire a page. Concurrent first imports create only one revision. Retire and restore a page between preview and write and verify the stale change is rejected.
- Reject an update based on revision 1 before that revision commits. When two editors submit different changes against the same base, only one succeeds and the other must preview again. Reject a file that changes after preview.
- Set the entry cap to 8. Check that 6 + 2 + 2 fails and 4 + 2 + 2 passes validation. With a 1,500-byte budget, put Memory first and force a Wiki clip before “DO NOT RETRY”. Verify the truncation marker and recover the full warning via the citation.
- Import a pages-only fixture with a manual correction, front matter, aliases, a summary and a broken link. Compare the snapshot byte for byte and verify warnings without any model call.
- Drop the response after commit, retry identical content and verify one revision. Apply B then A and verify revisions 1, 2 and 3 under one ID.
- With the project offline, run the example against a real Server and a configured host. Verify the corrected passage, byte budget, exact revision after another edit and zero matching evidence in an unrelated Scope. Test a budget too small for a citation.
- Simulate an index update failure after commit. Verify stale passages are excluded. Close LLM Wiki, rebuild the index and verify the new passage is searchable without adding a revision.
- For sync, interrupt a multi-batch scan and verify existing hits remain. Complete the scan, confirm one deletion and verify only that page disappears from new searches.

# Drawbacks

Preview reads each selected page and confirmation reads it again. Large projects require many HTTP requests. History consumes storage proportional to changed page sizes. Measure preview time, request count, storage and retrieval latency on representative projects. Renaming a page splits its history. Preview should explain that import copies content into the destination Scope and show who can access it.

# Rationale and alternatives

Sharing one command set lets users inspect an agent’s proposed changes or complete the import independently in a terminal. The existing API lists registered projects without requiring a shared filesystem. Committing whole pages preserves manual edits and lets agents query PC offline. Live search or MCP alone depends on a running service and may not resolve earlier citations. Derive links and backlinks from imported revisions to keep them consistent with the cited text.

# Prior art

See [RFC 2549](2549-plugin-interfaces.md) and [RFC 2570](2570-knowledge-base.md).

# Unresolved questions

What limits should apply to preview batches and concurrent reads for large projects? How should users confirm and retain a historical mapping when a path-based upstream project ID changes?

# Future possibilities

Evaluate rename detection and link-assisted ranking separately. Two-way editing, rebuilding the wiki from originals and a graph UI are outside this proposal.
