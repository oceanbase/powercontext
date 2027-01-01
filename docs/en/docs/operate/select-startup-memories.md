---
title: Select project memories for session startup
description: Add or remove the bootstrap-context tag on active Atomic Memories in the Dashboard with confirmation, ETag checks, and preserved ordinary tags.
---

# Select project memories for session startup

From **Atomic Memory** (`/dashboard/notes`), open any current active memory and review the **Session startup context** section to add or remove its `bootstrap-context` tag for the current Scope.

## How it works

1. Sign in to the Dashboard with a session that can write the target memory (`artifact.write`). Read-only users can view selection status but cannot edit tags.
2. Open an active current memory (historical revisions and inactive memories cannot be edited as the current active revision).
3. Click **Add to session startup** or **Remove from session startup** to expand the confirmation dialog:
   - Selection makes the memory a **candidate** for this Scope's opt-in session startup context (`POST /v1/context/bootstrap` with `enabled=true`). Host opt-in, item limits, and byte budgets still apply; selection never guarantees injection and never enables the host automatically.
   - The `bootstrap-context` tag follows later revisions of the same memory.
   - Clicking **Cancel** sends no write request.
4. Click **Confirm** to submit a conditional `PUT` using the `ETag` returned when the tags were read (`If-Match`):
   - All ordinary tags are preserved verbatim, and no new content revision is created.
   - After updating, the Dashboard re-reads the tags to verify the final state.
   - If another window updated the tags first, the server returns `412`, the Dashboard prompts you to reload, and the other window's changes are preserved.

## Read errors and safety

- Failed tag reads are reported separately from unselected memories.
- All requests use the signed-in Dashboard session (no credentials are embedded in page scripts) and enforce same-origin checks and existing authorization policies.
