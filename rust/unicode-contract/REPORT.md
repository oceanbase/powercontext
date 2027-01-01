# Python / Unicode compatibility for native text boundaries

Contract: `PC-RUST-2739` / `2026-11-22.1`. Owner: DoubleCore. Parent: #2736.

- Snapshot ID: `1751255699029bfc227cdcbc4b4587d33071a9144935d8ab1ddc5f91b01b5083`; manifest: [`evidence/snapshot.json`](evidence/snapshot.json).

This is a **read-only research deliverable**. It does not change production code, does not
select a production strategy, and does not claim native coverage.

## What was actually executed

| Interpreter | UCD | Real CPython run | Fixtures | Existing tests | Generator (disposable copy) | Negative controls |
|---|---|---|---|---|---|---|
| CPython 3.11.14 | 14.0.0 | PASS | 26 | 13 passed | PASS | PASS |
| CPython 3.12.16 | 15.0.0 | PASS | 26 | 13 passed | PASS | PASS |
| CPython 3.13.3 | 15.1.0 | PASS | 26 | 13 passed | PASS | PASS |
| CPython 3.14.10 | 16.0.0 | PASS | 26 | 13 passed | PASS | PASS |

Native/Rust execution: **NOT_RUN** for every cell (no Rust extension is built or loaded by this
task; R/F/E are therefore `N/A`, not `0`).

## Reproduce

```bash
# 1. four real interpreters + locked dependencies + full matrix; ~1 min after sync
#    (3.14 was installed with `uv python install 3.14` for this run; it was not available when the
#     first version of this report was written)
export PYTHONDONTWRITEBYTECODE=1
python rust/unicode-contract/probes/run_matrix.py \
  --python "3.11=C:/Users/AORUS/AppData/Roaming/uv/python/cpython-3.11-windows-x86_64-none/python.exe" \
  --python "3.12=C:/Users/AORUS/AppData/Roaming/uv/python/cpython-3.12-windows-x86_64-none/python.exe" \
  --python "3.13=C:/Python313/python.exe" \
  --python "3.14=C:/Users/AORUS/AppData/Roaming/uv/python/cpython-3.14-windows-x86_64-none/python.exe" \
  --temp-root "$LOCALAPPDATA/Temp/pc2739-matrix" \
  --output rust/unicode-contract/evidence/matrix.json

# 2. single-interpreter recording / replay check
python rust/unicode-contract/probes/contract_probe.py \
  --fixtures rust/unicode-contract/fixtures/cases.json \
  --output rust/unicode-contract/evidence/cpython-3.13.json
python rust/unicode-contract/probes/contract_probe.py \
  --fixtures rust/unicode-contract/fixtures/cases.json \
  --output rust/unicode-contract/evidence/cpython-3.13-replay.json \
  --check rust/unicode-contract/evidence/cpython-3.13.json

# 3. red test: mutate a recorded surrogate-pair observation and poison a UCD expectation, in
#    disposable copies only. The pair case rewrites `observations.spans.normalized.value.codepoints`
#    (not the input metadata) so the comparator must fail on the observation path, which is what a
#    silently-merging implementation would actually produce.
python rust/unicode-contract/probes/negative_controls.py \
  --fixtures rust/unicode-contract/fixtures/cases.json \
  --reference rust/unicode-contract/evidence/cpython-3.13.json \
  --output rust/unicode-contract/evidence/negative-3.13.json \
  --temp-root "$LOCALAPPDATA/Temp/pc2739-matrix"
```

Evidence written to `rust/unicode-contract/evidence/`:
`matrix.json`, `cpython-{3.11,3.12,3.13,3.14}.json`, `cpython-3.14-replay.json`,
`generator-{3.11,3.12,3.13,3.14}.json`, `negative-{3.11,3.12,3.13,3.14}.json`,
`candidate-inventory.json`, `public-metadata.json`, `snapshot.json`.

## Result: where versions actually diverge

26 lossless fixtures, executed against the real `search.analyze_text`,
`search.lexical_terms_with_spans`, `analyze_text_with_spans`, `chunk_topic_memory_detail` and
`prepare_topic_memory_projection` entries. All 26 cases behave identically on 3.12 and 3.13; UCD 16 (3.14) keeps that 24-case core and differs on the two UCD-16 fixtures described below.
**Exactly one case differs on 3.11**, and it is a genuine UCD assignment gap:

