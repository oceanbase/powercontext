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
| Antigravity, Claude Code, Codex, WorkBuddy, ZCode | Git top level, or working directory outside Git | Resolved |
| Kimi Code, Hermes, Bub | Working directory | Resolved |
| DSH, OpenCode, Pi | Working directory | Preserved (`path.resolve`) |

When a user creates an isolated Scope for a repository and binds it in one host, opening the same checkout in another host misses that binding and silently falls back to the Server's default Scope. Recalled context is lost across hosts, captured prompts land in the default Scope instead of the repository Scope, and keeping `M` repositories isolated across `N` installed hosts requires `M * N` manual bindings.

# Guide-level explanation

Binding a local repository checkout to a Scope applies to every PowerContext host on that machine:

```bash
powercontext scope binding set scp_repo --cwd /path/to/repo
```

Binding from any host's workspace helper writes the same shared binding. Opening `/path/to/repo`, a subdirectory `/path/to/repo/packages/api`, a symbolic link to that checkout, or a linked Git worktree of that checkout in Antigravity, Claude Code, Codex, OpenCode, Pi, DSH, Kimi Code, ZCode, WorkBuddy, Hermes, or Bub resolves `scp_repo`.

Existing deployments need no migration:

- Before a checkout receives a shared binding, each host continues resolving its existing per-host binding.
- Binding the checkout once writes `("shared", "workspace", <id>)`, which takes precedence over older per-host workspace bindings in every updated host.
- Clearing a workspace binding from a host removes both the shared binding and that host's legacy workspace binding for the checkout so the old per-host binding does not reappear. Because the `shared` binding is removed, every other host on that checkout also loses the shared binding (and any host that still has an older per-host binding falls back to it); `powercontext scope binding clear --cwd /path/to/repo` likewise clears `shared` by default, or `shared` plus `<host>` when `--integration <host>` is supplied. To re-unify hosts after clearing, re-bind with `powercontext scope binding set <scope_id> --cwd /path/to/repo` and check each host's diagnostic.
- Hosts that pin or cache a resolved Scope at startup (Codex and OpenCode via durable session bindings, and Hermes in `initialize` unless rebound or cleared through Hermes itself) keep an active session on its existing Scope when a workspace binding changes externally mid-session; new sessions pick up the workspace binding.
- A host that intentionally needs a separate Scope overrides resolution with its explicit Scope setting (for example `POWERCONTEXT_CODEX_SCOPE_ID`) or a session binding.
- Scope diagnostics probe candidate keys with `allow_default=false` and report `matched_key` using one canonical string shape across Python and Node hosts: `"explicit"`, `"<integration>:<kind>:<external_id>"` (for example `"shared:workspace:<sha256>"` or `"zcode:workspace:<sha256>"`, distinguishing a linked worktree's own key from its main checkout's), or `"default"`.

As required by [RFC 1345](1345_scope_organization_and_agent_integration.md), a workspace key only looks up an existing binding and never derives or creates a `scope_id`. PowerContext MCP endpoints never compute workspace keys; host hooks and plugins resolve and supply `scope_id` from each event's working directory.

# Reference-level explanation

## 1. Canonical workspace identity

Given the session directory `dir` reported by the host (expanding a leading `~` when applicable):

```text
top  = `git rev-parse --show-toplevel` in dir (decoded as UTF-8 in both Python and Node.js,
       stripping only trailing `\r`/`\n` so checkouts whose names end in spaces keep one root)
root = top, except when Git produces no output, or when top != dir and top's canonical path is
       the user's home directory or a filesystem root (in which case root falls back to dir)
path = OS-canonical real path of existing directory root:
       - Node.js: `fs.realpathSync.native(root)` (directory verified via `statSync`)
       - Python:  `os.path.realpath(root)` (plus `fcntl.F_GETPATH` on macOS so case-insensitive
                  APFS casing and NFD/NFC normalization match `realpathSync.native`, falling back
                  to `os.path.realpath(root)` when `os.open` raises `PermissionError`)
       - Windows: strip leading `\\?\` and convert `\\?\UNC\` to `\\`; uppercase `[A-Za-z]:`
id   = lowercase hex SHA-256 of strict UTF-8(path)
```

If `root` does not exist on disk as a directory or its canonical path cannot be strictly encoded as UTF-8, the host omits the `shared` workspace key for that location while still sending any remaining candidate keys.

- Subdirectories of a checkout share the checkout's `root`. Outside Git, each directory is its own workspace. Git submodules report their own worktree top level and remain independent workspaces.
- Guarding `$HOME` and filesystem roots prevents a dotfiles repository initialized in `$HOME` (or a stray `.git` at `/`) from collapsing unrelated subdirectories onto one workspace identity.
- Legacy per-host `<host>:workspace` derivations are frozen byte-for-byte to each host's pre-RFC implementation (`HostProfile.legacy_workspace_binding` defaults to `False` and is enabled only on pre-existing hosts, including Antigravity, whose workspace helper wrote `antigravity:workspace` bindings before this RFC). One intentional exception applies on non-UTF-8 Windows code pages (such as `cp936`): Python's Git helper now decodes `git rev-parse` output explicitly as UTF-8 instead of the system ANSI code page so non-ASCII Git paths no longer corrupt or raise `UnicodeDecodeError`; a pre-RFC binding created from a mojibake path on such a checkout requires rebinding once.
- The shared lifecycle helpers (`src/powercontext_integration_lifecycle/git_worktree.py` and `integrations/lifecycle/git-worktree.ts`) compute both the shared checkout roots and the host's legacy paths from the single Git invocation introduced in [PR #2875](https://github.com/oceanbase/powercontext/pull/2875), starting no extra Git subprocesses (Python 3.9+ standard library compatible).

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

