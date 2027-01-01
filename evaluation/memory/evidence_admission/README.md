# Source evidence admission evaluation

This suite measures whether oversized or mixed persisted Source evidence needs bounded admission before Atomic Memory
extraction. It creates real, disposable SQLite Scopes and Sources, closes and reopens the database, invokes
`project_atomic_memory_evidence()`, and constructs the production `AtomicMemoryExtractionInput` shape.
It never publishes Atomic Memory, runs reconciliation, changes a production registry, or advances a production cursor.

[中文说明](README.zh.md) · [Experiment protocol](PROTOCOL.md) · [External result archive](RESULTS_ARTIFACT.md)

Generated reports, run records, and historical result bundles are distributed through the separately checksummed
archive documented above. Set `POWERCONTEXT_EVIDENCE_ADMISSION_RESULTS` to its extracted `results` directory only when
running historical replay commands; default tests remain offline and self-contained.

Run-specific human sample declarations and v6 assistant atom reviews use a separate
[historical review supplement](HISTORICAL_REVIEWS.md). Set `POWERCONTEXT_EVIDENCE_ADMISSION_REVIEWS` to its extracted
`historical-reviews/v1` directory when those readers need it. Receipts are verified against pinned byte checksums;
ordinary protocol loading and synthetic scoring tests need no supplement. The
[published supplement](https://github.com/user-attachments/files/35418256/powercontext-2074-review-receipts-0c467f5b.tar.gz)
has SHA-256 `6237f127b295f506ee8e7bc06e0f165ac71db38874428c7c7f047e50d4af7cee`.
The downloaded archive and both original receipt checksums were verified. It preserves original evidence without
rescoring the archived results; verification and extraction instructions are in the supplement documentation above.

Byte-pinned fixtures, manifests and protocol JSON use canonical LF checkouts even with `core.autocrlf=true`.
The historical v14 contract retains its exact committed bytes through its separate `-text` attribute.
Runtime/evaluator Python files, evaluator tests, versioned protocol documents, related Ruff configuration and the
root/evaluation `pyproject.toml` and `uv.lock` files also use LF because code freezing compares their raw bytes
against committed Git blobs. These checkout rules do not change frozen hashes or normalize bytes during verification.
They apply to subsequent checkouts; preserve local edits before recreating an already CRLF-converted checkout.
Both `core.autocrlf=true` and `false` are covered through suite loading, code identity and v18 freezing in a temporary
Git repository. This validates Git checkout handling on the test host, without establishing native Windows execution.

The v6 audit counts unfinished started attempts as unknown usage. Known input/output token subtotals remain
available, but v9 preflight exposes `input_tokens_total` and `output_tokens_total` only when every started attempt
has a terminal record with known usage. An interrupted attempt also prevents a complete-response-capture claim;
no missing usage is counted as zero and the audit does not resend requests.

After v18 `prepare`, export its offline summary without preflight, provider credentials or live initialization:

```bash
uv run --project evaluation python -m powercontext_eval_evidence_admission.v18 offline-report \
  --session /tmp/evidence-admission-v18-session --output /tmp/evidence-admission-v18-offline.json
```

The command validates the preparation identity and reports preparation reliability, including failed reliability
checks. It does not read or modify live state or lift live/report gates. Live execution still requires the
committed freeze, reliability checks, preflight and bound initialized state. A changed preparation identity must
be prepared again; archived runs require their matching historical code. Offline summaries alone retain
`insufficient_evidence` and do not establish generation quality.

Code identity is recomputed when a run manifest is created and before its results are published. Each check reads
committed files in a batch from one pinned Git revision and re-reads the working-tree bytes. Identity results are
not cached. A HEAD mismatch between the beginning and end of a check, or an identity change during execution,
stops publication; unrelated files outside the existing checked scope do not invalidate the identity.

The evaluation tests build one committed preparation baseline per module and copy it into a per-test directory, so
each test reads only its own copy. The committed-identity path is therefore exercised once per module instead of
once per test.

Current replay uses the versioned material identity `evidence-admission.persisted-source-material.v2`.
It validates the `powercontext-source-v1` persistence envelope, then hashes its JSON fields with only the top-level
server write time `saved_at` excluded. Nested timestamps, Source values, metadata, representation and identity fields
remain bound. New preparation identities name this protocol; existing preparation files are not upgraded in place.
Use the [matching historical checkout and environment](HISTORY_REPRODUCTION.md) for archived runs.

The v18 `review` command accepts both Pipeline-returned `.output.json` and schema-valid, Pipeline-rejected
`.parsed.json` from an already scored attempt. It checks the planned call, input, request, raw response, original
review receipt, context and candidate identities before writing an append-only derivative under `reviews/`.
Rejected attempts remain rejected: their semantic scores are diagnostic and never count as delivered facts or
qualified retained literals. Missing audit material and outputs requiring an unsupported historical schema are
rejected; review import never repairs them or sends a model request. The accepted-only sample appendix remains separate.

New attempts persist `parsed_output_hash` before Pipeline validation. v19/v20 scoring recovery verifies the original
call, request, raw response and parsed output, plus the accepted-output hash for returned attempts. Missing bindings
stop as `scoring_output_binding_unavailable`; recovery never derives a replacement binding from current file contents.
An already persisted score is also checked before advancing the cursor. Failed verification invalidates the cached
score, preserves usage accounting and stops without another provider request.

Private JSON writes use a unique temporary file in the destination directory, followed by file fsync, atomic
publication and directory fsync. State updates replace the destination; first-write audit records publish without
overwriting an existing record, including concurrent writes. Interrupted temporary files, including legacy
`state.json.tmp`, are ignored and left untouched. Recovery uses only committed state and bound audit files under the
session lock; it does not promote temporary contents, resend a pending-scoring request or charge it again.

The v18/v19/v20 command boundaries emit fixed error codes for invalid saved data, local configuration failures
and unexpected exceptions. Validation details, private values, filesystem paths and tracebacks are excluded from
these failure diagnostics. Failures exit with code 2; Ctrl-C retains the cancelled state output and exits with 130.
These error-code handlers do not change persisted scoring, billing or cursor state and do not resend requests.

In v19/v20, cancellation while rebuilding a pending score persists terminal `cancelled` state under the session
lock before propagating to the CLI. The captured response, audit files, request outcome, usage, charges and cursor
are preserved; an unfinished score remains pending. Running the cancelled session again cannot resume scoring or
send later requests. Abrupt process termination without handled cancellation can instead leave `scoring_pending`
for bound scoring recovery without resending the captured request. Neither case establishes completed evaluation,
and local cancellation does not prove that the provider stopped execution or billing.

If a process exits after saving `in_flight` but before appending the request record, v19/v20 status and exported
continuation balances retain one full-context reservation for that unrecorded request. Once the same call ID is
recorded, its known charge or unknown-usage reservation applies without another reservation for the pointer.
These balances use the same unknown-cost exposure as the main report. The reservation does not alter the known
charge subtotal or establish actual billing, and an in-flight session remains blocked from sending further requests.

Report generation reloads the bound review context and recomputes each imported review derivative's score. It rejects
changed evidence, review bindings and cached scores, including numeric type changes; it never silently repairs them.
Human reviews append to `reviews/<call_id>.human.json`; existing human reviews in `reviews/<call_id>.json` remain
readable. An assistant review in the legacy slot can be followed by a human review without replacing either file.
Only one human review is accepted per call; competing human derivatives are rejected rather than ranked by score.
The import receipt names `reviewer_kind` and `score_kind`. Its existing `unresolved` field describes only the imported
review; `formal_unresolved` and `formal_human_review_required` describe the effective formal score for that call.
`formal_unresolved: null` means no formal score is available. Neither a zero diagnostic count nor a resolved single-call
score establishes the final experiment decision; export the report to inspect all quality gates and blockers.

Formal fact/literal retention, paired improvements and decisions use deterministic exact-ground-truth scores or
bound human reviews. Assistant semantic judgements remain visible as `assistant_diagnostic_score` and cannot clear
unresolved formal semantics. When a human review is appended to a legacy assistant-score cache, the report verifies
and retains the cached diagnostic independently of the formal human score; it does not rewrite the original state
or audit records. Review import verifies that cache before publishing a derivative and rejects changed scores
without creating a human-review file; report generation rechecks it. Such rows retain
`qualifying_human_review_missing` and `insufficient_evidence` until
qualifying human review is available. Deterministic exact-ground-truth checks remain valid without human review.
Zero-fact negative controls require empty candidates even when a review marks a nonempty output as supported with
no entailed atoms. Reports mark these rows with `negative_control_nonempty_output` and count them as quality failures.
Multi-request fact coverage still aggregates across a sample. Export corrected reports to new paths and compare
their decisions and blockers separately; archived reports and original audit records remain unchanged.
Preparation/code identity checks remain enforced; historical sessions are not automatically upgraded.

Current v18/v19/v20 preparation and scoring use `literal-variants-v2`. Both `exact-literals` and
`validation-literal-offset` have four independent child atoms: command, configuration path, job and limit, each
bound to one literal and its actual UTF-8 source range. A compound sentence is not automatically an atomic fact;
unresolved candidates cannot pass the atomicity gate. Preparation identities name the scoring protocol, and review
contexts bind both the protocol and the exact ground-truth hash. Old preparations and review bindings are rejected,
not migrated. The default v9/v10 `v1` atom definitions and historical scores remain available through their original
entry points; reproduce archived execution with its matching checkout and lock files.

Missing qualifying review blocks both final decisions, including `no_production_change`, even for legacy
Pipeline-rejected records without `score_required`. Rows expose `formal_review_required_calls` and
`formal_semantics_resolved`; the latter means formal semantic assessment is resolved, not that the output is correct.
Paired comparisons cannot claim resolved semantics while either row still requires review.

Returned outputs and records containing `parsed_output_hash` require a formal score even when `score_required`
is absent or false. A missing score produces `scoring_incomplete` globally and per row, keeps `measurement_complete`
and `formal_semantics_resolved` false, and blocks both final decisions. The binding field establishes a scoring
requirement, not output validity; an empty field cannot exempt an unscored record. Transport or schema failures
without parsed output do not require a score solely because the request failed. Rejected outputs still deliver
no facts. Missing scores alone do not establish fact loss in accepted outputs, and report generation does not
repair missing scores or rewrite historical records.

The public archive is unchanged and has not been rescored with the formal-review, negative-control or literal-variant
ground-truth corrections. Its `validation-literal-offset` atomicity and child-retention metrics use the historical
one-atom definition and do not establish four independent facts. The historical `insufficient_evidence` decision
remains unchanged.
Read-only inspection found assistant-diagnostic score receipts in the v18/v19/v20 reports, all of which already
declare `insufficient_evidence`. This establishes neither corrected historical metrics nor full semantic review.
The original private session audit material is unavailable in this checkout and is not included in the public archive.
Current local mock-provider regressions verify the implementation, not historical or new real-provider outcomes.
If original audit material becomes available, a compatible, identity-checked offline reanalysis must publish separate
derived reports with their execution/code identities and preserve the archive bytes; it needs no new model calls.

[v20 results](V20_RESULTS.zh.md): all 351 remaining requests were attempted with responses and usage, with no new
unknown usage. The original 471-call plan has zero unrun calls; all 469 available responses replayed identically,
while two historical responses remain unavailable. Citation, structured-output and literal failures plus unresolved
semantics retain `insufficient_evidence`. See the [protocol](V20_PROTOCOL.zh.md) and external result archive.

[v19 continuation](V19_RESULTS.zh.md) preserves v18 generation and admission settings. It attempted 116 additional
calls: 98 Pipeline outputs, 17 citation rejections and one missing response/usage. There are 351 calls still unrun.
Two unknown-call reservations leave the original cumulative CNY 5 cap unable to fund another full-context reservation.
Original attempts and failures remain immutable; see the [protocol](V19_PROTOCOL.zh.md) and external result archive.

[v18 admission comparison](V18_PROTOCOL.zh.md) fixes native generation instructions and output schema across complete
projection, current window reduction and bounded fragments: 972 rows across three datasets, budgets and replays.
Budget rejection, failed generation and unresolved semantics remain distinct. Ordinary quality failures are measured
without retries; billing, cancellation, Scope and audit failures stop execution. Historical protocols are not pooled.
[Actual results](V18_RESULTS.zh.md): offline preparation and preflight completed; four live attempts yielded three
responses and one missing response/usage. Execution stopped with 467 calls unrun and `insufficient_evidence`.

The [v17 live diagnostic](V17_RESULTS.zh.md) executed two actual SDK/Pipeline requests after a committed freeze.
Exact literals pass 4/4; the first Unicode response retains 2/3 literals and omits required CRLF, so the two remaining
requests are unrun. The decision remains `insufficient_evidence`; this is a candidate-only diagnostic with assistant
review, not the formal all-arm comparison. See [the opt-in contract](V17_PROTOCOL.zh.md).

The [v16 protected-cell contract](V16_PROTOCOL.zh.md) changes only copy-cell selection while preserving the v15
instructions, output schema, source selection and budgets. Its Unicode minimum still needs three requests against
the unchanged one-request limit. The [v16 results](V16_RESULTS.zh.md) distinguish offline input coverage from this
failed readiness gate; the decision remains `insufficient_evidence`, with no new provider calls or production authorization.

The default experiment remains v1. [V2 protocol and paired comparison](V2_PROTOCOL.md) documents the explicitly selected
window-first candidate, additional stress dataset, shared feasibility reference, citation bundles and cumulative cost caps.
[V2 offline results](V2_RESULTS.zh.md) report all eight original combinations fixed, the exact v1 replay check, cost changes,
and the remaining variant failures. Input improvement does not establish generation quality or authorize production work.

[V3 protocol](V3_PROTOCOL.md) adds mechanical field-family allocation and exact-value representative scheduling.
Select `--experiment-version v3` with each of `synthetic-v1`, `validation-v2` and `validation-v3`; the default remains v1.
The original 28 cases produce 1260 five-arm samples; eight additional preimplementation stress cases add 360 samples.
Run `compare-preparation --run-dir PRIMARY --run-dir VALIDATION --run-dir ADDITIONAL --output-file COMPARISON.json`
to bind all three completed runs under the same code/freeze. Missing datasets, known losses or v1/v2 identity regressions
prevent an offline pass. The combined result still reports `insufficient_evidence`; the formal combined live gate has not passed.
See the [Chinese commands](README.zh.md) for a complete example and [V3 results](V3_RESULTS.zh.md) for retention, non-regression and costs. Exact duplicates are deferred, never granted support aliases.

## Install and validate

Run from the repository root:

```bash
uv sync --project evaluation --locked
uv run --project evaluation evidence-admission validate
uv run --project evaluation pytest evaluation/memory/evidence_admission/tests -m "not live" -q
uv run --project evaluation ruff check --no-fix evaluation/memory/evidence_admission
uv run --project evaluation ruff format --check evaluation/memory/evidence_admission
uv run --project evaluation ty check --project evaluation evaluation/memory/evidence_admission/src
```

The shared evaluation development environment includes the local `powercontext[builtin]` runtime needed for Source replay.
Installed wheels expose the optional `evidence-admission` dependency extra and bundle the frozen manifests and fixtures.
The root `make evaluation-unit-test` target also includes these tests. No default test requires credentials or an external service.
See [validation](VALIDATION.md) and [engineering readiness](ENGINEERING_READINESS.zh.md) for the four-version results,
the preserved historical byte contract, and the separate native-lineage API prerequisite.

## Model-free preparation

```bash
uv run --project evaluation evidence-admission prepare \
  --output-dir .artifacts/evidence-admission/preparation
uv run --project evaluation evidence-admission report \
  --run-dir .artifacts/evidence-admission/preparation
```

The frozen suite has 20 fixtures, three arms, three budgets (2,048, 4,096 and 8,192 estimated input tokens), and three
independent replays: 540 samples. Each replay captures the same logical Source twice to check idempotent identity, then
re-reads it after reopening the database. The three cancellation cases exercise real local task cancellation. The generation
cancellation case uses a controlled waiting generator through the real generation pipeline; it does not call a provider.

`complete-projection-v1` preserves complete evidence. `window-reduction-v1` uses the real Source window trigger and durable
reduction repository, with a private evaluation consumption position. `bounded-fragments-v1` selects UTF-8-safe, independently
identified fragments without reading fact labels. Complete inputs that already fit remain byte-for-byte unchanged.
The optional structured tier arm is not applicable: this suite's Content adapter supplies no trusted ownership tiers.

Output contains the frozen run manifest, per-sample preparation records, generation records, JSON and Markdown reports,
artifact hashes and a `COMPLETE.json` marker. Existing output directories are refused. Readers reject incomplete or modified
runs. The `report` command regenerates and verifies the aggregate from per-sample records under the matching code/configuration.
It prints the regenerated JSON without mutating the saved run.

The archived result at `results/synthetic-v1-preparation/` is model-free. Its manifest records exact code and dataset
hashes; the path is relative to the separately published result archive.
Provider-dependent unsupported-candidate and attribution metrics are null when unmeasured. Neither zero model requests nor
successful preparation establishes that a model will extract correct facts. An uncommitted freeze is disclosed and cannot
authorize a production follow-up.
The report separately summarizes exact-literal retention, generated required-fact recall, duplicate occupancy and reported
token usage. Null means unmeasured; token totals with incomplete usage do not establish total cost. The generation denominator
includes all required facts in scored samples, including omissions and intentionally impossible content.

## Combined live evaluation

[Live readiness results](LIVE_READY_RESULTS.zh.md) record the final offline replay, all-arm request plan and remaining prerequisites.

The [live contract](LIVE_PROTOCOL.md) and [Chinese runbook](LIVE_RUNBOOK.zh.md) document the frozen live-policy-v1 extension.
`plan-live` counts all five arms and separates the smoke request allowance. `run-smoke` uses an explicit narrower scope;
`compare-live` binds all three preparation runs, original live runs and audited derivatives under one provider/model/endpoint.
The gate checks actual supported output retention, exact literals, coverage, usage and audit identity. Input preparation alone
cannot satisfy it. Smoke and formal live commands retain the committed-freeze prerequisite; no command creates a commit.

## Opt-in live generation

Live runs require the fixture, policy and evaluator code freeze to be committed before inspecting model output. The command
refuses an uncommitted freeze. This check never creates a commit. Run from the source checkout so Git can verify the freeze.
All arms use the same instructions, settings, fixtures and budgets. Only explicitly selected private cases are sent externally.

```bash
export EVIDENCE_ADMISSION_API_KEY=YOUR_KEY
uv run --project evaluation evidence-admission run-live \
  --provider openai-compatible \
  --model MODEL_ID \
  --base-url https://PROVIDER_HOST/v1 \
  --token-env EVIDENCE_ADMISSION_API_KEY \
  --max-requests 1000 \
  --audit-dir /outside-the-repository/evidence-admission-private/run-a \
  --output-dir .artifacts/evidence-admission/live-a
```

`anthropic` is also supported; use its API root as the base URL. Endpoints must use HTTPS without embedded credentials,
queries or fragments. Credentials are read from the named environment variable, never from a manifest or a command argument.
SDK retries and HTTP redirects are disabled. The per-generation request cap is one; the manifest fixes a 60-second timeout,
2,048 output tokens, temperature zero and sequential execution. The explicit global request cap also bounds failed attempts.
The generic CLI has no currency limit. Before sending requests, calculate the full-context input/output and fee upper
bound using the [cost worksheet and formula](LIVE_RUNBOOK.md#calculate-the-maximum-amount), including smoke and all
formal commands. Estimator tokens are not billed-token caps; an unbounded billing component prevents a proven maximum
amount. The historical v20 money ledger and approval do not apply to generic commands. A capped, interrupted or failed
execution must not be treated as full coverage.
Every ordinary sample in every arm must finish generation or produce an expected control budget rejection. Accepted partial
windows still require completed generation. Control failures and unresolved control reviews cannot be hidden by candidate
coverage or by the mere presence of sample records.

Press Ctrl-C to cancel a run. Cancellation propagates through the provider adapter. No completed aggregate is published for
an interrupted run. Local cancellation cannot prove that a remote provider stopped billing or execution.

Raw model output is written only into the explicit private audit directory outside the repository. Aggregate files contain
hashes, ranges, labels and counts, never raw Source text, prompts, model output, credentials or physical Scope identifiers.
Unknown semantic paraphrases remain unresolved until audited; an LLM judge cannot clear a critical gate.

The private directory contains `run-manifest.json`, append-only `events.jsonl` and `STATE.json`. Every successful returned
response and its reported usage are flushed and fsynced before the next call, including responses from unfinished
multi-window samples. Cancellation/request-cap exhaustion retains these records and publishes no completed aggregate.
After a successful run, `outputs.json` is assembled from the journal for audit. Files are mode 0600 and the directory is 0700.
Abrupt process termination can leave a running state or a partial last line. Journals do not support automatic resume and
are not a power-loss recovery guarantee. Inspect incomplete journals privately; the audit command requires a completed run.

## Human audit and replay

Reviewers inspect the private output against the frozen synthetic or private ground truth. A review file contains only hashes:

```json
{
  "manifest_hash": "SHA256_OF_RUN_MANIFEST",
  "reviews": {
    "SAMPLE_HASH": {
      "CANDIDATE_HASH": {
        "verdict": "supported",
        "claim_hashes": ["FROZEN_CLAIM_ID_HASH"]
      }
    }
  }
}
```

Other verdicts are `unsupported` and `false_attribution`. Candidate hashes include the candidate's kind, text and evidence IDs.
Supported reviews must still resolve to admitted claim ranges and preserve exact literals. Audit cannot invent support,
override a known forbidden claim, or erase a literal mismatch.

```bash
uv run --project evaluation evidence-admission audit \
  --run-dir .artifacts/evidence-admission/live-a \
  --private-outputs /outside-the-repository/evidence-admission-private/run-a/outputs.json \
  --reviews /outside-the-repository/evidence-admission-private/reviews.json \
  --output-dir .artifacts/evidence-admission/audited-a
```

This replays persisted Sources and the real pipeline with recorded output, verifies input/output hashes, preserves original
provider usage and timing, and publishes a separately identified audited report. It makes no new model requests.
Unknown sample/review identities, duplicate call positions and modified private output are rejected before publication.

## Private corpus

Use `manifests/private-manifest.example.json` as the external manifest format. Each entry names an environment variable
pointing to an external JSON `Case`, its exact file SHA-256 and a content-safe fixture label. The external Case uses the same
source recipes and claim schema as the synthetic suite. Store the Case and review files outside the repository.

```bash
export EVIDENCE_ADMISSION_PRIVATE_CASE_A=/outside-the-repository/private-case.json
uv run --project evaluation evidence-admission prepare \
  --private-manifest /outside-the-repository/private-manifest.json \
  --output-dir .artifacts/evidence-admission/private-preparation
```

Pass the same `--private-manifest` to live, audit and report commands. Private runs use the pinned decision policy, remain
separate from synthetic results, and cannot satisfy the committed synthetic-suite production gate.

## Citation protocol experiment

[Experiment v4](V4_PROTOCOL.md) keeps the v3 selection algorithm while versioning its model-facing encoding, uniform citation instructions, sample/report records and reviewed smoke gate. Select `--experiment-version v4` explicitly on preparation, comparison, planning, smoke, audit and live commands. New bundles expose only the outer evidence ID as a citation identity. An invalid returned citation remains a failed generation, with its known usage preserved. Legacy configurations keep their original encodings.

Original smoke and `audited_smoke` are separate artifacts; both remain excluded from formal comparisons. New formal runs require matching original/reviewed smoke directories and `ready_for_formal=true`. Full commands and review constraints are in the [Chinese runbook](V4_RUNBOOK.zh.md). Neither offline retention nor smoke passing establishes issue acceptance.

[Experiment v5](V5_PROTOCOL.md) separates frozen v3 selection-envelope costs from the model-facing citation encoding. It preserves original selected ranges for every arm, removes internal citation-like IDs only after selection, and uses a shorter explicit citation instruction. Actual prepared-input costs must not exceed conservative selection costs. Select `--experiment-version v5` for every command in the [runbook](V5_RUNBOOK.zh.md). Experiment v4 remains available with its disclosed v2-control regression; its artifacts are not replaced.

The v5 adapter supports the historical `self-contained kind/text` citation sentence and the current
`kind, text and description` sentence, preserving all other native guidance and the current `description` requirement.
A missing, duplicate or ambiguous replacement target fails with `v5_citation_instruction_mismatch` before provider
initialization; it never silently uses an unmodified prompt. Historical prompt bytes and results remain unchanged.
Current-runtime runs have their own instruction hash and require new directories, fresh preparation and request plans,
and a new reviewed smoke; they cannot reuse a historical run's acceptance evidence.

## Current acceptance status

Historical v5 live results and the two-request v9 first pair are available. The v9 candidate failed its atomicity gate;
its executor called the SDK generator directly, so the pair does not establish the issue's real Pipeline acceptance item.
The evaluation-only v10 adapter executes through `AtomicMemoryGenerationPipeline.extract()` in local tests, separates
unchanged historical scoring from parent/atom diagnostics, and preserves original control-window boundaries.
V11 adds protocol-aware Source-count reduction to the window control using the real durable repository. It reexecutes
324 window samples and inherits 1296 unchanged, hash-verified arm samples. All six historical protocol rejections recover,
with no observed input-coverage regression. Both versions have no live command. See the [acceptance matrix](ACCEPTANCE.zh.md),
[v11 protocol](V11_PROTOCOL.zh.md), and [offline results](V11_RESULTS.zh.md). The overall decision remains
`insufficient_evidence`; no production change is authorized.


[V12 Pipeline smoke protocol](V12_PROTOCOL.zh.md) provides an isolated, opt-in two-case SDK executor, with actual
HEAD-blob verification, per-plan budget authorization and explicit output review before advancing. Its offline preflight
uses controlled copy responses through the actual Pipeline; this does not establish live model quality or formal coverage.
Historical v9 failures and v10/v11 results remain unchanged. No default command accesses credentials or a provider.


The committed v12 first live request stopped with `finish_reason=length`: all 2048 output tokens were reasoning and
final content was empty. The Unicode case was not run. See [the failed live diagnostic](V12_RESULTS.zh.md);
`insufficient_evidence` remains the decision.

## Explicit thinking diagnostic

The [v13 execution contract](V13_PROTOCOL.zh.md) pins disabled thinking, a 2048-token output cap, exact HTTP request validation,
separate Pipeline entry/return states, and the carried conditional budget. Its CLI provides SDK mock preflight, recorded-response
failure replay, actual Git freeze checks, one-case live steps, bound reviews, and redacted reports. The literal case must pass
review before Unicode can run; any failure stops without retries. Even two passing diagnostic cases do not establish formal
all-arm coverage or authorize production changes.

The [v13 live result](V13_RESULTS.zh.md) returned a structured candidate but retained zero of four exact literals.
The frozen quality gate failed; Unicode and the formal matrix remain unrun. A recorded-response replay reproduces the
failure without additional provider calls. The overall decision remains `insufficient_evidence`.
