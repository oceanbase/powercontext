# Status — migration harness (`PC-RUST-2737`)

Contract `2026-11-22.1`. Facility state: **complete for the startable scope**. Product replay:
**BLOCKED** (depends on #2735 merging into `master`).

| Item | Value |
|---|---|
| Reference master | `0b22a60f783e3d43613359ff9970a36192e1adc8` |
| Delivery `snapshot_id` | recorded in `rust/migration-harness/evidence/snapshot.json` (the manifest is the authority; copying the id here would make the described tree and the description differ) |
| Reference interpreter | CPython 3.11.14, UCD 14.0.0 (`win32`) |
| Selectors | `analyze_text`, `analyze_text_with_spans`, `lexical_terms_with_spans` |
| Corpus | `rust/migration-harness/fixtures/corpus.json`, 20 cases, sha256 `23ff7be9…` |
| Execution mode | `SELF_CHECK_ONLY` for this delivery; independent verification `NOT_RUN` |

## Verification matrix (real commands, this tree)

| ID | Item | Command / method | Result |
|---|---|---|---|
| A-01 | Real success chain | record → replay on the reference → *native* replay | Reference replay `PASS` 60/60 compared, 0 uncompared, 0 skipped. **Native replay `BLOCKED`** (#2735 OPEN) |
| A-02 | Numeric/record boundaries | `pytest …::test_codec_preserves_nan_and_signed_zero`, `::test_records_split_on_lf_only`, `::test_large_integer_codec_is_independent_of_decimal_digit_limit` | `PASS` (including `10**4300` under a 640-digit conversion limit) |
| A-03 | Empty values and exact types | `::test_codec_round_trip_is_lossless`, `::test_codec_distinguishes_tuple_from_list_and_bool_from_int`, `::test_str_subclass_is_rejected_and_candidate_cannot_erase_it` | `PASS` (unsupported subclasses cannot erase their type) |
| A-04 | Error propagation | `::test_codec_rejects_unsupported_types`, `::test_codec_rejects_malformed_documents`, `::test_returned_codepoint_must_be_an_integer_not_equal_float`, `::test_nested_return_and_exception_payloads_are_validated_recursively`, missing-native control | `PASS` (recursive closed-codec validation, never a fallback) |
| A-05 | Unicode/object compatibility | `::test_codec_distinguishes_surrogate_pair_from_real_scalar`, `::test_corpus_keeps_the_explicit_pair_distinct_from_the_scalar`, `::test_recorded_inputs_are_not_folded_into_scalars` | `PASS` (the six surrogate fixtures are stored as `codepoints`, so the pair never collapses into a scalar) |
| A-06 | Option consumption and CLI status | `::test_replay_refuses_empty_selection`, `::test_replay_refuses_unknown_and_duplicate_selectors`, `::test_replay_refuses_a_limit_below_the_selection`, `::test_replay_fails_when_a_selected_observation_was_not_recorded`, `::test_replay_cli_exit_codes_cover_pass_mismatch_empty_and_missing_coverage` | `PASS` (missing coverage is `FAIL`; CLI exits `0` pass, `1` mismatch/partial coverage, `2` empty/zero comparisons) |
| A-07 | Redness and binding | `negative_controls.py` — wrong value / mispaired records / wrong type / missing native; plus `::test_replay_rejects_a_truncated_recording`, `::test_records_reject_corpus_dependency_and_manifest_swaps`, `::test_replay_does_not_execute_cached_reference_after_native_substitution`, `::test_replay_identifies_and_executes_the_resolved_candidate_callables`, `::test_recording_refuses_a_substituted_selector` | `PASS`, each fails closed or on the target path; delivered files unchanged |
| A-08 | Dependencies/assembly | only stdlib + locked `pytest`; `ruff check` + `ruff format --check` clean; no production dependency added | `PASS` |
| A-09 | Resources/side effects | disposable temp copies only; delivered files fingerprinted before/after | `PASS` (`delivered_unchanged=true`) |
| A-10 | Scale | 20 cases × 3 selectors = 60 calls; measured `wall=7.535 s`, `peak=67.2 MiB` (tracemalloc, includes Jieba load) | `PASS` (harness cost only; product speed-up `N/A`) |

Counts for this run: 72 harness self-tests `PASS` on CPython 3.14.10 and CPython 3.11.14 (the latter
with three Jieba deprecation warnings). `make migration-harness-test` also passed with the CI-like
`PYTEST_ADDOPTS=--require-dsh-config-runtime --require-claude-code-python-floor`, confirming the
target-specific clearing works. CI selection checks
`pytest tests/test_ci_changes.py tests/test_ci_pipeline.py -q` → 235 passed, 7 skipped.
Default `pytest --collect-only -q` exited `0`: 12404/12412 tests collected (8 deselected), with no
`rust/migration-harness` node and no basename import mismatch; the isolated Make target owns that suite.
`ruff check` and `ruff format --check` on the changed Python files → clean; targeted
`ty check rust/migration-harness tests/test_ci_changes.py` → clean. The `prek` file hooks passed, but
its always-on repository-wide `ty check` exited `1` with 94 diagnostics in unrelated Unix-only paths
on Windows; none pointed at a changed file.

## Execution path accounting

`N = 60` recorded/replayed observations. `R = 0`, `F = 60`, `E = 0`, because no native component is
built or loaded: every call was answered by the Python reference
(`candidate.native = false`, `suffix = ".py"` in `evidence/replay-3.11.json`). This is **not** a claim
about native coverage; it is the honest state before #2735 merges.

## Evidence files

| File | Content |
|---|---|
| `rust/migration-harness/evidence/reference-3.11.ndjson` | 20 lossless records |
| `rust/migration-harness/evidence/reference-3.11.manifest.json` | CPython/UCD/source/dependency/Jieba-dictionary identity |
| `rust/migration-harness/evidence/replay-3.11.json` | 60/60 compared, candidate identity |
| `rust/migration-harness/evidence/negative-3.11.json` | 4 controls, delivered-file identity before/after |
| `rust/migration-harness/evidence/snapshot.json` | `snapshot_id`, HEAD, status/diff hashes, untracked hashes; the output path itself is excluded (`excluded_paths`) |

## Not run / blocked

- **Native product replay** — `BLOCKED`: #2735 is OPEN; no native module is built, loaded or claimed.
- Independent verification session (`FINAL_INDEPENDENT_REVIEW`) — `NOT_RUN`; this delivery is self-checked only.
- GitHub Actions CI — `NOT_RUN` in this verification session; no remote CI result is claimed. `make test`
  and `make unit-test` invoke the isolated `migration-harness-test` target rather than adding this
  duplicate basename suite to root `testpaths`, and `rust/migration-harness/**` selects the `tests` suite
  in `.github/ci-paths.toml`; the local configuration and selection tests passed as recorded above.
- Other interpreters (3.12/3.13/3.14), wheels, default backend selection, performance — `NOT_RUN` / `N/A`.
