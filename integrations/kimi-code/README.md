# PowerContext for Kimi Code

The Kimi plugin provides Memory search and save, exact Artifact readback over HTTP MCP, and bounded prompt recall and Source capture through `UserPromptSubmit`. Each operation uses the Scope resolved by the Server. The Server also handles Memory generation.

Install from a local checkout with powercontext setup kimi-code --source /path/to/powercontext --scope-id <existing-id>. Alternatively use `--workspace-scope` and the installed `scripts/scope.mjs bind --cwd <absolute-workspace> --scope-id <existing-id>` to select per-workspace Scopes. Keep Node on PATH, start Server, and open a fresh Kimi session afterwards.

In workspace mode, add `--session-id <id>` to `scope.mjs bind`, `resolve` or `unbind` to target one Kimi session. An explicit Scope takes priority, followed by the session binding, the workspace binding and the Server default. In workspace mode the session-start Skill exposes the current Kimi session ID to the model. Without Hook binding metadata, the model needs both `--session-id` and `--cwd` to verify the Scope before MCP access.

See the [English guide](../../docs/en/docs/integrations/kimi-code.md) or [中文指南](../../docs/zh/docs/integrations/kimi-code.md).

The default `minimal` profile keeps three tools. Update with `--profile recommended` for Work Contract/Handoff/continuation/acknowledgment/outcome, or `--profile full` for Experience, managed/external Skill and candidate workflows as well. Omitted options preserve the installed profile. Open a new session after updates. Larger toolsets increase model schema overhead and do not grant authorization. `powercontext doctor kimi-code --mcp --json` checks current Server tool discovery without executing domain tools; host loading and operation success require separate evidence.

When Kimi's model traffic goes through the PowerContext gateway, set `POWERCONTEXT_KIMI_PROMPT_RECALL=false` so that only the gateway injects context; see the guide's gateway section.

Run `powercontext doctor kimi-code --runtime --json` in the affected workspace to inspect local Hook history. Add `--session-id <id>` for an exact session. The report keeps Scope, prepare, capture and injection outcomes separate; accepted Source capture does not prove Memory generation, and emitted context does not prove model receipt. Observation storage contains no prompt/context bodies or credentials and survives plugin updates.

Real Kimi 2.1.1 on Windows with Node 24.15.0 passed native MCP save, exact-revision readback, fresh-session search, Source capture, scheduled Memory generation with Source evidence, actual model-request context injection, disabled capture, incorrect credentials and Server outage. Inference for both Kimi and the real background worker was controlled through a local OpenAI-compatible service. This establishes real host/Server interoperability, not live-model routing, other versions/platforms, HTTPS ingress, or TUI reload behavior.
