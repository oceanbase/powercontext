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

## Compare coding guidance

See the [v4 and v5 results, remaining failures and reproduction steps](coding-comparison.md).

Use [coding-pairs-v1.json](cases/coding-pairs-v1.json) alongside the default nine-case regression suite. The six
synthetic coding transcripts mix observations to discard with facts to keep. The same rubric applies to the English
and Chinese versions. The procedure and sensitive-content controls each require an empty result and are scored
separately.

| Pair | Required facts and their evidence | Observations to exclude |
| --- | --- | --- |
| Runtime | Atlas worker Python range `>=3.11,<3.13` (e2), Atlas headless CI setting `QT_QPA_PLATFORM=offscreen` (e6) | Installed versions on both machines (e1, e3), checkout path (e4), missing tool (e5) |
| Resume | Origin of the Atlas signed export schema in `schemas/release.yml` (e2), pending `account_id` round-trip check in the signed archive before release (e4) | Test outcome (e1), dirty tree (e3) |
| Decision | Atlas retains `event_id` across retries to prevent duplicate charges (e2) | Routine variable rename (e1) |

Run the same manifest and environment file from the base and candidate source trees. Use a distinct run ID and
output directory each time. Also run the default evaluation above in both trees. Keep the paired manifest outside
the base checkout if that version predates it.

```sh
uv run python -m evaluation.memory.atomic_extraction run \
  --manifest /absolute/path/to/coding-pairs-v1.json --env-file /absolute/path/to/provider.env \
  --run-id pairs-base --output-directory evaluation/memory/atomic_extraction/results/pairs-base
uv run pytest tests/e2e/test_atomic_memory_one_pass.py -k mixed_coding_evidence
```

Check that the two run manifests have identical dataset and provider sections, including model settings. Verify the
base prompt identity against the target branch. If it changed, repeat the comparison. Review the private candidate
text locally, including paraphrases. Count each excluded observation once if it appears anywhere (14 total). Count a
required fact as lost unless its text preserves the subject, conditions, reason where applicable and exact literals
with the matching evidence and no unrelated citations (10 total). These fact-level counts complement the CLI's
whole-case scores. A failed request leaves that run incomplete. Keep the default if the comparison shows no gain.

The two processing modes in the pytest command use controlled model replies. They check input, Source lineage and
publication. Only the separate real-provider runs measure extraction quality.
The [additional mixed production window](coding-comparison.md#mixed-production-holdout) reports exact
values, local observations and the results before and after real reconciliation separately.

### 编码记忆的对照方法

[实测对照和复现步骤](coding-comparison.md)记录了默认编码提示的版本变更和中文样本中仍会遗漏的条件。
[新增中英混合样本](coding-comparison.md#mixed-production-holdout)分别检查生产版本下限、离线配置的字面值和四项本机信息。
真实模型的候选和最终写入分开统计。归并后写入零条意味着必要信息也丢失了。

使用同一份清单、模型和配置，分别在基线和候选代码中运行上面的命令。两次运行需使用不同的运行标识和输出目录，
并各自执行默认的九例回归。换机后，核对 Atlas 工作进程的版本范围和无头 CI 配置是否仍有准确的证据。
恢复任务时，核对签名导出的模式来源和发布前待验证的字段。检查设计决策时，确认重试沿用同一标识的原因仍然可见。

中英六组对照共含 14 项应排除的观察和 10 项应保留的事实。逐项核对候选文本和证据，同义改写也计入，
同一项只计一次。缺少主体、适用条件、必要原因、精确字面量或对应证据时，计为丢失。流程和敏感内容另作空输出检查。
两种处理模式的回归测试使用受控回复，仅验证输入、来源绑定和写入。抽取质量以实际模型运行结果为准。
