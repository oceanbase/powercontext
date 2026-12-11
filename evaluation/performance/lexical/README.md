# Native lexical analyzer verification

This suite verifies and measures the production `powercontext.builtin.artifacts.search.analyze_text(str) -> str` entry point. Its Rust implementation belongs to `src/powercontext/builtin/artifacts/lexical/`; corpora, comparison scripts and measurement evidence belong here.

Normal PowerContext wheels include `powercontext._lexical`. The search module imports its functions directly. Indexing, query words, spans and snippets all use the same native analyzer; no plugin, backend setting or Python fallback is required.

## Build and verify

Source builds require the repository Rust 1.97.1 pin and a platform C toolchain; the gateway e2e job separately pins 1.95.0. On Windows select the MSVC toolchain. Hatchling builds the extension through maturin and includes it in the root `cp311-abi3` platform wheel. Installing a compatible wheel requires no compiler. The source distribution includes the hook, locked crate and Rust source.

```powershell
$env:RUSTUP_TOOLCHAIN = '1.97.1-x86_64-pc-windows-msvc'
uv sync --frozen
uv run --no-sync pytest tests/builtin/artifacts/test_native_lexical.py -q
cargo fmt --manifest-path src/powercontext/builtin/artifacts/lexical/Cargo.toml --all --check
cargo clippy --locked --manifest-path src/powercontext/builtin/artifacts/lexical/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path src/powercontext/builtin/artifacts/lexical/Cargo.toml
uv build --out-dir output/lexical-production/dist
```

Install the root wheel with the `builtin` extra in a fresh Python environment, then use that environment's interpreter for these commands. `-I` excludes checkout import injection; scripts do not prepend `src` or activate a test backend.

```text
python -I evaluation/performance/lexical/scripts/verify.py --output output/lexical-production/validation.json
python -I scripts/ci_role_smoke.py builtin
python -I evaluation/performance/lexical/scripts/benchmark.py --output output/lexical-production/benchmark.json
```

Run correctness checks on CPython 3.11, 3.12, 3.13 and 3.14. The verifier compares the real default native function with the fixed 2026-11-20 Python recording in `cases.jsonl`, plus pinned surrogate, Han-boundary, composition and span cases. It also checks native identity, the analyzer version and non-string errors. Read `cases.jsonl` using LF boundaries, because Unicode line separators occur inside recorded strings.

## Compatibility inputs

The analyzer uses Unicode 16 library semantics on every supported Python version: `unicode-normalization` 0.1.24 for NFC, `caseless` 0.2.2 for full case folding, and `unicode-properties` 0.1.3 for word categories. NFC precedes casefold. Jieba uses the fixed 0.42.1 effective dictionary, Han-only input and HMM disabled; a frequency correction of three preserves the reference total despite its duplicate dictionary row.

`TEXT_ANALYZER_VERSION` is `unicode16-caseless0.2.2-jieba0.42.1-words-v2`. Existing managed databases require explicit `db-migrate plan` and `db-migrate apply` with writers stopped. The registered `000` lexical reprojection step rebuilds derived projections before startup; canonical revisions, vectors and schema do not change. See the [migration guide](../../../docs/en/docs/operate/database-migrations.md).

Lone surrogates become nonword boundaries. The Python span wrappers replace each with one separator code point before calling the extension, so offsets stay in the caller's code-point coordinate space. Private tokenizer mutation and custom dictionaries are outside the fixed analyzer contract.

## Measurements

For an actual master-versus-candidate comparison, use the [branch workload suite](BRANCH-COMPARISON.md). It measures the production analyzer and real HTTP writes/searches against SQLite and OceanBase, including concurrency and broad Chinese retrieval. The [measured results](results/branch-comparison-2026-12-12.md), [Chinese report](results/branch-comparison-2026-12-12.zh.md) and [raw samples](results/branch-comparison-2026-12-12.json) record the exact revisions, correctness gates and limitations.

For repeated OceanBase Atomic Memory writes, see the [paired recheck](results/oceanbase-write-recheck-2026-12-12.md), [Chinese report](results/oceanbase-write-recheck-2026-12-12.zh.md) and [driver](scripts/repeat_oceanbase_writes.py). It alternates branch order, verifies every persisted write, and reports paired throughput intervals. Its separate `--fresh` mode recreates each Server/database to check startup-adjacent writes.

The benchmark compares the retired pre-migration Python analyzer, retained only inside `scripts/benchmark.py`, with the installed production entry point. It checks equality before alternating measurement order over nine warm, single-thread rounds and includes the native call boundary and output allocation. Document loading is outside timing. These measurements describe analyzer throughput, not full HTTP, inference, database or host latency.

See [production results](results/production.md) for installation and timing evidence. The JSON files dated 2026-11-20 and [their report](results/README.md) retain the bounded experiment's original identities and measurements; they do not establish the production build's performance or platform support.
