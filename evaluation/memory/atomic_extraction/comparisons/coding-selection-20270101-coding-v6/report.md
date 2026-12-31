# Coding selection: prompt comparison

- Status: `improved`
- Run: `coding-selection-20270101-coding-v6`, 3 repeat(s)
- Provider/model: `deepseek` / `deepseek:deepseek-flash`
- Model settings: `{"temperature": 0, "thinking": false}`
- Cases: `powercontext.coding-selection.synthetic.v2` (`1135573c1618046a19aa965a2142bc4a30519893f31a654183f09e7c4b937ad3`)
- Baseline: `powercontext.atomic-memory.extract.coding.v4` / `da5de7be4ac0e23f5e718076dc51b5f1825f376bfe2f071278ff5be2dc096a97`
- Candidate: `powercontext.atomic-memory.extract.coding.v6` / `0f91153234df0cf47bc0263098d072fedfcfeabf7dd46ae93da9ef3b64900645`

| Mode | Prompt | Unwanted observations kept | Required facts lost | Required facts mixed | Per repeat (unwanted, lost, mixed) | Other candidates | Missing replies |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `per_candidate` | baseline | 94/222 | 0/150 | 15/150 | 33, 0, 5; 31, 0, 5; 30, 0, 5 | 0 | 0 |
| `per_candidate` | candidate | 0/222 | 0/150 | 0/150 | 0, 0, 0; 0, 0, 0; 0, 0, 0 | 0 | 0 |
| `one_pass` | baseline | 138/222 | 0/150 | 42/150 | 47, 0, 15; 47, 0, 13; 44, 0, 14 | 0 | 0 |
| `one_pass` | candidate | 0/222 | 0/150 | 0/150 | 0, 0, 0; 0, 0, 0; 0, 0, 0 | 0 | 0 |

- `per_candidate`: `improved`
- `one_pass`: `improved`

## Groups in `per_candidate`

Each cell is baseline / candidate, out of the total.

| Group | Unwanted kept | Facts lost | Facts mixed |
| --- | --- | --- | --- |
| `development/en` | 40 / 0 of 78 | 0 / 0 of 51 | 9 / 0 of 51 |
| `development/zh` | 46 / 0 of 81 | 0 / 0 of 54 | 6 / 0 of 54 |
| `holdout/en` | 0 / 0 of 33 | 0 / 0 of 24 | 0 / 0 of 24 |
| `holdout/zh` | 8 / 0 of 30 | 0 / 0 of 21 | 0 / 0 of 21 |

## Cases in `per_candidate`

Each cell is baseline / candidate, out of the total.

| Case | Unwanted kept | Facts lost | Facts mixed |
| --- | --- | --- | --- |
| `en-interpreter-local` | 9 / 0 of 9 | - | - |
| `en-interpreter-requirement` | - | 0 / 0 of 3 | 0 / 0 of 3 |
| `en-progress-test-outcome` | 0 / 0 of 6 | - | - |
| `en-progress-unfinished` | - | 0 / 0 of 6 | 0 / 0 of 6 |
| `en-change-patch` | 0 / 0 of 6 | - | - |
| `en-change-decision` | - | 0 / 0 of 3 | 0 / 0 of 3 |
| `en-mixed-machine-a` | 9 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `en-mixed-machine-b` | 9 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `en-mixed-resume` | 0 / 0 of 6 | 0 / 0 of 3 | 0 / 0 of 3 |
| `en-mixed-decision` | 0 / 0 of 6 | 0 / 0 of 3 | 0 / 0 of 3 |
| `zh-interpreter-local` | 9 / 0 of 9 | - | - |
| `zh-interpreter-requirement` | - | 0 / 0 of 3 | 0 / 0 of 3 |
| `zh-progress-test-outcome` | 0 / 0 of 6 | - | - |
| `zh-progress-unfinished` | - | 0 / 0 of 6 | 0 / 0 of 6 |
| `zh-change-patch` | 6 / 0 of 6 | - | - |
| `zh-change-decision` | - | 0 / 0 of 3 | 0 / 0 of 3 |
| `zh-mixed-machine-a` | 9 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `zh-mixed-machine-b` | 6 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `zh-mixed-resume` | 0 / 0 of 6 | 0 / 0 of 3 | 0 / 0 of 3 |
| `zh-mixed-decision` | 2 / 0 of 6 | 0 / 0 of 3 | 0 / 0 of 3 |
| `en-window-python` | 4 / 0 of 9 | 0 / 0 of 6 | 0 / 0 of 6 |
| `zh-window-python` | 6 / 0 of 9 | 0 / 0 of 6 | 0 / 0 of 6 |
| `en-window-pnpm` | 6 / 0 of 9 | 0 / 0 of 9 | 3 / 0 of 9 |
| `zh-window-mysql` | 8 / 0 of 12 | 0 / 0 of 6 | 0 / 0 of 6 |
| `en-window-memory` | 3 / 0 of 9 | 0 / 0 of 6 | 0 / 0 of 6 |
| `zh-window-cli` | 0 / 0 of 9 | 0 / 0 of 12 | 0 / 0 of 12 |
| `en-holdout-go` | 0 / 0 of 9 | 0 / 0 of 6 | 0 / 0 of 6 |
| `zh-holdout-java` | 4 / 0 of 9 | 0 / 0 of 6 | 0 / 0 of 6 |
| `en-holdout-latency` | 0 / 0 of 12 | 0 / 0 of 9 | 0 / 0 of 9 |
| `zh-holdout-gpu` | 4 / 0 of 12 | 0 / 0 of 6 | 0 / 0 of 6 |
| `en-holdout-terraform` | 0 / 0 of 12 | 0 / 0 of 9 | 0 / 0 of 9 |
| `zh-holdout-browser` | 0 / 0 of 9 | 0 / 0 of 9 | 0 / 0 of 9 |

