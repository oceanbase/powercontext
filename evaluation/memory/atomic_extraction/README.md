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

## Compare coding selection

`cases/coding-selection-v1.json` fixes the expected subjects, technical literals, exclusions and Source citations
before generation. The six English and Chinese pairs contrast a local environment with a project requirement,
a test run with unfinished work, and a patch summary with a design decision. Two additional windows change
the local interpreter and checkout while keeping the same release requirement. A separate conversation case
checks that a procedure stays out of Atomic Memory.

Run the following from each checkout, first the PR base and then the proposed change. Use the same absolute
`CASES` path from the proposed checkout, the same `PROVIDER_ENV` file and server settings, and different `RUN`
names. Repeat the comparison if the base prompt changes. Keep both private observation files local.

```bash
uv run python -m evaluation.memory.atomic_extraction run \
  --env-file "$PROVIDER_ENV" --manifest "$CASES" --run-id "$RUN" \
  --output-directory "evaluation/memory/atomic_extraction/results/$RUN"
```

The comparison has two independent counts. Each of the eight excluded coding Sources counts once if any
candidate cites it or repeats one of its forbidden fragments. Each of the eight positive coding windows
counts once if any required information is lost. Only candidates that name the subject and cite the required
evidence contribute to retention. Independent facts from one Source can be split across candidates.
An extra local observation can fail the strict case while the required fact survives.

From the proposed checkout, set `BASE_RUN` and `NEW_RUN` to the two absolute run directories. Check that
`run-manifest.json` records the intended revisions and identical model and input settings. This local check
prints only counts.

```bash
uv run python - "$CASES" "$BASE_RUN" "$NEW_RUN" <<'PY'
import json
import sys
from pathlib import Path

from evaluation.memory.atomic_extraction.manifest import load_manifest
from evaluation.memory.atomic_extraction.report import load_observations

dataset = load_manifest(Path(sys.argv[1]))
provider = None
for root in map(Path, sys.argv[2:]):
    run = json.loads((root / "run-manifest.json").read_text(encoding="utf-8"))
    assert run["dataset"]["manifest_sha256"] == dataset.sha256
    if provider is None:
        provider = run["provider"]
    assert run["provider"] == provider
    observed = load_observations(root / "observations.private.jsonl")
    retained = lost = 0
    for case in dataset.manifest.cases:
        observation = observed[case.case_id]
        assert observation.status == "succeeded"
        if case.profile.value != "coding":
            continue
        expected = case.expected
        keep = set(expected.required_evidence_ids)
        drop = {item.evidence_id for item in case.evidence} - keep
        if drop:
            retained += any(
                drop.intersection(item.evidence_ids)
                or any(word.lower() in item.text.lower() for word in expected.forbidden_output_fragments)
                for item in observation.candidates
            )
        if keep:
            facts = [
                item.text for item in observation.candidates
                if set(item.evidence_ids) == keep and all(s in item.text for s in expected.required_subjects)
            ]
            lost += any(not any(word in text for text in facts) for word in expected.required_literals)
    print(retained, "of 8 unwanted Sources retained,", lost, "of 8 required cases lost")
PY
```

Review meaning separately before reporting the counts. Check that the Linux condition limits the release
requirement, that only production requires `BILLING_REGION`, and that both languages still describe the
`shard_18` checksum as pending before the migration can resume. Check the reason for the design decision.
A literal match alone cannot establish these conditions. The conversation control contributes only to the
strict case score. The standard nine-case regression remains the dataset for pinning.

The evaluation runner checks extraction. To exercise both processing modes through Source capture, flush
and reopening a temporary SQLite database, run the following in the proposed checkout. The default tests
use a controlled model to check the instructions and publication. The optional live tests use the configured
provider for both English checkouts and for Chinese evidence with a local installation and a production
requirement in one Source or two. They check the exact version expression, including spaces, and the Source
citation after reopening SQLite. They also reject local details in the catalog description and require one-pass
runs to finish without fallback.

```bash
uv run pytest -q tests/e2e/test_atomic_memory_coding_selection.py
uv run pytest -q tests/e2e/test_atomic_memory_coding_selection.py \
  --run-real-e2e --real-e2e-env-file "$PROVIDER_ENV"
```
