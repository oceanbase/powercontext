---
title: Generate and review Scope profiles
description: Generate Scope profiles from Source evidence, review proposed changes, edit current content, and restore prior revisions.
---

# Generate and review Scope profiles

A Profile holds a Markdown summary of one Scope's evidence. Personal scopes can also store structured attributes with per-field evidence.
User scopes typically describe one person; group scopes retain speaker attribution.
Each Scope has one singleton: `family=profile, artifact_id=profile`.

Profile is a separate Artifact family in the context-management overview: Sources provide evidence, policy and background
processing decide whether to generate it, and review or manual replacement commits a new immutable Revision. See
[Context management architecture and responsibilities](architecture.md) for the component and governance boundaries.

## Subject Source writes

Supply your business user ID as `subject_key`; `subject_type` defaults to and currently only supports `user`:

```http
POST /v1/scopes/S_GROUP/subject-sources

{"subject_key":"U1","content":{"speaker":"U1","text":"I prefer concise Chinese answers."}}
```

The existing Scope Binding key `subject/user/U1` resolves an ordinary Scope.
If absent, the operation creates a parentless Scope and enables automatic Profile generation.
Alternatively, provide an existing `subject_scope_id`. An explicit ID inconsistent with an existing binding returns 409;
identical business and subject scopes return 422.

The response contains two Sources with the same source_id, content, and digest, different scope_id values, and
independent journal positions. Scope creation, binding, access bootstrap, policy, and both Sources commit together.
Existing Source APIs remain single-scope writes. A new HTTP retry creates a new Source pair; there is no request
idempotency or cross-Scope deletion cascade.

Both actual scopes require contribution permission. Creating a binding additionally requires server.admin;
a newly created Scope grants scope.contributor to the authenticated Principal. This does not grant access to an
existing Scope. subject_key is not an authenticated Principal. Existing rebind/unbind operations do not migrate
history; multiple subjects bound to one Scope mix their evidence.

## Enable structured attributes for a personal Scope

Suppose an application needs a customer's budget and preferred contact method. Add the following line to the Server's `.env` and start it. Write conversations through `subject-sources` and save the returned `subject_scope_id`. The examples use `S_U1`.

```bash
POWERCONTEXT_SERVER_RUNTIME_PROFILE_DEFAULT_POLICY='{"enabled":true,"attributes":{"budget":{"description":"Explicit budget in CNY","type":"integer"},"channel":{"description":"Preferred contact method","type":"enum","values":["sms","phone"]}},"lock_on_set":true,"on_invalid_output":"block"}'
```

- `enabled` defaults to `false`. When enabled, newly created subject scopes follow the deployment definitions. Existing policies stay in text mode. The first opt-in checks subject bindings. Multiple subjects or a later mismatched subject write return 409 and roll back the operation.
- GET `/v1/scopes/S_U1/profile-policy` returns the version. With version 1, the PUT below selects deployment fields and requires review. Omitting `attributes` keeps the existing selection and defaults to off on manual policy creation. Pass `false` to pause structured processing for this person, a non-empty field map to replace all deployment fields, or `true` to follow deployment defaults again.
- Deployment `attributes` defaults to `true` and selects `name`, `occupation`, `location`, `language`, `interests` and `communication_preference`. Use ASCII identifiers. A non-empty description string defines a string field. Types include `string`, `integer`, `number`, `boolean` and `enum`. An enum requires distinct, non-empty string options. Definitions use model context, so select only the fields the application needs.

```http
PUT /v1/scopes/S_U1/profile-policy
Content-Type: application/json

{"generation_enabled":true,"activation_mode":"review_required","expected_version":1,"attributes":true}
```

### Read and correct values

POST `/v1/profile/flush` with `{"scope_id":"S_U1"}`. After publication or approval, GET `/v1/scopes/S_U1/artifacts/profile/profile`. Read current values from `content.attributes`. Inspect `content.attribute_details` for origin, lock state, timestamps and evidence in that Scope. `content.content` is a conversation summary. Direct edits preserve the summary. Never infer missing or withdrawn values from it. Prepared context includes only the summary when explicitly selected.

