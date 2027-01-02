# OAuth subscriptions

A Gateway process can serve several API-key providers and subscription channels at once. Clients choose a model in each request; the resolved channel's account must have access to that model and API. Subscription credentials authenticate the upstream service, separately from Gateway and Core authentication.

For one subscription, the legacy `PC_GATEWAY_SUBSCRIPTION` settings still select the only channel. To run several destinations, configure named channels (see [Multiple channels](#multiple-channels)).

## Choose a channel

| `PC_GATEWAY_SUBSCRIPTION` | Login and renewal | Supported routes and limits |
| --- | --- | --- |
| `codex` | The Gateway reads the Codex CLI's `auth.json`. The CLI renews it. | Responses only. The upstream requires `store:false` and `stream:true`. |
| `copilot` | Gateway device login or an existing GitHub OAuth token in a private file as `oauth_token`; the token is sent directly, following Pydantic AI. | Chat Completions and Responses, subject to model support. Default github.com service only; GHE and Auto model negotiation are unsupported. |
| `grok` | Grok CLI `auth.json`; the Gateway refreshes it under the CLI's `auth.json.lock`. | Chat Completions and Responses at `api.x.ai/v1`. This does not provide Magpie's separate SuperGrok proxy path. |
| `qwen` | Independent Gateway device login with automatic refresh. | Qwen Code Plus/Pro Chat Completions at `api.qwen.ai/compatible-mode/v1`. Legacy free OAuth and API-key plans are separate products. |
| `kimi` | Independent Gateway device login with automatic refresh. | Coding Chat Completions and Responses at the supported `.com` or `.ai` endpoint. Account, region and model access must match. |
| `gemini` | Read-only Gemini CLI `oauth_creds.json`; the CLI owns renewal and onboarding. | Chat ingress converted to non-streaming Code Assist. Context injection is disabled; images and signed thought continuations are unsupported. |
| `claude` | An installed Claude Code CLI signed in to `claude.ai`; the CLI owns renewal. | Fresh text-only Chat turns. Tools, MCP, streaming and persistent sessions are disabled. Requires a confirmed non-enforcing Core deployment. |

With `stream: true` on an [independent route](#configure-core-protection), the Gateway delivers server-sent events (SSE) as they arrive. Kimi, Copilot and Grok can stream both Chat Completions and Responses. Qwen can stream only Chat Completions, and Codex only Responses. The selected model must support the requested API and streaming. Managed subscription routes wait for Core to check the complete reply. Non-streaming clients receive JSON.

## Multiple channels

`PC_GATEWAY_CHANNELS` accepts a JSON array (or an object keyed by channel ID) and `PC_GATEWAY_CHANNELS_FILE` reads the same document from a file. Set only one of them. Each channel has its own adapter, endpoints, server-side credentials, Core profile and optional model aliases and output-token ceilings:

```json
[
  {
    "id": "openai",
    "profile": "approved-openai",
    "upstream_url_chat": "https://api.example/v1/chat/completions",
    "upstream_url_responses": "https://api.example/v1/responses",
    "upstream_api_key": "provider-secret",
    "models": {"fast": "provider-fast-model"},
    "output_token_ceilings": {"provider-fast-model": 4096}
  },
  {
    "id": "codex",
    "profile": "approved-codex",
    "adapter": "codex",
    "subscription_credentials": "/private/codex/auth.json",
    "upstream_url_responses": "https://chatgpt.com/backend-api/codex/responses",
    "models": {"fast": "gpt-5-codex"}
  }
]
```

`adapter` is `api_key` by default, or one of `codex`, `copilot`, `grok`, `qwen`, `kimi`, `gemini` or `claude`. A subscription channel requires `subscription_credentials`; Claude uses `cli-managed`. `profile` defaults to the channel ID; `responses_profile` can override it for Responses. `upstream_api_key_chat` and `upstream_api_key_responses` override the shared `upstream_api_key` per route.

The optional `output_token_ceilings` object maps exact upstream model IDs (after alias resolution) to positive integer ceilings for this channel only. Use separate channels for deployments of the same model that have different ceilings. The Gateway returns HTTP 400 `output_token_limit_exceeded` with the client request's `field` and the allowed `maximum` before forwarding a request that exceeds its ceiling. This covers Chat's `max_completion_tokens` (which takes precedence over `max_tokens`) and `max_output_tokens` on Responses and retained-prefix extraction. Extraction applies the ceiling of the channel and upstream model recorded with the retained prefix. Omitted limits and explicit values within the ceiling or for models without a configured ceiling retain their existing handling, including Core checks where applicable. There is no default, automatic clamping, learning or retry.

Selection precedence is:

1. The `X-PowerContext-Channel` request header.
2. A `channel/model` model ID whose prefix is a configured channel ID.
3. A model alias mapped by exactly one channel.
4. `PC_GATEWAY_DEFAULT_CHANNEL` for model names that match no alias.

A bare model mapped by two channels is rejected as `ambiguous_model` even when a default channel exists. An unknown explicit channel returns `unknown_channel`, and a model with no alias or default returns `unknown_model`. These responses never select a different account. If a slash model is both a literal alias and a channel-qualified model, the Gateway rejects it as `ambiguous_model` unless both interpretations resolve to the same channel and upstream model. Use the header to select the intended channel. An exact alias on that channel is treated literally; otherwise a different channel qualifier returns `conflicting_channel`.

`PC_GATEWAY_DEFAULT_CHANNEL` is optional when exactly one channel is configured. Channel IDs are unique, nonempty, at most 64 characters, and contain only ASCII letters, digits, `.`, `_` or `-`. Duplicate IDs and malformed configuration refuse startup.

The selected channel supplies the upstream endpoint, model translation, protocol adaptation, credentials and Core `target_profile`. Named channels namespace Gateway-generated conversation identities for Core capture, and each channel owns its prepared-context replay, prefix retention and renewal state, so one expired login does not prevent another channel from serving requests. The gateway still sends every resolved request through the same Core admission and release checks.

For named Responses channels, provider-managed `previous_response_id` and `conversation` are accepted only when a completed, Core-released response registered that ID for the same Scope and channel. The process-local registry retains up to 32,768 links for 15 minutes and does not preserve them across a restart. Unknown, expired or cross-channel links return `409 continuation_channel_unverified`; resume with full history instead. This does not change the legacy one-channel configuration.

## Model discovery

For a single subscription, set `PC_GATEWAY_SUBSCRIPTION_MODELS` to a JSON array of upstream model IDs or an object mapping client aliases to upstream IDs. After device login and Core setup, run the Gateway from `gateway/`. This example advertises `coding` for a Kimi account that supports `kimi-for-coding`.

```bash
PC_GATEWAY_SUBSCRIPTION=kimi \
PC_GATEWAY_SUBSCRIPTION_CREDENTIALS=/private/powercontext/oauth/kimi.json \
PC_GATEWAY_SUBSCRIPTION_MODELS='{"coding":"kimi-for-coding"}' \
./target/release/pc-gateway
```

Use `PC_GATEWAY_SUBSCRIPTION_MODELS='["kimi-for-coding"]'` to keep the original ID. With `PC_GATEWAY_CHANNELS` or `PC_GATEWAY_CHANNELS_FILE`, set `models` on each subscription channel in the same format. Named channels ignore the single-subscription settings. Use unique IDs in a list and unique keys in a map. Subscription model IDs and aliases must be nonempty. Named API-key channels can map an empty client model to a provider default, for example `{"":"provider-default"}`. These mappings stay out of subscription discovery.

Query `GET /gateway/v1/models`, `/v1/models` or `/models` with the Gateway key when configured. For the alias example, send `"model":"coding"` in Chat Completions or Responses. If multiple channels define `coding`, discovery uses a qualified ID such as `work/coding` when it resolves unambiguously. If the qualified ID also conflicts, that entry is omitted. To list a single channel's literal aliases, send `X-PowerContext-Channel` on both the list and generation requests.

The list describes configured routes. Discovery does not read subscription credentials, check account entitlements or spend generation quota. Choose IDs supported by the account, region and requested API. Until routes are ready or when no IDs are configured, the list is empty. You can still enter a known upstream ID manually in the client's `model` field once routes are ready. For a named channel, select it with the channel header or a `channel/model` ID.

## Configure credentials

Build and run commands from `gateway/`. For an existing Codex login:

```bash
PC_GATEWAY_SUBSCRIPTION=codex \
PC_GATEWAY_SUBSCRIPTION_CREDENTIALS=/private/codex/auth.json \
PC_GATEWAY_UPSTREAM_PROFILE=approved-codex \
./target/release/pc-gateway
```

Keep the Core connection, Scope and authentication settings from the [deployment guide](../docs/en/docs/operate/deploy-server.md#gateway-authentication-boundaries).

For a new Qwen login, create a private directory and follow the device authorization prompt:

```bash
install -d -m 700 /private/powercontext/oauth
./target/release/pc-gateway login qwen /private/powercontext/oauth/qwen.json

PC_GATEWAY_SUBSCRIPTION=qwen \
PC_GATEWAY_SUBSCRIPTION_CREDENTIALS=/private/powercontext/oauth/qwen.json \
PC_GATEWAY_UPSTREAM_PROFILE=approved-qwen \
./target/release/pc-gateway
```

The same login command supports `copilot` and `kimi`. It creates a new `0600` file and refuses to overwrite an existing file. For reauthorization, choose a new path and update the service configuration. Keep credentials on a local filesystem that supports OS locks and atomic rename, writable only by the service user.

All HTTP channels require `PC_GATEWAY_SUBSCRIPTION_CREDENTIALS`; the Gateway does not search home directories or keychains. Qwen and Kimi use Gateway-owned grants, so their CLI refresh tokens cannot be copied into these stores as independent logins. Codex and Gemini files must remain usable by their original CLIs for renewal.

For Gemini, set the credential path to the existing `oauth_creds.json`. The Gateway discovers an onboarded project and tier through `loadCodeAssist`; `GOOGLE_CLOUD_PROJECT` or `GOOGLE_CLOUD_PROJECT_ID` can select an already configured project. It does not perform onboarding or enable credit overage. Google OAuth login alone does not establish Code Assist entitlement.

For Claude, no Gateway credential file is needed. Sign in with `claude auth login`, set `PC_GATEWAY_SUBSCRIPTION=claude`, and optionally set `CLAUDE_CLI_EXECUTABLE` to the installed executable. API-key, custom Anthropic endpoint, cloud-backend and explicit OAuth-token environment overrides are rejected. The installed CLI must support the adapter's print-mode flags.

HTTP destinations are limited to each provider's supported HTTPS endpoints, and redirects are disabled. `PC_GATEWAY_UPSTREAM_URL_CHAT` and `PC_GATEWAY_UPSTREAM_URL_RESPONSES` may select an allowed endpoint or disable a route with an empty value. Errors and uncertain delivery do not trigger authentication-layer model replay. An interrupted refresh can require a new login if the remote service rotated a token before its replacement was saved.

## Check local credentials

Run `pc-gateway subscription-status` as the Gateway service user with the same working directory and channel configuration. The command reads local files without starting a listener, contacting Core or a provider, launching a CLI, starting login or refreshing tokens. For example, while Kimi browser approval is pending, run this in another terminal from `gateway/`.

```bash
PC_GATEWAY_SUBSCRIPTION=kimi \
PC_GATEWAY_SUBSCRIPTION_CREDENTIALS=/private/powercontext/oauth/kimi.json \
./target/release/pc-gateway subscription-status
```

```json
{
  "provider_access": "unchecked",
  "channels": [
    {
      "id": "default",
      "subscription": "kimi",
      "credential_status": "missing",
      "action": "Complete login or check the configured credential file."
    }
  ]
}
```

After approval writes the file at the configured path, rerun the command. The status changes to `available` without restarting the Gateway. The public `/healthz` endpoint can report `model_ready=true` throughout because it measures route readiness.

| `credential_status` | Meaning and next step |
| --- | --- |
| `missing` | The file does not exist. Finish login or check the configured path. |
| `unreadable` | The file cannot be read or fails the adapter's local checks. Check permissions, file format and login. |
| `available` | The file passes local checks. A model request may still require token refresh. Provider access, quota and model entitlement remain unverified. |
| `cli_managed` | Claude owns the login. Check it separately in the Claude CLI. |

The single subscription has ID `default`. With `PC_GATEWAY_CHANNELS` or `PC_GATEWAY_CHANNELS_FILE`, the report lists each named subscription independently and omits API-key channels. Exit code `1` means at least one file is missing or unreadable, `2` means the subscription configuration could not be loaded, and `0` means no file problems were detected. Use the per-channel results for diagnosis. A missing file leaves other channels available.

## Configure Core protection

The Gateway reads Core capabilities at startup. When Core advertises `powercontext.gateway-independent.v1` with access control and inference protection disabled, a locally configured subscription can use the [independent route](README.md). The Gateway contacts Core for optional recall and capture without per-request checks. The subscription's endpoint, credential and protocol requirements still apply.

On managed routes, Core checks the final target, model and protocol against `PC_GATEWAY_UPSTREAM_PROFILE`. Required target binding always uses the managed route. See [inference protection](../docs/en/docs/operate/inference-protection.md) for profile configuration.

| Channel | Profile requirement |
| --- | --- |
| Chat Completions channels | Use `openai-chat` with the approved model and exact endpoint. |
| Responses channels | Use `openai-responses`. Codex and Kimi require streaming requests; complete SSE results are converted to JSON before release checking. |
| Gemini | Use `google-codeassist-chat` with the actual Code Assist endpoint and model. Core checks the final Code Assist input and converted Chat output. |
| Claude | Use `claude-cli-prompt` with `endpoint: "claude-cli://execute"`. Checks cover the stdin prompt and normalized result. Enforcing or unknown Core protection rejects execution. |

When Core advertises enforcing protection, the Codex subscription adapter preserves an explicit `max_output_tokens` on the final Responses request. Configure the host to supply a positive bound within the approved profile on every call, including summaries and tool continuations. A profile ceiling alone does not supply a missing bound. Core withholds missing limits and checks the complete response before release. The Gateway never retries a rejected request without its bound.

Endpoint support varies. Validate a completed turn and a limit-truncated turn with the target model before deployment. Incomplete results and encrypted reasoning are withheld. The non-enforcing adapter continues to omit this field for compatibility with endpoints that reject it.

The Codex subscription adapter also omits `temperature`, `top_p`, and `prompt_cache_options` before Core checks the final request. The endpoint uses its own sampling and cache defaults. For multi-turn sessions, use `store: false` and send the conversation history, including tool calls and their results, in `input`. The endpoint rejects `previous_response_id`, which refers to stored response state.

The Codex subscription receives `session-id` from the client header or, when absent, the request's
`prompt_cache_key`. Prefix extraction sends the same session value. This helps the provider route related
requests. It cannot guarantee a cache hit. Other providers do not receive this header.

Memory extraction over the cached prefix is enabled by default on `codex` when Core is confirmed as non-enforcing at startup; `PC_GATEWAY_PREFIX_EXTRACTION=off` disables it. Each extraction request is sent with the credentials in the Codex login at that moment, counts against that account's usage limits, and has no output limit; a request that asks for one is refused with `output_limit_unsupported`, and Core uses normal extraction. See [prefix extraction settings](../docs/en/docs/operate/deploy-server.md#memory-extraction-over-the-cached-prefix).

Gemini maps Chat output limits to `request.generationConfig.maxOutputTokens`. Responses containing thought signatures are withheld; signed tool continuations are unsupported. Plain thought text is retained in the checked result. Claude checks cannot inspect the CLI's internal HTTP calls, retries or token budget, so enforcing Core always withholds this execution path, including after a runtime policy change.

Do not route Core's own generation calls back through a Gateway with automatic recall or capture enabled without a separate recursion boundary. These global features cannot distinguish internal generation from ordinary clients.

## Codex continuation

With `PC_GATEWAY_SUBSCRIPTION=codex`, independent streaming Responses requests automatically try a WebSocket
from Gateway to the subscription endpoint. Clients keep sending their full HTTP history. A client that supplies
`previous_response_id` or `conversation` retains control over continuation. Managed routes, internal requests,
prefix extraction and non-streaming clients keep their existing HTTP path.

- Gateway uses the existing endpoint, proxy and certificate settings. Reuse requires a session or thread ID and
  the same endpoint, credential, account, Scope, conversation, session, thread and explicit task, where present.
  Only validated thread and turn identifiers are used from Codex task metadata. The first provider-issued
  `x-codex-turn-state` for a known task is reused for that task over WebSocket and HTTP. Client routing tokens
  and workspace metadata are discarded. Without a task ID the Gateway does not store a turn state.
- Only a completed response on the same live connection can supply `previous_response_id`. The model, tools,
  generation settings, rendered history (including recall and steering) and ordered provider outputs must
  match. If any comparison fails, the request includes full history. A matching continuation sends just the
  new input items alongside the request settings. Memory capture and prefix extraction still use the full
  logical request. A smaller upload alone says nothing about the provider's cache reads or billable tokens.
- A body-free upgrade can be tried once more if it received no headers. If the upgrade is unavailable, the
  Gateway can send the full request over HTTP. A model write that has started is never retried automatically.
  A quiet socket gets a Ping after 30 seconds. Control traffic does not reset the model deadline. An idle
  socket with no inbound frame for 30 seconds cannot be borrowed until a reply arrives. A fresh connection
  starts with full input. In-memory routing and connection state expire automatically and disappear at restart.
- To keep upstream HTTP on a network that blocks upgrades, set `PC_GATEWAY_CODEX_WEBSOCKET=off`. The default
  is `on`. The setting only affects Codex. See [attempt evidence](../docs/en/docs/operate/gateway-evidence.md)
  for the observed protocol, fallback reason, bytes and progress.

## Compatibility and tests

### Codex subscription clients

Point the client provider at the Gateway's `/gateway/v1` base URL and select the OpenAI Responses protocol. Give the client the Gateway API key and configure the Codex subscription credential file on the Gateway. The client can declare an output limit for its own budgeting, but the subscription endpoint cannot enforce that limit.

The following clients completed a streamed text turn, a read-tool call and result, and a later turn in the same session against a real Codex subscription with `gpt-5.6-sol`. The Gateway used UDS to reach Core, with inference protection disabled and recall injection, capture, steering, and prefix extraction off.

| Client | Provider configuration exercised |
| --- | --- |
| DeepSeek Harness `@deepseek-ai/dsh@0.2.2-rc.5` (pi-ai `1.6.0`) | Headless profile, custom `llm-pi-ai` provider with `api: openai-responses`, an `apiKeyEnv` reference to the Gateway key, and the custom provider and model selected by `agent-default-model`. Resume with `--session-id`. |
| Pi `@mariozechner/pi-coding-agent@0.73.1` (pi-ai `0.73.1`) | Custom provider in `models.json` with `api: openai-responses`, the Gateway key, and the model ID. Resume with `--continue`. |
| OpenCode `opencode-ai@1.19.6` | Custom `@ai-sdk/openai` provider with `options.baseURL` set to the Gateway and model `options.store: false`. Resume with `--continue`. |

All three sent `stream: true`, `store: false`, and `max_output_tokens`, and carried tool continuations in `input`. Their normal requests omitted `temperature`, `top_p`, `prompt_cache_options`, and `previous_response_id`. A Pi extension that set the three sampling and cache options reproduced the upstream HTTP 400 for `temperature` and completed all three turns with the Codex adaptation. Separate single-field probes confirmed HTTP 400 for each of the other two options and for `previous_response_id`. In a separate check, a real enforcing Core with a target profile requiring an explicit output limit returned `output_limit_required` for a request carrying `max_output_tokens` at ingress.

DeepSeek Harness loads `$DSH_HOME/.credentials.yaml` during startup. The `0.1.0-rc.6` credential loader expects a flat mapping of reference names to strings. A file with a numeric `version: 1` and nested `refs` fails at startup with “the value for "version" … must be a string”, before any Gateway request. Use a compatible build for that file format, as in the `0.2.2-rc.5` run, or use a separate `DSH_HOME` if an older build is required. Keep the original credential file and profile, including any managed credential records. Add the Gateway provider alongside existing entries in `llm-pi-ai.config.providers` and point its `apiKeyEnv` at a dedicated environment variable.

### Controlled protocol coverage

For Grok Responses, the Gateway flattens namespaced functions for the upstream and restores their names and namespaces before delivering JSON or SSE to the client. Codex, Copilot, Grok and Code Assist reject duplicate JSON keys before response rewriting. On managed routes, Core checks both the original and restored responses before release when tool identities change. `allowed_tools` restricts the forwarded declarations while preserving `auto` or `required`. Ambiguous flattened names, names longer than 64 bytes, unsupported explicit tool choices and top-level union tool schemas are rejected before sending. A required choice with no supported tools is rejected. Claude CLI supports single-turn text execution rather than Magpie's persistent session and tool bridge; token-limit stops are reported as truncated responses.

Run the controlled workspace tests from `gateway/`:

```bash
cargo test --locked --workspace -- --skip live_
```

The [shared OAuth fixtures](../tests/fixtures/oauth/README.md) and [upstream vector notes](../tests/fixtures/oauth/upstream/README.md) describe credential, protocol and process coverage. Tests use synthetic credentials and local peers; live entitlement, quota and installed CLI compatibility require separate verification. Copyright and license terms are in [LICENSES/oauth.md](../LICENSES/oauth.md).

## Target binding mode

Existing subscriptions keep their configured destinations in the default compatible mode. With `PC_GATEWAY_TARGET_BINDING=required`, each Core-approved endpoint must match the subscription's credential destination and protocol; a mismatch sends nothing. Claude CLI cannot satisfy this mode and is rejected before listening. It remains supported in compatible mode only when Core is confirmed non-enforcing. Environment proxy behavior and its trust limits are described in [Gateway installation](../docs/en/docs/operate/install-gateway.md#optional-core-target-binding).
