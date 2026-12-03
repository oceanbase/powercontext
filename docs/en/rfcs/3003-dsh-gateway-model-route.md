---
title: "RFC 3003: Reach the PowerContext gateway from DSH through a model route"
description: A design proposal that lets DSH users install one plugin and use the gateway's whole-turn capture and recall through a selectable model route.
---

- Proposal Name: `dsh_gateway_model_route`
- Start Date: 2026-12-03
- Status: Proposed
- RFC PR: [oceanbase/powercontext#3003](https://github.com/oceanbase/powercontext/pull/3003)
- Tracking Issue: to be created
- Related RFCs: [RFC 2199](2199-powercontext-gateway.md), [RFC 2086](2086-core-inference-gates-and-optional-gateway.md), [RFC 2528](2528-dsh-plugin-ui-and-agent-handoff.md) and [RFC 1892](1892-script-installation.md)
- Related Issues: [#2040](https://github.com/oceanbase/powercontext/issues/2040)

# Summary

The PowerContext DSH plugin registers a model route named `powercontext-gateway` in DSH's model selector. When the user selects it, model requests go through the local PowerContext gateway: the gateway recalls and injects context, and captures the whole turn (user input, tool calls, assistant reply) as a Source. When the user selects another model, the plugin behaves as it does today.

The user installs the plugin the standard DSH way: enter `powercontext-dsh` in **Plugins → Add plugin**. The gateway executable ships in npm platform packages; the Core runtime is downloaded on first use. Core and the gateway run as the current user's persistent service under `powercontext service`. The DSH plugin only makes sure they are running and never starts a second copy. The upstream model's endpoint and key are entered in the plugin panel.

This document is a design proposal; it does not mean the behavior has shipped.

# Motivation

DSH users have two integration paths today, and each has a clear gap.

**The plugin path only remembers what the user said.** The plugin captures the user prompt at the start of each turn; assistant replies and tool results never become Sources. In a real run, a fact the user stated was recalled in a new session, while a decision the assistant made after a tool call was not stored and the new session answered "I do not know". Every hook-based host plugin is designed this way; whole turns are captured only through the gateway.

**The plugin path has a large fixed cost.** The plugin exposes all 63 of the Server's MCP tools to the model. For the same task, the first request is 4,389 input tokens without the plugin and 34,432 with it ([#2040](https://github.com/oceanbase/powercontext/issues/2040) measured the same kind of cost on other hosts).

**The gateway path works well but is hard to install.** The current documentation asks the user to install Core, download the gateway, hand-write a provider in `cordis.patch.yml`, configure Core's upstream target, set several groups of environment variables, and start three processes in three terminals. DSH's own plugin installation takes one name.

**The documented installation does not work today.** `powercontext-dsh` is not published to npm, so entering the package name in DSH as documented returns 404.

The goal is to deliver the gateway path's results with the plugin path's installation experience.

# Guide-level explanation

## Install

1. In DSH, open **Plugins → Add plugin**, enter `powercontext-dsh`, and restart after installation.
2. Open the PowerContext panel in the sidebar. On first open the panel shows "runtime not prepared"; **Prepare** downloads and verifies the Core runtime, then registers and starts the local service.
3. On the panel's **Models** page, enter the upstream model: protocol (Responses or Chat Completions), endpoint, model name, and key. The key goes into DSH's credential store, not into a configuration file.

After that, DSH's model selector shows **PowerContext gateway** with the models entered.

## Use

- Select a model under **PowerContext gateway** in a session: the gateway recalls, injects, and captures for that session. The plugin registers no PowerContext MCP tools with the model and sends no recall or capture requests of its own.
- Select any other model: the plugin works as it does today (prompt capture, one recall per turn, MCP tools).
- Both kinds of session can exist at the same time. `/pc`, `/pc doctor`, the panel, and the Dashboard work in both.

## Service lifecycle

Core and the gateway are the current user's persistent service and do not start or stop with DSH:

- When DSH starts, the plugin probes the service; if it is not running and the user did not stop it, the plugin asks for it to be started.
- If it is already running, the plugin does nothing. Several DSH processes (Web, Desktop, headless) share one service.
- After the user stops it with `powercontext service stop`, the plugin does not start it again; the panel shows "stopped manually" and the command that resumes it.
- The same service is available to other Agents' PowerContext integrations.

## Example

In one session the user asks the assistant to run a script and choose a release codename from its output. The assistant's reply and tool calls are captured with the turn. The next day, in a new session, the user asks "what release codename did we choose?". The gateway injects the related memory before the request reaches the model, and the assistant answers directly. The user never calls a memory tool.

# Reference-level explanation

## 1. Responsibilities

| Component | Responsibility |
| --- | --- |
| DSH plugin | Register the model route; switch its own behavior by the session's selected model; panel configuration; bootstrap the runtime; make sure the service is running |
| `powercontext service` | Register, start, stop, and restart Core and the gateway after a crash; keep the user's explicit stop |
| Gateway | Recall and injection, whole-turn capture, the conversation prefix that prefix extraction needs |
| Core | Storage, extraction, retrieval; admission checks on requests the gateway forwards |

The plugin does not own the Core or gateway processes, does not introduce the standalone Ops bundle, and does not modify DSH source code.

## 2. Registering the model route

The plugin uses DSH's settings service to write one route into the `providers` of the built-in adapter `llm-pi-ai`:

```yaml
- id: llm-pi-ai
  config:
    providers:
      powercontext-gateway:
        displayName: PowerContext gateway
        api: openai-responses
        baseURL: http://127.0.0.1:8787/gateway/v1
        apiKeyEnv: POWERCONTEXT_DSH_GATEWAY_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: <model name>
```

- The write is the settings service's merging update, so the user's other providers are kept.
- The route declares `compat.supportsStrictMode`, as the gateway provider snippet in the integration guide does, so function tools are sent with an explicit `strict: false`.
- The route lives in the user's profile layer, so removing the plugin must remove it; `powercontext setup dsh --remove` and the plugin's removal flow both clean it up.
- A profile without the settings service (headless, for example) does not get the route automatically; the documentation provides the equivalent patch fragment.
- A second `llm-pi-ai` instance is not mounted: it fails to load because it declares the built-in provider directory again.
- The plugin generates the gateway key and stores it through DSH's credential service as `POWERCONTEXT_DSH_GATEWAY_KEY`. Changing the process environment at runtime has no effect on DSH, which reads a snapshot of the environment taken at launch.

## 3. Switching per session

The plugin follows the model selection that DSH fixes for each step:

| Behavior | Gateway route selected | Another route selected |
| --- | --- | --- |
| Plugin's prompt-time recall and injection | off | current behavior |
| Plugin's prompt capture | off | current behavior |
| PowerContext MCP tools | hidden from that Agent | current behavior |
| Guidance and Skill | off | current behavior |
| `X-PowerContext-Conversation-ID` / `X-PowerContext-Turn` headers | sent | not sent |
| `/pc` commands, panel, Dashboard | available | available |

Implementation constraints:

- DSH resolves a step's tool set before `agent/pre-step`. The tools are therefore hidden on `agent/created` from the Agent's current model selection, and synchronized again on every pre-step for the steps that follow.
- The first step after a mid-session model change may still have the previous tool visibility; this is a known boundary, see the unresolved questions.
- When a session into which the plugin injected snapshots moves to the gateway route, Core rejects the prepared-context blocks in its history. The plugin tells the user to start a new session when that switch happens.
- The existing global switches `promptRecall` and `capturePrompts` stay, for users who deploy the gateway themselves.

## 4. Scope

The plugin sends the Scope it resolves for the current working directory to the gateway in `X-PowerContext-Scope-ID`, so the gateway's recall and capture land in the same Scope as the `/pc` commands. Resolution uses the plugin's existing resolver: Core resolves the workspace binding, with fallback to the Server's default Scope allowed. When resolution succeeds, the plugin sends that Scope explicitly, whether it is a bound Scope or the Server's default Scope.

When the resolution request fails, times out, or returns no usable Scope, the plugin does not let the gateway choose another Scope: it sends `X-PowerContext-Turn: internal` for that request, and the gateway forwards it without recall, injection, or capture. This matches the plugin path's existing behavior of skipping recall and capture when no Scope is resolved. On this route, every request from the plugin therefore either carries a resolved Scope or is marked as not taking part in memory; these requests never use the gateway instance's default Scope.

## 5. Distribution

| Artifact | Channel | Notes |
| --- | --- | --- |
| `powercontext-dsh` | npm | The existing release job; the first publication still has to happen |
| `powercontext-gateway-<platform>-<arch>` | npm, as optional dependencies of the plugin | Each package holds one executable, about 10 MB; the package manager selects by platform |
| Core runtime archive | GitHub Release, downloaded on first use | Carries its own interpreter and dependencies; the user needs no Python, uv, or Git |

The Core runtime reuses the output of the managed resource producer (`prepare_managed_resources.py` and `produce_managed_resources.py`). The plugin downloads from the address in a pinned manifest, verifies the SHA-256, and unpacks into a version-named subdirectory of the PowerContext data directory. The rendering layer cannot supply download addresses, commands, or installation paths.

The runtime archive is currently about 205 MB, 745 MB unpacked, of which the interpreter's shared library and executables are stored as full duplicate copies (about 250 MB). These duplicates should be removed before publication.

## 6. Service management

- The `powercontext service` definition is extended to cover the gateway: the gateway is registered, started, and stopped together with Core.
- At startup the plugin first probes the health endpoints of Core and the gateway. When both answer, it runs no command; `service status` costs about 4 seconds to start and stays off the fast path.
- When a probe fails, the plugin reads `service status --json`: not installed → `install` after the user confirms; installed, not running, and not stopped manually → `start`; stopped manually → show the state only.
- The service definition binds the absolute path of the runtime. After a runtime upgrade, run `install` again; when a database migration is required, complete it before starting.
- The panel's model configuration is written to the service's environment file (mode 0600): the generation model, an optional embedding model, the gateway's upstream endpoint, and the matching target in Core's `inference.protection.targets`. The upstream key reaches the service through the environment file and the panel never displays it.

## 7. Providers, models, and protection mode

- One gateway instance has one upstream endpoint per protocol (one for Chat Completions, one for Responses), or one subscription channel; only one subscription channel can be selected at a time, and it replaces the upstream API key. The first version of the panel configures one provider that uses an API key.
- The route prefers the Responses protocol. DeepSeek's API offers a stateless Responses-compatible interface (`base_url` `https://api.deepseek.com`, streaming and function tools supported, `store` and `previous_response_id` not supported), so DSH's default models also use the Responses route; providers that offer only Chat Completions use the Chat route.
- Several models of one provider can be registered. With Core protection mode `disabled`, the gateway forwards by the model name in the request and is not limited to one model.
- This proposal targets individual users and is designed and accepted only under Core's default `disabled` protection mode. `enforcing` mode requires each target to declare its model, window, and cache policy and belongs to team deployments; the panel does not generate that configuration and does not offer this route in that mode.
- Using several providers at once needs several gateway instances or changes to the gateway itself and is out of scope.

## 8. Relation to the existing paths

- The source installation through `powercontext setup dsh` stays, for development and debugging.
- Deploying the gateway by hand stays; when the user already declares the route, the plugin does not overwrite it.
- Registering the `recommended` MCP toolset by default ([#2040](https://github.com/oceanbase/powercontext/issues/2040)) is independent of this proposal and can be delivered separately.

## 9. Implementation and acceptance

Suggested delivery order; each item is usable on its own:

1. Complete the first npm publication of `powercontext-dsh`; until then the documentation recommends the source installation.
2. The plugin registers the model route and switches per session (with a gateway the user runs).
3. The plugin sends the Scope header, delivered in the same change as item 2, so the gateway route never uses the gateway instance's default Scope.
4. npm platform packages for the gateway; `powercontext service` covers the gateway.
5. Publication of the Core runtime archive, and the plugin's bootstrap installation.
6. The panel's model configuration page.

Acceptance has to run on a real DSH host and distinguish real execution from fixtures:

- In a new session on the gateway route, a decision the assistant made itself is recalled in another new session, and the recall comes from the gateway's injection rather than a guess by the model.
- In the same installation, a session on another route keeps the current behavior and the gateway receives no request.
- Starting DSH repeatedly, and running several DSH processes at once, leaves the service's main process unchanged.
- After the user stops the service manually, starting DSH does not resume it.
- After removal, no route or credential is left in the user's profile.
- With DeepSeek's official endpoint as the upstream, a multi-step turn with tool calls completes through the Responses route, is captured, and is recalled in a new session.

## 10. Existing evidence

The following results come from real execution on one Linux x86_64 host: DSH `0.2.2-rc.5` (headless and web profiles), PowerContext master `9e40f8996`, model `gpt-4.1-mini` (api.openai.com).

| Check | Result |
| --- | --- |
| Plugin path: a new session recalls the assistant's decision | Not recalled; the Sources hold only user prompts |
| Through the gateway: a new session recalls the assistant's decision | Recalled correctly; the Sources are whole turns |
| Input tokens of the first request | No plugin 4,389; plugin path 34,432; gateway route 6,000–7,400 |
| Registering the route through the settings service | Written to the profile layer and merged with an existing provider |
| Switching by the selected model in one installation | On the gateway route the plugin sends no recall or capture request; on other routes the current behavior stays |
| Producing and smoke-testing the runtime archive on Linux | Passed; Core starts in an environment without a system Python |
| Registering with `powercontext service` on Linux | Repeated `start`/`install` keep the main process; recovery after a crash; a manual stop is kept |
| One gateway instance forwarding several models (protection mode `disabled`) | `gpt-4.1-mini` and `gpt-4o-mini` both forwarded |

Not verified: Windows (including WSL2) and macOS; DSH Desktop; changing the model in the middle of a session; a real npm optional-dependency installation; a service definition that covers the gateway; DeepSeek models through the gateway (its Responses API is stateless and supports streaming and function tools); providers other than OpenAI.

# Drawbacks

- **An API key for the upstream model is required.** DSH defaults to the official models through a DeepSeek account login. The account login and an API key use the same inference service and differ only in the credential: the former sends a login token, the latter a key. The gateway does not read DSH's login token, so these users first create an API key on the DeepSeek platform and enter it in the panel.
- **On the gateway route the model cannot call memory tools.** Model-initiated search, explicit remembering, handoff, and candidate review are unavailable on that route; the user does them with `/pc` commands.
- **Windows needs WSL2.** The gateway depends on Unix sockets and Unix signals and has no native Windows executable; per the current documentation the gateway and Core run together in WSL2. The first version does not install or start the service automatically on Windows; the documentation gives the manual steps inside WSL2.
- **The first preparation downloads a large runtime.**
- **A persistent service.** The plugin registers a user service that starts at login on the user's machine; the panel has to say so clearly and obtain confirmation.

# Rationale and alternatives

**Why send model requests through the gateway instead of capturing assistant replies in the plugin.** DSH emits `agent/assistant-stream`, so the plugin can read the assistant's output in process. That would implement turn capture once more in every host's hook plugin and would not benefit from the extraction cost savings on the gateway's conversation prefix. It stays as a fallback for account-login users; see future possibilities.

**Why a model route instead of a global switch.** A route makes "use the gateway or not" one choice in the model selector, switchable per session and without restarting DSH.

**Why reuse `llm-pi-ai` instead of registering an adapter.** DSH lets a plugin register an adapter with `ctx.llm.registerAdapter`, but the plugin would then implement protocol translation, stream chunks, and replay state itself. `llm-pi-ai` already supports hand-declared OpenAI-compatible gateways.

**Why manage everything with `powercontext service` instead of child processes of the plugin.** A child process has no clear owner when several DSH processes run; Core exiting with DSH leaves background extraction no time to finish; other Agents' integrations lose Core when DSH closes. A persistent service plus "only make sure it is running" avoids all three and reuses the existing crash recovery and explicit-stop semantics.

**Why not the standalone Ops bundle.** Ops is valuable because it can repair a Server whose interpreter is broken, at the price of distributing another runtime of about 205 MB. In this proposal the plugin downloads, verifies, and unpacks, and leaves the rest of the lifecycle to `powercontext service` inside the runtime.

# Prior art

- The gateway integrations of Codex and OpenCode: the host's configuration points the model endpoint at the gateway, and the gateway path installs no plugin.
- Desktop's managed local Server: pinned resources, digest verification, and user-service registration.
- DSH's own native modules are distributed per platform as `node-addon-system-<platform>-<arch>`.

# Unresolved questions

- Whether the first step after a mid-session model change needs extra handling of tool visibility, and how to prompt the user when a session with plugin snapshots in its history moves to the gateway route.
- Whether to support the DeepSeek account login separately (a Messages ingress or a dedicated channel in the gateway), so these users need no API key. That work is independent of this proposal.
- How the plugin would install and start the service inside WSL2 on Windows, and whether loopback access between WSL2 and DSH on Windows is reliable.
- When the service definition covers the gateway, whether the gateway and Core use the combined deployment (UDS) or loopback HTTP.
- Whether several providers need to be configured at once, and whether several gateway instances or routing inside the gateway should support that.
- The size of the runtime archive after removing duplicates, and whether a mirror in China is needed.
- Extraction quality with a small model as Core's generation model: in the verification, one turn stated three facts and only two became memories.

# Future possibilities

- Whole-turn capture without the gateway for account-login users: the plugin reads the assistant's output from `agent/assistant-stream` and captures it.
- Restore a small set of read-only tools (memory search, for example) on the gateway route, in the same Scope the gateway uses.
- Bring the same "model route plus one managed service" pattern to other hosts that let a plugin register a model provider.
