# Repository Guidelines

## Design Decisions

These rules apply to every agent working on PowerContext, including delegated agents, across design, implementation, documentation and review.

- **Keep commitments narrow.** Distinguish existing guarantees, confirmed decisions, implementation choices and proposals. Before publishing an RFC, issue, PR or review, show the contributor any new guarantees and explain which alternatives they rule out. Check examples, tables, tests and translations too. Keep unconfirmed choices open.
- **Evaluate designs independently and confirm key decisions.** Explain the user need, alternatives and tradeoffs to the human contributor directing the work. Get their explicit confirmation before adopting choices that affect architecture, public behavior, defaults, data lifecycle, security, compatibility or substantial operating costs. Routine implementation details need no sign-off.
  Even for a design on `master`, explain its original purpose, scope and fit before seeking confirmation. Respect accepted contracts within their scope. Call out any extension of optional or experimental behavior to the default path. Follow the existing [owner discussion and RFC process](docs/en/development/issue-pr-policy.md) as well.
- **Justify safeguards.** Identify the threat or failure, the trust boundary, what the safeguard actually prevents and what remains possible. Compare simpler options, including omitting or removing the mechanism. Weigh severity and likelihood against false rejections, lost work, latency, new failure modes and maintenance. Assess default and opt-in use separately. Revisit the premise when fixes keep adding state or races. Preserve required and explicitly enabled protections unless the project approves a change.

## Project Structure & Module Organization

`powercontext` is a Python package built with `uv` and Hatchling. Runtime code lives in `src/powercontext/`; keep public package exports in `src/powercontext/__init__.py` and place new modules beside related code. Tests live in `tests/`; organize focused tests around observable behavior and keep cross-component acceptance scenarios in `tests/e2e/`. Documentation is split by locale under `docs/en/` and `docs/zh/`, with RFC material in each locale's `rfcs/` directory. The Fumadocs site lives in `website/`; its generated `content/docs/`, `.generated/`, and `out/` directories are not source material. `gateway/` and `desktop/` are separate Cargo workspaces that the Python build never touches; see [Rust Gateway](#rust-gateway) below.

## Build, Test, and Development Commands

- `make install`: run `uv sync` and install `prek` hooks.
- `make skills-install`: install the recommended agent skills pinned in `skills-lock.json`; requires `npx` and a Codex restart.
- `make check`: verify the lock file, run all pre-commit hooks, and run `ty check`.
- `make test`: run `pytest` with doctest support.
- `tox`: run tests and type checks across Python 3.11, 3.12, 3.13, and 3.14.
- `make build`: clean `dist/` and build the wheel.
- `make docs-test`: lint and build the static website, including API references.
- `make docs`: serve the Fumadocs website locally.
- `make gateway-tck`: run the pinned upstream protocol compatibility suites against the real gateway binary; requires Node, Go, Python 3.11, and network access.

## CI Workflows and Runners

Before adding or changing CI jobs, runner selection, or dependency/bootstrap setup, read the CI guide:
[English](docs/en/development/ci-scope.md) / [中文](docs/zh/development/ci-scope.md).
Start from the checked [CI examples](.github/ci-examples/) and follow the nearby
[workflow instructions](.github/workflows/AGENTS.md). Run `make ci-runners-check`
to validate the runner choices before submitting the change.

