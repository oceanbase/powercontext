---
title: Session-aware Atomic Memory implementation plan
description: Conversation boundaries, evidence provenance, and acceptance criteria for Atomic Memory extraction.
---

# Session-aware Atomic Memory implementation plan

[Issue #3223](https://github.com/oceanbase/powercontext/issues/3223) proposes extracting candidates by conversation within a shared Scope, then comparing them against that Scope's memories. The Core lead confirms the scope and acceptance criteria before implementation starts. Scope decisions and any required RFC follow the [issue and PR policy](./issue-pr-policy.md).

## Scope

| Issue | Ownership and dependency |
| --- | --- |
| [#3223](https://github.com/oceanbase/powercontext/issues/3223) | Core changes downstream of Source ingestion. Existing Codex and OpenClaw Sources already carry conversation metadata when available. |
| [#3221](https://github.com/oceanbase/powercontext/issues/3221) | Separate plugin proposal for out-of-band turn capture and content controls. |
| [#3222](https://github.com/oceanbase/powercontext/issues/3222) | Separate plugin proposal for opt-in intent filtering before Source upload. It uses the content categories proposed in #3221. |

Implement #3223 against existing Sources. Keep plugin hooks, capture defaults, and public APIs unchanged. The proposal uses existing Source and Artifact references and does not require backfill or a new database schema. Confirm with Core whether the proposed reconciliation rule warrants an update to [RFC 1809](../rfcs/1809-atomic-memory.md).

## 1. Partition the authorized Source window

`AtomicMemorySourceWindowProcessor._flush_once` reads one Scope journal window and authorizes eligible Sources. Before conversation grouping, `_prepare` projected those Sources into one `AtomicMemoryExtractionInput`. This could mix statements whose meaning depended on different conversations.

- Group eligible Sources inside the selected window by their stored `origin` and host-specific conversation identifier. Use `session_id` for Codex and `opaque_session_id` for OpenClaw. Use exact identifier strings. For missing, malformed, or unsupported metadata, give that Source its own extraction input. Keep the groups in first-seen journal order and evidence within each group in journal order.
- Keep the explicitly linked parts of one Gateway turn together. The existing turn identifier names a single captured record, and prefix reuse still requires all of its parts in order.
- Reuse `project_atomic_memory_evidence` and its exact `SourceRef` and journal position. Validate candidate evidence against the current group before adding candidates to the window workset. Carry conversation provenance through the exact Source references and their stored metadata. A later batch from the same conversation uses the same key and its own authorized evidence.
- Preserve input budgets and model-input authorization for every group. A single group can use the `one_pass` conversation. A window with multiple groups uses the existing `per_candidate` path so that initial extraction receives separate inputs.
- Keep one Scope cursor and one existing publish transaction per window. Reuse journal and cursor checks, read-set validation, authorization, and the write gate. A failed extraction group or a publish conflict must leave the window retryable without partial writes or cursor advancement. Preserve the existing behavior of a write-gate hold.

## 2. Reconcile within the shared Scope

Use the existing related-memory retrieval, window workset, reconciliation validation and revision history. Conversation separation applies to initial extraction. Reconciliation can compare candidates across conversations when the existing Scope permissions allow it.

- Require evidence of the same subject and applicability for automatic revision or merge. Distinguish a turn-specific exception from an update to an enduring rule. Use effective time or Source order only after establishing applicability under RFC 1809.
- Preserve the existing memory when applicability is uncertain. Keep a worthy new candidate separately with its exact Source evidence and explicit conditions using the existing Artifact workflow. An explicit change can revise the standing rule while preserving the prior revision, its history, and the new rule's effective condition.
- Inspect the current reconciliation prompt, decision validation, and one-pass handler together. Demonstrate that an ambiguous decision cannot overwrite a standing rule through the publish path; a test that only checks prompt wording is insufficient. If enforcing the rule requires a changed model contract or persistence format, return that design choice to Core review before widening the implementation.

### Applicability decision for Core review

The current validators check cited evidence, Artifact identity, and explicit time qualifiers. In deterministic provider experiments, a structurally valid `revise` published a one-run exception as the next revision of a standing rule in per-candidate reconciliation, one-pass operations, and one-pass recheck. The publication test also covers a provider choosing to retain the exception separately and then revise the standing rule from the next release. It verifies stored identities, effective wording, Source references, and prior history in both configured modes.

One option for Core review is to add an evidence-backed applicability decision for each target consumed by `revise` or `merge`, using the Source evidence and target identities already supplied to the model. When any target's applicability differs or remains uncertain, retain the active revisions and keep the independently supported proposal. Core needs to agree on the reply contract and how to handle existing prompt demonstrations and providers that emit the current shape.

Per-candidate reconciliation and one-pass recheck already have an independent proposal. The initial one-pass operation constructs its proposal from the operation's final text, which can already combine existing memories. To preserve an independent proposal when the operation lacks support, that path needs a corrected reply or a retry through per-candidate extraction from the original authorized group.

## Acceptance and handoff

1. Interleave Codex and OpenClaw Sources in one Scope window, including the same identifier literal in both integrations, distinct sessions on one integration, and Sources with missing or invalid identifiers. Record actual extraction inputs and assert per-group order, exact citations, and rejection of a cross-group citation. Run a later window for the same conversation.
2. Start with a standing monthly-split rule. A quarterly exception for one run stays separate. An explicit switch from the next release updates the standing rule and preserves its effective condition, exact Source citation, and prior revision. Exercise both configured processing modes, including the one-pass fallback when applicable.
3. Inject an extraction failure after one group succeeds and a competing publish. Verify atomic retry, one cursor advance on successful retry, and no duplicate writes. Cover denied Source or comparison access and the existing input-budget path.
4. Extend focused tests around `tests/builtin/runtime/test_atomic_memory_input_contract.py`, `tests/builtin/artifacts/atomic_memory/test_reconciliation.py`, and `tests/e2e/test_atomic_memory_reconciliation_retry.py` where appropriate. Run focused runtime, extraction, reconciliation and cross-component tests plus `make check`. Record deterministic provider-fixture results separately from any real-model run for the semantic cases.

Linux2010 plans to implement the change. Lumea-art is invited to help with the grouping and provenance tests after scope confirmation. Review grouping and reconciliation as separate changes within the implementation branch.
