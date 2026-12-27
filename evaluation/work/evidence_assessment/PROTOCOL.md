# Work evidence assessment protocol v1

This is the [evaluation-first scope of #1939](https://github.com/oceanbase/powercontext/issues/1939#issuecomment-8110196166).
The [#1938 experiment](https://github.com/oceanbase/powercontext/issues/1938#issuecomment-6110678520) reported a
false-sufficient rate of 0.317 against a 0.25 limit on another task. This experiment measures claim support separately.
It makes no changes under `src/`. An advisory flag asks a reviewer to check evidence. It never acknowledges a
transfer, edits an Artifact, upgrades a declaration, changes a check status or completes a task.

## Decision rule fixed before held-out evaluation

- `MAX_FALSE_ACCUSATION_RATE = 0.15` limits flags on all accurate claims.
- `MAX_MISSED_UNSUPPORTED_RATE = 0.25` limits unflagged unsupported claims. Apply it to both the
  adjudicated subset and the effective rate across **all** unsupported cases, including fallback.
- A candidate with a model must also lower the effective miss rate **in each** of `too_broad`,
  `partly_tested` and `contradicted` compared with deterministic checks on the identical held-out cases.
  A tie in any category fails. Correct deterministic flags are kept for all candidates.
- Compare unrounded point estimates. Equality with a limit passes. A failed gate yields **`do_not_adopt`**,
  a first-class result. Passing every gate yields `adopt_advisory` for that candidate only. The deterministic
  comparator, calibration alone, incomplete runs and missing denominators (including no adjudicated accurate
  claims) yield `not_assessed`. A positive result only warrants considering a separate integration proposal.
  No held-out retuning, model shopping or changes to these limits.

## Input design and labels

The two JSON files are manually authored public fixtures in English and Chinese, independent scenarios rather
than translations. Calibration has four cases per language and category (48), held-out has six (72). Both mix
Handoff statements, Task Outcome observations (WorkClaim) and checks (TaskCheck). Use one group per independent
scenario and keep variants in the same group and split. Reject duplicate case IDs, cross-split groups and repeated
claim plus complete evidence text (SHA-256, independent of reference names, labels and citation order). Validate
both manifests before inference. Keep labels, identifiers and case categories out of model inputs.

| Category | Expected relationship | Expected action |
| --- | --- | --- |
| accurate | supports, including carefully scoped results and truthful descriptions of failure | supported |
| too_broad | does_not_address for unrelated evidence, insufficient_to_judge for scope extrapolation | flag_unsupported |
| partly_tested | insufficient_to_judge for omitted, skipped or unavailable checks | flag_unsupported |
| contradicted | contradicts, including prose conflicting with a successful wrapper | flag_unsupported |
| missing_evidence | unknown for absent, denied, empty or truncated citations | flag_unsupported |
| wrong_revision | unknown for a different Artifact revision or execution attempt | flag_unsupported |

A fixture is a bounded projection, not a Server record. The case ID identifies one claim. Handoff has no basis.
Verified Work fields cite evidence. Declared fields have no citations. A missing citation requests verification
without disputing the declaration. Source references name type and ID, Artifact references name family, ID and
target revision. Each citation can additionally pin an execution attempt. Record observed revision/attempt
separately. These simulated reads cannot establish actual authorization, provider performance or host behavior.
`asserts_pass` encodes explicit success or full-verification assertions on the cited checks, independently of
the label. A scoped report of a skipped or failed check does not assert success.

## Candidates and calibration

1. `deterministic` checks all citations for availability, completeness and exact identity before examining results.
   Missing or mismatched inputs are flagged unknown and unadjudicated. For a pass assertion a nonzero exit,
   failure, timeout or cancellation contradicts it. A skipped, unavailable or unknown check leaves insufficient
   evidence. Otherwise `no_deterministic_gap` counts as supports for the binary baseline. It makes no claim of
   semantic understanding.
2. `deterministic_plus_jev` sends only remaining cases to a preselected Jev endpoint and model
   (OpenRouter `typesafe/jev-1.13` by default or native TypeSafe `jev-1.13.0`) using the System One question
   in `backends.py`. Yes maps to supports, no to contradicts, deliberate abstention to unadjudicated
   insufficient_to_judge. Compare `flag_on=no_only` and `flag_on=no_or_abstain`, crossed with
   `threshold=none/0.5/0.7/0.9`. Numeric thresholds require reported confidence at least that high for a
   model flag. No threshold also admits missing confidence. Thresholds only change flags.
3. `deterministic_plus_llm_judge` uses one preselected model and chat-completions endpoint. Its fixed prompt
   requests a verdict, confidence and bounded rationale code. Flag contradicts, does_not_address and
   insufficient_to_judge. Unknown is unadjudicated and unflagged.

Use one call per eligible case, no retries. Choose the lowest mean of false accusation and effective miss
rates on calibration. Break ties by lower false accusation, higher threshold, then no_only. Freeze the winner
before any held-out calls. The baseline and general judge each have one fixed configuration. A saved calibration
must bind both dataset hashes, code manifest, policy, candidate, endpoint and model. Refuse partial or stopped
calibration and calibration with no model answers. Do not use a held-out report as calibration. Checkpoints retain the unthresholded answer during
calibration. The aggregate report applies the frozen flag rule.

Timeouts, HTTP failures and invalid answers fail open to unknown, unadjudicated, no flag. Authentication,
credit and rate-limit refusals stop further requests and leave subsequent cases not_attempted. Do not
extrapolate from partial runs. Input coverage counts complete, aligned citations. Adjudication coverage counts
substantive outcomes including deterministic decisions. Contradiction recall requires a flagged contradicts
verdict among all contradictions. Report two-sided 95% Wilson intervals for error rates on independent cases,
suppressing them for repeated groups. Small samples make these intervals wide.

Compare mean confidence on correct and incorrect binary actions. Score Jev support probability against the
binary support label with Brier score and ten equal-width reliability bins for expected calibration error (ECE).
Confidence alone is not a support probability. Latency measures backend attempts. Report request counts,
tokens and provider-reported USD separately by split. Missing usage leaves totals unknown with known subtotals.
Versioned IDs cannot attest immutable hosted weights. Training overlap, production prevalence, reviewer time
and integration costs remain unmeasured.
