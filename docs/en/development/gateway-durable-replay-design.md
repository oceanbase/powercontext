---
title: Gateway Durable Replay and Harness Compaction Design
description: Define SQL-backed replay, provider cache measurement, usage forwarding, and the harness compaction handoff.
---

# Gateway Durable Replay and Harness Compaction Design

When a harness sends its original conversation history on the next turn, it typically omits Recall that Gateway injected earlier. Gateway reads those injections from the Server database and restores their exact bytes and positions in verified history. A harness can explicitly read all historical Recall in the active epoch and continue from a new epoch after reporting summary adoption.

This design follows the exact replay, two-phase checks, shared Server database, and opt-in behavior defined in RFC 2199. Verify durable replay and measure a real-provider cache baseline first, then integrate harness usage and compaction. Both phases share the same session and state contract. [RFC 2199](../rfcs/2199-powercontext-gateway.md)

| Component | Responsibility |
| --- | --- |
| Harness | Own original history, return trusted conversation association, choose when to compact, fetch all historical Recall in the active epoch, and report the adopted history. |
| Gateway | Verify history extensions, restore exact positions, build the final model request, enforce Core verdicts, and forward model responses and usage. |
| Server | Persist epochs, Recall, and execution state in the existing database. Expose bounded state operations through private UDS. |
| Core | Check actual sends and releases against current authorization, dependencies, privacy, and retention rules, and determine whether durable Recall may be disclosed to Harness. |

