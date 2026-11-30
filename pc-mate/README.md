# pc-maintainer

An always-on maintainer agent for a GitHub repository and Feishu conversations.
It triages incoming feedback read-only, answers usage questions from repository
evidence and the official site, follows each reported problem as a case, and
hands an accepted bug or feature to a person as a proposal.

This is an independent Rust service with no web UI. Durable state is SQLite
(`stateDir/state.db`) as the recovery source, mirrored as readable JSON and
Markdown under `stateDir` so an operator can inspect it with `ls` and `cat`.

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
- Accepted bugs/features become a read-only implementation proposal. The bot
  never edits code, commits, pushes or opens a pull request; a person implements
  it. RFC 2919 excludes the automatic path from its first phase.
- A problem is resolved only by an explicit confirmation with a version, an
  environment, an observation and an evidence reference. A merged pull request,
  a closed issue or a release is recorded as progress and resolves nothing.
- Filing a tracking issue is a pending action. It happens only after a
  maintainer approves the exact text they read, and the approval is bound to
  that text: editing it afterwards invalidates the approval.
- The agent runner is configurable as `claude`, `codex`, or `opencode`; the
  service owns the triage, delivery and proposal contract.
- `pc-maintainer run --write` is a manual debugging command and the only way to
  give the agent write access. No pipeline path calls it.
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
5. Observe, reply, or run the accepted path according to `triage.mode`.
6. For an accepted bug/feature, run a second read-only analysis that names the
   files to touch, the change and the risks, plus a durable lesson when it found
   one; reply with that proposal and hand the ticket to a maintainer.
7. Advance the case the message belongs to (`open → investigating →
   waiting_reporter → resolved`). A case is keyed by the thread, so a follow-up
   message continues it instead of opening a second one.
8. When the evidence is complete and the verdict confident enough, store the
   issue text as a pending action and reply with the approval line. Nothing is
   filed until a maintainer answers `确认写入 <action-id> <token>`.
9. A message that is itself a command — `确认解决 版本=… 环境=… 结果=… 证据=…` or
   an approval — is applied without a model call. A model deciding whether a
   problem is resolved is exactly what the RFC excludes.

The proposal is read from the agent's final answer, not from
`.pc-maintainer/report.json`: a read-only run cannot write files (`claude` is
limited to `Read,Grep,Glob`, `codex` runs with `--sandbox read-only`), so asking
for a report file produced an empty one that looked like a model failure.

## State layout

```text
stateDir/
├── state.db                 # SQLite: events, audit, cases, confirmations,
│                            #         linked facts, pending actions
├── triage/<hash>.json       # verdict, reply id, mode, ticket id
├── tickets/<id>/ticket.json # ticket, proposal, reply
├── tickets/<id>/log.md      # human-readable transition log
├── meta/seen.json           # recent event dedupe keys
├── logs/main.log            # controller log
├── keynotes.md              # active operational lessons
├── keynotes/history.jsonl   # add/bump/prune/no-lesson history
├── keynotes/archive.md      # stale or over-budget entries
└── site-cache/              # readable official-site extracts
```

`ls` and `cat` are enough to understand the service, but the files are a mirror. The
record that decides whether an event runs again is `stateDir/state.db`: an event is
reserved there *before* any side effect and marked done *after* it, so a crash between
the two is retried and a redelivery is not replayed. Only one poller can run at a time;
`stateDir/poll.lock` is held for the lifetime of the process.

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

`triage` defaults to `reply` mode. `--mode auto` additionally asks for an
implementation proposal; it still changes nothing in the repository.

## Settings

See `settings.example.yaml`. The important switches are:

- `agent.kind`: `claude`, `codex`, or `opencode`.
- `triage.mode`: `observe`, `reply`, or `auto`.
- `github.baselineOnFirstRun`: when true and `triageOpenIssues` is false, the
  first poll marks existing issues as seen instead of responding to a backlog.
- `proposal.enabled`: when false the bot stops after triage — no plan is
  requested and no filing is proposed.
- `keynotes.promoteThreshold`: rules at or above this count move to `AGENTS.md`.
- `keynotes.maxLines`: hard line budget enforced by pruning.

Credentials are expected from the environment, for example `GH_TOKEN` and
`LARK_APP_ID`/`LARK_APP_SECRET`. The runner never writes them to state.

## Relationship to Discussion #2899 / RFC 2919

The live discussion is a design record. RFC #2919 proposes a Rust `PC-Mate`
application and excludes automatic code modification, merging and pull requests
from its first phase; this workspace follows that exclusion (see
[`docs/rfc-conformance.md`](docs/rfc-conformance.md)).

Two deliberate deviations remain, both stated rather than implied:

- **Placement.** RFC #2919 asks for a separate repository. The workspace lives
  in-tree at `pc-mate/` so reviewers can compare it against this repository's
  contracts. It shares no Cargo workspace with the Gateway and adds no
  dependency to the Python package, so moving it later needs no code change.
- **State.** RFC #2919 asks for SQLite as the recovery source, and events, cases
  and pending actions now live there. Triage and ticket records are still JSON
  files, described as a mirror rather than the record. See
  `docs/rfc-conformance.md`.

## Verification status

Local verification covers:

- `cargo test`, `cargo fmt --all --check`, and
  `cargo clippy --all-targets -- -D warnings` on Rust `1.95.0` (the version
  pinned by `rust-toolchain.toml` and used by CI);
- source payload parsing for GitHub and Feishu;
- triage invariants, keynotes dedupe/promotion/line budget;
- proposal parsing: a lesson is recorded only when it has a rule *and* a why;
- the case state machine, evidence-bound confirmations and approval binding;
- the read-only guarantee: the `claude` argument vector carries no write tool
  and `codex` runs under `--sandbox read-only`.

Real GitHub comments, real Feishu delivery and real model execution have not been
accepted in this environment. Those require credentials, live platforms, and an
explicit repository allowlist.
