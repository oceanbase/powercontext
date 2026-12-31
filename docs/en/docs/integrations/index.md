---
title: Connect Agents
description: Choose Plugins, MCP, Skills, Gateway, an Agent Host, or a Python framework adapter.
---

# Connect Agents

Choose the integration mechanism, then the host or framework:

- **Plugins** package host configuration, tools, hooks, or Skills. Dedicated plugins can join the host lifecycle;
  the portable Agent Plugin provides MCP configuration and a Skill.
- **MCP** exposes Agent tools at the Server's `/mcp` endpoint. MCP alone does not provide automatic prompt capture,
  recall hooks, or Skill installation.
- **Skills** provide discoverable workflow instructions. Installing a Skill does not start the Server or grant host
  tool permissions. Use the [portable Agent Plugin](agent-plugin.md) in a compatible host, or
  [export a managed Skill](../workflows/configure-agent-skill-targets.md).
- **Gateway** adds context injection and optional conversation capture to compatible model traffic. The host sends
  model requests through a separately running Gateway; explicit Agent tools still use MCP or a plugin.

## Model traffic through the Gateway

The Gateway serves OpenAI-compatible Chat Completions and Responses at `/gateway/v1/chat/completions` and
`/gateway/v1/responses`. It does not serve Anthropic Messages. Start with [Install the Gateway](../operate/install-gateway.md),
then follow the host-specific settings and limits for [Codex](codex.md#leave-prompt-time-context-to-the-gateway),
[DeepSeek Harness](dsh.md#leave-prompt-time-context-to-the-gateway), [Hermes](hermes.md#leave-prompt-time-context-to-the-gateway),
[Kimi Code](kimi-code.md#leave-prompt-time-context-to-the-gateway), [OpenClaw](openclaw.md#leave-prompt-time-context-to-the-gateway),
[OpenCode](opencode.md#leave-prompt-time-context-to-the-gateway), [Pi](pi.md#leave-prompt-time-context-to-the-gateway),
or [ZCode](zcode.md#leave-prompt-time-context-to-the-gateway). The native installer list below does not imply Gateway
compatibility for every host.

The guides for [Dify](dify.md#leave-prompt-time-context-to-the-gateway) and the Python frameworks
[Deep Agents](deepagents.md#leave-prompt-time-context-to-the-gateway), [LangChain](langchain.md#leave-prompt-time-context-to-the-gateway),
[LangGraph](langgraph.md#leave-prompt-time-context-to-the-gateway), and [Pydantic AI](pydantic-ai.md#leave-prompt-time-context-to-the-gateway)
describe their own Gateway settings and limits.

Use a conversation identifier that stays stable within one session and differs between sessions. The Gateway recognizes
`X-PowerContext-Conversation-ID` and specific native session headers; the limited full-history fallback only supplies
process-local context replay. See [conversation identity and injection](../operate/deploy-server.md#gateway-context-injection).
Enable completed-turn capture with `PC_GATEWAY_SEDIMENT=on`; a standalone Gateway also needs `PC_GATEWAY_INJECTION=on`
for recall injection.

When the Gateway owns prompt-time recall and capture, turn off those functions in a coexisting plugin as its host guide
describes. Explicit tools can remain available. The Gateway's [request Scope](../operate/deploy-server.md#gateway-request-scope)
and the plugin's Scope bindings are separate; align them when both should use the same memory.

## Agent Hosts

The native Agent integrations use `official` for PowerContext project maintenance and `community` for community contributions.
`official` does not imply endorsement by a host vendor.

| Agent Host | Stewardship | Integration | Availability |
| --- | --- | --- | --- |
| [Codex](codex.md) | `official` | Prompt Hook + MCP + Skill | `master_only` |
| [Antigravity](antigravity.md) | `community` | Lifecycle Hooks + MCP + Skill | `master_only` |
| [Claude Code](claude-code.md) | `community` | Prompt Hook + MCP + Skill | `master_only` |
| [DeepSeek Harness](dsh.md) | `community` | HTTP plugin + pc_* + /pc | `master_only` |
| [Hermes](hermes.md) | `community` | MemoryProvider + /pc | `master_only` |
| [Kimi Code](kimi-code.md) | `community` | Prompt Hook + MCP + Skill | `experimental` |
| [MiniMax Code](minimax.md) | `community` | Native MCP + Skill; explicit saves | `experimental` |
| [OpenClaw](openclaw.md) | `community` | Memory plugin + lifecycle hooks | `master_only` |
| [OpenCode](opencode.md) | `community` | HTTP plugin + pc_* | `master_only` |
| [Pi Coding Agent](pi.md) | `community` | Extension + pc_* + /pc | `master_only` |
| [WorkBuddy](workbuddy.md) | `community` | Prompt Hook + MCP + Skill | `master_only` |
| [ZCode](zcode.md) | `community` | Prompt Hook + MCP + Skill | `master_only` |

Each integration connects to a separately running Server. Follow its guide in the table for installation, connection settings, authentication, and diagnostics.
Experimental integrations have an implemented installation path with the limits described in their guides; they are not unsupported integrations.
MiniMax Code has a native PowerContext plugin, also available through its plugin marketplace. It does not automatically capture every conversation; follow the MiniMax guide for the tested CLI versions and MCP connection requirements.

For remote endpoints, see [Connect to a remote Server](../operate/connect-remote-server.md): PowerContext clients
allow loopback HTTP by default and require explicit consent for non-loopback HTTP. Host-native MCP policies remain separate.

To select multiple hosts interactively, run:

```bash
powercontext setup
```

Use the same ref as the Server. `powercontext setup codex dsh` installs, configures, and diagnoses both agents. Use `powercontext config agent codex dsh` to update installed connections without reinstalling or enabling them; consult each Agent guide for native requirements.

The table lists native PowerContext installers. Other compatible hosts can use the [portable Agent Plugin](agent-plugin.md), including the documented VS Code loading path, or connect to the Server's `/mcp` endpoint. These paths do not have a `powercontext setup <host>` command and do not imply automatic conversation capture. An absent CLI on this machine does not establish that a host is unsupported.

For an external community integration, see the [Magpie plugin walkthrough](https://powercontext.oceanbase.io/en/blog/magpie-gateway-powercontext-memory/). Its version and verification scope are separate from the native integrations above.

## Experimental MCP connections

[Alma](alma.md) combines the portable Agent Plugin for MCP and Skills with native hooks for automatic recall
and optional user and assistant Source capture in a fixed, thread-bound or project-bound Scope.

[Cindy](cindy.md) offers scoped Ghost recall tools and optional automatic recall and original-prompt capture,
with a separate native MCP connection for the full Server tool catalog. Users do not need DSH. It remains under
evaluation and is not counted in the qualified Agent Host list.

## Automatic prompt privacy

The following prompt adapters enable capture by default. Existing capture preferences remain effective
when updating a plugin; this policy adds credential checks without changing capture defaults.

| Host | Automatic input boundary | Disable capture |
| --- | --- | --- |
| Antigravity | `PreInvocation` `lastUserInput` text (unwrapped when `<USER_REQUEST>` is present; matching `@[Quote]` `[Text Block]` entries from `<ADDITIONAL_METADATA>` resolved in order as bounded Markdown blockquotes, omitting other metadata and falling back unchanged on mismatch or missing/truncated transcript) | `POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS=false` or setup `--no-capture-prompts` |
| Claude Code | `UserPromptSubmit` text | `POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS=false` or setup `--no-capture-prompts` |
| Codex | `UserPromptSubmit` text | `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false` |
| DSH | User text of the messages before each model step | `POWERCONTEXT_DSH_CAPTURE_PROMPTS=false` |
| WorkBuddy | Submitted joined prompt text | `POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS=false` |
| OpenCode | User text parts, excluding synthetic parts | `POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false` |
| Pi | `before_agent_start` prompt | `POWERCONTEXT_PI_CAPTURE_PROMPTS=false` |
| OpenClaw | Latest user text at `agent_end` and `before_compaction` | plugin config `autoCapture=false` |
| ZCode | `UserPromptSubmit` text | `POWERCONTEXT_ZCODE_CAPTURE_PROMPTS=false` |
| Kimi Code (experimental) | Text parts of `UserPromptSubmit` | setup `--no-capture-prompts` |

The in-process Python adapters apply the same recognition and handling to their automatic paths without changing
their capture defaults:

| Adapter | Automatic input boundary | Checked automatic capture | Capture default |
| --- | --- | --- | --- |
| Hermes | `prefetch` query | Completed-turn Source | On; `POWERCONTEXT_HERMES_CAPTURE_TURNS=false` |
| LangChain | Latest human message | Completed-turn Source | Off; `PowerContextMiddleware(auto_capture=True)` |
| Deep Agents | Latest human message of each model call, in the main agent and every subagent | Completed-turn Source of the main agent | Off; `create_powercontext_deep_agent(auto_capture=True)` |
| LangGraph | Latest human message | None; LangGraph captures only through explicit tools | Not applicable |
| Pydantic AI | Latest textual user prompt | `user_prompt` event | Off; `POWERCONTEXT_PYDANTIC_AI_CAPTURE_EVENTS=true` |

A recognized credential in the user text or the assistant reply skips the whole completed turn (Hermes, LangChain, Deep Agents),
because the turn Source stores both; a recognized credential in the user prompt skips the `user_prompt` event
(Pydantic AI). Pydantic AI model-response and tool events keep their key-based and known-credential redaction.
Hermes pre-compression capture replaces recognized credentials in each message and keeps the message, so a credential
does not make a required checkpoint fail. The configured Server credential is the adapter's token, or
Hermes's Authorization value. A skip is logged at debug level with the reason `sensitive_content` and without the
rejected text; a completed-turn skip also names the side, user or assistant, that contained the credential.

Before automatic capture, these adapters recognize conventional credential assignments (API/access keys
and tokens, AWS-style access key IDs, client/private keys, secrets, passwords, passphrases, authorization
and cookies), Bearer values of at least eight token characters, common provider/Stripe/GitHub/Slack token
shapes, private-key blocks including unfinished blocks, and exact occurrences of the configured Server
credential. Recognition is best effort: unknown formats, obfuscation and credentials without recognizable
markers can pass. Conservative matching also skips examples such as `password=example`. Ordinary words
such as “token budgets” are not assignments. The shared synthetic corpus is
`tests/fixtures/automatic_prompt_privacy.json`; it defines tested examples, not proof that arbitrary
credentials are detected.

An assigned key name must end with the credential marker and may carry any prefix, as in environment
variables (`OPENAI_API_KEY=…`, `DATABASE_PASSWORD=…`), header names (`X-Api-Key: …`), command-line
options (`--password=…`) and camel-case fields (`dbPassword: …`). Markdown emphasis or code around the
name is part of it, as in `**Password:** …`, `- **OPENAI_API_KEY**: …` or `` `DB_PASSWORD`: … ``. A name
that continues after the marker, such as `max_tokens`, `num_tokens` or `password_min_length`, is not an
assignment, but a singular `max_token=1024` is skipped conservatively. Tokenizer special tokens
(`bos_token`, `eos_token`, `pad_token`, `unk_token`, `sep_token`, `cls_token` and `mask_token`) are
configuration, not credentials.

The value starts on the separator's line, after any horizontal space including NBSP and the full-width
space, or on the next line when that line is indented, as in YAML. An empty value, as in an `.env` template line
`OPENAI_API_KEY=`, is not an assignment. A value is a setting rather than a credential when it is an
unquoted boolean or null literal (`true`, `false`, `yes`, `no`, `on`, `off`, `null` or `none`), as in
`reset_password=true` or `use_cookie=True`, or an unexpanded placeholder `${NAME}` or `${{ expression }}`,
quoted or not, as in CI and Compose files. A header value is a setting only when its line ends after the literal or
placeholder, optionally after closing punctuation, and the next line is not an indented continuation. So
`Cookie: on; session=…`, `Cookie: ${THEME} session=…`, and a setting followed by an indented line are still
recognized as headers. A placeholder with a literal default, such as `${DB_PASSWORD:-…}`, and a bare `$value`
are still recognized. A `Bearer` or `Basic` scheme word in an assigned value is removed together with the value
that follows it.

Authorization and Cookie headers, including hyphen-prefixed names such as Proxy-Authorization, Set-Cookie
and X-Forwarded-Authorization and the CGI form `HTTP_COOKIE`, consume the complete header value, including
schemes, cookie attributes and folded continuation lines, before ordinary assignments are matched. This
conservatively removes any other prose on the same header line from the automatic query. Other prefixed
names, such as `sessionCookie: …` or `--cookie=…`, are ordinary assignments: only the value up to the
first space, `,` or `;` is replaced, although the input is still skipped for capture.

A recognized input is skipped as a whole for capture. The adapter never redacts a Source body and then
attaches the original event's identity or receipt to it. Accepted events keep their existing host text
normalization and identity semantics; distinct events and retries follow the host's documented contract.
Local diagnostics or configured observations report a bounded skip reason (`sensitive_content`, or
Kimi's `sensitive`) without the rejected text. Pi reports this through its configured diagnostic sink;
`off` disables that output.

Automatic read-only preparation remains independent: recognized fragments are replaced with `[REDACTED]`
before building the bounded query, even when capture is disabled. Preparation may therefore lose some
query specificity; a valid historical response can still be delivered. This changes only the automatic
query, not stored Source evidence or an explicit tool call. Authentication headers still carry the
configured credential to the selected Server as required by that connection.

If prompts must not leave the host, disable automatic capture **and** the host's automatic preparation
hook/extension. Disabling capture alone still allows read-only requests, and detection is not a
confidentiality guarantee. Keep secrets out of prompts, configure trusted endpoints and review operational
access. This policy does not scan stored Sources, rewrite immutable revisions, prevent prompt injection,
or classify all explicit Source writes at the Server.

## Workflow platforms

[Dify](dify.md) provides an experimental HTTP tool plugin. Follow its platform guide rather than `powercontext setup <host>`.

## Python Agent frameworks

These adapters are `community`. Install them in the application environment; do not use
`powercontext setup <host>`:

| Framework | Integration | Current availability |
| --- | --- | --- |
| [Pydantic AI](pydantic-ai.md) | Toolset for Memory read/write and context | `experimental` |
| [LangChain](langchain.md) | Middleware for context and optional Source capture | `master_only` |
| [Deep Agents](deepagents.md) | Thin adapter adding recall to the agent and its subagents | `master_only` |
| [LangGraph](langgraph.md) | Recall hook and Memory tools | `master_only` |

## Evaluation integrations

[Bub is for evaluation only](evaluation.md). It is not part of the Agent Host or Python Agent framework support lists.

## Capabilities and availability

The [capability matrix](capabilities.md) is generated from `integrations/capabilities.toml`.
Consult the matrix and each integration guide for availability and tested versions.
`released` means available from a specified release tag, `master_only` means implemented but unreleased, and
`experimental` carries no stability guarantee. These labels are separate from stewardship and the
Minimal / Recommended / Full capability profiles.

Use the same release tag or commit for the Server and integration. Check [installation requirements](../get-started/install-and-run.md):
Windows support is `experimental`, and does not imply that every host or optional backend supports Windows.