[#3251](https://github.com/oceanbase/powercontext/pull/3251) proposes the Server repository and development UDS. [#2864](https://github.com/oceanbase/powercontext/pull/2864) supplies cross-turn regression cases. [#2465](https://github.com/oceanbase/powercontext/issues/2465) owns epoch lifecycle and single-writer execution. [#3209](https://github.com/oceanbase/powercontext/issues/3209) uses that execution guard for durable storage, exact replay at native positions and usage forwarding for harness compaction. [#2831](https://github.com/oceanbase/powercontext/issues/2831) tracks user-facing acceptance.

## Phase one · SQL-backed durable replay

### Session identity and replay records

A Session corresponds to one harness conversation for an authenticated principal in a deployment and Scope. A Session has one active epoch at a time. Server issues an opaque association handle, which a trusted host returns. Recovery verifies the handle, full identity, and that the current history extends the confirmed prefix. Process generation fences stale writes. A normal restart can rejoin a valid durable epoch.

The trusted Session layer resolves the active epoch. The host carries the association through its authenticated control channel. Model clients need no replay header and cannot select an epoch through request fields.

Gateway computes a versioned linear HMAC chain over original history, including message order, roles, content, and tool call associations. The anchors exclude Recall added by Gateway. Identical text at different positions has distinct anchors. History edits, unconfirmed compaction, and incompatible protocol or target versions end the old replay boundary.

### Request classification and history association

Durable replay is enabled at deployment level. Compaction coordination uses the host control path, not a model request mode. An eligible protocol path must expose complete inspectable history, stable association, and supported native insertion positions. When the host owns injection, preserve its ownership and inherit no Gateway blocks. Client-supplied conversation IDs, model aliases, and arbitrary metadata can contribute to association or routing only.

| Request or state | Enhancement behavior |
| --- | --- |
| Explicit new conversation or append to an existing epoch | Commit at most one preparation result for a new user anchor. Read back an existing result and restore eligible historical blocks. Preparation interrupted before commit can be recomputed. |
| Tool continuation or reentry at the same anchor | Verify reply and tool call association, then reuse the exact block or empty result. Handling the same anchor again does not authorize another automatic model call. |
| No trusted association or host-owned injection | Inherit no old blocks. Apply the deployment's existing behavior for `check_only` and ordinary traffic without durable replay. |
| Existing enhancement association missing, expired, or carrying an invalid handle | Return an explicit boundary conflict. The host establishes a new epoch explicitly instead of treating unknown old state as a first preparation. |
| Edited, shortened, branched, or opaque history, or unconfirmed compaction | Stop replay for the old epoch. Establish a new boundary explicitly and prevent sends where the complete wire payload cannot be checked. |
| Titles and internal auxiliary requests | Keep existing classification. Internal requests neither read Recall for compaction nor establish a handoff. |

Conversations are isolated even under the same principal and Scope. A change of Scope, principal, or deployment requires a fresh association. Cross-restart support requires evidence that a real host can return the handle and tests for impersonation, cross-conversation handles, expiry, and rotation.

### Opening a new replay boundary in the same chat

A trusted Harness opens a new epoch through a dedicated, state-only transition on the authenticated host control path. It submits the expected predecessor, transition ID, and verified base-history identity. The transition accepts no model request. Server verifies ownership and rejects a transition while another execution owns the Session. It atomically closes the old epoch and opens its successor with a version check, then returns the new handle. After authentication, an exact retry of a committed transition returns its stored result, including when the predecessor is already closed. A different value under the same ID or a new transition against a stale predecessor returns a conflict. An invalid handle alone cannot authorize a transition.

Harness obtains the new handle before submitting a separate model request. It continues to send its retained original history, with the declared base history as the new epoch's starting point and no Recall inherited from the predecessor. The first model request must prove that its history extends that base. Gateway prepares new user anchors and applies both checks to actual sends and releases. A lost transition acknowledgement can be resolved without entering the send path. A lost model response follows the execution rules for the new epoch, including `outcome_unknown` for an unresolved send. The transition ID provides idempotency only for the state change.

After a boundary conflict caused by a missing or invalid old block, Harness can initiate this transition as part of its recovery flow. Ordinary follow-ups and process restarts do not trigger it. When the outcome of a previous send is unknown, opening a new boundary only restores the ability to continue the conversation. Executing that turn again requires a separate, deliberate model request. The old execution remains recorded as unknown under the retention rules.

### Durable state and replay format

| Durable state | Contract |
| --- | --- |
| Epoch state | `pc_gateway_conversations` stores conversation ownership, the confirmed history boundary, committed preparation progress, protocol and target compatibility, lifecycle, the latest execution facts, and bounded compaction handoff state per epoch. |
| Preparation result | `pc_gateway_replay_blocks` stores one record per epoch and original user-message anchor. A record carries the original block bytes, native protocol position, and Core-issued replay evidence with its hard retention deadline, or explicitly records a successful empty preparation. |

`gateway-state` is a proposed optional Server component bundle. The existing Server migrator creates the two tables only when the bundle is explicitly enabled. A Server without `gateway-state` creates neither table, including when no Gateway is running or when the Gateway runs only in `check_only` mode. In that mode, the Gateway still performs the send and release checks without automatically injecting or replaying Recall. Server uses its existing database connection and control tables. Server-managed keys protect sensitive records with authenticated encryption. Bound entries and bytes by deployment, principal, and Session, and clean up in bounded batches under the retention policy. Expired state, missing records, and insufficient capacity produce explicit boundary outcomes and preserve the requirement for complete usable history. Storage is limited to Gateway-derived records and the execution facts required by the contract.

The private state protocol supports versioned block records, batch reads, and writes with version checks. Records are addressed by verified epoch and anchor and carry a native insertion position and exact binary values. JSON uses canonical Base64. Retrying the same anchor, content, position, and replay evidence returns the original result. Divergence is a conflict. The block or empty marker and preparation boundary commit in one transaction. Missing records within that boundary indicate incomplete state. Only a new user anchor beyond it can start preparation.

The Server storage interface reads a consistent snapshot, conditionally commits preparation or execution progress, and reads back an operation by identity after a lost acknowledgement. Each commit checks the active epoch, writer generation and expected revision in the same transaction as the write. A second Gateway must see the first Gateway’s committed state or fail closed. After failover, reject stale writers even if they still hold the old handle.

The SQL implementation retains live blocks until authorized cleanup. At capacity, reject new writes and preserve live history. A shared store such as Redis would need to prove the same atomicity, retention and recovery guarantees under failover before enablement. A process-local cache cannot recover across instances or restarts. Never reconstruct a lost block from a new search.

The replay format distinguishes content, a known empty result, a missing record, and an unsupported version. A content record requires the original replay evidence issued by Core from `prepare_context(include_reuse=true)` on the negotiated durable path. A native position refers to the original user message structure. Gateway appends within the allowed tail of that message and preserves roles, native content block types, order, trust wrappers, and tool pairing. Compute final request offsets from the current render. Stop replay if the format is unknown, a key is unavailable, the position is unsupported, or an apparent duplicate injection cannot be attributed. Verify every existing block. Partial overlap never triggers trimming or rewriting.

Batch reads by complete identity and a bounded set of anchors, avoiding per-block UDS round trips and scans of all conversations. Bound entries, cumulative payload, the dependency set, and final model input. Reject enhancement at capacity to avoid silently dropping historical blocks. Enablement and upgrades use plan/apply/verify. Schema checks are read-only, and missing or unknown schemas leave durable enhancement unready. Disabling durable replay or switching the Gateway to `check_only` does not drop existing tables or delete their records. Existing records remain subject to authorized cleanup under the retention policy.

### Core reauthorization and complete-set checks

Phase one depends on a negotiated Core capability that crosses the existing five-minute reuse binding lifetime and 16-block limit within explicit budgets. On preparation, Core issues authenticated durable replay evidence for the exact bytes and their complete provenance. Evidence binds the deployment, principal, Scope, content digest and length, exact dependency identities and versions, and the hard retention deadline. Server retains the evidence with the block in the existing replay table. Core must be able to verify this evidence after process restart under the deployment's key and version policy. The existing short-lived binding alone does not qualify as durable evidence.

At `before_send`, Core uses the durable evidence to authorize the exact unchanged bytes at the declared native locations under current policy and dependency state. This issues a fresh, short-lived send grant for the final request. Expiry of an earlier short-lived binding does not prevent this check while the durable evidence remains valid. An expired hard retention deadline, revoked access, deleted dependencies, or unverified evidence stops replay. Gateway keeps the stored bytes and evidence immutable and performs no new search or preparation for the old blocks.

An ordinary revision can coexist with historical replay only if Core can still verify and authorize the original version. Record Python 3.11 in the first turn, then verify an upgrade to 3.14. Assert that the first turn still contains 3.11 exactly once and a later turn can report 3.14. Repeat with deletion, revocation or unverifiable provenance and require zero provider calls.

Negotiate a complete-request budget covering block count, serialized bytes, dependency work, and final model input. The supported durable profile must admit at least 17 nonempty blocks when the other budgets fit. `before_send` validates all declared ranges in one final request and issues one request binding covering an ordered manifest digest for the exact evidence and locations. On the trusted check path, `before_release` receives that same manifest and the request binding, verifies the digest and attempt correlation, and rechecks current eligibility and retention for the complete set. The send deadline and response correlation deadline remain distinct. This keeps the request binding bounded as history grows. An incomplete or mismatched manifest, unsupported capability, or exceeded budget fails explicitly. The deployment keeps the existing checking path for traffic without durable replay.

For [#3047](https://github.com/oceanbase/powercontext/issues/3047), advance the clock past the send deadline during generation. Within the negotiated response correlation deadline, require release only if Core validates the original attempt and all blocks remain eligible. Repeat past the correlation deadline and require zero released bytes and no resend. Deployments without separate deadlines cannot enable this durable profile.

The retained turn history proposed in [#3367](https://github.com/oceanbase/powercontext/pull/3367) does not authorize durable replay. Test a mixed deployment with a Core that authorizes only at preparation. Negotiation must leave durable enhancement unavailable, identify the missing send and release checks to the host, and make zero provider calls for a request requiring durable replay. With both checks available, revocation after send still withholds the entire response.

### From readback to the actual send

1. Verify the active epoch, original history prefix, reply association, and actual model target. Batch-read verified anchors and restore historical Recall in message order. For a new user anchor, apply the current-turn Recall budget before committing the selected result. Tool continuations reuse the existing result.
2. Use the existing protocol renderer to restore each block to its native position in the corresponding user message. Compute byte ranges from the final request and submit the complete replay manifest. Core `before_send` verifies current eligibility. If any required block fails verification, stop this replay and return an explicit boundary outcome to the host.
3. Executor allows one active execution per Session. Contenders conflict before a model send. After admission, commit the sending state with a version check before handing off to the provider. `before_release` uses the binding returned for that send and the bound replay manifest. The confirmed reply anchor lets later requests verify their history.
4. After restart, recover from confirmed history. Remaining `Sending` or unconfirmed `ReleaseAuthorized` state becomes `Unknown`. The host reconciles the outcome and explicitly establishes a new boundary. An uncertain model call is never automatically resent.

```text
Turn 1 sent to provider    [S, Q1 + R1] → A1
Restart Gateway
Turn 2 from harness       [S, Q1, A1, Q2]
Turn 2 sent to provider    [S, Q1 + R1, A1, Q2 + R2]
```

### Failure, retry, and recovery outcomes

| Boundary | Durable state and external outcome |
| --- | --- |
| Private state write reply is lost | Read back by the original epoch, anchor, or transition identifier. Continue only if exact readback establishes the original operation. Pause enhancement when it cannot be confirmed. |
| Prepare, storage, or `before_send` fails | Hand no request to the model. Retain existing records. Deleted or revoked dependencies, expired replay retention, and mismatched positions fail explicitly. Core reauthorizes eligible unchanged blocks under the durable contract. |
| Sending marker exists and there is proof of no handoff | Executor may retry with fresh admission within the existing budget. Check validity again before each actual handoff, and count SQL and UDS waits against the deadline. |
| Handoff occurred or may have occurred, followed by timeout or process loss | Return `outcome_unknown` when the result is uncertain. The unresolved epoch returns a conflict until the host explicitly establishes a new boundary. Stop automatic retry and fallback. |
| `before_release` denies a complete response | Record a known failure, release zero response content or usage events, and start no additional call. |
| Local delivery breaks after approval | Retain the unconfirmed send facts and recover as `Unknown`. Normal local delivery still requires history verification of the reply association on the next request. |

HTTP statuses and error shapes follow the existing Gateway contract. Conversation contention and unresolved sends use `409`. Logs and evidence use existing body-free outcomes. Payloads, bindings, handles, and keys stay within their respective trust boundaries.

### Cache baseline and acceptance

Capture final requests using real Server, Core, and Gateway processes with a controlled provider. History extensions and tool continuations must preserve the exact bytes, location, and single occurrence of `R1`, with no new preparation for the old anchor. Cover empty preparation, restart, history edits, principal isolation, invalidated bindings, competing writes, interrupted sends, and insufficient request capacity. Verify migration, transactions, and restart readback on actual SQLite, SeekDB, and OceanBase backends.

Run the same reproducible multi-turn inputs with current-turn Recall at a pinned commit and with SQL-backed historical replay. Pin the provider, actual model, protocol, cache configuration, Recall content, tool sequence, and turn intervals. Pair samples by turn, alternate run order, and isolate caches between arms. Report cold, warm, and post-restart samples separately. Record provider cache thresholds and TTL, and report runs that cannot isolate caches separately.

| Metric | Definition |
| --- | --- |
| Request hit rate | Complete responses with positive cache-read tokens divided by complete responses that explicitly report cache-read tokens. |
| Input token hit rate | Sum of cache-read tokens divided by total input tokens across the same responses reporting both values. Normalize total input according to provider semantics. |
| Usage coverage | Complete responses reporting both total input and cache reads divided by all complete responses. Missing values remain unknown. An explicit zero is a miss. |
| Cost and latency | Total input, uncached input, cache writes, cost where target rates are available, time to first token, and SQL read latency. Count errors, truncations, and replay rejections separately. |

Reuse Gateway's `UsageEvidence` and cache metrics. Base cache conclusions on usage reported by the actual provider. Report sample counts, rate sources, and per-turn results. Historical replay increases the input and calls for reading cache ratios alongside uncached tokens or cost.

The primary arms use the same checks, provider configuration, and render version. Restoration of historical Recall is the variable under test. Report an existing independent execution path as a separate reference, and any no-Recall control separately. If cache namespaces cannot be isolated, pair independently initialized histories of equal length using the same construction rules. If isolation remains unavailable, report observations without causal attribution. Keep each arm's commit, model and protocol versions, turn classification, sample size, and missing-usage coverage.

Compare cost using the provider's disjoint billing categories, including applicable cache reads, cache writes, and output. Report summary, auxiliary, and retry attempts separately. Restrict the primary comparison to the same call type. Report insufficient data when the arms lack comparable paired usage. Replay correctness remains a separate acceptance requirement.

Measure task completion separately. Checkpoint a successful coding task after a failed approach has been ruled out. Restore identical workspace and conversation snapshots for full history and harness compaction. Add a Gateway compaction arm only if an implementation is proposed. Fix the executor, model, remaining actions and hidden tests. Compare test pass rate, lost constraints, repeated failed actions, tokens, latency and cost across paired runs.

## Phase two · Usage forwarding and harness compaction

After replay correctness passes acceptance and the cache baseline is recorded, verify the whole `usage` path from provider to each target harness, then integrate the host-controlled Recall read and adoption flow.

| Usage approach | When to use it |
| --- | --- |
| Native protocol forwarding | Default. Preserve provider JSON fields and streaming usage event semantics under the existing release boundary. |
| Cross-protocol mapping | Reuse protocol adapters. Map actual input, output, and cache fields according to protocol semantics and preserve missing values. |
| Separate context-window signal | For harnesses that only use local window estimates, capability negotiation can enable a separate host-side signal. Keep estimates separate from provider usage and count Recall included in the input once. |

For the same conversation, verify the usage received by the harness, the window metric it uses, and whether that metric triggers compaction. Cover non-streaming and supported streaming protocols, missing provider usage, and protocol conversion. Choose the approach that preserves reported usage and has evidence of host consumption.

For JSON, compare the client-visible usage object. For SSE and WebSocket, verify cumulative or terminal usage events, missing fields, and explicit zero according to the protocol, and confirm that the consumer counts a cumulative value once. The strict release path emits protected responses and usage only after approval. Usage from truncated, cancelled, or denied releases can feed existing internal observations. The host receives no fabricated terminal usage. Verify whether usage triggers compaction through real harness behavior.

### Context-window overflow

Previous provider usage gives Harness a window signal, not a guarantee that the next request fits. A per-turn Core limit on new Recall does not cap cumulative historical replay. Where the target window is known reliably, budget for the rendered host input, historical Recall, protocol overhead, and any required output allowance before preparing new Recall.

If only uncommitted new Recall would cause overflow, reduce its preparation budget or omit the whole new block before commit. If the request proceeds without new Recall, persist an explicit empty result. Do not truncate a prepared block or alter committed historical blocks. Recheck the final render against known window limits. If it still cannot fit, return a client-recognizable context-window error without a provider call or fabricated usage. Preserve the provider's error semantics when the provider detects the overflow. Gateway neither resends unchanged input nor compacts it. Harness decides whether to compact, retry with changed history, or report the error. A host that ignores both usage and overflow signals has no automatic recovery guarantee.

### Harness-initiated Recall read and full compaction handoff

The compaction handoff covers the entire active epoch. Message-range handoffs are not supported. Before summarizing, Harness uses an authenticated host control operation to read all committed historical Recall blocks in that epoch, with their exact bytes and native positions. Server pins the source epoch and snapshot revision and returns a handoff ID. Reading does not close the epoch, modify conversation history, or trigger a model call.

Before returning Recall, Server verifies that the requester is the authorized host for the source epoch and validates existing blocks under Core's durable replay authorization and retention rules. Return only blocks whose original evidence is verifiable, whose hard retention deadline has not been reached, and whose disclosure Core currently permits. Expiry of an earlier short-lived send binding is not hard retention expiry. If any required block is known to be expired, cannot be disclosed under current rules, or has unverifiable disclosure eligibility, fail the entire read without returning Recall, creating a handoff, or falling back to `recall_incomplete`. The handoff read does not call a model or run model send or release checks.

If the trusted snapshot identifies the committed blocks and confirms that some are missing from storage rather than known to be expired or ineligible for disclosure, the handoff read returns the disclosable blocks and a structured `recall_incomplete` warning with the missing block count. A known empty result does not count as missing. The handoff ID binds this read result, and Harness can complete compaction with its original history and the available Recall. If the source epoch cannot be verified or the expected blocks cannot be determined, return an error and establish no handoff. Harness can still compact on its own, but cannot switch epochs through that handoff. This fallback applies only to compaction handoff reads; ordinary requests retain the exact replay rules.

Harness adds the returned Recall to its own summary input. Gateway does not identify compaction from model requests, generate summaries, or decide which summary to adopt. Hosts without trusted read and adoption integration retain ordinary behavior. Usage forwarding alone does not put Recall in their summaries.

Only after completing compaction and adopting the summary does Harness submit authenticated evidence bound to the handoff ID, source epoch and snapshot revision, adopted summary identity, and new history. If the read returned a missing-block warning, Harness can still explicitly confirm adoption of the summary for that handoff. Server verifies the evidence and the new history without relying on a Gateway-observed summary release. A stale snapshot, mismatched evidence, execution conflict, or unresolved outcome prevents commit. A read or completed summary alone does not advance the epoch.

After adoption commits, Server atomically closes the old epoch and opens a new one with the adopted history as its baseline. All Recall from the old epoch stops replaying, and no old blocks carry forward, even if the summary omits some details. Old records are cleaned up according to the retention policy; switching epochs does not immediately delete them. Failure or non-adoption leaves the original epoch and blocks intact. Query or retry the same handoff and evidence if its acknowledgement is lost; do not rerun the summary. Ordinary requests carrying adopted history must first resolve any pending handoff.

## Product scenario acceptance

### Shared setup

Unless a scenario says otherwise, run real Server, Core, and Gateway with `gateway-state` enabled and a controlled provider that captures final requests. A trusted Harness has complete history and a valid handle. Two authenticated principals share the Scope and can access only their own conversations. `Q1`, `Q2`, and `Q3` are original user messages, `A1` and `A2` are replies for the first two turns, `R1` and `R2` are byte-distinguishable Recall values, and `E1` and `E2` are successive epochs in one Session. `Q1 + R1` means appending `R1` at the native content tail of `Q1`. Histories below omit system instructions. Use “How do I run unit tests?” and “How do I check coverage?” as `Q1` and `Q2`, with two stored project notes containing distinct factual markers as Recall sources. Capture the bytes actually injected on the first turn and use them as the expected replay bytes. Use a separate user turn with no matching Recall for empty preparation.

Start each scenario from independent setup. For a confirmed turn, verify reply association in advance through subsequent trusted history. Set up release-only turns in the corresponding failure scenarios. Verify execution and boundaries in `pc_gateway_conversations` and preparation records in `pc_gateway_replay_blocks` through supported state operations. Capture Core checks, actual provider requests, and Harness-visible responses separately. Unless stated otherwise, call counts cover only the trigger steps. Name the actual backend, protocol, and Harness in published results.

### Phase one · Ordinary conversation and restart replay

| Scenario and setup | Trigger or failure | Expected durable state | Observable acceptance |
| --- | --- | --- | --- |
| Clean database with `gateway-state` disabled | Start Server and run read-only schema checks, first without Gateway and then with Gateway in `check_only` mode. Send an ordinary model request in the second case | Neither Gateway table is created | Server is ready in both cases. The model request still passes through both checks, without automatic Recall injection or replay. |
| New trusted conversation where `Q1` prepares `R1` | Explicitly establish `E1`, send `Q1`, and allow send and release | `E1` is active. Commit `R1` and preparation progress for `Q1` atomically. Record the send and the release-authorized `A1` anchor | Provider receives `Q1 + R1` once. Harness receives `A1`. Both checks bind to the same send. |
| `E1` completed local delivery of `A1` and has `R1` for `Q1` | Restart Gateway. Harness returns the original handle and sends `[Q1, A1, Q2]` | Verify reply association for `A1` and retain `E1` and `R1`. Commit `R2` for the new `Q2` anchor and advance this execution | Provider receives `[Q1 + R1, A1, Q2 + R2]` once, with exact bytes and positions, no duplicate blocks, and no prepare for the old anchor. |
| `Q1` has committed `R1` and `A1` requests a tool call | Submit the corresponding tool result for `A1` under the same anchor | Reuse `R1` and advance execution only | Provider receives valid tool call and result ordering, with `R1` once in its original position. Preparation records and prepare calls do not increase. |
| `Q1` has a committed empty result and `A1` requests a tool call | Restart after the prior call completed local delivery and submit the matching tool result | Retain the explicit empty record and advance execution only | Provider receives the tool continuation with zero Recall injection. Core does not prepare `Q1` again. |
| The preparation boundary covers `Q1` but the `R1` row is missing | Send a valid continuation `[Q1, A1, Q2]` | Retain readable records. Write no replacement `R1` and commit no sending state | Return an explicit replay boundary conflict with zero provider calls. |
| The `R1` row is intact but a required dependency has been revoked | Send a valid continuation `[Q1, A1, Q2]` | Stop replay from the old epoch. Do not replace or renew `R1` or commit sending state | Core denies reuse of the old block. Provider receives zero calls. |
| Another principal in the same Scope has the handle for `E1` | As that principal, submit well-formed history with the handle | Preserve original conversation records | Reject the request. The other principal sees no block or conversation state. Provider receives zero calls. |
| `E1` has confirmed `A1` | As the owner, edit `A1` and submit `[Q1, edited A1, Q2]` | Stop replay at the old boundary. Write no new block or sending state and create no automatic successor | Harness sees a history conflict. Provider receives zero calls. |
| Gateways A and B share a Session. A committed `R1` in `E1` | Read through B. While A owns execution, submit a competing request through B. Separately fence A after failure, resolve outstanding execution, open `E2` and deliver A’s delayed write | B reads the exact original bytes. Only A can advance the contested execution. Reject the late write atomically | The contender gets `409` before send, with one provider call across both requests. After failover both instances read unchanged `E2` history and revision. The late write causes no call. |
| The `Q1` preparation transaction committed but its state acknowledgement was lost | Read back the exact result using the original operation identity. Separately try a different value at the same anchor | Commit the original `R1` and progress once. Reject the different value | Continue with one send after confirming the original commit. An unconfirmed control sends zero requests. Neither case creates a second preparation record. |
| Provider accepted the `E1` request and the full reply was not delivered | Stop Gateway before response completion. Restart and submit the same request | Resolve the remaining execution to `Unknown`. Create no new send record | Reentry returns `409` and `outcome_unknown`. Including the request before the fault, provider sees one call in total. |
| Sending was recorded but the connection failed with proof of no hand-off | Restore connectivity within the same Executor retry budget | Reuse committed preparation and record a new attempt after fresh admission | Provider receives only the recovered request. Each actual write has current admission. |
| Only uncommitted new Recall would exceed the context window | Reduce its preparation budget or omit the new block before committing | Store the reduced preparation or explicit empty result. Keep old blocks unchanged | The final request fits and restores all historical blocks. Harness receives actual provider usage with no synthetic adjustment. |
| Restored history exceeds the context window without new Recall | Submit an otherwise valid continuation with all its historical blocks; include a host that ignores both usage and overflow signals | Keep existing blocks. Do not commit a sending state or an empty preparation for the rejected request | Return a recognizable context-window error. Provider receives zero calls. An unchanged retry does not recover, and Gateway neither trims history nor retries automatically. |
| An old block is missing or invalid and Harness receives a boundary conflict | Explicitly open a new boundary in the same chat, keeping `[Q1, A1]` and submitting `Q2` | Close `E1` and create `E2`. Commit `R2` for the new anchor. Carry no old block forward | Harness receives a new handle and retains chat history. Provider sees `[Q1, A1, Q2 + R2]` once, without `R1`. |
| The previous execution in `E1` is `Unknown` | Open a new boundary first, then decide separately whether to execute the previous turn again | Create a single `E2` and retain the unknown execution fact in `E1`. The boundary transition commits no new sending state | Provider receives zero calls during the transition. Only a separately initiated, valid model request can make another provider call. |
| `E1` has 16 nonempty blocks with independently verifiable bytes and valid hard retention | Wait past five minutes, restart Gateway, and submit turn 17 within all negotiated budgets | Retain the 16 original blocks and commit one new preparation | Both checks cover 17 blocks. Provider receives them once each at their original positions. No old anchor prepares again. |
| A required historical block has reached its hard retention deadline | Advance the test clock to the deadline and submit an otherwise valid continuation | Make no sending progress and leave expiry cleanup to the retention policy | Core denies reuse. Provider receives zero calls and Gateway does not prepare a replacement for the old anchor. |
| A send grant covers the full replay manifest | Remove or reorder one historical entry when presenting the manifest for release | Preserve the original send fact and record a known release failure | Core denies release. Harness receives no protected output or usage, and provider sees only the original call. |
| A replayed block is revoked while the response is in flight | Allow `before_send`, then revoke a historical dependency before `before_release` | Retain the original block and record a known release failure | Provider received one call. Harness receives zero protected output or usage, and there is no automatic retry. |
| The state-only transition from `E1` to `E2` commits and its acknowledgement is lost | Retry the same transition ID, send `Q2` separately, then interrupt delivery after the provider receives it and retry `Q2` with `E2` | Return the original `E2` handle and retain the unresolved execution in `E2` as `Unknown` | Transition and its retry cause zero provider calls. Retried `Q2` gets `409` and `outcome_unknown`. Provider receives one call in total. |
| Cache A/B runs the same multi-turn script in both arms | Alternate current-turn Recall control and SQL replay with cold, warm, and post-restart samples | The SQL arm commits normal preparation records. Retain paired usage, configuration, and biases for the experiment | Publish request and input token hit rates, coverage, total and uncached input, and cost. Attribute effects using comparable real-provider samples. Report insufficient data when none are comparable. |

### Phase two · Usage and compaction handoff

Seed confirmed `[Q1, A1, Q2, A2]` with `R1` and `R2` in `E1`. Let `S12` denote a summary of both turns. Capture actual summary input at the real Harness's provider boundary and use distinct factual markers to verify what the summary model receives.

Start with a Codex smoke test: verify that both a complete read and a read with a missing-block warning switch epochs only after adoption is confirmed. Then run acceptance in three groups:

1. Codex, Claude Code, and OpenCode.
2. DSH and ZCode.
3. Kimi Code.

| Scenario and setup | Trigger or failure | Expected durable state | Observable acceptance |
| --- | --- | --- | --- |
| Ordinary response is approved | Return complete usage, explicit zero, and missing fields across JSON and supported streaming responses | Record the call. Create no handoff | Harness receives actual representable values, distinguishes zero from missing, and counts cumulative values once. Verify cross-protocol usage mapping. |
| Provider returns usage but Core denies release | Deny `before_release` for a complete response | Record a known failure. Do not start another attempt | Harness receives no protected body or usage. Provider sees one call. |
| Harness tracks its window or receives an overflow error | Run a long conversation with actual usage, and separately trigger local and provider context-window errors | Estimates and usage retain separate meanings. Errors create no fabricated usage | Observe whether a real Harness consumes usage and whether it compacts, retries with changed history, or reports the error. Verify any negotiated signal separately for a host using local estimation. |
| Host adopts full compaction | Read both turns' Recall, summarize, then submit adoption of `[S12]` | Atomically close `E1` and create `E2` without carrying forward any old blocks | Summary input contains `R1` and `R2`. The next request `[S12, Q3]` restores neither block, even if the summary omits a fact. |
| Source snapshot is verifiable but `R2` is missing | Read all historical Recall in `E1`, summarize with the available blocks, then explicitly confirm adoption | Keep `E1` through the read and summary generation. Create `E2` only after adoption commits, without carrying forward any old blocks | Harness receives `R1` and a `recall_incomplete` warning for one missing block. Actual summary input contains `R1`; neither `R1` nor `R2` replays after the switch. |
| A required block reaches its hard retention deadline or Core does not permit disclosure at handoff read time | Keep `R2` bytes and test hard expiry and Core denial separately. As a control, let only the old short-lived send binding expire while disclosure is still permitted | Keep `E1` and create no handoff on expiry or denial. Allow the control read without switching epochs before adoption | Expiry or denial returns an explicit error and no Recall blocks, not `recall_incomplete`. The control returns the original blocks. |
| Host requests a handoff for only the first turn | Request a range handoff limited to the first turn | Keep `E1` and its blocks. Establish neither a handoff nor a successor | Explicitly reject the range handoff without returning a partial Recall set. |
| Summary is generated but not adopted | Do not submit adoption; send the old history with the existing handle | Keep `E1`, `R1`, and `R2` active | Both old blocks replay in place. An unconfirmed summary cannot advance the replay boundary. |
| Adoption is interrupted before commit | After recovery, query the handoff and resubmit the same evidence | Only `E1` exists before resubmission. Resubmission atomically closes `E1` and creates `E2` | Resubmission returns the new handle without rerunning the summary. |
| Adoption commit succeeds but its acknowledgement is lost | Restart and query the handoff or resubmit the same evidence | The closed `E1` and the single `E2` can be read together. `E2` has no old blocks | Exact resubmission returns the same handle. Different evidence under the same ID conflicts. |
| An ordinary turn advances the source snapshot after the read | Submit adoption against the stale snapshot | Keep new `E1` progress and all records. Create no successor | Return a version conflict so the host can reconcile from the active boundary. |
| Adoption refers to the wrong handoff or summary | Submit evidence that does not match the handoff or adopted history | Keep `E1` and its blocks. Create no successor | Return a handoff conflict even if the source snapshot is unchanged. |
| Title request or Recall read without a verifiable snapshot | Send an ordinary `internal` title request. Separately test unauthorized reads, reads without a trusted epoch association, and storage outages that make the snapshot unverifiable | None establishes a handoff or opens a new epoch | Title traffic keeps its internal behavior. The handoff read explicitly fails, and a summary generated by Harness on its own does not trigger an epoch switch. |

Phase one uses a controlled provider to verify payloads and failures, and a real provider to measure cache behavior. SQLite, SeekDB, and OceanBase supply separate migration, concurrency, exact readback, and retention cleanup evidence. Phase two verifies usage consumption, overflow recovery, actual summary input, and adoption on a real Harness. Gateway-owned summarization is outside both phases.
