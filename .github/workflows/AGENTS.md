# Writing CI workflows

Start with the [CI guide](../../docs/en/development/ci-scope.md)
([中文](../../docs/zh/development/ci-scope.md)) and the checked
[job examples](../ci-examples/).

- Linux jobs, including fork PRs targeting this repository, use existing internal
  pools: `powercontext-ci-light` for lightweight checks, `powercontext-ci-python`
  for Python regression suites, and `powercontext-ci-standard` for heavier builds,
  browsers and services. Keep native macOS/Windows validation on those platforms.
- Copy the relevant shared setup, installation and cache-save sequence from an
  example. Runner configuration supplies cache endpoints and credentials; new
  jobs do not need their own infrastructure credentials or prewarming steps.
- Check the runner of the executing job, including every matrix entry and the
  called workflow. A selector or caller on an internal runner does not place its
  downstream jobs there. Hosted Linux exceptions need a specific capability and
  evidence; an existing Ubuntu label is not that evidence.
- Integrate automatic checks through `Main` and the existing scope selection.
  The examples have manual triggers so copying one does not create duplicate PR
  runs. Preserve required ordering, but do not add arbitrary concurrency caps.
- Run `make ci-runners-check` before submitting workflow changes. If a new dynamic
  runner source cannot be checked, add its validation rather than skipping it.
