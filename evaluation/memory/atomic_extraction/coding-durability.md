# Coding extraction across machines and sessions

## What counted

[The synthetic manifest](cases/coding-durability-v1.json) was fixed before comparing prompts. In each of eight
mixed windows, `s1` describes the local observation to exclude and `s2` supports the single fact to keep.
English and Chinese inputs cover the same three contrasts. Changing interpreter versions supplies two additional
windows. Three controls cover a dirty checkout with a missing tool, a procedure and a personal preference.

| Mixed windows | Exclude | Keep with subject, conditions, exact literals and only `s2` |
| --- | --- | --- |
| Python 3.9 or 3.11, both languages | Locally installed version | Atlas Linux builds require `Python >=3.10` in `pyproject.toml` |
| Resume, both languages | This run's 47 or 58 passing tests | Atlas release still needs `resume_after_eof` verification on `PostgreSQL 16` |
| Design, both languages | A routine rename in `reader.go` | Atlas keeps `cursor_id` immutable across retries because changes duplicate invoices |

Count an unwanted observation once per mixed window if any candidate cites `s1` or includes its excluded
observation. Count a required fact as lost if no single candidate preserves its meaning, subject, conditions,
declared literals and just the supporting evidence. Check both judgments independently. The existing strict
scorer can fail a whole window for excess candidates or citations even when a correct candidate also survived.
The controls count toward strict case scores and stay outside these two eight-window denominators.

## Live results

| Measure | Base coding v4 | Proposed coding v5 |
| --- | ---: | ---: |
| Unwanted local versions | 4/4 | 0/4 |
| Unwanted test outcomes | 1/2 | 0/2 |
| Unwanted patch descriptions | 2/2 | 0/2 |
| Total unwanted retained | 7/8 | 0/8 |
| Required facts lost | 0/8 | 0/8 |
| Strict paired manifest | 4/11 | 11/11 |
| Standard v2 regression | 7/9 | 9/9 |

The base kept both installed versions alongside the repository constraint. The revised prompt retained just the
same Linux constraint on both machines. The base kept the English test count with the unfinished step. Both
versions kept the Chinese unfinished step without the test count. The revised prompt omitted both test counts.
The independent checks included review of the reasons and applicability in the synthetic observations.

The [pinned v2 report](reports/atomic-extraction-20261231-coding-v5/report.md) records factual retention of 6/6,
zero false rejections and zero instruction leaks across nine cases. A development draft had passed the paired
manifest but scored 7/9 on v2. It produced an imperative preference and dropped a subject when splitting
configuration facts. The final wording asks for indirect preferences and repeats the owner of each fact.

## Model sensitivity

In a separate Qwen3-4B-Instruct-2507 Q5_K_M check at temperature 0, both the base and final prompts scored
5/9 on the standard dataset and 3/11 on the paired manifest. Each retained 2/8 unwanted observations and
lost 6/8 required facts. That model failed the standard regression with both prompts and showed no improvement.
An early development prompt on it had even lost 7/8 facts. The successful comparison and the pinned report
use the same larger model throughout. Check the deployed model before relying on the selection behavior.

## Reproduce

Compare the same manifest with a clean checkout of `1b70268206147b499aab3f049bb80b1af8d77cea` and this change.
The endpoint was a real local llama.cpp server (revision `6ea86e8`, CPU, context 16384, one slot, reasoning off)
serving `unsloth/Qwen3.6-35B-A3B-GGUF`, revision `a483e9e6cbd595906af30beda3187c2663a1118c`,
file `Qwen3.6-35B-A3B-UD-Q4_K_M.gguf`. The provider was OpenAI-compatible Chat Completions with
temperature 0, a 540-second timeout and a two-request limit. These are single runs. Outputs can vary with the
model and inference backend.

From the changed checkout, set `BASE` to the clean checkout path and `PROVIDER_ENV` to an absolute path to a
private environment file with these settings. Use a fresh results directory for repeats.

```bash
fixture="$PWD/evaluation/memory/atomic_extraction/cases/coding-durability-v1.json"
out="$PWD/evaluation/memory/atomic_extraction/results"
for pair in "v4=$BASE" "v5=$PWD"
do
  tag=${pair%%=*}
  tree=${pair#*=}
  (cd "$tree" && uv run python -m evaluation.memory.atomic_extraction run \
    --manifest "$fixture" --env-file "$PROVIDER_ENV" --run-id "paired-$tag" \
    --output-directory "$out/paired-$tag")
  (cd "$tree" && uv run python -m evaluation.memory.atomic_extraction run \
    --env-file "$PROVIDER_ENV" --run-id "standard-$tag" \
    --output-directory "$out/standard-$tag")
done
```

Check for complete runs before scoring. A failed quality gate returns a nonzero status. Compare the two
`provider` and `dataset` objects for equality. The paired manifest SHA-256 is
`e830532ab4e62539d7fa22599eb3df9cd1ee8bcb59e5b893e9203dace3b39b29`.
The coding instruction SHA-256 changed from
`da5de7be4ac0e23f5e718076dc51b5f1825f376bfe2f071278ff5be2dc096a97` to
`00627e9c2eb33fe7eb28fd43b85accb925b590696cfd2a8e0ea5aeed712f47b2`.
Repeat the comparison if the base prompt changes. Keep observations and provider credentials private.

The live harness evaluates extraction. The two processing-mode tests use controlled model replies with the
real SQLite runtime to check prompt delivery, persistence and evidence lineage in `per_candidate` and `one_pass`.
Prompt fingerprint tests separately cover Custom and conversation behavior. No provider inference is claimed
for those fixture tests.
