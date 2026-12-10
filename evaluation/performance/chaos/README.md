# Chaos and load drills

Black-box load, fault-injection, and replay drills against a real PowerContext Server using only public HTTP endpoints, `/health/ready`, `/metrics`, and structured Server logs. Workloads default to the repository's public LoCoMo corpus and are seeded (`--seed`) for repeatable runs.

## Quick start

Run from the repository root (requires `uv`, loopback networking, and POSIX process groups; `mitmproxy` and `locust` are launched pinned via `uvx`):

```bash
# Baseline control drill (disposable local SQLite Server)
uv run --locked python -m evaluation.performance.chaos --preset control --seed 42

# Full single-fault ablation matrix
uv run --locked python -m evaluation.performance.chaos --ablation-suite --seed 42

# Multi-agent scale preset (40 agents x 5 scopes = 200 scopes, 60 workers)
uv run --locked python -m evaluation.performance.chaos --preset scale-topic-60w --seed 42
```

Each run writes `summary.json` and `report.md` (pass `--output-dir` to keep artifacts at a chosen path) and exits nonzero if any required invariant fails.

## Design

Drills compose four independent axes across a five-phase lifecycle (`boot → warmup → fault → recover & drain → freeze & verify`):

| Axis | Role |
| --- | --- |
| **Workload** | Drives public REST traffic (`locust` for concurrent multi-agent load, `scripted` for sequential replay) from a deterministic `--seed` plan. |
| **Provider** | Answers OpenAI-compatible HTTP calls via `synthetic` (`deep` or `shallow`), `record` (proxy + save cassette), or offline `replay` (HTTP 424 on miss). |
| **Fault** | Injects one failure during the fault window only: provider latency/429-503/truncation/malformed/poison-pill, a spawned worker kill, or DB latency via Toxiproxy. |
| **Oracle** | Freezes logs and metrics before shutdown and checks three layers: experiment validity (Layer 0), HTTP/readiness/redaction safety (Layer 1), and post-drain convergence, recall, isolation, and idempotency (Layer 2). |

## Presets

Ablation presets (run together with `--ablation-suite`):

| Preset | Fault injected (vs `control`) |
| --- | --- |
| `control` | None (steady-state baseline) |
| `truncation` | Truncated model output (`finish_reason=length`) |
| `slow-input` | Request-size-proportional model latency |
| `poison-pill` | Truncation on 30% poisoned scopes; healthy scopes stay clean |
| `burst-429-503` | Deterministic provider 429 / 503 bursts |
| `kill-worker` | `SIGKILL` one spawned worker child during the fault window |

Scale presets (`--help` lists all axis override flags):

| Preset | Scale (agents × scopes × sources) | Worker cap | Window | Families |
| --- | --- | ---: | ---: | --- |
| `scale-topic-60w` | 40 × 5 × 6 | 60 | 10 | `topic-memory` |
| `scale-window10-60w` | 30 × 5 × 6 | 60 | 10 | `topic-memory`, `memory` |
| `scale-window1-60w` | 30 × 5 × 6 | 60 | 1 | `topic-memory`, `memory` |
| `scale-multi-family-poison` | 25 × 5 × 4 | 20 | 4 | All four (30% poisoned) |

## Record and replay

Record real upstream responses once with a fixed `--seed`, stop the upstream, and replay offline against a fresh Server (set `CHAOS_UPSTREAM_API_KEY` if the upstream requires auth):

```bash
uv run --locked python -m evaluation.performance.chaos \
  --preset replay-regression --seed 42 --provider-mode record \
  --upstream-url http://127.0.0.1:8080 --cassette-path ./cassette.jsonl

uv run --locked python -m evaluation.performance.chaos \
  --preset replay-regression --seed 42 --provider-mode replay \
  --cassette-path ./cassette.jsonl
```

Replay never contacts an upstream and returns HTTP 424 on any miss. Fault profiles compose identically on top of `replay` (for example, adding `--fault-profile burst_429_503`).

## Split roles and OceanBase

Point `CHAOS_DATABASE_URL` (or `--database-url`) at a disposable OceanBase database and run with `--role-mode split`:

```bash
CHAOS_DATABASE_URL="mysql+aoceanbase://..." \
uv run --locked python -m evaluation.performance.chaos \
  --preset control --role-mode split --seed 42
```

To add database latency during the fault window, route the disposable DSN through a Toxiproxy listener named `powercontext` and pass `--toxiproxy-url <api-url> --db-latency-ms <ms>`.

## Scope

- Synthetic and replayed providers validate Server availability, fault isolation, and data convergence—not real model quality.
- Local SQLite runs verify API, worker, and readiness behavior locally; use a disposable OceanBase database for split-role and storage-concurrency validation.
