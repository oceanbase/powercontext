# Atomic Memory selection concentration

Request Scope: `S1`.

- The report counts observed Atomic Memory selections and the rendered_bytes their receipts recorded.
- Byte share divides by the sum of rendered_bytes over the included selections, not by the prepared context size.
- These measurements cannot establish relevance, delivery to an agent, or actual token savings.
- Aliases are assigned in first-appearance order for this run only.

## Window 1

| Measure | Value |
| --- | ---: |
| Measured requests | 4 |
| Valid empty selections (counted) | 1 |
| Missing receipts (excluded) | 0 |
| Duplicate rows ignored | 0 |
| Non-Atomic selections ignored | 0 |
| Atomic Memory selections | 7 |
| Rendered bytes of included selections | 1,593 B |
| Truncated selections | 0 |
| Distinct memories / revisions | 4 / 4 |

### Window 1: top 10 by selection count

| Rank | Memory | Source Scope | Selections | Requests | Request coverage | Rendered bytes | Byte share | Truncated |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `M2` | `S2` | 2 | 2 | 50.00% | 544 B | 34.15% | 0 |
| 2 | `M1` | `S1` | 2 | 2 | 50.00% | 426 B | 26.74% | 0 |
| 3 | `M3` | `S1` | 2 | 2 | 50.00% | 420 B | 26.37% | 0 |
| 4 | `M4` | `S1` | 1 | 1 | 25.00% | 203 B | 12.74% | 0 |

### Window 1: top 10 by byte share

| Rank | Memory | Source Scope | Selections | Requests | Request coverage | Rendered bytes | Byte share | Truncated |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `M2` | `S2` | 2 | 2 | 50.00% | 544 B | 34.15% | 0 |
| 2 | `M1` | `S1` | 2 | 2 | 50.00% | 426 B | 26.74% | 0 |
| 3 | `M3` | `S1` | 2 | 2 | 50.00% | 420 B | 26.37% | 0 |
| 4 | `M4` | `S1` | 1 | 1 | 25.00% | 203 B | 12.74% | 0 |

### Window 1: revisions of the listed memories

| Memory | Source Scope | Revision | Selections | Requests | Rendered bytes | Byte share | Truncated |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `M1` | `S1` | 1 | 2 | 2 | 426 B | 26.74% | 0 |
| `M2` | `S2` | 1 | 2 | 2 | 544 B | 34.15% | 0 |
| `M3` | `S1` | 1 | 2 | 2 | 420 B | 26.37% | 0 |
| `M4` | `S1` | 1 | 1 | 1 | 203 B | 12.74% | 0 |

## Window 2

| Measure | Value |
| --- | ---: |
| Measured requests | 4 |
| Valid empty selections (counted) | 1 |
| Missing receipts (excluded) | 0 |
| Duplicate rows ignored | 0 |
| Non-Atomic selections ignored | 0 |
| Atomic Memory selections | 8 |
| Rendered bytes of included selections | 7,696 B |
| Truncated selections | 3 |
| Distinct memories / revisions | 4 / 4 |

### Window 2: top 10 by selection count

| Rank | Memory | Source Scope | Selections | Requests | Request coverage | Rendered bytes | Byte share | Truncated |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `M1` | `S1` | 3 | 3 | 75.00% | 6,525 B | 84.78% | 3 |
| 2 | `M2` | `S2` | 2 | 2 | 50.00% | 544 B | 7.07% | 0 |
| 3 | `M3` | `S1` | 2 | 2 | 50.00% | 420 B | 5.46% | 0 |
| 4 | `M5` | `S1` | 1 | 1 | 25.00% | 207 B | 2.69% | 0 |

### Window 2: top 10 by byte share

| Rank | Memory | Source Scope | Selections | Requests | Request coverage | Rendered bytes | Byte share | Truncated |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `M1` | `S1` | 3 | 3 | 75.00% | 6,525 B | 84.78% | 3 |
| 2 | `M2` | `S2` | 2 | 2 | 50.00% | 544 B | 7.07% | 0 |
| 3 | `M3` | `S1` | 2 | 2 | 50.00% | 420 B | 5.46% | 0 |
| 4 | `M5` | `S1` | 1 | 1 | 25.00% | 207 B | 2.69% | 0 |

### Window 2: revisions of the listed memories

| Memory | Source Scope | Revision | Selections | Requests | Rendered bytes | Byte share | Truncated |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `M1` | `S1` | 2 | 3 | 3 | 6,525 B | 84.78% | 3 |
| `M2` | `S2` | 1 | 2 | 2 | 544 B | 7.07% | 0 |
| `M3` | `S1` | 1 | 2 | 2 | 420 B | 5.46% | 0 |
| `M5` | `S1` | 1 | 1 | 1 | 207 B | 2.69% | 0 |

## Comparison: window 1 → window 2

| Measure | Window 1 | Window 2 | Change |
| --- | ---: | ---: | ---: |
| Measured requests | 4 | 4 | 0 |
| Valid empty selections | 1 | 1 | 0 |
| Missing receipts (excluded) | 0 | 0 | 0 |
| Atomic Memory selections | 7 | 8 | +1 |
| Rendered bytes | 1,593 B | 7,696 B | +6,103 B |
| Truncated selections | 0 | 3 | +3 |

### Memories by absolute byte change

| Memory | Source Scope | Presence | Selections | Requests | Rendered bytes | Byte change | Byte share | Share change | Truncated |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M1` | `S1` | both | 2 → 3 | 2 → 3 | 426 B → 6,525 B | +6,099 B | 26.74% → 84.78% | +58.04 pp | 0 → 3 |
| `M5` | `S1` | window 2 only | 0 → 1 | 0 → 1 | 0 B → 207 B | +207 B | 0.00% → 2.69% | +2.69 pp | 0 → 0 |
| `M4` | `S1` | window 1 only | 1 → 0 | 1 → 0 | 203 B → 0 B | -203 B | 12.74% → 0.00% | -12.74 pp | 0 → 0 |
| `M2` | `S2` | both | 2 → 2 | 2 → 2 | 544 B → 544 B | 0 B | 34.15% → 7.07% | -27.08 pp | 0 → 0 |
| `M3` | `S1` | both | 2 → 2 | 2 → 2 | 420 B → 420 B | 0 B | 26.37% → 5.46% | -20.91 pp | 0 → 0 |

### Revisions present in only one window

| Memory | Source Scope | Presence | Revision | Rendered bytes | Byte change | Share change |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `M1` | `S1` | window 1 only | 1 | 426 B → 0 B | -426 B | -26.74 pp |
| `M1` | `S1` | window 2 only | 2 | 0 B → 6,525 B | +6,525 B | +84.78 pp |
| `M4` | `S1` | window 1 only | 1 | 203 B → 0 B | -203 B | -12.74 pp |
| `M5` | `S1` | window 2 only | 1 | 0 B → 207 B | +207 B | +2.69 pp |

- Memories only in window 1: `M4` (`S1`)
- Memories only in window 2: `M5` (`S1`)
