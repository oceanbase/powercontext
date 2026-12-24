# Topic evidence-content evaluation

This suite evaluates [#3428](https://github.com/oceanbase/powercontext/issues/3428): generated Topics should preserve
supplied facts, constraints, negations and uncertainty without describing what the evidence lacks.

The issue branch is synchronized with master `8ce80944f`; new-base regression results and evidence-equivalence
checks are recorded in `runs/acceptance-20261224/sync-validation.json`. The original generation base remains
explicit in its immutable manifests.

The [measured acceptance report](runs/acceptance-20261224/README.md) contains newly collected results for this branch.
It does not substitute inaccessible historical outputs. Every original observation and model judgment is retained;
explicit, hash-bound adjudication records correct judge errors without modifying inputs or outputs.

## Run and reproduce

From the repository root, using its configured Python test environment and `DEEPSEEK_API_KEY` in the environment:

```bash
PYTHONPATH=src:. python -m evaluation.memory.topic_evidence.run /persistent/path/topic-evidence-run
PYTHONPATH=src:. python -m evaluation.memory.topic_evidence.review /persistent/path/topic-evidence-run
PYTHONPATH=src:. python -m evaluation.memory.topic_evidence.report /persistent/path/topic-evidence-run
```

Output directories must be new. All results are written there; existing runs are never overwritten by generation
or review. Reporting makes no provider requests and overwrites summary.json with an explicit failure if evidence
validation fails. Use a durable directory. Repeated failed runs must remain separate rather than be silently
replaced, pooled or used to select only successful trials.

`cases.json` freezes ten development and twelve independently prepared Chinese/English windows. `run.py` uses the
frozen `baseline-v3.json`, extracted and verified against all seven v3 prompt constants at Git commit
`f5913309b69f0ca17f84c6cee75d658650a4b465`, which contains #3349, and
compares them with current built-in v4 instructions using identical typed contracts and settings. It injects live
model generators into the production TopicMemoryProcessor, publishes to fresh SQLite storage and reads exact
revisions/cursors back. Only storage, synthetic Note Source adapters and assignment fixtures are reused from tests;
there are no scripted model replies. No historical Topics, host capture, role-aware Session Sources, embeddings,
restart or OS-spawned live-worker acceptance are claimed.

Each window runs three times per arm. Model ID is deepseek-flash; temperature 0.7, thinking disabled, 2,048 maximum
output tokens, 90 seconds, at most two requests per stage generation and concurrency two. Arms alternate by
case/trial. Provider weights are not immutable. `baseline.py` pins the reference bytes with a fixed SHA-256 and
supplies the same reference to generation and reporting, without fetching Git history or calling a provider.
Git attributes keep the frozen reference in LF form, including checkouts with automatic CRLF conversion. Reports
compare the full baseline stage/version/text object and its declared base to this reference; matching self-declared hashes or a v3 name alone are insufficient.
Manifests pin controls and case/prompt hashes; observations record
all successful stage outputs and usage, final bodies, cursor positions, and failed-window classes if any.

`review.py` anonymously judges persisted final bodies with the same model at temperature zero, at most two requests
and 2,048 output tokens. It records failures rather than dropping them and hashes its exact input observations.
`report.py` rejects incomplete/duplicate/failed windows, unadvanced cursors, unmatched controls, missing/duplicate/
malformed/stale judgments, mismatches with current built-in prompt definitions, and stale or malformed adjudication. The gate requires commentary to decrease, no newly lost concept,
no missing updated required concept, no unsupported updated claim, and empty updated request-only results.

Model scores require inspection. Optional adjudication.json changes only derived judgments and must contain the
original score, literal source/output quotes, reason and exact input hashes. Report both raw and adjudicated scores;
never silently adjust the required concepts or erase a failure. The sample record explicitly identifies the coding
agent as reviewer rather than claiming independent human annotation.

Product code remains a prompt-only change: no new inference stage, text filter, storage migration or API behavior.
The original no-durable-addition-or-correction NOOP rule is preserved, including for repeated historical facts.
The shared content rule applies across stages; request-only empty-output guidance stays in Probe/Global/Evolve.
