---
title: "RFC 3424: Failure classification, blocking, and recovery for memory consumption"
description: "Reuse existing consumer cursors, scheduler backoff, and recovery operations to pause failing model calls locally while preserving each memory family's commit and review rules."
---

- Proposal Name: `memory_consumption_recovery`
- Start Date: 2026-12-22
- RFC PR: [oceanbase/powercontext#3424](https://github.com/oceanbase/powercontext/pull/3424)

# Summary

This RFC proposes that Core classify failures across memory consumers. Consumers recover from occasional errors within their existing budgets. By default, the local process pauses affected calls when multiple Scopes repeatedly encounter the same model failure. For problems confined to specific inputs, consumers first commit a contiguous prefix they can safely process. The first phase adds no database tables, columns, indexes, HTTP endpoints, or response fields. Each consumer keeps a single cursor, and each operation retains its existing authorization boundaries.

# Motivation

Atomic Memory, Topic Memory, Experience, Profile, and registered consumer plugins independently process the original records (Sources) in a Scope. Each consumer advances its own cursor. A model service outage can affect several consumers at once, while a single input may exceed the limits of just one operation. Both can stall progress and require different responses.

In the [reference implementation](https://github.com/oceanbase/powercontext/tree/5f1f18b62f377e0003c3bcaf6a598971578ae6b3), ordinary background failures back off from about 30 seconds to a maximum of 30 minutes. Topic Memory also has a persistent window allowance. Exhausted windows may each need administrator approval even after service recovers. This proposal covers failure classification and bounded recovery from [#2128](https://github.com/oceanbase/powercontext/issues/2128) to detect a shared failure before many windows exhaust their allowances.

# Guide-level explanation

| Scenario | System behavior | Recovery |
| --- | --- | --- |
| A model occasionally returns invalid JSON | Stages that support correction can try once within budget, then follow the existing failure policy | A successful commit within budget allows processing to continue. Existing stop conditions still apply |
| A window is too large as a whole | Operations that support smaller windows select a shorter prefix of complete units from the same starting point | Processing resumes at the new position after the prefix commits |
| A single required input still exceeds a hard limit | The consumer keeps its cursor in place and stops sending the same oversized request to the model | The existing recovery path rechecks the conditions after the limit or input changes |
| The same model deployment repeatedly returns 503 across Scopes | The local process pauses affected new work and preserves accepted requests. Work using healthy dependencies, finalization without a model, and reviews continue | After a cooldown, the process tries an authorized real task and restores the configured concurrency limit on success |

Suppose a Scope has 32 records and Experience has processed the first 24. If the task outcome at position 28 is demonstrably too large, select records 25 through 27 as a separate window and commit it in full after validation. If record 28 still fails on its own, the Experience cursor stays at 27 and records 29 through 32 wait. Other consumers can proceed. After repair, Experience resumes at record 28 with the original data intact and no gaps to backfill.

# Reference-level explanation

## 1. Failure classification and handling

Reuse existing processing stages, failure reasons, and domain error codes. First check whether the result has committed and whether the executor still has authority to act. Then distinguish dependency failures, input problems, and business decisions. Neither `model_unavailable` nor `window_attempt_limit` alone identifies the root cause.

| Evidence | Action and scope of blocking |
| --- | --- |
| Transient connection error, 5xx, or rate-limit 429 | Back off the affected call and honor `Retry-After`. With the default thresholds, a single failure does not pause all Scopes |
| Confirmed invalid credentials, exhausted quota, missing deployment, or incompatible fixed parameters | Pause the affected configuration immediately and verify recovery after correcting credentials, configuration, or quota. An HTTP status code alone cannot establish the cause |
| Truncated output, invalid structure, or evidence or grouping errors during generation | Correct the result within the operation's limits. Assess repeated violations against the same stage and contract. A validation failure alone does not establish that the input is too long |
| Confirmed input or context limit violation | Reduce the window only at permitted boundaries between complete units. If the smallest input still fails, end the current run. Later dispatches only recheck prerequisites. Never truncate required evidence or report failure as an empty success |
| Timeout, interrupted stream, cancellation, or change of executor | Retain the cost of calls already sent. Reconcile unknown outcomes first and prevent the previous executor from committing again. Explicit cancellation never triggers an automatic resend |
| Local throttling, version conflict, storage error, or mismatched permissions or publication evidence | Queue locally, reread the version, or stop writing. Confirm that no commit occurred before recomputing. Check authorization separately at read, outbound transmission, and publication. Exclude these events from model failure counts |
| Normal pending review, deliberate decision to skip a write, or telemetry failure | Preserve the original decision. Diagnostic failures never trigger replay of committed results. Evaluate incorrect factual updates and omissions separately |
| Unknown cause | Keep the current position and safe diagnostics. Apply existing budgets and backoff. Do not infer a bad input or trigger a shared pause |

## 2. Process-local protection against model failures

The long-lived parent process of each Core runtime instance aggregates controlled outcomes from its Workers. Reuse the execution reporting channel and add only internal call details where needed. Synchronous operations participate only when they share that instance and can identify the dependency. Processes and nodes decide independently. Restarting clears short-term statistics. Processing requests, backoff, and domain budgets stored in the database remain in effect.

- **Counting.** Bound memory use and group calls by verified deployment, model version, configuration and quota domain, and call type. Track generation and embedding separately. Further group structural errors by operation, stage, prompt version, and schema version. Count one final outcome per logical call actually made. Successful internal correction counts as success. Exclude calls never made, explicit cancellations, duplicate reports, and local errors. If identity or outcome is unreliable, use only local backoff and alerts.
- **Pausing.** By default, pause a group when its last 5 calls (`model_recovery_failure_threshold`) within 60 seconds (`model_recovery_window_seconds`) failed for the same reason across at least 3 distinct Scopes (`model_recovery_min_scopes`). Multiple consumers in one Scope count as one Scope. Structural violations pause only the affected contract. Single-Scope deployments can opt in with `model_recovery_min_scopes=1`. Confirmed configuration errors require no minimum sample.
- **Dispatch.** Check the actual work at local claim and start time. Producers for a shared queue must keep supplying healthy nodes during a local pause. Release claimed but unstarted work using its `claim_token`, without acknowledging completion, recording a false failure, or consuming an attempt. Limit repeated local claims. Started tasks retain their existing budgets and commit checks. Pausing does not invalidate in-flight results.
- **Recovery.** Wait for `model_recovery_initial_cooldown_seconds` (default 30 seconds), then admit one normal task with remaining allowance. Allow one local trial per group at a time. Restore the configured concurrency limit only if the trial reaches the affected dependency and succeeds. If a matching call fails or returns no definitive result, double the local cooldown up to `model_recovery_max_cooldown_seconds` (default 1,800 seconds). The provider adapter caps a valid `Retry-After` at 1,800 seconds. Honor the resulting delay if it exceeds the local cooldown, even above the configured maximum. A task that never calls that dependency releases the trial slot without changing the cooldown. Wait for eligible work without sending extra paid probes.

Set these five optional fields directly on `RuntimeConfig`. The failure threshold ranges from 1 to 128, the maximum number of observations in one Worker report. The minimum Scope count ranges from 1 to that threshold. Both counts must be integers. Durations must be positive, finite numbers of seconds, and the initial cooldown cannot exceed the maximum. Scheduler backoff and consumer budgets remain unchanged. See [Server configuration](../docs/operate/configuration.md#local-recovery-from-model-failures) for the environment variables.

## 3. Progress rules by consumer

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

| Existing resource | Usage boundaries |
| --- | --- |
| `pc_artifact_processing_intents` | Reuse `last_report`, `report_generation`, execution tokens, and request counts. Preserve existing failure and block formats. Acknowledging success can clear the report, so it cannot serve as a permanent ledger or store gaps |
| `pc_source_cursors`, `pc_memory_source_windows` | Retain the contiguous consumption position and existing Atomic Memory window reductions, respectively. Commit only a complete, successful prefix and add no scan position |
| `pc_topic_memory_work_budgets`, `pc_topic_memory_work_blocks`, `pc_dream_runs` | Preserve existing budgets, blocks, acceptance receipts, and Run outcomes in their respective resources. Topic Memory's persistent budget remains specific to that consumer |
| `GET /v1/scopes/{scope_id}/processing-status` | Use `family` for supported progress and diagnostics. Only processes running background processing return executor state. Diagnose a local pause through existing logs without recording a domain block |
| `POST /v1/topic-memory/processing/status`, `blocks/get`, `retry` | All three share the same path prefix. Reads require `scope.read`. Retry requires `scope.admin` and the current `block_id`. A stale ID with no accepted retry returns a conflict. Resubmitting an accepted ID returns the original receipt |

Each Topic Memory allowance at one cursor position covers up to 3 regular window attempts (including the first), 512 request reservations and 64,000,000 reserved token units. Existing recomputation rules for version conflicts apply. Service recovery, new Sources, shrinking a window, restarting and ordinary flushes do not reset the allowance. After exhaustion an administrator must address the cause and explicitly retry. Acceptance grants a new allowance without guaranteeing success. Other consumers retain their own limits.

The first phase leaves database layouts, OpenAPI, and CLI commands unchanged. Existing SDK callers can keep their current configuration. Rolling back requires no data migration. Persisted progress remains readable under the existing contract. Logs record only controlled reasons, affected scope, and pause and recovery events. They exclude source text, prompts, model responses, credentials, and arbitrary exception text.

## 5. Acceptance criteria

1. Inject occasional failures into each of the four built-in consumers and verify a single commit after recovery. Cover window reduction, oversized minimum inputs, review, `HOLD`, plugin exceptions after commit, and loss of execution authority.
2. Reproduce repeated 503 responses, structural failures confined to one template, and configuration errors across multiple Scopes. Verify local pauses, continued work on other nodes, backoff after failed trials, budget persistence across restarts, and no extra model requests.
3. Verify startup against existing databases, reads by older clients, Topic Memory budget exhaustion, and replay of retry receipts. Cover in-process, database, and Redis queues and check for false acknowledgments or duplicate publication.
4. Use `deepseek-v4-flash-0731` to compare actual requests, cost, latency, progress rates, and factual accuracy by operation. Report real model results and fault injection separately.

# Drawbacks

Low traffic or failures spread across nodes may never trigger a local pause. Several nodes may each run a trial, and a restart requires fresh samples. A persistently failing input still blocks later inputs for the same consumer. Operations without persistent budgets may fail repeatedly across scheduling cycles, so operators need to monitor cursors that stall for extended periods.

# Rationale and alternatives

Increasing retry counts alone raises the cost of failures. Storing multiple failed ranges in the latest failure report loses recovery evidence when the report is overwritten or cleared. Advancing the cursor past failures hides omissions. A single cursor, existing backoff, and local protection allow independent deployment and preserve consumption order.

# Prior art

[Failure classification work #2126](https://github.com/oceanbase/powercontext/issues/2126) and [RFC 2127](2127_inference_budget_contract.md) define failure and admission boundaries. The shared design builds on bounded authorization in [RFC 2018](2018-topic-memory-recovery.md), execution authority in [RFC 3175](3175-distributed-artifact-processing.md), and [read-only status work #2130](https://github.com/oceanbase/powercontext/issues/2130).

Operations retain the evidence and publication constraints of [Atomic Memory](1809-atomic-memory.md), [Topic Memory](1417_topic_memory.md), [Experience and Skill](0051_experience_skill_artifact_families.md), [Profile](1485_profile_artifact.md), [Dream](1715_multi_artifact_dreaming.md), and [Artifact plugins](2175-artifact-plugin-system.md).

# Unresolved questions

- Which Workers and plugins can reliably report the actual dependency and final outcome?
- How should false pauses, missed pauses, and recovery times inform threshold calibration under low traffic and high concurrency?

# Future possibilities

If cluster-wide pauses, cumulative spending limits across restarts, or continued consumption past failed inputs with safe repair become necessary, review persistent state, authorization, and compatibility for each capability separately. The first phase reserves no fields or administrative interfaces for these capabilities.
