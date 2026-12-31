<!-- POWERCONTEXT-GUIDANCE:START -->
# Host binding

Use this request's Hook binding metadata for MCP reads and writes. When it is absent, including when prompt recall is off, resolve the Scope again for this request. Never infer a Scope or session ID from prior messages.

- With an explicit Scope, run `node "${PLUGIN_ROOT}/scripts/scope.mjs" resolve` and require `selection: explicit`.
- In workspace mode, use the current Kimi session ID supplied by the loaded Skill. Run `node "${PLUGIN_ROOT}/scripts/scope.mjs" resolve --cwd "$PWD" --session-id "<current Kimi session ID>"` with that exact ID as one argument. Require `selection: session_workspace_or_default`. A workspace-only result cannot verify the session binding.

Use only a successful `status: resolved` result with the expected selection. If the ID is missing, unexpanded or ambiguous in workspace mode, or resolution fails, stop before accessing data.

Bind or unbind only on user request. With `--session-id` only the named Kimi session changes. Without this option, binding writes a shared workspace binding used by every PowerContext host on this checkout, and unbinding removes it for every host too (hosts with older per-host bindings fall back to them).

The configured explicit Scope is __POWERCONTEXT_SCOPE_JSON__. A string overrides all bindings. With null, resolve the Kimi session first, then the workspace and Server default. The enabled MCP profile is __POWERCONTEXT_PROFILE_JSON__. Only tools actually enabled in the current catalog are available. The installed resolver is __POWERCONTEXT_SCOPE_SCRIPT_JSON__.

Set PLUGIN_ROOT to the absolute plugin root, two directories above this installed Skill's directory, when a command needs it. Follow actual native tool schemas and host approval.
<!-- POWERCONTEXT-GUIDANCE:END -->
