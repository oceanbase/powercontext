<!-- POWERCONTEXT-GUIDANCE:START -->
# Host binding

Before a scoped PowerContext read or write, call the bundled MCP Server's `resolve_scope_binding` with `{"allow_default":false}` and use its exact returned Scope. The installed Antigravity hook supplies the current conversation and workspace binding keys in the same order as automatic recall; no startup or recall content is required. Do not pass an explicit Scope or construct binding keys.

If no binding resolves, the hook or resolver is unavailable, or the request is denied, stop the scoped operation and report why. Do not retry with a Server default, guess a Scope, or change a binding to make the operation succeed. Host permissions and user approval still apply; this Skill grants neither.
<!-- POWERCONTEXT-GUIDANCE:END -->
