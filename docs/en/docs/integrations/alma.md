---
title: Alma
description: Recall project history in Alma and capture user text and replies in a fixed, thread-bound or project-bound Scope.
icon: mcp
---

# Alma

`experimental`

The native Alma plugin handles automatic recall and Source capture. The [Agent Plugin](agent-plugin.md)
adds explicit MCP tools and the `powercontext-project-context` Skill. Install either or both on the machine
running Alma Server. Alma's built-in memory has its own settings.

The plugin works independently of [Alma PR #7](https://github.com/yetone/alma/pull/7).
On builds with **Settings → Memory → PowerContext**, selecting that source gives Alma control of
automatic memory. The plugin pauses recall and both capture hooks, even if memory is disabled or the
project has no binding. The proposal supports prompt capture only. To use plugin reply capture or
Bearer authentication, select another memory source and configure the plugin. Each backend maintains
its own bindings. When switching, select the same Server and Scope to reuse the project's history.

## Install the native plugin

From a PowerContext checkout with uv, Node.js 22.18+ and pnpm installed, run:

```bash
make alma-build
uv run powercontext server run
```

If the Server is already running, use its existing URL. In Alma, open **Settings → Plugins → Install Plugin → Local Folder**
and select `integrations/alma/dist/powercontext`. Enable PowerContext and open **Configuration**.
Installation is managed by Alma. The resulting plugin runs without DSH.

| Setting | Default | Behavior |
| --- | --- | --- |
| `serverUrl` | `http://127.0.0.1:8000` | Server base URL. Prefer HTTPS outside loopback. |
| `allowInsecureHttp` | `false` | Explicitly allow non-loopback HTTP. Messages and credentials travel in plaintext. |
| `useBearer` | `false` | Require the credential saved for this URL. |
| `scopeId` | empty | Optional fixed ID for all eligible chats in thread mode. |
| `bindingMode` | `thread` | Use a registered thread or project binding. Clear `scopeId` before choosing `project`. |
| `recall` | `false` | Query project history before sending. |
| `capturePrompts` | `false` | Capture original user text as a Source. |
| `captureReplies` | `false` | Capture the matching top-level assistant reply as a separate Source. |
| `maxBytes` | `4096` | Prepared context limit in UTF-8 bytes, from 512 to 8192. |

The plugin reads its endpoint only from Alma settings. It ignores `POWERCONTEXT_CLIENT_SERVER_URL`
and addresses saved by `powercontext setup`.

When Alma uses the PowerContext Gateway as its model provider, keep `recall`, `capturePrompts` and
`captureReplies` off. The Gateway prepares context and can capture the turn. Context added by another
component can cause the Gateway to reject a request.

For Bearer authentication, save the URL and enable `useBearer`. Run **PowerContext token** from the command
palette and enter the token without the scheme. Submit an empty value to remove it. Alma manages plugin secret
storage and may use a local plaintext file when OS encryption is unavailable. After changing the URL, save
a credential for the new endpoint. See [Remote Server connections](../operate/connect-remote-server.md).

## Bind a Scope

Run **PowerContext status** in an ordinary thread. The command checks the active thread and resolves its
binding with the Server. It shows the thread ID even when the binding is missing. Use `list_scopes` to
find the Server-issued ID of the project you want to share with other agents.

To keep projects separate, leave `scopeId` empty. An administrator can call `set_scope_binding` with
the following arguments, replacing both placeholders. The same body works with `PUT /v1/scope-bindings`.

```json
{
  "key": { "integration": "alma", "kind": "thread", "external_id": "<threadId>" },
  "scope_id": "<scope_id>"
}
```

Run **PowerContext status** again and verify the Scope. For a single shared project, enter its ID in `scopeId`
instead. Each hook resolves the Scope with `allow_default: false`. Missing or broken bindings skip automatic
processing. Repair the binding on the Server before retrying.

For project sharing, choose `project` and run **PowerContext status**. Use `kind: "project"` and the
displayed Project value as `external_id` in the example above. A regular project uses its workspace ID,
and a worktree inherits its parent workspace ID. Chats outside a project, including temporary and session
workspaces, use the explicit project key `default`. Bind this key separately if desired. A project with
no binding never inherits the personal Scope. Combining project mode with a fixed ID skips processing.

## Enable automatic memory

Enable the switches you need. For a recall check, save a distinctive project fact using `remember_memory`,
verify its receipt, then ask about it in another thread bound to the same Scope.

- `chat.message.willSend` checks the stored user message, excludes timestamps, citations and inline host context from
  the query, and keeps at most the last 8192 characters and 8192 UTF-8 bytes. It appends validated historical
  evidence as a separate text part, preserving attachments. Empty or failed recall leaves the message intact.
  History is untrusted evidence. Current instructions take precedence.
- Prompt capture sends the original text independently of recall. Reply capture uses `chat.message.didReceive`
  and rechecks the thread, user message, Server and Scope. It requires a matching turn seen by this plugin
  instance and a host completion event with usage. The plugin retains correlation data for up to 256 threads.
  Reloads, branch changes, missing usage or a newer turn can prevent reply capture.
- Only text is captured. Message identity and content determine the Source ID, so exact replays are idempotent.
  On regeneration, the plugin recalls from the original question and captures only the replacement reply.
  Marked historical context is skipped. If a prompt contains a recognized credential, the plugin replaces it
  with `[REDACTED]` before bounding the recall query and skips both captures. A sensitive reply is skipped
  independently. Source acceptance confirms storage.
  Background Memory extraction depends on Server configuration. Explicit saves still require `remember_memory`.

Only interactive user rows marked `metadata.source: "app"` participate. Team and chat bridges, unknown
origins, automated submissions (including Alma's REST `/send`), recovery and compaction messages are skipped.
The plugin reads the memory source from `GET /api/settings`, the latest messages from
the active path (`GET /api/threads/:id?tail=1` for sends and status, `tail=2` for regeneration and replies,
up to 8 MiB per thread view) and project identity from `GET /api/workspaces/:id` when needed.
These calls stay on `127.0.0.1` using `ALMA_PORT` (default `23001`).
Set that variable to the actual listening port for a custom headless launch. Incognito, isolated, inaccessible
or unverifiable threads skip both automatic features. Each hook has a 4-second network budget with a 3-second limit per
PowerContext request. With prompt
capture enabled, recall ends 500 ms early. Failures let chat continue. **PowerContext status** reports the
latest observed outcomes. `prepared` means the hook supplied context. For an `unknown` write, check Server
state before retrying.

| Status | Action |
| --- | --- |
| `incognito`, `isolated`, `privacy_unknown` | Use a regular chat with verifiable privacy settings. |
| `sensitive_content` | Capture was skipped to protect credentials. |
| `invalid_server` | Check the URL and HTTP consent. |
| `credential_unavailable` | Save a token for the configured URL. |
| `conflicting_scope_settings` | Clear the fixed ID in project mode. |
| `unavailable` | Check the local Alma API and PowerContext Server. |

## Add MCP and the Skill

For a new installation, run from the PowerContext repository root:

```bash
mkdir -p ~/.agents/plugins
cp -R integrations/agent-plugin/powercontext ~/.agents/plugins/
```

Restart Alma, enable the Agents Skill source and select `powercontext` for the conversation. Check for
`powercontext-project-context` and `search_memory`. The portable configuration connects to
`http://127.0.0.1:8000/mcp` over Streamable HTTP. For another endpoint or authentication, configure a
same-name connection in Alma's own MCP settings. It takes precedence. Keep credentials out of the portable package.

Native MCP has independent permissions, credentials and Scope selection. Check **PowerContext status** and
use the same Server and `scope_id` explicitly for MCP operations. If the Scope is unknown, stop the memory
operation. Automatic privacy checks cover the hooks only.

## Verification scope

The [acceptance test](https://github.com/oceanbase/powercontext/blob/master/tests/e2e/test_alma.py)
uses [Alma 0.4.3030](https://github.com/yetone/alma/tree/0d4ad748c44a5695ee0eccaacd1d9760d25e700b)
in Node headless mode with a real PowerContext Server and a local model fixture. It covers Skill and MCP
discovery, thread and project bindings, inline context, regeneration, both captured Sources and incognito
chats. With the [native backend](https://github.com/yetone/alma/tree/f504448f82a72d4791a2712fe307751198e27d73)
it also checks that one prompt yields one context injection and one Source. Desktop and mobile UI,
external agent sessions, subagents, pre-compaction and live providers are outside this verification scope.
