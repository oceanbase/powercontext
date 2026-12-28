---
title: "RFC 3501: Import LLM Wiki pages into PowerContext"
description: "Import edited pages into a Scope and cite exact revisions in Prepared Context, with optional read-only sync."
---

- Proposal Name: `llm_wiki`
- Start Date: 2026-12-25
- RFC PR: [oceanbase/powercontext#3501](https://github.com/oceanbase/powercontext/pull/3501)
- Tracking Issue: [oceanbase/powercontext#3409](https://github.com/oceanbase/powercontext/issues/3409)

# Summary

Ship one installable bundle with two plugins. A Source plugin captures compiled Markdown pages from an [LLM Wiki](https://github.com/nashsu/llm_wiki) project. An Artifact plugin publishes searchable `wiki-page` revisions in the selected Scope. Agents receive passages through Prepared Context even when the project is offline. Deliver one-time import first and add opt-in synchronization separately.

# Motivation

A maintainer corrects a retry guide to distinguish connection refusal from a timeout after hand-off. Rebuilding the guide from older documents would lose the correction. When an agent asks whether a timed-out request can be retried, it needs the corrected passage and the revision supporting it. An independent copy of a paragraph in Memory loses its relationship to later page edits.

# Guide-level explanation

1. Install both plugin directories on the Server. For a local project on another device, install the collector on that device too. Choose an authorized runner, an explicit destination Scope, a project root and a stable project key such as `storage-guide`. Show the Scope title and ID before writing. Import leaves workspace bindings unchanged.
2. Preview locally without writes. Show relative paths, new, changed and unchanged counts, ignored files, unresolved links and missing originals. Confirm the selection. If files change after preview, require a new preview for the affected files.
3. Import once. Report accepted snapshots, published pages and failures separately. Retry failed work with the same project key. A second import never infers deletion. The user can close LLM Wiki after publication.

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

The reference opens the cited revision through `GET /v1/scopes/{scope_id}/artifacts/wiki-page/{artifact_id}/revisions/{revision}`. Follow its Source reference to inspect the imported snapshot. A later edit must leave that reference pointing to the original passage.

# Reference-level explanation

## Capture and attribution

The proposed importer uses the [Source plugin](../docs/workflows/source-plugins.md) write path for one-shot runs and scheduled collection for sync. Both use the same parser and snapshot format. Read regular UTF-8 `wiki/**/*.md` files, including top-level pages, in relative path order. Reject symlinks, traversal, invalid encoding and unsupported sizes explicitly. Never truncate, execute front matter, fetch remote links or write into the project. Treat page text as untrusted evidence.

Preserve the relative path and exact Markdown including front matter, line endings and aliases. Derive headings, links and passage offsets separately. Ignore code examples. Preserve aliases and fragments but exclude them from lookup. Follow [LLM Wiki v0.6.13](https://github.com/nashsu/llm_wiki/blob/v0.6.13/src/lib/wiki-page-resolver.ts#L118-L145) for paths. Resolve `wiki/…` from the project root and other paths from the wiki root, allowing an omitted `.md`. Only bare names can match a unique basename. Report missing or ambiguous targets. Derive backlinks from current edges.

Classify `wiki/sources/` pages as summaries. A path in front matter alone cannot establish provenance. Cite an original only if an authorized, separately captured Source resolves to that exact file version. Otherwise cite the page, report the missing original and continue. The default import excludes `raw/` and attachments.

## Identity and replay

Use `(scope_id, project_key, relative_path)` as page identity. Use slash-separated paths relative to the project root, preserve case and reject collisions before import. Moving the checkout keeps identity when the project key is retained. A page rename creates a new identity. Waiting for publication adds latency to consecutive edits on the same page. Serialize imports and sync for each project within a Scope.

Compare the digest of the original bytes with the last accepted snapshot for this page. Skip identical content only for an active head with no pending change. For a change, derive a stable event ID from the page key, predecessor event ID, operation and digest using an unambiguous encoding. Persist pending events before submission. A retry reuses its ID. A → B → A has three distinct events because the predecessor changes. Recover a lost checkpoint by reconciling accepted events with published revisions before resuming.

## Authorization and ordered publication

Route confirmed imports through an authenticated Server plugin handler. Scheduled collectors supply candidates only. Each change requires the same intake check under an authorized principal, including after a change of runner. If sync cannot supply that identity, leave the candidate unpublished.

1. Resolve the page from the Scope, project key and path on the Server. Require `scope.contribute` for creation. For an existing page, including retirement and restoration, also call `ctx.require("artifact.write", scope_id, artifact_id=page_id)` before accepting the change. A matching project key confers no rights. Bind deletion confirmation to the reviewed page revision.
2. In plugin-owned durable storage, atomically reserve one pending change per page against the published head. Pin the principal, page key, base revision (zero for creation), `governance_generation` for an existing page, predecessor, operation, snapshot digest, event ID and expected Source identity. Return the saved result on identical retries. Reject changed payloads and competing writes. Submit the pinned snapshot via `ctx.sources.submit` and record its acknowledgment. After interruption, resume the same reservation with the same Source identity.
3. Wait for E1 to be durably accepted **and published** before submitting E2 for the same page. Reject unknown predecessors at intake before submitting a Source. Keep later edits in the importer’s durable queue. A lost acknowledgment requires checking the accepted record and published head before retrying.

In `generate`, the [Artifact plugin](../docs/develop/plugins.md) verifies the current Source reference and recomputed digest against the trusted reservation, including the page and operation. A caller-supplied authorization flag has no effect. In the writer transaction, recheck the predecessor, revision, `governance_generation` and lifecycle. Retirement and restoration can leave the content revision unchanged. Use `writer.stable_id` for the page and `tx.put` with the pinned `expected_revision`, event ID, exact Markdown, path and current-window `source_refs`. Apply confirmed lifecycle changes with `tx.set_lifecycle`. Reconcile the reservation with the committed event and lifecycle before releasing it. Replays of completed events have no effect.

If an unverified Source or a conflicting predecessor reaches a worker, record a durable rejection for that delivery, preserve the published page and finish the window so other pages can progress. Only update a matching reservation. A later window cannot cite the skipped Source. Recover by reconciling the page head, publishing any missing predecessor first and submitting the retained snapshot through fresh authorization with a new Source delivery identity. Keep the logical event ID if the predecessor, operation and bytes are unchanged. Link the replacement delivery to the rejection in the import report. If the snapshot is missing, report the gap and require a new import. Never invent revisions.

## Retrieval and sync

Core gives `search_artifacts` the full request budget. It fits results in section order and accounts for citations. This proposal accepts Core’s marked truncation for discovery. A clipped hit is a preview only. Before relying on a rule, read the exact cited revision if the passage ends in `…` or is flagged as truncated. If that read fails, report incomplete evidence. Never infer permission to retry from a missing final sentence. Core may omit a hit entirely.

Index headings and paragraph spans by Scope, page ID and revision. In `search_artifacts`, restrict candidates to authorized current pages before ranking by lexical matches. Return the best matching original passage per page with its revision and section heading. Check the head and lifecycle before returning a hit. Rebuild the index from published revisions without rereading the project.

For opt-in sync, stage a manifest across all batches. Only a complete scan of the expected root with all batches acknowledged may propose removals. Require explicit confirmation of missing paths and recheck absence before emitting deletion events. Retire confirmed pages from new searches while retaining revision reads. A missing root, permission failure, cancellation or partial batch cannot authorize deletion. On reappearance, restore the same page ID with a new event.

## Acceptance

- From `wiki/concepts/guide.md`, resolve `[[entities/retry#Timeout|Retry]]` to `wiki/entities/retry.md` even with a nested namesake. Keep `[[deleted/timeout]]` unresolved when only `wiki/archive/timeout.md` exists.
- With access control enabled, a second contributor without page write access must fail to replace or retire the page, including via direct Source submission. Race two first imports and verify only one wins. Retire and restore a page between intake and publication and verify that the stale reservation fails.
- With one Source per window, reject E2 before E1 at intake. Inject an unmatched E2 via the public Source API. Verify the next window progresses, then publish E1 and a fresh authorized E2. Verify exactly two revisions with their own Source references.
- Set the entry cap to 8. Check that 6 + 2 + 2 fails and 4 + 2 + 2 passes validation. With a 1,500-byte budget, put Memory first and force a Wiki clip before “DO NOT RETRY”. Verify the truncation marker and recover the full warning via the citation.
- Import a pages-only fixture with a manual correction, front matter, aliases, a summary and a broken link. Compare the snapshot byte for byte and verify warnings without any model call.
- Replay an unchanged import and interrupt after acceptance but before checkpointing. Verify one revision. Apply B then A and verify revisions 1, 2 and 3 under one ID.
- With the project offline, run the example against a real Server and a configured host. Verify the corrected passage, byte budget, exact revision after another edit and zero matching evidence in an unrelated Scope. Test a budget too small for a citation.
- For sync, interrupt a multi-batch scan and verify existing hits remain. Complete the scan, confirm one deletion and verify only that page disappears from new searches.

# Drawbacks

Full scans read all selected bytes. History consumes storage proportional to changed page sizes. Measure scan time, retained bytes and prepare latency on representative projects. Path identity splits history on rename. Read-only import still copies content into the destination Scope, so preview must make the access boundary visible.

# Rationale and alternatives

Generic Markdown ingestion needs extra rules for aliases and source summaries. A separate MCP lookup requires another agent action and a live service. Rebuilding from raw files cannot recover all manual edits.

# Prior art

See [RFC 2617](2617-source-plugins.md), [RFC 2549](2549-plugin-interfaces.md) and [RFC 2570](2570-knowledge-base.md).

# Unresolved questions

How long should the deployment retain rejected deliveries and recoverable snapshots after reconciliation? Which runner deployments can provide an authenticated principal for scheduled replacements?

# Future possibilities

Evaluate rename detection and link-assisted ranking separately. Two-way editing, rebuilding the wiki from originals and a graph UI are outside this proposal.
