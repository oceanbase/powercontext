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
3. On the panel's **Models** page, choose a provider preset (DeepSeek, OpenAI, or Custom), enter the model name and key, and save once **Test connection** succeeds. The upstream key is kept in the local service's protected configuration (mode 0600); it does not go into the DSH profile or DSH's credential store.

These steps describe DSH Desktop, the primary path. On `dsh web` the panel's write operations are available only after the local owner is confirmed; see section 6.

After that, DSH's model selector shows **PowerContext gateway** with the models entered.

## Use

- Select a model under **PowerContext gateway** in a session: the gateway recalls, injects, and captures for that session. The plugin registers no PowerContext MCP tools with the model and sends no recall or capture requests of its own.
- Select any other model: the plugin works as it does today (prompt capture, one recall per turn, MCP tools).
- On the gateway route, a conversation continues when Core is unreachable, but that turn uses no memory; the panel and the status bar show "this turn did not use memory" with the reason.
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
        baseURL: http://127.0.0.1:8000/gateway/v1
        apiKeyEnv: POWERCONTEXT_DSH_GATEWAY_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: <model name>
```

- The write is the settings service's merging update, so the user's other providers are kept.
- The route declares `compat.supportsStrictMode`, as the gateway provider snippet in the integration guide does, so function tools are sent with an explicit `strict: false`.
- The route lives in the user's profile layer. DSH's plugin management offers no removal hook, so the route is removed by the plugin's `/pc route remove` command; removing the plugin only through the DSH interface leaves the route in the model selector, and the documentation tells users to run the removal command first. `powercontext setup dsh --remove` keeps its rule of not rewriting the user's patch: when the patch still declares the route, its result says so.
- A profile without the settings service (headless, for example) does not get the route automatically; the documentation provides the equivalent patch fragment.
- A second `llm-pi-ai` instance is not mounted: it fails to load because it declares the built-in provider directory again.
- `baseURL` points at the local service's single external port; see section 6.
- The plugin does not generate the gateway access key. `powercontext service` allocates it and keeps it in the PowerContext data directory, where every host that shares the service reads it; the plugin only passes the value it read to `llm-pi-ai` through DSH's credential service as `POWERCONTEXT_DSH_GATEWAY_KEY` and never rewrites it. When the service runs without an access key on loopback, this credential has no authentication role. Changing the process environment at runtime has no effect on DSH, which reads a snapshot of the environment taken at launch.

## 3. Switching per session

The plugin follows the model selection that DSH fixes for each step:

| Behavior | Gateway route selected | Another route selected |
| --- | --- | --- |
| Plugin's prompt-time recall and injection | off | current behavior |
| Plugin's prompt capture | off | current behavior |
| PowerContext MCP tools | hidden from that Agent | current behavior |
| Guidance | omitted from that step's system prompt | current behavior |
| Skill | stays registered | current behavior |
| `powercontextCompanionMemory` service | unavailable for that session | current behavior |
| `X-PowerContext-Scope-ID` / `X-PowerContext-Conversation-ID` / `X-PowerContext-Turn` headers | sent | not sent |
| `/pc` commands, panel, Dashboard | available | available |

Implementation constraints:

- DSH resolves a step's tool set before `agent/pre-step`. The tools are therefore hidden on `agent/created` from the Agent's current model selection, and synchronized again on every pre-step for the steps that follow.
- The first step after a mid-session model change may still have the previous tool visibility; this is a known boundary, see the unresolved questions.
- When a session into which the plugin injected snapshots moves to the gateway route, Core rejects the prepared-context blocks in its history. The plugin tells the user to start a new session when that switch happens.
- DSH assembles the system prompt per step, with that step's model selection, so the guidance can be omitted per step. A Skill is registered globally in DSH and there is no interface to hide it per session; it stays visible on the gateway route, where the MCP tools it describes are unavailable.
- The content returned by `powercontextCompanionMemory` carries a prepared-context block, and the gateway rejects a block it did not inject itself, so the service is unavailable for sessions on the gateway route. The `powercontext-dsh-pet` adapter does not use this service; it reaches Core directly with the pet's own bound Scope and is not affected by per-session switching.
- Model requests on this route that are not turns of a session are marked `X-PowerContext-Turn: internal`: requests DSH marks with a `purpose` (compaction, session titles, auto review), and requests that did not pass a session pre-step, such as requests made by other plugins in the same host. The gateway only forwards them.
- The existing global switches `promptRecall` and `capturePrompts` stay, for users who deploy the gateway themselves.

## 4. Scope

The plugin sends the Scope it resolves for the current working directory to the gateway in `X-PowerContext-Scope-ID`, so the gateway's recall and capture land in the same Scope as the `/pc` commands. Resolution uses the plugin's existing resolver: Core resolves the workspace binding, with fallback to the Server's default Scope allowed. When resolution succeeds, the plugin sends that Scope explicitly, whether it is a bound Scope or the Server's default Scope.

When the resolution request fails, times out, or returns no usable Scope, the plugin does not let the gateway choose another Scope: it sends `X-PowerContext-Turn: internal` for that request, and the gateway forwards it without recall, injection, or capture. This matches the plugin path's existing behavior of skipping recall and capture when no Scope is resolved. On this route, every request from the plugin therefore either carries a resolved Scope or is marked as not taking part in memory; these requests never use the gateway instance's default Scope.

## 5. Distribution

| Artifact | Channel | Notes |
| --- | --- | --- |
| `powercontext-dsh` | npm | The existing release job; the first publication still has to happen |
| `powercontext-gateway-<platform>-<arch>` | npm, as optional dependencies of the plugin | Each package holds one executable, about 10 MB; the package manager selects by platform; a download channel only |
| Core runtime archive | GitHub Release, downloaded on first use | Carries its own interpreter and dependencies; the user needs no Python, uv, or Git |

The Core runtime reuses the output of the managed resource producer (`prepare_managed_resources.py` and `produce_managed_resources.py`). The plugin downloads from the address in a pinned manifest, verifies the SHA-256, and unpacks into a version-named subdirectory of the PowerContext data directory. The rendering layer cannot supply download addresses, commands, or installation paths.

The gateway's npm platform packages are only a download channel. Preparation copies the executable into the PowerContext data directory, where it is managed per version alongside the Core runtime; the service definition refers to that copy and not to DSH's `node_modules`. Removing or upgrading `powercontext-dsh` therefore does not move or delete a file that a service shared with other Agents depends on.

The runtime archive is currently about 205 MB, 745 MB unpacked, of which the interpreter's shared library and executables are stored as full duplicate copies (about 250 MB). Removing these duplicates, and providing a download mirror reachable from mainland China, are prerequisites of delivery item 5.

## 6. Service management

**Deployment shape.** The `powercontext service` definition is extended to cover the gateway: the gateway is registered, started, and stopped together with Core, in the combined deployment, with a UDS between the two and a single loopback port to the outside. The port stays 8000, so the existing `/pc`, Dashboard, CLI, and Desktop clients keep their address. This requires lifting the restriction in `service/launcher.py` that currently rejects UDS for personal services. In the combined deployment recall injection is on by default, and capture is turned on explicitly with `PC_GATEWAY_SEDIMENT=on`. When the gateway stops, Core is unreachable as well; the remedy in that case is to recover the gateway, not to bypass it.

**Ensuring the service runs.**

- At startup the plugin first probes the service's health endpoint. When it answers, the plugin runs no command; `service status` costs about 4 seconds to start and stays off the fast path.
- When the probe fails, the plugin reads `service status --json`: not installed → `install` after the user confirms; installed, not running, and not stopped manually → `start`; stopped manually → show the state only.
- The service definition binds the absolute paths of the runtime and of the gateway executable in the PowerContext data directory. After an upgrade, run `install` again; when a database migration is required, complete it before starting.

**Keys.** Two different keys are involved:

| Key | Purpose | Ownership and storage |
| --- | --- | --- |
| Gateway access key | A host reaching the local gateway | Allocated by `powercontext service`, kept in the PowerContext data directory; hosts only read it |
| Upstream API key | The gateway and Core reaching the upstream model | Kept in the service's protected configuration (mode 0600); the panel never displays it |

**Ownership of configuration.** Several clients (Desktop, the CLI, the DSH plugin) share one service. Who may change the service's configuration, how changes are merged, and how the service is registered again after the environment file's pinned identity changes are specified by a separate configuration management design. This proposal does not define those rules; delivery item 6 (the panel's model configuration page) aligns with that design once it is settled. When the machine already has a service, for example one registered by Desktop, the plugin reuses it: it does not register it again and does not change the runtime it is bound to.

**Behavior when Core is unreachable.** The managed service runs with `PC_GATEWAY_DEGRADE=passthrough`: when the gateway is running but cannot use Core, it forwards requests without recall or capture. That is acceptable only if the user can see that memory is not in effect, so the plugin must show it: on this route the plugin resolves the Scope through Core before every step, a failed resolution marks the request as not taking part in memory as described in section 4, and the panel and the status bar show "this turn did not use memory" with the reason. When the whole service is stopped, requests cannot be forwarded, and the plugin's error message offers the two ways to recover: start the service, or switch to a direct model.

**The panel's write operations.** The panel grows from a read-only status view into something that downloads and unpacks a runtime, registers a service that starts at login, stores the upstream key, and changes DSH's model configuration. These operations keep the status interface's existing local-owner decision, without loosening it:

| Host | Panel write operations |
| --- | --- |
| DSH Desktop | Available, with a confirmation before each operation |
| `dsh web` with `ownerLocal` configured | Same as Desktop |
| `dsh web` without a confirmed local owner | Not available; the panel shows the current state and the equivalent terminal commands |

## 7. Providers, models, and protection mode

- One gateway instance has one upstream endpoint per protocol (one for Chat Completions, one for Responses), or one subscription channel; only one subscription channel can be selected at a time, and it replaces the upstream API key. The first version of the panel configures one provider that uses an API key and offers three presets: DeepSeek, OpenAI, and Custom. A preset fixes the protocol and the endpoint, so the user does not have to decide between Responses and Chat Completions. **Test connection** sends one minimal request with the entered model before saving.
- The route prefers the Responses protocol. DeepSeek's API offers a stateless Responses-compatible interface (`base_url` `https://api.deepseek.com`, streaming and function tools supported, `store` and `previous_response_id` not supported), so DSH's default models also use the Responses route; providers that offer only Chat Completions use the Chat route.
- Several models of one provider can be registered. With Core protection mode `disabled`, the gateway forwards by the model name in the request and is not limited to one model.
- This proposal targets individual users and is designed and accepted only under Core's default `disabled` protection mode. `enforcing` mode requires each target to declare its model, window, and cache policy and belongs to team deployments; the panel does not generate that configuration and does not offer this route in that mode.
- Using several providers at once needs several gateway instances or changes to the gateway itself and is out of scope.
- The model used for memory extraction is configured on the Models page and defaults to "automatic". In automatic mode, extraction continues from the request prefix retained for the turn, so it uses the model of that turn's conversation and reuses its prefix cache; when the prefix is unavailable or is not cheaper than ordinary extraction, it falls back to Core's generation model, which defaults to the first model on the Models page. When the user names an extraction model, that model is used. Extraction is billed to the user's upstream account, and the Models page says so.

