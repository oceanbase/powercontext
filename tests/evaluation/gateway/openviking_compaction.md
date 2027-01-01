# Replaying the three-arm Codex experiment

Use the runner in [#3535](https://github.com/oceanbase/powercontext/pull/3535) and the adapter in this directory. The adapter uses the [OpenViking Gateway at a5b735a](https://github.com/volcengine/OpenViking/tree/a5b735a42162cab72f94c22707ffca692018f30f/openviking_gateway). Start in an isolated [#3509](https://github.com/oceanbase/powercontext/pull/3509) checkout at `c67e0fe6cf306798e2d32566ddbc0af80ef6e811` with its development environment installed. Set RUNNER and ADAPTER to absolute paths to the respective tests/evaluation/gateway directories, OV to the OpenViking checkout root and OUT to a fresh output directory. The commands use a signed-in Codex subscription and consume real model quota. Use a disposable account environment and synthetic data only.

```bash
set -eu
export OV
cargo build --locked --manifest-path gateway/Cargo.toml -p pc-gateway-app --target-dir gateway/target
export GATEWAY_BINARY="$PWD/gateway/target/debug/pc-gateway"
export PYTHONPATH="$PWD/src:$PWD:$ADAPTER:$OV"
mkdir -p "$OUT"
.venv/bin/python -c 'from openviking_arm import preflight; preflight()'
for n in 1 2 3; do
  pids=()
  for arm in current native managed; do
    .venv/bin/python "$RUNNER/live_compaction.py" --live "$arm" > "$OUT/$arm-$n.jsonl" &
    pids+=("$!")
  done
  failed=0
  for pid in "${pids[@]}"; do wait "$pid" || failed=1; done
  if (( failed )); then exit 1; fi
  for arm in current native managed; do
    .venv/bin/python "$RUNNER/compaction_metrics.py" "$OUT/$arm-$n.jsonl"
  done
done
for arm in current native managed; do
  .venv/bin/python "$RUNNER/compaction_metrics.py" "$OUT/$arm"-*.jsonl || exit 1
done
```

Install the Python dependencies for the pinned Gateway in that environment, including aiohttp, json-repair and uvicorn. Use Codex 0.147.0 with access to the model specified in the runner. The app-server uses a temporary home without plugins. The subscription credentials stay on the PowerContext transport. Every arm has its own cache key, synthetic workspace, Core and conversation. Provider cache placement is uncontrolled.

All three arms receive the same prompts and CSV tool exports. The current arm injects current Recall only. Native uses the #3509 host controller and replay store. Managed uses the real OpenViking SQLite replay, request assembly and summary path. Its search endpoint serves the seeded Core runbook with a distinct URI per turn. This isolates retrieval variability but does not measure OpenViking search quality or guarantee identical rendered Recall. The final transport disables PowerContext injection for this arm. The relay converts non-streaming summary calls to streaming requests and returns the completed response. The model output cap is 1,024 tokens throughout.

The accelerated 14,800-token trigger uses Codex total usage or OpenViking's own estimate at 90% of a 16,444-token window. OpenViking owns compaction in the managed arm with Codex's own trigger raised to 110,000. A summary can land inside a tool turn. Count successive non-summary requests until the next summary, and separately compare the same five user follow-ups. Include denied extra tool attempts and their continuations. Count actual cached tokens divided by input tokens across each bucket. The relay buffers responses, so recorded durations cannot measure first-token latency. Score the final assistant message by trimmed case-insensitive exact match. Missing an answer or adding commentary both fail this strict score.

Only count distinct applied cuts reported by the adapter. Reject a failed compaction or a turn without a fresh search hit. Report sample counts for each position and treat the comparison as descriptive.
