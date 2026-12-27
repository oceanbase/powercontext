# #3047 Fix Plan: Simplify Context Reuse and Privacy Checks

This plan defines the target behavior, scope, and acceptance requirements for the PR that fixes [Issue #3047](https://github.com/oceanbase/powercontext/issues/3047). The fix is completed in one PR: remove context reuse credentials, send and release approvals, and the Gateway's associated five-minute cache lifetime. Ordinary mode executes model calls directly; privacy modes check content at explicit points.

All four configuration values, `disabled`, `shadow`, `advisory`, and `enforcing`, remain available. In this plan, `shadow` and `advisory` behave identically. They are neither merged nor renamed, and no notification or approval features are added to distinguish them.

## 1. Problem and Fix Objectives

The reproduction in #3047 shows that the context credential reused by a tool continuation is still valid when the request is sent, but expires while the model is generating. The model has successfully returned, yet Core rejects the old credential during the release check. The Gateway ultimately returns `context-refresh-required` without delivering the answer. This reproduction uses real Core, a real Gateway, a deterministic local model service, and the unchanged five-minute lifetime. It does not establish a problem with any real model provider.

The managed path in the reproducer also evicts recalled context five minutes after preparation. A tool continuation that misses the cache skips recall and injection. Dropping only the release check would still lose the original injection. The independent path already retains context for the active turn and shares it across parallel tool calls. Preserve that behavior until the last branch completes.

The fix must ensure all of the following:

- A model request that has already been sent, and its response, are not reauthorized, withheld, or regenerated because a recall credential expires or the source material changes.
- A tool loop within the same user turn does not lose or refresh its recalled block merely because five minutes have elapsed.
- Privacy checks retain a clearly defined responsibility for checking content and no longer grant permission to use context or approve model calls.

For example, content from file A is recalled at 10:00, a tool modifies A at 10:03, and the model continues reasoning at 10:08. The original recalled block represents what was seen at 10:00; the tool result represents the later change. Both are historical inputs. The Gateway does not reread A to invalidate the earlier input, nor does it discard the answer because eight minutes have elapsed. When a later operation needs new recall, it selects the material available at that time.

## 2. Responsibilities and Removal List

| Component | Responsibility |
| --- | --- |
| Harness | Execute tools, advance the reasoning loop, and manage and compact client conversation history |
| Gateway | Ingress authentication, request parsing, model routing and credentials, content assembly, model transport, timeouts and cancellation, and response delivery |
| Core | Check Scope and material access permissions during recall, select and organize context, and perform the privacy content checks required by configuration |

When Core makes its own internal calls for memory extraction, embedding, reranking, and similar operations, it continues to manage its own model configuration and inference protection. Core no longer performs duplicate approval of model calls initiated by the Gateway.

This change removes the following mechanisms and their direct dependencies:

| Removed item | Target behavior |
| --- | --- |
| Core's duplicate admission checks for the Gateway's model target and eligibility to make a model call | The Gateway manages its own model calls |
| Context reuse credentials, send approvals, release approvals, and associated validity periods | These permissions are no longer issued, carried, or validated |
| The Gateway's fixed five-minute replay lifetime | Recalled blocks do not automatically become invalid with age |
| Revalidation of historical recall sources, versions, file digests, and complete dependencies | Content already used retains its historical meaning |
| Renewal before sending, and renewed recall and approval after expiry | These recovery flows are no longer needed |
| A third privacy scan of the entire assembled request | The original request and recalled block are checked separately, then assembled and sent directly |

Do not replace these mechanisms with `admitted_at`, complete dependency snapshots, epochs, leases, policy-version tickets, or another fixed lifetime. What is removed is permission for model execution and context reuse, not HTTP authentication, model API keys, or recall access permissions.

## 3. Ordinary Mode Flow

Ordinary mode corresponds to `disabled`:

> Gateway ingress processing → Core recall → Gateway injection → model call → return to the Harness.

1. The Gateway performs existing authentication, format checks, model routing, and execution limits.
2. When new recall is needed, Core first checks Scope and material access permissions, then selects currently available material and returns ordinary context.
3. The Gateway stores the result according to existing session and user-turn rules, injects it exactly, and calls the model.
4. The model returns an answer or tool call, which the Gateway passes directly to the Harness.
5. The Harness executes tools and submits their results. When the Gateway finds a cache entry for that turn, it continues using the original recalled block without recalling again because time has passed or the source material has changed.

Ordinary mode does not ask Core to approve sending or release, and does not perform privacy scans. Normal empty recall and ordinary retrieval failures retain the existing handling without augmentation.

## 4. Privacy Mode Flow

### 4.1 Check Locations

The sequence for `enforcing` is:

> Prepare non-recall input → check the complete original request → Core recalls and checks the final recalled block → Gateway injects it faithfully → call the model → check output content → return to the Harness.

**The original request is checked before recall.** The check covers all non-recall input that will be sent out in this request, including historical messages, tool results, tool definitions, and guidance already added by the Gateway. Protocol transformations that change model-visible content also complete before this step. Recall and related external calls, such as embedding and disambiguation, begin only after the check passes.

**Core checks the final recalled block.** The check runs after processing such as summarization and formatting, and before returning the content. Checking only the underlying raw memories does not replace checking the final recalled block.

**The Gateway assembles content faithfully.** Once both parts have been checked, the Gateway performs only fixed concatenation and faithful encoding. It adds no unchecked dynamic text and does not send the entire assembled request to Core for another scan. Keep the implementation and behavior tests for exact injection; do not use cross-service credentials to prove injection.

**Output checks concern content only.** `enforcing` retains existing privacy checks for answers, tool arguments, and similar content. Output checks do not receive send permissions, check recall lifetimes, read current versions or dependencies of historical material, or reapprove model targets.

Input checks run for every actual model request, regardless of whether that request performs recall. Tool continuations, internal requests, and prefix extraction check their complete input at the same points even when they do not perform recall. Core's internal model calls continue using its existing inference protection.

### 4.2 Four Configuration Modes

| Mode | Original request | Newly recalled block | Model output |
| --- | --- | --- | --- |
| `disabled` | No scan | No scan | No scan |
| `shadow` | Observe without blocking | Observe without blocking | No additional filtering |
| `advisory` | Observe without blocking | Observe without blocking | No additional filtering |
| `enforcing` | Continue only after the check passes | Allow injection only after the check passes | Deliver only after the check passes |

`shadow` and `advisory` retain their respective configuration values and mode names in observation results, with identical execution behavior. No extra notices, review suggestions, or approval flows are added. The mode continues to come from trusted deployment configuration; client requests cannot temporarily disable it, and no per-request mode approval is added. An undetermined mode must not be interpreted as `disabled` by default. This change adds no capability to switch privacy modes at runtime and migrate existing cached context.

### 4.3 Failure Behavior

| Condition | Behavior |
| --- | --- |
| In `enforcing`, the original request matches a deny rule, or a required input scan does not complete | Do not begin recall or send the model request |
| In `enforcing`, the recalled block is rejected, or its check cannot complete | Do not return that block to the Gateway or inject it into the model request; the original request that has passed its check may continue through the existing path without augmentation |
| Normal empty recall | Continue execution and store the empty result according to existing rules to avoid repeated retrieval |
| Ordinary retrieval failure | Retain existing behavior without augmentation; this change adds no blocking |
| In `enforcing`, output is rejected, or a required output scan does not complete | Do not deliver that output or call the model again |
| In `shadow` or `advisory`, a rule matches or observation fails | Add no blocking of sending or delivery |

When a recalled block is not injected for privacy reasons, report the reason through existing diagnostics. Do not present it as normal empty recall or cache it as a successful empty result. Do not add new prompts, degradation state machines, or user confirmation flows. Diagnostics continue to follow existing body-free recording rules and do not record rejected content.

### 4.4 Contract for Separate Checks

The original request and final recalled block must each be checked as complete logical text, including concatenation of their internal text parts and any necessary decoding. The checks must not be reduced to inspecting individual JSON strings.

The Gateway currently uses a fixed injection format of “recalled block, two newlines, original text.” The new contract no longer promises to match arbitrary prohibited strings spanning the boundary between the original request and recalled block. Migration documentation explicitly describes this semantic change; do not add a third scan of the entire assembled request to restore the old semantics.

## 5. Tool Loop Cache

Remove the fixed five-minute lifetime, cleanup decisions based on entry age, and the effect of Core's `expires_at` on cache availability. Do not replace the lifetime with another duration or add scheduled renewal or recall.

Retain the existing:

- Partitioning by Scope, session, and user turn.
- Storage of the first preparation result within a turn, with subsequent tool calls using the original content.
- Reuse of normal empty results.
- Capacity limit and capacity-based eviction.

As long as the process remains alive and the cache entry has not been evicted for capacity, the same tool loop uses the same recalled block whether it lasts ten or thirty minutes. Tool modifications to files, new versions of memories, or revocation of material do not trigger reauthorization of history already consumed. When new recall is needed, Core still checks the new access and selects the material available at that time.

Content already obtained and sent for the current request is unaffected by later cache reclamation. History recovery after capacity eviction or process restart remains an existing limitation. This change does not redesign cache-miss behavior or claim complete history recovery across turns or restarts.

## 6. Scope of the Single Fix PR

| Area | Required changes |
| --- | --- |
| Gateway execution pipeline | Remove send and release approvals and binding dependencies; remove renewal, renewed recall, and reauthorization branches; implement the ordinary and privacy flows |
| Core prepare | Return context without reuse permission; check the final recalled block according to configuration; retain ordinary context and unrelated receipt capabilities |
| Core content checks | Remove target approval, model-call eligibility, associated permissions, and historical dependency revalidation; perform content scanning only, reusing existing scanning primitives |
| Replay cache | Remove the five-minute lifetime and coupling to credential expiry; retain existing capacity and partitioning rules |
| Conversation capture | Stop depending on release approval as an execution condition or identity source; use existing session, turn, and execution identities; preserve deduplication semantics and the rule against capturing injected content |
| Prefix extraction | Do not carry or validate old recall credentials; perform input and output checks for the applicable mode as a new model request |
| Capability discovery | Remove ordinary model routes' dependency on the old check version and approval contract; retain genuinely required privacy capabilities and resource limits without adding a handshake |
| Interfaces and callers | Update OpenAPI, generated DTOs, SDKs, examples, and in-repository callers together; remove deleted permission fields and branches |
| Documentation | Update relevant RFCs, the Gateway README, AGENTS, operational documentation, and bilingual explanations; remove the old requirement for two-phase approval |

PrefixStore resource retention and extraction fallback rules are not redesigned in this change. Its resource reclamation affects only the availability of prefix extraction. It must not become a permission lifetime for model calls or context use, and must not revoke historical content already stored in a tool loop.

Existing timeouts, cancellation, capacity limits, upstream error propagation, and the prohibition on resending when the send outcome is indeterminate remain unchanged. API authentication, model credentials, unrelated receipts, pagination cursors, and Core's internal inference protection are not removed. When recording execution results, ordinary successful sending or delivery must no longer be marked as approved by Core.

## 7. API and Compatibility

`POST /v1/context/prepare` returns an ordinary preparation result, removing `include_reuse` and its permission-returning branch. Other preparation options, content descriptions, and unrelated receipts are not removed with it.

The existing `POST /v1/context/check` contract is narrowed to content scanning. Remove context reuse claims, credentials linking sending and release, permission deadlines, and the fields and handling used to approve targets or call eligibility on the Gateway's behalf. Scanning still needs the actual content and corresponding protocol information, but does not require Core to configure a duplicate approval list for the Gateway's model targets.

This adjustment to Core's HTTP interface is incompatible. OpenAPI, generated types, SDKs, and first-party callers migrate in the same PR, and release notes list the affected fields and corresponding versions. Do not retain a separate legacy issuance path, return fake bindings, continue the old approvals in the name of compatibility, or silently skip required privacy checks.

The model API used by the Harness gains no new credential or handshake requirements. `shadow` and `advisory` retain their existing configuration values, with no migration between them. This plan introduces no persistent state or database migration.

## 8. Acceptance Requirements

| Scenario | Expected result |
| --- | --- |
| Rerun the original #3047 reproduction across the expiry boundary | The completed answer is returned normally, with exactly one model call for that request |
| Multiple tool calls in the same user turn extend beyond five minutes after initial recall | Subsequent injected content remains byte-identical, with no renewed recall |
| Initial recall is empty and the tool loop extends beyond five minutes | Continue reusing the empty result without periodic retrieval |
| The source file changes while the model is running or during the tool loop | Do not refresh the historical recalled block or withhold the model result because of that change |
| New user requests and tool continuations in ordinary mode | No Core send approval, release approval, or privacy scanning |
| In `enforcing`, the original request contains prohibited content | Reject before recall and its related external calls |
| In `enforcing`, the final recalled block contains prohibited content | The block is neither sent out nor injected; the original request that passed its input check may continue without augmentation, with diagnostics explaining the reason |
| The original request and recalled block each pass their checks | Assemble and send directly, without a third scan of the entire assembled request |
| Tool results, guidance, or prefix extraction instructions contain prohibited content | Covered by the input check responsible for that content |
| In `enforcing`, output matches a rule or a required check does not complete | No delivery and no regeneration |
| In `shadow` and `advisory`, a rule matches or observation fails | Identical behavior, with no additional blocking or output scanning |
| Scope, session, and turn isolation | Removing bindings does not mix cached content across partitions |
| Capture and prefix extraction | Preserve existing business behavior, record identities, and deduplication semantics without dependency on old credentials |
| Cancellation, timeouts, and indeterminate sends | Preserve existing execution semantics without adding resends that could incur duplicate billing |
| Interface calls and version combinations | The new contract and first-party callers agree; do not fabricate legacy permissions or treat missing required check capabilities as privacy being disabled |

Key regressions use real Core and Gateway instances. A deterministic local model service may control the response time. Scripted Core verdicts validate local handling only and do not replace acceptance against real Core. Tests must cover supported model ingress routes and actual protocol transformation paths.

After implementation, run the relevant Core tests, Gateway workspace tests, and contract checks. After changing OpenAPI, run `make api-generate` and `make contract-test`. Gateway builds, tests, and lint use `--manifest-path gateway/Cargo.toml` and the appropriate `--locked` arguments. Validate documentation changes according to repository requirements.

## 9. Scope Boundaries

This change does not introduce persistent recovery across turns, recovery across restarts, consistency across replicas, a new epoch system, blocking on state loss, or new concurrency management mechanisms. Related history recovery work remains associated with [#2831](https://github.com/oceanbase/powercontext/issues/2831) and [#2465](https://github.com/oceanbase/powercontext/issues/2465), and is not a prerequisite for this fix PR.

Keep existing streaming support on independent routes and native Chat streaming in `shadow` and `advisory`. In `enforcing`, buffer the entire output for checking before delivery. Adding new streaming protocols is outside this change.

## 10. Aligning the Issue and Design Constraints

#3047 retains the original failure evidence, with its fix constraints aligned with this plan. It no longer requires the removed authorization boundaries to be preserved. The recovery approach in [#3048](https://github.com/oceanbase/powercontext/pull/3048), which recalls and approves again after the response, is not the target implementation. The fix uses this plan's execution path directly.

The necessary Core, Gateway, interface, caller, and documentation changes are completed in the same fix PR, without a chain of prerequisite PRs. Implementation review must verify each item: Core round trips actually serve recall, explicitly enabled content checks, or existing capture behavior, with no hidden model-execution approval, historical context reauthorization, or fixed-time expiry.

## 11. Public References

- [#3047: Recall credential expiry during generation causes a completed response to be lost](https://github.com/oceanbase/powercontext/issues/3047).
- [#2416: Recall reuse within the same user turn and its associated five-minute lifetime](https://github.com/oceanbase/powercontext/pull/2416).
- [#3048: Earlier fix proposal based on reauthorization after the response](https://github.com/oceanbase/powercontext/pull/3048).
- [RFC 2199: Existing Gateway responsibilities and execution contract](https://github.com/oceanbase/powercontext/blob/master/docs/en/rfcs/2199-powercontext-gateway.md).
- [RFC 2086: Core inference checks and the optional Gateway](https://github.com/oceanbase/powercontext/blob/master/docs/en/rfcs/2086-core-inference-gates-and-optional-gateway.md).
- [Existing privacy mode documentation](https://github.com/oceanbase/powercontext/blob/master/docs/en/docs/operate/inference-protection.md).
