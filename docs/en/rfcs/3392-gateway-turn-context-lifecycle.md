---
title: "RFC 3392: Recall reuse within a user turn and the responsibilities of Gateway and Core"
description: "Treat injected context as turn history. Gateway owns model routes and Core checks access on new recalls and scans content. Retire five-minute proofs and two-phase execution approval."
---

- Proposal Name: `gateway_turn_context_lifecycle`
- Start Date: 2026-12-21
- RFC PR: [oceanbase/powercontext#3392](https://github.com/oceanbase/powercontext/pull/3392)
- Tracking Issue: [oceanbase/powercontext#3047](https://github.com/oceanbase/powercontext/issues/3047)

# Summary

[Issue #3047](https://github.com/oceanbase/powercontext/issues/3047) prompted a closer look at two-phase execution approval and the signed five-minute reuse proof shared by Gateway and Core. **The mechanism contradicts its own trust model. It cannot constrain a malicious Gateway or prove that a trusted Gateway sent the bytes Core checked. Yet it can cause a normally functioning Gateway to discard completed work during a tool loop.** See the reference implementation in [oceanbase/powercontext#3367](https://github.com/oceanbase/powercontext/pull/3367).

This proposal redraws the boundary between Gateway and Core. It treats recalled context as conversation history for the duration of a user turn, ending the practice of leasing it for a fixed period.

1. **Keep recalled context stable throughout a user turn.** Core checks access to the material on each new recall. Once injected, the text becomes part of the conversation history. While the turn record is available, tool continuations reuse the first result until the turn ends. Remove the five-minute reuse proof (reuse binding), two-phase send and release approvals, and the corresponding five-minute cache lifetime in Gateway.
2. **Make Gateway the single source of configuration for model routes and destinations.** Remove independent destination approval by Core, including `PC_GATEWAY_TARGET_BINDING=required`. Maintaining a single configuration resolves the drift reported in [#2460](https://github.com/oceanbase/powercontext/issues/2460) without cross-service approval.
3. **Limit privacy checks to content scanning.** Scans no longer approve model execution or validate historical proofs. When configured, scan the original request before recall and have Core scan the final recall block before returning it. Gateway joins the two parts without modifying either and sends the result directly to the model. In `enforcing` mode, only the output content is scanned before delivery.

**Limits and trade-offs.** Revocation of access to the material and changes to source files take effect on new recalls. They do not withdraw history already injected into an active tool loop. Operators also lose the ability to use a second configuration in Core to veto Gateway routing decisions.

---

# Motivation

## The incident that triggered this proposal. How did a 12-second model call hit a five-minute deadline and lose its answer?

The reproduction in [Issue #3047](https://github.com/oceanbase/powercontext/issues/3047) ran a real Core and Rust Gateway with the original five-minute lifetime. A local mock model provider let the test control when the response arrived.

- `0:00` — A user starts a task. Core retrieves material and issues a reuse proof valid for five minutes. Gateway injects the material and completes the first model call.
- `4:40` — The tool loop continues normally, reusing the same recalled content.
- `4:50` — A tool continuation passes the Core check before sending. Gateway sends the model request.
- `5:02` — Just 12 seconds later the model returns a complete HTTP 200 response. During `before_release`, Core finds that the original proof issued at `0:00` has expired and withholds the result. Gateway returns `HTTP 409 (context-refresh-required)` to the client. **The completed answer or next tool instruction is lost.**

Neither the material nor the permissions changed. Even with inference privacy protection set to `disabled`, deployments with Scope access control enabled still use the managed path. The failure occurs when a request admitted for sending crosses the expiry of the original proof. The inference is wasted, and a client retry may incur a second charge. Gateway also evicts the local cache entry after five minutes. Tool continuations do not normally repeat recall, so even releasing the response at `5:02` could leave the next continuation without the original context.

## Three mismatches in the original design

Treating #3047 as a short timeout invites fixes such as extending the TTL, renewing before sending, signing the admission time, or repeating recall and comparing bytes after release fails as in [#3048](https://github.com/oceanbase/powercontext/pull/3048). Each preserves the underlying contract. The original RFCs and implementation history reveal three problems with that contract.

### 1. The checks cannot constrain a malicious Gateway but disrupt a trusted one

After receiving the recall result, Gateway had to submit the assembled request and signed proof to Core. At `before_send`, Core checked the exact bytes and placement of the injected text. After the model responded, Gateway returned the send approval to Core. At `before_release`, Core checked that the request, identity, Scope, and destination matched.

Consider what this protocol can establish under each trust assumption.

- **If Gateway is malicious or untrusted, the protocol cannot constrain it.** By the time `prepare` returns, Gateway has the plaintext, the upstream credentials, and the network connection. Calling `check` and honoring its decision both depend on Gateway. Core can check a submitted request but cannot prove that those bytes went over the network. [RFC 2086](https://github.com/oceanbase/powercontext/pull/2086) acknowledges this limitation of remote checks. Full protection depends on a trusted component at the point of transmission.
- **If Gateway operates normally and is trusted, repeated approvals still cannot prove what went over the network, yet they can break valid calls.** A single trusted process inserts the recall block verbatim and delivers the response to the corresponding request. Truncation or a mismatched response calls for fixing and testing assembly and request handling. The [#2307 review](https://github.com/oceanbase/powercontext/pull/2307#discussion_r4438390315) explicitly distinguished fault injection with a malformed peer from responses observed from the real Core. The original design introduced a five-minute reuse proof to support stateless revalidation by Core (see [#2264](https://github.com/oceanbase/powercontext/pull/2264), [#2311](https://github.com/oceanbase/powercontext/pull/2311), and [#2313](https://github.com/oceanbase/powercontext/pull/2313)). These sources give no reason why a tool loop should be subject to a five-minute limit. After [#2457](https://github.com/oceanbase/powercontext/pull/2457) added support for disabling privacy protection, the managed path still required a proof. That requirement eventually caused Gateway to discard completed work in normal use.

### 2. Treating established conversation history as a live lease that needs constant renewal

Agent-assisted coding and tool use do not require the strong consistency of a database transaction. Consider an agent that reads file A through recall or a tool, edits A with another tool, runs tests, and continues reasoning.

- When the client (the Harness) uses `read_file`, a later edit normally leaves the earlier read in the transcript. The same principle applies to recall. **Material that the agent had permission to retrieve becomes part of the conversation history once injected. It explains the starting point for later decisions.**
- Rechecking the age of a five-minute proof or the current file digest after the model has consumed the context, perhaps even after it has returned a result, does nothing to preserve that history. It conflicts with normal file edits. This also explains why [#3048](https://github.com/oceanbase/powercontext/pull/3048) can still withhold a completed answer. Its recovery path repeats recall and requires the entire request to match byte for byte, which fails if an edit changes the recalled text.
- [#2425](https://github.com/oceanbase/powercontext/pull/2425) introduced revalidation when a file digest changed. Discussing a public 66-task benchmark in a [comment on #2425](https://github.com/oceanbase/powercontext/pull/2425#issuecomment-6595262866) and a [design note on #2405](https://github.com/oceanbase/powercontext/issues/2405#issuecomment-6595490836), the author reported no measured cost benefit from code injection alone and suspected that refreshing the block after file changes disrupted prefix caching. The recommendation was to **keep historical injections like previously read file contents and check freshness only at first preparation**. The reuse contract remained unchanged at the time.

### 3. Using cross-service approval to reconcile two sources of model routing configuration

The original design also asked Core to approve which model service Gateway would contact. The history explains how that responsibility evolved.

- [RFC 2199](https://github.com/oceanbase/powercontext/blob/master/docs/en/rfcs/2199-powercontext-gateway.md) placed upstream addresses and credentials in Gateway configuration. The model policies in [RFC 2086](https://github.com/oceanbase/powercontext/pull/2086) cover both background memory extraction and embedded inference in Core, as well as execution phases and destination checks for Gateway. Keeping the protections for Core’s own work does not require Core to approve the destination of every ordinary Gateway request.
- [#2460](https://github.com/oceanbase/powercontext/issues/2460) identified a **configuration drift** problem. When both services held addresses, an operator could change the URL in Gateway and miss the corresponding change in Core. The issue did not claim an attack or disclosure had occurred. The [#2630 review](https://github.com/oceanbase/powercontext/pull/2630#discussion_r4726687150) also confirmed that production code on both sides of the change ignored the test’s `x-upstream-url` header.
- [#2630](https://github.com/oceanbase/powercontext/pull/2630) required Gateway to use a destination supplied and approved by Core. Some deployments with access control disabled, existing upstream settings, or environment proxies could no longer operate as configured. [#2920](https://github.com/oceanbase/powercontext/pull/2920) reverted that change in full before release. [#2925](https://github.com/oceanbase/powercontext/pull/2925) made this path opt-in with `PC_GATEWAY_TARGET_BINDING=required`. The default `compatible` mode continued using the Gateway address.

**A single configuration eliminates drift between the two copies.** Gateway already owns model routing, upstream addresses, and credentials. Making it the single source of configuration removes the need for cross-service destination approval on every request.

---

# Guide-level explanation

## How responsibilities and request flows change

| Component | Responsibility under the proposal | Work removed |
| --- | --- | --- |
| **Harness** | Execute tools, advance the reasoning loop, and maintain the client-side conversation history | — |
| **Gateway** | Authenticate incoming requests, **own model routes and destination addresses as the single source of configuration**, manage upstream credentials and concurrency limits, **cache and inject recall blocks verbatim per user turn**, send model requests, and deliver results | Maintain a five-minute cache TTL and request send and release approvals from Core |
| **Core** | Handle **new recalls** by checking current Scope and material access and selecting and assembling context. Perform configured **privacy content scans**. Manage its own inference, including memory extraction, embedding, and reranking | Issue and revalidate reuse proofs, approve Gateway destinations, or authorize sends and releases |

**Ordinary mode (`disabled`) before and after the change**

```text
[Old managed path with Scope access control enabled and privacy disabled]
User request ─▶ Gateway ─▶ Core recall (issue a five-minute reuse binding)
                        ─▶ Core before_send approval (proof, dependencies, injected bytes, destination)
                        ─▶ Model inference
                        ─▶ Core before_release approval (proof and dependencies again → HTTP 409 and a lost answer if the proof expired during generation)
                        ─▶ Return to Harness

[New direct path with separate responsibilities]
User request ─▶ Gateway ─▶ Core recall (check current Scope and material access)
                        ─▶ Gateway caches and injects the block for the turn ─▶ Model inference ─▶ Return to Harness
Tool continuation ─▶ Gateway reuses the original block with no approval round trips ─▶ Model inference ─▶ Return to Harness
```

## An eight-minute task to change a port

A user asks the assistant, “Change the development service’s default port from 8123 to 9123, update the project documentation, and run the tests.”

1. **10:00 (new turn and recall authorization).** Gateway receives the request. Core checks whether the identity Gateway uses to call Core can read the project Scope and the relevant material. It returns the line “The default port is 8123” from the project documentation. Gateway injects the original text, caches it for the current turn, and sends the request to the model.
2. **10:03 (a tool edits the source file).** The model requests a file edit. Gateway delivers the tool call to the Harness, which changes the configuration and documentation to 9123 and sends back the tool result. The model then asks to run tests.
3. **10:08 (reasoning continues after five minutes).** The tests finish. Eight minutes have passed since the first recall and the source file has changed. Gateway **still reuses “The default port is 8123” from 10:00** alongside the tool result “Changed to 9123” and the test results. The model can explain what changed and give its final summary.
4. **10:09 (a new turn and fresh recall).** The last branch has delivered its final answer and Gateway has released the turn cache. A new user question begins a fresh turn even if it repeats the previous question verbatim. If recall is needed, Core prepares context with the current permissions and material.

> **The principle** is that access control determines what can be read now at **each new recall**. The turn cache preserves what the model has already seen throughout **the same user turn**.

## How the four privacy modes work

With privacy protection enabled, Core authenticates the caller and checks Scope access. Its check endpoint then performs **content scanning** without renewing proofs or approving destinations.

```text
[Enforcing privacy mode]
Render the non-recall input (protocol conversion, history, user input, tool definitions, tool results, instructions)
  ─▶ ① Scan the complete original request before recall. Stop on failure to prevent disclosure during recall.
  ─▶ ② Core retrieves and scans the final rendered block. Tool continuations reuse history and skip this step.
  ─▶ ③ Gateway joins the parts verbatim in a fixed format without a third full-request scan.
  ─▶ ④ Call the model.
  ─▶ ⑤ Scan only the model output. Do not revalidate proofs or source file versions.
  ─▶ Return to Harness
```

**Why must input scanning precede recall?** Recall itself can call external embedding, query rewriting, or disambiguation models. A scan after recall could detect prohibited data only after it had left the system.

All four configuration values retain their names and remain distinct.

| Privacy mode | Scan original request before recall | Core scans final recall block | Scan model output before delivery | Rule match or scan failure |
| --- | --- | --- | --- | --- |
| `disabled` | No | No | No | Proceed normally |
| `shadow` | Observe only | Observe only | No | Allow sending and delivery, record diagnostic observations |
| `advisory` | Observe only | Observe only | No | Same behavior as `shadow`, with a distinct configuration value and diagnostic mode name |
| `enforcing` | Must pass | Inject only if the scan passes | Must pass | Handle each failure at the point described below |

In `enforcing` mode the three failure cases have distinct outcomes.

- **Original request rejected or scan failed.** Stop before recall or any model call.
- **New recall block rejected or scan failed.** Do not return the block to Gateway or inject it. Record the reason without logging the rejected text. **Never report or cache this failure as a successful empty recall.** The original request has passed its scan and can continue without enhancement.
- **Model output rejected or scan failed.** Do not deliver the answer or tool arguments to the Harness, and do not call the model again automatically. Output scanning prevents prohibited content from reaching the recipient. It cannot retract data already sent upstream.

---

# Reference-level explanation

## 1. What the proposal removes and what it retains

The proposal removes the mechanisms below. **It does not reintroduce them through `admitted_at`, complete dependency snapshots, epochs, leases, policy version tokens, or another fixed lifetime.**

| Removed mechanism | New contract |
| --- | --- |
| Context reuse proof (reuse binding) and expiration time | No component issues, carries, or verifies a reuse proof |
| Core send and release approvals for Gateway | Ordinary mode makes no approval RPCs. Privacy modes only scan content |
| Fixed five-minute lifetime for the Gateway replay cache | Turn completion and capacity limits govern retention. Entries have no age-based TTL |
| Revalidation of historical recall sources, versions, file digests, and dependency snapshots | Injected content remains unchanged as part of the conversation history |
| Renewal before sending, fresh recall on expiration, and reauthorization after a failed release (as in #3048) | None of these steps is necessary |
| Duplicate Core checks of Gateway model destinations and permission to invoke a model | Gateway route configuration is the single source of truth |
| Third privacy scan of the entire assembled request | Scan the original request and final recall block separately, then join them without changing their contents and send the result directly |

**The following capabilities remain in place.** Gateway still authenticates clients, and Core still authenticates HTTP requests. Each new recall checks Scope and material access. Model API keys, concurrency limits, and output size limits still apply. Conversation capture still deduplicates content and excludes injected blocks, but no longer depends on release approval. Prefix extraction follows the privacy rules for a new model request and carries no old reuse proof. Core retains its model configuration and in-process transport protections for its own inference tasks, including memory extraction.

## 2. Turn cache lifecycle, concurrent branches, and revocation across conversations

### Turn keys and conversation identity

Gateway identifies a user turn by `(Scope, conversation ID, digest of history through the last user message)`. Appending tool calls from the model and tool results from the Harness leaves the turn key unchanged.

- The Harness should supply a stable `X-PowerContext-Conversation-ID`. For requests carrying the full message history, Gateway can still infer conversation identity using the existing rules.
- Independent conversations with identical openings and requests that continue solely through `previous_response_id` or `conversation` require an explicit conversation ID.
- When Gateway cannot identify the conversation, a combined deployment skips injection by default. With `PC_GATEWAY_INJECTION=on` explicitly set, Gateway prepares context independently for each new user request. Later tool continuations may not match the same turn.

### Turn state transitions

| Event | Gateway behavior |
| --- | --- |
| First successful preparation, including an empty result or a decision to skip recall under the policy | Cache the first result and reuse it byte for byte on tool continuations in the same turn. Reuse empty results too, so that new material cannot suddenly change the history prefix midway through the turn |
| Preparation is denied (401/403/404), fails, or returns a malformed response | Omit the injection for this request. **Do not cache the failure as a successful empty result. Never clear the turn caches of other active conversations in the same Scope** |
| Injection would exceed the request size limit | Omit the block so the original request can proceed. Record the omission for this turn so a shorter tool result cannot cause the block to appear later |
| Parallel tool calls within one turn | All branches share one preparation result. Gateway coordinates only the preparation step. Upstream model requests can run concurrently |
| The model returns a tool call, or some parallel branches are still active | Retain the turn cache. The end of a tool call response stream does not end the user turn |
| The last branch delivers its final answer | Immediately release the turn cache and omission markers. Native Chat SSE uses end markers in the stream without waiting for the upstream connection to close. Truncating a very long response in the stream buffer does not affect this decision |
| The connection breaks before the final result is delivered | A client retry can still hit the cache. Gateway continues to prohibit automatic retries when the outcome of a send is uncertain, to avoid duplicate charges |

### Capacity limits and revocation isolation across conversations

- **In-process capacity management.** The cache lives only in Gateway memory. It retains the existing limits of 1,024 entries overall and eight turns per conversation within each Scope, with FIFO eviction and no time-based expiration. If capacity eviction, a process restart, an instance switch, or a client history rewrite causes a cache miss, a tool continuation omits the injection. Gateway does not rewrite history by fetching new material. A model request already in flight can complete and deliver its result without the cache.
- **Revocation isolation.** Suppose an administrator revokes read access to a Scope. In ordinary mode, Core denies `prepare` for a new conversation B in that Scope. Gateway omits the injection for B and can send the original request without enhancement. **It preserves the history cache for conversation A, whose tool loop is still running.** The revocation also applies to fresh recall on A’s next user turn. In `enforcing` mode, every mandatory scan still requires current authentication and Scope access. Revocation may therefore block a send or release at the scan endpoint. This does not revalidate a historical reuse proof.

## 3. Gateway as the single source of model routing configuration (resolves #2460)

- Each Gateway route or channel defines its upstream URL, protocol, and server-side API key. These settings are the **single source of truth** for outbound model destinations.
- Clients can choose only among allowed route names. No request header can supply a custom upstream URL, and Gateway does not follow upstream HTTP redirects to a different destination.
- Operators can verify where data goes by checking the Gateway configuration alone. This eliminates the configuration drift in which Core expects internal service A while Gateway actually sends to external service B. If an administrator misconfigures a Gateway route, however, Core no longer has a second configuration to catch the error.

## 4. Contract for separate privacy scans

1. **Input scans cover the complete logical text.** Gateway first completes all protocol conversions that affect what the model sees. It submits the entire message history, user input, tool definitions, tool results, and instructions for scanning. Core decodes and joins logical text according to the protocol, including sensitive terms split across nested JSON fragments. Tool continuations, internal requests, and prefix extraction follow the same input scanning rules.
2. **Core scans the final recall block.** Core scans the text to be injected after all summarization and formatting are complete. Scanning the underlying memory entries alone is insufficient. Continuations in the same turn reuse the approved historical block without scanning it again.
3. **Gateway joins the parts in a fixed format without changing their contents.** Gateway uses lossless encoding and joins the parts as `recall block + "\n\n" + original text`. It adds no unchecked dynamic text after scanning and performs no third scan of the full request.
4. **Output scanning and streaming.** In `enforcing` mode, Gateway buffers the response, reconstructs the complete text and tool arguments according to the protocol, and delivers them only after they pass the scan. In `shadow` and `advisory` modes, Gateway forwards native Chat SSE in real time and continues to buffer and replay Responses streams. An unknown privacy mode never defaults to allowing the request. Gateway does not support switching privacy modes at runtime and migrating existing in-memory cache entries.

## 5. Breaking API changes, migration, and validation

This proposal introduces **breaking changes** to the Core HTTP API and some configuration settings. The Chat Completions and Responses interfaces used by the Harness remain unchanged. No database schema migration is necessary. Upgrade Server, Gateway, the SDK, and internal callers together.

| Area | Migration steps |
| --- | --- |
| Environment variables and routing | Configure upstream routes and credentials in Gateway, then remove `PC_GATEWAY_TARGET_BINDING`. Keeping `required` causes startup to fail so that the expected restriction cannot silently disappear. Gateway still starts with `compatible`. Remove `PC_GATEWAY_DEGRADE`. The four privacy modes now determine how to handle failures |
| `POST /v1/context/prepare` | Limit this endpoint to context preparation. Remove `include_reuse`, the reuse proof in the response, and `validate_reuse`. Keep ordinary preparation options and unrelated receipts |
| `POST /v1/context/check` | Upgrade to `powercontext.context-check.v2`. Supply `scope_id`, `phase`, `protocol`, and `payload`. The phases `before_send` and `before_release` identify input and output scans only. Output checks also require `completion` and, when conversion changes response bytes, `upstream_payload`. Remove destination approvals, request correlation bindings, and expiration fields. In `enforcing` mode, verify that the decision explicitly allows the content and coverage is complete |
| Permissions and monitoring | Remove `X-PowerContext-Resolve-Target` and the SDK option `resolve_target`. Stop granting or checking `gateway.invoke` and `gateway.user`. Existing audit records remain readable. Use `released` and `response_ready_ms` in monitoring and stop recording ordinary delivery as Core approval |

**Acceptance coverage and observed results.** The [#3367](https://github.com/oceanbase/powercontext/pull/3367) reference implementation underwent [independent verification](https://github.com/oceanbase/powercontext/pull/3367#issuecomment-7890088523) with a real Core and Gateway and a controlled mock model provider. In ordinary and `enforcing` modes, Chat and Responses requests sent at 291 seconds returned successfully at 309 seconds, with exactly one model call each. Subsequent tool continuations preserved byte-identical injections. Verification also covered revocation, single and parallel tool branches completing over native Chat SSE in `shadow` and `advisory`, empty recall, and retry after interruption. Acceptance also requires that a tool editing the source file leave history intact. Separate [cross-conversation](https://github.com/oceanbase/powercontext/blob/10d8fac1e63ebcd96dee4e8e199653b75014a278/gateway/crates/pc-gateway-core/tests/executor_semantics.rs#L4391) and [long-stream regression tests](https://github.com/oceanbase/powercontext/blob/10d8fac1e63ebcd96dee4e8e199653b75014a278/gateway/crates/pc-gateway-app/tests/independent.rs#L964) use controlled peers. They cover 401/403/404 responses leaving other active conversations in the same Scope intact and streaming responses larger than 1 MiB, respectively. A mock upstream cannot establish real commercial model latency or cache billing behavior.

---

# Drawbacks

1. **Revocation and source edits do not apply retroactively to active turns.** Until the user turn ends, tool continuations can still send previously injected material to the model. This design cannot directly meet a requirement to stop a running tool loop from sending old context within milliseconds of revocation.
2. **No second service catches a misconfigured Gateway route.** Although the previous mechanism could not constrain a malicious Gateway, `PC_GATEWAY_TARGET_BINDING=required` let Core independently specify the upstream address for each send. The correct upstream address now depends entirely on Gateway configuration.
3. **Exact matches across the `\n\n` boundary can be missed.** If a prohibited literal spans the end of the recall block, the two newlines, and the start of the original request (`甲\n\n乙`), separate scans miss that combination. Output scanning in `enforcing` mode also still requires buffering the full response, increasing time to first token compared with streaming.
4. **The in-process cache has no TTL or persistence.** If a client disconnects unexpectedly and leaves a turn unfinished, its entry remains until capacity eviction or a process restart. The memory cache cannot migrate conversations across restarts or instances.

---

# Rationale and alternatives

The proposal separates two questions that the previous design treated as one. Each calls for a different answer.
- **What is injected context?** It is **historical input** that the model has already seen in this turn. Treating it as a live lease would require checking it for strict consistency against the underlying store at every step.
- **What ensures reliable execution by Gateway?** Tests of the trusted Gateway itself and a **single source of routing configuration**. A cross-service protocol that asks Gateway to attest to its own behavior cannot constrain a malicious Gateway and can interrupt legitimate requests.

The following alternatives illustrate the trade-offs.

| Alternative | What it would solve | Why we rejected it |
| --- | --- | --- |
| Extend the five-minute TTL or renew automatically before sending | Reduce the chance that a short inference crosses the deadline | Long tasks can still cross the new deadline. All the complexity of proofs and two-phase approval remains without meaningful protection against a malicious Gateway |
| Sign the admission time `admitted_at` into the request proof | Preserve the response to the model call that crosses the five-minute mark | The next tool continuation is a new request. Cache expiration and dependency revalidation still conflict with retaining history |
| Embed a complete snapshot of material versions and file digests in the request proof | Compare the underlying material precisely at send and release time | The snapshot adds substantial state and **cannot distinguish an unauthorized external change from an agent tool editing a file exactly as the user requested** |
| [#3048](https://github.com/oceanbase/powercontext/pull/3048) repeats recall and compares the full request byte for byte after release is denied | Recover the result if the material and permissions are unchanged | Recovery adds up to three calls to Core. If a file edit or a new memory changes the recalled bytes, the completed answer is still withheld |
| Run recall on every tool continuation | Retrieve updated material | This can rewrite the starting point of the conversation, disrupt model prefix caching, and increase retrieval work |
| Remove the five-minute deadline but keep `required` destination approval | Keep Core in charge of centrally providing model destinations | Every send still depends on a round trip to Core. Direct routing and Core-supplied routing require separate configuration and failure handling indefinitely. No demonstrated need for centralized control of multiple gateways currently justifies this cost for all deployments |
| Keep a third privacy scan of the assembled request | Catch prohibited strings spanning the `\n\n` separator | Every request transmits and scans the entire conversation history and tool results twice to cover combinations spanning that boundary |

---

# Prior art

- **[RFC 2086](https://github.com/oceanbase/powercontext/pull/2086) and [RFC 2199](https://github.com/oceanbase/powercontext/pull/2199)** established the original division between Core inference protection and Gateway execution of model requests. This proposal simplifies the Gateway execution approval and reuse contracts on the premise that Gateway is trusted.
- **[#2416](https://github.com/oceanbase/powercontext/pull/2416)** introduced reuse of the first recall result for tool continuations within a user turn to stabilize prefix caching. It retained the five-minute proof lifetime. This proposal keeps per-turn reuse and removes the time-based lease entirely.
- **[#2425](https://github.com/oceanbase/powercontext/pull/2425) and the [#2405 discussion](https://github.com/oceanbase/powercontext/issues/2405#issuecomment-6595490836)** record the author's proposal after testing to treat earlier injections like file contents an agent has already read. Check them at first injection, then leave them intact when the source file changes. This proposal makes that behavior an architectural contract.
- **[#2460](https://github.com/oceanbase/powercontext/issues/2460), [#2630](https://github.com/oceanbase/powercontext/pull/2630), [#2920](https://github.com/oceanbase/powercontext/pull/2920), and [#2925](https://github.com/oceanbase/powercontext/pull/2925)** trace the drift between two model destination configurations, the rollback of mandatory Core destination binding after it broke ordinary deployments, and its return as an opt-in setting. This proposal ends the need for parallel paths by making Gateway the single source of configuration.
- **[#3267](https://github.com/oceanbase/powercontext/pull/3267)** allowed Gateway to skip two-phase approval when both privacy protection and Scope access control were disabled. This proposal separates permission to read material from responsibility for executing model calls, so enabling Scope access control no longer requires two-phase approval.

---

# Unresolved questions

Before merging this proposal, maintainers should confirm three changes to the architectural contract.

1. **Historical context and the limits of revocation.** Check material access on **each new recall**. Allow active user turns to reuse previously injected history without revalidating historical proofs or source file digests at send or release time.
2. **Sole ownership of model routing.** Make Gateway the single source of configuration for model addresses, routes, and credentials. Remove Core's two-phase approval of Gateway execution and `PC_GATEWAY_TARGET_BINDING=required`.
3. **Boundaries of separate privacy scans.** Scan the original request before recall, have Core scan the final recall block before returning it, then join both parts without modification and send directly. Drop the guarantee of matching literals that span the `\n\n` separator.

If an existing production deployment depends on an old mechanism and has no viable substitute, please describe the specific use case during review so we can agree on a migration path.

---

# Future possibilities

The following work is deliberately outside the scope of this proposal and can proceed independently as needed.

- **Restoring context across turns, restarts, and history compaction** (related to [#2831](https://github.com/oceanbase/powercontext/issues/2831) and [#2465](https://github.com/oceanbase/powercontext/issues/2465)) requires the host protocol to define how to identify the same span of compacted history and explicitly report a cache miss to the caller. This proposal introduces no persistent conversation store.
- **Broader streaming support** could build on real-time forwarding of native Chat SSE in `shadow` and `advisory` to explore streaming Responses directly and checking output incrementally in `enforcing` mode.
