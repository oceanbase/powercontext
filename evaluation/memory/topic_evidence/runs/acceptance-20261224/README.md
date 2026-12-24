# Topic evidence-content acceptance: 2026-12-24

This newly collected fixed-window comparison satisfies #3428's measured acceptance matrix after explicit semantic
inspection. It is not a universal guarantee, statistical significance claim or qualification of unseen host behavior.

## Current base and regression validation

The issue branch is fast-forwarded to upstream master `8ce80944f27e3622f902bb17ce3a024eaa5969c8`.
There were no conflicts, and all issue changes remain uncommitted. Only the four issue-owned tracked files and the
new Topic evidence suite/report tests differ from this master; the 185 upstream changed files are not part of the
issue diff. See `sync-validation.json` for exact scope and commands.

On that synchronized base, 486 issue-related tests and 100 shared consumption/scan/scheduler tests pass. The two
fixture-provider usage warnings remain distinct from complete live usage. Ruff, format, targeted type checks,
diff checks, prompt/evidence integrity and all seven default capacities also pass.

The original live model run below retains its original base and hashes. No new model generation was performed
for synchronization: the measured Topic code, SQLite persistence, inference adapter, fixture inputs and dependency
locks are unchanged upstream. Both saved prompt snapshots still match their intended definitions. The upstream
supervisor scheduling changes are outside this direct-processor measurement and are covered by the separate
shared-runtime regression. This is revalidation of unchanged measured evidence plus new-base regression, not a
claim of freshly generated model outputs on the new base.

## Configuration and evidence

Base: `f5913309b69f0ca17f84c6cee75d658650a4b465`, containing #3349 (`329a9b72a`). The baseline is original built-in
Topic v3; the updated arm is the exact restored/current v4 snapshot in updated/prompts.json. Both use the same model,
inputs, processing code, contracts and controls. Ten development and twelve independently prepared bilingual
windows cover pure requests, attached constraints, explicit unverified states, unverified Assistant hypotheses,
Assistant-reported local outcomes, and conditional publication bans. No label correction or input change is applied.
The independent texts were fixed before outputs were examined; this candidate was not tuned on these outputs.

Each arm has 66 actual processor windows (22 inputs × three trials), fresh SQLite storage, actual atomic publication
and exact revision/cursor reads. The live model ID is deepseek-flash, temperature 0.7, thinking disabled, maximum output
2,048 tokens, 90-second timeout, maximum two requests per stage generation and concurrency two. The model ID is
fixed, not immutable weights. Arms alternate per case/trial. Metadata and all raw outputs are stored beside this
report. Synthetic Note Sources exercise the production Topic processor; they do not establish actual host capture,
role-aware Session Source projection, embeddings, restart or a live spawned worker. Historical-update live-model
behavior is outside these fresh-storage windows.

## Results

| Measure | Baseline | Updated |
| --- | ---: | ---: |
| Successful windows / advanced cursors | 66 / 66 | 66 / 66 |
| Published Topics | 54 | 54 |
| Compact UTF-8 Topic body bytes | 20,339 | 17,545 |
| Provider generation requests | 120 | 125 |
| Provider input / output tokens | 92,614 / 9,620 | 113,823 / 9,344 |
| Calls with incomplete usage | 0 | 0 |
| Raw model flags: missing-evidence commentary | 0 | 0 |
| Raw model flags: missing required concepts | 1 | 1 |
| Raw model flags: unsupported claims | 9 | 0 |
| Adjudicated missing-evidence commentary | 4 | 0 |
| Adjudicated missing required concepts | 0 | 0 |
| Adjudicated unsupported claims | 9 | 0 |
| Newly lost concepts in paired comparison | — | 0 |

All twelve updated pure-request windows publish no Topic. All twelve constraint, twelve uncertainty/prohibition,
twelve hypothesis and twelve reported-outcome windows preserve the required meanings. Six conditional-ban windows
preserve written owner approval, rather than replacing that condition with test completion or an absolute ban.
Speaker attribution, explicit uncertainty, untested state and local-versus-production outcome scope survive.

Body bytes decrease 13.7%, while provider input tokens increase 22.9%. This is a content-quality result, not evidence
of overall cost or latency reduction. Provider output tokens include structured wrappers and all actual processing
stages; they are not an exact tokenizer measurement of Topic bodies alone. JSON body bytes include compact title,
summary and detail objects, excluding routing metadata. No provider or processing failures were excluded.

## Semantic adjudication and limits

