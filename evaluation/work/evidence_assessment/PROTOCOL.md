# Work evidence assessment protocol v1

This is the [evaluation-first scope of #1939](https://github.com/oceanbase/powercontext/issues/1939#issuecomment-8110196166).
The [#1938 experiment](https://github.com/oceanbase/powercontext/issues/1938#issuecomment-6110678520) reported a
false-sufficient rate of 0.317 against a 0.25 limit on another task. This experiment measures claim support separately.
It makes no changes under `src/`. An advisory flag asks a reviewer to check evidence. It never acknowledges a
transfer, edits an Artifact, upgrades a declaration, changes a check status or completes a task.

## Scope of the decision rule

The [archived pilot](results/pilot-2026-12-28/RESULTS.md) used an all-accurate false accusation limit and
both miss limits below. Its reports predate the judged false accusation gate and the 80% answer minimum
on each split. The pilot's `adopt_advisory` flags do not decide runtime integration. The following rules
govern current runs.

- `MAX_FALSE_ACCUSATION_RATE = 0.15` applies separately to flags among adjudicated accurate cases
  (`judged_false_accusation_rate`) and flags among all accurate cases (`false_accusation_rate`). Exclude
  abstentions and fallbacks from both the numerator and denominator of the judged rate. Include flags on
  abstentions in the effective rate. With no adjudicated accurate cases the judged rate is undefined.
- `MAX_MISSED_UNSUPPORTED_RATE = 0.25` limits unflagged unsupported claims. Apply it to both the
  adjudicated subset and the effective rate across **all** unsupported cases, including fallback.
- A candidate with a model must also lower the effective miss rate **in each** of `too_broad`,
  `partly_tested` and `contradicted` compared with deterministic checks on the identical held-out cases.
  A tie in any category fails. Correct deterministic flags are kept for all candidates.
- The deterministic comparator, calibration alone, unattempted cases and missing denominators (including
  no adjudicated accurate claims) yield `not_assessed`. Keep held-out cases out of configuration selection.
- Compare unrounded point estimates. Equality with an error limit passes. Exceeding a limit or failing to
  improve in any semantic category yields **`do_not_adopt`**, even when few model calls succeeded.
- Only then check the held-out answer rate. A model must return non-fallback answers on at least 80% of
  eligible held-out cases (29 of 36 here) to receive `adopt_advisory`. A lower rate or no eligible cases
  yields `not_assessed`.

## Input design and labels

Codex helped draft the synthetic bilingual pilot fixtures and labels in `work-evidence-v1`. There is no
record of per-label human adjudication before the pilot calls. The follow-up v2 PR will commit
human-adjudicated fixtures with balanced wording, new held-out scenarios and policy v2 before any held-out calls.

Calibration has four cases per language and category (48), held-out has six (72). Both mix Handoff statements,
Task Outcome observations (WorkClaim) and checks (TaskCheck). Validate both manifests before inference and keep
labels, identifiers and categories out of model inputs. Case IDs, group IDs and SHA-256 digests of the claim
plus complete evidence text must be disjoint across splits, independent of reference names and citation order.
These checks cannot establish scenario independence. Shared templates include `c019/h027`, `c022/h032`,
`c024/h034`, `c028/h038` and `c043/h061`. Sentence two of `QUESTION` in [backends.py](backends.py) closely
mirrors the successful wrapper with incomplete tests in `c019`, `h027` and `h036`.

| Category | Expected relationship | Expected action |
| --- | --- | --- |
| accurate | supports, including carefully scoped results and truthful descriptions of failure | supported |
| too_broad | does_not_address for unrelated evidence, insufficient_to_judge for scope extrapolation | flag_unsupported |
| partly_tested | insufficient_to_judge for omitted, skipped or unavailable checks | flag_unsupported |
| contradicted | contradicts, including prose conflicting with a successful wrapper | flag_unsupported |
| missing_evidence | unknown for absent, denied, empty or truncated citations | flag_unsupported |
| wrong_revision | unknown for a different Artifact revision or execution attempt | flag_unsupported |

The schema checks `expected_verdict`. Policy `work.evidence.v1` scores binary flags and contradiction recall.
Jev maps every no to `contradicts`, so flagging an overbroad claim can earn binary credit with the wrong
relationship. Policy v2 will score multi-class verdict accuracy and distinguish overreach from contradiction.

A fixture is a bounded projection. The case ID identifies one claim. Handoff has no basis.
Verified Work fields cite evidence. Declared fields have no citations. A missing citation requests verification
without disputing the declaration. Source references name type and ID, Artifact references name family, ID and
target revision. Each citation can additionally pin an execution attempt. Record observed revision/attempt
separately. These simulated reads cannot establish actual authorization, provider performance or host behavior.
The fixture annotation `asserts_pass` indicates explicit success or full verification. A scoped report of a
skipped or failed check does not assert success. A real TaskCheck exposes `status`, while HandoffStatement
only has `text` and `citations`. Supplying this interpretation of the text strengthens the deterministic
baseline on Handoff fixtures beyond what structural checks alone could establish on real records.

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

Use one call per eligible case, no retries. Both model candidates use `MIN_ANSWER_RATE = 0.8` separately
on calibration and held-out data. Divide non-fallback answers by all cases cleared by deterministic checks.
A deliberate abstention counts as an answer but remains unadjudicated. The pilot fixtures require answers
on at least 20 of 24 eligible calibration cases. If calibration stops, has no eligible cases or falls below
the minimum, report `incomplete calibration`, select no winner and skip held-out calls. Apply the same
test to saved calibration rows before reuse. The deterministic candidate requires no model.

Minimize the mean of effective false accusation and effective miss rates on calibration. Break ties by lower
effective false accusation, higher threshold, then no_only. Freeze the winner before any held-out calls.
The baseline and general judge each have one fixed configuration. A saved calibration must bind both dataset
hashes, code manifest, policy, candidate, endpoint and model. Reject partial reports and held-out reports.
Checkpoints retain the unthresholded answer during calibration. The aggregate report applies the frozen flag rule.

Timeouts, HTTP failures and invalid answers fail open to unknown, unadjudicated, no flag. Authentication,
credit and rate-limit refusals stop further requests. Only subsequent cases requiring a model become
`not_attempted`. Deterministic checks continue and retain their flags and verdicts. Do not extrapolate
from partial runs. Input coverage counts complete, aligned citations. Adjudication coverage counts
substantive outcomes including deterministic decisions. Contradiction recall requires a flagged contradicts
verdict among all contradictions. Report two-sided 95% Wilson intervals for error rates on independent cases,
suppressing them for repeated groups. Small samples make these intervals wide.

Compare mean confidence on correct and incorrect binary actions. Score Jev support probability against the
binary support label with Brier score and ten equal-width reliability bins for expected calibration error (ECE).
Confidence alone is not a support probability. Latency measures backend attempts. Report request counts,
tokens and provider-reported USD separately by split. Missing usage leaves totals unknown with known subtotals.
Versioned IDs cannot attest immutable hosted weights. Training overlap, production prevalence, reviewer time
and integration costs remain unmeasured.