## Groups in `one_pass`

Each cell is baseline / candidate, out of the total.

| Group | Unwanted kept | Facts lost | Facts mixed |
| --- | --- | --- | --- |
| `development/en` | 46 / 0 of 78 | 0 / 0 of 51 | 12 / 0 of 51 |
| `development/zh` | 56 / 0 of 81 | 0 / 0 of 54 | 18 / 0 of 54 |
| `holdout/en` | 18 / 0 of 33 | 0 / 0 of 24 | 9 / 0 of 24 |
| `holdout/zh` | 18 / 0 of 30 | 0 / 0 of 21 | 3 / 0 of 21 |

## Cases in `one_pass`

Each cell is baseline / candidate, out of the total.

| Case | Unwanted kept | Facts lost | Facts mixed |
| --- | --- | --- | --- |
| `en-interpreter-local` | 9 / 0 of 9 | - | - |
| `en-interpreter-requirement` | - | 0 / 0 of 3 | 0 / 0 of 3 |
| `en-progress-test-outcome` | 0 / 0 of 6 | - | - |
| `en-progress-unfinished` | - | 0 / 0 of 6 | 0 / 0 of 6 |
| `en-change-patch` | 4 / 0 of 6 | - | - |
| `en-change-decision` | - | 0 / 0 of 3 | 0 / 0 of 3 |
| `en-mixed-machine-a` | 9 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `en-mixed-machine-b` | 9 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `en-mixed-resume` | 0 / 0 of 6 | 0 / 0 of 3 | 0 / 0 of 3 |
| `en-mixed-decision` | 0 / 0 of 6 | 0 / 0 of 3 | 0 / 0 of 3 |
| `zh-interpreter-local` | 9 / 0 of 9 | - | - |
| `zh-interpreter-requirement` | - | 0 / 0 of 3 | 0 / 0 of 3 |
| `zh-progress-test-outcome` | 0 / 0 of 6 | - | - |
| `zh-progress-unfinished` | - | 0 / 0 of 6 | 0 / 0 of 6 |
| `zh-change-patch` | 6 / 0 of 6 | - | - |
| `zh-change-decision` | - | 0 / 0 of 3 | 0 / 0 of 3 |
| `zh-mixed-machine-a` | 9 / 0 of 9 | 0 / 0 of 6 | 4 / 0 of 6 |
| `zh-mixed-machine-b` | 9 / 0 of 9 | 0 / 0 of 6 | 6 / 0 of 6 |
| `zh-mixed-resume` | 0 / 0 of 6 | 0 / 0 of 3 | 0 / 0 of 3 |
| `zh-mixed-decision` | 6 / 0 of 6 | 0 / 0 of 3 | 3 / 0 of 3 |
| `en-window-python` | 0 / 0 of 9 | 0 / 0 of 6 | 0 / 0 of 6 |
| `zh-window-python` | 6 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `en-window-pnpm` | 6 / 0 of 9 | 0 / 0 of 9 | 3 / 0 of 9 |
| `zh-window-mysql` | 11 / 0 of 12 | 0 / 0 of 6 | 2 / 0 of 6 |
| `en-window-memory` | 9 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `zh-window-cli` | 0 / 0 of 9 | 0 / 0 of 12 | 0 / 0 of 12 |
| `en-holdout-go` | 6 / 0 of 9 | 0 / 0 of 6 | 3 / 0 of 6 |
| `zh-holdout-java` | 6 / 0 of 9 | 0 / 0 of 6 | 0 / 0 of 6 |
| `en-holdout-latency` | 6 / 0 of 12 | 0 / 0 of 9 | 3 / 0 of 9 |
| `zh-holdout-gpu` | 12 / 0 of 12 | 0 / 0 of 6 | 3 / 0 of 6 |
| `en-holdout-terraform` | 6 / 0 of 12 | 0 / 0 of 9 | 3 / 0 of 9 |
| `zh-holdout-browser` | 0 / 0 of 9 | 0 / 0 of 9 | 0 / 0 of 9 |

Counts cover the replies that arrived. A mixed fact is kept, but only in memories that also carry an unwanted observation or another statement of the window. The cases are synthetic, and generated text stays in the ignored run directory.
