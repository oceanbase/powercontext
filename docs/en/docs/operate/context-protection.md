---
title: Context history and privacy checks
description: Retain prepared context as history and inspect content according to the deployment privacy mode.
---

# Context history and privacy checks

Core prepares context after checking access to the selected Scope and materials. Gateway owns model routing, credentials, execution and delivery. A prepared block becomes historical input: neither its age nor a later source change invalidates a completed model response. See the [#3047 design](https://github.com/oceanbase/powercontext/blob/master/docs/en/design/gateway-context-lifecycle-3047.md) for the complete contract.

## Preparation and tool loops

`POST /v1/context/prepare` returns an ordinary `powercontext.prepared-context.v1` value with `status`, `content` and `content_bytes`. `include_receipt: true` still requests a bounded, content-free preparation receipt. Python callers receive `PreparedContext`; embedded callers use `runtime.context.for_scope(scope_id).prepare(request)`.

Gateway retains the first preparation result for each Scope, conversation and user turn, including successful empty results. Subsequent tool requests in that turn reuse the same bytes. The cache has capacity limits but no five-minute lifetime and no dependency on a Core credential deadline. Source edits do not refresh a historical block. Capacity eviction and process restarts retain their existing limitations; this change adds no persistent history recovery.

## Mode and execution order

The trusted deployment sets the privacy mode. Client requests cannot disable it.

| Mode | Original model input | Newly prepared block | Model output |
| --- | --- | --- | --- |
| `disabled` | No scan | No scan | No scan |
| `shadow` | Observe; do not block | Observe; do not block | No scan |
| `advisory` | Observe; do not block | Observe; do not block | No scan |
| `enforcing` | Must pass before recall | Must pass before returning the block | Must pass before delivery |

`shadow` and `advisory` retain separate configuration values and diagnostic mode names, with identical execution behavior. Restart Gateway after changing the Core privacy mode; live mode changes and cache migration are not supported.

To see what would have been blocked, look for `context.privacy.observed` in the Core server log at `INFO`. The `stage` field distinguishes the original input (`input`) from a newly rendered recall block (`prepared_context`). The event includes the mode and reason codes, never the matched text.

In ordinary (`disabled`) mode, Gateway prepares when needed, injects and calls the model without calling `/v1/context/check`. It returns the response directly.

In privacy modes, Gateway first renders all non-recall provider-visible input, including history, tools, steering and protocol conversion. It checks that input **before recall, embedding or query disambiguation**. Core separately checks the final rendered recall block before returning it. Gateway then injects the exact block using the fixed separator and sends the request. There is no third scan of the combined request. Internal requests and prefix extraction follow the same mode rules for their own complete input, even when they do not recall context.

In `enforcing`, a rejected or unavailable input check prevents recall and model execution. A rejected or unchecked recall block is omitted; the already-checked original input may proceed without augmentation. This is a preparation failure, not a successful empty cache entry. A rejected or unavailable output check withholds the output without regenerating it. Observation failures in `shadow` and `advisory` do not add blocking behavior.

Separate scans cover each part's complete logical text, including decoding and text assembly within that part. They do not promise arbitrary forbidden-string matching across the boundary between the recall block, the fixed two-newline separator and original input. This is an explicit boundary of the separate-scan contract.

In `disabled` mode the Gateway forwards supported streams as they arrive. In `shadow` and `advisory` modes it can forward native Chat Completions streams live and buffers Responses for replay.

In `enforcing` mode the Gateway rejects native Chat requests with `stream: true` before calling the model (HTTP 400 `streaming_unsupported`). For Chat, omit `stream` or set `stream: false`. For streaming Responses, the Gateway buffers the full reply and replays it only after the output check passes. See [streamed replies](deploy-server.md#streamed-replies).

## Stateless content API

`POST /v1/context/check` scans content for the supplied protocol. It does not select a model, approve spending, issue a permit or revalidate historical context. HTTP authentication and Scope access still apply; UDS does not replace authentication.

```json
{
  "scope_id": "<existing Scope>",
  "phase": "before_send",
  "protocol": "openai-chat",
  "payload": {
    "schema": "powercontext.model-json-payload.v1",
    "headers": {"content-type": "application/json"},
    "body": "{\"model\":\"example-model\",\"messages\":[{\"role\":\"user\",\"content\":\"Hello\"}]}"
  }
}
```

The carrier contains original JSON text. Responses use `powercontext.context-check.v2` and include `phase`, `decision`, `reason_codes`, `coverage`, `policy_version` and `mode`. `policy_version` is diagnostic information, not an execution credential. Enforcing callers require `allow` and complete coverage. An HTTP 200 alone is not a passing result. Invalid requests return 422, authentication/authorization failures return 401/403, and oversized payloads return 413.

`before_release` adds `completion: "complete"` and the complete output carrier. It requires no previous call or send proof. If response conversion changes the provider bytes, supply `upstream_payload` with the original content type and body as well. Core scans both the provider response and the delivered representation; both count toward the response byte limit. Supported Responses SSE is checked as an original stream, not replaced with an unchecked summary. Required output scanning buffers complete content and therefore does not provide real-time streaming.

The [external executor example](https://github.com/oceanbase/powercontext/blob/master/examples/context_protection/external_executor.py) demonstrates the content API with trusted mode configuration, byte limits, cancellation and request deadlines. Routing and transport credentials remain executor-owned. A response scan cannot undo information already sent to the model or prove hidden provider routing and retention.

## Upgrade requirements

Upgrade Server, Gateway and SDK together using the [coordinated installation procedure](../get-started/install-and-run.md#update-or-replace-an-installation). This is a breaking Core API change; the Harness-facing model API is unchanged.

- Remove `include_reuse`, `PreparedContextWithReuse`, reuse bindings and `validate_reuse` calls. Use the plain preparation result.
- Replace check v1 with v2 and supply `protocol`. Remove `target_profile`, `prepared_contexts`, `request_binding`, `binding`, `valid_until`, `correlate_until`, `target_endpoint` and `target_protocol` from check requests/results as applicable.
- Remove `X-PowerContext-Resolve-Target`, the SDK `resolve_target` option, and Gateway-specific `gateway.invoke` / `gateway.user` authorization configuration for new grants. Existing retired grants and audit records remain readable; they no longer authorize Gateway execution. Existing Scope permissions remain required. Remove obsolete `require_prepared_contexts` from inference target configuration. Core's internal inference target, model and budget configuration remains in use.
- Configure upstream destinations in Gateway and remove `PC_GATEWAY_TARGET_BINDING=required`. Gateway refuses to start if the deployment still requires Core target approval.
- Remove `PC_GATEWAY_DEGRADE`. Mode-specific behavior now follows the table above; it does not have a separate fallback policy.
- Capability discovery reports `mode`, check v2 and actual payload limits. It no longer reports reuse versions/families, credential/dependency limits or send/correlation lifetimes. Unknown privacy mode never means disabled.
- Execution evidence uses `released` and `response_ready_ms` instead of `release_authorized` and `release_authorized_ms`. Ordinary successful delivery does not imply Core approval.

No compatibility permit, renewal timer, dependency snapshot or database migration is introduced. Unrelated preparation receipts, bootstrap state and pagination cursors keep their contracts. Core's internal protected inference transport retains its own target and content checks.

## Limits

The cache avoids repeated retrieval within a retained tool loop; it is not a provider KV cache and does not guarantee a cost reduction. Context privacy checks do not certify factual correctness, tool safety or permission to execute a generated action. The Harness still validates actions before execution. Existing cancellation, resource limits and the prohibition on retrying an uncertain model send remain in force.
