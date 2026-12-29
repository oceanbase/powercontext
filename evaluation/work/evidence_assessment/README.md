# Work evidence assessment

The [first slice of #1939](https://github.com/oceanbase/powercontext/issues/1939#issuecomment-8110196166)
compares exact checks alone, checks plus Jev, and checks plus a general LLM judge. The
[#1938 false-sufficient result](https://github.com/oceanbase/powercontext/issues/1938#issuecomment-6110678520)
motivates measuring this task independently. The evaluator reads public fixtures and writes local reports.
It makes no changes under `src/` and never connects to a PowerContext Server or updates a Handoff or Task Outcome.

Read [the protocol](PROTOCOL.md) and [the archived pilot results](results/pilot-2026-12-28/RESULTS.md).
Neither pilot `adopt_advisory` flag decides runtime integration. Current runs apply the 15% false accusation
and 25% miss limits to both adjudicated and effective rates and require improvement in each semantic
category. **`do_not_adopt` is a valid outcome.** No adjudicated accurate claims means `not_assessed`.

## Pilot data and interpretation

Codex helped draft the `work-evidence-v1` pilot fixtures and labels. There is no record of per-label
human adjudication before the pilot calls. The follow-up v2 PR will commit a fresh,
human-adjudicated set with balanced wording and policy v2 before any held-out run.

The validator keeps case IDs, group IDs and claim-plus-evidence digests disjoint. Structural templates
still recur across splits in `c019/h027`, `c022/h032`, `c024/h034`, `c028/h038` and `c043/h061`.
The second sentence of `QUESTION` in [backends.py](backends.py) closely mirrors the successful-wrapper cases.
The fixture annotation `asserts_pass` gives the baseline an advantage on Handoff statements. Real
`HandoffStatement` records have only `text` and `citations`, while `TaskCheck` has a structured `status`.

The schema validates `expected_verdict`. Policy `work.evidence.v1` scores binary flags and contradiction
recall. Policy v2 will score multi-class accuracy, including whether a `too_broad` claim was incorrectly
classified as `contradicts`.

## Offline run

Use the root project's environment. The defaults are [48 calibration cases](data/calibration.json) and
[72 held-out cases](data/held_out.json). Each split covers accurate, too broad, partly tested, contradicted,
missing evidence and wrong revision in both English and Chinese. Override both paths with `--calibration` and
`--held-out` for a separate experiment. Both are validated even during calibration-only runs.

```bash
out=$(mktemp -d)
uv run python -m evaluation.work.evidence_assessment --candidate deterministic \
  --output "$out/baseline.json" --markdown-output "$out/baseline.md"
uv run pytest tests/evaluation/test_work_evidence_assessment.py -q
```

The deterministic candidate flags broken references, mismatched revisions or attempts, and structured check
gaps. A claim of a full pass with only a successful wrapper and prose about skipped tests can pass these checks.
The model candidates evaluate only such structurally clear inputs. The model receives the claim, evidence text
and check status or exit code when present. Use only public fixtures for hosted runs. Calls may incur charges.

## Jev via OpenRouter or native TypeSafe

Supply `--jev-key-file` pointing to an external key file or set `POWERCONTEXT_EVAL_JEV_API_KEY`.
Only the default Jev endpoint falls back to `OPENROUTER_API_KEY`. The [Memory write-gate client](../../memory/write_gate/jev.py)
defaults to `--jev-model typesafe/jev-1.13` at `--jev-endpoint https://openrouter.ai/api/alpha/decisions`.
For native TypeSafe, add `--jev-endpoint https://api.typesafe.ai/v1/systemone --jev-model jev-1.13.0`
and supply the TypeSafe key via `--jev-key-file` or `POWERCONTEXT_EVAL_JEV_API_KEY` in both commands.
Keep calibration and held-out runs on the same endpoint and model. Each eligible case makes a single
request. The eight combinations of flag direction and confidence threshold reuse that answer.

```bash
uv run python -m evaluation.work.evidence_assessment --candidate deterministic_plus_jev \
  --calibration-only --output "$out/jev-calibration.json"
winner=$(uv run python -c 'import json, sys; print(json.load(open(sys.argv[1]))["selected_configuration"])' \
  "$out/jev-calibration.json")
uv run python -m evaluation.work.evidence_assessment --candidate deterministic_plus_jev \
  --calibration-report "$out/jev-calibration.json" --configuration "$winner" \
  --output "$out/jev.json" --markdown-output "$out/jev.md"
```

## One general LLM judge

Set `JUDGE_MODEL` to the chosen provider model ID before calibration. Supply `--llm-key-file` or set
`POWERCONTEXT_EVAL_LLM_API_KEY`. Only the default OpenRouter `--llm-base-url`,
`https://openrouter.ai/api/v1/chat/completions`, falls back to `OPENROUTER_API_KEY`.
An override is the complete OpenAI-compatible endpoint and requires the judge's own credential.
Requests use temperature zero and a 30-second HTTP timeout.
Use the same model, endpoint and credential options in both commands. The prompt in [backends.py](backends.py)
defines the permitted JSON verdict and rationale codes.

```bash
uv run python -m evaluation.work.evidence_assessment --candidate deterministic_plus_llm_judge \
  --llm-model "$JUDGE_MODEL" --calibration-only --output "$out/judge-calibration.json"
uv run python -m evaluation.work.evidence_assessment --candidate deterministic_plus_llm_judge \
  --llm-model "$JUDGE_MODEL" --calibration-report "$out/judge-calibration.json" \
  --output "$out/judge.json" --markdown-output "$out/judge.md"
```

## Read and compare

Compare the two hosted reports against their same-input deterministic results. Verify matching
`dataset_hashes`, `evaluation_code_digest` and `policy_version` across runs. Reports bind the Git commit,
code manifest, endpoint digest and requested model ID. A versioned ID cannot guarantee immutable hosted weights.

Both model candidates require `MIN_ANSWER_RATE = 0.8` on each split. Count non-fallback answers, including
deliberate abstentions, among cases cleared by deterministic checks. Fresh and reused calibration require
at least 20 of 24 answers. Incomplete calibration selects no configuration and never starts held-out calls.
The 80% held-out minimum requires at least 29 of 36 answers for `adopt_advisory`. Below that minimum,
an otherwise passing result becomes `not_assessed`. A `do_not_adopt` result stands.

A saved report must match the current inputs. Without one, a full run calibrates and freezes the winning
configuration in memory before starting held-out requests.
`--configuration` asserts the selected Jev winner. It cannot override calibration.

Every output path must be new. A sibling `.cases.jsonl` flushes each newly evaluated case, including bounded
failures. An interrupted checkpoint alone cannot substitute for calibration. Authentication, credit and rate-limit
errors stop calls. Only later cases requiring a model become `not_attempted`. Deterministic flags and verdicts
remain intact. Reports exclude credentials, prompts, evidence bodies and raw responses. Exact reference IDs
remain visible. Calibration calls reused in a later report represent the original spend.

Read `held_out.overall`, `by_category` and `by_language` alongside `deterministic_baseline`.
`judged_false_accusation_rate` counts flags among adjudicated accurate claims. The effective
`false_accusation_rate` includes every accurate claim and counts flags even on abstentions. Compare
`missed_unsupported_rate` with `effective_missed_unsupported_rate` to see how abstentions and outages affect
review. Missing or stale inputs remain unknown and flagged. Backend failures remain unknown and unflagged.
A dash in Markdown denotes unavailable measurements. The JSON includes known usage subtotals when totals
are unknown. The decision applies only to these pilot fixtures.
