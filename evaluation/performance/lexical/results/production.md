# Production native lexical analyzer: validation and measurements

Measured on 2026-12-01. This report covers the normal installed PowerContext entry point, `powercontext.builtin.artifacts.search.analyze_text(str) -> str`, and the shared native analyzer behind query terms, normalization and spans.

## Production integration

The search module imports `powercontext._lexical` for text, terms, normalization and spans. Indexing, query words and snippets therefore use one analyzer contract; no plugin, backend switch or Python fallback remains. Chinese segmentation keeps Jieba 0.42.1 semantics through `jieba-rs`; Unicode semantics come from the Rust libraries.

The owning source is `src/powercontext/builtin/artifacts/lexical/`. Evaluation inputs and reports remain under `evaluation/performance/lexical/`. Rust is pinned to 1.97.1 by `rust-toolchain.toml` and the native analyzer CI job; the gateway e2e job separately pins 1.95.0. Windows uses MSVC. The root package keeps Hatchling/Hatch-VCS and includes the internally built maturin extension in its own wheel; no separate lexical package is required at runtime.

`TEXT_ANALYZER_VERSION` is `unicode16-caseless0.2.2-jieba0.42.1-words-v2`. The version change makes the normal projection refresh rebuild existing lexical projections; canonical revisions, vectors and schema do not change. Public callable signatures are unchanged.

## Installation and compatibility boundary

The root wheel is platform specific, tagged `cp311-abi3`, and carries `powercontext/_lexical.pyd` on Windows. Its metadata has `Root-Is-Purelib: false`. Runtime wheels exclude Rust sources. Source distributions include the build hook, Cargo manifest/lock and Rust source.

Supported Python versions are explicitly **3.11 through 3.14** (`>=3.11,<3.15`). Every runtime uses the same Unicode 16 contract: `unicode-normalization` 0.1.24 for NFC, `caseless` 0.2.2 for full case folding, and `unicode-properties` 0.1.3 for word categories. Analyzer output does not depend on the interpreter's `unicodedata.unidata_version`.

Installing a compatible binary wheel needs no Rust compiler. Source installation, editable development and source-based container builds require Rust 1.97.1 and a platform C toolchain. Native CI builds manylinux_2_28 wheels for x86_64/aarch64, macOS wheels for x86_64/arm64, and Windows x86_64 wheels, then install-tests the abi3 wheel on CPython 3.11–3.14. Release publication waits for those platform builds and the candidate-wheel/sdist acceptance gate. The hosted platform matrix and Docker execution were not completed locally.

## Installed default-function equivalence

The local Windows abi3 wheel was installed into separate CPython 3.11, 3.12, 3.13 and 3.14 environments. Validation used each environment's own interpreter with `-I`; no checkout path injection or experimental analyzer activation was used.

The committed verifier checks 2,033 recorded `analyze_text` cases from the fixed 2026-11-20 Python recording, 15 pinned surrogate/Han-boundary cases and 5 pinned term/normalization span cases. It also checks native identity, the analyzer version and seven non-string `TypeError` cases. The recording used Unicode 16 and Jieba 0.42.1.

| CPython | Native SHA-256 | Recorded + edge + span checks | Mismatches |
| --- | --- | ---: | ---: |
| 3.11.15 | `99214f29…` | 2,053 | 0 |
| 3.12.13 | `99214f29…` | 2,053 | 0 |
| 3.13.12 | `99214f29…` | 2,053 | 0 |
| 3.14.3 | `99214f29…` | 2,053 | 0 |

All four environments loaded the same `abi3` binary. Counts describe finite comparisons, not a proof over all possible Unicode strings. The CPython 3.14 summary is retained in [production-validation.json](production-validation.json); the native binary SHA-256 is `99214f2930b801af1222017c4337f4492a7a210735b00d0951ae01a191526dee` and the corpus SHA-256 is `5c8c0dfd8c0cfaff821fa21775a9e15ed62e039c75384cd917849a7cf2f090f4`.