| Fixture | Input | 3.11 (UCD 14.0.0) | 3.12 / 3.13 (UCD 15.0/15.1) |
|---|---|---|---|
| `ucd_1e4ec_combining` | `a` + U+1E4EC + U+0300 + `b` | U+1E4EC is `Cn` / unassigned, `combining=0`, NFC keeps 4 codepoints; `analyze_text` → `pcu61 pcu62` | U+1E4EC is `Mn` "NAG MUNDARI SIGN MUHOR", `combining=232`, NFC **composes** the mark cluster → `à` + U+1E4EC + `b`; `analyze_text` → `pcuc3a0 pcu62` |

That is the concrete failure mode a native port must not paper over: a table generated from one
UCD applied under another interpreter silently changes normalization, term boundaries and
therefore the caller's codepoint spans.

Everything else is version-stable, including the cases most likely to break a Rust rewrite:

- `nfc_j_caron` / `decomposed_j_caron`: NFC-then-casefold unifies U+01F0 and `j`+U+030C.
- `capital_i_with_dot`: `İ` → `i` + U+0307 (casefold expansion, not 1:1).
- `sharp_s` / `capital_sharp_s`: `ß` and `ẞ` both → `ss` (length-changing casefold).
- `non_ascii_numbers`, `han_and_extensions`, `apostrophes`, `non_ascii_whitespace`: `re` `\w`/`\d`/`\s`
  and Jieba run boundaries agree on all three versions.
- `explicit_surrogate_pair` (`A`+U+D83D+U+DE00+`B`) vs `real_scalar_emoji` (U+1F600, same
  context) vs `pair_only` / `scalar_only` (bare): **the explicit pair is never merged with the real
  scalar**, but the observable difference is boundary-specific, not universal:
  - Codepoint counts differ (4 vs 3) and `utf-8 strict` raises while `utf-8 surrogatepass`
    succeeds (`61eda0bdedb88062` for the pair vs `f09f9880` for the scalar); NFC/casefold preserves
    both forms unchanged.
  - `analyze_text` is **identical** for both forms — `pcu61 pcu62` with context and an empty string
    when bare — so a contract keyed on `analyze_text` cannot tell them apart.
  - The distinction shows up in term offsets: `analyze_text_with_spans` and
    `lexical_terms_with_spans` report `b` at `(3,4)` for the pair and `(2,3)` for the scalar.
  - Chunking diverges in outcome: the pair raises `ValidationError (string_unicode)` while the
    scalar is accepted as one chunk.
- `lone_high_surrogate` / `lone_low_surrogate`: `analyze_text` returns a result for the string but
  chunking raises `ValidationError` (`string_unicode`) — raw string handling and the validated
  chunk boundary are different contracts and must be recorded separately.
- `crlf_emoji_combining`: CRLF and combining marks keep exact codepoint offsets; the UTF-8 byte
  column is derived separately with `surrogatepass`.

`None` / `0` / `False` reach `prepare_topic_memory_projection` as `AttributeError`
(`'NoneType' object has no attribute 'detail'` etc.), and the default-argument call is byte-identical
to the explicit `topic_embedding=None, chunk_embeddings=(), embedding_profile=None` call.

- UCD 16 (CPython 3.14.10) adds **two more divergences** that 3.12/3.13 cannot show, both already
  represented in the fixed fixture set. Neither is a span-only difference: the normalized text
  itself changes, so `analyze_text` changes too.
  - `ucd16_cyrillic_tje` / `A`+U+1C89+`B`: U+1C89 (`CYRILLIC CAPITAL LETTER TJE`) is unassigned
    before UCD 16 and `Lu` from 16.0. Casefold of the newly assigned capital yields U+1C8A
    (`CYRILLIC SMALL LETTER TJE`), so the normalized text goes from `A U+1C89 B` to `a U+1C8A b`
    and `analyze_text` changes from `pcu61 pcu62` to `pcu61e1b28a62`.
  - `ucd_105d2_combining` / `A`+U+105D2+U+0307+`B`: U+105D2 is `TODHRI LETTER I` (`Lo`) from UCD 16
    and now participates in canonical composition, absorbing the following COMBINING DOT ABOVE
    (U+0307, `Mn`/`ccc=230`) into U+105C9. At 3.13 the codepoint is unassigned, so NFC keeps
    `A U+105D2 U+0307 B`; at 3.14 it becomes `a U+105C9 b`. `analyze_text` changes from
    `pcu61 pcu62` to `pcu61f090978962`, and the `character_properties` row for U+105D2
    (`category`, `name`, `casefold`, `nfc`) differs as well.

  This is the same failure mode as the 3.11 row, now shown on a *newer* UCD: a table generated from
  one UCD silently changes normalization and therefore term boundaries, `analyze_text` output and
  codepoint spans under another.

