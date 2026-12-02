# Lexical analyzer implementation

The production extension lives under the owning Artifact module, while compatibility corpora and benchmarks live under evaluation. The root Hatchling backend packages it as `powercontext._lexical`; maturin is an internal build dependency, not a separately published runtime dependency. The default search module uses the native functions for text, terms, normalization and spans.

All supported interpreters use one Unicode 16 library contract: `unicode-normalization` 0.1.24 for NFC, `caseless` 0.2.2 for full case folding, and `unicode-properties` 0.1.3 for word categories. No per-interpreter table is loaded and output does not depend on `unicodedata.unidata_version`. `TEXT_ANALYZER_VERSION` names this contract, so persisted lexical projections rebuild through their normal refresh path while canonical revisions, vectors and schema stay unchanged.

The effective Jieba dictionaries match despite different raw files. Python counts a duplicate B超 row, contributing three to its total frequency. A NUL dictionary entry restores this weight in Rust without a reachable match in Han-only input. HMM remains disabled.

The PyString entry converts surrogate code points to nonword boundaries and releases the GIL for computation. Span-producing Python wrappers replace each lone surrogate with one separator code point before calling the extension, so offsets remain in the caller's code-point coordinate space.

Source builds use a locked Cargo graph and Rust 1.97.1. Stable source-root remapping and deterministic Windows linking preserve the release gate's byte-for-byte wheel content comparison after source-distribution rebuilds. Linux wheel auditing retains bundled shared libraries at their relative path depth when the extension moves into the root package.