- Linux jobs in this repository, including pull requests opened from forks, use the existing internal Linux runner pools. Keep native macOS and Windows validation on GitHub-hosted runners. Reuse the relevant workflow's runner-selection pattern; document a concrete platform requirement for any hosted Linux exception. An existing `ubuntu-*` job is not a reason to copy that routing into a new job.
- Reuse shared setup, cache, and mirror helpers. Preserve dependency versions and hashes, support cache misses and upstream fallback, and keep deliberate cold-install tests cold. General download caching belongs in the shared infrastructure, not a manual warm-up step copied into every job.
- Internal runner Pods automatically route supported HTTP(S) downloads through shared caches, mirrors or the outbound proxy, including supported Docker containers and BuildKit builds. Consult the CI guide's download support table before adding a dependency; a reachable URL is not proof of cache coverage. Keep runner-provided network and trust configuration. For a new download source or client outside the supported paths, mention @frf12 in the PR or an issue with the public source URL, pinned version/hash, download command and execution context so infrastructure support can be added centrally. Do not work around a missing route with per-job prewarming, a private proxy, disabled TLS verification or a move to hosted Linux.
- Size resource requests from measurements and account for the complete runner Pod without overselling. Let available capacity schedule independent work; do not add arbitrary `max-parallel`, `maxRunners`, fixed worker counts, or reserved capacity as a precaution. Preserve ordering or serialization required by the test's actual correctness contract.
- Diagnose queue time, dependency downloads, process startup, and test execution separately. Preserve logs and browser traces, and reproduce runner-specific failures in an equivalent Pod or VM. Do not repeatedly consume hosted runners to seek a green result, weaken assertions, or raise timeouts without evidence of the cause and required budget.
- Validate the current PR head and its tested merge result. Earlier green runs do not validate later changes; a selected job skipped because an upstream job failed has not passed. Report incomplete or skipped validation explicitly before recommending a merge.

## Rust Gateway

`gateway/` is an independent Cargo workspace of seven crates behind its own manifest. Every command needs `--manifest-path gateway/Cargo.toml`; `gateway/Cargo.lock` is checked in, so add `--locked` to every build, test, and lint invocation. CI pins the toolchain to 1.95.0, and the workspace is edition 2021.

```bash
cargo fmt --manifest-path gateway/Cargo.toml --all --check
cargo clippy --locked --manifest-path gateway/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path gateway/Cargo.toml --workspace
```

`gateway/README.md` is the authoritative description of the per-request pipeline, the crate layout, the environment contract, and the test boundaries. Read it before changing ingress, transport, or the two-phase gate.

The gateway owns the model traffic boundary and nothing else. These invariants are not implementation preferences:

- **No policy in the gateway.** Core decides admission, privacy, and capacity; the gateway executes a verdict and never infers one. HTTP success from an upstream call is not approval, and an unknown or unparseable verdict never becomes allow.
- **Two-phase gating with bound identities.** `check(before_send)` gates the bytes that leave and `check(before_release)` gates what the client sees; the release call must carry the binding the send phase returned. A block or withhold sends zero bytes, and a refuse releases nothing and cancels upstream.
- **Retries are deterministic-failure-only.** Connection-refused-class failures retry under a single owner. An indeterminate outcome after hand-off (timeout, truncated response) is surfaced as indeterminate and never re-sent, because a re-send may be billed twice.
- **Injected context is byte-exact.** Prepared context is injected verbatim and its exact byte range declared; changing one byte invalidates Core's reuse binding. Injection stays tail-only so the client-owned history prefix remains byte-stable for upstream prefix caching.
- **Credentials are server-side only.** They come from environment variables, are never read from request fields, and never enter a check payload. `PC_GATEWAY_API_KEY` protects only the two model routes and does not replace Core authentication.
- **Evidence is body-free.** Never add request or response bodies, prompts, model output, vectors, credentials, or socket paths to evidence records or tracing.

A panic on a request path is a defect: a malformed upstream or Core response must produce a handled error, never a crash. Prefer `?`, or an `expect` whose message states the invariant. Return upstream status codes and `Content-Type` unchanged; masking a provider error as 200 is a correctness failure.

Scripted Core verdicts and fixture provider responses verify local handling only. They do not establish real-Core, real-provider, or host acceptance, so state which of these a change was actually exercised against.

## Agent Skills

Use an available skill only when it matches the current task, and read its `SKILL.md` before applying it. Recommended skills are pinned in `skills-lock.json`; contributors can install them before a new Codex session with `make skills-install`.

## Coding Style & Naming Conventions

