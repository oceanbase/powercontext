---
title: Manage Prompts
description: Customize operation instructions, review demonstrations, and restore Prompt revisions in one Scope.
---

# Manage Prompts

Prompt customization is available on current `master`. It changes operation guidance within one Scope; it cannot
change output schemas, tool availability, or permissions. Captured user prompts are [Source evidence](sources.md),
which is a separate workflow.

`profile.generate` customizes Profile generation during automatic or manual flushes. Custom content affects only
future processing windows; evidence boundaries, person attribution, sensitive-attribute safeguards, and the output
contract remain fixed by the server.

`atomic_memory.reconcile` customizes how an extracted Memory candidate is compared with related memories and earlier
candidates from the same window. When `atomic_memory.extract` and `atomic_memory.reconcile` both use Auto, an earlier
candidate is compared only when it meets the related-memory threshold that selects published memories, and a candidate
with nothing to compare is kept as extracted without a reconciliation request. When either Prompt is Custom, every
candidate is reconciled against all earlier candidates of its window. Extraction decides which facts are worth keeping.
Built-in reconciliation can also drop a candidate it judges unworthy, but only while comparing it, so a candidate with
no related memory or related earlier candidate does not get that second check.

## Edit and verify

1. Read current configuration, built-in instructions, and operation status through
   `GET /v1/scopes/{scope_id}/prompts/{prompt_key}`. Disabled operations remain readable; saving configuration does not
   enable them. Externally managed components may not expose built-in instructions.
2. Set Custom instructions and complete JSON input/output demonstrations using the Prompt content contract.
   Inspect generated demonstrations before saving them.
3. Create or conditionally replace the Prompt through the Artifact API. A successful save creates an immutable Revision.
   Read the current head again and reconcile edits if a version conflict occurs.
4. Run the intended operation and inspect its output. Saving a Prompt does not reprocess historical Sources or rerun operations.

Save Auto mode to use the current deployment's built-in guidance. Restore historical content as a new Revision,
preserving intervening history; restoring Auto uses current built-in instructions. The Dashboard `/dashboard/prompts`
page includes an editor for `profile.generate`, accessible from **Profile → Generation prompt**: select the Scope,
view Auto/Custom mode, effective instructions, built-in defaults, capability status, and any saved revision; switch to
Custom starting from built-in defaults; save a new Revision. Saving does not call inference, enable generation, or
reprocess historical Sources. Write access requires current `scope.admin` in enforced mode; `disabled` mode allows
reads and writes without enforcement. Saving Custom instructions requires the `supported` capability; a `disabled`
capability stays readable without Custom writes (existing Custom configurations can still return to Auto), and an
externally managed Prompt without instructions is shown as unavailable. Editing instructions preserves existing
demonstrations. Creation conflicts (`409`) and revision conflicts (`412`) preserve the draft and
target the latest revision ETag for reconciliation. Returning to Auto explicitly saves empty `instructions` and
`demonstrations` to use deployed defaults. Revision history is immutable; prior content can be restored as a new
Revision. Other Prompt keys remain read-only in the Dashboard.

In enforced mode, creation, replacement, switching to Auto, and restoration require current `scope.admin` authority.
Owning a Prompt Artifact does not permit changes after that Scope role is revoked.

To reuse instructions in another Scope, create or replace its Prompt using a registered `prompt_key`.
Generic Artifact publication rejects Prompts with `422 / artifact_publication_unsupported` and leaves the target Scope unchanged.

For applications, read effective configuration through `GET /v1/scopes/{scope_id}/prompts/{prompt_key}` and use the
[Artifact API](artifacts.md) with conditional writes to save revisions. See the [HTTP API](../develop/http-api.md)
for supported keys, request shapes, and demonstration generation.

## Deployment system prompts

Set this variable in the Server environment before startup. The two entries below can be bound to different Scopes
for the same operation:

```bash
export POWERCONTEXT_SERVER_SYSTEM_PROMPTS='{"personal":{"version":1,"keys":{"profile.generate":"Summarize durable preferences evidenced by these sources."}},"group":{"version":1,"keys":{"profile.generate":"Summarize shared working agreements evidenced by these sources."}}}'
```

Configure named, versioned entries in the Server's `system_prompts` setting. Each entry can supply default guidance for
every registered customizable Prompt key: Atomic Memory extraction and reconciliation, Topic Memory stages, Profile
generation, Memory extraction and reranking, Experience incubation and generation, Skill generation, and Handoff
generation. Built-in operations use Server-owned invariants followed by the selected default guidance. Custom
instructions and demonstrations follow that base. A configured entry can omit a key to keep that operation's ordinary
behavior.

The legacy `memory.extract` key is accepted in an entry, but the standard Server does not wire that generator.
Assigning the entry does not enable it: the Prompt read view still reports `disabled` /
`provider_not_configured` without an effective entry ID. The Server’s Atomic Memory processor uses
`atomic_memory.extract` and `atomic_memory.reconcile`; configure those keys to guide that processing.

When deployment guidance is used for `handoff.generate`, the Handoff records the entry ID and version selected at
generation time, including when a Custom Prompt is applied. Upgrade clients and integrations to versions that
accept these fields before assigning Handoff guidance. Older clients with strict response validation, including the
v1.6.3 Python client, can reject the new fields in finalize or continue responses.

A Server administrator can read the Scope assignment with `GET /v1/scopes/{scope_id}/prompt-assignment`. Send a
`PUT` to the same path with `{"entry_id":"personal","expected_revision":0}` for the first assignment. Use the returned
revision for later writes. Set `entry_id` to null to clear the assignment. Both routes require `server.admin` in enforced
mode. A stale revision returns `409 / system_prompt_assignment_conflict`.

Scope Prompt edits, reviews and rollbacks keep using `powercontext.prompt.v1`. The assignment has its own history.
If an assigned entry is removed from deployment configuration, covered inference fails before model dispatch with
`system_prompt_entry_missing`. With reranking enabled, Memory search (`/v1/memory/search` and
`/v1/atomic-memory/search`) and context preparation (`/v1/context/prepare`) can also return `503` with this code,
even if the missing entry never configured `memory.rerank`. Restore the entry or clear the assignment to resume
inference. The Prompt read view and
traces expose the effective entry ID and version. Deployment guidance text stays on the Server.

## Topic Memory content requirements

Topic Memory's built-in stage instructions use version `v2`. Auto and custom generation must produce concrete
business content supported by supplied material, preserve still-valid history on updates, and keep opaque IDs in
routing fields. Counts are upper bounds, not quotas. Probe/global may return empty results and evolve may return
`proposal: null`; temporary and reduction stages retain their existing non-empty evidence-preservation contracts.

Custom demonstrations that teach recognizable placeholder or coordination-only output are rejected with
`prompt_definition_incompatible`, including when an existing custom revision is resolved for inference. Stored Prompt
revisions remain unchanged. A custom Prompt cannot disable runtime content admission. Instruction-only custom
Prompts remain supported, but their generated output passes the same admission checks as Auto output.
