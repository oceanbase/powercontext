# Coding selection: prompt comparison

- Status: `improved`
- Run: `coding-selection-20261231-one_pass`, 3 repeat(s)
- Provider/model: `deepseek` / `deepseek:deepseek-flash`
- Model settings: `{"temperature": 0, "thinking": false}`
- Cases: `powercontext.coding-selection.synthetic.v1` (`7f1a6b00475c4d6489eb813445915a33235bbdf0f338226386d0009403605bcb`)
- Baseline: `powercontext.atomic-memory.extract.coding.v4` / `da5de7be4ac0e23f5e718076dc51b5f1825f376bfe2f071278ff5be2dc096a97`
- Candidate: `powercontext.atomic-memory.extract.coding.v5` / `9bc9121cab0d963f379fbf75b629ba33a84bcef7d867545a4e70b3c902963279`

| Mode | Prompt | Unwanted observations kept | Required facts lost | Per repeat (unwanted, lost) | Other candidates | Missing replies |
| --- | --- | --- | --- | --- | --- | --- |
| `one_pass` | baseline | 72/102 | 0/60 | 24, 0; 24, 0; 24, 0 | 0 | 0 |
| `one_pass` | candidate | 6/102 | 0/60 | 3, 0; 1, 0; 2, 0 | 0 | 0 |

- `one_pass`: `improved`

## Cases in `one_pass`

| Case | Unwanted kept, baseline | Unwanted kept, candidate | Facts lost, baseline | Facts lost, candidate |
| --- | --- | --- | --- | --- |
| `en-interpreter-local` | 9/9 | 0/9 | - | - |
| `en-interpreter-requirement` | - | - | 0/3 | 0/3 |
| `en-progress-test-outcome` | 0/6 | 0/6 | - | - |
| `en-progress-unfinished` | - | - | 0/6 | 0/6 |
| `en-change-patch` | 6/6 | 0/6 | - | - |
| `en-change-decision` | - | - | 0/3 | 0/3 |
| `en-mixed-machine-a` | 9/9 | 2/9 | 0/6 | 0/6 |
| `en-mixed-machine-b` | 9/9 | 0/9 | 0/6 | 0/6 |
| `en-mixed-resume` | 0/6 | 0/6 | 0/3 | 0/3 |
| `en-mixed-decision` | 0/6 | 0/6 | 0/3 | 0/3 |
| `zh-interpreter-local` | 9/9 | 0/9 | - | - |
| `zh-interpreter-requirement` | - | - | 0/3 | 0/3 |
| `zh-progress-test-outcome` | 0/6 | 0/6 | - | - |
| `zh-progress-unfinished` | - | - | 0/6 | 0/6 |
| `zh-change-patch` | 6/6 | 0/6 | - | - |
| `zh-change-decision` | - | - | 0/3 | 0/3 |
| `zh-mixed-machine-a` | 9/9 | 0/9 | 0/6 | 0/6 |
| `zh-mixed-machine-b` | 9/9 | 0/9 | 0/6 | 0/6 |
| `zh-mixed-resume` | 0/6 | 0/6 | 0/3 | 0/3 |
| `zh-mixed-decision` | 6/6 | 4/6 | 0/3 | 0/3 |

Counts cover the replies that arrived. The cases are synthetic, and generated text stays in the ignored run directory.
