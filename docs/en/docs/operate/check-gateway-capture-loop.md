---
title: Check Gateway capture loops
description: Run a read-only, offline check on Core's background generation route before deploying with a capturing Gateway.
---

# Check Gateway capture loops

Use `scripts/check_gateway_capture_loop.py` in standalone deployments to check offline whether Core's background Topic Memory generation route may pass through a capturing Gateway without a valid `X-PowerContext-Turn: internal` marker.

The tool is read-only and never starts a service, connects to a database, sends network requests, calls a model, or modifies configuration files. It loads Core settings through the existing `powercontext.server.configuration.server_settings_context` loader, so nested JSON settings, flat environment overrides, and file-authority precedence match Core.

For OpenAI and Anthropic SDK routes, the check reads the effective `OPENAI_CUSTOM_HEADERS` or `ANTHROPIC_CUSTOM_HEADERS` environment setting before applying explicit Core generation headers, preserving the SDK request builder’s case-insensitive header behavior. A supplied but invalid SDK fallback URL is a configuration error, not a missing endpoint.

## Usage

```bash
uv run python scripts/check_gateway_capture_loop.py \
  --env-file /path/to/core.env \
  --gateway-url https://gateway.example/v1 \
  --gateway-capture enabled \
  --format text
```

Replace `--format text` with `--format json` for machine-readable output. Both formats emit the same `scope`, `finding`, `reason`, and `next_step`.

### Options

- `--env-file PATH`: Load a Core environment file offline. By default, the file is authoritative (matching native service and maintenance commands).
- `--process-env-overrides`: Let `POWERCONTEXT_SERVER_*` variables in the process environment override `--env-file` (matching `server run`).
- `--gateway-url URL`: Operator-supplied Gateway model endpoint. Trailing slashes, ASCII host/scheme casing, and default ports (`80`/`443`) are normalized for equality.
- `--gateway-capture {enabled,disabled,unknown}`: Operator-supplied Gateway capture/sediment setting (default: `unknown`).
- `--verified-direct`: Confirm that a differing background generation URL has been verified to bypass the Gateway. Different URL strings alone never prove a direct route.
- `--proxy-configured`: Mark routing as obscured by an external or transparent proxy not visible in `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`.
- `--debug`: Include redacted diagnostic metadata without credentials, full headers, or raw configuration values.

## Findings and exit codes

| Finding | Exit code | Meaning |
| --- | --- | --- |
| `ruled_out` | `0` | On the checked route, a valid `X-PowerContext-Turn: internal` marker (ASCII case-insensitive), explicitly disabled capture, or `--verified-direct` rules out this specific capture path. |
| `potential_feedback_loop` | `1` | The background generation route matches the Gateway endpoint, capture is enabled, and `X-PowerContext-Turn` is absent. Verify the target Scope; a configuration check cannot establish that a loop occurred. |
| `invalid_configuration` | `2` | Core's configuration loader rejected the environment file or settings, or a supplied generation endpoint is invalid (reported separately from missing information). |
| `invalid_input` | `2` | Invalid `--gateway-url`, contradictory `--verified-direct`, or an invalid `X-PowerContext-Turn` header on a known Gateway route (Gateway rejects invalid values such as `true` with HTTP 400). |
| `insufficient_information` | `3` | Endpoint, capture setting, or proxy routing prevents a conclusion. Follow `next_step` to verify the missing facts. |

## Safety and redaction

- Findings apply only to the checked background generation route.
- Never mark ordinary user traffic with `X-PowerContext-Turn: internal`.
- Normal, error, and `--debug` outputs omit credentials, full header maps, header values, URL userinfo/query/fragment segments, proxy values, and raw configuration files.