Target Python 3.11+. Use PEP 8 naming: modules and functions in `snake_case`, classes in `PascalCase`, constants in `UPPER_SNAKE_CASE`. Ruff enforces formatting and linting with a 120-character line length; run `uv run prek run -a` before committing if you do not use the installed hooks. Keep comments focused on non-obvious intent rather than restating code.

Rust formatting is plain `rustfmt` with no project overrides, and clippy must pass with `-D warnings`. Every Rust source file carries the Apache-2.0 header that `.licenserc.yaml` checks. Keep module boundaries aligned with the crate responsibilities in `gateway/README.md` instead of reaching across crates.

## Observability Changes

Before adding or changing operational logs, metrics, or spans, read the developer guide:
[English](docs/en/development/observability.md) / [中文](docs/zh/development/observability.md).
The operational field contract is documented in [Logs, metrics, and tracing](docs/en/docs/operate/observability.md).

- Use the owning boundary's stable operation, unit, outcome, and error vocabulary. Emit operational logs through `log_safely`; logging failure must not change business results or suppress cancellation.
- Reuse bound request/trace/worker identity. Do not invent request IDs for scheduled work or put execution identities in metric labels.
- Register new structured fields in the appropriate allowlist, document their meaning and units in both locales, and verify their JSON/console output. Arbitrary extras are not a supported output contract.
- Exclude content, queries, prompts, model responses, vectors, credentials, and sensitive paths. Review exception values before including a traceback; do not dump provider or database errors indiscriminately.
- Keep logging configuration owned by the Server or embedding application. Preserve unconfigured SDK behavior; verify process-boundary claims with real spawned workers.

## Design and Implementation

- Follow [Desktop Design](desktop/DESIGN.md) when designing or implementing Desktop UI and UX, including component styling, interaction patterns, and accessibility.
- Start from the current contract and relevant RFC. Change public APIs only as required by the task and avoid unrelated refactors. Do not weaken behavior tests to accommodate an implementation shortcut.
- Keep domain rules in the runtime or Artifact service that owns them. Transport and host adapters should translate their inputs and outputs without inventing different domain behavior.
- Extract helpers for cohesive responsibilities, such as an invariant, algorithm, protocol encoding, or state transition. Share code when callers have the same contract and failure semantics. Similar syntax or a few repeated lines is not enough; avoid forwarding helpers and intermediate types that only scatter an operation across files.
- Keep operation-specific validation, request construction, and error handling near their owning boundary. Do not add unrelated branches to a shared helper just to reuse it.
- Make identity and state transitions explicit. Keep retries, persisted state, and recovery consistent with the promised idempotency and delivery behavior. A successful write must remain usable through its supported read path.
- Choose compatibility deliberately. Unsupported formats may be rejected clearly before acceptance or writes; supported formats must work through serialization, persistence, readback, and reuse. Define the handling of existing records and version conflicts. Keep documentation and compatibility claims consistent with that choice.
- Keep authoritative records distinct from derived projections. Rebuilding derived state must preserve exact identities and historical evidence rather than silently assigning today's interpretation to old data.
- Account for work and storage costs at the expected scale. Identify whole-collection scans or rewrites on incremental operations, and measure their impact before claiming a performance improvement or acceptable cost.

Use [REVIEW.md](REVIEW.md) when reviewing changes or triaging review feedback. Address defects reachable through supported public interfaces, valid configuration, and supported deployment or upgrade modes; do not report or add defensive code for scenarios that require code injection or monkeypatching, mutate private state or internal invariants directly, or depend on contrived conditions virtually impossible in real usage—especially when a defensive fix would add hot-path cost, lock contention, or cross-boundary complexity.

## Database Migrations

Read the migration guide before changing managed storage:
[English](docs/en/docs/operate/database-migrations.md) / [中文](docs/zh/docs/operate/database-migrations.md).

- Schema changes accumulate in one unpublished Server revision `000`, using
  `server_resources/versions/000.py` and the matching `mysql/versions/000.py` under
  `src/powercontext/builtin/persistence/migrations/`. Its `down_revision` is the last frozen head.
  Create this draft only when storage changes; subsequent PRs edit the same draft rather than add revisions.
