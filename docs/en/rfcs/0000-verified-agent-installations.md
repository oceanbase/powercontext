---
title: "RFC 0000: Attributing memory operations to verified Agent installations"
description: "How Core can verify one Codex installation, record a save or lookup, and let Desktop read the result without confusing installations."
---

- Proposal Name: `verified_agent_installations`
- Start Date: 2026-12-17
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)
- Tracking Issue: [oceanbase/powercontext#3330](https://github.com/oceanbase/powercontext/issues/3330)

# Summary

For the selected service, show the latest successful save or nonempty lookup that Core can attribute to an authorized installation. This proposal specifies the binding, operation and reader contracts for [RFC 3183](https://github.com/oceanbase/powercontext/pull/3183) §§1.2–1.4 and 8 under [#3152](https://github.com/oceanbase/powercontext/issues/3152). It changes no API, storage or runtime. The tracking issue stays open until a real authenticated path works through Desktop.

# Motivation

Two Codex installations can use the same account, token and Scope. A successful search from the second laptop must never light up the first laptop's card. Even on one machine a working probe only establishes connectivity. A user deciding whether to repair a connection needs to know which installation last got a result and when.

# Guide-level explanation

Suppose you approve binding the default Codex installation A to a service. Another installation B uses the same account. Initially both show “Usage unconfirmed”.

1. At 09:00 UTC you approve a Memory save through A. After Core commits the record, Desktop shows “Saved a memory · 09:00 UTC” on A.
2. At 09:02 a search through A returns no hits. The save remains visible. At 09:04 a search through B finds a memory. Only B shows “Found a memory · 09:04 UTC”, read-only under “Other connections on this service”.
3. At 09:05 A finds a memory. Its lookup replaces its save. This says nothing about whether the model used the result. Disabling A takes precedence over that history. Switching to another service clears the association immediately.

Existing installations keep working without enrollment. Local discovery, verification and approved management remain available independently of usage support. Neither opening the page nor running a diagnostic enrolls an installation.

# Reference-level explanation

## Identity and authority

| Value | Owner and meaning |
| --- | --- |
| `host_id` | Host type such as `codex` or `minimax`. Shared by many installations. |
| `instance_ref` | Ops locator for a local default. Revalidate directory identity and ownership locally. Never send it to Core or Gateway. |
| `installation_id` | Random UUIDv4 for one approved integration installation. Separate from the Server installer and remote Skill distribution IDs. It confers no authority. |
| `server_id`, `principal.type`, `principal.id` | Deployment and authenticated subject observed through `GET /v1/connection/identity`. Core derives them afresh from its own state and request authentication. |
| `generation` | Fresh, never reused value assigned by Core on activation. A new generation starts with no operation. |

Use the complete tuple `(server_id, principal.type, principal.id, installation_id, generation)` for every association. Pin the approved HTTPS origin and base path as well. A URL, loopback alias, host label, conversation, Scope or matching UUID alone cannot select a credential or establish a match.

Require an authenticated, individually authorized owner for enrollment, inspection and revocation. Authenticate Desktop separately. A shared static bearer maps callers to one subject and cannot distinguish owners or installations. Exclude shared-owner and anonymous deployments from the first path. Each Memory call still requires normal authentication, Scope resolution and authorization. Several clients using the same verified installation share one result.

## Enrollment and revocation

1. **Publish locally.** Under the installer lock, verify the target and approval. Stage one ID and an installation-specific protected signing key for the setup attempt. Keep the private key outside the copyable configuration. Publish the ID and key reference atomically with the owned installation record using the same rollback rules as setup. Failed publication restores the previous record and discards staged authority. Reuse the attempt and ID on retry. Upgrades and temporary disablement preserve the ID.
2. **Bind explicitly.** With owner approval, register the public key against the selected service, subject and installation. Require possession through a short-lived, single-use challenge covering those values and the enrollment attempt. Pending registration cannot produce evidence. Activate only after local publication. Core checks the expected previous generation, serializes competing activations and returns the same generation for an identical retry. Reject changed inputs under the same attempt. An ID alone cannot replace a key.
3. **Recover.** Keep a protected local receipt for the exact binding and target. After a lost acknowledgement, reconcile the same attempt with the authenticated service before enabling attribution. If the receipt cannot be committed, disable signing and revoke any activation. Local setup may remain usable without binding. Never restore an old generation from a backup as active.
4. **End a binding.** On removal, account or service change, or key replacement, stop signing and detach locally first. Invalidate the old generation on its service. Revocation by the authorized owner is idempotent and targets only that generation. Rebinding requires fresh approval and proof. Reinstall creates a fresh ID. No activity transfers, even on return to the original service.
5. **Handle disconnection and copies.** If offline, retain a protected pending revocation reference without credentials. Show “Remote revocation unconfirmed” and retry against the original authenticated service and subject on reconnect. A disconnected service may still accept an old credential until revocation or expiry. A copied record without the key cannot prove possession. A conflicting key or ambiguous local ownership suspends attribution pending owner recovery. An indistinguishable clone with full signing access cannot be identified by an ID. Require a non-exportable key and installation-restricted signing access for the first path.

## Minimum path through Codex MCP

[Codex setup](../docs/integrations/codex.md) currently configures native HTTP MCP at `/mcp/`. The installed `http_headers_helper` invokes `mcp_headers.py` with a credential file. It returns URL-bound `Authorization` and receives no tool request to sign. A process override may change the effective principal. Passing `powercontext doctor codex` or adding a static ID header cannot qualify this path.

The following steps are prerequisites for support. They specify behavior for review, without assigning new routes or header names.

1. Qualify one Codex version and platform with a protected signer that sees the final MCP request after Scope binding. The native transport or an explicitly approved installation-local adapter must authenticate the invoking installation and restrict signing to real Memory tool calls. Probes have no access to this signer. If that isolation or per-call access is unavailable, keep ordinary MCP and report usage unconfirmed. Any adapter needs separate transport review before deployment.
2. For one `tools/call`, sign the binding tuple, intended service base, method, target, exact request digest and a short-lived, random challenge issued by Core for this binding. The challenge itself identifies one attempt across transport retries. Never put proof in model-controlled arguments or forward it across redirects. Verify at authenticated MCP ingress against the enrolled key and actual request. Reject invalid, expired, replayed or mismatched proof before dispatch. A legacy request without proof stays unattributed.
3. Reserve the attempt once per generation before dispatch, consuming the challenge atomically. Reject duplicates without re-execution or advancing time. Limit outstanding challenges and attempts per binding, retain reservations through proof expiry and disallow renewal of expired attempts. After uncertain delivery, never retry a write with fresh proof merely to obtain evidence. This adds no idempotency guarantee to legacy Memory writes.
4. Carry the verified identity only in request-local context through the stateless MCP bridge in `server/mcp.py`. Its internal HTTP request reuses outer authentication. Bind exactly one allowed operation, clear context on exit including cancellation, and never trust a forwarded caller assertion. Derive the outcome in Core at the typed Memory result in `server/app.py`, once per logical call.

| Operation | Required outcome | Evidence |
| --- | --- | --- |
| `remember_memory` | `scope.contribute` allowed, creation committed, `changed` true and `records` nonempty | `save` |
| `search_memory` | `scope.read` allowed and final filtered `hits` nonempty | `lookup` |
| Anything else | Denial, rollback, unknown result, empty lookup, no change, list, probe, heartbeat, Source capture or context preparation | No update |

Core success is the boundary. A lost client response after confirmed success does not erase it. HTTP status alone proves nothing. There is no client event submission or periodic reporting.

## Persistence and ordering

Keep binding authority, temporary replay protection and latest activity separate. At result completion assign a service-ordered sequence and UTC completion time before deferred work. Serialize the update with revocation. Replace the single latest value only if the original generation is still active and unexpired and the sequence is newer. Equal timestamps use sequence order. Delayed delivery never substitutes arrival time. Discard revoked or expired activity and invalidate affected cursors. Never reconstruct usage from historical logs or current host mappings.

An evidence failure after Memory success leaves the operation result intact. Omit the observation, mark freshness unknown on read failure and never replay the Memory call to repair it. Evidence is best effort. Store only the binding reference, ordering value, kind and time for activity. Purge this value on binding termination. Keep only the revocation state needed to reject obsolete attempts. Exclude text, hits, prompts, paths, Scope and conversation IDs, request digests, credentials and keys. Keep proof and payloads out of logs, diagnostics, IPC and the WebView. A restored service must invalidate potentially resurrected bindings before enabling reads or signing challenges.

## Bounded Desktop read

[Desktop reader #3328](https://github.com/oceanbase/powercontext/issues/3328) can test this contract with fixtures. Keep live reads off until the selected service advertises a compatible contract, enables the capability and the caller is authorized. Reading other connections requires no local installation. `GET /v1/server-info` describes protocol compatibility and `GET /v1/capabilities` describes runtime availability. Neither currently defines this feature. Do not probe guessed endpoints or add network work to `agent_discover`.

- Core scopes the query to the current owner and service before pagination. Return active bindings only, with the binding tuple, enrolled host type and an optional latest pair (operation, UTC time). No history or global totals. Order by immutable installation ID and generation using an owner-scoped index. Read at most 50 records per page plus one to detect continuation. Request another page only on demand.
- Bind an opaque, expiring cursor to the service, subject, authorization and binding set version, and last key. Recheck access on each page. Reject tampering, expiry or version changes and restart from page one. Activity updates do not reorder pages. A partial page cannot establish absence elsewhere.
- Use a separate, reviewed local read for matching. Revalidate target ownership and prove possession of the enrolled key locally with a fresh, purpose-specific challenge that cannot authorize a Memory call. Match only one verified receipt with the same host and full tuple. Keep the proof outside the WebView and the discovery reply. A local hint, copied receipt or service record grants no local actions. Show other visible bindings read-only. On conflicting duplicates, suppress the match and refresh.
- Keep independent local and remote refresh state. Discard late pages after profile, subject, binding or refresh changes. Clear old associations on identity change or access denial. During temporary failure, label retained same-binding history stale with its time. Missing evidence means usage unconfirmed. Preserve disabled and stopped states.

## CLI coexistence

Keep `powercontext setup codex`, `powercontext doctor codex` and Desktop Ops consistent on ownership, target selection, locking and rollback. Preserve explicit CLI targets, noninteractive behavior and exit codes. Never adopt a custom root as the Desktop default. The proposed `pc link` and `pc unlink` workflows in [#3296](https://github.com/oceanbase/powercontext/issues/3296) remain independent. Printing a prompt, writing standard MCP configuration or sharing an endpoint neither enrolls nor takes over a plugin. Removing an unrelated link leaves the plugin binding intact. An approved removal of the bound installation through any owner must follow the same revocation rules.

## Verification plan

Extend [the Codex host test](https://github.com/oceanbase/powercontext/blob/master/tests/e2e/test_codex_host_service_chain.py) with a real authenticated Core, two isolated Codex homes and the Desktop reader. Run `powercontext setup codex` for each and enroll separately under one individually authenticated owner. Use A as the local default and B as a second installation on the same service outside A’s default root. Run an actual `codex exec` session with the installed helper, no process override and a synthetic Memory in an isolated Scope.

1. Deny a save, then approve `remember_memory`. Check committed readback and the first step of the example. Run `search_memory` for a miss on A, a hit on B and a hit on A. Check the exact sequence of visible results, including B's lack of local actions. Assert the service record and Desktop agree after restart.
2. Repeat with an unbound client using the same ordinary credential, a self-reported ID and an isolated diagnostic. None advances either record. Run concurrent calls on A and B to detect bridge context leakage.
3. Record host, plugin, Server and Desktop versions, platform, authentication mode and redacted outcomes. Identify scripted models separately. Direct HTTP, simulated MCP, fixtures and tool discovery alone cannot qualify the path.

| Additional case | Required observation |
| --- | --- |
| Publication failure, lost activation reply, competing retries | Roll back incomplete setup. Reconcile one successful generation. Changed retries cannot overwrite it. |
| Upgrade, disable, re-enable, removal, reinstall | Preserve identity until removal. A new ID starts empty. An old receipt cannot match. |
| Rebind A to another account or service and back | New generations stay empty. Discard old operations and pages. Retrying revocation of the previous generation leaves the new one intact. |
| Copy a configuration, replace the key, expire proof, restore a backup | No attribution from the copy or expired proof. Suspend conflicts and require fresh binding after unsafe restore. |
| Disconnect before removal, reconnect later | Stop local attribution immediately. Show pending revocation until confirmed. Reject subsequent old proof remotely. |
| Duplicate delivery, reversed completion notifications, tied timestamps, revoke during execution | One update per successful attempt. Newest valid completion wins. Revocation prevents late publication. |
| Fail the evidence write after a committed save | Memory remains readable. No second save and no invented timestamp. |
| 51 visible bindings plus another owner's records | Pages of 50 and 1. No other owner visible. Reject a foreign cursor and discard stale or conflicting pages. |
| Old Server, unsupported host, denied query or outage | No fabricated match. Local actions remain governed by local checks. |

Report qualification separately for each channel.

| Channel | Evidence needed | Scope of this proposal |
| --- | --- | --- |
| Plugin | Real installation, ownership, activation and removal | Codex setup is a prerequisite. Loading proves no operation. |
| MCP | Authenticated tool call, verified binding, Core result and Desktop readback | Codex is the first target. MiniMax Code needs independent proof and host tests. |
| Hooks | Independently verified call and qualifying result | Unsupported. Scope rewriting, capture and preparation do not qualify. |
| Gateway | Independently reviewed trusted origin and qualifying Core result | Unsupported. Traffic, conversation IDs, injection and provider success alone never qualify. |

# Drawbacks

Per-call proof adds latency and key management. The service learns activity times even without content. Explicit opt-in, owner-only reads and one latest value limit exposure. Best-effort recording can miss a success.

# Rationale and alternatives

Shared credentials conflate installations. Client-reported events also allow invented outcomes. A full event log increases retention and query cost without helping the card. Until Core can verify results, configuration alone remains useful.

# Prior art

[Atomic Memory](1809-atomic-memory.md) supplies the operation results. [Gateway](2199-powercontext-gateway.md) separates model traffic from Core decisions. The [HTTP contract](https://github.com/oceanbase/powercontext/blob/master/openapi/powercontext.yaml) defines connection identity and Memory permissions independently.

# Unresolved questions

Before acceptance, agree on the proof boundary, owner eligibility and best-effort semantics. Before implementation, review the Codex signing mechanism, challenge lifetime and quotas, capability negotiation, enrollment, revocation and query schemas, cursor invalidation, and storage migration and recovery across supported backends. Review any Gateway transport change independently. Local discovery, management and card layout stay with their respective workstreams.

# Future possibilities

Qualify MiniMax Code independently against the same cases when its MCP transport can protect an installation proof. Additional operations require explicit success criteria and separate review.
