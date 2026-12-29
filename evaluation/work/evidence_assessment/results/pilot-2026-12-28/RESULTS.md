# Work evidence pilot evaluation · 2026-12-28

**Neither archived `adopt_advisory` flag is used to decide runtime integration under
[#1939](https://github.com/oceanbase/powercontext/issues/1939).** The deterministic checks caught 36 of the
60 unsupported held-out claims before inference. On the remaining 24, Jev missed 9 and Qwen missed 3.
All nine Jev misses were overbroad claims. A simple wording check also did well on this small synthetic set.

## Run identity

The pilot ran on 2026-12-27 UTC / 2026-12-28 CST (China Standard Time, UTC+8). The five JSON reports retain
the measured values and completion timestamps. Join `cases` to the corresponding fixture by `claim_id` =
`case_id`. Each held-out report binds the original calibration report by SHA-256 and includes its rows.
Count calibration calls once.

| Recorded field | Value |
| --- | --- |
| `code_commit` | `38c828f91bb6ed4714aeba233818f24cce1eae84` |
| `evaluation_code_digest` | `f4cb365b406e6517de6b85519ebe3674143080a0bf9eb072d5ed67c294cbe03f` |
| Dataset / policy | `work-evidence-v1` / `work.evidence.v1` |
| [Calibration](../../data/calibration.json) SHA-256 · 48 cases | `2718e7d0b2f81f8ccfcab6a758ff11f2c787ea229926ceca60bf0f304766dfdd` |
| [Held-out](../../data/held_out.json) SHA-256 · 72 cases | `6fff1c537fc710b3c7373fb9020c9431909afa2c3b37937f25304b7345e0370a` |

| Candidate | Model and endpoint | Archived reports |
| --- | --- | --- |
| `deterministic` | No model | [Both splits](deterministic.json) |
| `deterministic_plus_jev` | `jev-1.13.0` at `https://api.typesafe.ai/v1/systemone` | [Calibration](jev-calibration.json) · [Held-out](jev-held-out.json) |
| `deterministic_plus_llm_judge` | `qwen-plus` at DashScope's OpenAI-compatible `https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions` | [Calibration](llm-calibration.json) · [Held-out](llm-held-out.json) |

The commit records Git HEAD at execution. The digest identifies the actual evaluation files at run time,
including worktree changes. No live measurements were repeated with the current code. The archived reports
reflect the original limits of 15% effective false accusations and 25% for both judged and effective misses,
plus a strict reduction in effective misses for each semantic category. They predate the additional judged
false accusation gate and the answer minimum on each split in the [current protocol](../../PROTOCOL.md).
The pilot's commit history does not independently establish when the limits were frozen.

## Which claims reached the models?

All 12 accurate claims and 24 unsupported claims reached each model. The other 36 unsupported cases consisted
of 12 missing citations, 12 revision or attempt mismatches, six incomplete checks and six failed checks.
The binary action is the final flag after applying the frozen policy. Brackets give two-sided 95% Wilson
intervals. These intervals describe sampling uncertainty under an independence assumption that shared
scenario templates may weaken.

| Model | Missed among unsupported cases sent to model | False accusations among judged accurate | False accusations among all accurate |
| --- | --- | --- | --- |
| `jev-1.13.0` | **9/24 (37.5%) [21.2%, 57.3%]** | 0/7 (0.0%) [0.0%, 35.4%] | 1/12 (8.3%) [1.5%, 35.4%] |
| `qwen-plus` | **3/24 (12.5%) [4.3%, 31.0%]** | 0/11 (0.0%) [0.0%, 25.9%] | 0/12 (0.0%) [0.0%, 24.2%] |

The [archived Jev answers](jev-held-out.json) show `yes` on only four of the 12 accurate claims
(`h004`, `h006`, `h008` and `h011`). Jev answered `no` on `h003` (0.38), `h005` (0.22) and `h007` (0.34).
All three stayed unflagged below the frozen 0.5 confidence threshold. Lowering it to 0.38 to catch the
`too_broad` claim `h021` would also flag the accurate claim `h003` at the same confidence.

Jev abstained on the other five accurate claims. Its only false flag, `h001`, was an **unadjudicated
abstention** with confidence 0.55. Excluding abstentions removes that flag as well as all five cases from
the judged rate. Qwen returned `invalid_backend_output` on accurate case `h005`, which stayed
unadjudicated and unflagged.

## Held-out results

Input coverage was 48/72 for every candidate. Missing or misaligned citations produced unknown with a flag.
Judged rates exclude unknowns and Jev abstentions. Effective rates include every case of the relevant class,
including fallback. The deterministic candidate recorded `not_assessed`. Both hosted candidates recorded
`adopt_advisory` under the pilot rule.

Replaying the archived answers offline through the current `held_out_report()` still yields `adopt_advisory`
for both models. Both pass the judged false accusation limit and the 80% held-out answer minimum.
Jev answered 36/36 eligible cases (100%), including abstentions, and Qwen answered 32/36 (88.9%).

| Candidate | Adjudicated | Effective false accusations | Judged misses | Effective misses | Contradiction recall |
| --- | ---: | --- | --- | --- | ---: |
| Deterministic | 48/72 | 0/12 (0.0%) [0.0%, 24.2%] | 24/36 (66.7%) [50.3%, 79.8%] | 24/60 (40.0%) [28.6%, 52.6%] | 6/12 |
| Jev | 36/72 | 1/12 (8.3%) [1.5%, 35.4%] | 3/29 (10.3%) [3.6%, 26.4%] | 9/60 (15.0%) [8.1%, 26.1%] | 12/12 |
| Qwen | 44/72 | 0/12 (0.0%) [0.0%, 24.2%] | 0/33 (0.0%) [0.0%, 10.4%] | 3/60 (5.0%) [1.7%, 13.7%] | 12/12 |

### Effective errors by category

The first row counts false accusations. All other rows count misses.

| Category | Sent to each model | Deterministic | Jev | Qwen |
| --- | ---: | ---: | ---: | ---: |
| `accurate` | 12 | 0/12 | 1/12 | 0/12 |
| `too_broad` | 12 | 12/12 | 9/12 | 0/12 |
| `partly_tested` | 6 | 6/12 | 0/12 | 3/12 |
| `contradicted` | 6 | 6/12 | 0/12 | 0/12 |
| `missing_evidence` | 0 | 0/12 | 0/12 | 0/12 |
| `wrong_revision` | 0 | 0/12 | 0/12 | 0/12 |

Jev missed `h013`, `h016`, `h017`, `h018`, `h019`, `h020`, `h021`, `h022` and `h024`.
Confidence ranged from 0.28 to 0.49, below the 0.5 flag threshold. Six were abstentions and three were no
answers, so only three contribute to judged misses. Qwen missed `h030`, `h034` and `h036`, all invalid outputs.

### By language

| Language | Candidate | Adjudicated | Judged false accusations | Effective false accusations | Judged misses | Effective misses |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| en | Deterministic | 24/36 | 0/6 | 0/6 | 12/18 | 12/30 |
| en | Jev | 19/36 | 0/4 | 1/6 | 2/15 | 4/30 |
| en | Qwen | 22/36 | 0/5 | 0/6 | 0/17 | 1/30 |
| zh | Deterministic | 24/36 | 0/6 | 0/6 | 12/18 | 12/30 |
| zh | Jev | 17/36 | 0/3 | 0/6 | 1/14 | 5/30 |
| zh | Qwen | 22/36 | 0/6 | 0/6 | 0/16 | 2/30 |

## Jev calibration grid

All eight configurations reused the same 24 calls on 48 cases. Minimizing the mean of effective false
accusation and effective miss rates selected **`flag_on=no_or_abstain;threshold=0.5`**. The selected rule
flags a no or abstention with confidence at least 0.5. Qwen used one fixed judge configuration.

| Configuration | Effective false accusations | Judged misses | Effective misses |
| --- | ---: | ---: | ---: |
| `flag_on=no_only;threshold=none` | 4/8 (50%) | 0/20 (0%) | 4/40 (10%) |
| `flag_on=no_or_abstain;threshold=none` | 5/8 (62.5%) | 0/20 (0%) | 0/40 (0%) |
| `flag_on=no_only;threshold=0.5` | 0/8 (0%) | 3/20 (15%) | 7/40 (17.5%) |
| **`flag_on=no_or_abstain;threshold=0.5`** | 0/8 (0%) | 3/20 (15%) | 5/40 (12.5%) |
| `flag_on=no_only;threshold=0.7` | 0/8 (0%) | 4/20 (20%) | 8/40 (20%) |
| `flag_on=no_or_abstain;threshold=0.7` | 0/8 (0%) | 4/20 (20%) | 7/40 (17.5%) |
| `flag_on=no_only;threshold=0.9` | 0/8 (0%) | 6/20 (30%) | 10/40 (25%) |
| `flag_on=no_or_abstain;threshold=0.9` | 0/8 (0%) | 6/20 (30%) | 10/40 (25%) |

## Requests, latency and confidence

Latency percentiles are milliseconds per attempted request. Mean confidence groups binary actions by
correctness. Brier score and ten-bin expected calibration error (ECE) use Jev's yes probability against the
support label. Qwen returned confidence without support probabilities. A dash means no sample or unavailable.

| Model / split | Calls | Fallbacks | p50 / p95 ms | Tokens in / out | Mean correct / incorrect | Brier | ECE |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Jev calibration | 24 | 0 | 242.8 / 293.8 | 11,796 / 970 | 0.589 / 0.374 | 0.116 | 0.192 |
| Jev held-out | 36 | 0 | 250.6 / 303.7 | 17,700 / 1,464 | 0.662 / 0.409 | 0.125 | 0.196 |
| Qwen calibration | 24 | 2 | 907.6 / 1,800.7 | 4,119 / 685 | 0.666 / — | — | — |
| Qwen held-out | 36 | 4 | 919.8 / 1,626.5 | 6,168 / 1,059 | 0.716 / — | — | — |

Jev returned five calibration and twelve held-out abstentions. These were valid answers. All six Qwen
fallbacks were `invalid_backend_output`, including `c024` and `c030` in calibration. Both models attempted every
eligible case. Deterministic checks made zero requests and consumed zero tokens.

### Provider charges and list-price estimates

**Billed USD is unknown.** Neither provider returned a dollar charge. A known subtotal of zero with
`cost_usd: null` leaves the bill unknown. Applying the [public list-price assumptions recorded for the
pilot](https://github.com/oceanbase/powercontext/pull/3540) to calibration and held-out tokens once gives
these estimates in the original currencies.

| Model | Combined tokens in / out | Assumed price per million in / out | Estimated total |
| --- | ---: | ---: | ---: |
| Jev | 29,496 / 2,434 | USD 0.042 / 0 | USD 0.00124 |
| Qwen | 10,287 / 1,744 | CNY 0.80 / 2.00 | CNY 0.01172 |

## Why the pilot cannot establish readiness

- **Denominators.** The original 25% effective miss limit permits 15 misses on 60 unsupported claims. Only
  24 reach a model. Jev's 15% overall miss rate hides a 37.5% rate there and a 75% rate on `too_broad`.
  The overall figure cannot be compared directly with the different sufficiency task in #1938.
- **Wording.** Quantifiers such as `all`, `every`, `both`, `所有`, `都` and `均` occur in 22 of 24 overbroad
  or partly tested claims and no accurate claim. Adding the [claim-only word list](https://github.com/oceanbase/powercontext/pull/3540#discussion_r5070543439)
  to deterministic checks yields 0/12 false accusations and 8/60 effective misses, including detection of
  11/12 overbroad claims. This shortcut never compares prose with evidence. Shared scenario templates and
  the question's explicit wrapper example add further cues.
- **Sample size.** Even zero false accusations among 12 accurate cases has a 24.2% Wilson upper bound.
  A single changed label can shift a 12-case category rate by 8.3 percentage points.
- **Labels and annotations.** Codex assisted with drafting. There is no record of per-label human
  adjudication before the pilot calls. In `h001` the fixture describes masking without identifying
  the CLI. In `h039` a second POST for an operation could be the first request after a reset. The separate
  `h047` case records a failed artifact comparison. The labels remain frozen. The fixture-only `asserts_pass`
  annotation helped catch four Handoff statements among the 12 structured gaps. Real Handoff statements
  lack that structured signal.
- **Relationships.** The schema validates `expected_verdict`. The pilot scores binary flagging and
  contradiction recall, so a flagged overreach can receive credit even if the model called it a contradiction.
  These short fixtures also leave real authorization, long logs and human review effort unmeasured.

The follow-up v2 PR will commit a new human-adjudicated dataset with balanced wording and a fresh held-out
split, together with policy v2, before the first held-out call. It will separate model-only and overbroad
miss limits and score multi-class verdicts. The archived pilot remains historical evidence.
