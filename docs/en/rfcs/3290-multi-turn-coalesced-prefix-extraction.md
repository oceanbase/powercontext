---
title: "RFC 3290: Multi-turn coalesced prefix extraction for gateway-captured sessions"
description: "Define contiguous multi-turn window boundaries, verifiable source-chain bindings, closed-form cache-cost routing, default one_pass coverage, and pre-rollout acceptance criteria."
---

- Proposal Name: `multi_turn_coalesced_prefix_extraction`
- Start Date: 2026-12-15
- RFC PR: [oceanbase/powercontext#3290](https://github.com/oceanbase/powercontext/pull/3290)
- Tracking Issue: [oceanbase/powercontext#3177](https://github.com/oceanbase/powercontext/issues/3177)

# Summary

This RFC generalizes PowerContext's gateway prefixed extraction from single-turn Atomic Memory windows ([#2413](https://github.com/oceanbase/powercontext/issues/2413), `_one_turn`) into a **verifiable, artifact-agnostic multi-turn coalesced prefix-reuse primitive** (`prefixed_window.py`), initially scoped to **Atomic Memory** (covering both `GatewayPrefixedExtractor` and the auto-selected `one_pass` mode via `GatewayPrefixedConversation`). It defines: (1) exact window admission rules (`1 <= k <= K_max`, default `K_max = 4`) and a body-free cryptographic prefix-inclusion chain (`prefix_chain`) binding consecutive gateway-captured Sources to the latest turn's `PrefixEntry`; (2) parameterized `k`-turn evidence boundaries with injected-block exclusion and mandatory schema-failure fallback; (3) a closed-form cache-cost routing gate against existing extraction paths; and (4) prototype feasibility evidence separated clearly from the full pre-rollout evaluation plan required before enabling multi-turn reuse by default.

This document is a design proposal; it does not mean the behavior has shipped.

# Motivation

PowerContext Gateway ([#2413](https://github.com/oceanbase/powercontext/issues/2413)) retains each terminal turn's wire request, terminal output, `prepared_contexts` bindings, and upstream `session-id` in an in-memory `PrefixStore`, exposing `/gateway/v1/extract` so Core can append an extraction instruction and read the conversation from the provider's prompt cache.

In production and prototype testing, the current single-turn Atomic Memory path has four concrete gaps:

1. **Single-turn window restriction (`_one_turn`)**: `prefix_handle()` rejects any window with 2+ consecutive turns from the same conversation, falling back to uncached extraction even though the final turn's `PrefixEntry` already contains all earlier turns in the window.
2. **Short single-turn cost inversion**: Because Schema Inlining and evidence boundary instructions add ~530–600 uncached tokens to `/gateway/v1/extract`, single-turn (`k = 1`) prefix reuse on short deltas frequently triggers `not_cheaper` fallbacks—and causes severe cost inversion if forced. Coalescing `k` consecutive turns amortizes fixed instruction and cached-prefix read costs once across all `k` turns (within the regime where `C_reuse(k) < C_ind(k)`).
3. **Missing cross-turn provenance verification**: Current `gateway_turn` metadata lacks a verifiable prefix inclusion chain, so concurrent conversations in the same Scope, client `/rewind`, `/fork`, or context compaction could silently misbind `evidence_id` citations across turns.
4. **Missing portable cache telemetry & schema-failure fallback**: Chat Completions providers that report `usage.prompt_cache_hit_tokens` are not yet mapped into `usage.input_tokens_details.cached_tokens`, and schema-inlined extraction calls need consistent fallback to standalone extraction on `InvalidInferenceOutputError`.

# Guide-level explanation

## Scope and explicit non-goals

| Category | Status in this RFC | Rationale |
| --- | --- | --- |
| **Gateway `prefix_chain` + Chat cache-hit mapping** | **In scope (Stage 1 PR)** | Minimal, backward-compatible metadata (142 B/Source), Responses API replay-envelope canonicalization, and portable `cached_tokens` telemetry. |
| **Core shared primitive (`prefixed_window.py`) + Atomic Memory (`1 <= k <= K_max`, including `one_pass`)** | **In scope (Stage 2 PR, opt-in)** | Unblocks naturally queued multi-turn windows for both single-step extraction and the default `one_pass` mode (`ServerSettings.configure_gateway_memory_processing()`), gated behind opt-in rollout until pre-rollout evaluation passes. |
| **Experience & Handoff** | **Out of scope (future work)** | Existing implementations do **not** resend raw conversation transcripts: `experience/incubation.py` consumes `kind == "task-outcome"` summary Sources and `handoff/generation.py` consumes `DefaultHandoffEvidenceProjector`-projected evidence bounded by `max_bytes`. Any future prefix-reuse proposal for them must benchmark against those real inputs rather than a raw-transcript baseline. |
| **Topic Memory** | **Out of scope (follow-up PR)** | Shared primitive remains interface-compatible, but Topic Memory's Probe / Work-Planner / Temporary-Topic state machine should be evaluated separately for single-pass Global Evolver windows only. |
| **Profile & Dreaming** | **Explicitly excluded (cold path)** | Scheduled daily / cross-session offline batches operate on cold or multi-session data; always use normal offline paths. |
| **Worker idle-timer coalescing & adaptive TTL calibration** | **Out of scope (future work)** | First release consumes naturally queued consecutive turns without adding worker sleep/timer complexity or uncalibrated probability parameters. |

## Core concepts

- **Contiguous Prefix Window (`W_k`)**: An ordered sequence of `k` consecutive gateway-captured turns (`1 <= k <= K_max`, default `K_max = 4`) belonging to the same Scope, target profile, and linear wire prefix, with an active `prefix_handle` on turn `k`.
- **Prefix Inclusion Chain (`prefix_chain`)**: Body-free metadata written by Gateway (`conversation_digest`, `parent_prefix_digest`, `post_turn_digest`, `user_turn_count`) that proves turn `j - 1` appears verbatim before turn `j` in the wire history.
- **Dynamic `k` Selection (No Forced Waiting)**: `k` is not a fixed wait count. Core takes `k = min(k_avail, K_max)` from the naturally queued contiguous chain and routes to `/gateway/v1/extract` if and only if the closed-form cost gate confirms `C_reuse(k) < C_ind(k)`; otherwise it falls back immediately (`not_cheaper`). Larger backlogs (e.g., 10 consecutive turns) are processed in bounded chunks of at most `K_max` turns rather than stuffed into one oversized extraction call.

## Walkthrough example

1. A user finishes 4 consecutive turns (`T1` through `T4`) in one conversation. Gateway captures each turn with matching `conversation_digest` and chained digests (`T2.parent == T1.post`, ..., `T4.parent == T3.post`), placing `prefix_handle` and token counts on `T4`'s final Source part.
2. Core's `resolve_prefix_window(evidence, max_turns=4)` verifies the 4-turn chain in microseconds, checks the closed-form cost inequality, and executes Atomic Memory processing (either `GatewayPrefixedExtractor` or the default `one_pass` `GatewayPrefixedConversation`) anchored to the **last 4 user turns** (excluding all `BEGIN_POWERCONTEXT_*` blocks).
3. If the session prefix has grown very long (e.g., 50k–100k tokens) while the 4-turn delta is short enough that `S + α * P_hit,k + U_k >= S_0 + sum(D_i)`, the cost gate rejects prefix reuse (`not_cheaper`) and immediately runs standalone extraction without waiting.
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
- **Epistemic boundary (Conversation Provenance & Prefix-Continuity Verification)**: `prefix_chain` proves wire-level parent-child inclusion across captured turns, window consistency, deterministic detection of `/rewind`, `/fork`, compaction, or interleaved sessions, and exact Source binding. It does **not** prove provider-side KV cache residency or non-eviction; realized KV cache hits are verified independently via provider `cached_tokens` telemetry.
- **Body-free invariant**: Only truncated SHA-256 hex digests and integer counters are stored in Source metadata; no prompt text, memory text, or credentials enter Sources or evidence.
- **Portable cache-read telemetry**: In `gateway/crates/pc-gateway-app/src/ingress.rs`, map Chat Completions `usage.prompt_cache_hit_tokens` into `usage.input_tokens_details.cached_tokens` so Core receives accurate cache-read counts across OpenAI-compatible providers.

## Window Admission Contract (`resolve_prefix_window`)

Given ordered evidence `evidence: tuple[EvidenceItem, ...]` and `max_turns: int = 4` (configurable up to `8`):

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

## Evidence Boundary, Prompt Parity & Schema-Failure Fallback

1. **Schema Inlining**: Keep top-level request parameters unchanged (no `response_format` / `text.format` override, preserving the provider cache key) and inline the target JSON Schema in the appended user message.
2. **Parameterized `k`-turn evidence boundary (`build_prefixed_evidence_note`)**:
   - Explicitly scopes extraction to the **last `k` user turns and their replies**, while forbidding facts supported *only* by earlier turns or by **any** `BEGIN_POWERCONTEXT_<NAME> ... END_POWERCONTEXT_<NAME>` injected block anywhere in the conversation history.
   - Attaches body-free `source_records(evidence)` in chronological order with `turn_index` (`1..k`), `evidence_id`, multi-part index, and timestamp. Core post-validation rejects any citation outside the window.
   - **Prompt-parity discipline**: Any general extraction-quality rule (such as converting relative dates into absolute calendar dates) must be applied consistently to both standalone and prefixed prompts (or isolated in controlled ablations), rather than bundled exclusively into the prefixed boundary note.
3. **Mandatory Schema-Failure Fallback Invariant**:
   - Every consumer using `GatewayPrefixedWindowClient` **must** catch `InvalidInferenceOutputError` (alongside `PrefixedExtractionUnavailable`) and transparently fall back to its normal standalone path (`fallback_reason="invalid_output"`), preventing silent fact drops when Schema Inlining occasionally produces invalid JSON.

## Shared Core Primitive (`prefixed_window.py`) & `one_pass` Integration

Factor `src/powercontext/builtin/inference/prefixed_window.py` exporting:
- `WindowTurnBinding`, `CoalescedPrefixWindow`, `PrefixWindowResolution`
- `resolve_prefix_window(evidence, *, max_turns=4)`
- `build_prefixed_evidence_note(turn_count, *, artifact_family)`
- `estimate_prefixed_cost(instruction_tokens, prefix_input_tokens, prefix_output_tokens, *, cached_input_ratio)`
- `should_use_prefixed_window(window, instruction_text, normal_input_text, estimator, *, cached_input_ratio)`
- `GatewayPrefixedWindowClient` (POST `/gateway/v1/extract` with `X-PowerContext-Scope-ID`, multi-turn `one_pass` continuation, portable `InferenceUsage` parsing, bounded fallback codes).

### First-class `one_pass` coverage

In `src/powercontext/server/settings.py` (`configure_gateway_memory_processing`), enabling `prefix_extraction_gateway_url` automatically selects `atomic_memory_processing_mode = "one_pass"` unless explicitly overridden. Accordingly, Stage 2 must wire **both** Atomic Memory paths onto `prefixed_window.py`:
1. **Single-step extraction (`GatewayPrefixedExtractor`)**: Refactor `prefix_handle()` and extraction dispatch onto `resolve_prefix_window()` + `GatewayPrefixedWindowClient`.
2. **Default `one_pass` mode (`GatewayPrefixedConversation` + `one_pass.py`)**: Replace single-turn `PREFIX_EVIDENCE_NOTE` with `build_prefixed_evidence_note(window.turn_count, ...)`, enforce the cost gate over the full `one_pass` initial instruction + continuation budget, and preserve deterministic fallback to standalone `one_pass` / extraction when `resolve_prefix_window()` rejects or `InvalidInferenceOutputError` occurs.

## Dynamic-Prefix Cache Cost Model & Online Routing

At turn `i` (`i = 1..k`), let `P_hit,i` be the realized cached conversation prefix (growing across turns, e.g., `10k -> 12k -> 15k -> 18k`), `U_i` the uncached suffix of a turn-`i` single-turn prefixed call, `D_i` the standalone Source size of turn `i`, `S_0,eff = α * S_0,hit + S_0,new` the effective instruction cost of stateless extraction (explicitly accounting for static prompt/schema caching where supported), `S` the coalesced prefixed instruction overhead (~530–600 tokens), `U_agg,k` the **complete** uncached suffix billed at full rate in the coalesced request (distinct from turn `k`'s single-turn `U_k`), `α ∈ (0, 1)` the single provider-agnostic cache-read discount ratio (configurable per target profile; default `0.1`), and `k` the coalesced turn count.

### Comparing all three extraction regimes (`Atomic Memory`)

1. **Stateless standalone extraction (accounting for static prompt caching)**:
   - Per-turn (`k` calls): `C_stateless_1(k) = sum_{i=1..k}(S_0,eff + D_i)`
   - Batched (`1` call): `C_stateless_k(k) = S_0,eff + sum_{i=1..k} D_i`
2. **Existing single-turn prefixed extraction (`k` calls over growing `P_hit,i`)**:
   - `C_pre_1(k) = sum_{i=1..k}(S + α * P_hit,i + U_i)`
3. **Proposed coalesced `k`-turn prefixed extraction (`1` call)**:

```text
C_agg(k) = S + α * P_hit,k + U_agg,k
```

**Theoretical special case (fixed prefix `P_0`)**: Under the simplifying assumption that all `k` calls hit a fixed cached prefix `P_0` and each delta `D_i` is uncached, per-turn reuse costs `sum_{i=1..k}(S_0 + α * P_0 + D_i)` vs. coalesced `S + α * P_0 + sum_{i=1..k} D_i`, giving net savings `(k - 1) * (S_0 + α * P_0) - (S - S_0)`. Even when individual calls already receive an `α = 0.1` cache discount, coalescing saves `k - 1` repeated prefix reads and instruction overheads.

**Production online routing rule (direct minimum-cost selection)**: Rather than relying on a fixed-prefix heuristic, the runtime router compares estimated realized end-to-end cost directly from observed `P_hit,k`, uncached suffix `U_agg,k`, static-prompt cost `S_0,eff`, and output/fallback terms under one unified provider-agnostic ledger (`C_total = C_input + C_output + C_retry + C_reconcile`), choosing whichever path is strictly cheaper:

```text
Route(W_k) = argmin_{path in {stateless, coalesced}} est_C_total(path, W_k)
```

**Long-prefix behavior**: Because `α * P_hit,k` grows linearly with session prefix length `P_hit,k`, when a session reaches 50k–100k tokens and the recent `k`-turn delta `sum(D_i)` is small, `C_agg(k)` will legitimately exceed `C_stateless_k(k)` even for `k = K_max`. In that regime, the gate **must** reject (`not_cheaper`) and fall back immediately to standalone extraction rather than waiting or forcing an unprofitable cached read.

> **Remark (Heterogeneous Provider Generalization)**: Providers vary in minimum cache length `P_min`, block alignment granularity `B` (e.g., 64-token blocks on DeepSeek, 128-token blocks on OpenAI), explicit write premium `β`, and cache eviction TTL `τ`. Without defining separate per-provider cost functions or changing the routing structure above, replacing `α * P_hit` with the expected effective cost `α * E[P_hit] + (P - E[P_hit]) + (β - 1) * W_new` (with `W_new = 0` for read-only background reuse) generalizes directly across commercial providers.

## Prototype Feasibility Evidence (Mechanism & Protocol Verification)

We built an isolated prototype (413 Gateway unit tests + 49 pytest cases passing) and ran small-scale live probes against real `pc-gateway` and four model ecosystems to verify **mechanism correctness** (prefix-chain binding, cache hit passthrough, cost-gate math, Responses API canonicalization, and schema fallback).

> **Scope caveat**: The measurements below establish **mechanism feasibility only**. They do **not** yet establish production savings on 10k–100k token sessions, statistical non-inferiority across models, coding-session fact recall, or `one_pass` end-to-end equivalence. Those claims are gated by the Pre-Rollout Acceptance Evaluation Plan in the next section.

### Mechanism & protocol checks (verified)

| Check ID | Dimension | Measured Prototype Result |
| --- | --- | --- |
| **P1** | `prefix_chain` Source metadata size | **142 B** compact JSON (body-free) |
| **P2** | Window safety matrix (legacy `k = 1`, valid `k = 2/4/8`, `/rewind` `chain_broken`, `mixed_conversations`, `mixed_source_kind`, `target_mismatch`, `incomplete_turn_parts`, `window_too_large`) | **10 / 10 (100%)** unit pass + live simulated `/rewind` → `chain_broken` on DeepSeek Chat, OpenAI Responses API, and Gemini Chat |
| **P3** | `resolve_prefix_window()` CPU latency (1,000 runs) | **p99 = 2.88 µs** (`k = 1`), **14.71 µs** (`k = 4`), **24.88 µs** (`k = 8`) |
| **P4** | Responses API replay-envelope canonicalization (`gpt-6.2-sol`) | Verified live: stripping transient `id`/`status` while preserving `call_id` + content allows `k = 1/2/4` chain acceptance and deterministic `/rewind` rejection (183 core + 76 app Rust tests passing) |

### Small-scale cross-provider feasibility probe (single 4-turn trajectory at 4.8k → 7.3k prefix; 15-case LoCoMo smoke check)

| Model family & protocol | `k = 4` KV hit / weighted input delta vs. batched (`α = 0.10`) | Min profitable `k` on this 4.8k–7.3k trace (`α = 0.10 / 0.25 / 0.50`) | 15-case LoCoMo smoke (`normal → k = 4`) | Extracted memories (`normal → k = 4`) | Schema valid (with fallback) | Decoy self-echo |
| --- | ---: | :---: | ---: | ---: | ---: | ---: |
| **DeepSeek** (`deepseek-flash`, Gateway Chat) | **91.6% / -67.9%** | `2 / 4 / 4` | 14/15 → 13/15 | 41 → 65 | 100% (**100%**) | **0%** |
| **OpenAI** (`gpt-6.2-sol`, **Gateway Responses API**) | **87.6% / -47.1%** | `4 / 4 / none` | 12/15 → 11/15 | 35 → 18 | 91.7% (**100%**) | **0%** |
| **Anthropic** (`claude-sonnet-5-5`, Native Messages + Core primitive) | **88.6% / -64.1%** | `2 / 4 / 4` | 14/15 → 12/15 | 53 → 55 | 100% (**100%**) | **0%** |
| **Google** (`gemini-4-hydrogen`, Gateway Chat) | *(relay omitted cache usage)* | — | 13/15 → 13/15 | 36 → 44 | 100% (**100%**) | **0%** |

#### Key findings & known gaps surfaced by the probe

1. **Cache reuse and fallback work across providers**: All three cache-reporting ecosystems achieved **87.6%–91.6%** KV hit rate on the `k = 4` trajectory; decoy self-echo was **0%** across all four models; `gpt-6.2-sol` had 1 invalid primary JSON output that recovered cleanly via `InvalidInferenceOutputError` fallback (**100% final schema validity**).
2. **Cost gate is essential**: At `α = 0.50`, `gpt-6.2-sol` `k = 4` cost 7.8% more than batched standalone; on the DeepSeek 4-turn trace, `k = 1` prefixed cost 7.5% more at `α = 0.10` and 89.9% more at `α = 0.25`.
3. **Open quality & scale gaps that must be resolved before default-on**:
   - **Prompt confounding**: The prototype prefixed prompt included explicit relative-date resolution rules not present in the stock standalone prompt, so earlier LoCoMo temporal gains cannot yet be attributed cleanly to the prefixed path vs. the prompt rule.
   - **Underpowered QA sample**: 15 questions per model (and even 50 questions on DeepSeek) cannot establish quality equivalence via `p > 0.05`.
   - **OpenAI extraction count drop**: `gpt-6.2-sol` extracted fewer memories under `prefixed_k4` (18 vs. 35) even though Judge accuracy differed by only 1 question; this needs root-cause inspection on larger samples.
   - **Short prefix only**: A single 4.8k → 7.3k trajectory does not test 10k / 50k / 100k sessions where `α * P_hit` becomes large.
   - **`one_pass` untested live**: The probe exercised single-step extraction (`GatewayPrefixedExtractor`), not the default `one_pass` mode (`GatewayPrefixedConversation`).

## Pre-Rollout Acceptance Evaluation Plan (Required Before Default-On)

Stage 1 (Gateway `prefix_chain` + telemetry) and Stage 2 (Core `prefixed_window.py` + opt-in multi-turn Atomic Memory) may proceed behind an explicit opt-in flag. **Before enabling multi-turn coalesced prefix extraction by default**, the following six evaluation gates must be completed on official provider endpoints (not third-party relays):

1. **Controlled prompt ablation**: Evaluate three arms—`Standalone (stock)`, `Standalone + identical date/anchoring rules`, and `Prefixed (k = 1/2/4)`—so prompt improvements and prefix-reuse path effects are measured independently.
2. **Power-analyzed paired non-inferiority test**: Define primary quality metrics (**QA Accuracy** and **Fact F1**) and the statistical unit (**paired identical questions**); estimate sample size from pilot paired variance for a pre-specified margin `Δ` (e.g., `Δ <= 2.5`–`3.0` percentage points, one-sided 95% paired Bootstrap CI lower bound `>= -Δ`), apply multiple-comparison correction (e.g., Holm-Bonferroni) across models/datasets, and report per-category breakdowns (`single-hop`, `multi-hop`, `temporal`, `open-domain`) so aggregate CIs cannot mask single-category regressions.
3. **Coding-session factual recall & freshness verification**: Evaluate multi-turn coding sessions with an item-by-item checklist of durable engineering facts (file paths, commands, constraints, root causes, user preferences) alongside **Memory Freshness** (fact-to-retrievability latency) and **Extraction Delay** (wait + inference time) across `k ∈ {1, 2, 4, 8}`.
4. **Multi-length long-prefix paired cost matrix**: Debug on 10 sessions and validate on **30–50 independent trajectories** sliced across prefix lengths **`10k`, `50k`, and `100k` tokens** with `k ∈ {1, 2, 4}` paired on identical trajectories, reporting:
   - Cost-gate admission rate (how often prefixed reuse is actually cheaper at each prefix length),
   - Realized end-to-end cost `C_total = C_input + C_output + C_retry + C_reconcile` (including cache writes/reads and fallbacks without double-counting),
   - Empirical cost-gate inversion rate with its **95% confidence interval** (targeting `0%` empirically rather than assuming it as a theoretical guarantee).
5. **Dedicated `one_pass` evaluation**: Benchmark `GatewayPrefixedConversation` (`one_pass`, the auto-selected default when gateway prefix extraction is enabled) separately on both full `C_total` and final memory-bank quality (ADD / UPDATE / DELETE fidelity).
6. **Official cache-telemetry verification**: Confirm realized cache-read counters on official provider endpoints (including Google Gemini `cachedContentTokenCount` and Alibaba DashScope/Qwen where applicable, plus native Anthropic Messages if Gateway adds an Anthropic route).

# Drawbacks

- **Metadata footprint**: Adds 142 bytes of JSON (`prefix_chain`) per gateway-captured Source.
- **Diminishing trigger rate on very long prefixes with tiny deltas**: At 50k–100k prefix lengths, short incremental windows will frequently hit `not_cheaper` and fall back to standalone extraction; the cost gate protects against inversions, but net savings depend on session delta sizes.
- **Recall, output-budget, and memory-freshness tradeoffs**: Larger `k` increases context complexity, output-budget pressure, and write latency (facts from turn 2 may not be retrievable until turn 4 finishes). `max_turns` (default `4`, empirically tuned across `k ∈ {1, 2, 4, 8}`) bounds this Cost–Quality–Freshness tradeoff alongside prompt parity and mandatory schema-failure fallback.
- **Provider cache TTL sensitivity**: If a queued window waits past a provider's cache TTL, `/gateway/v1/extract` will pay uncached input. Avoiding artificial sleep delays keeps extraction close to turn completion.

# Rationale and alternatives

- **Why cryptographic `prefix_chain` instead of `journal_position`?** `journal_position` cannot detect interleaved concurrent conversations, `/rewind`, `/fork`, or client compaction. `parent_prefix_digest == prev.post_turn_digest` proves verbatim wire-level inclusion with zero stored body text (while realized provider KV hits remain verified independently via `cached_tokens`).
- **Why scope this RFC to Atomic Memory (including `one_pass`) and keep Experience / Handoff out of scope?** Existing `Experience` (`experience/incubation.py`) reads `task-outcome` summaries and existing `Handoff` (`handoff/generation.py`) reads `DefaultHandoffEvidenceProjector` projections rather than full raw transcripts. Benchmarking them fairly requires comparing against their actual projected inputs (and measuring whether bypassing summary projection improves quality enough to justify prefix read costs), which belongs in a dedicated follow-up proposal once `prefixed_window.py` is proven on Atomic Memory.
- **Why default `max_turns = 4` instead of `8`?** `max_turns` is constrained jointly by memory freshness, per-call output budget, and extraction quality rather than acting as a guaranteed recall floor; `4` is the conservative default that crossed break-even across DeepSeek, OpenAI, and Anthropic probes, to be validated empirically across `k ∈ {1, 2, 4, 8}`. Workloads with rapid short tool loops can opt into `max_turns` up to `8`.
- **Why one unified provider-agnostic cost model (`α`) instead of bespoke per-provider cost functions?** Keeping a single routing contract parameterized by `α` avoids per-provider maintenance drift and uncalibrated parameters while comparing actual observed prefix and suffix sizes directly.

# Prior art

- **PowerContext single-turn prefixed extraction** ([#2413](https://github.com/oceanbase/powercontext/issues/2413), `atomic_memory/prefixed_extraction.py`) and Gateway `PrefixStore`: established single-turn hot-prefix reuse, `one_pass` continuation, and `prepared_contexts` checks; this RFC generalizes them to verified `k`-turn chains.
- **Foreground prompt-caching studies**: *Don't Break the Cache* ([arXiv:2601.06007](https://arxiv.org/abs/2601.06007)) and *Silent and Costly* ([arXiv:2610.34817](https://arxiv.org/abs/2610.34817)) analyze foreground prefix preservation; this RFC extends cache coherence into background multi-turn extraction with verifiable `prefix_chain` bindings.
- **Cache-aware cost inversion in prompt compression**: *CAPC* ([arXiv:2607.15516](https://arxiv.org/abs/2607.15516)) models cache-tier inversion for prompt compression; this RFC addresses online cost routing and `k`-turn coalescing for background memory extraction.
- **Static-template caching in memory systems**: *VikingMem* ([arXiv:2605.29640](https://arxiv.org/abs/2605.29640)) caches static extraction instructions and schemas; this RFC reuses the foreground agent's live conversation trajectory prefix across contiguous turns.

# Unresolved questions

1. What exact non-inferiority margin `Δ` (e.g., 2% vs. 3% quality drop tolerance) and target model list should gate flipping multi-turn prefix extraction from opt-in to default-on?
2. Should `cached_input_ratio` (`α`) become configurable per Gateway target profile in Stage 2 or in a small follow-up PR?
3. Should the relative-date resolution rule be adopted into the shared standalone + prefixed Atomic Memory prompt after controlled ablation confirms net benefit?

# Future possibilities

- **Experience & Handoff hot-prefix evaluation against authentic inputs**: Benchmark whether direct hot-prefix generation improves end-to-end cost or quality over existing `task-outcome` (`experience/incubation.py`) and `DefaultHandoffEvidenceProjector` (`handoff/generation.py`) pipelines.
- **Topic Memory single-pass Global Evolver integration**: Reuse `prefixed_window.py` strictly when a Topic Memory batch forms one contiguous conversation window without Work-Planner splitting.
- **Native Anthropic Messages Gateway route**: Extend `pc-gateway` beyond OpenAI Responses and Chat Completions so Anthropic prompt-caching sessions can reuse the same Gateway path natively.
- **Adaptive cache-hit calibration**: Feed observed `InferenceUsage.cache_read_tokens / prefix_input_tokens` back into an age-aware expected-hit estimator `E[P_hit]` to adapt automatically to heterogeneous provider TTLs and self-hosted KV eviction.
- **Optional short idle coalescing window**: Once production window-size distributions are observed, evaluate an opt-in 10–30s idle coalescing window for rapid chat workloads.
