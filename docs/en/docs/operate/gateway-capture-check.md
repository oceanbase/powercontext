---
title: Check Gateway capture feedback loops
description: Run a read-only, offline check on Core's background Topic Memory generation route against Gateway capture settings.
---

# Check Gateway capture feedback loops

When PowerContext Core generates Topic Memory in the background, its model requests can pass through a PowerContext Gateway that has conversation capture enabled (`PC_GATEWAY_SEDIMENT=on`). If the Gateway captures those background requests and writes them back into the same Scope that Core is processing, the generated content can trigger repeated background work.

Use the offline, read-only Gateway capture check before deploying standalone configurations to inspect Core's effective background generation route without starting any service, connecting to a database, or calling a model.

## Run the check

You can run the check through the Server CLI or the standalone script:

```bash
pc server check-gateway-capture \
  --env-file ./core.env \
  --gateway-endpoint http://127.0.0.1:18080/gateway/v1 \
  --gateway-capture on
```

Or using the standalone repository script:

```bash
uv run python scripts/check_gateway_capture_loop.py \
  --env-file ./core.env \
  --gateway-endpoint http://127.0.0.1:18080/gateway/v1 \
  --gateway-capture on
```

Add `--json` for machine-readable JSON output that reports the same `finding`, `reason`, and `next_step` as the terminal summary. Add `--process-environment-overrides` to match `pc server run` precedence (where process environment variables override `--env-file`), and `--debug` for redacted diagnostic metadata.

## Findings and exit codes

| Finding | Exit code | Meaning |
| --- | --- | --- |
| `ruled_out` | `0` | For the checked background Topic Memory generation route, this specific capture path is ruled out by a valid `X-PowerContext-Turn: internal` header (ASCII case-insensitive), explicitly disabled Gateway capture (`--gateway-capture off`), or an operator-verified direct route (`--direct-route-verified` without active proxy routing). |
| `potential_feedback_loop` | `1` | The background generation route matches the supplied Gateway endpoint, capture is enabled, and `X-PowerContext-Turn: internal` is absent. Verify the Gateway's target Scope against the Scope processed by Core. A configuration check cannot establish that a loop actually occurred. |
| `invalid_configuration` | `2` | Core configuration could not be loaded, inputs conflict, or a known Gateway route sends an invalid `X-PowerContext-Turn` header value (for example, `true`), which the Gateway rejects with HTTP 400. |
| `insufficient_information` | `3` | Proxy routing (`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` or `--proxy-routing`), a missing Gateway endpoint or capture setting, or unverified differing URLs prevent a conclusion. Different URL strings alone do not prove a direct route. |

## Important boundaries

- **Read-only and offline**: The check never modifies configuration files, starts services, opens databases, or sends network requests.
- **Scoped guidance**: Recommendations apply only to Core's background generation route (`POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS`). Never mark ordinary user traffic with `X-PowerContext-Turn: internal`.
- **Secret redaction**: Normal, error, and `--debug` outputs omit credentials, complete headers, and raw configuration values.
- **Endpoint normalization**: Endpoints that differ only by a trailing slash (for example, `/gateway/v1` vs. `/gateway/v1/`) are treated as equal.
