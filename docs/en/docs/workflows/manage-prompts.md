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

A deployment may define complete system prompts through the server `system_prompts` setting. Each entry has a
`version` and text per Prompt key. A Scope can only reference a configured identifier; Prompt writes cannot submit or
override the prompt body. Bindings use `system_prompt_id` in `powercontext.prompt.v2` content. Without a binding the
existing built-in behavior is unchanged, and `powercontext.prompt.v1` content remains valid but cannot bind.
A new or changed identifier that is not configured for the current Prompt key is rejected with
`422 / unknown_system_prompt_id`. If the deployment later removes a bound identifier, resolution falls back to
built-in instructions and logs an error. Guidance edits can still save and preserve that binding. Operations using an
application-supplied generator reject new bindings with `422 / prompt_customization_unavailable`.

When bound, Auto uses the deployment text as the complete system prompt. Custom appends Scope instructions and
demonstrations after that text and cannot replace or bypass it. Output schemas, tools, permissions, content admission,
and reconcile policy remain unchanged. Saving instructions or demonstrations in the Dashboard preserves the current
binding instead of changing or clearing it. In enforced mode, first binding, changing, and clearing `system_prompt_id`
require `SERVER_ADMIN`; ordinary guidance edits that keep the binding unchanged retain the existing `scope.admin`
authority. `disabled` mode keeps the single-machine trust model. Deployment configuration is applied at startup and is
not hot-reloaded. Dashboard saves without a binding use `powercontext.prompt.v1` so older readers can still read those
revisions. A revision saved with a binding uses v2 and requires a v2-aware reader. The Prompt configuration response includes the saved binding ID. When Auto uses a deployment
prompt, `effective` is null and the Dashboard shows the deployment source. The deployment text stays on the server.

## Topic Memory content requirements

Topic Memory's built-in stage instructions use version `v2`. Auto and custom generation must produce concrete
business content supported by supplied material, preserve still-valid history on updates, and keep opaque IDs in
routing fields. Counts are upper bounds, not quotas. Probe/global may return empty results and evolve may return
`proposal: null`; temporary and reduction stages retain their existing non-empty evidence-preservation contracts.

Custom demonstrations that teach recognizable placeholder or coordination-only output are rejected with
`prompt_definition_incompatible`, including when an existing custom revision is resolved for inference. Stored Prompt
revisions remain unchanged. A custom Prompt cannot disable runtime content admission. Instruction-only custom
Prompts remain supported, but their generated output passes the same admission checks as Auto output.
