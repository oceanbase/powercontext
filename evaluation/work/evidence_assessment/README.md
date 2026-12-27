# Work evidence assessment

The [first slice of #1939](https://github.com/oceanbase/powercontext/issues/1939#issuecomment-8110196166)
compares exact checks alone, checks plus Jev, and checks plus a general LLM judge. The
[#1938 false-sufficient result](https://github.com/oceanbase/powercontext/issues/1938#issuecomment-6110678520)
motivates measuring this task independently. The evaluator reads public fixtures and writes local reports.
It makes no changes under `src/` and never connects to a PowerContext Server or updates a Handoff or Task Outcome.

Read [the protocol](PROTOCOL.md) before making calls. It fixes the two error limits at 15% false accusations
and 25% misses and requires improvement over the baseline on each semantic category. **`do_not_adopt` is
a valid outcome.** Neither offline tests nor the deterministic comparator measure live model quality.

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
`POWERCONTEXT_EVAL_LLM_API_KEY` or `OPENROUTER_API_KEY`, in that order. The default `--llm-base-url` is
`https://openrouter.ai/api/v1/chat/completions`. An override is the complete OpenAI-compatible endpoint.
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
A calibration-only report can be reused only with matching inputs and complete measurements. Without one, a
full run calibrates and freezes the winning configuration in memory before starting held-out requests.
`--configuration` asserts the selected Jev winner. It cannot override calibration.

Every output path must be new. A sibling `.cases.jsonl` flushes each newly evaluated case, including bounded
failures. An interrupted checkpoint alone cannot substitute for calibration. Authentication, credit and rate-limit
errors stop calls. Reports exclude credentials, prompts, evidence bodies and raw responses. Exact reference IDs
remain visible. Calibration calls reused in a later report represent the original spend.

Read `held_out.overall`, `by_category` and `by_language` alongside `deterministic_baseline`. Compare
`missed_unsupported_rate` with `effective_missed_unsupported_rate` to see how abstentions and outages affect
review. Missing or stale inputs remain unknown and flagged. Backend failures remain unknown and unflagged.
A dash in Markdown denotes unavailable measurements. The JSON includes known usage subtotals when totals
are unknown. The decision is advisory and specific to these small, manually labelled samples.
