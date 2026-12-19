---
title: Gateway Durable Replay and Harness Compaction Design
description: Define SQL-backed replay, provider cache measurement, usage forwarding, and the harness compaction handoff.
---

# Gateway Durable Replay and Harness Compaction Design

When a harness sends its original conversation history on the next turn, it typically omits Recall that Gateway injected earlier. Gateway reads those injections from the Server database and restores their exact bytes and positions in verified history. A harness that compacts history can also use an explicit handoff to include the relevant Recall in its summary input and continue from a new epoch.

This design follows the exact replay, two-phase checks, shared Server database, and opt-in behavior defined in RFC 2199. Verify durable replay and measure a real-provider cache baseline first, then integrate harness usage and compaction. Both phases share the same session and state contract. [RFC 2199](../rfcs/2199-powercontext-gateway.md)

| Component | Responsibility |
| --- | --- |
| Harness | Own original history, return trusted conversation association, choose when and what to compact, and report the adopted history. |
| Gateway | Verify history extensions, restore exact positions, build the final model request, enforce Core verdicts, and forward model responses and usage. |
| Server | Persist epochs, Recall, and execution state in the existing database. Expose bounded state operations through private UDS. |
| Core | Check actual sends and releases against current authorization, dependencies, privacy, and retention rules. |

