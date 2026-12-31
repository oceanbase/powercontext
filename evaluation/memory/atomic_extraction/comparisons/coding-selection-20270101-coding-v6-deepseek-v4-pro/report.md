# Coding selection: prompt comparison

- Status: `not_improved`
- Run: `coding-selection-20270101-coding-v6-deepseek-v4-pro`, 2 repeat(s)
- Provider/model: `deepseek` / `deepseek:deepseek-v4-pro`
- Model settings: `{"temperature": 0, "thinking": false}`
- Cases: `powercontext.coding-selection.synthetic.v2` (`1135573c1618046a19aa965a2142bc4a30519893f31a654183f09e7c4b937ad3`)
- Baseline: `powercontext.atomic-memory.extract.coding.v4` / `da5de7be4ac0e23f5e718076dc51b5f1825f376bfe2f071278ff5be2dc096a97`
- Candidate: `powercontext.atomic-memory.extract.coding.v6` / `0f91153234df0cf47bc0263098d072fedfcfeabf7dd46ae93da9ef3b64900645`

| Mode | Prompt | Unwanted observations kept | Required facts lost | Required facts mixed | Per repeat (unwanted, lost, mixed) | Other candidates | Missing replies |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `per_candidate` | baseline | 78/148 | 1/100 | 8/100 | 39, 0, 4; 39, 1, 4 | 0 | 0 |
| `per_candidate` | candidate | 0/148 | 10/100 | 0/100 | 0, 6, 0; 0, 4, 0 | 8 | 0 |
| `one_pass` | baseline | 142/148 | 0/100 | 24/100 | 71, 0, 13; 71, 0, 11 | 0 | 0 |
| `one_pass` | candidate | 10/148 | 8/100 | 1/100 | 4, 3, 0; 6, 5, 1 | 8 | 0 |

- `per_candidate`: `not_improved`
- `one_pass`: `not_improved`

## Groups in `per_candidate`

Each cell is baseline / candidate, out of the total.

| Group | Unwanted kept | Facts lost | Facts mixed |
| --- | --- | --- | --- |
| `development/en` | 24 / 0 of 52 | 1 / 9 of 34 | 4 / 0 of 34 |
| `development/zh` | 30 / 0 of 54 | 0 / 0 of 36 | 4 / 0 of 36 |
| `holdout/en` | 12 / 0 of 22 | 0 / 1 of 16 | 0 / 0 of 16 |
| `holdout/zh` | 12 / 0 of 20 | 0 / 0 of 14 | 0 / 0 of 14 |

## Cases in `per_candidate`

Each cell is baseline / candidate, out of the total.

| Case | Unwanted kept | Facts lost | Facts mixed |
| --- | --- | --- | --- |
| `en-interpreter-local` | 0 / 0 of 6 | - | - |
| `en-interpreter-requirement` | - | 0 / 0 of 2 | 0 / 0 of 2 |
| `en-progress-test-outcome` | 0 / 0 of 4 | - | - |
| `en-progress-unfinished` | - | 0 / 0 of 4 | 0 / 0 of 4 |
| `en-change-patch` | 0 / 0 of 4 | - | - |
| `en-change-decision` | - | 1 / 0 of 2 | 0 / 0 of 2 |
| `en-mixed-machine-a` | 6 / 0 of 6 | 0 / 2 of 4 | 2 / 0 of 4 |
| `en-mixed-machine-b` | 6 / 0 of 6 | 0 / 3 of 4 | 0 / 0 of 4 |
| `en-mixed-resume` | 0 / 0 of 4 | 0 / 0 of 2 | 0 / 0 of 2 |
| `en-mixed-decision` | 0 / 0 of 4 | 0 / 0 of 2 | 0 / 0 of 2 |
| `zh-interpreter-local` | 0 / 0 of 6 | - | - |
| `zh-interpreter-requirement` | - | 0 / 0 of 2 | 0 / 0 of 2 |
| `zh-progress-test-outcome` | 4 / 0 of 4 | - | - |
| `zh-progress-unfinished` | - | 0 / 0 of 4 | 0 / 0 of 4 |
| `zh-change-patch` | 0 / 0 of 4 | - | - |
| `zh-change-decision` | - | 0 / 0 of 2 | 0 / 0 of 2 |
| `zh-mixed-machine-a` | 6 / 0 of 6 | 0 / 0 of 4 | 2 / 0 of 4 |
| `zh-mixed-machine-b` | 6 / 0 of 6 | 0 / 0 of 4 | 0 / 0 of 4 |
| `zh-mixed-resume` | 0 / 0 of 4 | 0 / 0 of 2 | 0 / 0 of 2 |
| `zh-mixed-decision` | 0 / 0 of 4 | 0 / 0 of 2 | 0 / 0 of 2 |
| `en-window-python` | 4 / 0 of 6 | 0 / 0 of 4 | 0 / 0 of 4 |
| `zh-window-python` | 4 / 0 of 6 | 0 / 0 of 4 | 0 / 0 of 4 |
| `en-window-pnpm` | 2 / 0 of 6 | 0 / 4 of 6 | 2 / 0 of 6 |
| `zh-window-mysql` | 8 / 0 of 8 | 0 / 0 of 4 | 2 / 0 of 4 |
| `en-window-memory` | 6 / 0 of 6 | 0 / 0 of 4 | 0 / 0 of 4 |
| `zh-window-cli` | 2 / 0 of 6 | 0 / 0 of 8 | 0 / 0 of 8 |
| `en-holdout-go` | 4 / 0 of 6 | 0 / 1 of 4 | 0 / 0 of 4 |
| `zh-holdout-java` | 4 / 0 of 6 | 0 / 0 of 4 | 0 / 0 of 4 |
| `en-holdout-latency` | 0 / 0 of 8 | 0 / 0 of 6 | 0 / 0 of 6 |
| `zh-holdout-gpu` | 8 / 0 of 8 | 0 / 0 of 4 | 0 / 0 of 4 |
| `en-holdout-terraform` | 8 / 0 of 8 | 0 / 0 of 6 | 0 / 0 of 6 |
| `zh-holdout-browser` | 0 / 0 of 6 | 0 / 0 of 6 | 0 / 0 of 6 |

