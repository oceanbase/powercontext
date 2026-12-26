# Connect this agent to PowerContext

PowerContext runs on this machine. Connect to it with standard settings only.

## Addresses

- Model API (OpenAI-compatible, through the PowerContext Gateway; Chat Completions and Responses): $model_url
- API key for the model API: `$api_key` ($api_key_hint)
- Memory tools (MCP, streamable HTTP, server name `powercontext`): $mcp_url
$agent_note

## Rules

1. Do not read, print, or copy any key or credential file, such as `~/.codex/auth.json` or `.env` files. When a key is needed, tell the user which setting to fill in and let them do it. When the Gateway checks its access key, pass it as `"$$(pc link --print-key)"` in the command that starts the agent, so the key is fetched when the agent starts and never appears in your output or in a file.
2. Change only this agent's standard model provider and MCP server settings. Do not install hooks, plugins, or extensions, and do not change unrelated settings.
3. Before you change a configuration file, back it up and tell the user what you will change.
4. Set `OPENAI_BASE_URL` only for the process that starts this agent. Never write it into a global shell profile: every program started from a shell would pick it up, including PowerContext Core on this machine.
5. If this agent already has an MCP server named `powercontext`, for example from a PowerContext plugin, do not add a second one; ask the user which to keep.

## Check

1. Call the MCP tool `search_memory` with a short query; it must answer without an error.
2. With the user's agreement, call `remember_memory` with a short test note and find it again with `search_memory`.
3. Or send one model request through the model API, then run `pc status` and confirm the Gateway and Core are running.

Report what you changed and the result of each check.