[#3251](https://github.com/oceanbase/powercontext/pull/3251) supplies the Server repository and development UDS foundation. The in-process experiment in [#2864](https://github.com/oceanbase/powercontext/pull/2864) supplies cross-turn restoration and per-block declaration regressions. [#2465](https://github.com/oceanbase/powercontext/issues/2465) tracks trusted association and single-writer execution. [#2831](https://github.com/oceanbase/powercontext/issues/2831) tracks historical restoration and [#3209](https://github.com/oceanbase/powercontext/issues/3209) tracks harness integration and compaction acceptance.

## Phase one · SQL-backed durable replay

### Session identity and replay records

A Session corresponds to one harness conversation for an authenticated principal in a deployment and Scope. A Session has one active epoch at a time. Server issues an opaque association handle, which a trusted host returns. Recovery verifies the handle, full identity, and that the current history extends the confirmed prefix. Process generation fences stale writes. A normal restart can rejoin a valid durable epoch.

Gateway computes a versioned linear HMAC chain over original history, including message order, roles, content, and tool call associations. The anchors exclude Recall added by Gateway. Identical text at different positions has distinct anchors. History edits, unconfirmed compaction, and incompatible protocol or target versions end the old replay boundary.

### Request classification and history association

Ordinary conversation and compaction are request modes. Durable replay is enabled separately at deployment level. An eligible protocol path must expose complete inspectable history, stable association, and supported native insertion positions. When the host owns injection, preserve its ownership and inherit no Gateway blocks. Client-supplied conversation IDs, model aliases, and arbitrary metadata can contribute to association or routing only.

| Request or state | Enhancement behavior |
| --- | --- |
| Explicit new conversation or append to an existing epoch | Commit at most one preparation result for a new user anchor. Read back an existing result and restore eligible historical blocks. Preparation interrupted before commit can be recomputed. |
| Tool continuation or reentry at the same anchor | Verify reply and tool call association, then reuse the exact block or empty result. Handling the same anchor again does not authorize another automatic model call. |
| No trusted association or host-owned injection | Inherit no old blocks. Apply the deployment's existing behavior for `check_only` and ordinary traffic without durable replay. |
| Existing enhancement association missing, expired, or carrying an invalid handle | Return an explicit boundary conflict. The host establishes a new epoch explicitly instead of treating unknown old state as a first preparation. |
| Edited, shortened, branched, or opaque history, or unconfirmed compaction | Stop replay for the old epoch. Establish a new boundary explicitly and prevent sends where the complete wire payload cannot be checked. |
| Titles and internal auxiliary requests | Keep existing classification. A request enters compaction mode only through verification by a host compaction adapter. |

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

The replay format distinguishes content, a known empty result, a missing record, and an unsupported version. A content record requires the original replay evidence issued by Core from `prepare_context(include_reuse=true)` on the negotiated durable path. A native position refers to the original user message structure. Gateway appends within the allowed tail of that message and preserves roles, native content block types, order, trust wrappers, and tool pairing. Compute final request offsets from the current render. Stop replay if the format is unknown, a key is unavailable, the position is unsupported, or an apparent duplicate injection cannot be attributed. Verify every existing block. Partial overlap never triggers trimming or rewriting.

Batch reads by complete identity and a bounded set of anchors, avoiding per-block UDS round trips and scans of all conversations. Bound entries, cumulative payload, the dependency set, and final model input. Reject enhancement at capacity to avoid silently dropping historical blocks. Enablement and upgrades use plan/apply/verify. Schema checks are read-only, and missing or unknown schemas leave durable enhancement unready. Disabling durable replay or switching the Gateway to `check_only` does not drop existing tables or delete their records. Existing records remain subject to authorized cleanup under the retention policy.

### Core reauthorization and complete-set checks

Phase one depends on a negotiated Core capability that crosses the existing five-minute reuse binding lifetime and 16-block limit within explicit budgets. On preparation, Core issues authenticated durable replay evidence for the exact bytes and their complete provenance. Evidence binds the deployment, principal, Scope, content digest and length, exact dependency identities and versions, and the hard retention deadline. Server retains the evidence with the block in the existing replay table. Core must be able to verify this evidence after process restart under the deployment's key and version policy. The existing short-lived binding alone does not qualify as durable evidence.

At `before_send`, Core uses the durable evidence to authorize the exact unchanged bytes at the declared native locations under current policy and dependency state. This issues a fresh, short-lived send grant for the final request. Expiry of an earlier short-lived binding does not prevent this check while the durable evidence remains valid. An expired hard retention deadline, revoked access, changed dependencies, or unverified evidence stops replay. Gateway keeps the stored bytes and evidence immutable and performs no new search or preparation for the old blocks.

Negotiate a complete-request budget covering block count, serialized bytes, dependency work, and final model input. The supported durable profile must admit at least 17 nonempty blocks when the other budgets fit. `before_send` validates all declared ranges in one final request and issues one request binding covering an ordered manifest digest for the exact evidence and locations. On the trusted check path, `before_release` receives that same manifest and the request binding, verifies the digest and attempt correlation, and rechecks current eligibility and retention for the complete set. The send deadline and response correlation deadline remain distinct. This keeps the request binding bounded as history grows. An incomplete or mismatched manifest, unsupported capability, or exceeded budget fails explicitly. The deployment keeps the existing checking path for traffic without durable replay.

### From readback to the actual send

1. Verify the active epoch, original history prefix, reply association, and actual model target. Batch-read verified anchors and restore historical Recall in message order. Prepare and persist the result for a new user anchor. Tool continuations reuse the existing result.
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

## Phase two · Usage forwarding and harness compaction

After replay correctness passes acceptance and the cache baseline is recorded, verify the whole `usage` path from provider to each target harness, then integrate compaction mode.

| Usage approach | When to use it |
| --- | --- |
| Native protocol forwarding | Default. Preserve provider JSON fields and streaming usage event semantics under the existing release boundary. |
| Cross-protocol mapping | Reuse protocol adapters. Map actual input, output, and cache fields according to protocol semantics and preserve missing values. |
| Separate context-window signal | For harnesses that only use local window estimates, capability negotiation can enable a separate host-side signal. Keep estimates separate from provider usage and count Recall included in the input once. |

For the same conversation, verify the usage received by the harness, the window metric it uses, and whether that metric triggers compaction. Cover non-streaming and supported streaming protocols, missing provider usage, and protocol conversion. Choose the approach that preserves reported usage and has evidence of host consumption.

For JSON, compare the client-visible usage object. For SSE and WebSocket, verify cumulative or terminal usage events, missing fields, and explicit zero according to the protocol, and confirm that the consumer counts a cumulative value once. The strict release path emits protected responses and usage only after approval. Usage from truncated, cancelled, or denied releases can feed existing internal observations. The host receives no fabricated terminal usage. Verify whether usage triggers compaction through real harness behavior.

### Compaction handoff

Default mode follows the ordinary conversation path and uses durable replay when configured. A trusted host explicitly identifies compaction mode and binds it to the active epoch, source history range, and handoff identifier. Server pins the source snapshot revision, the selected range, and a digest of the selected blocks. Gateway prefers adding the covered Recall to the host's existing summary request, preserving its trust level and applying both checks. Compaction uses the same Executor single-writer and uncertain-send rules.

The source snapshot revision tracks changes to the ordinary history boundary, reply association, committed preparations, and replay-affecting invalidations. Executor continues to use its own version checks for ownership and execution writes. Summary execution writes, including `Sending` and `ReleaseAuthorized`, do not advance ordinary history or the source snapshot revision. Before releasing a summary, Gateway persists its attempt identity and a content digest of the released summary under the handoff ID, linked to the successful `before_release` verdict. The adapter derives the digest from the approved output in its versioned representation and verifies that the summary adopted into new history matches that identity. The record contains the digest and no response body. Failed, unapproved, or unresolved summary attempts cannot authorize adoption.

For a harness that can fetch context before compaction, evaluate explicit retrieval against the same fixed snapshot. Both approaches use the same handoff contract. Compare actual model call counts, input and cache usage, latency, retention of essential facts, and successful adoption. Harnesses without a trusted range or adoption signal continue in default mode.

Both full and partial compaction create a new epoch after verified adoption. The host submits verifiable adoption evidence and the new history. Partial compaction carries forward only blocks with a verified mapping into the retained suffix and Core approval for use in the new boundary. If either check fails, report an explicit handoff failure so the host can reconcile a new boundary. Close the old epoch, create the new epoch, and carry forward retained blocks in the same transaction. Apply retention cleanup to covered blocks afterward.

The handoff commit is idempotent by identifier. The host can query the durable outcome after a lost reply. Under the same Session execution fence, the commit verifies the current source snapshot revision and the exact released summary and new history. A changed source snapshot or a conflicting or unresolved execution rejects the commit. Summary generation, failure, cancellation, unconfirmed adoption, and handoff expiry all leave old records intact. If the host has adopted the summary while the commit is pending, subsequent requests resolve the handoff before continuing the new history. Verify compaction input, adoption, retained suffix, conflicting writes, and restart recovery with a real harness.

Select the summary coverage by verified original prefix and explicit endpoints. Exclude duplicate blocks and records outside the epoch. The summary call keeps host instructions and tool associations and skips ordinary Recall preparation. An explicit host retrieval design that delivers Recall to the host must establish current authorization and complete checks for that delivery and show that the host supplies the same snapshot to the same summary call.

| Handoff boundary | Outcome |
| --- | --- |
| Compaction has not been sent or fails partway | Retain the active epoch and blocks. Cancel the handoff when failure is confirmed. Unknown sends follow Executor's unknown-outcome rules. |
| Summary was released and the host has yet to adopt it | The old epoch remains authoritative. Release and local delivery only establish a candidate summary. |
| Host adopted and Server commit is unconfirmed | Read or retry the original commit with the same handoff identifier. Adoption evidence binds the source snapshot revision, selected range, handoff ID, released summary identity, and new history. A success callback alone cannot commit an arbitrary summary. |
| Intervening write, duplicate, or late notification | An intervening change to the source snapshot causes a version conflict. Same-value commits return the durable outcome. Divergent or stale handoffs cannot overwrite an already established successor epoch. |
| Partial compaction retains a suffix | Build a one-to-one mapping from old anchors to new anchors using verifiable original messages and tool associations. Carry forward only exact bytes at compatible native positions with current Core approval. Gateway never rebinds an old binding itself. |

Ordinary requests use the new handle after commit. The host can look up the original handoff using the old handle and current authorization. A closed epoch remains closed to model execution. A request that already contains a summary must resolve the trusted handoff or explicitly establish another boundary before enhancement resumes.

### Rust interface boundary

Model the request mode as an enum. The trait interprets host-specific compaction ranges and adoption evidence. Authentication and capability negotiation happen before calling the adapter. Shared execution validates state, selects blocks, renders through `WireRenderer`, and delegates checks and sending to Executor. Protocol adapters continue to map usage.

```rust
pub enum RequestMode {
    Default,
    Compaction(CompactionRequest),
}

pub trait HarnessCompactionAdapter: Send + Sync {
    fn request_mode(&self, request: &TrustedHostRequest<'_>)
        -> Result<RequestMode, CompactionError>;

    fn adoption(&self, event: &TrustedHostEvent<'_>)
        -> Result<Option<CompactionAdoption>, CompactionError>;
}
```

An adapter extracts candidate facts from an authenticated request or event. Executor and Server still verify current identity, association, source version, range, summary, and adoption evidence. The protocol adapter owns usage projection for native streaming requests. Unmarked requests stay in default mode. Explicit compaction requests that fail verification stop before the send.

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
| Two requests contend for `E1` | Pause the first request after it takes execution ownership, then submit the second | Only the first can commit preparation and send progress | The second gets `409` before send. After resuming the first there is one provider call across both requests. |
| The `Q1` preparation transaction committed but its state acknowledgement was lost | Read back the exact result using the original operation identity. Separately try a different value at the same anchor | Commit the original `R1` and progress once. Reject the different value | Continue with one send after confirming the original commit. An unconfirmed control sends zero requests. Neither case creates a second preparation record. |
| Provider accepted the `E1` request and the full reply was not delivered | Stop Gateway before response completion. Restart and submit the same request | Resolve the remaining execution to `Unknown`. Create no new send record | Reentry returns `409` and `outcome_unknown`. Including the request before the fault, provider sees one call in total. |
| Sending was recorded but the connection failed with proof of no hand-off | Restore connectivity within the same Executor retry budget | Reuse committed preparation and record a new attempt after fresh admission | Provider receives only the recovered request. Each actual write has current admission. |
| The complete restored request exceeds the admission budget | Submit a continuation with valid history and all required Recall | Retain existing blocks and commit no sending state for this turn | Return a budget outcome. Provider receives zero calls, including any trimmed request that drops blocks. |
| An old block is missing or invalid and Harness receives a boundary conflict | Explicitly open a new boundary in the same chat, keeping `[Q1, A1]` and submitting `Q2` | Close `E1` and create `E2`. Commit `R2` for the new anchor. Carry no old block forward | Harness receives a new handle and retains chat history. Provider sees `[Q1, A1, Q2 + R2]` once, without `R1`. |
| The previous execution in `E1` is `Unknown` | Open a new boundary first, then decide separately whether to execute the previous turn again | Create a single `E2` and retain the unknown execution fact in `E1`. The boundary transition commits no new sending state | Provider receives zero calls during the transition. Only a separately initiated, valid model request can make another provider call. |
| `E1` has 16 nonempty blocks with independently verifiable bytes and valid hard retention | Wait past five minutes, restart Gateway, and submit turn 17 within all negotiated budgets | Retain the 16 original blocks and commit one new preparation | Both checks cover 17 blocks. Provider receives them once each at their original positions. No old anchor prepares again. |
| A required historical block has reached its hard retention deadline | Advance the test clock to the deadline and submit an otherwise valid continuation | Make no sending progress and leave expiry cleanup to the retention policy | Core denies reuse. Provider receives zero calls and Gateway does not prepare a replacement for the old anchor. |
| A send grant covers the full replay manifest | Remove or reorder one historical entry when presenting the manifest for release | Preserve the original send fact and record a known release failure | Core denies release. Harness receives no protected output or usage, and provider sees only the original call. |
| A replayed block is revoked while the response is in flight | Allow `before_send`, then revoke a historical dependency before `before_release` | Retain the original block and record a known release failure | Provider received one call. Harness receives zero protected output or usage, and there is no automatic retry. |
| The state-only transition from `E1` to `E2` commits and its acknowledgement is lost | Retry the same transition ID, send `Q2` separately, then interrupt delivery after the provider receives it and retry `Q2` with `E2` | Return the original `E2` handle and retain the unresolved execution in `E2` as `Unknown` | Transition and its retry cause zero provider calls. Retried `Q2` gets `409` and `outcome_unknown`. Provider receives one call in total. |
| Cache A/B runs the same multi-turn script in both arms | Alternate current-turn Recall control and SQL replay with cold, warm, and post-restart samples | The SQL arm commits normal preparation records. Retain paired usage, configuration, and biases for the experiment | Publish request and input token hit rates, coverage, total and uncached input, and cost. Attribute effects using comparable real-provider samples. Report insufficient data when none are comparable. |

### Phase two · Usage and compaction handoff

For compaction scenarios, seed confirmed `[Q1, A1, Q2, A2]` with `R1` and `R2` in `E1`. Let `S12` denote the summary of both turns and `S1` the summary of the first turn. The controlled provider captures summary input. Use two distinct factual markers to verify which Recall the model receives.

| Scenario and setup | Trigger or failure | Expected durable state | Observable acceptance |
| --- | --- | --- | --- |
| Release is approved in default mode | Return complete usage, explicit zero, and missing fields across ordinary JSON or streaming requests | Record the call and existing observations. Create no compaction handoff | Harness receives actual representable values, distinguishes zero from missing, and counts cumulative values once. Verify mapping semantics on cross-protocol paths. |
| Provider returns a complete result and Core denies release | Deny `before_release` for a response with usage | Record a known failure and create no automatic new attempt | Harness receives no protected body or usage. Provider sees one call in total. |
| Harness relies on local window estimation | Run the same conversation with native usage and then with a negotiated independent window signal | Usage and the window signal retain their own semantics | Observe which value triggers compaction in a real Harness and verify the estimate never enters provider usage. |
| Host adopts full compaction and only the summary writes execution state | Declare both turns, receive release-authorized `S12`, and submit adoption evidence and `[S12]` | Keep the source snapshot revision stable through summary execution. Verify the handoff-bound release before atomically closing `E1` and creating `E2`. Covered blocks enter retention cleanup | Summary input contains `R1` and `R2` with no new prepare. Sending `[S12, Q3]` with the new handle restores neither old block. |
| Partial compaction retains the second turn and Core still authorizes `R2` | Declare only the first turn, then submit adoption evidence for `S1` and `[S1, Q2, A2]` with verifiable retained messages and tool associations | Atomically close `E1` and create `E2`. Carry `R2` into the new anchor at its native position and schedule `R1` for cleanup | Summary input includes only `R1` as Recall. With the new handle, `[S1, Q2, A2, Q3]` restores `R2` once on retained `Q2`. |
| The summary was delivered and Harness continues using old history | Withhold adoption evidence and submit `[Q1, A1, Q2, A2, Q3]` with the original handle | Keep `E1` active, retain `R1` and `R2`, and advance the ordinary turn | Default mode continues and both historical blocks replay in place. New history with a summary alone requires handoff reconciliation first. |
| Host submitted adoption evidence and Server stopped before committing | First read back after recovery, then resubmit the same evidence with the original handoff ID | Only `E1` exists after the interruption. Resubmission commits closure, successor, and any retained blocks together | First readback has no `E2`. Successful resubmission returns a new handle without another summary call. |
| Server committed compaction and lost the acknowledgement | Restart and query the original handoff or resubmit with the same ID | Closed `E1`, the single `E2`, and any retained blocks can be read together | Exact resubmission returns the same new handle with no extra summary call. Resubmission with a different value conflicts. |
| A new ordinary turn advances the source snapshot in `E1` after summary release | Submit the original adoption evidence against that stale revision | Preserve new progress in `E1`. Create no successor and clean up no old blocks | Return a version conflict. Harness can reconcile from the current active boundary. |
| The source snapshot is unchanged but adoption cites a different summary or a different handoff | Submit adoption with the mismatched evidence | Preserve the active epoch and original blocks. Create no successor | Harness receives a handoff conflict even though the source revision matches. |
| The retained suffix in a partial compaction cannot be mapped | Submit new history with altered or reordered tool associations in its adoption evidence | Preserve `E1` and old blocks. Carry no blocks forward and create no `E2` | Return a history conflict. The submission yields no new handle. |
| Host cannot declare trusted coverage or adoption | Send an ordinary internal request and an explicitly declared, unverifiable compaction request separately | Neither request establishes a handoff | Ordinary internal traffic keeps its existing classification. Explicit invalid compaction fails before model send. |

Phase one uses a controlled provider to verify payloads and failures, and a real provider to measure cache behavior. SQLite, SeekDB, and OceanBase supply separate migration, concurrency, exact readback, and retention cleanup evidence. Phase two verifies usage consumption and compaction adoption with a real Harness and compares request enrichment against explicit prefetch on the same snapshot for actual cost and retention of facts.
