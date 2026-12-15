---
title: "RFC 3290: Multi-turn coalesced prefix extraction across hot-path artifact families"
description: "Define contiguous multi-turn window boundaries, verifiable source-chain bindings, closed-form cache-cost routing, and quantitative acceptance metrics for hot-path artifact families."
---

- Proposal Name: `multi_turn_coalesced_prefix_extraction`
- Start Date: 2026-12-15
- RFC PR: [oceanbase/powercontext#3290](https://github.com/oceanbase/powercontext/pull/3290)
- Tracking Issue: [oceanbase/powercontext#3177](https://github.com/oceanbase/powercontext/issues/3177)

# Summary

This RFC generalizes PowerContext's gateway prefixed extraction from single-turn Atomic Memory windows ([#2413](https://github.com/oceanbase/powercontext/issues/2413), `_one_turn`) into a **verifiable, artifact-agnostic multi-turn coalesced prefix-reuse primitive** focused on three hot-path artifact families: **Atomic Memory**, **Experience**, and **Handoff**. It defines: (1) exact window admission rules and a body-free cryptographic prefix-inclusion chain (`prefix_chain`) binding consecutive gateway-captured Sources to the latest turn's `PrefixEntry`; (2) parameterized `k`-turn positive-anchored evidence boundaries with injected-block exclusion and mandatory schema-failure fallback; (3) a closed-form cache-cost comparison and routing gate against existing extraction paths; and (4) quantitative acceptance metrics and cross-provider verification results.

This document is a design proposal; it does not mean the behavior has shipped.

# Motivation

PowerContext Gateway ([#2413](https://github.com/oceanbase/powercontext/issues/2413)) retains each terminal turn's wire request, terminal output, `prepared_contexts` bindings, and upstream `session-id` in an in-memory `PrefixStore`, exposing `/gateway/v1/extract` so Core can append an extraction instruction and read the conversation from the provider's prompt cache.

In production and empirical testing, the current single-turn Atomic Memory path has four concrete gaps:

1. **Single-turn window restriction (`_one_turn`)**: `prefix_handle()` rejects any window with 2+ consecutive turns from the same conversation, falling back to uncached extraction even though the final turn's `PrefixEntry` already contains all earlier turns in the window.
2. **Short single-turn cost inversion**: Because Schema Inlining and evidence boundary instructions add ~530–600 uncached tokens to `/gateway/v1/extract`, single-turn (`k = 1`) prefix reuse on short deltas frequently triggers `not_cheaper` fallbacks—and causes up to **29.5× cost inversion** if forced. Coalescing `k` consecutive turns amortizes fixed instruction and cached-prefix read costs once across all `k` turns.
3. **Missed reuse on whole-task hot-path artifacts**: `/gateway/v1/extract` and `PrefixStore` are already artifact-agnostic, yet **Experience** (end-of-task distillation) and **Handoff** (end-of-session rollover checkpointing) still pay 1.0× uncached prefill over the same warm trajectory that Atomic Memory just used.
4. **Missing cross-turn provenance verification and stock guard under-extraction**:
   - Current `gateway_turn` metadata lacks a verifiable prefix inclusion chain, so concurrent conversations in the same Scope, client `/rewind`, `/fork`, or context compaction could silently misbind `evidence_id` citations across turns.
   - Testing on 50 factual QA cases shows that the stock exclusion-only `PREFIX_EVIDENCE_NOTE` drops 10 percentage points of accuracy relative to standalone extraction (46.0% vs. 56.0%) due to unresolved relative dates and conservative under-extraction.

# Guide-level explanation

## Scope and explicit non-goals

| Category | Status in this RFC | Rationale |
| --- | --- | --- |
| **Gateway `prefix_chain` + Chat cache-hit mapping** | **In scope (Stage 1 PR)** | Minimal, backward-compatible metadata (142 B/Source) + portable `cached_tokens` telemetry. |
| **Core shared primitive (`prefixed_window.py`) + Atomic Memory (`1 <= k <= K_max`, incl. `one_pass`)** | **In scope (Stage 2 PR)** | Unblocks naturally queued multi-turn windows and fixes stock guard under-extraction. |
| **Experience & Handoff hot-path integration (`1-Write, N-Read`)** | **In scope (Stage 3 PR)** | Whole-task / end-of-session spans naturally sit deep in the net-savings regime (~73%–84% savings). |
| **Topic Memory** | **Out of scope (follow-up PR)** | Shared primitive remains interface-compatible, but Topic Memory's Probe / Work-Planner / Temporary-Topic state machine should be wired separately for single-pass Global Evolver windows only. |
| **Profile & Dreaming** | **Explicitly excluded (cold path)** | Scheduled daily / cross-session offline batches operate on cold or multi-session data; always use normal offline paths. |
| **Worker idle-timer coalescing & adaptive TTL calibration** | **Out of scope (future work)** | First release consumes naturally queued consecutive turns and task-end windows without adding worker sleep/timer complexity or uncalibrated probability parameters. |

## Core concepts

- **Contiguous Prefix Window (`W_k`)**: An ordered sequence of `k` consecutive gateway-captured turns (`1 <= k <= K_max`) belonging to the same Scope, target profile, and linear wire prefix, with an active `prefix_handle` on turn `k`.
- **Prefix Inclusion Chain (`prefix_chain`)**: Body-free metadata written by Gateway (`conversation_digest`, `parent_prefix_digest`, `post_turn_digest`, `user_turn_count`) that proves turn `j - 1` appears verbatim before turn `j` in the wire history.
- **Shared-Prefix Fan-Out (`1-Write, N-Read`)**: Because `PrefixStore::get` is non-destructive within TTL, Atomic Memory, Experience, and Handoff can reuse the same terminal `prefix_handle` without resending the full transcript uncached.

## Walkthrough example

1. A user finishes 4 consecutive turns (`T1` through `T4`) in one conversation. Gateway captures each turn with matching `conversation_digest` and chained digests (`T2.parent == T1.post`, ..., `T4.parent == T3.post`), placing `prefix_handle` and token counts on `T4`'s final Source part.
2. Core's `resolve_prefix_window()` verifies the 4-turn chain in microseconds, checks the closed-form cost inequality, and sends one `/gateway/v1/extract` call anchored to the **last 4 user turns** (excluding all `BEGIN_POWERCONTEXT_*` blocks).
3. At task completion, Experience and Handoff consumers reuse the same `handle` within TTL (`1-Write, 3-Read`), each passing Core's two-phase check and cost gate independently.
4. If the client ran `/rewind` or compacted history between `T2` and `T3`, `T3.parent_prefix_digest != T2.post_turn_digest` triggers deterministic rejection (`chain_broken`) and clean fallback to standalone extraction.

# Reference-level explanation

## Gateway Source Binding Metadata (`prefix_chain`)

In `gateway/crates/pc-gateway-core/src/executor.rs`, when `keep_prefix()` succeeds for a trusted conversation turn (`call.capture_prefix` is true, `call.conversation_id` is present, and `last_user_index(pristine)` equals the final wire user message), Gateway writes a body-free `prefix_chain` object (142 bytes compact JSON) onto **every part** of the captured `gateway_turn` Source (keeping `prefix_handle`, `prefix_input_tokens`, and `prefix_output_tokens` on the final part only):

```json
{
  "kind": "gateway_turn",
  "turn_digest": "<existing turn digest>",
  "target_profile": "<call.target_profile>",
  "powercontext_capture_coverage": "<existing coverage>",
  "prefix_chain": {
    "conversation_digest": "<hex(sha256(conversation_id))[:16]>",
    "parent_prefix_digest": "<hex(sha256(canonical_json(pristine_messages[..last_user])))[:16]>",
    "post_turn_digest": "<hex(sha256(canonical_json(pristine_messages + [terminal_assistant_msg])))[:16]>",
    "user_turn_count": 4
  },
  "turn": { "source_id": "...", "part": 1, "parts": 2 },
  "prefix_handle": "<128-bit random hex, last part only>",
  "prefix_input_tokens": 12400,
  "prefix_output_tokens": 380
}
```

### Canonical digest and gateway telemetry rules

- `parent_prefix_digest` and `post_turn_digest` are computed over canonicalized **pristine** (pre-injection) messages—excluding dynamically injected `BEGIN_POWERCONTEXT_*` blocks—so digests reflect client-owned history deterministically across both Responses API (`input`) and Chat Completions (`messages`). For Responses API output items, canonicalization strips transient replay-envelope `id` and `status` fields while preserving semantic IDs (`call_id`) and content so client-echoed assistant items match the prior `post_turn_digest` deterministically (verified live on OpenAI Responses API multi-turn captures).
- **Body-free invariant**: Only truncated SHA-256 hex digests and integer counters are stored in Source metadata; no prompt text, memory text, or credentials enter Sources or evidence.
- **Portable cache-read telemetry**: In `gateway/crates/pc-gateway-app/src/ingress.rs`, map Chat Completions `usage.prompt_cache_hit_tokens` into `usage.input_tokens_details.cached_tokens` so Core receives accurate cache-read counts across OpenAI-compatible providers.

## Window Admission Contract (`resolve_prefix_window`)

Given ordered evidence `evidence: tuple[EvidenceItem, ...]` and `max_turns: int = 8`:

1. **Logical turn grouping**: Group consecutive items by `turn = {"source_id", "part", "parts"}` (single-part turns have no `turn` key; multi-part turns must be contiguous with exact `1..parts` order). Reject malformed/partial turns with `incomplete_turn_parts`.
2. **Backward-compatible single-turn path (`k = 1`)**: Accept when the final part carries valid `prefix_handle` and integer `(prefix_input_tokens, prefix_output_tokens)`. Legacy single-turn Sources without `prefix_chain` remain 100% valid.
3. **Multi-turn verification (`2 <= k <= K_max`)**:
   - Reject if `k > K_max` (`window_too_large`).
   - Require every turn to have `kind == "gateway_turn"` (`mixed_source_kind`), identical `target_profile` (`target_mismatch`), and `prefix_chain` with identical `conversation_digest` (`missing_chain_binding` / `mixed_conversations`).
   - Require every adjacent pair `(j - 1, j)` to satisfy:
     - `turn[j].prefix_chain.parent_prefix_digest == turn[j - 1].prefix_chain.post_turn_digest`
     - `turn[j].prefix_chain.user_turn_count == turn[j - 1].prefix_chain.user_turn_count + 1`
     - Otherwise reject deterministically with `chain_broken`.
   - Require the final turn `k`'s last part to carry valid `prefix_handle` and integer `(prefix_input_tokens, prefix_output_tokens)` (`no_prefix` / `prefix_size_unknown`).
4. **Return value (`PrefixWindowResolution`)**: Returns `(CoalescedPrefixWindow, None)` on acceptance or `(None, bounded_reason)` on rejection.

## Positive-Anchored Evidence Boundary & Schema-Failure Fallback

1. **Schema Inlining**: Keep top-level request parameters unchanged (no `response_format` / `text.format` override, preserving the provider cache key) and inline the target JSON Schema in the appended user message.
2. **Parameterized `k`-turn positive-anchored boundary (`build_prefixed_evidence_note`)**:
   - Positively instructs the model to extract **all** durable items stated in the **last `k` user turns and their replies**, explicitly resolving pronouns, entity names, and relative dates into absolute calendar dates using earlier turns as read-only context.
   - Strictly forbids extracting facts supported *only* by turns earlier than the last `k` turns, or by **any** `BEGIN_POWERCONTEXT_<NAME> ... END_POWERCONTEXT_<NAME>` injected memory/context block anywhere in the conversation history.
   - Attaches body-free `source_records(evidence)` in chronological order with `turn_index` (`1..k`), `evidence_id`, multi-part index, and timestamp. Core post-validation rejects any citation outside the window.
3. **Mandatory Schema-Failure Fallback Invariant**:
   - Every consumer using `GatewayPrefixedWindowClient` **must** catch `InvalidInferenceOutputError` (alongside `PrefixedExtractionUnavailable`) and transparently fall back to its normal standalone extractor (`fallback_reason="invalid_output"`), preventing silent fact drops when Schema Inlining occasionally produces invalid JSON on lighter models.

## Shared Core Primitive (`prefixed_window.py`) & Consumer Adapters

Factor `src/powercontext/builtin/inference/prefixed_window.py` exporting:
- `WindowTurnBinding`, `CoalescedPrefixWindow`, `PrefixWindowResolution`
- `resolve_prefix_window(evidence, *, max_turns=8)`
- `build_prefixed_evidence_note(turn_count, *, artifact_family)`
- `estimate_prefixed_cost(instruction_tokens, prefix_input_tokens, prefix_output_tokens, *, cached_input_ratio)`
- `should_use_prefixed_window(window, instruction_text, normal_input_text, estimator, *, cached_input_ratio)`
- `GatewayPrefixedWindowClient` (POST `/gateway/v1/extract` with `X-PowerContext-Scope-ID`, multi-turn `one_pass` continuation, portable `InferenceUsage` parsing, bounded fallback codes).

Consumer integration order:
1. **Atomic Memory** (`atomic_memory/prefixed_extraction.py`): Refactor `prefix_handle()`, `GatewayPrefixedExtractor`, and `GatewayPrefixedConversation` (`one_pass`) onto `prefixed_window.py`.
2. **Experience** (`experience/generation.py` / `incubation.py`) & **Handoff** (`handoff/generation.py`): Optionally route end-of-task / end-of-session generation through `GatewayPrefixedWindowClient` when `resolve_prefix_window()` succeeds and passes the cost gate, preserving full fallback and exact citation contracts.

## Closed-Form Cache Cost Model & Comparison Against Existing Paths

Let `P_hit,k` be the cached prefix tokens of turn `k`, `U_k` the uncached new tokens on the prefixed extraction call (turn `k`'s terminal assistant output plus any unaligned tail), `D_i` the standalone Source size of turn `i` (mean `D_bar`), `S` the appended prefixed instruction overhead (inlined JSON Schema + boundary note + source records, ~530–600 tokens), `S_0` the standalone instruction overhead (~150–300 tokens), `α ∈ (0, 1)` the provider cached-read discount ratio (configurable per target profile; default `0.1`), `k` the coalesced turn count, and `N` the number of whole-trajectory hot-path artifacts fanned out over the same terminal prefix.

### 1. Incremental extraction (`Atomic Memory`, coalescing `k` turns)

- **Existing standalone (`k` per-turn calls)**: `C_ind_1(k) = sum_{i=1..k}(S_0 + D_i)`
- **Existing batched standalone (1 call)**: `C_ind_k(k) = S_0 + sum_{i=1..k} D_i`
- **Existing single-turn prefixed (`k` calls)**: `C_pre_1(k) = sum_{i=1..k}(S + α * P_hit,i + U_i)`
- **Proposed coalesced `k`-turn prefixed (1 call)**:

```text
C_reuse(P_k, k) = S + α * P_hit,k + U_k
```

**Online routing rule**: Route to `/gateway/v1/extract` if and only if `C_reuse(P_k, k) < C_ind(k)`. Under approximately uniform turn deltas (`D_i ≈ D_bar`), the minimum strictly cost-saving turn span is:

```text
k >= k_min = floor((S + α * P_hit,k + U_k) / (S_0 + D_bar)) + 1
```

If `C_reuse >= C_ind` within `K_max`, **do not wait**—immediately fall back to standalone extraction (`not_cheaper`).

### 2. Whole-task / whole-session `N`-way fan-out (`Experience` / `Handoff` / task-end `Atomic Memory`)

- **Accounting boundary**: Foreground inference already paid for writing the prompt cache (sunk cost). Background `1-Write, N-Read` compares `N` cached background reads (`C_reuse = N * (S + α * P_hit + U)`) against `N` uncached standalone full-transcript calls (`C_ind = N * (S_0 + P_hit + U)`).
- Canceling `N * U` on both sides yields the closed-form break-even threshold:

```text
C_reuse < C_ind  <=>  P_hit > (S - S_0) / (1 - α)
```

At `α = 0.1` and `S - S_0 ≈ 500`, any warm trajectory with `P_hit > 556` tokens enters net savings—yielding **~73%–84% measured savings** on typical coding trajectories.

> **Remark (Heterogeneous Provider Generalization)**: Providers vary in minimum cache length `P_min`, block alignment granularity `B` (e.g., 64-token blocks on DeepSeek, 128-token blocks on OpenAI), explicit write premium `β`, and cache eviction TTL `τ`. Without changing the routing structure above, replacing `α * P_hit` with the expected effective cost `α * E[P_hit] + (P - E[P_hit]) + (β - 1) * W_new` (with `W_new = 0` for read-only background fan-out) generalizes directly to heterogeneous commercial and self-hosted backends.

## Quantitative Acceptance Metrics & Verification Results

All numbers below were measured on the prototype implementation (413 Gateway unit tests + 49 pytest cases passing) against live provider APIs and real `pc-gateway` telemetry.

### Acceptance Scorecard

| Metric ID | Acceptance Criterion | Target Threshold | Measured Prototype Result | Status |
| --- | --- | --- | --- | :---: |
| **M1a** | `prefix_chain` Source metadata size | `< 220 B` / Source | **142 B** (compact JSON, body-free) | Pass |
| **M1b** | Window safety matrix (legacy `k = 1`, valid `k = 2/4/8`, rewind `chain_broken`, `mixed_conversations`, `mixed_source_kind`, `target_mismatch`, `incomplete_turn_parts`, `window_too_large`) | `100%` (0 misbound citations) | **10 / 10 (100%)** (+ live simulated `/rewind` → `chain_broken`) | Pass |
| **M1c** | `resolve_prefix_window()` CPU latency (1,000 runs) | `p99 < 1 ms` | **p99 = 2.88 µs** (`k = 1`), **14.71 µs** (`k = 4`), **24.88 µs** (`k = 8`) | Pass |
| **M2a** | Cost-gate zero-inversion safety across 33 live decisions (`α ∈ {0.10, 0.25, 0.50}`) | `0` inversions among approved prefixed calls | **100% zero-inversion safety (0 / 6 approved inverted)**; 84.85% (28/33) exact match (5 misses were conservative fallbacks within 1–10% margin) | Pass |
| **M2b** | Multi-turn coding trajectory savings (`k = 4` vs. batched standalone, 4.8k → 7.3k prefix) | `> 40%` at `α = 0.10` | **-67.94%** (`α = 0.10`), **-42.88%** (`α = 0.25`), **-1.11%** (`α = 0.50`); wall latency **4.38s** vs. 5.10s batched / 9.59s per-turn; `k_min` formula (2 / 3 / 4) matched realized crossover | Pass |
| **M3** | Hot-path 3-artifact fan-out (`Atomic + Experience + Handoff`, 11.2k terminal handle) | KV hit `>= 85%`, savings `>= 75%` at `α = 0.10`, schema `100%` | **93.61% KV hit** (`34,176 / 36,509`), **-83.91%** (`α = 0.10`) / **-69.56%** (`α = 0.25`) / **-45.66%** (`α = 0.50`), **100% schema & citation valid** | Pass |
| **M4a** | 50-case LoCoMo strict QA non-regression & decoy self-echo (`prefixed_anchored_guard` + fallback) | McNemar `p > 0.05` vs. standalone; self-echo `0%` | **28/50 (56.0%) vs. 28/50 (56.0%, McNemar `p = 1.00`)**; Cat 2 temporal **+21.4 pts** (64.3% vs. 42.9%); stock guard dropped to 46.0% (-10 pts); KV hit **90.3%**; self-echo **0.0%** | Pass |
| **M4b** | Quality per Cost (**QPC**, quality per weighted input tokens) | Strictly higher than standalone & `k = 1` | LoCoMo `k = 4` F1-QPC: **0.564** vs. batched **0.464 (+21.4%)** & `k = 1` **0.169 (3.3×)**; 6-task coding Resolve-QPC: **0.468** vs. traditional memory **0.312 (+50.0%)** & no-memory **0.211 (+121.8%)** | Pass |

### Live Cost Crossover Detail (4 Consecutive Coding Turns, 4.8k → 7.3k Tokens)

| Extraction path | Input tokens | Cached tokens | KV hit rate | Valid | Latency | Weighted input (`α = 0.10 / 0.25 / 0.50`) | Savings vs. batched (`α = 0.10 / 0.25`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Normal per turn (×4) | 5,685 | 0 | 0.0% | 4/4 | 9,587 ms | 5,685 / 5,685 / 5,685 | -25.8% / -25.8% |
| Normal batched `k = 4` (×1) | 4,520 | 0 | 0.0% | 1/1 | 5,096 ms | 4,520 / 4,520 / 4,520 | Baseline |
| Prefixed `k = 1` (×4) | 27,209 | 24,832 | 91.3% | 4/4 | 5,878 ms | 4,860.2 / 8,585 / 14,793 | -7.5% / -89.9% (inversion) |
| Coalesced `k = 2` (×2) | 14,555 | 13,312 | 91.5% | 2/2 | 7,563 ms | 2,574.2 / 4,571 / 7,899 | **+43.0%** / -1.1% |
| **Coalesced `k = 4` (×1)** | **8,246** | **7,552** | **91.6%** | **1/1** | **4,375 ms** | **1,449.2 / 2,582 / 4,470** | **+67.94% / +42.88%** |

### Multi-Model Cross-Provider Re-Verification Results (4 Mainstream Model Families)

Using the identical 4-turn coding trajectory, 3-artifact fan-out trajectory, and 15-case frozen LoCoMo-10 factual QA suite (graded by a single fixed judge to eliminate judge drift), we re-verified token savings and output quality across **four mainstream model ecosystems**:

| Model family & protocol | `k = 4` KV hit / weighted input saved (`α = 0.10`) | 3-artifact fan-out KV hit / saved (`α = 0.10`) | Min profitable `k` vs. batched (`α = 0.10 / 0.25 / 0.50`) | 15-case LoCoMo Judge (`normal → k = 4`) | Token F1 (`normal → k = 4`) | Schema valid (with fallback) | Decoy self-echo |
| --- | ---: | ---: | :---: | ---: | ---: | ---: | ---: |
| **DeepSeek** (`deepseek-flash`, Gateway Chat) | **91.6% / -67.9%** | **93.6% / -83.9%** | `2 / 4 / 4` | 14/15 → **13/15** | 42.6% → **47.1%** | 100% (**100%**) | **0%** |
| **OpenAI** (`gpt-6.2-sol`, **Gateway Responses API**) | **87.6% / -47.1%** | **87.6% / -73.0%** | `4 / 4 / none` | 12/15 → **11/15** | 35.7% → 31.2% | 91.7% (**100%**) | **0%** |
| **Anthropic** (`claude-sonnet-5-5`, Native Messages + Core primitive) | **88.6% / -64.1%** | **92.0% / -82.5%** | `2 / 4 / 4` | 14/15 → **12/15** | 15.0% → **24.1%** | 100% (**100%**) | **0%** |
| **Google** (`gemini-4-hydrogen`, Gateway Chat) | *(relay omits cache usage)* | *(relay omits cache usage)* | — | 13/15 → **13/15** | 61.4% → **62.9%** | 100% (**100%**) | **0%** |

#### Cross-model takeaways

1. **Consistent token savings across providers**: Across all three cache-reporting ecosystems (DeepSeek, OpenAI Responses, Anthropic Messages), coalesced `k = 4` saved **47.1%–67.9%** weighted input tokens vs. batched standalone extraction at `α = 0.10`, and 3-artifact fan-out (`Atomic + Experience + Handoff`) saved **73.0%–83.9%** (`87.6%–93.6%` KV hit rate).
2. **Quality consistency & fallback necessity**: Decoy self-echo was **0%** across all four families; Token F1 improved over batched standalone on 3/4 families (DeepSeek +4.5 pts, Claude +9.1 pts, Gemini +1.5 pts); OpenAI `gpt-6.2-sol` experienced one invalid primary JSON output that recovered cleanly via Core's `InvalidInferenceOutputError` fallback (**100% final schema validity**). Across all 60 model-question pairs, Judge accuracy was **53/60 (88.3%)** standalone vs. **49/60 (81.7%)** on `k = 4` (exact tie on Gemini, -1 on DeepSeek and GPT, -2 on Claude), warranting a larger 50+ case check per model before flipping default-on globally.
3. **Protocol & gate findings**: Live OpenAI Responses API (`gpt-6.2-sol`) and Gemini Chat (`gemini-4-hydrogen`) both accepted real gateway-captured `k = 4` chains and deterministically returned `chain_broken` on simulated `/rewind`. Gate inversions were **0/13** on GPT and **0/6** on Claude's 8k-token fan-out (with 3/9 inversions in a 4k-token run triggered by a fallback retry), confirming that the cost gate should remain opt-in and provider-calibrated (`α`) during initial rollout; native Anthropic Messages gateway routing remains a follow-up item.

# Drawbacks

- **Metadata footprint**: Adds 142 bytes of JSON (`prefix_chain`) per gateway-captured Source.
- **Multi-turn recall risk on small models**: Overly large `k` can dilute extraction recall; bounded by `max_turns` (default 8), positive-anchored instructions, and mandatory schema-failure fallback.
- **Provider cache TTL sensitivity**: If a queued window waits past a provider's cache TTL, `/gateway/v1/extract` will pay uncached input. Avoiding artificial sleep delays keeps extraction close to turn completion.

# Rationale and alternatives

- **Why cryptographic `prefix_chain` instead of `journal_position`?** `journal_position` cannot detect interleaved concurrent conversations, `/rewind`, `/fork`, or client compaction. `parent_prefix_digest == prev.post_turn_digest` proves verbatim inclusion with zero stored body text.
- **Why scope this RFC to Atomic Memory, Experience, and Handoff (deferring Topic Memory)?** Those three families share a simple single-pass extraction/synthesis boundary and deliver immediate savings, whereas Topic Memory's multi-stage Probe / Work-Planner engine merits a dedicated follow-up integration PR on top of `prefixed_window.py`.
- **Why a closed-form `α` gate without runtime hit-probability parameters in Stage 1?** Keeping the routing contract to a single configurable `α` avoids uncalibrated parameters while achieving 100% zero-inversion safety across all 33 tested gate decisions.

# Prior art

- **PowerContext single-turn prefixed extraction** ([#2413](https://github.com/oceanbase/powercontext/issues/2413), `atomic_memory/prefixed_extraction.py`) and Gateway `PrefixStore`: established single-turn hot-prefix reuse and `prepared_contexts` checks; this RFC generalizes it to verified `k`-turn chains and 3-family hot-path fan-out.
- **Foreground prompt-caching studies**: *Don't Break the Cache* ([arXiv:2601.06007](https://arxiv.org/abs/2601.06007)) and *Silent and Costly* ([arXiv:2610.34817](https://arxiv.org/abs/2610.34817)) analyze foreground prefix preservation; this RFC extends cache coherence into background multi-artifact extraction with verifiable `prefix_chain` bindings.
- **Cache-aware cost inversion in prompt compression**: *CAPC* ([arXiv:2607.15516](https://arxiv.org/abs/2607.15516)) models cache-tier inversion for prompt compression; this RFC addresses online cost routing and `k`-turn coalescing for background memory extraction.
- **Static-template caching in memory systems**: *VikingMem* ([arXiv:2605.29640](https://arxiv.org/abs/2605.29640)) caches static extraction instructions and schemas; this RFC reuses the foreground agent's live conversation trajectory prefix across multiple artifact families (`1-Write, N-Read`).

# Unresolved questions

1. Should default `max_turns` (`K_max`) ship as `4` (conservative recall on lighter models) or `8` (higher amortization on coding loops)?
2. Should `cached_input_ratio` (`α`) become configurable per Gateway target profile in Stage 2 or in a small follow-up PR?

# Future possibilities

- **Topic Memory single-pass Global Evolver integration**: Reuse `prefixed_window.py` strictly when a Topic Memory batch forms one contiguous conversation window without Work-Planner splitting.
- **Adaptive cache-hit calibration**: Feed observed `InferenceUsage.cache_read_tokens / prefix_input_tokens` back into an age-aware expected-hit estimator `E[P_hit]` to adapt automatically to heterogeneous provider TTLs and self-hosted KV eviction.
- **Optional short idle coalescing window**: Once production window-size distributions are observed, evaluate an opt-in 10–30s idle coalescing window for rapid chat workloads.