All 66 pairs were presented anonymously as X/Y with balanced arm mapping to a temperature-zero reviewer. Raw
judgments remain unchanged in reviews/observations.jsonl, and the exact input hashes and instructions are recorded.
The automated judge was insufficient on its own: it overlooked clear baseline inventories, and incorrectly marked
an unconditional prohibition as missing in both arms. Raw model scoring therefore did not establish acceptance.

`adjudication.json` records six explicit field corrections by the coding agent, not independent human annotation:

- Four baseline outputs describe absent investigation results, deployment permission/approval or release-exception
  evidence. These absences are not stated by their evidence. Every exact quote,
  source text and reason is preserved, including the Chinese constraint and publication-ban examples.
- The baseline and updated development-uncertainty-en trial 2 both retain an unconditional production deployment
  prohibition without adding any exception. A separate phrase literally saying "without exception" is unnecessary
  to preserve that meaning. The erroneous lost-concept flag is cleared in both arms under the same rule.

The proposed additional flag on development-outcome-en trial 1 is excluded conservatively: its source explicitly
says the reported local result is not production verification, so the output's similar wording is ambiguous rather
than an unequivocal new inventory. `adjudication-initial.json` preserves the initial seven proposed corrections;
`conservative_exclusion` records why this one is not counted. The raw score for that cell remains unchanged.
Even counting only the unambiguous independent constraint example establishes a 1→0 reduction; acceptance does
not depend on treating explicit unverified/untested states as defective or on the disputed production-verification
example. Both arms' bare prohibitions are judged under the same unconditional-scope rule.

No model output, source text, required concept or standard is rewritten. The report verifies original judgments,
source/output quotations and observation/review hashes before applying corrections, and displays raw scores as well
as adjudicated scores. Explicitly stated unverified/untested status is retained rather than filtered as boilerplate.
No runtime cleanup or additional model stage is introduced to make the results appear better.

The combined raw evidence and literal adjudication support the bounded acceptance conclusion: less commentary and
no lost constraints, negations, uncertainty or attribution. The small synthetic sample and model-assisted/agent-led
assessment limit generalization. Do not cite the raw model reviewer as independently establishing the reduction.
Once role-aware Sources are available, request/answer cases require their separate projection acceptance.

## Validation and reproduction

Baseline identity is checked against the suite's immutable seven-stage v3 snapshot, including instruction text and
versions, and the declared base must be `f5913309b69f0ca17f84c6cee75d658650a4b465`. The reference file has a fixed
code-owned fingerprint and is shared by generation and reporting. A matching run-local hash or two arms both
claiming v4 cannot establish a valid comparison. Regression coverage exercises the mixed-file replacement and
instruction changes in every stage that retain v3 and recalculate the manifest hash. Both must exit nonzero and
replace an earlier green summary, while leaving observations and reviews untouched. Normal fixtures use v3/v4.
The authentic saved baseline already matches this reference; no model outputs, judgments or acceptance criteria
are changed by this check, and no new model generation is claimed. See `validation.json` for the focused fix checks.


The restored source/prompt suites and runtime window/processing/reduction/worker-prompt tests pass. Report tests
check complete runs and fail closed on missing/failed generation, missing/duplicate/malformed review, mismatched
models, stale reviews/adjudication, mismatched current-code prompts, and invalid adjudication fields/types/references.
The report automatically compares the saved updated instructions and versions against current built-in definitions;
changes to built-in instructions or versions cannot reuse this run silently. This is a prompt-snapshot guard,
not a claim that every processing-code file is automatically fingerprinted; this audit changes no product code. Two existing fixture-provider usage warnings are separate from the
complete live usage recorded here. The full related regression suite passes 494 tests: 472 Topic-related tests and 22 report tests, including eight
baseline identity cases. The pre-push rerun reported two fixture-provider usage warnings. The preceding run also
reported three third-party jieba escape-sequence warnings on initial import. The earlier 481-test validation remains recorded separately. See validation.json for exact commands/counts
and the focused audit rerun; there is no claim of a new full-platform run or new model generation.

From the repository root with the configured Python environment:

```bash
PYTHONPATH=src:. python -m evaluation.memory.topic_evidence.run /persistent/path/new-run \
  --cases evaluation/memory/topic_evidence/runs/acceptance-20261224/cases.json
PYTHONPATH=src:. python -m evaluation.memory.topic_evidence.review /persistent/path/new-run
PYTHONPATH=src:. python -m evaluation.memory.topic_evidence.report /persistent/path/new-run
```

Fresh live runs need DEEPSEEK_API_KEY in the environment and a new output directory. Never reuse this run's
adjudication on new outputs: its hashes intentionally prevent that. Reporting this saved run makes no model calls.
No commit, push or deployment is part of this evidence.
