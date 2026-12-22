# Claude Code integration

`community`

`plugins/powercontext` contains the PowerContext plugin distributed through the
Claude Code marketplace at the repository root.

The plugin is a client of a running PowerContext Server:

- `UserPromptSubmit` recalls one final bounded Prepared Context and injects it
  unchanged;
- the same hook captures the current user prompt as ordinary Content Source
  evidence by default;
- set `POWERCONTEXT_CLAUDE_PROMPT_RECALL=false` (or `prompt_recall: false` in the plugin options) to keep prompt capture and MCP tools without automatic per-turn recall;
- MCP exposes explicit Memory and Handoff operations;
- Server and transport failures never block normal Claude Code work.

The plugin resolves the current Scope through the Server. An explicit Scope has
priority, followed by durable session and workspace bindings, then the Server's
default Scope. It does not use a `Stop` hook and does not capture Claude's final
response in v1.

`powercontext setup claude-code` also configures Claude Code's native status line
to show the current scope's estimated token reduction for today and the last 30
days. An existing non-PowerContext custom status line is preserved.

Validate the marketplace and plugin from a repository checkout:

```bash
claude plugin validate --strict .
claude plugin validate --strict integrations/claude-code/plugins/powercontext
```

Run the integration contract, Hook, CLI, and service-chain tests:

```bash
uv run pytest \
  tests/claude_code_plugin \
  tests/test_system_cli.py \
  tests/e2e/test_claude_code_service_chain.py \
  tests/e2e/test_mcp_transport.py
```

The service-chain tests load the checked-in `.mcp.json`, execute its header
helper, and exercise explicit Memory and Handoff workflows against public and
authenticated Server instances. Contract tests also reject machine-specific
Windows paths in the distributed integration files.

The default Server endpoint is `http://127.0.0.1:8000`. When the Server
requires authentication, set `POWERCONTEXT_CLAUDE_AUTHORIZATION` to a complete
`Bearer <token>` value before running setup. Setup saves it for that Server, and
both the Hook and the MCP `headersHelper` read the saved value. An explicit
environment value overrides it for the Hook only; rerun setup to rotate it.
