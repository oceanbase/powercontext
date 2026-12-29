# Performance and capacity benchmarks

These suites measure runtime latency, throughput, storage costs, and capacity limits.
Run their commands from the repository root with the root Python environment.

- [Team and project memory sharing](sharing/README.md) measures change discovery, Dashboard Scope selection,
  and authorized delivery with up to a million synthetic idle subscriptions.
- [Experience input encoding](input_encoding/README.md): pinned public coding evidence, OFF/SHADOW/ACTIVE generation,
  real database readback, failure-inclusive usage, blinded grounding and downstream-use checks, and bounded load runs.
- [Chaos and load drills](chaos/README.md): seeded workloads, isolated fault injection, and recovery checks
  against a real PowerContext Server.

Add load, stress, and capacity suites here, keeping each workload in its own directory with its setup and measurement
contract. Put labeled-dataset quality evaluation in [memory](../memory/README.md).