## Fixed candidate (#2735) table inventory — read-only

`a774fd0b8b2ac1729f5dd9121c34e968dd980905`, 4 tables, 337,951 bytes total:

| Table | Bytes | casefold entries | word ranges | assigned ranges | U+1E4EC assigned | U+105D2 assigned |
|---|---|---|---|---|---|---|
| unicode14.json | 83,210 | 1530 | 734 | 698 | false | false |
| unicode15.json | 84,112 | 1530 | 748 | 707 | true | false |
| unicode15_1.json | 84,154 | 1530 | 749 | 707 | true | false |
| unicode16.json | 86,475 | 1557 | 771 | 731 | true | true |

The generator `scripts/generate_lexical_unicode.py` (2,025 B,
`36e6dc3777c3fddaf7beb8bbce3fcb99d305e497bae400196ccaeb8c9cc0770f`) regenerated each table in a
disposable copy: semantic JSON match **True**, LF-normalized bytes match **True**, raw bytes match
**False** (Windows CRLF vs Git LF blobs) for all three interpreters. Generator blob unchanged after
every run. One-sample wall time: 0.236 s / 0.246 s / 0.207 s.

Cost note: the four tables are 337 KB and regenerate in ~0.2 s, so per-interpreter generation is
cheap. The expensive part is the *proof* obligation, not the artifact.

## Options for the maintainers (not selected here)

1. **Per-interpreter generated table** — cheapest to produce (0.2 s), exact per-interpreter match,
   but multiplies artifacts by supported interpreter count and needs a runtime UCD→table selector.
2. **Single multi-version table set with an explicit selector** — one build, explicit version pin;
   requires the selector to be observable (logged) or the same silent mismatch reappears.
3. **Restrict the supported UCD range** — declare a minimum UCD and reject interpreters below it
   at import; simplest correctness story, rejects some otherwise-working interpreters.

Whichever is chosen, the unknown-UCD policy must be explicit: the evidence above shows that
treating an unassigned codepoint as "ordinary character" is not stable across versions.

## Review-repair validation ledger

All commands below ran locally in this worktree on Windows x64. `evidence/matrix.json` preserves each
matrix command's actual argv, cwd, exit code, stdout, stderr, duration and requested interpreter;
it does not represent CI execution.

| Validation | Command and selection | Exit code | Actual result |
|---|---|---:|---|
| Four-interpreter matrix | `run_matrix.py` with the four existing interpreter paths above and absolute `--temp-root C:/Users/AORUS/work/oss-camp/wt-pwctx2769-1204/.powercontext/pc2739-matrix` | 0 | 33 commands, `unexpected_nonzero=0`, `native=NOT_RUN` |
| Existing focused tests | `tests/builtin/artifacts/test_text_search_admission.py` and `tests/builtin/artifacts/topic_memory/test_chunking.py`, once per matrix interpreter | 0 each | 13 passed per interpreter; no skips reported |
| Probe regressions | `.powercontext\pc2739-matrix\env-314\Scripts\python.exe -B -m pytest rust/unicode-contract/tests -q` | 0 | 12 passed, including the real contaminated-baseline entry point, exact mismatch paths, JSON byte formatting and snapshot tamper checks |
| Required type checker | `uv run --locked ty check rust/unicode-contract` (ty 0.0.56) | 0 | `All checks passed!` |
| Ruff lint | `...env-314\Scripts\python.exe -B -m ruff check --no-cache --no-fix rust/unicode-contract/probes rust/unicode-contract/tests` (Ruff 0.15.20) | 0 | `All checks passed!` |
| Ruff format | The same interpreter with `-m ruff format --check rust/unicode-contract/probes rust/unicode-contract/tests` | 0 | 10 files already formatted |
| JSON pre-commit hook | `uv run --locked prek run pretty-format-json --all-files` | 0 | Passed; the focused byte test additionally compares every task JSON against `json.dumps(document, indent=2, ensure_ascii=False) + "\n"` |
| Snapshot lifecycle | `...env-314\Scripts\python.exe -B rust\unicode-contract\probes\snapshot.py generate`, then `bind`, `seal`, `verify` | 0 each | Canonical ID generated, report/evidence bound, delivery sealed and verified; 34 input identities and 21 delivery files. The actual `delivery_sha256` and final Git-state record are in `evidence/snapshot.json` |
| Whitespace check | `git diff --check` | 0 | No whitespace errors; Git emitted working-tree LF-to-CRLF conversion warnings |

