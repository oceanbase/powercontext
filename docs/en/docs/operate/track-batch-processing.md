---
title: Track batch memory processing
description: Track Atomic Memory processing progress against a fixed source_head snapshot without changing polling or storage.
---

# Track batch memory processing

On the Dashboard **Atomic Memory** page (`/dashboard/notes`), the **Artifact processing overview** panel lets you track a fixed batch of already-arrived conversations even as new inputs continue moving `source_head`.

## How to use

1. Open the Atomic Memory page for the target Scope and wait for the processing overview to load a valid `source_cursor` and `source_head`.
2. Click **Track up to here** to freeze the current `source_head` as your **Fixed target** in this browser tab's memory.
3. Click **Refresh status** manually whenever you want to re-check progress:
   - **Current cursor** (`source_cursor`), **Fixed target**, and **Latest input position** (`source_head`) are displayed separately.
   - New incoming inputs advance `source_head` without moving the fixed target.
   - When `source_cursor >= fixed target`, the panel marks the original batch complete (and explicitly notes when newer inputs have arrived beyond the target).
   - If you click **Track up to here** when the cursor has already caught up, completion appears immediately.
4. Click **Reset** to move the fixed target to the most recent valid `source_head`.
5. Click **Cancel** to hide batch tracking and restore the ordinary panel.

## Guarantees and limitations

- Targets live only in page memory for the current browser tab, Scope, and family (`atomic-memory`). Switching Scopes, leaving the page, or losing access (`401`/`403`/`404`) clears the target.
- No background polling, persistent storage, jobs, or global dashboard changes are added.
- Retry wait, block, and failure messages remain visible inside the panel.
- Failed refreshes, missing progress, or inconsistent positions (`source_cursor > source_head`) never emit a new completion notice; retained values are labeled as the last known result.
- Changes in `source_cursor` are **not** a count of memories created.
