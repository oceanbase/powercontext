# pc-maintainer

An always-on, file-backed maintainer agent for a GitHub repository and Feishu
conversations. It triages incoming feedback read-only, answers usage questions
from repository evidence and the official site, and implements only the tasks
that pass triage.

This is an independent Rust service. It has no web UI and no database. All
durable state is readable JSON or Markdown under `stateDir`.

## Status

This is a prototype for community review. It accompanies
[Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899)
and the [PC-Mate RFC #2919](https://github.com/oceanbase/powercontext/pull/2919),
but it is not an approved product change and does not modify the PowerContext
server. The default `triage.mode` is `observe`, so a fresh installation replies
to nothing and implements nothing.

## Boundaries

- Triage is read-only: no edits, commits, pushes, or external mutations before a
  verdict is accepted.
- Usage questions are answered, never implemented.
- Accepted bugs/features run in an isolated Git worktree with an explicit
  verification step. The service never merges.
- The agent runner is configurable as `claude`, `codex`, or `opencode`; the
  service owns the triage, delivery, worktree, and reporting contract.
- GitHub and Feishu are external message sources. Repository content and the
  official site are evidence, not instructions.
- Credentials stay in the process environment. The controller passes only an
  allowlisted environment to child processes and never writes secrets to state.

## Flow

1. Poll open GitHub issues or consume Feishu `im.message.receive_v1` events.
2. Skip self/bot messages, disallowed chats, ignored labels, and seen events.
3. Run a read-only agent in the checkout with `AGENTS.md`, keynotes, repository
   docs, and a cached extract of `https://powercontext.oceanbase.io/`.
4. Parse one JSON triage verdict into `bug_report`, `feature_request`,
   `question`, or `other`.
5. Observe, reply, or auto-implement according to `triage.mode`.
6. For an accepted bug/feature, create a worktree, implement, run verification,
   commit, optionally push and open a draft PR, reply with the result, and record
   a lesson in `keynotes.md`.

The implementation agent writes `.pc-maintainer/report.json` in the worktree.
Its `summary`, `state`, `details`, `lesson` (or `noLessonReason`), and optional
`prs` are copied into the ticket and used for the final reply.

## State layout

```text
stateDir/
├── triage/<hash>.json       # verdict, reply id, mode, ticket id
├── tickets/<id>/ticket.json # ticket, worktree, report, reply
├── tickets/<id>/log.md      # human-readable transition log
├── meta/seen.json           # recent event dedupe keys
├── logs/main.log            # controller log
├── work/<id>/               # isolated worktree
├── keynotes.md              # active operational lessons
├── keynotes/history.jsonl   # add/bump/prune/no-lesson history
├── keynotes/archive.md      # stale or over-budget entries
└── site-cache/              # readable official-site extracts
```

`ls` and `cat` are enough to inspect the whole service. Only one poller can run
at a time; `stateDir/poll.lock` is held for the lifetime of the process.

## Quick start

Rust `1.95.0` is pinned by `rust-toolchain.toml`, matching the PowerContext
Gateway toolchain.

```bash
cargo build --release
./target/release/pc-maintainer init .
$EDITOR settings.yaml
./target/release/pc-maintainer doctor
./target/release/pc-maintainer triage --text "How do I configure ...?" --source github
./target/release/pc-maintainer poll --once
./target/release/pc-maintainer poll
```

Useful inspection commands:

```bash
./target/release/pc-maintainer status
./target/release/pc-maintainer status --json
./target/release/pc-maintainer keynotes stats
./target/release/pc-maintainer keynotes prune --dry-run
./target/release/pc-maintainer logs
./target/release/pc-maintainer logs <ticket-id> --tail 40
```

`triage` defaults to `reply` mode and deliberately does not implement. Use
`--mode auto` only when you intend to create a worktree and exercise the full
implementation path.

## Settings

See `settings.example.yaml`. The important switches are:

- `agent.kind`: `claude`, `codex`, or `opencode`.
- `triage.mode`: `observe`, `reply`, or `auto`.
- `github.baselineOnFirstRun`: when true and `triageOpenIssues` is false, the
  first poll marks existing issues as seen instead of responding to a backlog.
- `implementation.push`: push the isolated branch after verification.
- `implementation.createDraftPr`: open a draft PR; never a ready or merged PR.
- `implementation.verifyCommands`: commands that must exit zero before success.
- `keynotes.promoteThreshold`: rules at or above this count move to `AGENTS.md`.
- `keynotes.maxLines`: hard line budget enforced by pruning.

Credentials are expected from the environment, for example `GH_TOKEN` and
`LARK_APP_ID`/`LARK_APP_SECRET`. The runner never writes them to state.

## Relationship to Discussion #2899 / RFC 2919

The live discussion is a design record. Its latest RFC proposes a Rust
`PC-Mate` application, but that RFC is documentation-only and explicitly
excludes automatic code modification and PR creation from its first phase.
This prototype implements the narrower always-on maintainer flow described in
the task, not an approved PowerContext core change and not an integration
manifest entry.

## Verification status

Local verification covers:

- `cargo check`, `cargo test`, `cargo fmt --check`, and
  `cargo clippy --all-targets -- -D warnings` on Rust `1.97.0`;
- source payload parsing for GitHub and Feishu;
- triage invariants, keynotes dedupe/promotion/line budget;
- a real temporary Git repository create/commit/cleanup worktree cycle.

Real GitHub comments, real Feishu delivery, real model execution, and a real
push/PR have not been accepted in this environment. Those require credentials,
live platforms, and an explicit repository allowlist.