- Keep SQL, snapshots, native recovery layouts, domain tasks and all source/profile registrations in sync.
  Give draft-owned resources names containing `000` (for example `schemas/sqlite-000.json`), and use
  literal revision IDs and resource paths so the freeze tool can update references safely.
  Never change frozen scripts or dependencies to accommodate a draft.
- Before merging, update against master, reconcile conflicts in the cumulative SQL and registrations,
  and pass CI on the merged result. CI validates the chain, checks frozen history against the PR base,
  replays registered SQLite sources and runs the selected installed-release upgrade acceptance.
  Repository administrators must require these checks and an up-to-date branch or merge queue.
- When adopting the cumulative workflow, keep legacy revisions already in the master baseline unchanged.
  Unmerged PRs with unpublished sequence/PR-named revisions must update against master and fold only
  their remaining changes into the shared `000`, creating it after the latest frozen head if absent.
  Reconcile SQL, resources, fingerprints, native layouts and all source/profile registrations with any
  existing draft; remove the superseded unpublished entries and rebuild affected development databases.
  Run baseline comparison and migration CI on the merged result. PR creation time grants no exemption;
  an open PR need not merge before this policy. Never rename a published revision.
- Only released-version upgrades are supported. A database or recovery plan created by unpublished `000`
  is disposable: rebuild it when the draft changes or freezes. Do not stamp it as a released revision.
- Release PRs run `make version-bump VERSION=X.Y.Z`, then `make schema-freeze VERSION=X.Y.Z`.
  Freezing renames `000` to `vX_Y_Z`, including owned paths and registrations, and refreshes the
  persistence digest after validating unchanged frozen history. Review the compatibility rationale,
  record the version/head in release notes, and pass `make release-check` and artifact upgrade acceptance.
  Publication rejects unfrozen drafts. No pending schema change means no new revision.
- After release, the next schema PR starts a new `000` after the frozen head. Published revisions,
  including legacy sequence and PR-based names, retain their identities and resources permanently.

## Generated API Contract

`openapi/powercontext.yaml` is the source of truth for the HTTP API contract. The Python sources in `src/powercontext/http/_generated/` are checked in; do not edit them by hand. After changing the contract, run `make api-generate` and `make contract-test`.

## Generated Integration Helpers

`src/powercontext_integration_lifecycle/` is the source of the helpers that copy-installed Python plugins ship. The helpers may import only the standard library and must run on Python 3.9, because Claude Code runs its hooks with the `python3` on `PATH`. `integrations/lifecycle/` is the source of the TypeScript helpers that the DSH, OpenClaw, OpenCode, and Pi plugins ship. They may import only Node.js built-in modules, because the plugins do not share their dependencies. A lifecycle source may also use `import type` for a sibling module that every target plugin has; the generator checks every target has it, and value imports from siblings remain forbidden. Kimi Code and ZCode run their hooks as plain JavaScript, so the generator writes them `.mjs` copies with the types removed; a helper they ship may use TypeScript only for parameter types made of names, arrays, and unions and for return types, both on one-line function signatures, and for `as const` after a closing bracket, and may not use template literals or non-ASCII characters, `\`, or `#` outside strings, regular expressions, and comments. The generator refuses other TypeScript that it recognizes, and any `/` it cannot classify. Their copies under `integrations/` are checked in; do not edit them by hand. After changing the source, run `make integration-lifecycle`; `make check` rejects a stale copy.

## Testing Guidelines

Use `pytest`; name test files `test_*.py` and test functions `test_*`. Tests must protect observable behavior or a specific regression; complexity alone is not a reason to add one:

