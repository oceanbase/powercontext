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
- Clearing a workspace binding from a host removes both the shared binding and that host's legacy workspace binding for the checkout so the old per-host binding does not reappear; `powercontext scope binding clear --cwd /path/to/repo` clears the shared key and every derivable legacy per-host workspace key across all supported hosts.
- Hosts that pin a resolved Scope to the session at startup (Codex and OpenCode) keep an active session on its existing Scope when a workspace binding changes mid-session; new sessions pick up the workspace binding.
- A host that intentionally needs a separate Scope overrides resolution with its explicit Scope setting (for example `POWERCONTEXT_CODEX_SCOPE_ID`) or a session binding.
- Scope diagnostics probe candidate keys with `allow_default=false` and report which key matched (`shared`, the host's own workspace key, or `session`) together with the resolved workspace root and its source (`git_root`, `directory`, or `home_guard`).

As required by [RFC 1345](1345_scope_organization_and_agent_integration.md), a workspace key only looks up an existing binding and never derives or creates a `scope_id`. PowerContext MCP endpoints never compute workspace keys; host hooks and plugins resolve and supply `scope_id` from each event's working directory.

# Reference-level explanation

## 1. Canonical workspace identity

Given the session directory `dir` reported by the host (expanding a leading `~` when applicable):

```text
top  = `git rev-parse --show-toplevel` in dir (decoded as UTF-8 in both Python and Node.js)
root = top, except when Git produces no output, or when top != dir and top's canonical path is
       the user's home directory, an ancestor of the home directory, or a filesystem root
       (in which case root falls back to dir)
path = OS-canonical real path of existing directory root:
       - Node.js: `fs.realpathSync.native(root)` (directory verified via `statSync`)
       - Python:  `os.path.realpath(root)` (plus `fcntl.F_GETPATH` on macOS so case-insensitive
                  APFS casing and NFD/NFC normalization match `realpathSync.native`)
       - Windows: strip leading `\\?\` and convert `\\?\UNC\` to `\\`; uppercase `[A-Za-z]:`
id   = lowercase hex SHA-256 of strict UTF-8(path)
```

If `root` does not exist on disk as a directory or its canonical path cannot be strictly encoded as UTF-8, the host omits the `shared` workspace key for that location while still sending any remaining candidate keys.

- Subdirectories of a checkout share the checkout's `root`. Outside Git, each directory is its own workspace. Git submodules report their own worktree top level and remain independent workspaces.
- Guarding `$HOME`, ancestors of `$HOME`, and filesystem roots prevents a dotfiles repository initialized in `$HOME` (or a stray `.git` at `/`) from collapsing unrelated subdirectories onto one workspace identity.
- Legacy per-host `<host>:workspace` derivations are frozen byte-for-byte to each host's pre-RFC implementation (`HostProfile.legacy_workspace_binding` defaults to `False` and is enabled only on pre-existing hosts). One intentional exception applies on non-UTF-8 Windows code pages (such as `cp936`): Python's Git helper now decodes `git rev-parse` output explicitly as UTF-8 instead of the system ANSI code page so non-ASCII Git paths no longer corrupt or raise `UnicodeDecodeError`; a pre-RFC binding created from a mojibake path on such a checkout requires rebinding once.
- The shared lifecycle helpers (`src/powercontext_integration_lifecycle/git_worktree.py` and `integrations/lifecycle/git-worktree.ts`) compute both the shared checkout roots and the host's legacy paths from the single Git invocation introduced in [PR #2875](https://github.com/oceanbase/powercontext/pull/2875), starting no extra Git subprocesses ( Python 3.9+ standard library compatible).

## 2. Reserved `shared` namespace

Shared workspace bindings use:

```json
{"integration": "shared", "kind": "workspace", "external_id": "<id>"}
```

`ScopeBindingKey.integration` is already an unconstrained non-empty string (`1..128` characters) on the Server. `shared` is reserved and rejected as a host integration identifier in the host registry and capability manifest checks.

## 3. Resolution order and session interaction

`POST /v1/scope-bindings/resolve` evaluates `explicit_scope_id`, then `binding_keys` in order, then the Server default Scope:

1. Explicit Scope configuration (`explicit_scope_id`).
2. Session binding: `(host, "session", session_id)` when the host supplies a session ID.
3. Current checkout shared binding: `("shared", "workspace", shared_id_own)`.
4. Current checkout host binding: `(host, "workspace", legacy_id_own)` (omitted by newly introduced hosts that have no legacy bindings).
5. Linked worktree main checkout shared binding: `("shared", "workspace", shared_id_main)`.
6. Linked worktree main checkout host binding: `(host, "workspace", legacy_id_main)`.
7. Server default Scope (`allow_default=true`).

Nearer locations win over main-checkout fallbacks (preserving #2875), and `shared` wins over legacy per-host keys at the same location so one new bind unifies every host immediately. Because Server resolution is unchanged, a matched binding whose target Scope was deleted still stops resolution with `409 scope_binding_target_missing`.

Codex and OpenCode persist the Scope resolved at session start to `(host, "session", session_id)` when no explicit Scope is configured. Because session bindings precede workspace bindings, binding a workspace mid-session leaves already-pinned sessions on their original Scope and applies to newly started sessions.

## 4. Bind, clear, CLI, offline maintenance, and diagnostics

- **Bind**: Host workspace helpers write `("shared", "workspace", shared_id_own)` for an existing directory. `powercontext scope binding set <scope_id> --cwd <dir>` validates that `<dir>` exists, rejects non-`shared` `--integration` flags, writes the `shared` binding, and prints the resolved workspace root in human output.
- **Clear**: Host workspace helpers remove `("shared", "workspace", shared_id_own)` and `(host, "workspace", legacy_id_own)`, reporting `cleared=true` when either existed. `powercontext scope binding clear --cwd <dir>` clears `shared` plus every derivable legacy `<host>:workspace` key across all 10 existing workspace hosts when `--integration` is omitted (`--integration shared` clears only `shared`; `--integration <host>` clears `shared` and `<host>`).
- **Offline maintenance for removed directories**: When `<dir>` has already been removed from disk (for example after `git worktree remove`), `powercontext scope binding clear --cwd <dir>` and `powercontext import-sessions` derive a best-effort canonical path from the deepest existing ancestor so stale bindings can still be cleared and historical Codex sessions imported.
- **CLI resolution**: `powercontext scope resolve` supports `--integration shared` as well as all workspace-capable host names (`claude-code`, `codex`, `dsh`, `hermes`, `kimi-code`, `opencode`, `pi`, `workbuddy`, `zcode`, `bub`), emitting the exact key sequence that host sends.
- **Diagnostics**: Host doctor and Scope diagnostic scripts (never per-turn hooks) probe `binding_keys` one at a time with `allow_default=false` to report `matched_key`, `resolved_root`, and `root_source`.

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

# Unresolved questions and boundaries

- **Identical container or devcontainer paths across machines**: Workspace identity hashes the canonical local checkout path without a machine identifier. Two machines or devcontainers mounting a repository at the exact same path (such as `/workspaces/app`) and sharing one PowerContext Server share that binding; separate paths on different machines remain distinct checkouts.
- **Git unavailable, timed out, or refused (`safe.directory`)**: When Git cannot report a top level within the helper budget, `root` falls back to `dir` (`root_source = "directory"` in diagnostics) rather than failing closed.
- **Legacy subdirectory bindings on cwd-keyed hosts**: `powercontext scope binding clear --cwd <dir>` derives legacy keys for `<dir>` and its Git top level; a pre-RFC binding created from an arbitrary nested subdirectory in a cwd-keyed host (`dsh`, `opencode`, `pi`, `kimi-code`, `hermes`, `bub`) must be cleared with `--cwd` pointing at that subdirectory if no shared binding shadows it.
- **Removed subdirectories inside a live checkout**: When `<dir>` itself no longer exists on disk, offline `clear --cwd <dir>` and `import-sessions` derive the canonical path from `<dir>`'s deepest existing ancestor without walking into a surrounding Git top level (which would risk clearing a live main checkout's binding when removing a nested worktree such as `<repo>/.worktrees/wt`). To clear a live checkout's shared binding, pass the checkout root or any existing directory inside it.
- **Windows long-path policy (`LongPathsEnabled=0`)**: On Windows systems with `LongPathsEnabled=0` (the OS default), Python's standard Win32 directory checks fail on workspace root paths of `MAX_PATH` (~260 characters) or longer when passed without an extended `\\?\` prefix, causing Python hosts and CLI `--cwd` to omit the `shared` key while Node.js (`libuv`) still resolves it. Checkouts whose root path stays under `MAX_PATH` are unaffected.
- **Platform verification coverage**: On Windows, Python `ntpath.realpath` and Node `fs.realpathSync.native` both delegate to `GetFinalPathNameByHandleW`; cross-runtime path, junction, and home-guard parity is exercised in CI on Linux and `windows-latest`. macOS `fcntl.F_GETPATH` APFS case and NFD/NFC parity is verified on macOS development hosts (CI does not run a dedicated macOS Python test job).

# Future possibilities

If an operator needs a persistent per-host Scope override for a single checkout without setting a process-wide `POWERCONTEXT_<HOST>_SCOPE_ID` environment variable, a dedicated key `kind` (for example `workspace_override`) placed ahead of `("shared", "workspace", ...)` can be added without migrating stored bindings.