The unchanged-reference and exact-target requirements are exercised both by unit-level path cases and
by real temporary copies. Each final `negative-3.1{1,2,3,4}.json` records baseline exit 0, the
dynamically located `pair_only` and U+105D2 cases, nonzero mutations at exactly their expected
paths, and unchanged fixture/reference before/after identities. The poisoned-baseline regression
adds a codepoint to `cases[0].observations.analyze_text.value.codepoints`; the unchanged reference
fails at that unrelated path, both controls remain `NOT_RUN`, and the result is `FAIL`.

Full local preflight was also run with `uv run --locked prek run -a`, exiting **1** for unrelated
Windows-checkout conditions rather than the repaired probes. The JSON, YAML, TOML, merge-conflict,
case-conflict and trailing-whitespace hooks passed. `end-of-file-fixer` added newlines to eight
`deploy/observability/*` files that are Git symlink entries checked out as Windows placeholders;
those eight hook-induced edits were restored byte-for-byte to their `HEAD` blob contents. Ruff and
`ty` then parsed the placeholder text as Python and reported errors. The full `ty` run found 93
diagnostics, principally unavailable Unix-only APIs on Windows plus those placeholder parse
errors; none referenced `rust/unicode-contract`. Thus the task-scoped `ty` result above passes, but
the repository-wide Windows preflight is not claimed as passing.

License Eye v0.9.0 was run through
`go run github.com/apache/skywalking-eyes/cmd/license-eye@v0.9.0 -c .licenserc.yaml header check`
with Go caches under `.powercontext`; it exited **1**. It checked 4,076 files: 2,902 valid, 1,170
ignored and four invalid. The only invalid files were the unrelated `deploy/observability`
placeholders `compose.yaml`, `loki.yaml`, `stats-proxy.py` and `tempo.yaml`. Neither
`probes/pyver.py` nor any other task file was listed as invalid; `pyver.py` carries the repository
Apache-2.0 header.

Two local invocation mistakes were corrected before the final matrix: literal quote characters
preserved by the non-PowerShell shell produced four locked-sync failures (wrapper exit 1), and a
relative temporary root produced one Python 3.11 generator path duplication (wrapper exit 1). The
final unquoted, absolute-path invocation recorded above completed all 33 commands successfully.
These were invocation failures, not reference-behavior or negative-control PASS results.

## Limitations / not run

- CPython 3.14 / UCD 16 was **executed** (3.14.10, UCD 16.0.0) after installing the interpreter with
  `uv python install 3.14`: 26 fixtures recorded and replayed, generator and negative controls PASS,
  13/13 existing tests passed. No later 3.14.x patch level or free-threaded build was tested, and no
  behaviour is inferred from the presence of `unicode16.json`.
- No native/Rust path is built or loaded: native behavior, differential results, performance and
  R/F/E are `N/A`.
- GIL / free-threaded interpreters, other operating systems, wheels and default integration are
  unverified.
- Jieba dictionary identity is fixed per environment (0.42.1, dict 5,071,852 B,
  `7197c3211ddd9896…`, `total=60101967`); a different Jieba build would invalidate the term rows
  but not the Unicode rows.
- Windows x64 only.
- The aggregate `make check` and full repository `make test` targets were not run as single targets.
  Their relevant local components were run separately as recorded above; the full pre-commit and
  project-wide type check remain blocked by the unrelated Windows/checkout diagnostics listed there.
- CI, PR-run verification, release publication and deployment were **NOT_RUN** in this continuation.
  No CI SHA, job, step, artifact or downstream gate result is claimed.
- Independent verification of the final snapshot was **NOT_RUN**. The passing `snapshot.py verify`
  result is local self-verification against the recorded paths; no independent session, reviewer
  `CONTINUE`, or execution-mode authorization is inferred.
- Product default routing, production adoption and service/API behavior were not changed or validated
  as a release. The 13 focused existing tests per interpreter establish only their selected scope.

## Scope audit

Modified/added only under `rust/unicode-contract/**` and the three task files
`rust/tasks/unicode-contract/{PORT-PLAN,DECISIONS,PORT-STATUS}.md`. No production module,
`pyproject.toml`, `uv.lock`, `#2735` branch or shared root `rust/*.md` file is touched.