- Put focused behavior tests in `tests/` and assert through public interfaces.
- Put cross-component acceptance scenarios in `tests/e2e/`; they should remain valid across internal rewrites.
- Add a regression test when fixing a defect that is likely to recur. Reproduce the failure and preserve the externally observable behavior that was previously wrong.
- Do not freeze implementation details such as import graphs, module ownership, dependency lists, buffer sizes, private call order, or call counts unless they express an external budget or idempotency guarantee.
- Do not exhaustively mock and test internal errors that an abstraction deliberately normalizes. Cover an internal error separately only when it produces distinct observable behavior.
- Do not test a straightforward script solely to increase coverage. If its correctness is evident from reading it end to end and it has no meaningful external behavior or known regression, extra tests add noise rather than confidence.

Include doctests when public examples are useful. For changes that affect supported Python versions, prefer `tox` before opening a PR. Tests may use plain `assert`; Ruff allows `S101` under `tests/`.

Run focused checks first and expand based on affected behavior. For claims about an external backend or host, distinguish actual execution from mocks, emulators, and direct hook invocation. Simulated inputs verify local handling; they do not establish that a real service produces those inputs or that a host supports the complete workflow.

## Public Documentation Content

This is a public repository, and merged content is a permanent public record. Never put external customer, user, partner, or internal project names, or Ant Group / Alibaba internal links that require corporate SSO (especially links to `yuque.antfin.com/...`), into docs, RFCs, examples, comments, or PR/issue text. Reference public GitHub issues, PRs, RFCs, or upstream documentation instead; if a requirement is not public, describe it in neutral terms. Keep `docs/en/` and `docs/zh/` identical in wording, field labels, and references, including any redaction. See the "Write Documentation" section of `CONTRIBUTING.md` and the "Public content and references" sections of `docs/{en,zh}/rfcs/README.md`.

## Blog Publishing and i18n

Keep blog changes scoped to the blog. Preserve the existing appearance, navigation,
content, and behavior of non-blog pages. Load blog styles and scripts only on blog
pages, and keep blog publishing instructions under `docs/{en,zh}/blog/`.

When the user supplies a blog post as Markdown, prepare both `docs/zh/blog/posts/` and
`docs/en/blog/posts/` versions. Translate the supplied language faithfully; preserve code,
commands, links, and technical meaning. The user need not supply a translation or complete
front matter. Derive the summary and stable slug from the article, reuse known author profiles,
and ask only for missing facts such as a new author's identity or photo; never invent them.

Diagrams in posts are static HTML figures, not image files; follow
[`.claude/skills/blog-figures/SKILL.md`](.claude/skills/blog-figures/SKILL.md) to add or change one.

Keep counterpart posts at matching relative paths with identical slugs, publication/update
dates, author IDs, draft status, and pin status. Localize titles, summaries, body text,
category names, and author biographies; share author photos and article assets. Apply edits
to both languages together. Check blog i18n and pagination with
`uv run pytest tests/e2e/test_blog_site.py -q` and run `make docs-test` before delivery.
Preparing content does not by itself authorize a production deployment.

## Deliverables

Write page metadata and content as literal UTF-8 text. Use Chinese characters directly instead of Unicode escape sequences. Preserve non-ASCII text when serializing documentation metadata to JSON.

Write deliverables as self-contained, final-state artifacts. Incorporate requested feedback directly into the artifact. Do not refer to drafts, versions, review rounds, prior wording, superseded decisions, or the editing process unless the user explicitly requests a changelog, history, or decision record.

## Commit & Pull Request Guidelines

Recent history uses short Conventional Commit-style subjects, such as `feat: init powercontext`, `feat(website): establish new site style and structure`, and `chore(github): add more templates for PRs and issues`. Keep the subject concise and scoped.

Pull requests should link the relevant issue or RFC, explain the rationale, summarize behavior/API/docs/test changes, call out user-facing or breaking changes, list validation commands, and include the AI usage statement requested by `.github/pull_request_template.md`.

## Security & Configuration Tips

Do not commit secrets, local virtual environments, caches, `.powercontext/`, `dist/`, or generated website output. Keep dependency changes reflected in `uv.lock`, and use `make check` to catch lock drift before review.
