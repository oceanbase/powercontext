# Atomic Memory selection share

Request Scope: S1. Scopes (`S`) and memories (`M`) are numbered by first appearance, window 1 first.

> These counts describe observed Atomic Memory selections and their rendered bytes. They cannot establish relevance, delivery to an agent, or actual token savings.

## Window 1

| Measure | Value |
| --- | ---: |
| Measured requests | 5 |
| Requests with no Atomic Memory selection | 1 |
| Missing receipts, excluded | 0 |
| Repeated identical rows, counted once | 0 |
| Atomic Memory selections | 10 |
| Rendered bytes | 4419 |
| Truncated selections | 1 |

### Top 10 by selection count

| Memory | Source Scope | Selections | Requests | Rendered bytes | Byte share | Truncated | Revisions (selections, requests, bytes, truncated) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| M1 | S1 | 3 | 3 | 2747 | 62.16% | 1 | r1 (3, 3, 2747 B, 1) |
| M3 | S1 | 3 | 3 | 690 | 15.61% | 0 | r1 (3, 3, 690 B, 0) |
| M2 | S1 | 2 | 2 | 492 | 11.13% | 0 | r1 (2, 2, 492 B, 0) |
| M4 | S1 | 2 | 2 | 490 | 11.09% | 0 | r1 (2, 2, 490 B, 0) |

### Top 10 by byte share

| Memory | Source Scope | Selections | Requests | Rendered bytes | Byte share | Truncated | Revisions (selections, requests, bytes, truncated) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| M1 | S1 | 3 | 3 | 2747 | 62.16% | 1 | r1 (3, 3, 2747 B, 1) |
| M3 | S1 | 3 | 3 | 690 | 15.61% | 0 | r1 (3, 3, 690 B, 0) |
| M2 | S1 | 2 | 2 | 492 | 11.13% | 0 | r1 (2, 2, 492 B, 0) |
| M4 | S1 | 2 | 2 | 490 | 11.09% | 0 | r1 (2, 2, 490 B, 0) |

## Window 2

| Measure | Value |
| --- | ---: |
| Measured requests | 3 |
| Requests with no Atomic Memory selection | 1 |
| Missing receipts, excluded | 0 |
| Repeated identical rows, counted once | 0 |
| Atomic Memory selections | 5 |
| Rendered bytes | 2094 |
| Truncated selections | 0 |

### Top 10 by selection count

| Memory | Source Scope | Selections | Requests | Rendered bytes | Byte share | Truncated | Revisions (selections, requests, bytes, truncated) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| M4 | S1 | 2 | 2 | 490 | 23.40% | 0 | r1 (2, 2, 490 B, 0) |
| M1 | S1 | 1 | 1 | 1106 | 52.82% | 0 | r1 (1, 1, 1106 B, 0) |
| M2 | S1 | 1 | 1 | 268 | 12.80% | 0 | r2 (1, 1, 268 B, 0) |
| M3 | S1 | 1 | 1 | 230 | 10.98% | 0 | r1 (1, 1, 230 B, 0) |

### Top 10 by byte share

| Memory | Source Scope | Selections | Requests | Rendered bytes | Byte share | Truncated | Revisions (selections, requests, bytes, truncated) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| M1 | S1 | 1 | 1 | 1106 | 52.82% | 0 | r1 (1, 1, 1106 B, 0) |
| M4 | S1 | 2 | 2 | 490 | 23.40% | 0 | r1 (2, 2, 490 B, 0) |
| M2 | S1 | 1 | 1 | 268 | 12.80% | 0 | r2 (1, 1, 268 B, 0) |
| M3 | S1 | 1 | 1 | 230 | 10.98% | 0 | r1 (1, 1, 230 B, 0) |

## Comparison

| Measure | Window 1 | Window 2 | Change |
| --- | ---: | ---: | ---: |
| Measured requests | 5 | 3 | -2 |
| Selections | 10 | 5 | -5 |
| Rendered bytes | 4419 | 2094 | -2325 |
| Truncated selections | 1 | 0 | -1 |

### Changes by memory, largest byte change first

| Memory | Source Scope | Present in | Window 1 bytes | Window 2 bytes | Change | Window 1 share | Window 2 share | Change |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| M1 | S1 | Both | 2747 | 1106 | -1641 B | 62.16% | 52.82% | -9.35 pp |
| M3 | S1 | Both | 690 | 230 | -460 B | 15.61% | 10.98% | -4.63 pp |
| M2 | S1 | Both | 492 | 268 | -224 B | 11.13% | 12.80% | +1.66 pp |
| M4 | S1 | Both | 490 | 490 | +0 B | 11.09% | 23.40% | +12.31 pp |

Only in window 1: 0

Only in window 2: 0
