# CI job examples

Start with the [CI guide](../../docs/en/development/ci-scope.md)
([中文](../../docs/zh/development/ci-scope.md)) to choose a runner and integrate a
new check into `Main`.

- [Python](python.yml): internal regression runner and shared Python setup.
- [Node](node.yml): pinned tools, mirrored installation, and download cache save.
- [Rust](rust.yml): reuse the existing Gateway acceptance workflow.
- [Cross-platform](cross-platform.yml): internal Linux plus native macOS/Windows.

These complete manual examples are outside the active workflow directory and do
not schedule jobs. Adapt the relevant job and dependency inputs for your change,
then run `make ci-runners-check`; the same check also validates these examples.
