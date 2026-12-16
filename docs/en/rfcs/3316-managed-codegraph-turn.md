---
title: "RFC 3316: Keep CodeGraph excerpts stable across tool calls"
description: "Allow Managed tool continuations to reuse the original code excerpts after edits until the existing five-minute binding expires."
---

- Proposal Name: `managed_codegraph_turn`
- Start Date: 2026-12-16
- RFC PR: [oceanbase/powercontext#3316](https://github.com/oceanbase/powercontext/pull/3316)

# Summary

Let a Managed target opt in to keeping the exact CodeGraph excerpts from the first approved request during tool calls in the same user turn. Only a change to the contents of a still eligible file qualifies. Keep the original five-minute expiry and all other checks. Strict validation remains the default.

# Motivation

An agent reads a file, edits it, then asks the model to interpret test results. Today the edit invalidates the prepared block if it cited that file. A fresh prepare can return no code while the index is stale. Removing the block changes an early part of the prompt, so the provider may charge uncached rates for much of the history that follows.

A local experiment used the [frozen 24 tasks](https://github.com/oceanbase/powercontext/tree/8f3eee0c9ef6fad4b3bd13fd7c5852eae6bfd07b/docs/benchmarks/token-savings), Managed CodeGraph and Steering on `8f3eee0c9` with an experimental opt-in, Codex CLI 0.162.1 and `gpt-5.6-sol` at medium effort.

| Solve requests with known usage | Requests | Strict points | Estimated snapshot points | Reduction |
| --- | ---: | ---: | ---: | ---: |
| Initial investigation, 492 and 698 | 22 | 15.35646 | 12.43753 | 19.01% |
| First attempt per task, all 24 | 342 | 262.31744 | 255.57509 | 2.57% |
| First attempts excluding 492 and 698 | 320 | 246.96098 | 243.13756 | 1.55% |
| First complete run per task, 23 tasks | 337 | 256.32558 | 247.22580 | 3.55% |
| All 31 attempts including interruptions | 437 | 350.73632 | 342.15149 | 2.45% |

The rows overlap. On first attempts, six tasks saved points, 17 were unchanged and one cost more. Two interrupted requests had unknown usage and are excluded. Task 505 never completed in four attempts.

Only the strict path called the provider. We replayed recorded tool steps for 492 and 698 and mirrored requests locally for the other 22 tasks. We held outputs and first-request cache reads fixed and estimated the input difference with `o200k_base`. All 311 uninterrupted-prefix continuations on first attempts read the previous input length minus three tokens from cache. We used that rule for stable prefixes and the observed 8,064 cached tokens for a prefix break. At 100/10/500 points per million uncached input, cached input and output tokens, respectively, first attempts saved 81,156 uncached tokens and added 137,325 cached tokens. These estimates exclude memory generation and do not measure changes in solve quality or actual bills.

# Guide-level explanation

With the option enabled, an edit alone leaves the original excerpt in place. Treat it as a snapshot. Read the file again to see current code. A new user message starts a fresh selection. A long turn can still lose its excerpts when the binding expires.

# Reference-level explanation

1. Gateway uses its existing scope, conversation and message anchor to replay the exact block and binding. Core must verify the same previously approved binding, target, policy and unchanged history through the user message. Only a recognized tool continuation qualifies. A caller-supplied turn ID alone is insufficient. Missing evidence, a changed prefix or an unknown message shape falls back to strict validation.
2. Core checks every cited file. Accept a digest mismatch only if the file remains present and indexable in the same repository and every other dependency passes. Deletion, exclusion, an unavailable repository or an unverifiable dependency still invalidates reuse. Keep identity, authorization, Memory revisions, privacy checks and exact injected byte ranges intact.
3. Bind the decision to this request at `before_send` and recheck dependencies at `before_release`. Neither stage extends the binding. Keep existing refresh and withholding behavior on other failures, including expiry during inference. Standalone mode and direct `validate_reuse` calls stay unchanged. No new public endpoint or persistent store is needed.

Test identical injected bytes after an edit, strict behavior across turns and targets, deletion, revoked access, changed Memory, tampering and expiry before send or release.

# Drawbacks

An edit can remove sensitive text while leaving the file eligible. The original excerpt may still be sent. Keep strict mode where edits must take effect immediately.

Task 22 illustrates a cost risk. On its first attempt, the strict path lost the excerpt at request 14. The experiment kept it until request 20, after 304 seconds of cumulative Gateway time. By then the prefix was longer. Assuming the same 8,064-token cache read at the later break, the 24 known requests cost an estimated 0.51495 points more. Request 25 was interrupted. A separate 231-second run saved an estimated 1.84248 points on a different trajectory.

# Rationale and alternatives

Strict refresh favors freshness. Extending the lifetime would also change how long other evidence can be reused. This proposal limits the exception to file edits within the existing window.

# Prior art

[RFC 2086](2086-core-inference-gates-and-optional-gateway.md) defines short-lived reuse proofs. [PR #2425](https://github.com/oceanbase/powercontext/pull/2425) added per-file validation and one refresh on stale replay.

# Unresolved questions

What is the minimum evidence Core needs to distinguish a continuation from a replay of the same history in another turn?

# Future possibilities

A separate proposal could explore issuing a new binding for the same bytes after fresh authorization and dependency checks. This proposal neither renews nor reissues bindings.
