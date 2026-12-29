<!-- POWERCONTEXT-GUIDANCE:START -->
# Host binding

Reuse the Scope in this request's Hook binding metadata. If unavailable, run `node "${PLUGIN_ROOT}/scripts/scope.mjs" resolve --cwd "$PWD"` with `--session-id` and the exact current Kimi session ID when known. Without the ID this checks only workspace routing. Never infer a session or Scope from prior messages. If session routing is required and cannot be verified, stop before accessing data. Resolve the plugin root from this installed Skill; preserve any explicit or current Session binding. Bind or unbind only on user request; with `--session-id` only the named Kimi session changes. Without this option, binding writes a shared workspace binding used by every PowerContext host on this checkout, and unbinding removes it for every host too (hosts with older per-host bindings fall back to them).

The configured explicit Scope is __POWERCONTEXT_SCOPE_JSON__. A string overrides all bindings. With null, resolve the Kimi session first, then the workspace and Server default. The enabled MCP profile is __POWERCONTEXT_PROFILE_JSON__. Only tools actually enabled in the current catalog are available. The installed resolver is __POWERCONTEXT_SCOPE_SCRIPT_JSON__.

Set PLUGIN_ROOT to the absolute plugin root, two directories above this installed Skill's directory, when a command needs it. Follow actual native tool schemas and host approval.
<!-- POWERCONTEXT-GUIDANCE:END -->
