---
name: powercontext-connect
description: Connect this coding agent to PowerContext on this machine using standard settings only, with model traffic through the PowerContext Gateway and memory tools through MCP. Use when the user asks to connect, link, or set up PowerContext for an agent.
---

# Connect to PowerContext

## Find the addresses

Run `pc link --json`. Read `gateway.base_url` (OpenAI-compatible model API), `gateway.api_key` (`null` when `gateway.api_key_required` is true; then use `"$$(pc link --print-key)"` as the key), `mcp.url` (memory tools, streamable HTTP), and the entry for this agent under `agents`. For a known agent, `pc link <agent>` prints its exact settings.

If `pc` is not available, use the addresses from when this skill was generated: model API $model_url, MCP $mcp_url.

## Rules

1. Do not read, print, or copy any key or credential file, such as `~/.codex/auth.json` or `.env` files. When a key is needed, tell the user which setting to fill in and let them do it. When the Gateway checks its access key, pass it as `"$$(pc link --print-key)"` in the command that starts the agent, so the key is fetched when the agent starts and never appears in your output or in a file.
2. Change only this agent's standard model provider and MCP server settings. Do not install hooks, plugins, or extensions, and do not change unrelated settings.
3. Before you change a configuration file, back it up and tell the user what you will change.
4. Set `OPENAI_BASE_URL` only for the process that starts the agent. Never write it into a global shell profile: every program started from a shell would pick it up, including PowerContext Core on this machine.
5. If the agent already has an MCP server named `powercontext`, for example from a PowerContext plugin, do not add a second one; ask the user which to keep.
6. Agents that only speak the Anthropic Messages API, such as Claude Code, and agents without a custom model address, such as Antigravity, connect through MCP only.

## Check

1. Call the MCP tool `search_memory` with a short query; it must answer without an error.
2. With the user's agreement, call `remember_memory` with a short test note and find it again with `search_memory`.
3. Or send one model request through the model API, then run `pc status` and confirm the Gateway and Core are running.

Report what you changed and the result of each check.
