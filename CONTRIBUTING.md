# Contributing to `powercontext`

Contributions are welcome, and they are greatly appreciated!
Every little bit helps, and credit will always be given.

You can contribute in many ways:

For module contacts, see [MAINTAINERS.md](MAINTAINERS.md). Read the
[issue and PR collaboration policy](docs/en/development/issue-pr-policy.md)
([中文](docs/zh/development/issue-pr-policy.md)) for response targets, review decisions and handoffs.

## Where Your Help Matters Most

We welcome thoughtful contributions and honest feedback—whether written by hand
or prepared with AI assistance—grounded in **real use and real needs** in
PowerContext (actual usage, deployments, performance/resource testing, or
downstream integrations). Proven patterns from mature peer projects and
specifications are welcome too when they solve a concrete need you ran into in
PowerContext.

Every issue and pull request works best with a human contributor who
understands the change, verifies it honestly, and can follow through on review.
We discourage using agents to scan the repository for speculative issues or PRs
(such as defensive hardening, synthetic edge cases disconnected from real
workloads, boilerplate churn, or unaligned extensions), or to automatically
pick up issues before a human steps up to own the work and maintainers align on
untriaged or non-trivial scope.

To keep maintainer review bandwidth focused on grounded work, **issues and pull
requests without a clear real-world use case in PowerContext—or without a
responsive human owner—may be closed without feedback.** If you are unsure
whether an idea or finding is worth tracking, [Discussions](https://github.com/oceanbase/powercontext/discussions)
is always a great place to start.

# Types of Contributions

## Report Bugs

Report bugs at https://github.com/oceanbase/powercontext/issues

If you are reporting a bug, please include:

- Your operating system name and version.
- Any details about your local setup that might be helpful in troubleshooting.
- Detailed steps to reproduce the bug.

## Fix Bugs

Look through the GitHub issues for bugs.
Anything tagged with "bug" and "help wanted" is open to whoever wants to implement a fix for it.

## Implement Features

Look through the GitHub issues for features.
Anything tagged with "enhancement" and "help wanted" is open to whoever wants to implement it.

Dashboard contributors should follow the [implementation and verification baseline](docs/en/development/dashboard.md) ([中文](docs/zh/development/dashboard.md)).

For release preparation, use the [version update and release guide](docs/en/development/releasing.md)
([中文](docs/zh/development/releasing.md)). It documents the Makefile commands and the versions managed independently.

## Write Documentation

powercontext could always use more documentation, whether as part of the official docs, in docstrings, or even on the web in blog posts, articles, and such.

This is a public repository, and merged content becomes a permanent public record. Documentation, RFCs, examples, code comments, and PR/issue descriptions must all be readable and meaningful to external contributors:

- Do not name external customers, users, partners, or their internal projects. Describe the requirement in neutral terms instead, such as "a deployment that needs manual topic writes". Do not include such a name in one locale while omitting it from the other.
- Do not link to Ant Group / Alibaba internal documents or any resource that requires corporate SSO, in particular links to `yuque.antfin.com/...`. Other intranet domains, private document IDs, and internal chat or ticket links follow the same rule.
- Reference sources everyone can open: a public GitHub issue, PR, RFC, or upstream public documentation. If a requirement is not public, summarize the relevant part in the document instead of linking to it.
- Keep `docs/en/` and `docs/zh/` in sync, including headings, field labels, and link text. Apply every redaction or wording change to both locales.

RFC-specific rules (allowed header fields, reference handling, and a pre-submit check) are in the [RFC guidelines](docs/en/rfcs/README.md) ([中文](docs/zh/rfcs/README.md)).

## Submit Feedback

The best way to send feedback is to file an issue at https://github.com/oceanbase/powercontext/issues.

If you are proposing a new feature:

- Explain in detail how it would work.
- Keep the scope as narrow as possible, to make it easier to implement.
- Remember that this is a volunteer-driven project, and that contributions
  are welcome :)

# Get Started!

Ready to contribute? Here's how to set up `powercontext` for local development.
Please note this documentation assumes you already have `uv` and `Git` installed and ready to go.

1. Fork the `powercontext` repo on GitHub.

2. Clone your fork locally:

```bash
cd <directory_in_which_repo_should_be_created>
git clone git@github.com:YOUR_NAME/powercontext.git
```

3. Navigate into the repository:

```bash
cd powercontext
```

