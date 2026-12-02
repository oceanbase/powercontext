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

Internal pools provide [automatic download routing and caching](../../docs/en/development/ci-scope.md#automatic-download-coverage).
Keep the shared setup/install/save steps; supported new versions populate the
download cache on demand without a job-specific warm-up. For a download source
or client outside the guide's support table, mention `@frf12` in the PR or an
issue so support can be added to the shared infrastructure.
