# Code review guidelines

Apply [AGENTS.md](AGENTS.md) and the affected contract. Focus on defects introduced by the change and decisions the author needs to make.

## Establish the behavior

- Read the issue or RFC, diff, and affected callers. Follow the public operation through its persistence or integration boundary; a changed helper alone rarely explains the outcome.
- Record the reviewed commit. Check for updates and existing feedback before publishing; recheck findings affected by new commits rather than repeating resolved issues.
- Support a finding with specific inputs or state, the expected behavior, and the actual result. Prefer a small public API reproduction. A clear code path can establish a defect; distinguish it from executed evidence and hypotheses.
- Require a supported trigger path. A valid defect must be reachable through a supported public interface (HTTP, MCP, CLI, or SDK), valid configuration, and a supported deployment or upgrade mode. Do not report findings that can only be reproduced through code injection, monkeypatching, mutating private attributes or internal storage invariants directly, or contrived conditions that have no realistic path in supported production usage.
- Run relevant checks. Do not claim backend or host acceptance from a mock or a directly invoked script. Passing tests do not dismiss a demonstrated failure, and missing tests alone do not establish one.

## Separate defects from design choices

Only an owner of an affected module may submit or cancel a blocking review. Other reviewers report potential blockers
in comments and ask the corresponding owner to assess them. Only Maintainers may merge approved PRs.

As an owner, request changes for demonstrated correctness failures, such as broken authorization, invalid persisted state, lost data, or a violated API or retry contract. State the required behavior without requiring a preferred implementation.

Weigh the cost of a fix against the realistic likelihood and impact of the failure. Do not request defensive guards for contrived or virtually unreachable scenarios when the guard reintroduces lock contention, adds hot-path work, couples unrelated boundaries, or complicates normal execution.

Check which guarantee actually applies. Flag new commitments hidden in examples, tests or translations. An existing implementation on `master` alone cannot justify imposing the same constraint elsewhere. For example, if a test checks only that a new request gets fresh results, look for a separate requirement before insisting on immediate cache reclamation.

For a safeguard, explain the specific risk it reduces and the impact on valid requests, both by default and when users opt in. Check that required protections still hold. When repeated fixes create new failure modes, consider whether a simpler design could preserve the guarantee.

List alternative abstractions, versioning policies, and optimization strategies as `Design note (non-blocking)` unless they violate an established requirement. Explain the tradeoff. Quantify performance concerns and distinguish extra work from failure at a supported scale or a breached budget.

Legacy input may be rejected or supported. Neither policy is inherently a defect. Accepting input that the implementation then cannot read or reuse is a defect. Check the full chosen policy, including existing records and version conflicts; do not require backward compatibility by default.

## Check corresponding implementations

- When shared runtime or contract behavior changes, check the Python client, HTTP/MCP surfaces, storage backends, and host integrations that promise that behavior. Use [integrations/capabilities.toml](integrations/capabilities.toml) to establish host support; do not assume every surface exposes every feature.
- When one public surface adds or changes an API, open its relevant counterparts and state whether an equivalent exists. If an expected equivalent is missing, identify the gap and suggest a follow-up issue.
- For a bug fix, inspect the corresponding code path before asking for the same fix elsewhere. Name the affected path and concrete failure; do not infer a shared bug from similar code.
- Respect intentional differences in backend and host support. Do not demand unsupported capabilities or identical implementations.
- Do not raise parity notes for internal refactors, tests, or documentation changes with no shared public behavior.
- Keep possible gaps brief and label them `Possible capability gap (non-blocking)`. A verified failure of an already supported contract is a correctness issue.

## Review Rust gateway changes

- Trace the request through the two-phase gate instead of reviewing the changed function alone. A verdict not bound to the send phase, or a release that runs before `before_release` admits it, is a correctness failure however clean the surrounding code reads.
- Read the failure path before the success path. Confirm that a block or withhold emits zero bytes, that a refuse releases nothing and cancels upstream, and that an indeterminate outcome after hand-off is surfaced rather than retried.
- Treat a panic on request input as a defect. Upstream and Core responses are untrusted, so a malformed one must produce a handled error.
- Verify that injected context is byte-identical to what `prepare` returned, that its declared range matches, and that injection cannot rewrite the client-owned history prefix.
- Confirm credentials stay in environment variables and out of check payloads and evidence, and that new evidence fields exclude bodies, prompts, output, vectors, and paths.
- Separate fixtures from acceptance. A green `gateway_behaviors` or workspace run does not establish real-Core, real-provider, or host behavior.

## Write useful comments

- Write concise English: failure, evidence, required outcome. Attach each finding to the smallest relevant changed range.
- Use one thread per issue. Link equivalent affected paths instead of repeating the same comment on each implementation.
- Put correctness findings first and label design notes separately. Avoid style preferences, generic checklists, praise, and speculative edge cases without a supported failure scenario.
- Keep test pass counts and routine validation logs out of review comments. Include a failing example or material validation limit when it explains the finding.
- Keep the review body short and use inline comments for details. Only the corresponding module owner requests changes when blocking findings remain; design notes alone do not justify that verdict.
- Keep feedback local unless the user asks to publish it. When authorized, submit the review and inline comments against the reviewed commit, then verify their state and locations.
