---
title: "RFC 2988: Shared workspace Scope bindings"
description: "One canonical checkout identity and a shared binding namespace so binding a local workspace once applies across every PowerContext host integration while keeping existing per-host bindings compatible."
---

- Proposal Name: `shared_workspace_scope_bindings`
- Start Date: 2026-12-02
- RFC PR: [oceanbase/powercontext#2988](https://github.com/oceanbase/powercontext/pull/2988)
- Tracking Issue: [oceanbase/powercontext#2879](https://github.com/oceanbase/powercontext/issues/2879)

# Summary

Host plugins and CLI tools share durable workspace Scope bindings across integrations on the same local checkout without changing the Server, HTTP API, or database schema. Every directory-aware host computes one canonical checkout identity (the real path of the Git top level, or of the working directory outside Git, normalized across platforms and hashed with SHA-256) and stores workspace bindings under the reserved integration name `shared`. Resolution tries the shared workspace key ahead of each host's existing per-integration workspace key at both the current checkout and, in a linked Git worktree, its main checkout.

# Motivation

Today, every host integration puts its own `integration` identifier inside `ScopeBindingKey` when reading or writing workspace bindings, and hosts derive the hashed path in three incompatible ways:

| Host group | Hashed directory | Symbolic links |
| --- | --- | --- |
| Claude Code, Codex, WorkBuddy, ZCode | Git top level, or working directory outside Git | Resolved |
| Kimi Code, Hermes, Bub | Working directory | Resolved |
| DSH, OpenCode, Pi | Working directory | Preserved (`path.resolve`) |

When a user creates an isolated Scope for a repository and binds it in one host, opening the same checkout in another host misses that binding and silently falls back to the Server's default Scope. Recalled context is lost across hosts, captured prompts land in the default Scope instead of the repository Scope, and keeping `M` repositories isolated across `N` installed hosts requires `M * N` manual bindings.

# Guide-level explanation

Binding a local repository checkout to a Scope applies to every PowerContext host on that machine:

```bash
powercontext scope binding set scp_repo --cwd /path/to/repo
```

Binding from any host's workspace helper writes the same shared binding. Opening `/path/to/repo`, a subdirectory `/path/to/repo/packages/api`, a symbolic link to that checkout, or a linked Git worktree of that checkout in Claude Code, Codex, OpenCode, Pi, DSH, Kimi Code, ZCode, WorkBuddy, Hermes, or Bub resolves `scp_repo`.

Existing deployments need no migration:

- Before a checkout receives a shared binding, each host continues resolving its existing per-host binding.
- Binding the checkout once writes `("shared", "workspace", <id>)`, which takes precedence over older per-host workspace bindings in every updated host.
- Clearing a workspace binding from a host removes both the shared binding and that host's legacy workspace binding for the checkout so the old per-host binding does not reappear.
- A host that intentionally needs a separate Scope overrides resolution with its explicit Scope setting (for example `POWERCONTEXT_CODEX_SCOPE_ID`) or a session binding.
- Scope diagnostics probe candidate keys with `allow_default=false` and report which key matched (`shared`, the host's own workspace key, or `session`) so operators can tell when another host's legacy binding is still active.

As required by [RFC 1345](1345_scope_organization_and_agent_integration.md), a workspace key only looks up an existing binding and never derives or creates a `scope_id`.

# Reference-level explanation

## 1. Canonical workspace identity

Given the session directory `dir` reported by the host:

```text
root = `git rev-parse --show-toplevel` in dir, or dir itself when not in a Git work tree
path = real path of root (absolute, symbolic links resolved; on Windows, strip non-UNC `\\?\` and uppercase `[A-Za-z]:`)
id   = lowercase hex SHA-256 of UTF-8(path)
```

- Subdirectories of a checkout share the checkout's `root`. Outside Git, each directory is its own workspace.
- On Windows, resolving symbolic links and normalizing extended-length `\\?\C:\...` prefixes and drive-letter casing to uppercase `C:\...` ensures Python and Node.js hash identical bytes for the same directory.
- When `root` contains a trailing segment that does not exist yet, both runtimes resolve symbolic links on the deepest existing ancestor and join the remaining relative segments before hashing.
- The shared lifecycle helpers (`src/powercontext_integration_lifecycle/git_worktree.py` and `integrations/lifecycle/git-worktree.ts`) compute both the shared checkout roots and the host's legacy paths from the single Git invocation introduced in [PR #2875](https://github.com/oceanbase/powercontext/pull/2875), starting no extra Git subprocesses.

## 2. Reserved `shared` namespace

Shared workspace bindings use:

```json
{"integration": "shared", "kind": "workspace", "external_id": "<id>"}
```

`ScopeBindingKey.integration` is already an unconstrained non-empty string (`1..128` characters) on the Server. `shared` is reserved and rejected as a host integration identifier in the host registry and capability manifest checks.

## 3. Resolution order

`POST /v1/scope-bindings/resolve` evaluates `explicit_scope_id`, then `binding_keys` in order, then the Server default Scope:

1. Explicit Scope configuration (`explicit_scope_id`).
2. Session binding: `(host, "session", session_id)` when the host supplies a session ID.
3. Current checkout shared binding: `("shared", "workspace", shared_id_own)`.
4. Current checkout host binding: `(host, "workspace", legacy_id_own)` (omitted by newly introduced hosts that have no legacy bindings).
5. Linked worktree main checkout shared binding: `("shared", "workspace", shared_id_main)`.
6. Linked worktree main checkout host binding: `(host, "workspace", legacy_id_main)`.
7. Server default Scope (`allow_default=true`).

Nearer locations win over main-checkout fallbacks (preserving #2875), and `shared` wins over legacy per-host keys at the same location so one new bind unifies every host immediately. Because Server resolution is unchanged, a matched binding whose target Scope was deleted still stops resolution with `409 scope_binding_target_missing`.

## 4. Bind, clear, CLI, and diagnostics

- **Bind**: Host workspace helpers and `powercontext scope binding set <scope_id> --cwd <dir>` write `("shared", "workspace", shared_id_own)`. In a linked worktree, this binds the worktree itself.
- **Clear**: Host workspace helpers remove `("shared", "workspace", shared_id_own)` and `(host, "workspace", legacy_id_own)`, reporting `cleared=true` when either existed. `powercontext scope binding clear --cwd <dir>` clears the shared key by default, or both the shared key and `<host>`'s legacy key when `--integration <host>` is supplied.
- **CLI resolution**: `powercontext scope resolve` supports `--integration shared` as well as all workspace-capable host names (`claude-code`, `codex`, `dsh`, `hermes`, `kimi-code`, `opencode`, `pi`, `workbuddy`, `zcode`, `bub`), emitting the exact key sequence that host sends.
- **Diagnostics**: Host doctor and Scope diagnostic scripts (never per-turn hooks) probe `binding_keys` one at a time with `allow_default=false` to report the winning key's `integration` and `kind`.

# Drawbacks

- A single `POST /v1/scope-bindings/resolve` payload carries up to five `binding_keys` (one session key plus up to four workspace keys in a linked worktree) instead of up to three, adding at most two primary-key lookups on a cache-free miss.
- Another host's legacy binding remains stored until overwritten or explicitly cleared for that host, though it is shadowed whenever a shared binding exists.

# Rationale and alternatives

- **Git remote URL as workspace identity**: Rejected. Directories outside Git or without remotes have none, repositories can configure multiple remotes or URL spellings, and two local clones intentionally bound to separate Scopes would collide.
- **Fanning out writes across installed hosts**: Rejected. Host path derivations still disagree across subdirectories and symbolic links, and any host installed later would miss earlier bindings.
- **Server-side wildcard over `integration`**: Rejected. Ignoring `integration` on the Server alters the contract of existing stored keys, creates ambiguity when two hosts previously bound different Scopes, and still fails when hosts hash different paths.

# Prior art

- [RFC 1345](1345_scope_organization_and_agent_integration.md) defines Server-owned opaque `scope_id` values and lookup-only external `ScopeBindingKey` records.
- [PR #2875](https://github.com/oceanbase/powercontext/pull/2875) established ordered `binding_keys` fallback from a linked Git worktree to its main checkout across Python and TypeScript lifecycle helpers without Server changes.

# Unresolved questions

None.

# Future possibilities

If an operator needs a persistent per-host Scope override for a single checkout without setting a process-wide `POWERCONTEXT_<HOST>_SCOPE_ID` environment variable, a dedicated key `kind` (for example `workspace_override`) placed ahead of `("shared", "workspace", ...)` can be added without migrating stored bindings.