## 8. Relation to the existing paths

- The source installation through `powercontext setup dsh` stays, for development and debugging.
- Deploying the gateway by hand stays; when the user already declares the route, the plugin does not overwrite it.
- Registering the `recommended` MCP toolset by default ([#2040](https://github.com/oceanbase/powercontext/issues/2040)) is independent of this proposal and can be delivered separately.

## 9. Implementation and acceptance

Suggested delivery order; each item is usable on its own:

1. Complete the first npm publication of `powercontext-dsh`; until then the documentation recommends the source installation.
2. The plugin registers the model route, switches per session, and provides the command that removes the route (with a gateway the user runs).
3. The plugin sends the Scope header, delivered in the same change as item 2, so the gateway route never uses the gateway instance's default Scope.
4. npm platform packages for the gateway; `powercontext service` covers the gateway in the combined deployment and allocates the gateway access key.
5. Publication of the Core runtime archive, and the plugin's bootstrap installation. Prerequisites: an archive without duplicates, and a download mirror reachable from mainland China.
6. The panel's model configuration page, aligned with the separate configuration management design.
7. The gateway forwards streamed output to the client as it arrives in the `disabled` protection mode. Core permits early release per request in the allowed `before_send` result; the gateway buffers the reply while forwarding it, and the release record and capture complete after the stream ends. A client that disconnects before the reply ends cancels the call; a disconnect after the reply is complete does not cancel the remaining work, which finishes within a bounded time while the concurrency permit stays held. The Chat Completions route is delivered first, then the Responses route. Until this is delivered, the documentation does not present the route as the default recommendation.

Acceptance has to run on a real DSH host and distinguish real execution from fixtures:

- In a new session on the gateway route, a decision the assistant made itself is recalled in another new session, and the recall comes from the gateway's injection rather than a guess by the model.
- In the same installation, a session on another route keeps the current behavior and the gateway receives no request.
- Starting DSH repeatedly, and running several DSH processes at once, leaves the service's main process unchanged.
- After the user stops the service manually, starting DSH does not resume it.
- After the removal command, no route or credential is left in the user's profile.
- When Scope resolution fails or Core is unreachable, a conversation on the gateway route continues, no Source is added to the gateway's default Scope, and the panel shows that the turn did not use memory.
- After delivery item 7, a reply on the gateway route appears progressively, and the delay before the first output is comparable to calling the same model directly.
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
| The plugin sends the Scope header on the gateway route | The Source landed in the Scope the plugin resolved; nothing was added to the gateway's default Scope |
| Scope resolution fails on the gateway route | The turn completed; the gateway recorded the requests as internal; no Source was added in any Scope |
| Time until the first delta of a streamed request through the gateway (protection mode `disabled`) | Two runs each on the Chat Completions and Responses routes; the first delta always arrived when the whole reply ended (11–17 seconds) |
| Live forwarding on the Chat Completions route (the build of [#3035](https://github.com/oceanbase/powercontext/pull/3035), protection mode `disabled`) | The first body byte arrived after 0.41–1.62 seconds (whole reply 9.4–11.5 seconds); three runs read to the end and three closed at `[DONE]`, all captured; two runs closed in the middle of the reply were cancelled and added no Source; two runs in `shadow` mode still arrived at once when the reply ended |

Not verified: Windows (including WSL2) and macOS; DSH Desktop; changing the model in the middle of a session; a real npm optional-dependency installation; a service definition that covers the gateway; DeepSeek models through the gateway (its Responses API is stateless and supports streaming and function tools); providers other than OpenAI; model requests made through the gateway route by other plugins in the same host (for example dsh-pet).

# Drawbacks

- **An API key for the upstream model is required.** DSH defaults to the official models through a DeepSeek account login. The account login and an API key use the same inference service and differ only in the credential: the former sends a login token, the latter a key. The gateway does not read DSH's login token, so these users first create an API key on the DeepSeek platform and enter it in the panel.
- **No live streaming on the gateway route.** The gateway returns content to the client only after the release check passes: it receives the whole upstream reply and then replays it as stream events at once. The user sees no output until the entire reply has been generated, which is most noticeable with reasoning models and long code replies, and a reply above the response buffer limit (1 MiB) fails. This holds on both the Chat Completions and the Responses route. In the `disabled` protection mode Core's release check does not inspect the reply, so this wait protects nothing; delivery item 7 removes it.
- **The gateway route is unavailable while the service is stopped.** The plugin path only loses memory when Core is unreachable; on the gateway route the model request itself goes through the local service, so a stopped service means starting it or switching models.
- **On the gateway route the model cannot call memory tools.** Model-initiated search, explicit remembering, handoff, and candidate review are unavailable on that route; the user does them with `/pc` commands.
- **Windows needs WSL2.** The gateway depends on Unix sockets and Unix signals and has no native Windows executable; per the current documentation the gateway and Core run together in WSL2. The first version does not install or start the service automatically on Windows; the documentation gives the manual steps inside WSL2.
- **Skill and removal are cleaned up incompletely.** The Skill stays visible on the gateway route, and removing the plugin only through the DSH interface leaves the model route. Both follow from the interfaces DSH offers today.
- **One more step on `dsh web`.** Without a confirmed local owner the panel performs no write operation, and the user completes preparation and configuration in a terminal.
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
- Live forwarding on the Responses route: the gateway currently sends the upstream request without streaming. Forwarding live requires asking the provider to stream when the upstream request is rendered, before `before_send`, while the permission arrives only in the `before_send` result; how the gateway learns before the check that early release is available (for example a hint in Core's capability discovery) is not decided.
- Whether DSH offers an interface to show "this turn did not use memory" inside the session; without one the notice appears only in the panel and the status bar.
- Whether several providers need to be configured at once, and whether several gateway instances or routing inside the gateway should support that.
- The size of the runtime archive after removing duplicates, and who provides and maintains the download mirror.
- Extraction quality with a small model as Core's generation model: in the verification, one turn stated three facts and only two became memories.

# Future possibilities

- Whole-turn capture without the gateway for account-login users: the plugin reads the assistant's output from `agent/assistant-stream` and captures it.
- Restore a small set of read-only tools (memory search, for example) on the gateway route, in the same Scope the gateway uses.
- Bring the same "model route plus one managed service" pattern to other hosts that let a plugin register a model provider.
