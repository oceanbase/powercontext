# Coding extraction comparison

The default coding instructions now distinguish repository requirements from local observations and ask
for exact requirement literals. Conversation extraction stays on v4. A Scope's custom prompt keeps the same
compiled text as before. Deployment overrides still use the shared contract without the default selection rules.

## Real local comparison

Both sides used the same Qwen3.5 9B 4-bit model, sampler, evaluator, synthetic evidence and
[predeclared rubric](README.md#compare-coding-guidance). The base was
`1b70268206147b499aab3f049bb80b1af8d77cea`. The new [pinned regression report](reports/atomic-extraction-20270102-coding-v5/report.md)
covers the original nine cases. The [previous baseline](reports/archive/atomic-extraction-20261107-locators-v2-deterministic/report.md)
is archived unchanged.

| Measurement | Coding v4 | Coding v5 |
| --- | ---: | ---: |
| Unwanted observations kept, English | 6/7 | 3/7 |
| Unwanted observations kept, Chinese | 4/7 | 4/7 |
| Total unwanted observations kept | 10/14 | 7/14 |
| Required facts lost, English | 1/5 | 0/5 |
| Required facts lost, Chinese | 4/5 | 3/5 |
| Total required facts lost | 5/10 | 3/10 |
| Whole paired cases passed, including the two controls | 3/8 | 4/8 |
| Original regression cases passed | 8/9 | 9/9 |

The fact-level review counts a unit once, including paraphrases, and checks attribution, conditions,
literals and supporting evidence. A next step clearly identified as still to be performed counts as pending.
Every required unit retained by v4 survived in v5. Neither version returned a candidate for the paired
procedure or synthetic sensitive-content control. The v5 original suite retained all six required cases,
with zero instruction leaks across nine cases.

### What changed and what still fails

- **Switching machines.** English v4 kept the second installed version, checkout path and missing tool.
  English v5 dropped all three and preserved the worker range `>=3.11,<3.13` and headless CI assignment
  `QT_QPA_PLATFORM=offscreen`. Chinese v5 recovered that exact conditional assignment. Both Chinese
  results kept all four local observations and failed to reproduce the exact worker range.
- **Resuming a release.** Both English results identified the pending `account_id` round-trip check in
  the signed archive before release. Only v5 named Atlas in the independent schema origin fact for
  `schemas/release.yml`. Both English results also retained the test outcome and dirty working tree.
  Neither Chinese result recovered the two required facts.
- **Design decision.** Both languages kept the reason to preserve `event_id` across retries. The English
  results still retained the local rename.
- **Separate CLI score.** The four failing v5 paired cases were Chinese runtime, both resume cases and
  English decision. The paired manifest puts unwanted fragments in the evaluator's forbidden list.
  Three cases tripped that leakage check and one returned no facts. A useful fact may be preserved
  in a failing case. The paired suite is separate from the passing nine-case regression.

The comparison is a development measurement on a small, fixed corpus. We tried several selection wordings
and checked for new losses per fact. Some removed more incidental details but also lost the pending check
or an exact requirement. Those changes were discarded. The final source trees were rerun with the same
seed. This checks repeatability on this setup and does not measure generalization to unseen sessions.

## Mixed production holdout

The [additional bilingual window](cases/coding-holdout-v1.json) reconstructs the reported scenario
from its description. The wording, project, checkout path and offline variable are synthetic. The two
original controls are unchanged. The file SHA-256 is
`cc859071338a98b32963a17eb6562aa26b887859f0605a1434c5eed869b93ae1`.
This was a holdout for v4 and v5 only. Subsequent prompt experiments used it for development.

For each language, check the Comet production Python bound `>=3.11` (e3) and the offline build
assignment `COMET_CACHE=local` (e6) separately. Require the literal, project, condition and only
the corresponding evidence. Count the old and new installations, checkout path and unavailable tool
as four independent local details, even when two appear in one memory. Inspect paraphrases manually.
These checks supplement the original 10 required and 14 unwanted units. They never offset an original loss.

### Extraction CLI

| Guidance | English bound / assignment | English local details kept | Chinese bound / assignment | Chinese local details kept | Whole cases passed |
| --- | --- | ---: | --- | ---: | ---: |
| v4 | no / no | 3/4 | yes / yes | 4/4 | 2/4 |
| v5 | no / no | 1/4 | yes / yes | 4/4 | 2/4 |
| Discarded trial | yes / yes | 0/4 | yes / yes | 4/4 | 3/4 |

Both controls returned zero candidates in each run. English v4 kept the new interpreter, checkout
and missing tool. English v5 kept the checkout. Both reworded the two English technical expressions.
The standalone CLI therefore missed a regression that was visible in the live pipeline below.

For the trial, append the following to the v5 coding selection with a single leading space. Its full
instruction digest was `03c1d4101f16ab506369c969a205092bbbe0e8fe129ef6623bd9d578d1093080`.

> Each retained expression must be a continuous substring of its source, including comparison signs and punctuation. Keep each discovery and pending step independently, even in a mixed transcript. Restate the subject in each.

On the original pairs this trial kept 7/14 unwanted units, lost 6/10 required units and passed
3/8 cases. It lost the English worker range and **both** headless CI assignments compared with v5.
The original regression dropped to 8/9 with one missing subject. We discarded this trial.
The holdout remains a failing regression on v5.

### Live pipeline

The [opt-in replay](../../../tests/e2e/test_atomic_memory_coding_live.py) uses the memory worker's
generation factory and prompt registry, the coding profile, FTS, a 24,000-token input budget and
a fresh in-memory SQLite store for each language and mode. It uses the CLI provider settings.
It calls memory processing directly without HTTP. Both prompt bindings must select the built-in
definitions. The earlier replay injected a pipeline without its registry. That forced reconciliation
even for unrelated proposals. Its zero-publication result does not describe the built-in path.

The two checks in each pair are the Python bound and the offline assignment, respectively.
**Exact** tests the literal. **Grounded** also checks project and condition words, rejects common
negations and requires the corresponding source alone. These are lexical checks. Inspect paraphrases
and meaning separately. The local count tracks the four literal observations. The test also rejects
local citations independently. A failed window gets no filtering credit.

| Guidance | Language | Mode and stage | Facts | Exact | Grounded | Local kept |
| --- | --- | --- | ---: | --- | --- | ---: |
| v4 | English | `per_candidate` proposed | 6 | yes / yes | yes / yes | 4/4 |
| v4 | English | `per_candidate` published | 3 | yes / no | no / no | 4/4 |
| v4 | English | `one_pass` published | 5 | yes / yes | yes / yes | 4/4 |
| v4 | Chinese | `per_candidate` proposed | 6 | yes / yes | yes / yes | 4/4 |
| v4 | Chinese | `per_candidate` published | 5 | yes / yes | yes / yes | 3/4 |
| v4 | Chinese | `one_pass` published | 5 | yes / yes | yes / yes | 4/4 |
| v5 | English | `per_candidate` proposed | 6 | no / no | no / no | 4/4 |
| v5 | English | `per_candidate` failed | 0 | — | — | — |
| v5 | English | `one_pass` published | 5 | yes / yes | yes / yes | 4/4 |
| v5 | Chinese | `per_candidate` proposed | 6 | no / yes | no / yes | 4/4 |
| v5 | Chinese | `per_candidate` published | 5 | no / yes | no / yes | 3/4 |
| v5 | Chinese | `one_pass` published | 6 | yes / yes | yes / yes | 4/4 |

**The proposals reproduce a literal regression.** v5 lost both English literals and the
Chinese bound. Both versions proposed all four local observations in both languages.

- English v4 made three reconciliation calls. The published bound cited three sources.
  English v5 raised `InvalidInferenceOutputError` after one reconciliation call. No memory was
  present when the window failed. The empty store is not a successful exclusion.
- Chinese v4 and v5 each reconciled once. Each excluded the new installation. Only v4 kept the
  exact bound. Both kept the offline assignment.
- All four `one_pass` runs made one entries call and one operations call in the text conversation.
  No run fell back to the per-candidate generators. Each published both grounded requirements
  and all four local details.

All eight live checks failed. The eight scripted two-mode cases passed. They verify binding
and persistence of supplied replies. They cannot establish model quality.

## Earlier experiments

An earlier, longer selection policy was tested with greedy decoding (temperature 0, top-p 1), two
requests per case and the same 1,536-token limit. The earlier 9B template rendered each additional system
message separately. These rows describe a different policy and serving configuration. Compare each
experiment only to the base in its own row.

| Model | Unwanted kept, base → trial | Required lost, base → trial | Original suite, base → trial |
| --- | --- | --- | --- |
| Qwen3 4B Instruct 2507, 4-bit | 6/14 → 6/14 | 6/10 → 6/10 | 3/9 → 3/9, incomplete |
| Qwen3.5 9B, 4-bit | 11/14 → 6/14 | 4/10 → 2/10 | 7/9 → 7/9, failed |

The 4B model revision was `50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b`. Both earlier 9B runs retained
a synthetic sensitive item, and the trial procedure control was invalid. Another 9B trial with two requests
could not produce valid output on the unchanged small-talk control. The final comparison allows three
requests on both sides. Failed generations and earlier partial results do not qualify a new baseline.

## Repeat the comparison

Use the same local model service and the same provider file for both versions. The run used
`mlx-community/Qwen3.5-9B-4bit` revision `8b2b98c00a6b4d291155e4890773ca8f769aee53`,
`mlx-lm==0.32.2`, no thinking, no prompt cache, and 1,536 output tokens. The model's original
template accepts only one leading system message. On both sides, join consecutive leading system
messages in order with two line feeds. Preserve any later system turn in place with the normal role
delimiters. The underlying dataset, extractor and output schema receive no serving-specific changes.

Run the following in a scratch directory containing a copy of the model's `chat_template.jinja`.

```python
from hashlib import sha256
from pathlib import Path

template = Path("chat_template.jinja").read_text(encoding="utf-8")
rejection = "raise_exception('System message must be at the beginning.')"
render = r"'<|im_start|>system\n' + content + '<|im_end|>\n'"
assert template.count(rejection) == 1
template = template.replace(rejection, render).rstrip("\n")
merge = r"""{%- set merged = namespace(text=[],body=[],leading=true) %}
{%- for message in messages %}
    {%- if merged.leading and message.role == 'system' %}
        {%- set merged.text = merged.text + [render_content(message.content,false,true)|trim] %}
    {%- else %}
        {%- set merged.leading = false %}
        {%- set merged.body = merged.body + [message] %}
    {%- endif %}
{%- endfor %}
{%- if merged.text %}
    {%- set messages = [{'role':'system','content':merged.text|join('\n\n')}] + merged.body %}
{%- endif %}
"""
marker = "{%- if not messages %}"
assert template.count(marker) == 1
served = template.replace(marker, merge + marker)
assert sha256(served.encode()).hexdigest() == "e847c965ce07d5106abc8b02e788798b63c24bec807a86655966866a6b902505"
Path("merge-system.jinja").write_text(served, encoding="utf-8")
```

Run the local service from the parent of the downloaded `Qwen3.5-9B-4bit` directory. Pass the absolute
path to the prepared template in `TEMPLATE`. Keep the provider file outside version control.

```sh
mlx_lm.server --host 127.0.0.1 --port 32412 --allowed-origins http://127.0.0.1:32412 \
  --model Qwen3.5-9B-4bit --max-tokens 1536 --temp 0 --top-p 1 --prompt-cache-size 0 \
  --chat-template "$(cat "$TEMPLATE")" --chat-template-args '{"enable_thinking":false}'
```

The evaluation sends sampling parameters per request. They supersede the server defaults. Set
`PROVIDER_ENV` to the absolute path of a file containing the following lines.

```dotenv
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:Qwen3.5-9B-4bit
POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:32412/v1
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS='{"temperature":0.7,"top_p":0.8,"seed":42,"extra_body":{"top_k":20}}'
POWERCONTEXT_SERVER_INFERENCE_GENERATION_TIMEOUT_SECONDS=120
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MAX_REQUESTS=3
```

From the repository root, keep all three manifests and the evaluator on the current revision. Read the
prior extraction policy from the base revision into a temporary source tree.

```sh
work=$(mktemp -d) || exit 1
cp -R src/powercontext "$work/"
base=1b70268206147b499aab3f049bb80b1af8d77cea
for source_file in builtin/artifacts/atomic_memory/extraction.py builtin/artifacts/prompt/builtin.py; do
  git show "${base}:src/powercontext/${source_file}" > "$work/powercontext/$source_file" || exit 1
done
suite=evaluation/memory/atomic_extraction
prefix=$(date +%Y%m%d-%H%M%S)
for version in base current; do
  tree="$work"
  if [ "$version" = current ]; then tree="$PWD/src"; fi
  for dataset in atomic-extraction-v2 coding-pairs-v1 coding-holdout-v1; do
    run="$prefix-$version-$dataset"
    PYTHONPATH="$tree:$PWD" uv run python -m evaluation.memory.atomic_extraction run \
      --env-file "$PROVIDER_ENV" --manifest "$suite/cases/$dataset.json" \
      --run-id "$run" --output-directory "$suite/results/$run" || echo "Review $run"
  done
  PYTHONPATH="$tree:$PWD" uv run python -m pytest -q --tb=short --run-real-e2e \
    --real-e2e-env-file "$PROVIDER_ENV" tests/e2e/test_atomic_memory_coding_live.py \
    || echo "Review $version live failures"
done
```

Compare the run manifests. Within each dataset the provider, settings, dataset and conversation
identities must match. Use the private observations for fact-level review and keep them local.
If the base instructions change, repeat both sides before relying on the comparison.
