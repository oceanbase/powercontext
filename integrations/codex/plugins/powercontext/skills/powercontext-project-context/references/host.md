<!-- POWERCONTEXT-GUIDANCE:START -->
# Host binding

Use current-request PowerContext routing metadata and its Session binding for data operations.

When the user explicitly asks to bind the current checkout, use the existing server-assigned Scope ID in this command (this writes the cross-host `shared` workspace binding for every PowerContext host on the machine):

```sh
uv run --frozen --quiet --project "${PLUGIN_ROOT}" python "${PLUGIN_ROOT}/scripts/scope_binding.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

Run the same command without `--bind-scope "SCOPE_ID"` to inspect the effective workspace Scope (add `--diagnose` to inspect `matched_key`). An explicit `POWERCONTEXT_CODEX_SCOPE_ID` overrides the stored workspace binding; do not rebind merely because the results differ. For an explicitly requested removal, use `--clear-scope` instead of `--bind-scope "SCOPE_ID"`: `--clear-scope` removes both the `shared` workspace binding (unbinding the checkout for every other PowerContext host too, so any host that still has an older per-host binding returns to it) and Codex's legacy workspace binding. To restore a shared binding across hosts afterwards, run `powercontext scope binding set "SCOPE_ID" --cwd "$PWD"` and check each host's diagnostic.

This script changes the workspace binding, while the native `set_scope_binding` tool changes the current Session binding. Existing Session bindings and Scope contents remain intact. A new Codex session is required to adopt the workspace binding; the script's result does not replace a current Session override.

Set PLUGIN_ROOT to the absolute plugin root, two directories above this installed Skill's directory, when a command needs it. Follow actual native tool schemas and host approval.
<!-- POWERCONTEXT-GUIDANCE:END -->
