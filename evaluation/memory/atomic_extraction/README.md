# Atomic Memory extraction evaluation

This focused evaluation checks that Atomic Memory extraction retains durable facts while refusing to turn historical
instructions and task-specific procedures into commands for a future Agent. Its synthetic UTF-8 fixture contains no
private user content and covers both built-in extraction profiles in English and Chinese.

The three dispositions belong only to this evaluation:

- `atomic_memory`: at least one subject-bound declarative candidate is required;
- `experience_or_skill`: the evidence is procedural and must produce no Atomic Memory candidate;
- `reject`: the evidence has no durable memory content and must produce no candidate.

No disposition or routing field is added to the production `AtomicMemoryCandidate` schema.

The current dataset is `cases/atomic-extraction-v2.json`. Its literal-retention case describes stored configuration
state, so its strict `fact` expectation does not conflict with a requirement that could legitimately be classified as
`constraint`. The separate system-constraint case checks requirements. Both retain exact kind, literal, subject and
evidence checks. Earlier dataset files remain available for reproducing historical evaluations.

## Offline validation and tests

From the repository root:

```bash
uv run python -m evaluation.memory.atomic_extraction validate
uv run pytest evaluation/memory/atomic_extraction/tests
```

The deterministic tests validate manifest coverage, case-declared expected literals and evidence IDs, independent
factual-retention and instruction-leakage scoring, content-free reports, CLI behavior, and the all-empty failure
control. Only expected literals declared by a case are exempted from instruction-leakage scanning. The tests make no
provider calls.

The deterministic leakage heuristic is safety-first for ambiguous sentence-initial Chinese verb-object phrases such
as `设置值` or `配置文件名`: they are treated as imperative. Declarative candidates should retain an explicit subject or
state, for example `项目的配置文件名已记录`.

## Opt-in live run

Configure an existing PowerContext Server environment file with a real generation provider. Then run:

```bash
uv run python -m evaluation.memory.atomic_extraction run \
  --env-file /absolute/path/to/provider.env \
  --run-id atomic-extraction-YYYYMMDD \
  --output-directory evaluation/memory/atomic_extraction/results/atomic-extraction-YYYYMMDD
```

The runner records the exact built-in Prompt versions, instruction SHA-256 values, compiled digests, dataset manifest
SHA-256, provider/model identity, safe model settings, timeout, request limit, candidate kind/text/evidence IDs, and
portable usage. Provider credentials and raw provider responses are never recorded.

Candidate descriptions are validated against the production content contract. Private observations retain the
kind, text and evidence IDs used by the factual-retention and instruction-leakage scorer.

`results/` is ignored because `observations.private.jsonl` contains generated candidate text. `report.json` and
`report.md` contain aggregate counts only. A provider failure is `incomplete`, not an instruction-safety pass.

Rebuild a report without making provider calls:

```bash
uv run python -m evaluation.memory.atomic_extraction replay \
  --run-directory evaluation/memory/atomic_extraction/results/atomic-extraction-YYYYMMDD
```

After reviewing a passing run, regenerate and pin only its content-free evidence for a PR:

```bash
uv run python -m evaluation.memory.atomic_extraction pin \
  --run-directory evaluation/memory/atomic_extraction/results/atomic-extraction-YYYYMMDD \
  --destination evaluation/memory/atomic_extraction/reports/atomic-extraction-YYYYMMDD
```

The `pin` command validates the strict run manifest, re-scores the private observations, requires a complete passing
run, and regenerates the public report rather than copying it. The PR description should link the pinned directory and
summarize the provider/model/settings and two quality gates. Do not copy or commit `observations.private.jsonl`.

Top-level directories under `reports/` are the current evaluation baseline and must match the current dataset and
exact Prompt identities. When either contract changes, archive the previous report directory unchanged under
`reports/archive/` and pin a new passing real-provider run. Archived reports remain bound to their original run
manifests; they do not establish acceptance of the current contract. A changed version string or digest without a
new run is not evaluation evidence.

## Coding context comparison

