---
title: Connect to a remote Server
description: Configure client endpoints and explicitly opt in to unencrypted HTTP when needed.
---

# Connect to a remote Server

Remote deployments should use HTTPS. IPv4/IPv6 loopback HTTP (including `localhost`) remains allowed by default.
PowerContext-owned clients reject other HTTP URLs unless you explicitly opt in. Private IP addresses and VPN
addresses are still non-loopback: a private network does not itself encrypt HTTP.

## Guided setup

Use the same source/ref for the installed PowerContext tool and the integration. On the machine that runs your agent:

```bash
powercontext setup claude-code --source oceanbase/powercontext --ref master \
  --server-url http://192.0.2.10:8000
```

In an interactive terminal, setup explains the plaintext risk and asks for confirmation; pressing Enter declines.
Setup resolves the host URL environment variable and `POWERCONTEXT_CLIENT_SERVER_URL` before asking, so the same
confirmation appears when the address came from the environment rather than `--server-url`.

For automation, `--json` and non-TTY input never prompt. Supply an explicit decision:

```bash
powercontext setup claude-code --server-url http://192.0.2.10:8000 --allow-insecure-http --json
```

Replace `claude-code` with `codex`, `dsh`, `kimi-code`, `openclaw`, `opencode`, `pi`, `hermes`, or `workbuddy`.
The same options work with `setup codex dsh` for multiple agents and `config agent codex dsh` for installed connections.
A declined or missing consent fails before installation starts. A warning is written to stderr, leaving JSON stdout
parseable. Successful installation saves the endpoint and consent for new sessions; it does not save credentials.

## Settings and precedence

Setup writes `~/.config/powercontext/clients.json`; override this path with `POWERCONTEXT_CLIENT_CONFIG_FILE`.
The file has a `version: 1` and a `hosts` map. Each host stores only `server_url` and `allow_insecure_http`.
Saved consent is tied to that endpoint: changing the effective URL does not inherit permission from a different URL.

For setup, an explicit CLI value takes precedence over the host environment, then the common environment, then
saved settings. Runtime host-native settings are also supported where available; consult the integration guide
for its URL source. An explicit false overrides inherited true. Environment boolean values accept
`true/false`, `1/0`, `yes/no`, and `on/off`; invalid values fail closed.

| Host | Opt-in environment variable |
| --- | --- |
| All PowerContext clients | `POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP` |
| Codex | `POWERCONTEXT_CODEX_ALLOW_INSECURE_HTTP` |
| Claude Code | `POWERCONTEXT_CLAUDE_ALLOW_INSECURE_HTTP` |
| DSH, Pi, OpenCode | `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP`, `POWERCONTEXT_PI_ALLOW_INSECURE_HTTP`, `POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP` |
| OpenClaw, Hermes, WorkBuddy | `POWERCONTEXT_OPENCLAW_ALLOW_INSECURE_HTTP`, `POWERCONTEXT_HERMES_ALLOW_INSECURE_HTTP`, `POWERCONTEXT_WORKBUDDY_ALLOW_INSECURE_HTTP` |

For the generic content CLI, the flag is a top-level option:

```bash
powercontext --server-url http://192.0.2.10:8000 --allow-insecure-http ready
powercontext doctor --server-url http://192.0.2.10:8000 --allow-insecure-http
powercontext doctor claude-code --json
```

Doctor reports explicitly insecure transport as `degraded` (nonzero exit status), not as encrypted or silently
healthy. This warning alone does not mean installation or connectivity failed.

## MCP, hooks, and upgrade boundaries

Setup configures both the native MCP URL and hook endpoint for Codex, Claude Code, and WorkBuddy.
Codex hooks intentionally use the installed plugin's `.mcp.json`; rerun setup after a plugin update that replaces
that file. Do not change only a hook URL environment variable and assume the native MCP URL changed too.

Setup also configures both URLs for Kimi Code. Its Hook reads the consent only from the installed plugin, where setup
saves it, so `POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP` takes effect when setup runs, not when Kimi runs. See
[Kimi Code](../integrations/kimi-code.md#connect-to-a-remote-server-over-plaintext-http).

DSH setup preserves existing UI, model, and other unrelated `cordis.patch.yml` customizations. It uses the
installed DSH's native parser and patch composition to check PowerContext's `baseUrl` and `allowInsecureHttp`,
then checks the actual candidate against the complete bundle stack the native installer will enable, including
installed but inactive dependencies on DSH versions that reactivate them. Existing bundle order and the selected
CLI's activation rules are preserved. Matching settings pass; an override that would
undo the selected endpoint or HTTP consent must be aligned or removed. Preflight preserves the profile manifest
and user patches without starting plugins or evaluating `!!js`. Dynamic PowerContext transport fields and
disabled or ambiguous PowerContext entries block setup. Unrelated dynamic plugin configuration can remain in place.

Setup and doctor follow the installed DSH's bundle selection. DSH started skipping missing or unreadable bundles in
`0.1.7-alpha.1`, retiring bundles in `0.2.1-alpha.1`, and filtering bundles by platform in `0.2.2-alpha.2`.
Hosts before `0.1.7-alpha.1`, including `0.1.2-rc.1`, fail inspection when a listed bundle is missing or unreadable.
Setup and doctor report skipped profile bundle names on stderr and keep `--json` output on stdout. An unavailable
PowerContext bundle still fails inspection. On hosts that check bundle version compatibility, an explicit version
exemption retains the exempted layer and its transport overrides.

After installation, setup reads the actual enabled configuration again before saving connection settings or
credentials. If the result cannot be verified or disagrees with the selected transport, setup fails and leaves
those settings unsaved; inspect the modified DSH profile before restarting. This readback does not roll back
native package installation. Standalone doctor checks only currently enabled bundles.

Configuration inspection requires Node.js and an npm/pnpm DSH installation exposing the native composition APIs.
The APIs are loaded from that DSH installation's `@deepseek-ai/dsh-app-boot`, which DSH declares as its own
dependency. PowerContext does not install a replacement parser into the plugin. Missing packages or required
APIs produce upgrade/reinstallation guidance before installation effects. Profiles and credentials use the same
`DSH_HOME`; an unset, empty, or whitespace-only value uses `~/.dsh`.
The CLI observes the selected configuration files and its own environment, not a running DSH session's extra
`--patch` arguments or environment; use `/pc doctor` inside that session. Doctor reports unsupported native
composition (including unsupported JSON5/includes in other hosts) as unknown/failed rather than claiming safety.

MiniMax and the generic Agent Plugin delegate MCP transport to the host. MiniMax supports `powercontext setup minimax` and `doctor minimax`; setup merges its private MCP configuration. The generic Agent Plugin has no PowerContext setup subcommand
or independent HTTP client. Their host may have its own restrictions; this flag cannot override host policy.
LangChain, LangGraph, Pydantic AI, and the Bub evaluation adapter expose client consent without adding a host installer.

## Security boundary

The opt-in allows plaintext HTTP only. It does not disable HTTPS certificate verification, add authentication,
change the Server bind address, enable the Dashboard, or bypass a host's own MCP policy. Tokens and conversation
content can be read or modified in transit. IP allowlists limit access but do not encrypt traffic.

Keep Server authentication enabled for remote access. The Server's own binding and Receiver enrollment safety
checks remain separate; the client opt-in is not a replacement for those settings.

An SSH tunnel is an alternative: run `ssh -N -L 18000:127.0.0.1:8000 your-server` on the agent machine, then configure
`http://127.0.0.1:18000` without the insecure opt-in. See [Deploy the Server](deploy-server.md).
