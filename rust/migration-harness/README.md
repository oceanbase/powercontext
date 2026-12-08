# Migration harness (`PC-RUST-2737`)

Reusable, versioned behavioural replay for one PowerContext migration unit: record the **Python
reference** through real public entry points, store observations losslessly, then replay them against
a candidate (a built native component or any alternative implementation) and fail on any difference.

This directory is a test/verification facility only. It does not change production algorithms, does
not switch a default backend, and does not add a production dependency.

Scope of this stage: **harness facility + isolated self-tests**. Product replay against a built native
component is `BLOCKED` until the lexical PR (#2735) is merged into `master`; see "Status" below.

## Layout

| Path | Role |
|---|---|
| `codec.py` | Lossless, LF-delimited record codec (closed type set, exact types, explicit rejection) |
| `recorder.py` | Records reference observations + source/dependency/environment identity |
| `replay.py` | Resolves and executes candidate callables, validates expectations, and compares observations |
| `negative_controls.py` | Proves the comparator fails for the right reason (4 controls, disposable copies) |
| `snapshot.py` | Records repository state and toolchain identity for delivery evidence |
| `fixtures/corpus.json` | Fixed synthetic corpus, 20 cases, public text only |
| `tests/test_harness.py` | Codec, provenance, candidate identity, comparator, negative-control and CLI tests |
| `tests/test_snapshot.py` | Snapshot determinism, path and untracked-file tests |

## Commands

All commands run from the repository root. `python -m venv .venv` + `uv pip install -e ".[builtin]" pytest`
gives a reference environment; `.venv/` is git-ignored.

1. Record the Python reference (happens **before** any import substitution):

```bash
python rust/migration-harness/recorder.py \
  --corpus rust/migration-harness/fixtures/corpus.json \
  --output rust/migration-harness/evidence/reference-3.11.ndjson
```

2. Replay against the candidate (the module that is actually imported answers the calls):

```bash
python rust/migration-harness/replay.py \
  --records rust/migration-harness/evidence/reference-3.11.ndjson \
  --manifest rust/migration-harness/evidence/reference-3.11.manifest.json \
  --output rust/migration-harness/evidence/replay-3.11.json
```

Without `--selector`, replay requests all three known selectors. For a partial recording, pass the same
`--selector` values used during recording. Exit codes: `0` a complete passing comparison, `1` at least
one mismatch or missing requested coverage, `2` nothing comparable (empty records, an empty selector
set passed to `replay()`, or zero comparisons). A missing/unknown/duplicate selector, malformed
recording, provenance mismatch or candidate-resolution failure aborts before a verdict and must never
be treated as a pass.

3. Negative controls on disposable copies:

```bash
python rust/migration-harness/negative_controls.py \
  --records rust/migration-harness/evidence/reference-3.11.ndjson \
  --manifest rust/migration-harness/evidence/reference-3.11.manifest.json \
  --output rust/migration-harness/evidence/negative-3.11.json \
  --temp-root /tmp/pc2737-negative
```

4. Delivery snapshot (the output path is excluded from the tree it describes, so the manifest stays
   self-consistent when it is written inside the repository):

```bash
python rust/migration-harness/snapshot.py \
  --output rust/migration-harness/evidence/snapshot.json
```

5. Harness self-tests (no native build required):

```bash
python -m pytest rust/migration-harness/tests -q
```

`make test` and `make unit-test` also invoke `make migration-harness-test`, which runs this suite in
its own pytest process. It must remain separate from the root `testpaths`: `test_harness.py` has the
same basename as a root evaluation test, and collecting both in one process causes an import-file
mismatch. The target clears `PYTEST_ADDOPTS` because options registered by the root `tests/conftest.py`
are not available to this isolated suite. `.github/ci-paths.toml` maps `rust/migration-harness/**` to
the `tests` suite, so changes here select the repository's unit-test job. This describes the CI wiring;
it is not evidence that a remote GitHub Actions run has completed.

## Record format

One JSON object per line, `schema = powercontext.migration-harness.v1`. Values are tagged
(`$t`/`$v`), not inferred:

- `str` → codepoint array, so an explicit surrogate pair stays distinct from the real scalar
  (`"A\ud83d\ude00B"` vs `"A\U0001F600B"` cannot collide).
- `bool` before `int`; `int` as a decimal string (arbitrary precision). Integer conversion uses
  bounded nine-digit chunks and does not depend on Python's process-wide decimal digit limit.
- `float` keeps `-0.0`, `nan`, `inf`; `bytes` as hex; `tuple` vs `list` distinct; `None` explicit.
- structured exception → `{module, qualname, args}`; the failure identity is compared, not a message
  string.
- Only the exact built-in types above are accepted. `str`, `int`, `list` and other subclasses raise
  `UnsupportedType` rather than silently losing their distinct type when decoded. Anything outside the
  closed type set is rejected; there is no `repr` fallback.

A corpus case carries either `input` (plain text) or `codepoints` (an explicit code point list).
`codepoints` is required wherever `json.loads` would fold the input: JSON text cannot express an
explicit UTF-16 surrogate pair, because `json.loads` combines the two escapes into one scalar. The
six surrogate fixtures are therefore written as `codepoints`, and the recorded `input` preserves the
distinction (`[65, 55357, 56832, 66]` vs `[65, 128512, 66]`).

Lines are split on `\n` **only** — a record containing U+0085/U+2028/U+2029 is never cut by a
`splitlines()`-style reader. Unknown `$t`, extra fields and malformed payloads are rejected. Every
recorded return value and exception payload is recursively decoded and canonicalised through the same
closed codec before any candidate call. Equal Python values with different tags or types, such as
`112` and `112.0`, cannot compare as equal.

## Provenance and candidate identity

Every recorded case carries six reference bindings: `python`, `unicode`, `source_sha256`,
`corpus_sha256`, `dependencies_sha256` and `manifest_sha256`. The manifest records the CPython build,
Unicode database version, corpus bytes/count/hash, Jieba dictionary identity, resolved dependency
versions and hashes, source tree fingerprint, selected entry points and record count. Replay validates
the complete manifest and requires every record's fingerprint fields to be present, known and equal
to that manifest. Exchanging corpora, dependency sets or whole manifests is therefore rejected before
comparison, even when record counts and the interpreter match.

Recording verifies reference provenance, not just the file suffix: the imported module must be the
packaged `powercontext/builtin/artifacts/search.py` and every selected callable must be defined in that
file. A `.py` candidate substituted under the reference module name is rejected.

Replay resolves each requested name again from the live `REFERENCE_MODULE`; it does not execute the
cached functions in `recorder.SELECTORS`, which are used by recording. The reported candidate identity
is derived from the exact callables that will be executed, including module, qualified name, defining
file/code location, loader, suffix and native status. Missing or non-callable selectors and selected
callables with mixed implementation identities fail closed.

The selector set is closed to `analyze_text`, `analyze_text_with_spans` and
`lexical_terms_with_spans`; empty, duplicate and unknown selections are rejected. A replay is `PASS`
only when every requested observation was actually compared. A selected selector that is absent from a
case is a coverage failure (`FAIL` with `summary.reason`), never a skip. Zero comparisons are `FAIL`
with `compared = 0` and exit `2` on the CLI.

## Status (this tree)

| Item | State |
|---|---|
| Codec, provenance, candidate identity, framing, rejection and CLI tests | `PASS` (72 harness tests) |
| Reference recording, 20 cases × 3 selectors | `PASS` on CPython 3.11.14 / UCD 14.0.0 |
| Reference replay (Python candidate) | `PASS`, 60/60 compared, 0 uncompared, 0 skipped |
| Negative controls (wrong value / mispaired records / wrong type / missing native) | `PASS`, delivered files unchanged |
| Standalone CLI probes | `PASS`: exit `0` pass, `1` mismatch/partial coverage, `2` empty/zero comparisons |
| **Real product replay against built native** | `BLOCKED` — depends on #2735 being merged; no native module is built or loaded here, so `R/F/E = N/A` |
| Performance / product speed-up | `N/A` (harness cost only, no product claim) |

The native figure is intentionally not guessed: without a built native component every call is
answered by the Python reference, which the replay result records as `candidate.native = false`.
