---
title: "RFC 3501: Import LLM Wiki pages into PowerContext"
description: "Import LLM Wiki pages directly into a Scope with one Artifact plugin and cite exact revisions in Prepared Context, with optional read-only sync."
---

- Proposal Name: `llm_wiki`
- Start Date: 2026-12-25
- RFC PR: [oceanbase/powercontext#3501](https://github.com/oceanbase/powercontext/pull/3501)
- Tracking Issue: [oceanbase/powercontext#3409](https://github.com/oceanbase/powercontext/issues/3409)

# Summary

Install one [Artifact plugin](../docs/develop/plugins.md) on the PowerContext Server. The user selects an [LLM Wiki](https://github.com/nashsu/llm_wiki) project directory and a destination Scope in the plugin UI. The plugin writes Markdown pages under `wiki/` directly as searchable `wiki-page` revisions. Prepared Context can return passages and exact revision references after LLM Wiki closes or the directory goes offline. The first release supports one-time import and manual re-import. Optional sync can reuse the same write path later.

# Motivation

A maintainer corrects a retry guide in LLM Wiki to distinguish connection refusal from a timeout after hand-off. Rebuilding the guide from older documents would lose the correction. When an agent asks whether a timed-out request can be retried, it needs the corrected passage and the revision supporting it. An independent copy of a paragraph in Memory loses its relationship to later page edits.

# Guide-level explanation

1. Install the `llm-wiki` plugin on the Server and open its Dashboard import page. Choose the LLM Wiki project root containing `wiki/`, a destination Scope and a stable project key such as `gateway-guide`. Show the Scope title and ID. The directory can reside on the user's device. Import requires no local collector or code repository.
2. Scan and preview locally. Send only the relative paths and digests needed for comparison to the plugin. Keep the page text local. Show new, changed and unchanged pages, ignored files, broken or ambiguous links and missing originals. Preview makes no writes. After confirmation, submit only selected changes. Repeat preview for files that change.
3. Report published page IDs and revisions, unchanged pages, conflicts and failure reasons. Retry failed pages individually. Reuse the project key on re-import. Missing or unselected paths never imply deletion. Import leaves agent workspace bindings unchanged.

For example, importing `wiki/entities/retry.md` creates revision 1. Edit the “Timeout” section and import again. The page keeps its ID and advances to revision 2. The next query can find the new passage while earlier citations still open revision 1.

```text
LLM Wiki directory → plugin UI → preview and confirm → tx.put() → wiki-page revision
Agent query → Prepared Context calls search_artifacts() → passage and revision reference
```

## Prepared Context

Use [Codex](../docs/integrations/codex.md) with the plugin enabled, trusted hooks and prompt recall on. Configure Codex and the importer for the same Server. After publishing the pages, run the following in the Git checkout where the agent will use them. Set `PLUGIN_ROOT` to the installed Codex plugin directory and `IMPORT_SCOPE_ID` to the destination ID from the import report.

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

## Direct import

The `llm-wiki` plugin declares `ArtifactPlugin(family="wiki-page", ...)`. It uses `PluginPages` for directory selection and preview and `PluginApi` for two authenticated routes. These proposed plugin routes are relative to `/v1/plugins/llm-wiki/api`. The Core HTTP contract stays unchanged.

| Request | Input | Result |
| --- | --- | --- |
| `POST /scopes/{scope_id}/preview` | `project_key` and a batch of relative paths and digests of the original bytes | Per-page change type, base revision, governance generation and lifecycle, with base revision 0 for creation |
| `POST /scopes/{scope_id}/import` | Project key, one relative path, complete Markdown, digest and the base state from preview | Page reference and revision after commit, or an unchanged, conflict or failure result |

The import UI reads regular UTF-8 files matching `wiki/**/*.md`, including top-level pages, in relative path order. Read only the selected directory and never follow symlinks. The Server receives relative paths and data and never opens a server file using a client-supplied path. Validate paths, encoding and size limits on both sides. Reject absolute paths, traversal, invalid encoding and oversized pages. Never truncate, execute front matter, fetch remote links or write into the project. Treat page text as untrusted evidence.

The plugin writes Artifacts directly in the request handler. It requires no Source plugin, Source records, `source_refs`, `on_sources`, schedule, `generate()` or background worker. Each published revision is itself the readable import snapshot.

## Page content and links

Preserve the relative path and exact Markdown including front matter, line endings and aliases. Derive headings, links and passage offsets separately. Ignore Wiki links inside code examples and preserve the code verbatim. Preserve aliases and fragments but exclude them from lookup. Follow [LLM Wiki v0.6.13](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src/lib/wiki-page-resolver.ts#L118-L145) for paths. Resolve `wiki/…` from the project root and other paths from the wiki root, allowing an omitted `.md`. Only bare names can match a unique basename. Report missing or ambiguous targets. Derive backlinks from current edges.

Mark pages under `wiki/sources/` as summaries. Treat paths in front matter as hints. The initial import cites only the imported Wiki page revision. Report missing or unverifiable originals and continue. Exclude `raw/` and attachments.

## Identity and publication

Identify a page by `(scope_id, project_key, relative_path)`. Preserve case in slash-separated paths relative to the project root and reject duplicate or conflicting paths during preview. Moving the directory preserves identity when the project key stays the same. A rename creates a new identity. The selected directory is independent of the workspace where an agent reads the pages.

1. Both routes check `scope.contribute` and `scope.read` for the current caller. The Server derives the page ID with `writer = ctx.writer(scope_id)` and `writer.stable_id(scope_id, project_key, relative_path)`. Preview uses `ctx.reads(scope_id)` to compare only visible pages. Neither a project key nor a client-provided base state grants access.
2. Recompute the digest of the submitted Markdown bytes and reject a mismatch with the preview digest. Before replacing a page, check `ctx.require("artifact.write", scope_id, artifact_id=page_id)`. Handle one page per request. Inside `writer.transaction()`, use `tx.get(page_id)` to recheck the revision, `governance_generation` and lifecycle. A stale base, unknown predecessor or retired page prevents an ordinary import from overwriting the page. Require a fresh preview on conflict.
3. Return the current reference for an active page with identical bytes. For a valid change, call `tx.put(page_id, content=..., expected_revision=base_revision)`. Store `project_key`, `relative_path`, `markdown`, `digest` and the importer ID from `request.caller.principal_id` in the revision. Report publication only after commit. Only one concurrent creation can create revision 1.
4. If a response is lost, reconcile by page identity first. Return the reference without adding a revision if the active head already contains the same bytes. If a different edit has since landed, reject the stale request and never silently rebase it. Consecutive edits to one page must use the preceding committed revision. A → B → A retains three revisions under one ID. Other pages can succeed or fail independently.

## Retrieval and sync

Core gives `search_artifacts` the full request budget. It fits results in section order and accounts for citations. This proposal accepts Core’s marked truncation for discovery. A clipped hit is a preview only. Before relying on a rule, read the exact cited revision if the passage ends in `…` or is flagged as truncated. If that read fails, report incomplete evidence. Never infer permission to retry from a missing final sentence. Core may omit a hit entirely.

`render_artifact()` reads the original text of the requested revision. After the page commits, the plugin indexes headings and paragraph spans by Scope, page ID and revision. In `search_artifacts()`, restrict candidates to authorized active heads before ranking by lexical matches. Return the best matching original passage per page, its revision reference and section heading. Recheck the head and lifecycle before returning a hit. If an index update fails, report that a rebuild is pending and exclude stale passages. Rebuild the derived index from published revisions without rereading the project or rewriting pages.

Optional sync uses the same plugin and permission checks. Propose missing paths only after verifying the project root, completing a full scan and successfully processing every batch. After user confirmation, recheck absence and verify the confirmed revision, governance generation and `artifact.write` permission in the transaction before retiring the page with `tx.set_lifecycle`. Exclude retired pages from new searches while preserving historical references. A missing root, permission failure, cancellation or partial scan cannot authorize retirement. If a file returns, restore the same page ID after authorized confirmation.

## Acceptance

- From `wiki/concepts/guide.md`, resolve `[[entities/retry#Timeout|Retry]]` to `wiki/entities/retry.md` even with a nested namesake. Keep `[[deleted/timeout]]` unresolved when only `wiki/archive/timeout.md` exists.
- Install `llm-wiki` as the only Wiki plugin. Select an LLM Wiki directory independent of any code repository. Verify preview makes no writes and a confirmed import yields a readable `wiki-page` revision without waiting for background processing. History requires no Source references.
- With access control enabled, a second contributor without page write access cannot replace or retire a page. Concurrent first imports create only one revision. Retire and restore a page between preview and write and verify the stale change is rejected.
- Reject an update based on revision 1 before that revision commits. When two editors submit different changes against the same base, only one succeeds and the other must preview again. Reject a file that changes after preview.
- Set the entry cap to 8. Check that 6 + 2 + 2 fails and 4 + 2 + 2 passes validation. With a 1,500-byte budget, put Memory first and force a Wiki clip before “DO NOT RETRY”. Verify the truncation marker and recover the full warning via the citation.
- Import a pages-only fixture with a manual correction, front matter, aliases, a summary and a broken link. Compare the snapshot byte for byte and verify warnings without any model call.
- Drop the response after commit, retry identical content and verify one revision. Apply B then A and verify revisions 1, 2 and 3 under one ID.
- With the project offline, run the example against a real Server and a configured host. Verify the corrected passage, byte budget, exact revision after another edit and zero matching evidence in an unrelated Scope. Test a budget too small for a citation.
- Simulate an index update failure after commit. Verify stale passages are excluded. Disconnect the project, rebuild the index and verify the new passage is searchable without adding a revision.
- For sync, interrupt a multi-batch scan and verify existing hits remain. Complete the scan, confirm one deletion and verify only that page disappears from new searches.

# Drawbacks

Full scans read all selected bytes. History consumes storage proportional to changed page sizes. Measure scan time, retained bytes and prepare latency on representative projects. Path identity splits history on rename. Read-only import still copies content into the destination Scope, so preview must make the access boundary visible.

# Rationale and alternatives

Each page already contains the text to cite. Direct writes give each committed change a readable revision without asynchronous delivery or cross-window replay. Generic Markdown ingestion needs extra rules for aliases and source summaries. A separate MCP lookup requires another agent action and a live service. Rebuilding from raw files cannot recover all manual edits.

# Prior art

See [RFC 2549](2549-plugin-interfaces.md) and [RFC 2570](2570-knowledge-base.md).

# Unresolved questions

How should directory selection be verified across hosts? What preview batch sizes and per-page limits work for large wikis?

# Future possibilities

Evaluate rename detection and link-assisted ranking separately. Two-way editing, rebuilding the wiki from originals and a graph UI are outside this proposal.
