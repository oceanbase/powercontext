# pc-mate

An always-on maintainer agent for a GitHub repository and Feishu conversations.
It triages incoming feedback read-only, answers from a public PowerContext
Scope, follows each reported problem as a case, implements an accepted task
inside its own Git worktree, and can create a GitHub issue or comment only
after a configured maintainer approves the exact text.

This is an independent Rust sub-program at the repository root. It does not
import the Python package, does not connect to PowerContext tables, and is not an
`integrations/` entry. Durable state is SQLite (`stateDir/state.db`) as the
recovery source, mirrored as readable JSON and Markdown under `stateDir`.

## Status

This is a proposal for community review. It accompanies
[Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899),
[Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922)
and RFC [#2919](https://github.com/oceanbase/powercontext/pull/2919), but it is
not an approved product change. The default `triage.mode` is `observe`, so a
fresh installation replies to nothing and writes nothing.

## Boundaries

- M1 is read-only. It reads one public PowerContext Scope through
  `POST /v1/context/prepare` and GitHub issues through the public API. It never
  creates, comments on or updates a GitHub issue, PR or label.
- The agent runs read-only and is isolated from MCP servers: Claude is started
  with an empty MCP config and `mcp__*` disallowed, and Codex ignores the user
  config. OpenCode has no way to remove its write and shell tools for a single
  run, so a read-only run is refused instead of assumed safe; only `claude` and
  `codex` can serve the pipeline. Bot credentials are not in the agent's
  environment allowlist. After every read-only run the controller compares
  `git status --porcelain` with the pre-run state and treats any change as a
  failed run, so "never mutates the repository" is observed rather than only
  requested from the CLI.
- Write access exists only inside a case's own Git worktree. The agent's working
  directory is that worktree, and the shared checkout is never a write target —
  not by the pipeline, not by `pc-mate run --write`.
- An accepted bug/feature becomes a read-only implementation proposal and, when
  `executor.enabled` is on, an implementation inside the case's own Git
  worktree. The agent never writes to the shared checkout, and the bot never
  pushes, opens a pull request or merges: the branch stays local until a person
  publishes it.
- A problem is resolved only by an explicit confirmation carrying a version, an
  environment, an observation and an evidence reference. A merged PR, a closed
  issue or a release is progress and resolves nothing.
- M2 GitHub writes use a per-repository GitHub App installation token. The
  service validates one repository, `issues: write`, `metadata: read`, and a
  token lifetime of at most one hour.
- Every GitHub issue, comment and label write is stored as a pending action
  whose approval binds the target, the exact text and the case version. The
  approval request is sent only to `feishu.approvalChat`.
- Public proposal text never contains an approval token. The command is shown
  only in the private approval chat.
- Credentials stay in the process environment. The controller passes only an
  allowlisted environment to the agent and never writes secrets to state.
- PowerContext remains the evidence service. `pc-mate` does not add domain rules
  to it and does not call its content write APIs.

## Flow

1. Poll open GitHub issues or consume Feishu `im.message.receive_v1` events.
2. Skip self/bot messages, disallowed chats, ignored labels, and seen events.
3. Read prepared evidence from the configured public PowerContext Scope. An
   empty result is reported as insufficient evidence; the model is told not to
   guess.
4. Run a read-only agent in the checkout with `AGENTS.md`, keynotes, repository
   docs, and a cached extract of `https://powercontext.oceanbase.io/`.
5. Parse one JSON triage verdict into `bug_report`, `feature_request`,
   `question`, or `other`.
6. Observe, reply, or run the accepted path according to `triage.mode`.
7. For an accepted bug/feature, run a second read-only analysis that names the
   files to touch, the change and the risks, plus a durable lesson when found.
8. When `executor.enabled` is on, give the case its own Git worktree under
   `stateDir/work/<case>` and a branch off `git.baseBranch` (the checkout's
   HEAD when it is unset), then run the agent there with write access. The
   shared checkout stays read-only. The controller commits the result, saves
   the patch, and records the branch, base and head in
   `stateDir/cases/<case>/worktree.json`.
9. Advance the case the message belongs to (`open → investigating →
   waiting_reporter → resolved`). A case is keyed by the thread, so a follow-up
   continues it instead of opening a second one.
10. On GitHub, a reply or filing becomes a pending action at the current case
   version. The maintainer chat receives the exact bounded text and a plain
   `确认写入 <action-id> <token>` line.
11. A configured maintainer approves; the service rechecks the token, the text
    hash and the case version, persists `sending`, then sends once. A 4xx is a
    definite failure; a timeout or 5xx is `unknown`, and an interrupted `sending`
    action is never re-approved automatically.
12. `确认解决 版本=… 环境=… 结果=… 证据=…` and the approval command are applied
    without a model call. A model deciding whether a problem is resolved is
    exactly what the RFC excludes. A command is read from the message the actor
    sent — the latest GitHub comment, or the Feishu message with its mention
    stripped — not from the title-and-body context the model sees, and
    `triage.mode: observe` declines both commands instead of applying them.

## State layout

```text
stateDir/
├── state.db                 # SQLite: events, audit, cases, confirmations,
│                            #         linked facts, pending actions
├── triage/<hash>.json       # verdict, reply id, mode, ticket id
├── tickets/<id>/ticket.json # ticket, proposal, reply
├── tickets/<id>/log.md      # human-readable transition log
├── cases/<case>/worktree.json # branch, base, head, worktree directory
├── cases/<case>/worktree.patch # the committed change as a binary patch
├── work/<case>/             # the case's Git worktree (the agent's own directory)
├── meta/seen.json           # recent event dedupe keys
├── logs/main.log            # controller log (one previous file kept at 8 MiB)
├── keynotes.md              # active operational lessons
├── keynotes/history.jsonl   # add/bump/prune/no-lesson history
├── keynotes/archive.md      # stale or over-budget entries
└── site-cache/              # readable official-site extracts
```

`ls` and `cat` are enough to inspect the service, but the files are a mirror.
The record that decides whether an event runs again is `stateDir/state.db`: an
event is reserved there before any side effect and marked done after it. Only one
poller can run at a time; `stateDir/poll.lock` is held for the process lifetime.

## Quick start

Rust `1.95.0` is pinned by `rust-toolchain.toml`.

```bash
cargo build --release --manifest-path pc-mate/Cargo.toml
./pc-mate/target/release/pc-mate init .
$EDITOR settings.yaml
./pc-mate/target/release/pc-mate doctor
./pc-mate/target/release/pc-mate triage --text "How do I configure ...?" --source github
./pc-mate/target/release/pc-mate poll --once
./pc-mate/target/release/pc-mate poll
```

Useful inspection commands:

```bash
./pc-mate/target/release/pc-mate status
./pc-mate/target/release/pc-mate status --json
./pc-mate/target/release/pc-mate keynotes stats
./pc-mate/target/release/pc-mate keynotes prune --dry-run
./pc-mate/target/release/pc-mate logs
./pc-mate/target/release/pc-mate logs <ticket-id> --tail 40
./pc-mate/target/release/pc-mate worktree list
./pc-mate/target/release/pc-mate worktree remove <case-id>
```

Manual `triage` keeps its records under `stateDir/manual` and does not send messages or queue external writes. It defaults to `reply` mode. `--mode auto` additionally asks for an
implementation proposal, and with `executor.enabled` it also runs the
implementation in a worktree under `stateDir/manual`. It still publishes
nothing and changes nothing in the repository itself.

The scheduled keynotes prune only rewrites state under the state directory. It does
not promote rules into `checkout/promoteTo`; running `keynotes prune` without
`--dry-run` is the explicit manual promotion.

## Settings

See `settings.example.yaml`. The important switches are:

- `agent.kind`: `claude` or `codex`. `opencode` is only usable for the manual
  `run --write` command: the unattended paths either run read-only or run with
  write access in a worktree, and this runner cannot restrict its own tools.
- `triage.mode`: `observe`, `reply`, or `auto`.
- `triage.autoLabel`: when false, no label action is queued.
- `github.writeMode`: `off` for M1; `approved` for M2.
- `github.maintainers`: GitHub logins allowed to resolve a case.
- `feishu.maintainers`: Feishu `open_id` values allowed to resolve or approve.
- `feishu.botName`: the bot display name, for example `ClawBot`. Some event
  transports flatten the callback and drop the structured `mentions` array. When
  this is set, a group message that addresses the bot by name is still accepted
  as an explicit `@` mention.
- `feishu.approvalChat`: the private chat that receives exact write requests.
  Its messages are accepted without an `@` mention, so the approval command is
  not lost when the group does not address the bot.
- `powercontext.scopeId`, `powercontext.tokenEnv`: the public read-only Scope
  and the Principal token environment variable. Document search uses the knowledge-base plugin. Set
  `powercontext.includeDocuments: false` on installations that only provide built-in artifact families.
- `proposal.enabled`: when false the bot stops after triage.
- `executor.enabled`: when true an accepted task is implemented in its own Git
  worktree instead of stopping at the proposal. `executor.branchPrefix` names
  the branch (`pc-mate/` by default) and `git.baseBranch` the commit the
  worktree branches from; `null` uses the checkout's current HEAD.

`pc-mate worktree list` shows every case worktree, and
`pc-mate worktree remove <case-id>` removes one after saving whatever only it
holds. The local branch survives unless `--delete-branch` is given.

`doctor` checks the configured binaries, the GitHub App credentials when
`writeMode: approved`, the Feishu CLI and writable state.

## Verification status

Local:

```text
cargo test --locked --manifest-path pc-mate/Cargo.toml
cargo fmt --manifest-path pc-mate/Cargo.toml --all --check
cargo clippy --locked --manifest-path pc-mate/Cargo.toml --all-targets -- -D warnings
```

Not verified in this environment: a real GitHub App installation token, real
GitHub issue/comment/label writes, real Feishu delivery, real PowerContext
Scope/Principal enforcement, and real model runs. See
[`docs/rfc-conformance.md`](docs/rfc-conformance.md) for the remaining gaps.
