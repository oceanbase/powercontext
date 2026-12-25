---
title: "RFC 0000: Import LLM Wiki pages into PowerContext"
description: "Import edited pages into a Scope and cite exact revisions in Prepared Context, with optional read-only sync."
---

- Proposal Name: `llm_wiki`
- Start Date: 2026-12-25
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)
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

Append the family to the host’s existing sections. For example, a host with a Memory section could send this body to `POST /v1/context/prepare` after substituting the actual Scope ID. Keep the existing section order and reserve enough request budget for a page passage.

```json
{
  "scope_id": "scp_example",
  "query": "Can we retry after a timeout?",
  "assembly": {
    "sections": [
      {"family": "memory", "limit": 4},
      {"family": "wiki-page", "limit": 2}
    ]
  }
}
```

The reference opens the cited revision through `GET /v1/scopes/{scope_id}/artifacts/wiki-page/{artifact_id}/revisions/{revision}`. Follow its Source reference to inspect the imported snapshot. A later edit must leave that reference pointing to the original passage.

# Reference-level explanation

## Capture and attribution

The proposed importer uses the [Source plugin](../docs/workflows/source-plugins.md) write path for one-shot runs and scheduled collection for sync. Both use the same parser and snapshot format. Read regular UTF-8 `wiki/**/*.md` files, including top-level pages, in relative path order. Reject symlinks, traversal, invalid encoding and unsupported sizes explicitly. Never truncate, execute front matter, fetch remote links or write into the project. Treat page text as untrusted evidence.

Preserve the relative path and exact Markdown including front matter, line endings and aliases. Derive headings, links and passage offsets separately. Resolve `[[page|alias]]` against the referring directory, then the wiki root, then a unique basename. Preserve fragments and report ambiguous or missing targets. Ignore examples inside code. Derive backlinks from current edges so a changed target does not rewrite its neighbors.

Classify `wiki/sources/` pages as summaries. A path in front matter alone cannot establish provenance. Cite an original only if an authorized, separately captured Source resolves to that exact file version. Otherwise cite the page, report the missing original and continue. The default import excludes `raw/` and attachments.

## Identity and replay

Use `(scope_id, project_key, relative_path)` as page identity. Use slash-separated paths relative to the project root, preserve case and reject collisions before import. Moving the checkout keeps identity when the project key is retained. A page rename creates a new identity. Serialize imports and sync for each project within a Scope.

Compare the digest of the original bytes with the last accepted snapshot for this page. Skip an identical head. For a change, derive a stable event ID from the page key, predecessor event ID, operation and digest using an unambiguous encoding. Persist pending events before submission. A retry reuses its ID. A → B → A has three distinct events because the predecessor changes. Reconstruct a lost checkpoint from accepted events before resuming.

The [Artifact plugin](../docs/develop/plugins.md) consumes a versioned projection of these events. In `generate`, derive a stable page ID with `writer.stable_id`, check the predecessor and commit `tx.put` with the event ID, original text, path and `source_refs`. Ignore already applied events and defer gaps. Advance publication only after commit. The importer must demonstrate ordered recovery across batches before enabling sync.

## Retrieval and sync

Index headings and paragraph spans by Scope, page ID and revision. In `search_artifacts`, restrict candidates to authorized current pages before ranking by lexical matches. Return the best matching original passage per page with its revision and section heading. Check the head and lifecycle before returning a hit. Respect section limits and the remaining byte budget including citations. Omit a hit if no supported passage fits. Rebuild the index from published revisions without rereading the project.

For opt-in sync, stage a manifest across all batches. Only a complete scan of the expected root with all batches acknowledged may propose removals. Require explicit confirmation of missing paths and recheck absence before emitting deletion events. Retire confirmed pages from new searches while retaining revision reads. A missing root, permission failure, cancellation or partial batch cannot authorize deletion. On reappearance, restore the same page ID with a new event.

## Acceptance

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

Which supported host should ship the first tested section configuration? Can the runner recover predecessor state from accepted Sources within current checkpoint limits, or does sync need a plugin-owned manifest store?

# Future possibilities

Evaluate rename detection and link-assisted ranking separately. Two-way editing, rebuilding the wiki from originals and a graph UI are outside this proposal.