The analyzer keeps Python Jieba's U+4E00–U+9FD5 scoring range, emits other Han characters individually, and disables HMM. A frequency correction of three preserves the reference total despite the duplicate `B超` dictionary row. These boundaries are covered by the recorded and pinned cases.

## Packaging and persisted search

The local root wheel was rebuilt through the normal Hatchling hook. It has 849 ZIP members, and `powercontext/_lexical.pyd` is 2,812,928 bytes with SHA-256 `99214f29…`. The wheel SHA-256 is `34ff2b6b42c59d63c37d34e1c486d69557956a6c72565c7dacf89f0b01377bc7`. The matching source distribution was built in the same run.

`LICENSES/lex/notice.md` covers the locked normal dependency closure, including `caseless` 0.2.2 and `unicode-properties` 0.1.3, and retains the embedded Python Jieba dictionary notice. Runtime wheels exclude Rust sources; the source distribution carries the build hook and Rust crate.

Real installed-wheel builtin smoke tests, database reopen/readback and cross-platform host acceptance were not rerun for this build. The four installed-wheel analyzer checks above establish extension loading and analyzer output only.

## Focused tests and static checks

The focused pytest run completed with **489 passed, 52 skipped**. It covers native analyzer tests, query/admission/chunking behavior, Atomic/Topic Memory search, persistence scoring, lexical end-to-end tests, upgrade projections, CI/release gates, Docker contracts and installation orchestration. The skips are platform- or backend-gated; no real seekDB/OceanBase acceptance claim follows from this run.

On Windows this run used `PYTHONUTF8=1`. The two shell gate cases require propagating `SCOPE_RESULT`, `UPGRADE_SELECTED` and `UPGRADE_RESULT` through `WSLENV`, because subprocess `bash` resolves to the WSL launcher. Without propagation they fail before exercising their intended controls.

Rust 1.97.1 MSVC formatting, clippy with `-D warnings`, and five Rust unit tests passed. Ruff check and format passed on the changed Python files. Whole-repository `ty` was not rerun; no claim is made that `make check` is green.

## Production analyzer performance

Environment: Intel Core Ultra 5 225H, Windows x86_64, CPython 3.14.3, Rust 1.97.1 release, one thread. The retired Python analyzer is retained only inside `scripts/benchmark.py` as the timing baseline. Equality is checked before timing. Nine warm rounds alternate execution order and include the call boundary, conversion and output allocation. Document reading is outside timing. Full samples are retained in [production-benchmark.json](production-benchmark.json).

| Workload | Inputs / characters | Python median (ms) | Rust median (ms) | Speedup |
| --- | --- | ---: | ---: | ---: |
| Chinese public documents | 12 / 104,765 | 55.5280 | 7.9188 | **7.01×** |
| English public documents | 12 / 143,661 | 8.4543 | 3.9466 | **2.14×** |
| Short query repeated | 1,000 / 26,000 | 9.6851 | 1.7019 | **5.69×** |

These are warm analyzer measurements. CPU frequency, affinity and background system activity were uncontrolled; individual samples vary. They establish neither cold-start performance nor HTTP, external-backend, host or complete Server acceleration.

## Reproduction

Use Rust 1.97.1 and a platform C toolchain for source builds:

```text
uv sync --locked
cargo fmt --manifest-path src/powercontext/builtin/artifacts/lexical/Cargo.toml --all --check
cargo clippy --locked --manifest-path src/powercontext/builtin/artifacts/lexical/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path src/powercontext/builtin/artifacts/lexical/Cargo.toml
uv build --out-dir output/lexical-production/dist
```

Install that root wheel in a clean Python 3.11, 3.12, 3.13 or 3.14 environment. With its interpreter:

```text
python -I scripts/ci_verify_native_wheel.py
python -I evaluation/performance/lexical/scripts/verify.py --output output/lexical-production/validation.json
python -I scripts/ci_role_smoke.py builtin
python -I evaluation/performance/lexical/scripts/benchmark.py --output output/lexical-production/benchmark.json
```

The benchmark script imports the retired Python analyzer and therefore needs Jieba 0.42.1 in that evaluation environment.
