# Which issue or RFC does this PR close?

Related to [oceanbase/powercontext#2074](https://github.com/oceanbase/powercontext/issues/2074).

The frozen decision is **`insufficient_evidence`**. Bounded admission improves input coverage, but the measured
candidate fails generation-quality gates and critical evidence remains unresolved. This delivery does not claim
that all issue acceptance gates passed. Maintainers decide whether the qualified findings are sufficient to close it.

# Rationale for this change

Reducing the number of Sources cannot admit an extraction input when a single Source projection exceeds the budget.
This evaluation compares complete projection, current window reduction, and bounded fragments after capturing,
persisting, reopening, and re-reading real Sources and constructing `AtomicMemoryExtractionInput`.
Live execution uses the actual `AtomicMemoryGenerationPipeline`. All arms share frozen generation instructions,
output schema, model settings, and per-input budgets; input admission and generated quality are scored separately.

# What changes are included in this PR?

- A versioned `evaluation/memory/evidence_admission/` CLI, synthetic fixtures and manifests, deterministic preparation
  and replay, evaluation-only admission arms, scoring, opt-in live execution, and privacy-safe reporting.
- Coverage for single- and multi-Source overflow, mixed and oversized fields, positional facts, exact literals,
  CJK/UTF-8 boundaries, impossible completeness, replay, faults, cancellation, and Scope isolation. Structured tiering
  is not applicable because the Content adapter provides no trustworthy structural ownership tiers.
- Immutable Source/materialization/range support and separate states for completed, bounded, unavailable, and
  cancelled work. Capture ownership and size admission remain separate evaluations and decisions.
- Crash-safe v19/v20 scoring continuation: returned responses and usage are recorded as `scoring_pending` before
  scoring. Resume scores the saved response without resending or double charging. A required response missing a score
  is a `scoring_incomplete` blocker and cannot yield `no_production_change`.
- Durable JSON publication uses a unique temporary file in the destination directory. Interrupted writes cannot
  block later scoring recovery through a stale `state.json.tmp`. File and directory fsync are retained; immutable
  audit records use atomic no-overwrite publication, including concurrent writers. Temporary files are never
  promoted to authoritative state, and normal cleanup removes only the current writer's own temporary file.
- Versioned persisted-material replay identity excludes only the envelope's server-owned `saved_at`, preserving
  detection of Source value, metadata and nested business-timestamp changes. Old preparation identities are not migrated.
- Bound review import reads `.parsed.json` for schema-valid Pipeline rejections and `.output.json` for returned
  outputs. Call, input, request, response and original review bindings are checked; rejected attempts remain rejected
  and contribute no delivered facts or qualified literals. Reviews are append-only derivatives.
- Parsed-output identities are persisted before Pipeline validation and verified during v19/v20 recovery, including
  the completed-score-before-cursor-advance state. Missing bindings or changed evidence invalidate the cached score
  and stop without resending or double charging. Report generation revalidates review context and recomputes derivative
  scores instead of trusting the saved score cache.
- Formal retention, paired improvements and decisions use deterministic exact-ground-truth scores or bound human
  reviews. Assistant-only semantic reviews remain separately visible as `assistant_diagnostic_score` and cannot clear
  unresolved formal semantics. Reports retain `qualifying_human_review_missing` until qualifying human evidence exists.
  Human reviews append to `<call_id>.human.json` without replacing assistant or original audit records; existing human
  reviews in the legacy path remain supported, and competing human derivatives are rejected.
  Appending a human review also preserves assistant diagnostics cached in legacy state records, after recomputing
  them against the bound original receipt. A changed cache is rejected rather than hidden by the human review.
  Import performs the same check before publishing a derivative, so a rejected cache creates no human-review file.
- Missing qualifying review blocks both final decisions, including legacy Pipeline-rejected records without
  `score_required`. Row and paired semantic-resolution fields retain that uncertainty instead of interpreting
  an absent formal score as zero unresolved candidates.
- Current v18-v20 scoring explicitly selects `literal-variants-v2`: the command, configuration path, job and limit
  in `validation-literal-offset` are independent atoms, equivalent to `exact-literals`. Preparation identities and
  review contexts bind the revised definition. Historical v9/v10 defaults, archive scores and frozen contracts remain
  unchanged; old preparations and reviews require their matching historical environment, not silent migration.
- The UDS startup-status test isolates standard logging configuration without patching a removed CLI import alias.
  Both startup-success and startup-failure exit-code/socket-cleanup assertions remain intact.
- v12/v13 Git-freeze regressions use a dedicated temporary repository rather than assuming the delivery checkout
  is committed. Real HEAD-blob checks still accept identical bytes and reject modified, staged-only and untracked
  bytes; the production freeze guard is unchanged. Mock transports retain no-send assertions and valid handler types.
- Zero-fact negative controls require empty candidate lists. Nonempty outputs are quality failures even when a bound
  review marks them supported with no entailed atoms; report rows expose `negative_control_nonempty_output`.
- Review import receipts distinguish the imported review's `unresolved` count from `formal_unresolved` and
  `formal_human_review_required`, and identify `reviewer_kind`/`score_kind`. A zero diagnostic count is not formal approval.
- Current-runtime regressions alongside explicit historical instruction/schema fixtures. Historical responses,
  scores, thresholds, and unavailable usage are not rewritten to satisfy the rebased runtime.
- Runtime sources included in the committed-freeze check, frozen JSON byte verification, optional evidence-reader
  handling, and numeric counter compatibility in evaluation tools.
- Code identity checks read committed blobs in a batch bound to one Git revision, while re-reading working-tree
  bytes and recomputing identity at manifest creation and before publication. No identity-result cache is used.
  HEAD changes during a check stop publication. Regression coverage includes same-size edits with restored timestamps,
  file-set changes, linked worktrees, incomplete Git responses and source edits during real SQLite preparation.
- Generated reports and historical run records distributed as a separate checksummed archive. Historical helpers
  require its extracted `results` directory through `POWERCONTEXT_EVIDENCE_ADMISSION_RESULTS`.
  Documentation links point to the archive instructions and retain each member path without restoring result files.
- Run-specific human sample declarations and v6 assistant atom reviews are externalized into a separate,
  byte-preserving review supplement. Its published download, checksum and member hashes are documented in
  [Historical review receipts](HISTORICAL_REVIEWS.md). The original result archive and checksum are unchanged.
  Review readers use `POWERCONTEXT_EVIDENCE_ADMISSION_REVIEWS`, verify receipt bytes before parsing and retain
  original manifest/result/queue/state bindings. Default synthetic tests and protocol loading need no supplement.
  Current v6/v7 dependency identities declare expected receipt hashes without impersonating historical execution
  identities or claiming verification before replay. Explicit custom declarations require a checksum in the CLI.
- A documented pre-execution cost calculation for generic `run-live`/`run-smoke`. These commands enforce a request
  count, not a currency limit; the historical v20 budget ledger is a separate execution path.

# Evidence and review entry points

Download [powercontext-2074-evidence-8bf9c58d.tar.gz](https://github.com/user-attachments/files/34846203/powercontext-2074-evidence-8bf9c58d.tar.gz).

- SHA-256: `ff529bf0875c2441835bc5f35af3fe60df0c62c8722370f410aec73e499c0d65`
- Results packaging snapshot: `8bf9c58d428995c97858b6764d4563c3cfe9ea44`
- Final live continuation execution revision: `1515a0d11cc2040d0beb341f6626a33c09cce73b`

The packaging snapshot is not the execution revision; per-run revisions and hashes remain inside the archive.
Verify its SHA-256, unpack it, and set `POWERCONTEXT_EVIDENCE_ADMISSION_RESULTS` to the absolute extracted `results`
directory. [Archive instructions](RESULTS_ARTIFACT.md) include verification and setup commands.

| Path inside the extracted archive | Evidence |
| --- | --- |
| `results/v20-live/` | Frozen configuration, results, diagnostics, recorded replay, validation, and artifact hashes |
| `results/v20-human-sample/` | Declared sample coverage, partial judgments, byte checks, and context binding |
| `results/acceptance-closeout-20261107/validation.json` | Historical engineering validation, including failed and interrupted attempts |
| `results/acceptance-closeout-20261107/final-hooks.json` | Historical per-hook results |
| `results/acceptance-closeout-20261107/artifact-index.json` | Closeout file hashes |
| `results/acceptance-closeout-20261107/COMPLETE.json` | Completion marker; the recorded closeout status is `closed_with_failures` |

These are archive members, not in-repository file links. The committed [human-review explanation](HUMAN_REVIEW.zh.md),
[acceptance mapping](ACCEPTANCE_CLOSEOUT.zh.md), and [review confirmation](REVIEW_CONFIRMATION.zh.md) remain available.
The archive contains public sanitized evidence, not raw private Source text, rendered prompts, private response bodies,
credentials, or sensitive paths. Complete response replay additionally requires the original private audit material.

# Historical code availability

The rebuilt delivery branch `Lkx-JY/powercontext: evaluation/2074-bounded-evidence-admission` does not retain the original
execution revision in its ancestry. The current PR implementation and the historical execution code have distinct identities.

The original history is published separately as `Lkx-JY/powercontext: evaluation/2074-bounded-evidence-admission-37commits`:

- [Fixed archive tip](https://github.com/Lkx-JY/powercontext/tree/3cc97c26e6cc6a6d99c678bc4da10b54755a9960):
  `3cc97c26e6cc6a6d99c678bc4da10b54755a9960`.
- [Final execution revision](https://github.com/Lkx-JY/powercontext/tree/1515a0d11cc2040d0beb341f6626a33c09cce73b):
  `1515a0d11cc2040d0beb341f6626a33c09cce73b`, contained in the archive history.

The remote archive SHA and a fetch of the execution revision into a fresh repository were verified on November 16, 2026.
[Historical code and reproduction](HISTORY_REPRODUCTION.md) gives exact recovery commands. Publishing code does not
recover missing private response bodies; the result archive and original private audit inputs remain separate requirements.

# Recorded result and limitations

The formal comparison has 972 rows: 36 cases × 3 arms × 3 budgets × 3 repetitions. Historical generation requested
`deepseek-v4-flash` with thinking disabled, temperature zero, a 2,048-token output limit, and no retries.
Input budgets are 2,048/4,096/8,192 estimated tokens, not provider-billed token caps. The candidate can use up to
16 requests per sample and an estimated-input multiplier of eight; equal per-input budgets do not mean equal cost.

| Arm | Attempted requests | Valid Pipeline outputs | Known output failures | Historically unavailable |
| --- | ---: | ---: | ---: | ---: |
| `complete-projection-v1` | 42 | 41 | 0 | 1 |
| `window-reduction-v1` | 102 | 102 | 0 | 0 |
| `bounded-fragments-v3` | 327 | 148 | 178 | 1 |
| Total | 471 | 291 | 178 | 2 |

All planned requests were attempted. The candidate's historical input coverage is 495/495 parent facts and 531/531
atomic facts in eligible measured rows. These counts include budgets and repetitions and are not generation scores:

- 177 candidate outputs cite evidence IDs absent from their requests and are rejected by the Pipeline.
- One candidate output reaches the common output limit without valid structured output.
- Six accepted Unicode outputs each preserve only 1/3 required byte literals.
- 533 candidate judgments remain semantically unresolved: 226 in accepted outputs and 307 in rejected outputs.

All 469 available historical responses replayed identically; two historical response/usage records remain unavailable.
The user reported 46 sampled outputs across 11 scenarios: 29 are uniquely located, and 17 still need an arm or request
index. Two false-attribution and 13 non-atomic judgments are bound partial judgments, not completed semantic reviews.
They do not clear the original unresolved counts. No independent second reviewer is claimed.

The historical cumulative known-cost upper bound is CNY 3.521362, with CNY 4.227072 reserved for unknown usage:
CNY 7.748434 against the authorized cumulative CNY 20 cap. These are bounds/reservations, not an account invoice
or authorization for new calls. The generic live CLI does not inherit that ledger or money cap.

The candidate fails the production follow-up gates. Missing response/usage evidence and unresolved critical semantics
also block a decisive `no_production_change` outcome under the frozen rules. The findings do not establish that every
bounded strategy lacks value. They are limited to synthetic workloads, the recorded provider configuration, and the
execution revisions; a model alias is not a fixed physical snapshot. No new comparison under the rebased schema,
remote-backend acceptance, host qualification, or provider cancellation/refund guarantee is claimed.

The public archive has not been rescored with the current formal-review and zero-fact negative-control fixes.
Read-only inspection found assistant-diagnostic score receipts in the v18/v19/v20 reports; all three already record
`insufficient_evidence`. Corrected historical formal metrics and complete semantic review are not established.
The original private session audit material is unavailable in the current checkout and absent from the public archive.
Local mock-provider regressions validate the implementation and cannot substitute for historical rescoring.
If the original audit material becomes available, compatible identity-checked offline reanalysis must publish separate
derived reports with code/execution identities and preserve the original archive bytes and checksum; no new model call
is needed to rescore an existing response, and no replacement call recovers a missing historical response.

# Are there any user-facing changes?

This PR adds evaluation commands and documentation. Production source and Gateway behavior are unchanged relative
to the integrated upstream base `389c44088be086231e92f73f0b2ed5068101be0a`.
The refusal-coverage change is excluded from the evaluation diff and retained in Git history for a separate follow-up; this PR
does not claim to fix that upstream gap. No new production admission policy, feature flag, migration, or API is added.

# How was this change tested?

Final local integration verification on 2026-12-11 used an isolated, uncommitted merge of base
`a0c7af475e6b20038367981d2ea502922cf86279`, the local corrections and fetched upstream
`bfd1a029c07169b643634275fbcff417b913c6a0`. Python was 3.14.5 and uv was 0.11.14; this is not the
GitHub Actions Python 3.12 environment or a passing remote merge run.

- Complete `make evaluation-unit-test`: 1779 passed, 48 skipped and 2 deselected in 371.89 seconds;
  the root recovery/budget phase then passed 137 tests in 48.11 seconds. Historical-material/runtime skips
  remain explicit and do not establish historical replay; `not live` excludes the marked opt-in cases.
- Complete UDS file: 34 passed in 5.38 seconds on that upstream combination.
- Root and evaluation `uv lock --locked`, frozen migration comparison against the pinned upstream, frozen evaluation
  JSON-byte checks, evaluation Ruff lint/format and affected source/test type checks passed.
- Real local Source/SQLite/Pipeline with controlled responses verified diagnostic preservation, unchanged original
  state/audits, and rejection of changed legacy caches before human-review publication and during report generation.
- Native Git regression fixtures now isolate their committed baseline. An initial two-test failure on the uncommitted
  merge is retained in local logs; real HEAD-blob checks still reject modified, staged-only and untracked bytes.

The corrections are committed as `67f6e975b`; upstream `bfd1a029c` is integrated in merge commit `50f15bebe`.
The complete merge tree was verified identical to the isolated tree above (Git tree
`b2f9a4933453670e9f7892facc0e12824a7a1705`). Subsequent publication-status edits affect documentation only.
Current-PR CI and full root `make check`, `make test` and tox are not claimed. No real-provider request or historical
rescoring was performed. Local assistant code inspection is not maintainer approval or independent human semantic acceptance.

Earlier source-worktree checks, before this isolated integration, were:

- Before the legacy-diagnostic preservation fix, complete `make evaluation-unit-test`: 1,777 passed, 48 skipped
  and 2 deselected in 417.84 seconds, followed by
  137 passed in the root environment in 51.23 seconds. The 18 added regression instances are included in this target.
  Historical-material/runtime skips remain; they do not establish historical replay. Deselections use `not live`.
- Before the import-publication guard, focused v9/v10 scoring and v18-v20 comparison/continuation:
  233 passed in 150.76 seconds. Regressions cover accepted/rejected caches, v18-v20 report exports, unchanged original
  state/audits, diagnostic visibility after human review, and rejection of a changed cached diagnostic.
- Entire UDS test file on the PR runtime: 34 passed in 3.84 seconds. Against a separately extracted local upstream
  snapshot `9910f6485335bb902001f5885a732d627ecf9e3f`, the original two startup tests reproduced the removed-attribute
  failure; the revised tests passed both cases in 4.05 seconds. This is a focused runtime check, not a full merge run.
- Default v9/v10 atom definitions matched the pre-change implementation for all 36 cases. Revised literal scoring
  used real Source/SQLite preparation: split output retained four atoms and literals; the compound remained unresolved.
- Evaluation Ruff lint/format, affected evaluation/source-test type checks, UDS test type checks, frozen JSON-byte
  validation and `git diff --check` passed. No frozen JSON or production source files changed.

No real-provider requests, historical rescoring, commits, pushes or new remote CI runs were performed for these
corrections. Full root `make check`, `make test`, tox and current-master merged-result CI are not claimed here.

The local Python 3.11.15 identity-check validation is committed on this branch at `6ff9a181c` (on top of
`2401e61c0`), which integrates upstream `389c44088`. On the committed tree, the complete `make evaluation-unit-test`
passed: 1,759 passed, 48 skipped and 2 deselected in the evaluation environment (pytest-reported 504.43 seconds),
followed by 137 passed in the root environment (48.31 seconds). An earlier run used an external, local-only profiler
and a separate bytecode cache; its 268 identity checks took 22.26 seconds, including 1,066 Git calls across normal
and fault-injection cases (438.08 + 51.15 seconds; 498.53 seconds wall time including the mirror sync).
The 48 skips retain historical archive/runtime conditions and the LongMemEval prerequisite condition; they are
not completed historical replay. The 2 deselections are the `not live` marker filter.

Twenty-one added identity regressions passed in that target. Without the profiler, the complete evidence-admission
directory passed 751 tests with 47 historical skips in 406.82 seconds. The focused citation, cancellation,
live-evaluation and CLI group passed 90 tests in 164.83 seconds. A separate clean 664-file snapshot compared the
legacy and batch implementations on identical bytes: all identity fields matched for clean, runtime-edit, unrelated-edit,
untracked-source and evaluation-edit states. Three clean checks took 1.25-1.27 seconds each with the legacy
implementation and 0.092-0.100 seconds each with batching, reducing Git subprocesses from 665 to 4 per check.
The verification tests build one committed preparation baseline per module and copy it into a per-test directory
instead of re-running preparation for every test. The four combined-gate tests dropped from 46.70 to 14.02 seconds
(one 10.86-second module setup instead of four 10.63-11.02-second setups) with unchanged assertions, and the tests
only read their copies. On the committed tree `frozen_committed` is `True` for all three datasets, so the
committed-identity branch is exercised rather than the dirty-worktree branch.

These are local measurements for the identity and fixture optimizations carried by `a0c7af475`, not a controlled
comparison of entire CI runs. They do not validate subsequent scoring corrections or a newer master merge.

Earlier local validation used upstream `89d17a046a0a9c3ff113874b46131aee78425c34` and the receipt externalization.
The contributor reports `make test`, `make check`, and the complete `make evaluation-unit-test` passing after
integration and the UDS test isolation fix. These are local validation results; no passing remote CI result for the
updated PR head is claimed.

- The fixed-base schema-history check passed against that exact upstream revision; schema release/draft tests passed 38 cases.
- The final affected offline suite passed 297 tests across external receipts, synthetic scoring, v6-v8, the versioned CLI,
  inherited v10 scoring, v18 review/negative-control gates, durable writes and v19/v20 continuation.
- The versioned CLI suite also passed 31 tests independently. Its real subprocess completed in 2.17 seconds standalone
  and 1.98 seconds in the final combined suite, retaining the original 30-second timeout. The reviewer's timeout
  was not reproduced; no timeout increase or universal slow-environment resolution is claimed.
- Actual preserved receipts were loaded through the external readers: the declaration retains 46 sample selectors and
  15 partial annotations; the assistant receipt retains 29 entries. This is receipt/schema verification, not private
  session replay or historical semantic rescoring. The original result archive checksum was also reverified unchanged.
- Evaluator Ruff lint/format, evaluator source types, frozen-contract bytes and whitespace checks passed.
- The UDS startup-status test isolates Server logging configuration so it cannot suppress diagnostics in later tests.
  A UDS-then-LangChain privacy sequence reproduced the missing-log failure before the fix. Both startup outcomes
  followed by all 53 assistant-credential cases passed afterward (55 tests).
- The combined UDS, complete prompt-privacy, and LangChain suite passed 655 tests with one module skipped because
  optional `langfuse` was unavailable, plus 66 existing LangGraph deprecation warnings. The changed test passed
  Ruff lint/format and type checks.
- `make docs-test` passed on normal retry and all six blog tests passed. The first build stopped at a Next.js
  security-upgrade reminder before generating documentation redirects; the retry completed static-export validation.
  The dependency security reminder remains unresolved; no dependency version or security check was changed.

```bash
uv run --locked python scripts/schema_release.py check \
  --base-ref 89d17a046a0a9c3ff113874b46131aee78425c34
uv run --locked pytest tests/test_schema_release.py tests/test_schema_draft.py -q

uv run --project evaluation --locked pytest -c evaluation/pyproject.toml \
  evaluation/memory/evidence_admission/tests/test_{manifests,historical_review_receipts,sample_review,versioned_cli,v10_scoring,v18_comparison,v18_state_writes,v19_continuation,v20_continuation}.py \
  evaluation/memory/evidence_admission/tests/test_v{6,7,8}*.py -m "not live" -q
```

The tests use local Source/SQLite/Pipeline behavior with controlled provider responses. No new model request or
spending was incurred. Historical response bodies and unresolved semantic judgements remain unavailable/unresolved;
these checks do not establish new real-provider acceptance or corrected historical metrics.

The earlier contributor-reported full evaluation-target baseline included the root-environment recovery/budget
group without supplied counts or logs; it is separate from the measured identity-check validation above.
Frozen protocol bytes, historical reports, and decision thresholds remain unchanged.
The [receipt supplement](https://github.com/user-attachments/files/35418256/powercontext-2074-review-receipts-0c467f5b.tar.gz)
is published. A downloaded copy matches the original archive byte for byte, and both receipt checksums were verified.
The [supplement instructions](HISTORICAL_REVIEWS.md) retain the source revision, archive hash and member hashes;
original result archives and historical execution identities remain unchanged.

Historical result helpers use `POWERCONTEXT_EVIDENCE_ADMISSION_RESULTS`; run-specific review receipts use the separate
`POWERCONTEXT_EVIDENCE_ADMISSION_REVIEWS` root. Default synthetic tests need neither archive, credentials nor network.
Live execution, cost calculation, cancellation and reports are documented in [the runbook](LIVE_RUNBOOK.md) and
[Chinese instructions](LIVE_RUNBOOK.zh.md). After publication, verify the actual workflow merge/base and full CI;
local fixed-base validation does not update an old GitHub Actions event's `SCHEMA_BASE`.

# AI usage statement

OpenAI Codex assisted with implementation, testing, analysis, and documentation. The requesting user supplied the
human inspection feedback and explicit partial judgments. Unreviewed candidates were not signed off, and unresolved
semantics, unavailable responses, skipped tests, and validation boundaries remain explicit.
