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

On 2027-01-02 we ran each prompt once on the same [English and Chinese cases](cases/coding-pairs-v1.json).
The runner scored eight coding cases and three controls. Manual review counted individual observations
and facts in the eight coding cases.

| Prompt | Cases passed | Unwanted observations retained | Required facts lost |
| --- | ---: | ---: | ---: |
| v4 (`af7ea51`) | 8/11 | 4/14 | 0/8 |
| v5 | 11/11 | 0/14 | 0/8 |

- v4 saved each workstation's Python version (3.9 or 3.11). v5 kept only Maple's release requirement
  (`Python >=3.12`, source `project`). The Chinese case also exposed two v4 errors, Python 3.9 and missing `uv`.
- Both prompts kept the pending B42 restore check before cutover and the audit log decision with its rollback
  rationale. Both dropped test results, dirty files and a routine rename.
- With v5, `per_candidate` and `one_pass` each stored one SQLite memory for Maple's offline signing requirement
  (`MAPLE_CA_FILE`, source `build`). Neither stored the checkout path or missing linter.

The separate [regression run](reports/atomic-extraction-20270102-coding-v5-qwen/report.md) passed 9/9.
All results above use live generation. Offline snapshots, scripted reconciliation and scorer tests use fixtures.

### Reproduce

Use the same absolute `PAIRS_MANIFEST` path and provider settings in both checkouts. Give each run a unique
`RUN_ID`. Run the SQLite test on v5.

```bash
uv run python -m evaluation.memory.atomic_extraction run \
  --env-file "$PROVIDER_ENV" --manifest "$PAIRS_MANIFEST" \
  --run-id "$RUN_ID" --output-directory "$PRIVATE_RESULTS/$RUN_ID"

uv run pytest tests/e2e/test_atomic_memory_one_pass.py -k live_coding_memory \
  --run-real-e2e --real-e2e-env-file "$PROVIDER_ENV"
```

Count a fact as lost unless one candidate preserves its subject, meaning, conditions, literals and evidence.
Count each retained local observation, including paraphrases within valid facts. Count a rename once and
the missing tool and path separately. Keep outputs private. Generation failures leave the comparison incomplete.

Both runs used `openai-chat:Qwen3.5-35B-A3B-Q4_K_M` on one RTX 4090 with llama.cpp b10000 (6144-token context,
one slot). Join leading system messages with two newlines. Use seed 2412, temperature 0.6, top-p 0.95, top-k 20,
3072 max tokens, a 180-second timeout and at most three requests. Set `chat_template_kwargs.enable_thinking=true`,
`reasoning_format=deepseek` and `reasoning_budget_tokens=1536`. Earlier trials informed the reasoning budget
and quoted-log guidance. Repeat the comparison if the base prompt changes.
