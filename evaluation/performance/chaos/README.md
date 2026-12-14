# Chaos and load drills

Black-box scale, fault-injection, and replay drills against a real PowerContext Server driven by standard Locust configuration files (`configs/*.conf`) and public HTTP endpoints, `/health/ready`, `/metrics`, and structured Server logs.

## Quick start

Run from the repository root (requires `uv`, loopback networking, and POSIX process groups; `mitmproxy` and `locust` are launched pinned via `uvx`):

```bash
# Local SQLite smoke baseline (default --config chaos-control)
uv run --locked python -m evaluation.performance.chaos

# Full-pipeline split-role OceanBase drill with baseline comparison
CHAOS_DATABASE_URL="mysql+aoceanbase://..." \
uv run --locked python -m evaluation.performance.chaos \
  --config scale-full-pipeline --allow-remote-migrate --baseline ./baseline/summary.json

# Override Locust load or any --pc-* option on the command line
uv run --locked python -m evaluation.performance.chaos \
  --config chaos-control --users 12 --run-time 30s --tags prepare-multi search-hybrid \
  --pc-fault-profile burst_429_503 --pc-seed 42
```

Each run writes `summary.json` and `report.md` (pass `--output-dir` to keep artifacts at a chosen path) and exits nonzero if any required invariant fails.

## Presets (`configs/*.conf`)

All presets are standard Locust INI-like `.conf` files paired with the modular `FastHttpUser` classes in `users.py` (`IngestUser`, `PrepareContextUser`, `SearchAndTagUser`, `BackgroundPipelineUser`, `GovernanceAndProbeUser`). PowerContext deployment, seeding, provider, and fault knobs are registered as native `--pc-*` Locust CLI options via `events.init_command_line_parser`.

| Config | Focus |
| --- | --- |
| `chaos-control.conf` | Lightweight local SQLite smoke baseline (`auth=disabled`, `role=all`) |
| `scale-full-pipeline.conf` | Full 4-family + Dream + Multi-Bearer Authz (allow/403 deny) + populated direct/multi-scope `prepare_context` + batch ingest + window flushes + multi-candidate/topic latency |
| `scale-heavy-scope.conf` | Heavy per-scope memories/tags (200 × 4), 120 scopes (6 hot / 114 clean), high Authz binding cardinality, and concurrent tag churn |
| `scale-sustained-ingest.conf` | Autonomous background scheduling (`pc-flush-mode = never`) for `topic-memory`, `memory`, and `experience` (plus shutdown drain for cron-only `profile`), `one_pass` atomic memory mode, and fixed-window per-family `B(t)` backlog trend |

## Standalone Locust

Any `.conf` file can also be executed directly against an existing Server (single-process mode; pass `--pc-manifest` / `--pc-token-file` for pre-seeded topology, Dream, or enforced Multi-Bearer servers):

```bash
uvx --from locust==2.47.0 locust \
  --config evaluation/performance/chaos/configs/chaos-control.conf \
  --host http://127.0.0.1:8000 --tags prepare-multi search-hybrid
```

## Fault injection and record/replay

Pass `--pc-*` overrides (or set them in a `.conf` file):

- **Provider faults**: `--pc-fault-profile {none,output_truncated,malformed_json,slow_rt_by_input_size,burst_429_503,mixed_poison_pill}`
- **Worker crash**: `--pc-kill-worker true` (`SIGKILL` one spawned Server worker during load)
- **DB latency**: route `CHAOS_DATABASE_URL` through a Toxiproxy listener and pass `--pc-toxiproxy-url <api-url> --pc-db-latency-ms <ms>`
- **Record / replay**: `--pc-provider-mode record --pc-upstream-url <url> --pc-cassette-path ./cassette.jsonl` (set `CHAOS_UPSTREAM_API_KEY` if needed), then `--pc-provider-mode replay --pc-cassette-path ./cassette.jsonl` (offline; returns HTTP 424 on miss)

## Scope

- Synthetic and replayed providers validate Server availability, fault isolation, and data convergence—not real model quality.
- Local SQLite runs verify API, worker, and readiness behavior locally; use a disposable OceanBase database for split-role and storage-concurrency validation.