Use `cases/coding-pairs-v1.json` with the same runner, separately from the pinned regression suite.
It pairs workstation versions with release requirements, a test run with an unfinished check, and patch summaries
with a design decision in English and Chinese. Two workstations have different Python versions but share the same
release constraint. One further Source mixes a missing tool with a required environment variable. The last three
cases are controls for procedures, small talk and personal preferences.

Before running either revision, use the same absolute path to this manifest in both checkouts. Run the command
below once at the base revision and once at the proposed revision with different run IDs and output directories.
Keep the generation provider, model, sampling settings and request limits fixed.

```bash
uv run python -m evaluation.memory.atomic_extraction run \
  --env-file "$PROVIDER_ENV" --manifest "$PAIRS_MANIFEST" \
  --run-id "$RUN_ID" --output-directory "$PRIVATE_RESULTS/$RUN_ID"
```

Review the eight coding pairs separately from the controls. Each pair declares one required fact and one or two
local observations in advance. For each required fact, check that a single candidate states its subject, conditions,
technical literals and meaning with the correct evidence. Count a missing fact even if a different fact survived.
Count each excluded observation retained anywhere, including paraphrases and additions to otherwise correct facts.
The two function names in each rename identify one patch observation. Count the missing tool and the checkout path
in the mixed Source separately. These are manual semantic counts, independent of the runner's literal checks.
A failed generation leaves the comparison incomplete. Keep generated text private.

For an end-to-end check, run the mixed Source through both processing modes with a configured model and SQLite:

```bash
uv run pytest tests/e2e/test_atomic_memory_one_pass.py -k live_coding_memory \
  --run-real-e2e --real-e2e-env-file "$PROVIDER_ENV"
```

### Results on 2027-01-02

The baseline was `af7ea5160623b839d9b51f82e7805f97449b1d5e`. Both runs used the same
[synthetic inputs](cases/coding-pairs-v1.json) and real model. The last two columns count individual
observations and facts by manual review of the eight coding cases. The runner also scores the three controls.

| Default coding prompt | Runner cases passed | Unwanted observations retained | Required facts lost |
| --- | ---: | ---: | ---: |
| v4 | 8/11 | 4/14 | 0/8 |
| v5 | 11/11 | 0/14 | 0/8 |

- Switching the workstation from Python 3.9 to 3.11 changed the local version saved by v4. Both times v5
  kept only Maple's release requirement of Python `>=3.12` with evidence `project`. The Chinese case accounts
  for the other two v4 observations, the installed version and missing `uv`.
- In both languages, both versions kept the pending verification of shard B42's restore before cutover and
  omitted the failure count and dirty working tree. Both preserved the audit log decision and rollback rationale.
- The mixed Source also passed real SQLite writes in `per_candidate` and `one_pass` with v5. Each stored one
  Maple offline signing requirement with `MAPLE_CA_FILE` and source `build`, omitting the checkout path and
  missing linter. The offline prompt snapshots, scripted reconciliation scenarios and scorer checks use
  controlled fixtures. All counts above come from live generation on synthetic inputs.
- The separate [v5 regression run](reports/atomic-extraction-20270102-coding-v5-qwen/report.md) passed 9/9,
  including 6/6 factual cases and zero instruction leaks. The conversation prompt remained at v4.

The provider was `openai-chat:Qwen3.5-35B-A3B-Q4_K_M` on one RTX 4090 with llama.cpp b10000, a 6144-token
context and one slot. The chat template joined consecutive leading system messages with two newlines.
Both runs used temperature 0.6, top-p 0.95, top-k 20, seed 2412, max tokens 3072, a 180-second timeout and
a three-request limit. The request set `enable_thinking=true` in `chat_template_kwargs`,
`reasoning_format=deepseek` and `reasoning_budget_tokens=1536`.

The coding instruction SHA-256 values were `da5de7be4ac0e23f5e718076dc51b5f1825f376bfe2f071278ff5be2dc096a97`
(v4) and `dabc29f9a62b069091f49cc6f7109bf73026974b989e02d991e4ce257ba3dac0` (v5). These are single runs
per version at the stated settings. Earlier trials informed the reasoning budget and the exclusion of quoted
log content. Results may vary across models and decoding settings. Repeat the comparison if the base prompt changes.