With revision 1, correct the budget and add a membership tier. New evidence can update the budget. The tier defaults to locked. This publishes immediately without model calls or consuming a conversation window. Omit `If-Match` for initial creation.

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json
If-Match: "revision:1"

{"set":{"budget":400000,"tier":"gold"},"unlock":["budget"],"idempotency_key":"correction-42"}
```

- Creation requires `scope.contribute`, updates require `artifact.write` and reading the result requires `artifact.read`. The response includes the revision and `ETag`. An exact retry by the same caller in the same Scope replays the original revision even after later updates. Reuse with different operations or a different precondition returns 409. A stale `If-Match` on a new request returns 412.
- `set` can add scalar values outside the configured fields. With `lock_on_set=false`, new values default to unlocked and existing locks are preserved. Explicit `lock` and `unlock` take precedence. A lock-only edit retains the value, timestamp and evidence. `{"remove":["budget"]}` withdraws and locks the value. `{"unlock":["budget"]}` permits future extraction while keeping the withdrawal.
- Unlocking or changing a value that ends up unlocked records the current journal high watermark. Pending messages already stored cannot update that key. The model can change configured, unlocked fields using only later arrivals for each key. External values and receipts stay out of model input. Deduplicate upstream because each redelivery gets a new position.
- `on_invalid_output=block` retains the window after invalid model output. `skip` consumes only the material actually sent, logs a redacted WARN and returns `noop` without partial publication. Unauthorized changes, forged evidence, timeouts, context limits and transport failures still block. Pausing after v2 publication makes `flush` return `disabled` and new PATCH requests return 409. History remains readable.

### Switch configuration across instances

`server run` selects one complete JSON object from the process variable, selected environment file or product defaults, in that order. Sources never merge. The standalone SDK accepts `RuntimeConfig.profile_default_policy` explicitly. Sharing a database does not synchronize this startup setting.

Pause writes, manual triggers and dispatch. Drain old tasks. Run `powercontext config profile-fingerprint` in the actual launch environment of each API, background and standby instance. Match `--env-file PATH` or `--no-env-file` where applicable. Use `--file-only` for services that treat their file as authoritative. Compare results before starting any new process. Once they match, restart all instances, recreate workers and resume traffic. The fingerprint covers field definitions, enablement, default locking and invalid-output handling. Roll back by restoring the same prior configuration and restarting all instances.

## Policy and generation

Reusing a Scope does not implicitly change its policy. GET `/v1/scopes/{scope_id}/profile-policy` returns 404 if absent.
Create with expected_version=0; updates require the current version and retain any pending Candidate:

```http
PUT /v1/scopes/S_GROUP/profile-policy