Then install the development environment and Git hooks:

```bash
make install
```

Recommended Codex skills are optional and are not required to build or test the project. If you have `npx`
available, install the skills pinned in `skills-lock.json` before starting a new Codex session:

```bash
make skills-install
```

4. Create a branch for local development:

```bash
git checkout -b name-of-your-bugfix-or-feature
```

Now you can make your changes locally.

For CI changes, start with the [job examples](.github/ci-examples/) and the
[CI guide](docs/en/development/ci-scope.md) ([中文](docs/zh/development/ci-scope.md)).
They show the internal Linux pools, native macOS/Windows matrix entries, and the
shared dependency setup, caches and mirrors. Runner configuration provides the
infrastructure settings, including for fork PRs targeting this repository.

5. Run the checks that match the change:

```bash
make check
make unit-test
```

Use `make e2e-test` for cross-component behavior, `make contract-test` for OpenAPI changes, and
`make docs-test` for documentation changes. `make test` runs the complete pytest suite. These pytest targets
spread tests across one worker per CPU with pytest-xdist; pass `PYTEST_WORKERS=0` to run them in a single process,
for example when debugging with `pdb`.

For workflow changes, run `make ci-runners-check` for focused runner validation;
`make check` includes it. Check the actual matrix and called workflow as well as
the caller. The validator reports the job and runner to correct and links the
guide and examples.

Before raising a pull request you should also run tox when a change may affect supported Python versions.
This requires you to have the relevant Python versions installed. The same version matrix runs in CI.

6. Commit your changes and push your branch to GitHub:

```bash
git add .
git commit -m "Your detailed description of your changes."
git push origin name-of-your-bugfix-or-feature
```

7. Submit a pull request through the GitHub website.

# Pull Request Guidelines

## CI workflows and runner selection

Read the [CI guide](docs/en/development/ci-scope.md) ([中文](docs/zh/development/ci-scope.md))
before adding jobs or changing runner selection, dependency installation, caching, or test concurrency.
Use the [checked examples](.github/ci-examples/) as the starting point for a new job.
Linux jobs for this repository use the internal runner pools, including CI for pull requests opened from forks;
native macOS and Windows checks continue on GitHub-hosted runners. The guide explains the pool choices,
documented exceptions, shared cache and mirror helpers, and failure diagnosis.

When reporting validation, identify the tested commit and selected jobs. A successful run on an earlier
commit or a job skipped after an upstream failure does not validate newly added behavior.

## OceanBase migration acceptance

The E2E harness runs Scope search migrations, background listener lifecycle, clean
Atomic Memory migrations, managed startup consistency, and long-query acceptance
on three isolated OceanBase runners. Every group collects and validates its full
test collection before selecting zero-based shard `INDEX/COUNT`. Cases within each shard still run
serially in separate pytest processes; skips and failures fail the shard.

With the migration OceanBase URL configured as in `.github/workflows/e2e-harness.yml`,
reproduce the clean migration part of one shard with:

```bash
uv run --locked python scripts/run_atomic_memory_clean_migration.py \
  oceanbase --shard 0/3 --output .powercontext/migration-shard-0/clean-migration
```

Omit `--shard` to run the complete collection. Use `--tests` to select the other
groups' files from the workflow, or `--collect-only` to inspect the full collection
without running cases. Every invocation writes `summary.json`; only successful
execution, including a legitimately empty shard, marks the report complete.

The aggregate check retains the name `Atomic Memory clean migration (OceanBase)`.
It requires all three runners to succeed and verifies that their reports cover
every collected node exactly once in each of the five groups. To verify downloaded
artifacts locally, keep each shard artifact in a separate subdirectory and run:

```bash
uv run --locked python scripts/check_atomic_memory_migration_shards.py \
  --reports .powercontext/downloaded-migration-shards --shards 3
```

Collection-only or incomplete reports cannot satisfy the aggregate check. Include
links and measured before/after job and workflow times in migration CI PRs, and
report runner queue time separately from execution time.

## Submission checklist

Before you submit a pull request, check that it meets these guidelines:

1. Add behavior tests for new externally observable behavior. Add a regression test when a defect is likely to
   recur. Changes that provide neither do not need tests solely for coverage.

2. If the pull request adds functionality, the docs should be updated.
   Put your new functionality into a function with a docstring, and add the feature to the list in `README.md`.
