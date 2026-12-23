---
title: "RFC 3424: Failure classification, blocking, and recovery for memory consumption"
description: "Coordinate recovery across Servers sharing a database, isolate failures by dependency, and preserve each memory family's commit and review rules."
---

- Proposal Name: `memory_consumption_recovery`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3424](https://github.com/oceanbase/powercontext/pull/3424)

# Summary

Core classifies failures across memory consumers. Four built-in memory consumers share configurable window limits and automatically retry recoverable failures after a cooldown. When a dependency fails repeatedly across Scopes, Servers sharing a database use a dedicated table to pause affected calls and coordinate recovery. If a specific input is too large, consumers can first commit a contiguous prefix they can safely process. Each consumer keeps one cursor and its existing authorization boundaries.

# Motivation

Atomic Memory, Topic Memory, Experience, Profile, and registered consumer plugins independently process the original records (Sources) in a Scope. Each consumer advances its own cursor. A model service outage can affect several consumers at once, while a single input may exceed the limits of just one operation. Both can stall progress and require different responses.

In the [reference implementation](https://github.com/oceanbase/powercontext/tree/5f1f18b62f377e0003c3bcaf6a598971578ae6b3), ordinary background failures back off from about 30 seconds to a maximum of 30 minutes. Topic Memory also has a persistent window allowance. Exhausted windows may each need administrator approval even after service recovers. This proposal covers failure classification and bounded recovery from [#2128](https://github.com/oceanbase/powercontext/issues/2128) to detect a shared failure before many windows exhaust their allowances.

# Guide-level explanation

| Scenario | System behavior | Recovery |
| --- | --- | --- |
| A model occasionally returns invalid JSON | Stages that support correction can try once within budget, then follow the existing failure policy | A successful commit within budget allows processing to continue. Existing stop conditions still apply |
| A window is too large as a whole | Operations that support smaller windows select a shorter prefix of complete units from the same starting point | Processing resumes at the new position after the prefix commits |
| A single required input still exceeds a hard limit | The consumer keeps its cursor in place and stops sending the same oversized request to the model | The existing recovery path rechecks the conditions after the limit or input changes |
| The same deployment repeatedly returns 503 across Scopes | All participating Servers defer new calls to that deployment and keep accepted work pending. Healthy dependencies, reviews, and finalization without a model continue | After cooldown, one eligible task tries the dependency. Success starts a gradual return to normal concurrency |
| The optional Gateway prefix extraction route is unavailable | Atomic Memory can fall back to ordinary extraction, subject to its own admission checks | The next eligible use of the Gateway route after cooldown can test recovery |

Suppose three Servers share one database and use the same generation deployment with the default recovery settings. Within 60 seconds, the last five calls all return 503. Two were for Scope A on the first Server, two for Scope B on the second, and one for Scope C on the third. Together they trigger a pause. After 30 seconds, assuming no longer delay applies, any of the Servers can claim the single trial. The other Servers wait for its result before using that deployment.

Suppose a Scope has 32 records and Experience has processed the first 24. If the task outcome at position 28 is demonstrably too large, select records 25 through 27 as a separate window and commit it in full after validation. If record 28 still fails on its own, the Experience cursor stays at 27 and records 29 through 32 wait. Other consumers can proceed. After repair, Experience resumes at record 28 with the original data intact and no gaps to backfill.

# Reference-level explanation

## 1. Failure classification and handling

Reuse existing processing stages, failure reasons, and domain error codes. First check whether the result has committed and whether the executor still has authority to act. Then distinguish dependency failures, input problems, and business decisions. Neither `model_unavailable` nor `window_attempt_limit` alone identifies the root cause.

| Evidence | Action and scope of blocking |
| --- | --- |
| Explicit service failure such as 503, or rate-limit 429 | Back off and honor a valid `Retry-After` for the affected Scope and deployment. Count repeated failures of the same kind across Scopes |
| Explicit Gateway failure during prefix extraction | Count 429 or 503 without a Gateway decision, 503 with `gateway_shutdown`, or 502 with `not_sent` against the Gateway route. Exclude prefix misses, policy refusals, and indeterminate sends |
| Confirmed invalid credentials, exhausted quota, missing deployment, or incompatible fixed parameters | Pause the affected configuration immediately and verify recovery after correcting credentials, configuration, or quota. An HTTP status code alone cannot establish the cause |
| Truncated output, invalid structure, or evidence or grouping errors during generation | Correct the result within the operation's limits. Assess repeated violations against the same stage and contract. A validation failure alone does not establish that the input is too long |
| Confirmed input or context limit violation | Reduce the window only at permitted boundaries between complete units. If the smallest input still fails, end the current run. Later dispatches only recheck prerequisites. Never truncate required evidence or report failure as an empty success |
| Local connection failure, timeout, interrupted stream, cancellation, or change of executor | Exclude these events from shared failure counts. Retain the cost of calls already sent. Reconcile unknown outcomes first and prevent the previous executor from committing again. Explicit cancellation never triggers an automatic resend |
| Local throttling, version conflict, storage error, or mismatched permissions or publication evidence | Queue locally, reread the version, or stop writing. Confirm that no commit occurred before recomputing. Check authorization separately at read, outbound transmission, and publication. Exclude these events from model failure counts |
| Normal pending review, deliberate decision to skip a write, or telemetry failure | Preserve the original decision. Diagnostic failures never trigger replay of committed results. Evaluate incorrect factual updates and omissions separately |
| Unknown cause | Keep the current position and safe diagnostics. Apply existing budgets and backoff. Do not infer a bad input or trigger a shared pause |

## 2. Cluster-wide admission and recovery

All participating Core instances use the same database, whether they run on one host or several. The policy applies automatically to managed Artifact processing. Each dependency recovers independently. Database and queue errors retain their existing handling. A pause never disables the entire Server. The [cluster settings](../docs/operate/configuration.md#cluster-recovery-for-artifact-processing) control the observation window, failure threshold, minimum distinct Scopes, initial and maximum cooldowns, and three limits per Source window.

Core checks a digest of these eight values at managed call admission and when processing reports. A short transaction locks the shared `policy:v1` row. Each controller caches the result for up to 30 seconds. With continuing traffic, the cluster renews the policy at 30-second intervals using database time. A conflicting instance defers managed calls without renewing the policy or counting a dependency failure. After 60 seconds without renewal a new policy can take over. Changing the policy leaves dependency fingerprints intact.

### Which calls share a pause?

- **Deployment.** Fingerprint the call type (generation, embedding, or Gateway), endpoint, model, settings, headers, and provider account where available. Include the hostname for a loopback endpoint, since the same address can point to different local services on different hosts.
- **Contract.** For invalid output, narrow the group to the operation, stage, selected prompt, and input and output types. Embedding contracts distinguish the input type and embedding profile. An invalid result for one contract does not pause another contract on the same deployment.
- **Scope.** Persist a valid `Retry-After` per Scope and deployment, capped at 1,800 seconds, even if a single failure does not trigger a shared pause.

### How does Core decide?

1. Before each managed logical call, check the deployment, contract, and Scope delay against database time. Spawned Workers request admission from the parent process over the execution channel. Managed synchronous operations check directly. Acquire any required trial or recovery slots together in a short transaction. Release database locks before the external call.
2. If the dependency is paused or no decision is available, defer the call. Preserve accepted requests and release claims on unstarted work using the `claim_token`. Check deferred work again before charging another attempt. Already incurred costs, publication checks, and the authority to commit still apply.
3. Report one final outcome per logical call, counting a successful internal correction as success. A Worker report retains up to 128 recent outcomes. Combine reports in completion order using database time and elapsed time. Exclude local errors and calls never made from failure counts.
4. By default, pause a group when its last 5 confirmed calls within 60 seconds fail for the same reason across at least 3 distinct Scopes. Multiple consumers of one Scope count as one Scope. Track service failures and rate limits by deployment, and invalid output by contract. Confirmed configuration errors pause the affected deployment immediately.

### How does traffic resume?

| Phase | Admission and transition |
| --- | --- |
| Paused | Wait for the initial cooldown, 30 seconds by default. Honor a longer applicable `Retry-After`. When there is no eligible work, wait without sending a paid probe |
| Trial | Admit one authorized task per group across the cluster with budget remaining. Reserve its slot for the task timeout plus 60 seconds. If no matching call occurred and the report confirms this, release the slot. An expired lease permits a replacement trial |
| Gradual recovery | A successful trial admits up to 2 tasks across the cluster for 10 seconds, then 4 and 8 in subsequent 10-second windows. Advance only after observing a success in the current stage. Restore normal limits after the last successful stage |
| Failed recovery | Pause again if the trial fails or is inconclusive, the same group fails during gradual recovery, or a Worker report is lost. Double the cooldown up to the configured maximum, 1,800 seconds by default |

One trial task may make several HTTP attempts. Existing request budgets still apply. During gradual recovery, a rejection unrelated to the recovering group neither advances recovery nor triggers a fresh pause. Before resuming, Core rechecks results reported during the trial by calls already in flight. Only results newer than the trial's last success for that group can keep the group paused. A generation number and trial token prevent a late report from clearing a newer pause. New calls must pass admission even when they belong to work already in progress.

## 3. Progress rules by consumer

Atomic Memory, Topic Memory, Profile, and Experience start at their own cursors. Each selects the longest contiguous prefix of the available window estimated to fit the operation budget. The estimate includes the current instructions, applicable structured output constraints, and rendered input. Profile includes the previous profile. Each Source stays complete. The final request still passes admission before dispatch. If the actual request exceeds the estimate, ordinary Atomic Memory extraction, Profile, and Experience retry with a smaller window only after confirming that no request was sent. Topic Memory retains incremental projection and its existing handling of fragments for an oversized singleton. The cursor cannot pass required evidence that still does not fit on its own.

For example, the first three records use 5,000 tokens together, and adding a fourth brings the total to 9,000. With 6,000 tokens available after fixed costs, the consumer processes the first three and leaves the fourth for its next window.

Atomic Memory, Topic Memory, and Profile omit a content record only when its metadata is exactly `{"kind":"log"}`, it carries no structured payload or handoff receipt, and every line is blank, `heartbeat`, `progress: 0%` through `progress: 100%`, or a separator of at least three characters drawn from `-`, `=`, and `.`. Any other content, including errors, verification results, quotations, or annotations, keeps the entire record eligible. Experience extracts only task outcomes. Omitting pure progress logs affects only these built-in consumers' inputs. Original Sources remain readable and plugin eligibility rules are unchanged.

| Consumer | Existing mechanisms and limits |
| --- | --- |
| Atomic Memory `memory-source-window` | Reuse persisted window reductions after generation timeouts or specific budget denials. The write gate's `HOLD` decision allows consumption without a write. Treat recomputation after concurrency conflicts separately from upstream failures |
| Topic Memory `topic-memory-source-window` | Reuse window selection, frozen targets, stage budgets, and atomic publication. Retain `invalid_plan`, `invalid_evidence`, and `invalid_reconciliation` checks. Evidence mismatches at commit time must stop publication |
| Experience `experience-incubation` | When input exceeds a limit, allow selection of a shorter prefix of complete tasks. Commit candidates, recurrence records, and the cursor in one transaction. Consumption can continue once candidates enter review |
| Profile `profile-source-window` | Retain budget-based window reduction before sending. Disabled processing and pending review do not trigger recovery. In ordinary review mode, consume the window only after approval or rejection |
| Dream, Skill, Handoff, Prompt | Dream retains each Run's deadlines, budgets, and terminal states. When a binding is shared with Source processing, check the actual work. Explicit generation retains the original request deadline and required evidence, with no additional background replay |
| Artifact plugins | Only managed model calls contribute to failure classification. Plugins that declare Source input keep independent cursors. Exceptions after commit trigger alerts only. Scheduled operations without input gain no cursor |

Manual Atomic Memory and Profile flushes and Experience incubation retain their synchronous paths and return existing errors during a pause. Topic Memory flush still reports only whether the asynchronous request was accepted. Sharing a binding alone must never block ordinary reviews, finalization without a model, or Dream work using healthy dependencies.

## 4. Storage and interface impact

| Resource | Usage boundaries |
| --- | --- |
| `pc_artifact_processing_recovery_states` | Store the shared policy digest, bounded observations, cooldowns, trial ownership, gradual recovery limits, and per-Scope delays independently of work requests |
| `pc_artifact_processing_intents` | Reuse `last_report`, `report_generation`, execution tokens, and request counts. Failure reports can include the earliest eligible window retry time in `window_retry_at`. Acknowledging success can clear the report, so it cannot serve as a permanent ledger or store gaps |
| `pc_source_cursors`, `pc_memory_source_windows` | Retain the contiguous consumption position and existing Atomic Memory window reductions, respectively. Commit only a complete, successful prefix and add no scan position |
| `pc_topic_memory_work_budgets` | The four built-in consumers share this table. Nullable `window_policy` records the window limits and refill offsets. Cumulative charges remain available across refills |
| `pc_topic_memory_work_blocks`, `pc_dream_runs` | Topic Memory retains block and retry receipts. Dream retains separate Run budgets and outcomes |
| `GET /v1/scopes/{scope_id}/processing-status` | Use `family` for supported progress and diagnostics. Only processes running background processing return executor state. Diagnose shared pauses through logs. Pauses do not create domain blocks |
| `POST /v1/topic-memory/processing/status`, `blocks/get`, `retry` | All three share the same path prefix. Reads require `scope.read`. Retry requires `scope.admin` and the current `block_id`. A stale ID with no accepted retry returns a conflict. Resubmitting an accepted ID returns the original receipt |

Atomic Memory, Topic Memory, Experience, and Profile each track work by Scope, binding, and the cursor before the window. The default allowance is 3 regular attempts including the first, 512 request reservations, and 64,000,000 reserved tokens. New Sources, smaller windows, ordinary flushes, and Worker changes keep the same counters. Topic Memory reserves worst-case capacity for a stage before running it. The other three consumers charge managed generation requests, Gateway prefix calls, and embedding batches before dispatch. A correction consumes another request in the same attempt. These reservations measure capacity and can exceed billed usage.

For example, three timeouts at cursor 24 leave the next Source at 25. After at least 5 minutes, one eligible attempt can retry the window. Subsequent failures wait at least 10, 20, then 30 minutes, with later waits capped at 30 minutes. Exhausting the request or token allowance requires a 30-minute wait before refilling that allowance. A refill uses the current cluster request and token limits while preserving attempt counts, the backoff schedule, and cumulative usage. The database clock determines eligibility. The scheduler, a dependency pause, or a pending review can delay the next attempt further. A manual operation observes the same gate. Automatic recovery requires an active processor and pending work.

A successful commit retires the allowance. A Profile awaiting review is already staged and cannot regenerate until the decision. A deterministic failure such as a required input that cannot fit needs correction before the cursor can advance. Topic Memory retains its administrative retry receipts and version-conflict rules. Existing Topic rows without a policy keep their original limits and manual recovery behavior. No new intermediate results or generic semantic fragments are persisted.

The primary key `target_key` identifies the deployment, contract, or Scope delay by fingerprint. The reserved key `policy:v1` identifies the shared policy. `generation` separates successive states, `state` holds JSON encoded as bytes, and `updated_at` uses database UTC. The `(updated_at, target_key)` index bounds cleanup. When processing reports, each controller checks at most once every 300 seconds and deletes at most 100 rows. A row must be idle for longer than 24 hours, the observation window, and the maximum cooldown. Recovery records exclude source text, prompts, model output, and raw credentials.

The unpublished Server migration `000` follows `v1_6_4` and adds the recovery table, its index, and the nullable budget column. Standalone databases using the Topic recovery bundle upgrade through `topic-memory-recovery`. Stop all writers, back up the database, then [plan, apply, and verify the migration](../docs/operate/database-migrations.md) before starting all Servers on the same version. Older Servers cannot participate in admission. Existing SDK callers keep their configuration. OpenAPI and CLI commands remain unchanged.

The Server changing the shared state logs `artifact_processing.model.paused` on a pause or renewed pause and `artifact_processing.model.resumed` when the trial succeeds. A policy conflict or coordination failure emits `artifact_processing.recovery.failed`. Failure to record recovery information after a business commit must never replay that commit. See [operational logs](../docs/operate/observability.md).

## 5. Acceptance criteria

1. Inject occasional failures into each of the four built-in consumers and verify a single commit after recovery. Cover window reduction, oversized minimum inputs, review, `HOLD`, plugin exceptions after commit, and loss of execution authority.
2. Reproduce repeated 503 responses, stage-specific invalid output, configuration errors, and Gateway fallback across multiple Servers. Check isolation, per-Scope delays, one cluster trial, failed trials, lease expiry, stale reports, and successful progression through all three recovery windows.
3. Exercise upgrades from released databases on SQLite, seekdb, and OceanBase. Verify older clients can read status, restarts preserve delays and Topic Memory budgets, and retry receipts replay correctly. Cover in-process, database, and Redis queues, spawned Workers, and synchronous operations. Check for false acknowledgments, extra probes, and duplicate publication.
4. Measure database overhead under concurrent admission and reporting. Compare actual requests, cost, latency, progress rates, and factual accuracy by operation using `deepseek-v4-flash-0731`. Report real model results and fault injection separately.

# Drawbacks

Admission adds database reads, and concurrent reports for a busy deployment contend for the same rows. A database outage can defer otherwise healthy calls. Endpoint aliases or different credentials can split a shared upstream quota into separate groups. With the defaults, fewer than three active Scopes cannot meet the repeated-failure threshold. In-flight calls can finish after a pause. A persistently failing input still blocks later inputs for the same consumer.

# Rationale and alternatives

Separate Server counters would miss failures spread across nodes and allow competing trials. Processing intents belong to a Scope and binding, and their latest reports can be cleared on success. A dedicated table lets multiple consumers coordinate around one dependency across restarts without changing cursor order, retry receipts, or the lifetime of a work request.

# Prior art

[Failure classification work #2126](https://github.com/oceanbase/powercontext/issues/2126) and [RFC 2127](2127_inference_budget_contract.md) define failure and admission boundaries. The shared design builds on bounded authorization in [RFC 2018](2018-topic-memory-recovery.md), execution authority in [RFC 3175](3175-distributed-artifact-processing.md), and [read-only status work #2130](https://github.com/oceanbase/powercontext/issues/2130).

Operations retain the evidence and publication constraints of [Atomic Memory](1809-atomic-memory.md), [Topic Memory](1417_topic_memory.md), [Experience and Skill](0051_experience_skill_artifact_families.md), [Profile](1485_profile_artifact.md), [Dream](1715_multi_artifact_dreaming.md), and [Artifact plugins](2175-artifact-plugin-system.md).

# Unresolved questions

- How often do endpoint aliases or account settings split a shared quota in practice?
- How should false pauses, missed pauses, and recovery times inform threshold calibration under low traffic and high concurrency?

# Future possibilities

Explicit mappings for shared quota domains, additional plugin dependencies, cumulative spending limits, and safe repair after skipping failed inputs each need a separate review of persistence, authorization, and compatibility. This proposal reserves no fields or administrative interfaces for them.
