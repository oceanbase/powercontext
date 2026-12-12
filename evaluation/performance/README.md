# Performance and capacity benchmarks

These suites measure runtime latency, throughput, storage costs, and capacity limits.
Run their commands from the repository root. Each suite documents its Python environment and any additional build tools.

- [Experience input encoding](input_encoding/README.md): pinned public coding evidence, OFF/SHADOW/ACTIVE generation,
  real database readback, failure-inclusive usage, blinded grounding and downstream-use checks, and bounded load runs.
- [Chaos and load drills](chaos/README.md): seeded workloads, isolated fault injection, and recovery checks
  against a real PowerContext Server.

- [Lexical analyzer](lexical/README.md): production native analysis for text, terms, normalization and spans,
  recorded-corpus compatibility, clean-wheel validation, and master-versus-native throughput measurements through
  real SQLite/OceanBase HTTP workloads; the default runtime uses the native extension.

Add load, stress, and capacity suites here, keeping each workload in its own directory with its setup and measurement
contract. Put labeled-dataset quality evaluation in [memory](../memory/README.md).
