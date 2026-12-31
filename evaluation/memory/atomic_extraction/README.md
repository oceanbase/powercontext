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

`cases/coding-selection-v2.json` holds a second, separate set of cases. It checks which statements of a coding session
the `coding` prompt keeps and is described in [Compare two coding prompts](#compare-two-coding-prompts).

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

## Compare two coding prompts

A change to the `coding` selection guidance has to show that it leaves out more passing observations without losing
facts. `compare` sends the same cases to the previous prompt and to the current built-in prompt, with the same model
and settings, and counts both.

`cases/coding-selection-v2.json` has 32 synthetic windows, 16 in English and 16 in Chinese. The first 20 are the cases of
`coding-selection-v1.json`, unchanged:

- three pairs per language: the local interpreter and the version that the repository requires, a test outcome and an
  unfinished step, a patch description and a lasting design decision;
- four mixed windows per language with durable facts and passing observations together. Two of them are the same session
  on two machines: the interpreter, the missing tool and the checkout path differ, the repository requirement does not.

The other 12 are longer mixed windows of three or four Sources. A local version changes, one run returns a result, some
work is unfinished, and the project states a requirement with a literal limit. Six of them are the `development` split
and six the `holdout` split. Only read holdout replies after the prompt text is final. Once a prompt was changed because
of them, they are no longer a holdout, and the next dataset version needs new ones.

Each case names the facts to keep and the observations to exclude, independently of any prompt. Do not adjust the cases
or their scoring to the result of a run; add a new dataset version instead.

- A required fact is kept when one candidate names its subject, repeats its literals exactly, states its conditions and
  cites its evidence. Otherwise it is lost.
- An unwanted observation is kept when any candidate contains one of its markers, including inside a required fact.
- A required fact is mixed when it is kept, but every candidate that states it also carries an unwanted observation or
  another statement of the window, such as unfinished work inside a version requirement. The `apart` wordings of a fact
  name those other statements.
- Other candidates match neither list. The report counts them and does not judge them.

```bash
uv run python -m evaluation.memory.atomic_extraction compare \
  --env-file /absolute/path/to/provider.env \
  --run-id coding-selection-YYYYMMDD \
  --output-directory evaluation/memory/atomic_extraction/results/coding-selection-YYYYMMDD \
  --repeat 3
```

Both processing modes run by default; `--mode per_candidate` or `--mode one_pass` selects one. In `one_pass` the runner
holds steps 1 and 2 of the conversation for a Scope without memories. One repeat takes 64 replies in `per_candidate` and
128 in `one_pass`. A reply that fails validation can take further requests, up to the configured request limit. The report
lists the counts of every repeat, so that a difference can be read against the variation between identical runs, and the counts of each split and language.

The status is

- `not_improved` when the current prompt mixes more required facts than the previous one;
- otherwise `improved` when the current prompt keeps fewer unwanted observations and loses no more facts, or, when the previous
  prompt kept none, still keeps none and loses fewer facts. With two modes, neither may miss this rule unless it was
  already optimal;
- `already_optimal` when both prompts keep no unwanted observation and lose or mix no fact. The prompt change is then not needed;
- `not_improved` otherwise;
- `incomplete` when any reply is missing. The run stops after five failures in a row.

Only `improved` exits with 0. `observations.private.jsonl` contains the generated text and stays in `results/`. The report
contains counts, run identities and the IDs of the synthetic cases. Rebuild it without provider calls, and write only
the report into a review directory, with

```bash
uv run python -m evaluation.memory.atomic_extraction compare-report \
  --run-directory evaluation/memory/atomic_extraction/results/coding-selection-YYYYMMDD \
  --destination evaluation/memory/atomic_extraction/comparisons/coding-selection-YYYYMMDD
```

Directories directly under `comparisons/` belong to the current prompt. When the prompt text changes, move them
unchanged into `comparisons/archive/` and publish a new run. A report that says `not_improved` is published as it is.

The previous prompt is the text file in `prompts/`, named after its version. Before the next prompt change, save the
built-in text of the PR base there and point `BASELINE_PROMPT` in `selection_comparison.py` to it, or pass the file with
`--baseline`. If the prompt on the base branch changes while a PR is open, update the file and repeat the comparison.
