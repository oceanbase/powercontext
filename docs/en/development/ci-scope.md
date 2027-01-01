---
title: "GitHub CI design and operation"
description: "How GitHub CI selects checks, assigns runners, reuses dependencies, and validates the current change."
---

# GitHub CI design and operation

CI must validate affected behavior, avoid duplicate or obsolete work, and use available runner capacity fully. The upstream trunk branch is `master`, and automatic trunk validation listens only to that branch. Workflow policy, path ownership and required outcomes are reviewed with code. Release acceptance remains independent.

## Adding or changing a CI job

Start from the checked [CI examples](https://github.com/oceanbase/powercontext/tree/master/.github/ci-examples). They use the repository's existing helpers and are shared by both language versions of this guide. The files are outside `.github/workflows`, so they do not schedule jobs. Each is a complete manually triggered example; integrate automatic validation through `Main` and the existing scope selection rather than adding a second PR trigger.

| Example | Runner and dependency setup |
| --- | --- |
| [Python regression](https://github.com/oceanbase/powercontext/blob/master/.github/ci-examples/python.yml) | Internal Python pool; `setup-python-env` installs locked dependencies through the shared mirror and saves the download cache before tests |
| [Node regression](https://github.com/oceanbase/powercontext/blob/master/.github/ci-examples/node.yml) | Internal standard pool; `setup-mise`, `cache-pnpm`, the shared Node installer, and an explicit cache save after installation |
| [Rust workflow reuse](https://github.com/oceanbase/powercontext/blob/master/.github/ci-examples/rust.yml) | Calls the Gateway workflow, which owns its internal runner, pinned toolchain, Cargo cache restore/save, builds and tests |
| [Native platform matrix](https://github.com/oceanbase/powercontext/blob/master/.github/ci-examples/cross-platform.yml) | An explicit internal Linux row alongside native macOS/Windows rows, with shared Python setup and per-platform diagnostics |

Choose the pool from the table below, then adapt the test command and dependency inputs for the workload. Keep the complete setup/install/save sequence: a cache hit still requires the real installation and tests. The Rust example demonstrates reusing an existing acceptance workflow; when adding Gateway cases, extend that workflow's checks. For a new Rust job, use `setup-rust-toolchain`, `setup-rust-cache` and `setup-cargo-mirror` in that order, then save the Cargo snapshot after the build. Toolchain setup verifies the requested installed components; Cargo mirror selection remains available to later Cargo subprocesses and preserves existing custom configuration. Official fallback applies to dependency downloads, not failed tests. A Cargo snapshot alone does not redirect new download paths; verify those using the cache guidance below.

Runner configuration supplies the internal cache and mirror settings. Contributors, including fork PR authors, do not need to put service addresses or infrastructure credentials in a job. New dependency versions must work on a cache miss; do not add per-job manual prewarming. Preserve cold-install and first-launch tests when those are the behavior being checked. Match new download sources and clients against [automatic download coverage](#automatic-download-coverage); the same section explains how to request infrastructure support.

Check the executing job's `runs-on`, every matrix result and the called workflow's runner inputs. An internal selector or caller does not place downstream jobs internally. A dynamic matrix source must be covered by runner validation; a new expression or generator cannot be accepted merely because its result is unknown. A hosted Linux exception must identify its exact job/target, required capability and evidence in [the runner policy](https://github.com/oceanbase/powercontext/blob/master/.github/ci-runners.toml).

Manual runner-selection inputs use finite `choice` or boolean values; an unrestricted text field cannot establish where a job will run. This applies only to inputs that choose the runner, not ordinary test parameters.

Run the focused checks while editing:

```bash
make ci-runners-check
make ci-paths-check
```

`make check`, `make check-quality` and `CI preflight` include both checks. `ci-runners-check` validates active workflows and the shared examples, reporting any workflow, job or runner that needs attention. `ci-paths-check` verifies that every git-tracked file has an explicit ownership entry in `.github/ci-paths.toml` so new files do not silently fall back to the full-scope escalation. Fix any reported route or missing path ownership, then run the affected tests. Before requesting a merge, inspect the actual selected jobs on the current commit; a skipped job does not establish that its runner or dependency setup works.

## Entry points and admission

Ordinary PRs targeting `master` and pushes to `master` start only `Main`. Its `CI preflight` job checks out the repository once and runs scope selection, license validation, upgrade policy and persistence digest validation, remaining quality checks and API-contract validation as separate steps on one runner. It then calls existing reusable workflows with the complete change scope. Called workflows reuse this selection without allocating another detector runner; directly invoked manual workflows retain their own scope detection. The Desktop `codex/desktop-preview` branch and workflow-specific manual diagnostics retain independent entry points.

Preflight and Docker image builds keep the complete commit/tag history with a blobless checkout: current files are materialized, while historical file contents are fetched when a check needs them. A failed historical dependency read selects the full allowed CI scope; it must not be treated as an empty dependency declaration. Migration baseline reads still fail if their required content cannot be retrieved. Dependency caches do not themselves cache Git's history transfer.

```mermaid
flowchart TD
  E[PR / trunk push / daily / manual] --> Q[CI preflight: scope, license, quality and API contract]
  Q --> T[Selected Python tests]
  Q --> W[Selected website and documentation checks]
  T --> H[Selected backend, upgrade, platform and host acceptance]
  H --> U[Upgrade release gate]
  Q --> R[CI result]
  T --> R
  W --> R
  H --> R
  U --> R
```

Preflight failure prevents downstream tests and heavy work from starting. Python-test failure prevents dependent backend, upgrade, platform and host acceptance from expanding. Website and documentation checks can run alongside Python tests after preflight succeeds. Skipping downstream work never turns the original failure green. Grouping the preflight checks in one job removes two runner allocations per ordinary validation run and avoids a separate runner wait between license and quality checks; each check retains its own step result and logs.

Draft PRs allocate no automatic CI runners. Marking a PR ready validates its complete diff; conversion back to draft cancels the old run. Only the latest automatic run survives for each PR. Schedule, push and manual entry points use separate concurrency groups so diagnostics do not cancel trunk or daily validation. These groups replace obsolete work for the same change; they are not cross-PR resource queues.

## Runner selection and shared setup

Linux jobs in this repository use existing internal runners by default, including CI for PRs opened from forks. Computation, builds, browser tests and service tests follow this rule. A fork PR's lack of repository secrets is not a reason to move Linux checks outside the pool; reuse runner-provided configuration and shared setup. An independent fork repository without access to this organization's runners may retain its hosted fallback.

| Workload | Runner choice |
| --- | --- |
| Lightweight quality and integration checks | `powercontext-ci-light` |
| Python unit and E2E regression suites | `powercontext-ci-python` |
| Heavier Linux builds, browser tests, services and database acceptance | `powercontext-ci-standard`; choose among existing pools using measured needs |
| Tests or builds requiring native macOS or Windows | `powercontext-ci-macos-arm64` for ordinary macOS arm64 CI jobs; keep the corresponding GitHub-hosted platform for macOS Intel, Windows and release qualification |
| Acceptance of the GitHub-hosted environment itself, or a Linux capability verified to be unavailable internally | Document the required capability and evidence for a hosted exception |

The internal Linux pool scales with demand and shares caches and mirrors, reducing the effect of hosted concurrency quotas and repeated external downloads on throughput. Browser and service tests do not inherently require GitHub-hosted execution, while native macOS/Windows behavior requires its corresponding OS.

An existing `ubuntu-*` value is configuration history, not an exception rationale. Linux jobs that still use hosted labels without a documented platform requirement are migration gaps. `knowledge-base` runs on the standard internal pool and restores Python, npm and browser downloads through the shared cache helpers. Browser system dependencies are still checked and installed in each fresh runner. The `linux-x86_64` managed-resource candidate also uses the standard internal pool, and `macos-arm64` uses `powercontext-ci-macos-arm64`; its Windows and `macos-x86_64` targets retain their hosted runners. Ubuntu packages use the Aliyun mirror with the original Ubuntu signing keys, distribution and components; a failed dependency installation restores the official sources and retries. Check `runs-on` inside reusable workflows as well: `workflow_call` does not inherit the caller's runner, and explicit runner inputs exist only where the called workflow declares them. In OS matrices, change only Linux entries and retain native macOS/Windows entries.

Reuse `setup-python-env`, `setup-uv`, `cache-npm`, `cache-pnpm` and other shared actions with their complete restore/install/save sequence. Switching labels or calling `setup-uv` or cache helpers alone does not wrap later raw install commands: use `setup-python-env` for ordinary Python installation and the installer exposed as `PC_CI_NODE_INSTALLER` for npm/pnpm installation. Retain the shared Aliyun mirror for Python, npmmirror for npm/pnpm, direct mirror routing, internal cache and official-source fallback without changing locked versions or hashes. The Pod also routes supported downloads from raw commands and post-install scripts through the transparent download cache described below. Helpers still own installation, retry/fallback and snapshot behavior; network caching does not replace them or cover arbitrary URLs.

Use `install-ubuntu-packages` for Ubuntu build dependencies. It routes the archive and security repositories through the configured package cache, or Aliyun when no cache is configured, while retaining suites, components, signing keys, package versions and unrelated repositories. It restores the original source and proxy configuration after installation, and retries against the original sources when the mirrored installation fails.

Use `setup-rust-toolchain` for pinned toolchains/components and `setup-cargo-mirror` after Cargo cache restoration. The Cargo helper keeps the selected registry available to later build subprocesses, preserves existing custom configuration, and retries only dependency fetching against the official registry when its mirror fails.

Use `setup-buildx` for Docker builds. The helper reuses runner-provided settings; internal infrastructure also prepares standard `docker-container` BuildKit builders automatically, including registry mirrors and trust for supported `RUN` downloads. Dockerfile proxy arguments alone are not this integration. Explicit custom mirror/runtime settings are preserved and need separate validation. The image workflow stores build layers in the existing internal S3 cache, separately for each architecture, and builds without persistent layer caching when that service is not configured. Build-layer caching, the existing registry of stored images and the public Docker Hub pull-through cache are distinct.

A new commit or dependency version must start successfully on a cache miss without manual prewarming in every job. Cold-installation and first-launch acceptance must retain their cold semantics; cached tools or unrelated dependencies must not bypass the behavior under test. The dependency-cache section below documents the existing helpers.

### Automatic download coverage

The `light`, `python` and `standard` internal pools provide Pod-level HTTP(S) egress routing. Jobs keep normal pinned download URLs and commands; the infrastructure selects shared storage, a supported domestic mirror or the outbound proxy. Transparent routing also covers supported clients that do not use proxy environment variables. Cache selection uses the HTTP host, path and request semantics, not a filename extension or TCP traffic fingerprint alone. A request reaching the internet does not establish a cache hit.

This applies to the runner process, disposable Docker containers created through the supplied daemon/socket, and standard OCI BuildKit `RUN` steps using the `docker-container` driver. Infrastructure supplies standard certificate trust and mirror defaults; no job-specific proxy, CA installation or warm-up is needed for these supported paths. BuildKit trust is mounted for execution and is not added to image layers. Keep shared setup helpers and the supplied network/trust settings. Independent nested Docker daemons, remote builders, custom runtimes/truststores, certificate pinning and JVMs inside BuildKit `RUN` are separate integration paths; request support instead of assuming they inherit this coverage. Use BuildKit for image-producing builds: `docker commit` of an injected execution container can include its runtime trust files.

The table describes supported URL families, not every request to the named host:

| Download | Automatic handling |
| --- | --- |
| PyPI package files at `files.pythonhosted.org/packages/` and supported Aliyun paths; PyPI simple indexes | Package files are cached, using Aliyun directly with official fallback. Indexes revalidate the selected source. |
| npm/pnpm tarballs and package metadata at `registry.npmjs.org` / `registry.npmmirror.com` | Tarballs are cached through npmmirror directly with official fallback; metadata revalidates the selected source. Arbitrary registry APIs are not cached. |
| Cargo `.crate` files and crates.io sparse indexes; Rust distribution archives | Crate files and dated/versioned Rust archives use rsproxy directly with official fallback. Sparse indexes and mutable channel metadata revalidate; custom registries are not implied. |
| Debian/Ubuntu official archive/security paths and their supported Aliyun equivalents | `pool/` packages and `by-hash/` objects are cached through Aliyun with official fallback; distribution indexes revalidate. Third-party APT repositories need separate support. |
| Date-pinned Python standalone releases; Node exact-version archives and checksum/signature files | Cached through the corresponding npmmirror binary mirror with official fallback. Node release indexes and `latest*` paths revalidate. |
| Playwright numbered browser/tool build ZIPs; Chrome for Testing versioned ZIPs | Cached at supported Playwright CDN paths, including `builds/cft/`, and Google's `chrome-for-testing-public/` bucket. Other Google buckets and arbitrary browser URLs are not covered. |
| Docker CLI static archives at `download.docker.com/linux/static/` | Versioned archives are cached from the official source; `docker-latest` paths revalidate. |
| GitHub/codeload source archives addressed by a full 40-character commit SHA | Cached on demand; matching tar archives reuse the Action archive service. ZIP and other representations retain distinct identities. This does not cache Git clone/fetch or GitHub API calls. |
| GitHub tag/branch archives and release download/asset URLs | Revalidate the original source; a release tag alone does not establish immutable contents. |
| Anonymous public Docker Hub pulls through the supplied Docker/BuildKit mirrors | Manifest/blob digests are cached and verified; tags revalidate. Private pulls, other registries and worker kubelet/containerd image pulls are outside this automatic mirror coverage. |

For a cacheable immutable object and matching representation, concurrent cold requests share one successful fill; later jobs and Pods reuse it while it remains stored. A new supported version or commit fills on demand. Different representations, failed/incomplete fills, removed objects or responses that prohibit sharing can require another origin request. Mutable indexes, tags and channels revalidate so updates remain visible. The selected metadata source is preserved; an official index is not silently replaced by a different mirror's index. Versions, hashes, package signatures and client verification remain unchanged.

This is a download cache, separate from dependency snapshots, installed environments and build-layer caches. Unknown hosts/paths, Go module and Maven downloads, authenticated or cookie-bearing requests, Git transport, GitHub artifacts and general API traffic have no automatic object-cache guarantee. UDP/QUIC/HTTP/3 connectivity does not imply HTTP object caching. Native macOS/Windows and other GitHub-hosted jobs retain their existing setup.

For a new CI job:

1. Choose the existing internal pool and copy the matching example's shared setup/install/save sequence. Keep pinned versions and integrity checks, and use normal download commands for the supported paths above. No service address, infrastructure credential or manual prewarming belongs in the workflow.
2. Check where each download executes: runner, Docker container or BuildKit `RUN`. Preserve the supplied daemon/socket, standard trust and mirror configuration. A supported package source does not establish coverage for a new custom client or builder.
3. When adding a download path, validate a cold version/commit in a fresh internal runner, then reuse it from another runner. Where response headers are available, `X-CI-Cache` reports `miss`, `coalesced`, `hit`, `revalidated`, `bypass` or `fallback`; retain installation and hash-check results as well. Ask the infrastructure maintainer to confirm the route when a tool hides these headers. A warm download must not skip a cold-install or first-launch test's actual installation.
4. If a source, URL pattern, protocol or client is outside this support list, or its coverage is uncertain, **mention @frf12 in the PR or open an issue and mention @frf12**. Include the public source URL without credentials or signed query parameters, pinned version/hash, download command, runner pool, execution context and relevant job/log link. The infrastructure maintainer adds and validates shared support. Do not compensate with a per-job proxy/prewarm step, disabled TLS checks, a move to hosted Linux or arbitrary concurrency caps.

### Hosted Linux exceptions

[`.github/ci-runners.toml`](https://github.com/oceanbase/powercontext/blob/master/.github/ci-runners.toml) records the exact hosted job and, where applicable, matrix target. The current exceptions have these capability boundaries:

| Job or target | Required capability |
| --- | --- |
| `release.yml` / `npm-publish` | [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/) supports specified hosted runners and does not support self-hosted runners. This exception applies to npm publication, not the build or other release jobs. |
| `gateway-distribution.yml` / `native` / `aarch64-unknown-linux-gnu` | The job executes the ARM64 distribution and its glibc baseline natively. The internal pools currently provide x86-64 workers; cross-compilation does not establish ARM64 execution acceptance. |
| `build-docker.yml` / `build` / `arm64` | Executes embedded SeekDB startup, HTTP writes and volume persistence on native ARM64; the internal pools currently provide x86-64 workers. |
| `native-service.yml` / `linux-systemd-user` | [Native lifecycle acceptance](https://github.com/oceanbase/powercontext/blob/master/tests/native/test_personal_service_lifecycle.py) exercises logind, `loginctl` linger and the system bus. Runner Pods lack a systemd PID 1 and system bus. The candidate helper supplies a user bus for bundle acceptance, not this host-session lifecycle. |

An exception does not extend to other jobs or targets in the same file. When the required capability becomes available internally, validate the actual acceptance there and remove the corresponding exception. Ordinary publishing work does not require a hosted runner merely because it is part of a release workflow.

## Validation profiles

| Entry point or input | Python validation | Other acceptance |
| --- | --- | --- |
| Ordinary ready PR | 3.11/3.14 unit tests and 3.12 E2E: 3 combinations, 4 jobs | Selected SQLite, installation-role, platform and host acceptance; seekDB/OceanBase are deferred to nightly, and hosted macOS jobs run only for direct native macOS inputs |
| PR changes dependencies, shared fixtures, CI policy or unclassified files | 3.11–3.14 × unit/E2E: 8 combinations, 12 jobs | Conservative affected or full selection within the SQLite-only database policy; unclassified paths or unavailable baselines also enable hosted macOS jobs |
| PR update/reopen already carrying `ci:full` | 8 combinations, 12 jobs | Complete PR scope including hosted macOS jobs, with SQLite-only database execution |
| `master` push | 8 combinations, 12 jobs | Compare with a successful trunk baseline; database execution remains SQLite-only, and hosted macOS jobs run only for direct native macOS inputs or unclassified paths |
| Daily at 18:00 UTC (02:00 the following day in Asia/Shanghai) | 8 combinations, 12 jobs | Full SQLite, seekDB, OceanBase and hosted macOS acceptance, including schema capture and short lock probes |
| Manual Main | 8 combinations, 12 jobs | Full scope including native databases and hosted macOS jobs; upgrade selection defaults to `full`, with an explicit diagnostic subset available |
| Published release | Independent installed-package and publication checks | Complete upgrade evidence and validated publication bytes; PR scope cannot bypass acceptance |

Ordinary PR Python combinations drop from eight to three, a 62.5% reduction in combination count. This is not a measured reduction in runner minutes or queue latency. Dependency and CI-policy changes keep the full matrix, so a PR editing CI itself may still run eight combinations.

Each Linux E2E combination runs in two jobs, partitioned by a stable digest of each collected test ID. The two partitions are disjoint and together preserve the complete parallel E2E suite. The first partition also runs the serial ZCode acceptance once per Python version. Unit tests remain one job per Python version, so the ordinary profile runs four jobs and the full profile runs twelve. Main currently allows 75 minutes for unit jobs and 90 minutes for E2E jobs; splitting jobs does not guarantee an equal runtime split. Local `make e2e-test` still runs the complete parallel and serial suites.

When `isolated_installations` is selected (including every `src/**`, dependency, and release/packaging change), isolated installation validation uses two Linux jobs, one each for Python 3.11 and 3.14. Each job builds its wheel once and verifies five roles: `core` without extras, plus `builtin`, `cli`, `builtin,cli` and `server,cli`. Each role gets its own virtual environment, application state and temporary directory, and runs against the installed wheel with checkout imports excluded. The core role checks public imports without optional dependencies. The CLI role also verifies that adding unrelated SQLAlchemy and FastAPI packages does not enable optional roles. Every role produces a result; any failed role fails its job. All ten Python/role combinations remain covered while eight runner allocations and eight duplicate wheel builds are removed. The cross-platform `script_installation` suite (`ubuntu-latest`, `macos-latest`, `windows-latest`) is separated from `isolated_installations` and runs for installer, Ops/service/CLI-installation, Docker/release, dependency, `ci:full` and nightly runs, with `installation-macos` gated on `[macos].script_installation` on PRs and pushes. Likewise, `windows_portability` (`windows-unit-portability`) is separated from `tests` and runs for runtime/worker, Python lifecycle, Ops/service/CLI-installation, Windows portability test, dependency, `ci:full` and nightly runs. The job-count reduction does not establish a queue-latency or throughput improvement without measurements.

`ci:full` is read from opened/synchronize/reopened/ready PR events. Adding the label to a running PR does not dispatch another workflow: update the branch or reopen the PR afterward. Manual Main uses the repository ref selected in Actions. For a fork PR, select its branch in the source repository; a successful default-branch run is not evidence for the PR head.

## Database execution schedule

Regular PRs and `master` pushes run selected SQLite checks. seekDB and OceanBase regression jobs run through Main's daily schedule at 18:00 UTC (02:00 the following day in Asia/Shanghai), or through an explicit manual run. The schedule validates the default branch, so a nightly result does not certify an unmerged PR head. The policy takes effect after the workflow reaches the default branch.

| Workload | PR / `master` push | Nightly Main | Manual Main |
| --- | --- | --- | --- |
| Harness replay | SQLite when selected | SQLite and OceanBase | SQLite and OceanBase |
| Native migrations, recovery, full-text search and acceptance | Deferred | seekDB and OceanBase | seekDB and OceanBase |
| Installed-release upgrade acceptance | All 4 SQLite configurations when selected | All 12 configurations | All 12 by default; `seekdb-code` is diagnostic only |
| Candidate schema replay | SQLite when selected | All 3 backends | All 3 backends |
| Historical schema capture | SQLite when selected | All 3 backends | All 3 backends |
| Short lock probes | Deferred | seekDB | Explicit diagnostics |

`ci:full`, shared inputs, unknown paths and unavailable change baselines retain broad ordinary coverage but never enable native database jobs on a PR or push. Native scopes and their required jobs are removed from the ordinary run plan together. Native workflow fallbacks and replay matrices also respect the event boundary.

The `sqlite` upgrade selection requires every selected case and records the deferred seekDB/OceanBase cases. Its result is partial acceptance: it cannot produce publication artifacts or authorize a release. Nightly acceptance and release publication retain the full matrix, including failures, cleanup and evidence checks. Manual runs can validate a chosen PR branch before merge when native evidence is needed.

## Manual runs and daily reports

Open **Actions → Main → Run workflow**, select the branch, and leave `upgrade_selection` at `full` for complete acceptance, including SQLite, seekDB and OceanBase. The equivalent CLI command is:

```bash
gh workflow run master.yml --repo oceanbase/powercontext --ref master -f upgrade_selection=full
```

Replace `master` with a repository branch to validate that branch. `automatic` also selects all 12 upgrade configurations; `seekdb-code` selects only the diagnostic upgrade subset and does not establish full upgrade acceptance. This input changes only the upgrade matrix, not the other Main suites. Manual execution does not change the daily 02:00 Beijing schedule.

After scheduled or manually dispatched **Main** finishes, **Nightly CI report** generates a report even if Main failed or was cancelled. Find it under **Actions → Nightly CI report**, open the corresponding run, and read the job summary or download `nightly-ci-report-<run-id>-attempt-<attempt>-report-<report-attempt>`. The artifact contains UTF-8 `report.md` and machine-readable `report.json`, retained for 30 days.

The report records the source run/attempt, commit, branch, Beijing timestamps, Main's conclusion, job results and execution durations, abnormal steps, and links to logs and retained artifacts. Job counts are not test-case counts. Skipped/cancelled jobs remain visible; incomplete API collection produces an explicitly incomplete report and fails the report job. A successful report job means reporting succeeded, not that Main passed. Rerun jobs are scoped to the exact source attempt; the artifact inventory is run-wide and can include earlier attempts. Original evidence retains its own expiry dates.

Reporting uses a separate `workflow_run: completed` listener that checks out the default branch's report implementation and never executes or downloads code from the source run. PR and push completions do not allocate a report runner. After publishing the step summary and uploading the report artifact, scheduled (`schedule`) completions additionally use `issues: write` to maintain an automated failure tracker Issue labeled `ci:nightly-failure` with date title `<YYYY-MM-DD> Nightly CI Fail` and separate hidden failure/recovery attempt markers: a failed, cancelled, or incomplete scheduled Nightly opens a new tracker Issue (or appends a deduplicated failure comment to the open tracker Issue) only when its `(run_id, attempt)` advances past previously closed trackers' failure/recovery watermark and is not older than the latest successful scheduled `Main` run (so rerunning or delaying a report for an already-recovered or closed attempt does not open a duplicate Issue), while a scheduled Nightly that finishes `success` with complete report data posts a deduplicated recovery comment and closes the open tracker Issue only when its `(run_id, attempt)` is at least the latest failure recorded on that tracker (so delayed green reruns cannot close a newer failure). Maintainers may also close a tracker Issue manually as a false positive; a later scheduled failure then opens a fresh date-titled Issue. Manual `workflow_dispatch` runs generate reports without creating or modifying Issues. This listener becomes active after it is merged into the default branch. It does not send email or chat notifications.

## Ownership and comparison baseline

`.github/ci-paths.toml` declares independent scopes in `[suites]`, shared inputs in `[shared.*]`, hosted macOS triggers in `[macos]`, and successful Main root jobs required for each selected scope in `[checks]`. `nightly_suites` identifies native-only scopes; `[nightly_checks]` adds their prerequisites to scheduled/manual result gates. A new scope must declare its required terminal jobs.

- PRs compare their merge base to the complete head, covering all commits and excluding unrelated base changes.
- Trunk pushes compare with a successful ancestor from the same Main workflow and branch, examining up to 100 successful pushes. Failed or cancelled commits never become baselines; their unverified changes remain in the next comparison.
- Missing history, unavailable APIs or failed diffs select all scopes allowed by the event and the full Python matrix. Unknown paths also fall back conservatively.
- Git supplies the full diff, without native path-filter truncation. Disabled rename detection includes both removed and added paths.
- Root dependencies (`pyproject.toml`, `uv.lock`) conservatively cover Python runtime consumers (excluding the independent Rust `pc-mate` workspace). Every `src/**` change keeps internal-Linux coverage across `tests`, `isolated_installations`, `observability`, `evaluation`, and all pure-Linux host/SDK suites (zero hosted macOS/Windows jobs on ordinary PRs), while heavyweight multi-OS, hosted-Windows, and upgrade suites stay scoped to their actual boundaries: `openapi/**` (docs, Desktop, skill guidance, harness, and all hosts), the seven public SDK modules read by the site generator (`website`), `server/**`, `client/**`, `http/**`, and `transport.py` (SQLite `harness`), `builtin/persistence/` and `server/database_*.py` (SQLite `upgrade`, `candidate_replay`, and `harness`), `builtin/runtime/` and `src/powercontext_integration_lifecycle/**` (`windows_portability`), `cli/{zcode,pi,kimi_code}.py` (`zcode` / `kimi`), and `ops/`, `service/`, and core CLI installation entrypoints (`native`, `script_installation`, `managed_resources`, `upgrade`, `windows_portability`, and `desktop`). Full cross-platform packaging, Desktop 3-OS, hosted-Windows acceptance, and native databases remain covered by matching directory changes, dependency changes, `ci:full`, and nightly runs. Extended lock observation is manual. Historical schema capture runs SQLite for its changed inputs and all backends nightly or manually. Short seekDB lock probes run nightly or manually; extended lock observation remains manual.

For example, documentation selects website and documentation-contract checks; Cindy changes select Python regression and Cindy-package checks; persistence and migration changes retain SQLite regression and upgrade acceptance on PRs. Native database acceptance runs nightly or manually against real engines.

Helm charts select deployment-contract checks. Managed resource producers select Windows x86-64, macOS arm64 and macOS x86-64 candidate builds through Main, after quality and any selected Python tests succeed. Main calls the Linux target separately under the same scope selection; its result is optional for Main's required gate, not a manually enabled target. These builds have no independent PR trigger. Ops, service, and dependency changes retain the Windows and Linux candidate builds while deferring hosted macOS targets unless `[macos].managed_resources` inputs or unclassified paths change; unrelated core business logic, website, or Desktop UI changes do not start them. Candidate artifacts remain unqualified until the separate resource qualification process accepts them.

Shared helpers select their actual consumers: the clean-migration runner also selects upgrade acceptance, with native managed-startup required on nightly/manual runs; the pnpm cache action also selects the Python test setup and Cindy package. A path filter must follow dependencies, not only directory names.

On PRs and `master` pushes, `[macos]` gates the hosted macOS sub-jobs inside `desktop`, `managed_resources`, `native` and `script_installation` (`desktop.yml` / `macos`, `managed-resource-candidates.yml` / `macos-arm64` and `macos-x86_64`, `native-service.yml` / `macos-launchagent`, and `installation.yml` / `installation-macos`). API, root dependency, shared CLI delivery and non-macOS packaging or CI-policy changes still execute the Linux and Windows checks in those selected workflows, keeping Main's required root jobs active without allocating hosted macOS runners. Direct native macOS inputs, unclassified paths, unavailable change baselines, `ci:full`, nightly runs and manual dispatches run every selected hosted macOS job.

## Harness replay and OceanBase acceptance

The reusable E2E workflow selects replay (`harness`) separately from native snapshot, HTTP, metrics and archive regressions (`oceanbase_acceptance`).

| Changed input | PR / push replay workers | Native OceanBase acceptance |
| --- | --- | --- |
| Bub adapter or replay scenarios | SQLite | Nightly/manual |
| Native HTTP, metrics or archive test files | None | Nightly/manual |
| Shared Compose definitions or harness startup script | SQLite | Nightly/manual |
| Shared runtime, API or root dependencies | SQLite | Nightly/manual, alongside the other affected suites |

On nightly/manual runs, when both scopes are selected, their OceanBase work shares one worker and container. Database startup and capacity configuration run for either scope. Native-only changes do not allocate a SQLite replay worker or install the Bub validation environment. Selected tests and evidence must succeed; missing reports and unexpected skips fail the acceptance gate. Native JUnit results are retained independently of replay artifacts.

The OceanBase acceptance job allows 125 minutes: 15 for shared startup, 60 for native regressions, 40 for replay, and 10 for diagnostics, evidence and cleanup. Replay includes image builds and a separate full Server schema migration. SQLite replay keeps the same 40-minute step and reserves ten additional minutes for setup, evidence and cleanup. These are ceilings; unselected work is skipped. The native process deadline starts in its own step, and the setup step passes the container ID explicitly. Native report validation and upload use the same JUnit file.

Main's preflight covers repository-wide lint and formatting. Its harness validation runs `make harness-test`, retaining harness type checks, scenario tests and CLI validation, plus Compose validation. Standalone runs retain formatting through `make harness-lint`; local `make harness-check` runs both targets.

The exact test paths in `[exclusions].database` use SQLite or in-memory behavior and retain ordinary Python coverage, plus any other matching scope; `[exclusions].native` similarly exempts queue-flow observability tests that match `tests/test_service*.py` without exercising OS service managers. Their test-only edits do not start the excluded native or database suite. Remove an exclusion if that file gains native cases. Exclusions cannot suppress another changed file, shared fixtures, shared runtime selection or the full fallback. Selected upgrade acceptance runs all 4 SQLite configurations on PRs/pushes and all 12 configurations nightly.

These rules reduce unnecessary work for local changes. Shared-runtime and CI-policy changes retain broad coverage; runner minutes and queue latency require measurement after rollout.

## Dependency cache storage

Harbor task containers have their own filesystems; restoring a dependency snapshot in the runner does not populate their apt, pip or uv caches. Internal runners can provide `PC_CI_PACKAGE_CACHE_ENDPOINT` for the shared [package download service](https://github.com/oceanbase/powercontext/blob/master/deploy/ci-package-cache/README.md). The harness forwards this endpoint through Compose and uses it for Debian repositories and the Python index. Fresh containers still run their real installers with empty client caches. The service retains complete package files on persistent storage, coalesces concurrent misses for the same file, and owns mirror-to-official fallback. Mutable package indexes revalidate with upstream ETag or Last-Modified values, reusing unchanged bodies and fetching changed indexes so new versions remain visible; package hashes and signed Debian metadata remain unchanged. These explicit helper paths remain supported and share object storage with the transparent routes described in [automatic download coverage](#automatic-download-coverage). The service caches supported downloads, not installed environments or arbitrary URLs.

The shared cache actions select an S3-compatible backend when a self-hosted Linux runner provides `PC_CI_CACHE_ENDPOINT`. The runner Pod supplies the following configuration; workflow files do not contain service addresses or credentials.

| Variable | Meaning |
| --- | --- |
| `PC_CI_CACHE_ENDPOINT` | Internal S3-compatible service endpoint |
| `PC_CI_CACHE_BUCKET` | Existing cache bucket |
| `PC_CI_CACHE_ACCESS_KEY` | Access key supplied by runner configuration |
| `PC_CI_CACHE_SECRET_KEY` | Secret key supplied by runner configuration |
| `PC_CI_CACHE_REGION` | Optional signing region; defaults to `us-east-1` |

The backend helper reads the inherited Pod environment and exposes `backend` as `s3` or `github` before cache steps run. An internal endpoint with missing required settings fails configuration validation. With no endpoint, the shared actions retain GitHub caching. Windows, macOS and GitHub-hosted jobs retain their existing cache backend, including the hosted Docker build cache. Artifact upload and download also remain on GitHub.

Internal caches use `runs-on/cache` to store dependency and tool snapshots. Python, pnpm, npm, pip, Cargo, Go, mise, OpenAPI generator and pre-commit caches use the shared actions in the migrated jobs. Dependency installation and pre-commit environment preparation save their snapshots before checks run; Rust saves also run after ordinary test failures. Restored Rust snapshots retain third-party compiled dependencies, while workspace crates are rebuilt so embedded inputs outside the workspace cannot leave stale binaries. Restore invalidates workspace fingerprints and build-script outputs without resolving registry dependencies, so an incomplete registry index or a mirror configured later cannot block cache restoration. Cancellation or runner termination can prevent a save. GitHub cache objects are not copied automatically; packages absent from both the internal cache and runner image still download from package registries. Cache hits transfer contents from the internal service.

The npm helper keys content downloads by the actual Node/npm versions and dependency files or pinned package specifications. It does not restore installed packages. Bundle builds cache pip HTTP responses using the Python/pip versions and exported requirements; locally built wheels remain outside the shared snapshot. Gateway TCK jobs also cache upstream source checkouts at their pinned revisions. Preparation populates these caches before tests; the normal installation, source revision checks, builds and tests still run.

Bundle preparation installs pinned packaging tools in an isolated environment and caches their original wheels separately. Its dependency cache uses the original requirement exports, tool pins and the builder's actual Python/pip versions. Compatible locked wheels take priority; otherwise a verified locked source archive is built offline with those tools. Source builds have no package/version allowlist, and missing backends fail without installing extra tools. Each bundle retains the original exports and source-to-wheel provenance, and its installation requirements contain the hashes of the resulting wheels after checking their package identities against the verified inputs. Rebuilding a wheel does not change the download-cache identity or publish that wheel to the shared download cache.

Linux managed-resource candidates separately cache build-host Python downloads, digest-addressed original input files and Cargo dependencies/third-party compilation. Input snapshots include the platform, target, original lock and interpreter/build-tool pins; every restored input is rehashed. The package service serves the pinned Python interpreter and package files, Ubuntu repositories and Rust distribution paths, with mirror and official-source fallback. Matching preinstalled Rust toolchains are reused. After restoring the Cargo snapshot, a separate locked fetch uses the rsproxy sparse index and falls back to the original crates.io configuration on download failure; the native test uses the selected configuration without retrying failed tests. The temporary mirror configuration is outside the cached Cargo directories. Preparation still builds the current Git source and source distributions, and acceptance still produces two fresh offline/hash-locked candidates, compares their bytes and runs the real native Ops bundle. Prepared inputs, installed environments and candidate outputs are not shared caches. Candidate artifacts and diagnostics remain on GitHub for contributors to inspect.

Linux candidate checks require a real systemd user manager. `ci_native_user_manager.py` starts one through the runner Pod's existing Docker daemon, using the digest-pinned runner image provided by the runner environment as `PC_CI_NATIVE_MANAGER_IMAGE`. The manager has its own PID and cgroup namespaces and shares the Pod network and work directory. Its `dbus-user-session` installation uses the existing Ubuntu cache or mirror with official-source fallback. Both the inner manager and outer native dependency setup explicitly bypass APT proxies for the cache or mirror host, because Docker-injected proxy settings can include CIDR bypass entries that APT does not recognize; other repositories retain their configured proxy. The outer tests receive a real, private runtime directory owned by their user, exposing only the actual session bus; no cross-namespace private manager socket is exposed. The original Python and Rust checks still execute in the runner and retain their native support assertions. Startup failures clean up the helper's own resources, and an always-run cleanup removes the recorded container and runtime directories after diagnostics. This setup does not modify worker-host services or add resource caps.

Internal Linux images can contain the pinned `license-eye` executable and `skill-up` release under `/opt/powercontext-ci-tools`. The workflows reuse the matching installed tool and retain their existing download or build path when it is absent. Helm likewise reuses the required installed version.

Docker image caching is separate from dependency snapshots. Runner configuration can supply `PC_CI_OCEANBASE_435_IMAGE` and `PC_CI_OCEANBASE_442_IMAGE` with internal copies of the corresponding pinned OceanBase images. It can also supply `PC_CI_DOCKER_REGISTRY_MIRROR` for the Docker Hub mirror used by the nested E2E daemon; the outer runner daemon needs its own mirror configuration. The nested harness accepts `POWERCONTEXT_E2E_DOCKER_REGISTRY_MIRROR` directly. Without these settings, existing public image references and daemon behavior remain in effect. When configuring an explicitly stored image copy, verify its platform digest. Ordinary supported public Docker Hub pulls use the infrastructure pull-through cache on demand; new jobs do not need image-prewarming steps. Independently nested daemons still need their own validated mirror configuration.

The internal mise cache also stores its bootstrap binary, version record and signed checksum files in a separate snapshot. It restores this snapshot after the installed tools, so an older tool snapshot cannot remove the bootstrap files. The pinned upstream action still verifies the cached binary locally, installs project tools and exports the environment. An exact installed-tools hit does not prevent saving a missing bootstrap snapshot; an explicit mise version selects its own bootstrap key. Only complete bootstrap snapshots are published. Missing checksum files skip the cache write without failing successful tool setup.

Ordinary CI uses local `./.github/actions/` helpers from its source checkout, including nested helpers, so resolving them does not download a second repository archive. Historical-source bundle builds and Gateway distribution tool setup retain top-level `$/` references: these helpers are self-contained and load tooling relative to their own action directory while fingerprinting the requested source checkout. This requires GitHub.com and runner 2.336.0 or newer; see GitHub's [self-repository action reference announcement](https://github.blog/changelog/2026-07-30-reference-same-repository-actions-with-self-repository-syntax/).

Internal runners do not prewarm the repository archive before each job. The runner downloads an archive only when resolving a remote action reference. Older workflow revisions with nested `$/` references continue to use that native download path, which can be served by the runner infrastructure's download cache; it does not imply a fresh public-network transfer. Historical-source bundle builds keep their workflow-version tools. Verify the infrastructure's supported paths instead of assuming arbitrary URLs are cached.

The cache service must have storage that outlives worker reclamation and be reachable from every runner Pod. The helper bypasses the outbound proxy for the endpoint host. Service deployment, bucket provisioning and persistent storage are infrastructure configuration; repository workflows do not create them. Validate a save and restore from different Pods, verify persistence after worker removal, and compare dependency-install duration on real CI runs. YAML validation alone does not establish backend availability or a performance improvement.

## Parallelism and cancellation budgets

| Matrix | Maximum parallel jobs per run | Failure behavior |
| --- | --- | --- |
| Python tests | Available runners | Preserve results from all selected combinations |
| Isolated installations, one job per Python version | Available runners | Attempt every role within a job; a failed job cancels the other Python job if still running |
| Installed-release upgrades | Available runners | Preserve all cases and complete evidence collection |
| OceanBase clean-migration shards | Available runners | Preserve all shards and completeness checks |
| Candidate replay | Available runners | Preserve every backend result |
| Historical schema capture | Available runners | Preserve every configuration result |
| Managed resource candidates | Linux schedules independently on available runners; the separate Windows/macOS matrix allows up to 2 | Preserve every selected target; the separate Linux result does not block Main's required gate |

Internal Linux jobs should use available runner capacity without arbitrary `max-parallel` caps. The table records current workflow settings; the hosted candidate limit does not apply to the independent Linux job. Each internal runner runs in its own Pod, scheduled using complete Pod resource requests without overselling. Pending demand drives worker scaling up to the configured pool capacity. Hosted exceptions and independent fork-repository fallbacks remain subject to GitHub-hosted limits. A larger `max-parallel` value does not create jobs or worker capacity.

Do not add conservative `maxRunners` settings, hard-coded test-worker counts or fixed reserves that leave usable resources idle. A workload-specific bound needs a correctness requirement or measured resource constraint. Check workflow settings, runner-pool configuration and test commands together, and size resources from observations. Correctness dependencies, obsolete-run cancellation and deliberate fail-fast policies are valid controls with different purposes; they are not arbitrary resource throttles.

`max-parallel` bounds one matrix run, not the repository or organization. Do not place unrelated PRs in a normal concurrency group as a global semaphore: the default group retains only one pending run and replaces other waiting work. Release publication must not share a cancellable PR group.

A concurrency cap does not remove work and can lengthen one PR's completion time. Queue reduction comes from skipping unrelated scopes, eliminating duplicate entries, grouping short checks on one runner, reusing installation builds, using the smaller PR compatibility matrix and cancelling superseded runs. Runtime and CI-policy changes still require broad acceptance, so their completion time remains sensitive to organization capacity.

Use existing pools according to measured workload needs, accounting for other repositories that share them. Native Windows/macOS capacity remains separate. Create and verify any new label or pool before changing `runs-on`; nonexistent labels only queue indefinitely. Pool separation must address an observed scheduling or capability need, without fixed precautionary reserves.

These rollout tasks require organization administration. Workflow code does not change paid plans, budgets, runner groups or organization concurrency:

1. Inspect organization Settings → Actions → Runners for active jobs, total/OS limits and other repositories' usage. Check billing, budgets and service availability as well.
2. For internal Linux jobs, inspect allocatable node resources, complete Pod requests, pending reasons and scaling status. Compare these with each job's actual CPU and memory peaks over its lifetime before resizing; fully allocated CPU requests do not mean actual CPU usage is full.
3. After merging and validating the workflows, require the stable `CI result` check while preserving existing review requirements. The quality job's displayed check name is `CI preflight`; license and scope validation are its steps, rather than separate status checks. Replace required-check rules that still name the old quality, license or scope checks. Reusable workflow check names acquire Main caller prefixes, so external status-check rules must be reconciled.

See GitHub's [concurrency semantics](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency) and [organization job and capacity monitoring](https://docs.github.com/en/actions/how-tos/manage-runners/github-hosted-runners/view-current-jobs).

## Terminal gates

`CI result` depends on every Main root job. Any failure or cancellation blocks it. Root jobs required by selected scopes must succeed: unexpected skipping or missing results also block. Only jobs excluded by scope or by the database execution schedule may skip. A skipped nightly native prerequisite still fails the gate.

`Upgrade release gate` runs after successful preflight. It accepts skipped acceptance only when scope selection explicitly excludes upgrades. Selected acceptance must succeed: SQLite on PRs/pushes, the full matrix nightly. Cancelled runs allocate no new summary-gate runners; necessary in-job cleanup and diagnostics retain `always()`. Publication still checks the complete upgrade matrix and evidence files independently of path selection.

The upgrade evidence collector runs after ordinary case failures so missing or failed evidence cannot pass; it stops on workflow cancellation. Harness acceptance explicitly checks successful validation with a cancellation-aware condition, so skipping the redundant child scope detector cannot silently skip its SQLite/OceanBase matrix.

## Clearing an existing backlog

Inspect jobs, rather than treating a workflow awaiting its final summary as an entirely unstarted matrix:

```sh
python3 scripts/ci_queue_report.py --repo oceanbase/powercontext \
  --max-runs 40 --output ./ci-queue.json
```

This bounded read-only report records sample coverage and actual job states. It never cancels, retries or changes a run. `workflow_age_minutes` is the workflow's age, not an individual job's queue latency. Incomplete or failed queries are not evidence of zero backlog.

Operational sequence:

1. Compare queued work with current PR heads and state. Remove only obsolete runs for closed PRs or superseded heads. Preserve current-head checks, latest trunk verification, daily full verification and releases. Updated concurrency policy does not establish that historical runs have already been cleared.
2. For summary jobs remaining after cancellation, confirm the parent run and current PR head before removing the old run. The new cancellation predicates prevent recurrence.
3. Separate queued from running jobs, and resource requests from actual usage. Inspect internal Pod pending reasons, node capacity and scaling failures; inspect organization capacity and budgets for hosted jobs. A smaller matrix cannot replace capacity troubleshooting.
4. Locate time spent in dependency downloads, process/service startup or tests. Retain logs, browser traces and screenshots, and first reproduce Linux failures in an internal Pod or VM with aligned versions and runtime settings. Repeated external reruns hoping for green are not a diagnosis. Adjust a timeout only when measured behavior supports the new budget; preserve behavioral assertions and fix deterministic defects before rerunning.

When `pytest_ci_diagnostics` is enabled, failed setup, call and teardown reports include phase wall time, process CPU time and generation-2 GC intervals with thread CPU time and collection counts. These scalar records are retained in `failures.jsonl`; passing phases do not produce additional event output. The observer does not change GC thresholds, scheduling or deadlines. A long pause is evidence to correlate with the failed operation, not proof that GC caused the failure. Dashboard processing-fragment warnings separately identify an expired read deadline, an API read error or another `TimeoutError`.

Observe at least one full working day and one daily full validation after rollout. Track ready-PR to basic-check completion, selected jobs' queue p50/p95, actual runner minutes, consumed minutes of cancelled jobs, OS usage and failure/rerun rate. Suggested targets are basic-check p95 under five minutes and ordinary PR test-start queue p95 under ten minutes. These require capacity and runtime measurements; they are not guarantees from a code change.

To roll back coverage policy, restore the full PR matrix while retaining orchestration, scope selection and cancellation fixes. Never simultaneously enable automatic child triggers and Main calls, which would duplicate executions.

## Maintainer verification before merge

1. Check the current PR head, base, run attempt and actual checkout SHA. Distinguish the branch head, GitHub's synthetic merge and the eventual merge commit. Earlier green revisions and another branch's run do not certify newly added code or tests.
2. Inspect every selected job. A job skipped after preflight or another prerequisite failed has not passed. Preserve valid dependency ordering and fix the blocker rather than removing dependencies to conceal missing results.
3. For runner or download-path changes, verify a fresh runner and an uncached version or commit, then cache reuse from another runner. Use the shared setup and preserve cold-installation semantics. Confirm native macOS/Windows checks remain on their platforms.
4. After a fix, repeat the original scenario in an aligned environment to assess the observed intermittency, then run the affected suite. Keep failure logs and artifacts. Local fixtures or a single green run do not establish supported-host or service acceptance.
5. Refresh head and results immediately before merge. Changes to source, tests, shared setup or runner settings can invalidate earlier evidence; validate the updated merge result and record remaining gaps. Old green and selected skipped jobs do not establish acceptance.

## Validation

```sh
uv run pytest -q tests/test_ci_changes.py tests/test_ci_pipeline.py \
  tests/test_upgrade_release_gate.py tests/test_workflow_actions.py tests/test_e2e_workflow_contract.py
uv run python scripts/check_workflow_actions.py .github/workflows .github/actions
actionlint -shellcheck= -pyflakes=
```

Local checks use real Git histories, simulated Actions metadata and executable terminal-gate scripts. They validate selection, budgets and outcome contracts, not the GitHub scheduler, native operating systems or real-database acceptance. Measure throughput improvement after deployment.