## Groups in `one_pass`

Each cell is baseline / candidate, out of the total.

| Group | Unwanted kept | Facts lost | Facts mixed |
| --- | --- | --- | --- |
| `development/en` | 48 / 6 of 52 | 0 / 8 of 34 | 8 / 1 of 34 |
| `development/zh` | 52 / 4 of 54 | 0 / 0 of 36 | 9 / 0 of 36 |
| `holdout/en` | 22 / 0 of 22 | 0 / 0 of 16 | 5 / 0 of 16 |
| `holdout/zh` | 20 / 0 of 20 | 0 / 0 of 14 | 2 / 0 of 14 |

## Cases in `one_pass`

Each cell is baseline / candidate, out of the total.

| Case | Unwanted kept | Facts lost | Facts mixed |
| --- | --- | --- | --- |
| `en-interpreter-local` | 6 / 0 of 6 | - | - |
| `en-interpreter-requirement` | - | 0 / 0 of 2 | 0 / 0 of 2 |
| `en-progress-test-outcome` | 4 / 0 of 4 | - | - |
| `en-progress-unfinished` | - | 0 / 0 of 4 | 0 / 0 of 4 |
| `en-change-patch` | 4 / 2 of 4 | - | - |
| `en-change-decision` | - | 0 / 0 of 2 | 0 / 0 of 2 |
| `en-mixed-machine-a` | 6 / 2 of 6 | 0 / 0 of 4 | 2 / 0 of 4 |
| `en-mixed-machine-b` | 6 / 0 of 6 | 0 / 1 of 4 | 2 / 0 of 4 |
| `en-mixed-resume` | 4 / 0 of 4 | 0 / 0 of 2 | 0 / 0 of 2 |
| `en-mixed-decision` | 0 / 0 of 4 | 0 / 0 of 2 | 0 / 0 of 2 |
| `zh-interpreter-local` | 6 / 0 of 6 | - | - |
| `zh-interpreter-requirement` | - | 0 / 0 of 2 | 0 / 0 of 2 |
| `zh-progress-test-outcome` | 4 / 0 of 4 | - | - |
| `zh-progress-unfinished` | - | 0 / 0 of 4 | 0 / 0 of 4 |
| `zh-change-patch` | 4 / 0 of 4 | - | - |
| `zh-change-decision` | - | 0 / 0 of 2 | 0 / 0 of 2 |
| `zh-mixed-machine-a` | 6 / 0 of 6 | 0 / 0 of 4 | 4 / 0 of 4 |
| `zh-mixed-machine-b` | 6 / 0 of 6 | 0 / 0 of 4 | 3 / 0 of 4 |
| `zh-mixed-resume` | 4 / 0 of 4 | 0 / 0 of 2 | 0 / 0 of 2 |
| `zh-mixed-decision` | 4 / 4 of 4 | 0 / 0 of 2 | 0 / 0 of 2 |
| `en-window-python` | 6 / 0 of 6 | 0 / 2 of 4 | 0 / 0 of 4 |
| `zh-window-python` | 6 / 0 of 6 | 0 / 0 of 4 | 0 / 0 of 4 |
| `en-window-pnpm` | 6 / 0 of 6 | 0 / 4 of 6 | 2 / 0 of 6 |
| `zh-window-mysql` | 8 / 0 of 8 | 0 / 0 of 4 | 2 / 0 of 4 |
| `en-window-memory` | 6 / 2 of 6 | 0 / 1 of 4 | 2 / 1 of 4 |
| `zh-window-cli` | 4 / 0 of 6 | 0 / 0 of 8 | 0 / 0 of 8 |
| `en-holdout-go` | 6 / 0 of 6 | 0 / 0 of 4 | 2 / 0 of 4 |
| `zh-holdout-java` | 6 / 0 of 6 | 0 / 0 of 4 | 0 / 0 of 4 |
| `en-holdout-latency` | 8 / 0 of 8 | 0 / 0 of 6 | 2 / 0 of 6 |
| `zh-holdout-gpu` | 8 / 0 of 8 | 0 / 0 of 4 | 2 / 0 of 4 |
| `en-holdout-terraform` | 8 / 0 of 8 | 0 / 0 of 6 | 1 / 0 of 6 |
| `zh-holdout-browser` | 6 / 0 of 6 | 0 / 0 of 6 | 0 / 0 of 6 |

Counts cover the replies that arrived. A mixed fact is kept, but only in memories that also carry an unwanted observation or another statement of the window. The cases are synthetic, and generated text stays in the ignored run directory.
