---
title: Import Existing Codex Memory
description: Preview and collect selected derived files under the Codex memories directory as Source snapshots.
---

# Import Existing Codex Memory

The Codex Memory Source plugin reads already-derived text under `CODEX_HOME/memories` and stores each file version as an
immutable `codex-memory-snapshot` Source. It does not create reviewed Memory or execute file contents. Sources remain
untrusted evidence until an Agent explicitly uses them.

## Preview the selected files

Use the Python environment where PowerContext is installed:

```sh
python -m powercontext_codex_memory preview \
  --codex-home "$HOME/.codex" --path .
```

For a `uv tool` installation, use `uv tool run --from "powercontext[cli]" python` in place of `python`.
From a checkout, the equivalent command is `uv run python -m integrations.codex.memory_source_plugin preview`.

`--path` is relative to `memories/`; use `MEMORY.md` for one file or a subdirectory for a subset. The preview reports relative
paths, prospective Source IDs, skipped empty files, and bounded failure reasons. It does not contact the Server.

## Add the plugin and collect

The wheel and source distribution include the plugin as `powercontext_codex_memory`. Install it in the Server plugin
directory as `codex-memory-history/` using the [installed-plugin copy command](source-plugins.md#codex-session-history).
A checkout can also supply `integrations/codex/memory_source_plugin/`. The Server process or device runner that will read
the files must have `CODEX_HOME` set to the Codex home on that machine. The plugin is loaded and targets are managed
through the current [Source plugin workflow](source-plugins.md).

Register a target in the destination Scope with `pc_source_add`:

```javascript
pc_source_add({
  "scope_id": "SCOPE_ID",
  "runner": "server",
  "capability": "codex-memory-history",
  "parameters": {"path": "."}
})
```

Use a device runner instead of `server` when the files are on another machine. The runner must have the same plugin installed.
Adding the target starts collection; the plugin snapshots changed files and records progress in the target checkpoint. To do a
one-time import, call `pc_source_status({"scope_id":"SCOPE_ID"})` and find the returned target ID.
Disable it after `status.last_success_at` is at or after `updated_at`, `status.last_error_code` is null, and
`status.has_more` is false. A successful batch can still leave files pending. Keep the target enabled while
`has_more` is true. Upgrade the Server and device runner to the current version before relying on this status:

```javascript
pc_source_target_set_enabled({"scope_id":"SCOPE_ID", "target_id":"TARGET_ID", "enabled":false})
```

Inspect imported Sources through the Scope's Source APIs. Re-enabling the target resumes tracking; deleting it removes its
checkpoint but keeps already collected Sources.