Codex and OpenCode persist the Scope resolved at session start to `(host, "session", session_id)` when no explicit Scope is configured, and Hermes resolves its workspace Scope once during `initialize` unless rebound or cleared through Hermes itself. Because session bindings and in-process startup state precede later external workspace changes, binding a workspace externally mid-session leaves already-started sessions on their original Scope and applies to newly started sessions.

## 4. Bind, clear, CLI, and diagnostics

- **Bind**: Host workspace helpers write `("shared", "workspace", shared_id_own)` for an existing directory. `powercontext scope binding set <scope_id> --cwd <dir>` validates that `<dir>` is an existing directory, rejects non-`shared` `--integration` flags, and writes the `shared` binding for every host.
- **Clear**: Host workspace helpers remove `("shared", "workspace", shared_id_own)` and `(host, "workspace", legacy_id_own)`, reporting `cleared=true` when either existed. `powercontext scope binding clear --cwd <dir>` requires `<dir>` to be an existing directory and clears `shared` by default (symmetric with `set --cwd`), or clears `shared` plus `<host>` when `--integration <host>` is passed. Clearing removes the checkout's shared binding for every host, so hosts with older pre-upgrade bindings fall back to them and other hosts fall back to the default Scope.
- **CLI resolution**: `powercontext scope resolve` supports `--integration shared` as well as all workspace-capable host names (`antigravity`, `claude-code`, `codex`, `dsh`, `hermes`, `kimi-code`, `opencode`, `pi`, `workbuddy`, `zcode`, `bub`), emitting the exact key sequence that host sends.
- **Diagnostics**: Host doctor and Scope diagnostic scripts (never per-turn hooks) probe `binding_keys` one at a time with `allow_default=false` under a separate bounded timeout after primary Scope/prepare checks complete, reporting `matched_key` as `"explicit"`, `"<integration>:<kind>:<external_id>"`, or `"default"` (omitting `matched_key` without failing the check if optional per-key probing times out).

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
- **Git unavailable, timed out, or refused (`safe.directory`)**: When Git cannot report a top level within the helper budget, `root` falls back to `dir` rather than failing closed.
- **Legacy per-host workspace bindings**: Retiring a pre-RFC `<host>:workspace` binding while keeping the checkout on a shared Scope uses a two-step clear-and-rebind sequence: run `powercontext scope binding clear --cwd <dir> --integration <host>` (pointing `--cwd` at the bound subdirectory for cwd-keyed hosts `dsh`, `opencode`, `pi`, `kimi-code`, `hermes`, and `bub`), which removes both `shared` and `<host>`, then immediately run `powercontext scope binding set <scope_id> --cwd <dir>` to restore the shared binding and check each host's diagnostic. When a legacy binding's `<external_id>` hash is already known (for example from `matched_key` or after the directory was deleted), `powercontext scope binding clear --integration <host> --kind workspace --external-id <id>` retires that legacy key alone without touching `shared`.
- **macOS `/System/Volumes/Data` firmlink spelling outside Git**: Outside a Git work tree, passing a path explicitly prefixed with `/System/Volumes/Data/...` resolves without that prefix under `fcntl.F_GETPATH` in Python while Node.js `fs.realpathSync.native` preserves `/System/Volumes/Data/...`, producing different hashes until accessed through the standard `/Users/...` path (inside Git, `git rev-parse --show-toplevel` already normalizes the root path). Directory mode `0111` (execute-only without read permission) falls back from `F_GETPATH` to `os.path.realpath` on `PermissionError`, preserving exact-case paths while losing APFS case canonicalization if opened with non-canonical casing.
- **Windows long-path policy (`LongPathsEnabled=0`)**: On Windows systems with `LongPathsEnabled=0` (the OS default), Python's standard Win32 directory checks fail on workspace root paths of `MAX_PATH` (~260 characters) or longer when passed without an extended `\\?\` prefix, causing Python hosts and CLI `--cwd` to omit the `shared` key while Node.js (`libuv`) still resolves it. Checkouts whose root path stays under `MAX_PATH` are unaffected.
- **Platform verification coverage**: On Windows, Python `ntpath.realpath` and Node `fs.realpathSync.native` both delegate to `GetFinalPathNameByHandleW`; cross-runtime path, junction, and home-guard parity is exercised in CI on Linux and `windows-latest`. macOS `fcntl.F_GETPATH` APFS case and NFD/NFC parity is verified on macOS development hosts (CI does not run a dedicated macOS Python test job).

# Future possibilities

If an operator needs a persistent per-host Scope override for a single checkout without setting a process-wide `POWERCONTEXT_<HOST>_SCOPE_ID` environment variable, a dedicated key `kind` (for example `workspace_override`) placed ahead of `("shared", "workspace", ...)` can be added without migrating stored bindings.
