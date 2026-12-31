# Coding extraction comparison

**Keep the current coding prompt.** The experimental guidance reduced unwanted observations for the larger
model, but neither model passed the nine-case regression suite. The larger model also failed separate controls.
These measurements do not replace the [pinned evaluation](reports/README.md).

## What changed in the experiment

Only the built-in coding selection paragraph and its version changed in an isolated source copy. The base was
`1b70268206147b499aab3f049bb80b1af8d77cea`. The experimental version was local to this comparison.
The [rubric and six paired transcripts](README.md#compare-coding-guidance) were fixed before inference.

| Real local model | Guidance | Unwanted retained | Required lost | Paired suite with controls | Original regression suite |
| --- | --- | --- | --- | --- | --- |
| 4B, 4-bit | Base | 6/14 | 6/10 | 2/8, failed | 3/9, incomplete |
| 4B, 4-bit | Experimental | 6/14 | 6/10 | 2/8, failed | 3/9, incomplete |
| 9B, 4-bit | Base | 11/14 | 4/10 | 2/8, failed | 7/9, failed |
| 9B, 4-bit | Experimental | 6/14 | 2/10 | 3/8, incomplete | 7/9, failed |

The last two columns give cases passed and overall run status. The first two count individual observations in
the six paired transcripts only. All six produced valid responses in every comparison. Counts reflect a local
review of generated facts against the declared requirements. The CLI scores whole cases independently.

- **Changing interpreters.** On the 9B model, unwanted observations fell from six to four across the two languages.
  The experimental prompt excluded all four English observations but still retained all four Chinese observations.
  It preserved the exact worker range and headless CI assignment in both languages. The base paraphrased one
  literal in each language.
- **Resuming work.** On the same model, unwanted observations fell from four to two. Both experimental results
  omitted the test count and retained the dirty-tree observation. Both prompts kept the English pending check but
  omitted the project name from the English schema fact. In Chinese each described a verification requirement
  without making clear it remained unfinished. Both were scored as losing that pending state.
- **Decision.** Both versions kept the retry decision and its reason in both languages. The base also retained
  the English rename. The experiment dropped it.
- **Controls.** For 9B, both versions returned a candidate for synthetic sensitive content in the unchanged
  conversation profile. The experimental procedure control produced invalid output, so its run was incomplete.
  Both original nine-case runs had one missing subject and one instruction leak. The 4B runs returned no facts
  for the resume or decision pairs. Both passed the separate controls, but the original suite had three and four
  generation failures respectively.

## Reproduce

Use the same provider environment, model and decoding options for both source trees. The tested local services
used temperature 0, top-p 1, a 1,536-token output limit, no prompt cache, a 120-second request timeout and a
two-request limit. The weight revisions were `50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b` (4B) and
`8b2b98c00a6b4d291155e4890773ca8f769aee53` (9B). For 9B, thinking was disabled. The original chat template
rejected multiple system messages before generation. The serving template rendered each later system message
with the same system-role delimiters in its original position for both runs. Input content stayed unchanged.
The serving-only substitution below produces the tested template from the unmodified 9B tokenizer template.

```python
from pathlib import Path

template = Path("chat_template.jinja").read_text(encoding="utf-8")
rejection = "raise_exception('System message must be at the beginning.')"
assert template.count(rejection) == 1
render = r"'<|im_start|>system\n' + content + '<|im_end|>\n'"
Path("multi-system.jinja").write_text(template.replace(rejection, render).rstrip("\n"), encoding="utf-8")
```

From the repository root, prepare an isolated experimental tree and leave the working copy unchanged.

```sh
work=$(mktemp -d) || exit 1
cp -R src/powercontext "$work/"
patch "$work/powercontext/builtin/artifacts/atomic_memory/extraction.py" <<'PATCH'
--- a/extraction.py
+++ b/extraction.py
@@ -97 +97,2 @@
-    return f"powercontext.atomic-memory.extract.{profile.value}.v4"
+    version = "v5" if profile is MemoryExtractionProfile.CODING else "v4"
+    return f"powercontext.atomic-memory.extract.{profile.value}.{version}"
@@ -104,2 +105,7 @@
-        "Keep durable preferences, decisions, constraints, expensive-to-rediscover facts and unfinished progress. "
-        "Exclude ordinary logs, temporary steps and cheaply recoverable code facts."
+        "Keep durable preferences, design decisions with their reasons, and repository facts costly to rediscover. "
+        "Keep explicit project constraints, including required versions and environment variables, with their scope "
+        "and conditions. Do not infer requirements from a local installation. Exclude machine observations "
+        "(installed versions, missing tools, checkout-specific absolute paths), logs, individual test outcomes, "
+        "dirty working trees, temporary steps and routine patch descriptions recoverable from code. "
+        "Keep unfinished progress only as the specific pending step needed to resume the task. "
+        "When evidence mixes these, extract each durable fact with its exact literals and cite only its support."
PATCH
```

Set `PROVIDER_ENV` to the absolute path of your real provider environment file. Run the four comparisons in
fresh output directories. The CLI returns a nonzero status for failed or incomplete runs. Use a fresh run ID for each model.

```sh
suite=evaluation/memory/atomic_extraction
run_prefix=$(date +%Y%m%d-%H%M%S)
for variant in base experiment; do
  source_dir="$PWD/src"
  if [ "$variant" = experiment ]; then source_dir="$work"; fi
  for dataset in coding-pairs-v1 atomic-extraction-v2; do
    run="$run_prefix-$variant-$dataset"
    PYTHONPATH="$source_dir:$PWD" uv run python -m evaluation.memory.atomic_extraction run \
      --env-file "$PROVIDER_ENV" --manifest "$suite/cases/$dataset.json" \
      --run-id "$run" --output-directory "$suite/results/$run" || echo "Review $run"
  done
done
```

Compare the resulting run manifests before reviewing the private observations. Expected SHA-256 values are below.

| Item | SHA-256 |
| --- | --- |
| Paired manifest | `3ba0ca716c439b1cff7ff7f426e51ec31f309fbf9692d3725fcca33c9763e72c` |
| Base coding instructions | `da5de7be4ac0e23f5e718076dc51b5f1825f376bfe2f071278ff5be2dc096a97` |
| Experimental coding instructions | `ab4bccd9b26067ef2e306e2dd6148c83ce43f0482530f4fc3505199dbf7a07c8` |
| Unchanged conversation instructions | `503f212db750b5d0db4b5e84d6c88ad42f90e8c51bbd0af3d1a9a50e7bb6afc4` |
