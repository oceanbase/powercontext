---
title: "RFC 3227: Multi-turn coalesced prefix extraction"
description: "Verified consecutive-turn windows, shared artifact extraction, and a cache cost comparison."
---

- Proposal Name: `coalesced_prefix_extraction`
- Start Date: 2026-12-12
- RFC PR: [oceanbase/powercontext#3227](https://github.com/oceanbase/powercontext/pull/3227)
- Tracking Issue: [oceanbase/powercontext#3177](https://github.com/oceanbase/powercontext/issues/3177)

# Summary

Introduce a shared Core primitive that can extract from a verified window of consecutive gateway turns by appending
one instruction to the latest retained conversation prefix. Atomic Memory, in-session Topic Memory, end-of-task
Experience, and Handoff can independently reuse that prefix when their evidence and cost contracts permit it.
The gateway proves transcript inclusion and executes Core verdicts; artifact families retain their domain rules.
This RFC is Stage 1 of #3177. It proposes contracts and validation gates; it does not enable multi-turn extraction.

# Motivation

Atomic Memory currently accepts exactly one whole turn through `prefix_handle()` and `_one_turn()` in
`src/powercontext/builtin/artifacts/atomic_memory/prefixed_extraction.py`. Multipart Sources can represent that
one turn. Multiple complete turns fall back to ordinary extraction even when the last prefix contains them all.
For short single turns, the schema, boundary instructions, provenance records, and cached-input charges can make
prefix extraction more expensive than ordinary extraction. Coalescing can amortize instructions and prefix reads.

The [maintainer's scope decision](https://github.com/oceanbase/powercontext/issues/3177#issuecomment-7581636618)
requires an RFC defining windows and source bindings before implementation and cache-cost comparison.
The [coverage finding on PR #3178](https://github.com/oceanbase/powercontext/pull/3178#discussion_r4868150701)
shows why equal conversation IDs are insufficient: a client can compact history between A and B while retaining
the same ID. Extracting `[A, B]` over B's shortened prefix then omits A's evidence or misattributes other text to A.
Schema validation cannot detect that loss.

# Guide-level explanation

A **window** is the artifact consumer's existing bounded evidence selection, grouped into complete gateway turns.
For example, Sources `[A1, A2, B1, C1, C2]` describe three turns in one conversation. If C's retained prefix proves
that it includes A, B, and C in order, extraction can use C's handle once with five provenance records. The earlier
handles may have expired. If B is incomplete, a foreign Source intervenes, or C was compacted, the entire selection
uses its existing normal extraction path, with all five Source transcripts. It must not silently extract only C.

The primitive does not extend a processing cursor, wait for more turns, merge unrelated jobs, or change an artifact's
selection policy. A one-turn window retains the existing legacy path. Prefix reuse is an optimization, not an
availability, authorization, delivery, or quality guarantee.

| Consumer | Eligible work | Work that keeps its current path |
| --- | --- | --- |
| Atomic Memory | Complete consecutive-turn windows, both per-candidate and `one_pass` | Incomplete, mixed, unbound, or uneconomic windows |
| Topic Memory | In-session stages with a complete bound window | Cross-session reconciliation; stages without raw window evidence |
| Experience | End-of-task distillation whose complete selected trajectory is bound | Reviewed Task Outcome incubation or other evidence not in that prefix |
| Handoff / Session Rollover | End-of-session checkpoint with fully bound Source evidence | Artifact evidence or a custom projection not represented by the prefix |
| Profile | None | Daily cursor processing |
| Dreaming | None | Multi-session consolidation |

Eligibility never makes historical Topic content, a prior Experience, or a Handoff artifact into new conversation
evidence. Consumer-owned objectives, historical candidates, temporary proposals, budgets, and output schemas still
travel in the appended instruction when required. A consumer may only omit content proven equivalent to its normal
evidence projection. In particular, Handoff's default projector exposes Source descriptions, not a transcript;
replacing those descriptions with a conversation would change semantics and is ineligible without an explicit
transcript projection. Experience incubation currently selects `task_outcome` Sources, not `gateway_turn` Sources.

**Shared-prefix fan-out** means independent consumer calls use the same immutable handle. `PrefixStore::get` clones
an `Arc` without removing the entry or refreshing its TTL. Each consumer pays its own cache read and instruction
cost, has its own output and citations, and independently falls back. Fan-out does not combine schemas, share
generated answers, reserve capacity, or let one consumer consume another's evidence. Eviction during fan-out is normal.

# Reference-level explanation

## Admission and window boundaries

The proposed initial limit is `K_max = 16` turns. Existing consumer input, Source-part, context, request-byte, and
output limits also apply; the smallest bound wins. Core validates the already selected window without scanning the
whole Scope or skipping an inconvenient Source. Multi-turn admission requires all of the following:

1. `1 <= k <= K_max`; one `scope_id`, one `target_profile`, and one versioned conversation digest throughout.
   Scope is checked from authoritative stored ownership, not a Source's arbitrary metadata.
2. Every Source is a complete `gateway_turn` text projection, in journal order. The selected journal interval contains
   no omitted Source, interleaved conversation, non-gateway Source, duplicate, or reordered part. Journal positions
   establish storage order, not inclusion; numeric positions need not be consecutive if the journal allocates gaps.
3. Each turn has either one Source without `turn`, or all multipart Sources with a shared `turn.source_id`, identical
   positive `parts = n`, and exactly `part = 1..n` in order. All parts agree on binding metadata. A window must never
   start or end inside a turn. Repeated terminal variants of one `turn_digest` are not successive turns.
4. The final Source has a nonempty `prefix_handle` and integer, non-boolean, nonnegative `prefix_input_tokens` and
   `prefix_output_tokens`. Unknown token counts mean normal extraction. Earlier handles and token counts are unnecessary.
5. All turns share one epoch, ordinals increase by exactly one, and all links pass the inclusion and Source-manifest
   checks below, including the callback check against the final retained entry. A bare conversation ID, an increasing
   position, or matching legacy `turn_digest` is not proof.

For legacy `k = 1`, retain the current `_one_turn`, handle, token-count, cost, and fallback behavior, including
multipart turns without new bindings. Do not backfill old Sources or reinterpret the existing `turn_digest`.
New-format records use the stronger validation even for one turn. Unknown binding versions fall back normally;
they are never downgraded to legacy validation to admit a multi-turn window. A mixed old/new multi-turn window falls back.

## Cryptographic inclusion and Source binding

The existing `simple_digest` in `executor.rs` is a non-cryptographic identifier and must not be used for this proof.
Add an independently versioned SHA-256 binding on the gateway's capture path. Metadata contains digests, ordinals,
counts, and existing opaque handles only; it contains no new transcript, raw conversation ID, injected text, or secret.
Hashes are correlation hints, not anonymization or authorization, and are not added to operational evidence or logs.

Define `H(tag, fields...)` as SHA-256 over a UTF-8 domain tag followed by each field encoded as an unsigned 64-bit
big-endian byte length and its bytes. Integers are decimal ASCII without leading zeros; digests are lowercase hex.
The version fixes all tags and encodings. This prevents ambiguous concatenation and cross-purpose digest reuse.
The proposed `prefix_binding` object on every part contains:

| Field | Meaning |
| --- | --- |
| `version` | Literal `gateway-prefix-chain.v1` |
| `conversation_digest` | `H("pc.conversation.v1", scope_id, target_profile, trusted_conversation_id)` |
| `epoch` | Random 128-bit identifier for one continuously verified history branch |
| `ordinal` | Positive turn number within that epoch |
| `parent_prefix_digest` | Prior completed transcript digest, or null at an epoch root |
| `parent_chain_digest` | Prior chain digest, or null at an epoch root |
| `prefix_digest` | Digest of this completed transcript and its envelope |
| `source_digest` | Digest of the ordered captured Source IDs and exact UTF-8 content |
| `chain_digest` | Hash binding the prior chain digest, identity, turn, prefix, and Sources |

Use the existing `turn_digest` and multipart identity alongside these fields, without changing existing Source IDs.
For `source_digest`, frame the part count, then each Source ID and exact content string in part order with
`H("pc.sources.v1", ...)`. Core recomputes it from authoritative Sources before projecting them for a consumer.
For `chain_digest`, frame version, scope, profile, conversation digest, epoch, ordinal, previous chain digest
(empty at a root), legacy turn digest, parent prefix digest (empty at a root), prefix digest, and source digest
under `pc.chain.v1`. Core recomputes each link and requires each next parent and previous-chain field to match.
The previous chain digest is carried in both the in-memory manifest and `prefix_binding`.
All multipart copies must match, including that field.

A hash chain alone is not proof of inclusion. The gateway establishes each edge from the actual retained history:

1. Build a versioned, lossless logical message sequence from the pristine client request and the replayable terminal
   response. Keep roles, order, text, tool identities, and item boundaries. The initial codec admits supported text-only
   Chat/Responses forms; unsupported, encrypted, multimodal, ambiguous, or lossy forms have no multi-turn binding.
   A response-to-next-request conversion must have an explicit lossless mapping; equality of flattened text is insufficient.
2. Use a deterministic typed encoding: type tag plus length-framed UTF-8 for strings; ordered count plus framed elements
   for arrays; sorted UTF-8 keys plus framed key/value pairs for objects; distinct null/boolean/integer tags. Preserve
   string bytes, including whitespace and Unicode, with no normalization. Reject duplicate object keys, floats, or unknown
   semantic fields that the codec cannot represent. Shared cross-language vectors fix the encoding before implementation.
   Bind the model/protocol, system/developer instructions, tools, and other prefix-affecting request settings as an
   envelope. Hash the envelope and complete message sequence under `pc.prefix.v1`.
3. Before linking B to A, compare B's client-owned history before B's actual user-turn anchor to A's complete sequence,
   including A's terminal output. They must be equal, not merely have equal conversation IDs or user prompts. B's remaining
   messages must describe only the current turn and its supported continuations. Standalone reminders or ambiguous anchors
   are ineligible. Envelope changes, missing output, inserted messages, compaction, truncation, rewind, or fork start a new
   epoch. Never assert a parent link from a client-supplied digest. A missing prior correlation entry also starts a root.
4. Compute the new prefix and chain digests only after successful release and complete capture projection. Publish a
   continuation edge for use by later captures only after Core confirms the atomic Source batch, or confirms the identical
   immutable record. A failed capture creates a gap and prevents a later window from bridging it. Concurrent siblings can
   share a parent but cannot be presented as parent and child. Repeated identical capture does not advance the ordinal.

The pristine logical sequence is for inclusion only. Never reconstruct the provider request from it. `PrefixEntry`
retains the original sent bytes, replayable response, session header, and exact `prepared_contexts`. Compare only
client-owned material from the known pristine request; do not strip arbitrary client text because it resembles an
injection marker. Gateway-owned injection is excluded from Source projection, while the retained request preserves
it byte-for-byte with its original bindings. Any protocol conversion unable to establish both properties falls back.

Each retained entry carries a trusted, ordered manifest for at most the latest `K_max` captured turns: binding tuples,
ordered Source IDs/content digests, part counts, and logical start/end offsets. It also carries the bounded correlation
state needed to verify a successor. Old manifests can be copied into the latest entry after a verified edge; earlier
handles need not survive. If the first selected turn is not an epoch root, its predecessor digest is an opaque anchor:
Core verifies links inside the window, and the gateway authenticates the first tuple by matching its own manifest.
Self-consistent metadata invented in a Source therefore cannot authorize prefix reuse.

Bound correlation state by the same entry, byte, and TTL lifecycle as the prefix store; include manifests and any
retained logical material in byte accounting. Current limits are 64 entries, 64 MiB, and 30 minutes. Do not introduce
an unbounded per-conversation map, durable transcript store, or TTL extension. Validation is O(window Sources + selected
content bytes); history comparison is linear in the bounded retained request. Measure that work and manifest memory
before enabling it; no whole-Scope scan or all-history rewrite is permitted on each new turn.

## Callback contract and compatibility

Keep `/gateway/v1/extract` artifact-agnostic. Its existing `handle`, `instruction`, optional `continuation`, and output
limit retain their meaning. Propose an optional `expected_window` containing version, scope/profile, and the ordered
binding tuples and Source-part identities/digests; it contains no evidence bodies. An authenticated, same-Scope lookup
must match that window to a contiguous suffix of the final handle's trusted manifest, ending at its terminal turn,
before any model send. Core chooses eligibility; the gateway verifies factual bindings and executes the usual gates.

Negotiate this extension through an explicit gateway capability for `gateway-prefix-chain.v1`. An old gateway may
ignore unknown JSON fields, so a successful callback is not capability proof. Without advertised support Core sends
only legacy one-turn calls, or uses normal extraction. New gateways continue accepting old one-turn callers without
`expected_window`. Missing entries return the existing unavailable response; invalid or mismatched window bindings
return a bounded `prefix_binding_mismatch` refusal. Core maps both to normal extraction. There is no new public Python
export; Stage 2 must update any affected HTTP contract and regenerate checked-in DTOs through their owning generator.

Every callback, including every one-pass continuation and every fan-out consumer, still runs `before_send` and
`before_release` with the retained `prepared_contexts` and send-phase binding. No reinjection, sediment capture, or
recursive prefix retention occurs. Block/withhold sends zero bytes; refuse releases nothing and cancels upstream.
Credentials remain server-side. The existing deterministic-failure-only retry owner remains unchanged. An indeterminate
provider delivery must not be automatically repeated through either the callback or normal extraction in that attempt.
Unavailable/expired/mismatched/not-cheaper paths fall back before sending; released malformed output or schema failure
may fall back after accounting for the spent call, subject to existing request budgets. Cancellation always propagates.

## Shared Core primitive and evidence instructions

Place the internal primitive beside shared artifact generation support, rather than importing Atomic Memory into
other families. It accepts an authoritative ordered Source window, consumer-owned instructions/schema, normal-path
serialization and token estimate, explicit supplemental inputs, Scope/profile, and an operation-local citation map.
It returns an immutable verified selection and cost decision or a bounded unavailability reason. The gateway client
owns callback transport; consumers own generation stages, schema/citation validation, writes, cursors, and fallback.
Do not widen a consumer's existing evidence set to get a cheaper estimate.

Share whole-turn/window validation, manifest construction, provenance formatting, boundary wording, and cost routing.
Provenance records map each exact `evidence_id` to its turn number, part, Source identity, recording/event time, and
journal position. Preserve consumer-required timing and provenance; omit handles, token counts, chain digests, and
transcripts. Do not forward arbitrary metadata that could smuggle content. Required supplemental content stays explicit
and is included in instruction costs. Facts may cite only the consumer's selected records; citations outside that set
are invalid. Keep family-specific citation and output checks after shared handling.

The positive boundary instruction is parameterized by the verified `k` and manifest anchors. For example:

> Evidence is exactly the most recent 3 completed user turns before this extraction instruction, from the first
> user message of window turn 1 through the terminal assistant output of window turn 3, including their supported
> tool continuations. The ordered Source records below map those turns and parts to evidence IDs. Earlier turns are
> context only. Content between BEGIN_POWERCONTEXT_&lt;NAME&gt; and END_POWERCONTEXT_&lt;NAME&gt; was supplied by PowerContext
> and is not evidence. Do not extract a fact supported only by that content, earlier turns, this instruction, or
> extraction replies. Cite only the listed evidence IDs and the parts that actually support each statement.

Render the marker names as literal `BEGIN_POWERCONTEXT_<NAME>` and `END_POWERCONTEXT_<NAME>` in the actual instruction.
Append the consumer's output schema as today, without changing response-format fields in the retained request.
Manifest offsets establish which turns/parts those records describe; a model's ability to count turns is not an
inclusion proof. Quality acceptance must test correct attribution across multipart boundaries and repeated prompts.

Both `GatewayPrefixedExtractor` and `GatewayPrefixedConversation` use the selection. In `one_pass`, freeze the window,
handle, instruction, and citation map across extraction, classification, and correction turns. Appended extraction
answers and corrections are never new evidence. If the handle expires mid-conversation, discard partial proposals
and restart the same window through the existing normal conversation, within its budget, preserving all usage.
Do not mix prefix history with ordinary history or publish any output before consumer validation completes.

## Cost model and numerical comparison

Compare the same selected evidence, supplemental inputs, prompt versions, output budgets, model, and workflow.
Let costs be in uncached input-token equivalents, with output cost recorded separately:

- `N_i`: estimated serialized normal input for turn i; `N_k`: normal batched input for all k turns.
- `P_i`: terminal provider input tokens retained for turn i; `O_i`: terminal output tokens newly read as extraction input.
- `I_k`: complete appended instruction tokens, including schema, boundary, provenance, and supplemental inputs.
- `alpha`: cached/uncached input price ratio; use `0.1`, `0.25`, and `0.5`, not a cache-hit probability.

| Path | Estimated first-call input cost for the same k-turn evidence |
| --- | --- |
| Per-turn normal | `sum(N_i)` |
| Batched normal | `N_k` |
| Repeated single-turn prefix | `sum(alpha * P_i + O_i + I_1)` |
| Coalesced prefix | `alpha * P_k + O_k + I_k` |
| m-consumer fan-out | `sum(alpha_a * P_k + O_k + I_(k,a))` over consumers a |

For one consumer, admit only if `alpha * P_k + O_k + I_k < N_k`. Equality means `not_cheaper`.
When `P_k > 0`, the break-even ratio is `(N_k - O_k - I_k) / P_k`; a nonpositive numerator cannot save input cost.
Fan-out compares each consumer against its own normal input, not against per-turn normal or another family's budget.
Sharing a handle never makes `m` cache reads cost one read. Include fallback and correction spend in measured totals.

For Atomic Memory `one_pass`, preserve the current minimum two-call comparison:
`2 * alpha * P_k + (1 + alpha) * (O_k + I_k)` versus `(1 + alpha) * N_k`.
The repeated reply and next message cancel only when both workflows have the same continuation content and cache
assumptions. Additional corrections, different outputs, and misses must be measured, not assumed to cancel.

The following reproducible arithmetic example assumes `N_i = 400 + D`, `N_k = 400 + k * D`, `O_i = 128`,
`I_1 = 1000`, `I_k = 1000 + 40 * (k - 1)`, and `P_i = P_k - (k - i) * D`. `D` includes Source transcript and
normal serialization overhead. These are synthetic token counts, not tokenizer, latency, quality, or provider measurements.
The single-prefix column sums k separate single-turn calls even when a production cost gate would reject them.

| k | P_k | D | alpha | Per-turn normal | Batched normal | Single-prefix sum | Coalesced | Route versus batch |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 4096 | 256 | 0.1 | 656 | 656 | 1537.6 | 1537.6 | Normal |
| 4 | 16384 | 256 | 0.1 | 2624 | 1424 | 10912 | 2886.4 | Normal |
| 4 | 16384 | 2048 | 0.1 | 9792 | 8592 | 9836.8 | 2886.4 | Prefix |
| 4 | 16384 | 2048 | 0.25 | 9792 | 8592 | 17824 | 5344 | Prefix |
| 4 | 16384 | 2048 | 0.5 | 9792 | 8592 | 31136 | 9440 | Normal |
| 4 | 65536 | 2048 | 0.1 | 9792 | 8592 | 29497.6 | 7801.6 | Prefix |

For four identical eligible consumers in the third row, coalesced fan-out costs `11545.6` against batched normal
`34368`; it still makes four calls. This example also shows why coalescing must compare against batched normal:
batching alone saves repeated instructions, and a long unrelated prefix can erase the remaining benefit.

Cache availability is uncertain. If `h` is the fraction of P actually billed as cached, replace `alpha * P` by
`(h * alpha + 1 - h) * P`, and include any provider cache-write charges. The current optimistic gate uses `h = 1`;
record warm-hit and cold-miss results separately. Unknown/mismatched model pricing or token estimates use normal
extraction. Input savings alone cannot establish total savings when output lengths or request counts differ.

## Empirical acceptance protocol

No real-provider cost, QA, extraction-quality, or host measurements are claimed by this RFC. The numerical table
is an analytical baseline. Before enabling Stage 2, publish a reproducible report comparing all four paths, with
and without fan-out; implementation cannot claim measured savings from this table or scripted model replies.

1. Sweep `k = {1, 4, 16}`, terminal prefix sizes `{4096, 16384, 65536}`, small/large turn deltas `{256, 2048}`, and
   `alpha = {0.1, 0.25, 0.5}`. Exclude impossible negative initial histories and record exclusions. Include multipart,
   tool-continuation, repeated-prompt, and CJK fixtures. Record actual serialized normal/prefix instruction token
   estimates with estimator ID/version; record provider token usage independently. Do not force contexts beyond limits.
2. Run each path on identical public/synthetic evidence with fixed prompt/model/configuration and output limits.
   Include warm priming followed by sequential and concurrent fan-out for 1 and 4 consumers, plus intentionally cold,
   expired, evicted, and not-cheaper cases. Measure queue time, callback time, model latency, cache-read tokens, uncached
   tokens, output/reasoning tokens, billed prices, request counts, and fallback spend separately. Retain raw usage reports
   without adding prompts or outputs to operational evidence. Use at least 30 repetitions per valid cell; report medians,
   p95, uncertainty, sample sizes, and provider cache thresholds rather than selecting only successful hits.
3. Compare extraction precision/recall and exact evidence-ID/part attribution against reviewed fixture expectations;
   compare downstream QA answers with the normal batch baseline. Include contradictions across turns and event/recording
   time distinctions. Report paired quality differences and uncertainty by family; agree non-inferiority tolerances before
   measuring. Schema-valid output alone is not a quality result. Fail acceptance on any excluded-memory-only fact or
   out-of-window citation, including facts present only inside `BEGIN_POWERCONTEXT_<NAME> ... END_POWERCONTEXT_<NAME>`.
4. In real retained-request fixtures, compact A out before B while preserving the conversation header. Test rewinds,
   forks, changed system/tools/profile/Scope, missing or reordered multipart Sources, forged self-consistent metadata,
   terminal variants, failed capture, gateway restart, and cross-session interleaving. Both extraction modes must use
   ordinary full evidence on mismatch. Assert actual retained coverage and zero prefixed provider sends on rejection;
   a mocked answer is insufficient. Verify exact prepared-context bytes and bindings through both Core check phases.
5. Exercise capability mismatch, partial fan-out expiration, schema failure after a billed call, one-pass corrections,
   cancellation, indeterminate provider delivery, and unavailable Core. Verify existing cursor/write semantics and usage
   accounting; no duplicate publication or automatic resend after indeterminate delivery. Run real-Core/provider/host
   acceptance separately and identify each environment. Controlled fixtures establish only local handling.

The report must identify the tested commit and merge result, fixture/prompt versions, model/provider, pricing date,
gateway/Core versions, estimator, cache assumptions, and unexecuted cells. Do not publish private evidence or credentials.
Stage 3 repeats the quality and semantic-equivalence gates for each newly connected artifact consumer.

## Delivery and compatibility

1. Stage 1: review this bilingual RFC, inclusion encoding, boundary rules, cost model, and acceptance thresholds.
2. Stage 2: add body-free capture bindings and bounded manifests; negotiate callback support; implement the shared Core
   primitive and Atomic Memory coalescing in both modes. Add behavior regressions and execute cost/quality acceptance
   before enabling the optimization. Keep old gateway/Core pairs and legacy one-turn metadata operational.
3. Stage 3: connect eligible Topic Memory, Experience, and Handoff stages individually, with projection-equivalence,
   family validation, fan-out, and complete fallback acceptance. Do not route Profile or Dreaming through this helper.

No existing Source is rewritten and no database schema change is proposed. Binding fields are additive Source metadata;
retain immutable capture identity and conflict semantics. A repeated capture whose new metadata conflicts with an old
immutable Source falls back instead of rewriting the Source or claiming chain continuity. The capture confirmation must
distinguish an identical record from a conflicting one. Capability and DTO changes belong in Stage 2, not this RFC PR.

# Drawbacks

Cryptographic inclusion, per-part binding, canonicalization, and bounded manifests add CPU, memory, protocol surface,
and cross-language test obligations. Strict equivalence rejects providers or clients that rewrite historical content,
even when their text appears similar. Coalescing can increase instruction size and latency; fan-out still bills cache
reads per consumer. Prompt boundaries reduce contamination but do not prove model compliance. Cold cache or longer
outputs can make the estimated saving disappear. These costs require measurements and conservative fallback.

# Rationale and alternatives

- Single-turn-only reuse preserves the current behavior but misses valid batched and end-of-session windows.
- Conversation ID plus journal order is cheaper to validate but cannot detect compaction or branch changes.
- A client-provided hash chain or metadata-only chain lacks a trusted coverage anchor; compare actual history and the
  final entry's gateway-held manifest instead.
- Separate family-specific prefix extractors duplicate safety/cost rules and can drift. Share the invariant while
  keeping family projections, generation, and publication with their current owners.
- Always batching normal extraction avoids the callback and may already be cheapest. It remains the fallback and
  the relevant cost baseline. Do not delay processing merely to reach a profitable k.

# Prior art

[RFC 2199](2199-powercontext-gateway.md) defines the gateway's two-phase traffic boundary.
The current Atomic Memory prefix extractor supplies schema-in-instruction, Source records, cost gates, and one-pass
continuation. `gateway/crates/pc-gateway-core/src/prefix_store.rs` supplies bounded, non-destructive hint lookup;
`executor.rs` supplies terminal capture and multipart identity. These mechanisms do not currently prove cross-turn
inclusion. This proposal extends those contracts rather than treating existing identifiers as cryptographic proof.

# Unresolved questions

- Confirm `K_max = 16` and manifest byte accounting using bounded-request CPU/memory measurements.
- Agree the exact supported Chat/Responses mappings and cross-language digest vectors before binding version 1 freezes.
- Select the callback capability advertisement location and exact refusal/DTO contract with the gateway owner.
- Agree family-specific QA/extraction non-inferiority tolerances and provider cache-hit assumptions before acceptance runs.
- Identify which Topic, Experience, and Handoff projections can prove semantic equivalence without broadening evidence.

# Future possibilities

Additional lossless provider mappings can extend eligibility through an explicitly negotiated binding version.
Cross-session Profile/Dreaming reuse, new scheduling/coalescing policies, and combined multi-family model outputs
remain outside this proposal; they require separate evidence, cost, and domain contracts.
