---
title: HTTP API
description: Call the PowerContext Server over HTTP and find the complete OpenAPI contract.
---

# HTTP API

The HTTP API is the language-neutral interface to a running PowerContext Server. The default base URL is
`http://127.0.0.1:8000`.

If you are integrating PowerContext into your own AI application rather than looking up one field, start with the
[HTTP API lifecycle tutorial](api-quickstart.md). This page remains the path, contract, and
error-semantics reference.

## Discover the contract

With a local unauthenticated Server running, open `/docs` for the interactive Scalar API reference or
`/openapi.json` for the contract served by that process.

The checked-in source of truth is
[`openapi/powercontext.yaml`](https://github.com/oceanbase/powercontext/blob/master/openapi/powercontext.yaml).
Use it when generating a client or reviewing every request and response field. `/docs` remains public when Server
authentication is enabled so it can render the reference; requests made from it still require authentication.
`/openapi.json` requires the bearer token. A browser address bar cannot add that header, so use a trusted proxy or
browser setup that injects it, or download `/openapi.json` with an authenticated command. Never put the token in the
URL.

## Connection identity without readiness probes

`GET /v1/connection/identity` returns `server_id`, `authentication` (`disabled` or `authenticated`),
`access_mode` and a nullable `principal`. It uses normal request authentication and `access.self`, without
requiring `server.observe` or invoking model/provider readiness. Explicit anonymous identity requires both
authentication and Access enforcement to be disabled. A 401, 403 or 503 is never evidence of anonymous mode.
The result grants no resource permissions and does not attest the remote binary. The Python client exposes
`get_connection_identity()`. Readiness remains the separately requested `/health/ready` diagnostic.

## Authenticate requests

Authentication is disabled for the default loopback-only installation. When the operator enables it, include this
header on API and MCP requests:

```http
Authorization: Bearer <token>
```

The examples below use an optional shell variable:

```bash
POWERCONTEXT_URL=http://127.0.0.1:8000
POWERCONTEXT_AUTH_HEADER="Authorization: Bearer ${POWERCONTEXT_CLIENT_API_TOKEN}"
```

Omit `--header "$POWERCONTEXT_AUTH_HEADER"` when authentication is disabled. The `/health/live` and
`/health/ready` endpoints are always public. See [Deploy the Server](../operate/deploy-server.md) before allowing remote
access.

For an authenticated Server, download the exact contract served by that process with:

```bash
curl --fail \
  --header "$POWERCONTEXT_AUTH_HEADER" \
  --output powercontext-openapi.json \
  "$POWERCONTEXT_URL/openapi.json"
```

## Store and search one Memory

Set `POWERCONTEXT_SCOPE_ID` to an existing ID returned by `create_scope`. Reuse that Scope across sessions; a Session
ID is not a durable project identity.

Store one already-curated Memory entry:

```bash
curl --fail \
  --request POST \
  --header 'Content-Type: application/json' \
  --header "$POWERCONTEXT_AUTH_HEADER" \
  --data "{
    \"scope_id\": \"${POWERCONTEXT_SCOPE_ID}\",
    \"kind\": \"decision\",
    \"text\": \"Keep the public API asynchronous.\"
  }" \
  "$POWERCONTEXT_URL/v1/memory/remember"
```

The response's `records` contain independent memories with an `artifact` reference, content, state, and `state_version`.
Read history by exact ArtifactRef, edit through the generic Artifact API with its content ETag, and use Atomic Memory
operations to forget or restore. See [Atomic Memory](../workflows/atomic-memory.md) for complete examples.

Search active entries in the same scope:

```bash
curl --fail \
  --request POST \
  --header 'Content-Type: application/json' \
  --header "$POWERCONTEXT_AUTH_HEADER" \
  --data "{
    \"scope_id\": \"${POWERCONTEXT_SCOPE_ID}\",
    \"query\": \"public API\",
    \"limit\": 5
  }" \
  "$POWERCONTEXT_URL/v1/memory/search"
```

`POST /v1/memory/search` and `POST /v1/context/prepare` accept up to 8192 Unicode code points in `query` by default,
including leading and trailing whitespace. The Server returns HTTP `422` before retrieval if the query exceeds
[the configured limit](../operate/configuration.md) (`POWERCONTEXT_SERVER_RECALL_QUERY_MAX_CHARS`).
OpenAPI and the generated SDK impose no fixed `maxLength` on these queries. Upgrade older SDKs that enforce a lower limit.
The HTTP body limit (`POWERCONTEXT_SERVER_HTTP_MAX_REQUEST_BODY_BYTES`) applies to the entire request body before parsing.
Oversized bodies return HTTP `413`. The embedding model’s input token limit, host prompt limits, stored Memory text limits,
and the `max_bytes` response budget remain independent.

Raising the limit lets you submit more text without changing how text search ranks matches. A question at the end of
a long log can get lost among unrelated terms. A short query with the relevant error message and a focused question
usually retrieves better results.

## Scope-owned operational Prompts

Operational Prompts use `family=prompt` and the same Scope access boundary as other Artifacts. Under enforced Access,
creation, replacement, switching to Auto, demonstration generation, and restoration all require `scope.admin`; reading a
head, exact revision, or revision history requires `artifact.read`. Scope read roles inherit Prompt read/use access.
Direct Prompt sharing has no grantable roles.

`GET /v1/scopes/{scope_id}/prompts/{prompt_key}` reads the current configuration without saving a revision or calling
an inference provider. It requires `scope.read` and, when a saved Prompt exists, `artifact.read`. The response includes:

- `mode`, `status`, and `reason`: the selected mode and whether the operation supports customization.
- `effective`: the selected instructions and demonstrations. Auto returns the deployed built-in instructions;
  Custom returns the saved content.
- `builtin`: the deployed instructions, version, and applicable profile, including the runtime's coding or conversation
  memory extraction profile.
- `artifact` and `artifact_etag`: the saved head reference and its conditional-write token. Both are null before the
  first save. A saved Auto revision retains its reference even though its effective instructions come from the runtime.
- `system_prompt_id` and `system_prompt_version` report the effective deployment entry without its text.

Prompt content remains `powercontext.prompt.v1`. The Server administrator reads and updates an independent Scope
assignment at `/v1/scopes/{scope_id}/prompt-assignment`. A PUT compares `expected_revision` with the current assignment revision.

The `/dashboard/prompts` page shows all configured Prompts. For `profile.generate`, it also provides an editor
accessible from **Profile → Generation prompt**: select a Scope, view Auto/Custom mode, effective instructions,
built-in defaults, capability status, and any saved revision; switch to Custom starting from built-in defaults;
save a new Revision without calling inference, enabling generation, or reprocessing Sources. Creation conflicts
(`409`) and revision conflicts (`412`) preserve the draft and target the latest revision ETag for reconciliation. Write
access requires current `scope.admin` in enforced mode; `disabled` mode allows reads and writes without
enforcement. The editor allows saving Custom instructions only when the `profile.generate` capability is `supported`;
a `disabled` capability stays readable without Custom writes, while existing Custom configurations can still return to Auto. Externally managed
Prompts without instructions are shown as unavailable. Other Prompt keys remain read-only in the Dashboard.

Use `GET /v1/scopes/{scope_id}/artifacts/prompt/{prompt_key}/revisions` to list immutable history and
`POST /v1/scopes/{scope_id}/prompts/{prompt_key}/demonstrations` to generate editable suggestions. Suggestions are not
saved automatically. Rollback reads an exact historical revision and conditionally replaces the current head with
`If-Match`, creating a new revision: restoring revision 2 while the head is revision 3 creates revision 4. Restoring Auto
uses the currently deployed built-in instructions; history does not archive built-in templates from older deployments.
Scheduled and manual inference use the same Scope-owned Prompt configuration.

## Grant one logical Handoff to a receiver

`scope_id` never grants access by itself. The Handoff owner or an authorized delegator assigns one logical committed Handoff by creating a
Binding for the receiver's authenticated Principal:

```bash
curl --fail \
  --request POST \
  --header 'Content-Type: application/json' \
  --header "$POWERCONTEXT_AUTH_HEADER" \
  --data '{
    "subject": {"type": "user", "id": "idp:user-b", "description": "User B"},
    "resource": {
      "type": "artifact",
      "scope_id": "project:example",
      "identity": {"family": "handoff", "artifact_id": "handoff-42"},
      "selector": null
    },
    "role": "handoff.receiver",
    "idempotency_key": "handoff-42-to-user-b"
  }' \
  "$POWERCONTEXT_URL/v1/access/bindings/create"
```

The receiver can read and acknowledge the Handoff's history, current Revision, and future Revisions. Continue exposes
the citations in the selected Revision's immutable manifest and checks those cited resources without requiring a
second Binding for each citation. This manifest-scoped inspection does not authorize generic Source, Memory, or
Artifact endpoints: the receiver still cannot discover another Handoff or read the parent scope unless a separate
scope or Artifact role allows it. It may request `latest` only for the bound logical Handoff. Use `/v1/access/me` to
verify which Principal the deployment established, `/v1/access/check` for one compound `all` or `any` requirement, and
`/v1/access/resources/list` for a non-discovering list of already visible resources. Creation is idempotent per
grantor and key; revocation uses `binding_id` plus `expected_version`. An atomic `/v1/access/bindings/replace`
revokes one immutable Binding and creates its successor with the same Resource and role. Role descriptors expose
whether they allow `many_per_resource` or `one_per_resource` active Bindings. Relationship and decision events are
available to Server administrators through `/v1/access/audit/list`. When authentication establishes delegated execution,
each audit event keeps the effective `principal` and the trusted `actor` as separate opaque identities.

The Access wire contract has only three Resource Kinds: `server`, `scope`, and `artifact`. An Artifact Resource uses
the logical identity `{family, artifact_id}` and deliberately contains no Revision. Each Atomic Memory has its own
Artifact authority without an entry selector. Legacy `memory_entry` selectors identify old entries; offline migration
retargets their valid grants to the corresponding Atomic Memory. Unknown Families, `prompt` when no Prompt lifecycle is implemented,
and mismatched selectors or roles never create a Binding. `/v1/access/me` reports the current mode, Provider
capabilities, and each Artifact Family's enabled state.

Cross-Scope Artifact publication uses `POST /v1/artifact-publications`. The request selects an exact source Revision,
but authorization checks `artifact.share` on its logical `{family, artifact_id}` identity and `scope.admin` on the
target Scope. Consequently, one logical sharing grant covers earlier and later source Revisions while every
publication still records the exact copied Revision and its provenance. Host-local projection remains an
operational surface protected by the corresponding Scope and Artifact checks.

Atomic Memory does not support cross-Scope publication. Prompt publication returns `422 / artifact_publication_unsupported` without creating a target Artifact. To configure
a Prompt in another Scope, use `POST /v1/scopes/{scope_id}/artifacts` with `family=prompt` and a registered `prompt_key`,
or update it through `PUT /v1/scopes/{scope_id}/artifacts/prompt/{prompt_key}` with `If-Match`. These operations preserve
the fixed Prompt identity and validate its content.

The standard Skill lifecycle uses the same Access boundary. Library listing requires `scope.read`; lifecycle changes
require `artifact.write`; package manifest/download requires `artifact.read`; package proposals require
`scope.contribute` and, when replacing an existing Skill, `artifact.write`; usage capture requires both
`scope.contribute` and `artifact.read`. Remote target administration requires `scope.admin`, while publishing an exact
Revision also requires `artifact.read` for that Skill. The enrollment endpoint is protected by its one-time code, and
Receiver reconcile/download/receipt endpoints use the separately issued `TargetBearerAuth` credential instead of a
user Principal. Public API routes apply the corresponding Access checks before scope lookup, package inspection,
target lookup, or filesystem work.

The built-in static token represents one local administrator and cannot model different A/B users. A real multi-user
deployment must authenticate each caller to a different Principal and inject an Authorization Provider. HTTP and MCP
use the same policy enforcement point; MCP tool visibility is not permission.

## Find an operation

| Area | Main paths | Purpose |
| --- | --- | --- |
| Health and capabilities | `/health/*`, `/v1/capabilities` | Probe the deployment and discover enabled runtime behavior |
| Access Control | `/v1/access/*` | Inspect identity, check decisions, and administer roles, Bindings, and audit events |
| Source and context | `/v1/sources/content`, `/v1/sources/content/batch`, `/v1/scopes/{scope_id}/subject-sources`, `/v1/context/prepare` | Capture evidence, write Sources to business and subject Scopes, and prepare bounded context |
| Work continuity | `/v1/work/*` | Create work contracts, prepare or acknowledge Handoffs, and record outcomes |
| Low-level Handoff | `/v1/handoff/*` | Activate, prepare, finalize, commit, or continue a Handoff |
| Atomic Memory | `/v1/atomic-memory/*`, `/v1/scopes/{scope_id}/artifacts/*` (`family=atomic-memory`) | Search, list, inspect state, merge, forget, and restore; create, read, and revise content and inspect history |
| Memory compatibility | `/v1/memory/*` | Flush, remember, search, list, and legacy identity reads; legacy collection mutations return an explicit unsupported error |
| Topic Memory | `/v1/topic-memory/*`, `/v1/scopes/{scope_id}/artifacts/*` (`family=topic-memory`) | Request background processing, search, and expand topics; create, read, and revise content and inspect history |
| Profile | `/v1/profile/*`, `/v1/scopes/{scope_id}/profile-policy`, `/v1/scopes/{scope_id}/artifacts/*` (`family=profile`) | Process Profile generation, configure generation policy, read and write Profiles, and inspect history |
| Experience and Skill | `/v1/experience/*`, `/v1/skill/*`, `/v1/skills/*` | Propose, review, package, govern, distribute, and read managed Skill revisions |
| Review | `/v1/candidates/*` | List, inspect, revise, approve, or reject pending Candidates |
| External Skills | `/v1/external-skills/*` | Scan configured targets and resolve or import packages |
| Handoff Reports | `/v1/handoff-reports/*` | Generate a read-only report for a Scope selection |
| Statistics | `/v1/stats` | Read scoped usage statistics |

Create an Artifact with `POST /v1/scopes/{scope_id}/artifacts`, specifying `family` in the request body.
Profile candidate review uses `/v1/candidates/*`.

The OpenAPI contract defines the complete path list, schemas, limits, and status codes. The higher-level workflow and
Python examples are in [Interfaces](interfaces.md).

## Handle errors and concurrent changes

Errors use one JSON envelope:

```json
{
  "error": {
    "code": "invalid_request",
    "message": "The request violates the API contract.",
    "details": {}
  }
}
```

For `invalid_request`, `details` may contain `{"reason": "<stable-code>"}` when a route rejected a known
request-level condition. The reason is a fixed lowercase identifier such as `context-binding-required`; it never
echoes request content. The Gateway uses this code to report a non-retryable rejection.

Atomic Memory text is limited to 8192 UTF-8 bytes; oversized content returns HTTP `422`.
Legacy citation reads and mutations and collection revision preconditions return `legacy_memory_operation_unsupported`.
Do not retry by silently discarding a precondition. Content edits return `428` for a missing `If-Match` or `412`
for a stale ETag; merge and lifecycle state conflicts return `409`. See [Atomic Memory](../workflows/atomic-memory.md)
for error handling and replacement operations.

Common statuses are:

| Status | Meaning |
| --- | --- |
| `401` | The Server requires a valid bearer token |
| `403` | The authenticated Principal is not authorized for the requested action and resource |
| `404` | The requested immutable value does not exist |
| `409` | The request conflicts with current immutable state or an expected version |
| `413` | A selected Handoff Report exceeds its output limit |
| `422` | The JSON body violates the transport or application contract |
| `503` | A required Runtime binding or dependency is unavailable |
| `500` | The Server failed without exposing internal details |

Every response includes `X-PowerContext-Request-ID`; record it when diagnosing a failed call. Keep the content ETag for Memory edits, and the exact ArtifactRef and state_version for forgetting. Candidate review writes require the current `expected_version`; after a `409`, read
the Candidate again before deciding whether to retry.
