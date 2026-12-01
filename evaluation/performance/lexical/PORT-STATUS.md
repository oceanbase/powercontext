# Migration status

| Unit | Runtime integration | Local verification | Delivery status |
| --- | --- | --- | --- |
| `analyze_text(str) -> str` | Default entry point directly calls Rust in `powercontext._lexical`; old Python wrapper removed | CPython 3.11–3.14 installed-wheel comparisons: zero mismatches; 20,847 recorded-oracle comparisons: zero mismatches; focused pytest: passed | Windows root wheel and sdist rebuild checked; GitHub platform matrix pending |

Production source belongs to `src/powercontext/builtin/artifacts/lexical/`. Source builds use the repository Rust 1.97.1 pin; the gateway e2e job separately pins 1.95.0. Root wheels include the native module without an opt-in plugin or a separately installed analyzer package. Python support is explicitly 3.11–3.14 on one Unicode 16 library contract.

Warm installed-default analyzer medians including the bridge: Chinese documents **7.01×**, English documents **2.14×**, repeated short queries **5.69×**. These are analyzer throughput measurements; no whole-server acceleration claim is made.

The native analyzer serves text, query terms, normalization and spans. `TEXT_ANALYZER_VERSION` names the Unicode 16 library contract, so projections rebuild through their normal refresh path; schema is unchanged. The local Windows abi3 wheel passed the recorded-corpus verifier on CPython 3.11–3.14. Real backend close/reopen/search smoke was not rerun for this build. Cross-platform wheel execution, Docker execution, CI and merge/release approval remain separate.

See the [production report](results/production.md), [raw measurement samples](results/production-benchmark.json), and [validation summaries](results/production-validation.json). Historical experimental evidence is indexed separately in [results](results/README.md).
