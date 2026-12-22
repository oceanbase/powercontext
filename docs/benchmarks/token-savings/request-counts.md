# Primary model requests on 24 SWE-bench Pro tasks

[Project README](../../../README.md) · [中文](request-counts_CN.md) · [日本語](request-counts_JP.md) · [OFF/MCS data by task](mcs-gateway-counts.csv) · [OFF/MS data by task](request-counts-24.json)

The two runs used the same 24 task IDs. Each has its own OFF baseline. OFF/MCS counts primary model requests for which the gateway received a response. OFF/MS counts requests sent to the primary model.

## OFF/MCS

The gateway received responses to **761 primary model requests with OFF and 502 with MCS**, a **34.03% reduction**. Both arms solved the same 16 tasks. The [token benchmark](README.md) used these same records and found a 32.57% reduction in tokens including memory generation.

MCS enabled Memory, CodeGraph and Steering. Request counts cover the primary solving model only, excluding auxiliary calls such as memory generation. The count excludes seven MCS requests blocked before sending. It includes two responses the gateway received but withheld from the client, one each on tasks 308 and 406.

Each [CSV row](mcs-gateway-counts.csv) matches a record in `mcs_common24` in [results.json](results.json) by task ID, arm and outcome SHA-256. The gateway logs lacked per-request IDs. We filtered for `operation=check` and `purpose=primary`, counted `before_release` events and checked that they alternated with allowed `before_send` events in recorded order. Each row satisfies `send_allowed = release_allowed + release_withheld`.

## OFF/MS

In this separate 24-task run, MS used **539 primary-model requests versus 708 for OFF: 23.87% fewer**. Both arms solved the same 15 tasks, and all 24 records in each arm were technically valid.

| Arm | Primary requests | Completed responses | Requests per task | Solved | Technically valid |
| --- | ---: | ---: | ---: | ---: | ---: |
| OFF | 708 | 708 | 29.50 | 15/24 | 24/24 |
| MS | 539 | 538 | 22.46 | 15/24 | 24/24 |

The reduction is `(708 − 539) / 708 × 100 = 23.87%`, calculated from totals across all 24 tasks. The unrounded MS average is `539 / 24 = 22.458333…`.

### What is counted

A request is an observed physical request to the primary solving model. It is not a tool call, a user turn, or a reasoning token. The count includes one MS request without a completed response: case 388 has 25 requests and 24 completed responses. Hidden provider-side retries remain unknown.

Auxiliary requests, including memory generation and embedding, are outside this primary-model count. It is therefore not a total count of all model or system work.

### Conditions and limits

The experiment defines OFF as M/C/S disabled, and MS as Memory plus explicit Steering, with CodeGraph disabled. MS reused historical memory seeds. The source report lists historical seed generation, exploration, and embedding costs separately from current-run spend; those costs are not included in the request counts above.

Each arm/task uses its single state-selected `r1` record, without selecting by success or token count. All 48 selected records are included; the source reports no extra executions. [The JSON](request-counts-24.json) contains each case ID, arm, request and completed-response counts, result, validity flag, and outcome hash.

The request counts alone cannot establish time savings or isolate the effect of Memory or Steering. The outcomes cover only these 24 tasks.

## Provenance and verification

The OFF/MS source summary was generated at `2026-11-22T21:56:44.214489+00:00`. Its SHA-256 is `98333adce1892a283e55fc551c321c6a3411a6e0eefd6cf7158579c17ead504e`, also recorded in the JSON. The export contains no raw prompts, traces, credentials, or private paths. Hashes identify the source records; they do not make the unbundled source report or traces independently auditable.

From the repository root:

```bash
python3 docs/benchmarks/token-savings/verify.py
```

The verifier checks the task pairs, solved sets, request totals and reductions separately for each run. It also checks the OFF/MCS outcome digests and gateway counts and the one incomplete OFF/MS response. It uses the exported data without calling models or rerunning graders.