{"generation_enabled":true,"activation_mode":"review_required","expected_version":0}
```

The default activation mode is automatic. Background scheduling is independently opt-in; configuring a generation
model alone does not enable it. When enabled, it runs at 02:00 Asia/Shanghai daily, with an immediate startup
catch-up scan. Configure a generation model and enable scheduling with:

```bash
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_SCHEDULE_ENABLED=true
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_CRON="0 2 * * *"
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_TIMEZONE="Asia/Shanghai"
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_WORKERS=4
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_SOURCES_PER_WINDOW=32
```

Automatic cron admission requires a Scope policy with `generation_enabled=true`. Scopes with no policy or a
disabled policy retain their Sources without creating automatic requests or starting Workers. Enabling the policy
makes that existing input eligible for a later cron fire. Already accepted explicit requests retain their authorization
and completion semantics.

Enforced deployments use the existing `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID` service identity,
which must have contribution access and write access to existing Profile Artifacts. Local static-administrator
deployments can reuse their existing background identity.

POST `/v1/profile/flush` with `{"scope_id":"S_GROUP"}` processes one bounded window even when scheduling is disabled.
Manual Flush uses the caller's permissions and does not require a background principal. Results are updated, noop,
review_pending, disabled, or conflict. Existing generation timeouts and request limits apply.
Failures retain the cursor except for explicit `skip`. Lineage-only Sources are filtered. Unchanged summaries and attributes advance the cursor without creating an automatic Revision. No new Source means no regeneration.

Windows contain at most 32 raw journal records, or 31 when the previous Profile is also evidence.
Each admitted Scope invocation processes one finite window; remaining ordinary work stays dirty for the next cron opportunity. Multiple instances may duplicate model calls, but
Policy/Cursor/Head checks permit only one committed result.

## Review and manual editing

review_required creates an existing Candidate without changing the committed Profile; pending review blocks later
automatic windows for that Scope. Use existing Candidate Get/List/Revise/Approve/Reject operations:

- Revise edits `proposal.content` for text profiles. Structured corrections may also use `attribute_updates` or `remove` with authorized `evidence` per key. Preserve `source_refs`, `artifact_refs` and `target`.
- Approve atomically commits the Profile, closes the Candidate, advances the cursor, and clears the policy pointer.
- Reject requires a reason and consumes the window without automatic retry.
- Manual Replace remains available. Text-only proposals with stale heads can still be rejected. A new structured revision invalidates pending proposals. If effective fields or structured mode change, handling the stale proposal clears its pointer without consuming the window. Review requests return 409.

To initialize from previously consumed evidence when no Profile or pending proposal exists, include `"initial_sources":[{"source_type":"content","source_id":"S1"}]` in `flush`. Choose original Sources in the same Scope. Approval and rejection both preserve the regular cursor.

For a structured field correction, copy the exact original `source_type` and `source_id` into the field's `evidence`, including the `locator` when present. Dream proposals use the references in `profile_context.source_refs`. The `initial_sources` selector takes only `source_type` and `source_id`.

For v2 PUT, send the current `If-Match`. An example `content` object is `{"attribute_updates":{"budget":300000},"evidence":{"budget":[{"source_type":"content","source_id":"S1"}]}}`. For a summary-only edit, provide `"schema":"powercontext.profile.v2"` and `content`. Legacy text requests cannot replace v2. Manual edits and Dream respect locks and evidence cutoffs. Restoration cannot roll back business receipts.

Use the existing Artifact API to create a Profile:

```http
POST /v1/scopes/S_GROUP/artifacts

{"family":"profile","content":{"content":"# Scope profile\n\n- U1 prefers concise answers."}}
```

GET `/v1/scopes/S_GROUP/artifacts/profile/profile` returns content and an ETag. Another Create conflicts.
PUT the same path with If-Match to replace the Markdown. To restore revision 1, read `.../revisions/1`,
then submit that exact Markdown with the current Head's ETag:

```json
{"content":{"content":"Exact historical Markdown","restored_from_revision":1}}
```

Restoration appends a new Revision; history and cursors never rewind. Generation metadata is server-owned,
not writable input.

To read by subject_key, resolve the exact existing Binding with `allow_default=false`, then use ordinary Scope APIs.
No implicit group traversal or cross-Scope Artifact aggregation occurs. Other Families retain their own generation flows.

Profiles cannot be copied to another Scope using `POST /v1/artifact-publications` or the SDK publication operation.
These requests return HTTP 422 (`artifact_publication_unsupported`, `details.family=profile`), regardless of whether
the target already has a Profile. No target state is created or changed. Generate a Profile from the target Scope's
own Sources, or use its existing Create/Replace API instead. Other supported Artifact Families remain publishable.

## Include the Profile in prepared context

Set `assembly.sections` to `[{"family":"profile","limit":1},{"family":"memory","limit":6}]` in
`POST /v1/context/prepare` to place a committed Profile before relevant Memory. Profile selection reads existing
snapshots and does not generate content. Default prepare requests exclude Profile. See
[Prepare standard context text](prepare-context-text.md#include-profile-snapshots) for Scope order, limits, and plugin configuration.

## Storage and deployment

Use [database migrations](../operate/database-migrations.md) to add nullable `attribute_config` to `pc_profile_policies` for personal field selection and the known subject key. Old rows retain `NULL`. Primary and foreign keys stay unchanged. Profile content and generation metadata use the existing Artifact BLOB;
review context uses the Candidate BLOB. Scope, Binding, Source, Head, Lineage, Cursor, and access tables are reused.
Normal deployments create the policy table through the existing schema initialization without altering existing tables.

Back up any database that used the unpublished Subject Root experiment and validate migration separately.
The service does not delete experimental tables, translate special Profile IDs, or rewrite old payloads automatically.
