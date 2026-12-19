# Gateway follow-up recall evaluation

The [24 labeled cases](../../../gateway/crates/pc-gateway-app/tests/fixtures/context_disambiguation.json) cover ambiguous follow-ups, specified tasks, task switches, and tool continuations. The Gateway binary tests run both routes with scripted replies and deterministic fixture retrieval.

Run the paid comparison using the Gateway binary and project Python environment:

```sh
uv sync --locked
cargo +1.95.0 build --locked --manifest-path gateway/Cargo.toml -p pc-gateway-app
uv run python tests/e2e/gateway_recall/evaluate.py \
  --route responses --upstream https://api.deepseek.com/responses \
  --model deepseek-flash --deepseek --enforce --runs 3 \
  --rates 0.003 0.15 0.6 --output /tmp/gateway-recall-responses.json
```

Supply the upstream key in `PC_GATEWAY_UPSTREAM_API_KEY`. The example rates are off-peak USD per million cached input, uncached input, and output tokens. Use the provider's rates for your test window. For DeepSeek Chat, use `--route chat/completions --upstream https://api.deepseek.com/chat/completions` and omit `--enforce` to allow the provider-specific thinking field. Without `--enforce`, Gateway makes no content check calls. With `--enforce`, Core scans the rendered input before recall, the prepared context before returning it and the completed output before delivery. [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing)

The runner creates a temporary SQLite Core with access enforcement and disposable credentials, grants its Gateway identity access to the test Scope, and seeds six Atomic Memories via the public API. It starts one Gateway per arm. Each case gets a unique provider-facing prefix per arm and a fresh Gateway conversation ID per repetition. The first repetition exercises a cold session, and the remaining repetitions send the same prefix to exercise a warm session. Only synthetic test conversations go to the provider. An authenticated loopback observer records each preparation query and the memory IDs in Core's response. It forwards model requests to the fixed `--upstream` endpoint using a separate client and the provider key. It measures injection from the text added to the last user message in the actual model request. The measured latency includes this local hop.

`model_calls_observed_at_provider` counts observed provider replies, including auxiliary calls. Cost estimates use replies with known token usage. The decision is null when output checks are disabled. The observer records an auxiliary answer for attribution only when checks are disabled or Core allows delivery.

To compare two prompts on the same cases, pass the reference binary with `--baseline-gateway /path/to/reference/pc-gateway` and the candidate binary with `--gateway /path/to/candidate/pc-gateway`. Both arms enable disambiguation in this mode. The original command compares recall with the feature off and on.

Review the output by case and category. Score the auxiliary query against the fixture's attribution label and preceding conversation. Count unsupported factual assertions separately from an old task's facts incorrectly attached to the new task. Report invalid outputs and the original query sent on fallback separately. The synthetic cases and stable prefix are controlled test inputs. Host latency and cache performance depend on production traffic.
