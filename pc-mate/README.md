# pc-mate

An always-on maintainer agent for a GitHub repository and Feishu conversations.
It runs a supervisor over an agent: the supervisor takes messages in, waits
for a conversation to go quiet, assesses the burst, and hands accepted work to
an agent that works inside its own Git worktree. The agent's report comes
back as a reply in the conversation it came from. GitHub writes normally wait
for a configured maintainer to approve the exact text. An operator may opt in
to automatic issue creation and implementation PRs from selected Feishu groups.

This is an independent Rust sub-program at the repository root. It does not
import the Python package, does not connect to PowerContext tables, and is not an
`integrations/` entry. It uses the public PowerContext HTTP API for evidence and
memory. SQLite (`stateDir/state.db`) owns the event ledger, cases, approvals and
audit. The supervisor keeps one JSON file per work item, delegation and
judgement under `stateDir/supervisor/`; those files are the authority for that
part of the domain, not a mirror of SQLite.

## Status

This is a proposal for community review. It accompanies
[Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899),
[Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922)
and RFC [#2919](https://github.com/oceanbase/powercontext/pull/2919), but it is
not an approved product change. The default `triage.mode` is `observe`, so a
fresh installation responds to nothing and writes nothing.

## Boundaries

- Evidence is read from one public PowerContext Scope through
  `POST /v1/context/prepare`; GitHub issues are read through the public API.
  GitHub comment and label writes require maintainer approval. Issue writes
  also require approval unless automatic creation is enabled for a direct
  command or an accepted implementation request in a selected Feishu group.
  PR creation and review invitations use `github.pullRequest`.
- pc-mate keeps its own memory in PowerContext, not in a file of its own. A
  lesson from an implementation is written with `POST /v1/memory/remember`, and
  the prompts read it back with `POST /v1/memory/search`. The memory Scope is
  `powercontext.memoryScopeId` (it falls back to `scopeId`); its principal
  needs `scope.contribute`, while the evidence Scope stays read-only.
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
- An accepted bug/feature becomes a work item. Its read-only stage reads the
  repository and answers in prose; when `operator.enabled` is on, the write
  stage implements it inside the case's own Git worktree. The agent never
  writes to the shared checkout. The controller commits the result and, when
  `operator.push` is on, pushes the branch to `git.remote` before the worktree
  is removed. It never merges.
- A pull request is opened only when `github.pullRequest.enabled` is on and
  the submitter account is named. The switch and the account are the
  authorization; the pull request is not a pending action. pc-mate never merges
  and never approves its own pull request.
- The bot only pushes a branch that carries an accepted, implemented task. The
  push is the last step before the worktree goes away, so a push that fails
  leaves the work on disk.
- A problem is resolved only by an explicit confirmation carrying a version, an
  environment, an observation and an evidence reference. A merged PR, a closed
  issue or a release is progress and resolves nothing.
- M2 GitHub writes use a per-repository GitHub App installation token. The
  service validates one repository, `issues: write`, `metadata: read`, and a
  token lifetime of at most one hour. A pull request additionally needs
  `pull_requests: write` on the installation, or a token of the submitter's
  own.
- GitHub comment, label and approved issue writes are stored as pending actions
  whose approval binds the target, exact text and case version. The approval
  request is sent only to `feishu.approvalChat`. Opt-in direct issue requests
  use a separate durable reservation before sending and do not ask for approval.
  With automatic issue tracking enabled, an accepted implementation request
  from a selected Feishu group files an issue before implementation, notifies
  the requester, and links the issue in the resulting PR.
- Public reply text never contains an approval token. The command is shown
  only in the private approval chat.
- Credentials stay in the process environment. The controller passes only an
  allowlisted environment to the agent and never writes secrets to state.
- PowerContext is both the evidence service and pc-mate's memory service.
  `pc-mate` does not add domain rules to it; it only records the lessons its
  own runs produced, as `lesson` Atomic Memory entries.

## Flow

1. Poll open GitHub issues or consume Feishu `im.message.receive_v1` events.
2. Skip self/bot messages, disallowed chats, ignored labels, and seen events.
   Feishu accepts text, images, and the plain-text rendering of rich-text (`post`)
   messages from `lark-cli`, including topic-group posts.
3. Take the message in. The supervisor stores it once and queues it for its
   thread. A message is never answered twice.
4. Wait for the conversation to go quiet. Consecutive messages about one
   problem are one problem, so they are assessed together after
   `supervisor.batchWindowSeconds` of quiet (45 seconds by default). On GitHub
   the conversation is the issue; on Feishu it is the person talking in the
   chat, so their follow-up messages — and the answer to a question the bot
   asked them — belong to the same one.
5. Assess the burst. The assessment runs in the background, so Feishu intake,
   typed commands and shutdown stay responsive. `supervisor.maxConcurrentAssessments`
   bounds how many run at once; a finished assessment queues its reply
   immediately instead of waiting for the rest of the batch. pc-mate runs intent analysis read-only in the checkout
   with `AGENTS.md`, repository docs, PowerContext memory, a prepared evidence
   extract, and a cached copy of the project website. `triage.intents` defines
   the vocabulary. The defaults are `bug_report`, `feature_request`,
   `question`, and `other`. Custom intents use the `other` handling path. The
   assessment also decides the *authority*: a listed person who addressed the
   agent makes an explicit request, everything else worth assessing is
   inferred.
6. Observe, answer in the conversation, or open a work item according to
   `triage.mode`. A decision that needs no work is answered where it was
   asked; a decision that needs work opens a work item and a case.
7. Run the read-only stage of the work item. The agent reads the repository and
   answers in prose — this answer is the reply for a question.
   An authorized implementation request with automatic issue tracking on
   creates and reports its tracking issue before starting implementation.
8. When the work item may write, give it its own Git worktree under
   `stateDir/work/<case>` and a branch off `git.baseBranch` (the checkout's
   HEAD when it is unset), then run the agent there with write access.
   `operator.maxConcurrentRuns` bounds live runs; further work waits in FIFO
   order. The shared checkout stays read-only.
9. Read the report. The read stage answers in prose; the write stage reports in
   a structured file, `.pc-mate/outcome.json`, in the worktree: the summary,
   the state, the files it changed, the commands it ran, the lesson it learned,
   the one question it needs answered, and when it wants to look at itself
   again. The outcome file is removed before the commit, so it never reaches
   the branch.
10. A question in the report is asked in the conversation, and the work item waits
    for the answer. The worktree is kept, the answer is put in the prompt of
    the next run, and the agent continues in the same directory.
11. The controller commits the result, writes the run's lesson to PowerContext
    memory with `/v1/memory/remember`, and ends the worktree in a fixed order:
    save the patch, push the branch, remove the worktree, delete the local
    branch. A failure anywhere above leaves the worktree and the branch in
    place.
12. When the outcome asks for it, `followupAfterSeconds` schedules a fresh
    delegation. The re-check starts from the branch just pushed, so a re-check
    that finds nothing new produces no second history and its next push is a
    fast-forward.
13. Advance the case the message belongs to (`open → investigating →
    waiting_reporter → resolved`). A case is keyed by the conversation, so a
    follow-up continues it instead of opening a second one.
14. On GitHub, a reply or filing becomes a pending action at the current case
    version. The maintainer chat receives the exact bounded text and a plain
    `确认写入 <action-id> <token>` line.
15. A configured maintainer approves; the service rechecks the token, the text
    hash and the case version, persists `sending`, then sends once. A 4xx is a
    definite failure; a timeout or 5xx is `unknown`, and an interrupted `sending`
    action is never re-approved automatically.
16. `确认解决 版本=… 环境=… 结果=… 证据=… 问题版本=…` and the approval command are applied
    without a model call. A model deciding whether a problem is resolved is
    exactly what the RFC excludes. A command is read from the message the actor
    sent — the latest GitHub comment, or the Feishu message with its mention
    stripped — not from the title-and-body context the model sees, and
    `triage.mode: observe` declines both commands instead of applying them.
17. When `github.pullRequest.enabled` is on and the submitter account is named,
    the finished implementation opens a pull request of its own for the branch
    it just pushed, and invites the configured reviewer accounts. The pull
    request is not a pending action: the switch and the account are the
    authorization, because a pull request that waits for a second person is not
    the automation this is.
18. Every `github.pullRequest.reviewPollSeconds` the supervisor checks reviews
    on the current PR commit. It checks feedback from uninvited reviewers in
    a detached read-only worktree before offering verified findings to the
    implementation agent. A push to an active or previously approved PR
    invites the configured reviewers to review the new commit.
19. Once the approval condition is met and the current feedback is handled,
    the supervisor ends polling and notifies the requester.

## Architecture

The loop is a **supervisor** over an **agent**: the supervisor decides what
should happen and the agent does it. The supervisor never edits code, and the
agent never decides what to work on.

```mermaid
flowchart TD
    subgraph src["Channels"]
        GH["GitHub issues / comments"]
        FS["Feishu group messages"]
    end

    subgraph sup["Supervisor — decides; never edits code"]
        IN["3. Ingress + dedupe"]
        Q["3. Per-thread queue"]
        AS["5. Assessment<br/>intent + authority"]
        OUT["6, 10. Response mailbox"]
        TK["6. WorkItem + case"]
        ASG["6, 12. Delegation"]
        WD{"8. operator.enabled?"}
        CASE["13. Case state<br/>open → investigating<br/>→ waiting_reporter → resolved"]
        IN -->|"2. skip seen / disallowed"| Q -->|"4. quiet window<br/>batchWindowSeconds"| AS
        AS -->|"6. question / other"| OUT
        AS -->|"6. bug / feature accepted"| TK --> ASG --> WD
    end

    subgraph pc["PowerContext"]
        EV["5, 7, 8. POST /v1/context/prepare<br/>prepared evidence"]
        MR["5, 7, 8. POST /v1/memory/search<br/>operational memory"]
        MW["11. POST /v1/memory/remember<br/>lesson"]
    end

    subgraph ag["Agent — read-only, or writable only inside its worktree"]
        RO["7. Read stage<br/>repository + docs → prose answer"]
        WT["8. Write stage<br/>stateDir/work/case"]
        IMPL["9. Implementation run<br/>.pc-mate/outcome.json"]
        LIFE["11. commit → save patch → push branch<br/>→ remove worktree → delete local branch"]
        PR["17. pull request<br/>branch → pull request"]
        REV["18. review read<br/>findings → another round"]
        WD -->|"7. no write"| RO
        WD -->|"8. write"| WT --> IMPL
        RO -->|"6, 10. answer"| OUT
        IMPL -->|"9-10. summary / question"| OUT
        IMPL -->|"11. commit"| LIFE
        LIFE -->|"11. pushed branch"| PR
        PR -->|"17. invite reviewers"| REV
        REV -->|"18. run again with the findings"| IMPL
    end

    GH -->|"1. poll"| IN
    FS -->|"1. receive"| IN
    AS -.->|"5. evidence"| EV
    AS -.->|"5. memory"| MR
    RO -.->|"7. evidence"| EV
    RO -.->|"7. memory"| MR
    IMPL -.->|"8. evidence"| EV
    IMPL -.->|"8. memory"| MR
    IMPL -.->|"11. lesson"| MW
    LIFE -.->|"12. followupAfterSeconds<br/>new delegation"| ASG
    OUT -->|"6, 10. reply"| FS
    OUT -->|"13. advance case"| CASE
    OUT -->|"14. pending action"| PA["14. GitHub pending action"]
    PA -->|"14. approval request"| APR["15. Maintainer confirms in<br/>feishu.approvalChat"]
    APR -->|"15. approved"| GW["15. Post once to GitHub"]
    CMD["16. 确认解决 / 确认写入<br/>no model call"]
    CMD -->|"16. resolve"| CASE
    CMD -->|"16. approve"| PA
```

The numbers on this diagram are the step numbers of [Flow](#flow), so a number
in a box or on an arrow can be read in the flow list above.

### Module view

The same loop as the sample: two big modules, the numbered phases, and the
artifacts each phase leaves behind.

```mermaid
flowchart LR
    subgraph src["Channels"]
        GH["GitHub issues / comments"]
        FS["Feishu group messages"]
    end

    subgraph sup["Supervisor — decides; never edits code"]
        IN["1. receive + dedupe + queue"]
        AS["1. quiet window + assess<br/>intent + authority"]
        TK["2. Work item + delegation + case"]
        CASE["8. case state<br/>open → investigating<br/>→ waiting_reporter → resolved"]
        REP["5. controller report"]
        OB["8. reply mailbox"]
        LEARN["6. lesson + 7. follow-up"]
        DB[("stateDir/state.db")]
        IN --> AS --> TK
        IN -.-> DB
        TK -.-> DB
        REP -.-> DB
    end

    subgraph ag["Agent — read-only, or its own worktree"]
        RO["3. read-only stage<br/>shared checkout"]
        WT["4. worktree write stage<br/>stateDir/work/case"]
        OUT["5. report<br/>.pc-mate/outcome.json"]
        RO --> OUT
        WT --> OUT
    end

    subgraph repo["Storage"]
        SH["shared checkout<br/>read-only"]
        BR["case branch"]
        PATCH["stateDir/cases/case/worktree.patch"]
        REM["git.remote"]
        CLN["6. remove worktree<br/>delete local branch"]
    end

    subgraph pc["PowerContext"]
        EV["context/prepare<br/>evidence"]
        SE["memory/search<br/>memory"]
        RE["memory/remember<br/>lesson"]
    end

    subgraph conv["Conversation / GitHub"]
        FE["Feishu reply"]
        PA["GitHub pending action"]
        AP["approval chat"]
        GW["post once"]
        PR["9. pull request<br/>github.pullRequest.enabled"]
        RV["10. review findings<br/>→ another round"]
        CMD["8. resolve / approval command<br/>no model call"]
    end

    GH -->|"1. poll"| IN
    FS -->|"1. receive"| IN
    TK -->|"2. hand off"| RO
    TK -->|"2. hand off"| WT
    RO -->|"3. read"| SH
    WT -->|"4. write"| BR
    OUT -->|"5. report"| REP
    REP -->|"6. commit"| BR
    REP -->|"6. save patch"| PATCH
    BR -->|"6. push"| REM
    BR -->|"6. after push"| CLN
    BR -->|"6. pushed branch"| PR
    PR -->|"9. invite reviewers"| RV
    RV -->|"10. run again with the findings"| WT
    REP -->|"8. reply"| OB
    REP -->|"8. advance case"| CASE
    OB -->|"8. Feishu"| FE
    OB -->|"8. pending action"| PA
    PA -->|"8. request"| AP
    AP -->|"8. approved"| GW
    CMD -->|"8. resolve"| CASE
    CMD -->|"8. approve"| PA
    REP -->|"6. lesson"| LEARN
    LEARN --> RE
    LEARN -.->|"7. followupAfterSeconds"| TK
    AS -.-> EV
    AS -.-> SE
    RO -.-> EV
    RO -.-> SE
    WT -.-> EV
    WT -.-> SE
```

| Phase | Flow steps | Module |
| --- | --- | --- |
| 1 | 1-5 | Sources into the supervisor, dedupe, queue, quiet window, intent and authority |
| 2 | 6 | WorkItem and delegation handed to the agent |
| 3 | 7 | Read-only stage in the shared checkout |
| 4 | 8 | Write stage in the case's own worktree |
| 5 | 9-10 | `.pc-mate/outcome.json` read by the controller; question waits for an answer |
| 6 | 11 | Commit, save patch, push, remove worktree, delete local branch, lesson to PowerContext |
| 7 | 12 | `followupAfterSeconds` schedules a new delegation |
| 8 | 13-16 | Response, advance the case, GitHub pending action, approval chat, post once, resolve command |
| 9 | 17 | Pull request opened for the pushed branch, configured reviewers invited |
| 10 | 18-19 | Review read, another implementation round with the findings, the requester told |

The domain lives under `pc-mate/src/kernel/` (`entities`, `pipeline`, `ingress`,
`judgements`, `workitems`, `delegations`, `responses`, `rationale`, `contracts`).
The pc-mate implementations of its contracts live under `pc-mate/src/supervisor/`
(`authority`, `reviewer`, `operator`, `mailbox`, `storage`, `evidence`). The
kernel is adapted, not vendored: pc-mate fills the contracts with its own
channels, authority rules and approval rules.

PowerContext serves the two data needs of every run:

| Purpose | Call | Scope and token |
| --- | --- | --- |
| Evidence | `POST /v1/context/prepare` | `powercontext.scopeId` / `tokenEnv`, read-only |
| Memory read | `POST /v1/memory/search` | `powercontext.memoryScopeId` / `memoryTokenEnv`, falling back to the evidence Scope |
| Memory write | `POST /v1/memory/remember` (`kind: lesson`) | the same memory Scope; its Principal needs `scope.contribute` |

Three things are pc-mate's own and stay that way:

- The **first step of the assessment** classifies the message using the intents
  declared in `triage.intents`.
- **Memory** is PowerContext's, read with `/v1/memory/search` and written with
  `/v1/memory/remember`. pc-mate keeps no separate memory layer of its own; the
  local keynotes file is only the offline fallback.
- **Sources and approvals** stay on pc-mate's contract: approved GitHub writes
  are confirmed in `feishu.approvalChat`, while opt-in direct issue commands
  have their own durable send record.

The **agent runs in a Git worktree**, so the code it changes is never the
shared checkout's. The worktree is the sandbox boundary.

The controller does not trust that boundary when it reads the result back. Before
it runs `status`, `add`, `commit` or `diff`, it checks that the worktree's `.git`
file still points at this checkout's own `worktrees` directory, and it runs git
with hooks, fsmonitor, external diff and commit signing disabled. Those calls get
a minimal environment, so the controller's bot secrets are not inherited; only
the push and fetch that need the agent's allowlisted credentials receive them.
The sandbox is still not an OS container: a read-only agent can read files the
account running pc-mate can read, including the settings file and state
database.

The authority decides what a work item may do:

- **Explicit** — a listed person who addressed the agent by name.
- **Inferred** — everything else worth assessing: a remark from a listed
  person, a report from anyone, a message from an unlisted person when
  `triage.allowCommunity` is on.

An explicit authority may write in every mode but `observe`: the reply mode
carries out the request of a listed person who named the agent. An inferred
one may only implement when `triage.mode: auto` is on, and may only answer
otherwise.

## State layout

```text
stateDir/
├── state.db                 # SQLite: events, audit, cases, confirmations,
│                            #         linked facts, pending actions
├── triage/<hash>.json       # verdict, reply id, mode, work item id
├── triage/<hash>.log.md     # the assessment's own log
├── work_items/<id>/log.md   # human-readable transition log
├── cases/<case>/worktree.json # branch, base, head, worktree directory
├── cases/<case>/worktree.patch # the committed change as a binary patch
├── work/<case>/             # the case's Git worktree (the agent's own directory)
├── meta/seen.json           # recent event dedupe keys
├── logs/main.log            # controller log (one previous file kept at 8 MiB)
├── keynotes.md              # offline fallback only; PowerContext holds the memory
├── keynotes/history.jsonl   # fallback lesson history
├── keynotes/archive.md      # fallback stale or over-budget entries
├── site-cache/              # readable official-site extracts
└── supervisor/              # the supervisor's own records
    ├── triggers/            # every message taken in, by id
    ├── dispositions/        # what was done with a thread's messages
    ├── threads/             # one entry per conversation
    ├── work_items/             # one entry per unit of work
    ├── decisions/           # what the assessment decided
    └── mailbox/              # responses waiting to go out, and the ones that went
```

`ls` and `cat` are enough to inspect the service. The event ledger, cases,
approvals and audit live in `stateDir/state.db`: an event is reserved there
before any side effect and marked done after it. The work-item, delegation and
judgement JSON files under `stateDir/supervisor/` are the supervisor's own
records, not a mirror of SQLite. Only one poller can run at a time;
`stateDir/poll.lock` is held for the process lifetime.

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
./pc-mate/target/release/pc-mate keynotes stats      # offline fallback only
./pc-mate/target/release/pc-mate keynotes prune --dry-run
./pc-mate/target/release/pc-mate logs
./pc-mate/target/release/pc-mate logs <work_item-id> --tail 40
./pc-mate/target/release/pc-mate worktree list
./pc-mate/target/release/pc-mate worktree remove <case-id>
```

Manual `triage` is the dry run of the first step: it runs the configured intent
analysis on one message and prints the verdict. It opens no work item, sends no
message, queues no external write and changes nothing in the repository.

The keynotes file is only the offline fallback for an installation without
PowerContext. When `powercontext.enabled` is true, lessons are written with
`/v1/memory/remember` and read with `/v1/memory/search`, and nothing reads or
writes `keynotes.md`. The scheduled keynotes prune only rewrites state under the
state directory; running `keynotes prune` without `--dry-run` is the explicit
manual promotion into `checkout/promoteTo`.

### Windows

On Windows the Codex CLI needs the unelevated sandbox selected explicitly.
Without the override the agent runs under the managed permission profile with
approval `never`, and every `exec_command` is rejected when the process is
created. The agent still reads the injected `AGENTS.md` and the web, but it
cannot read the repository, so it cannot answer a question about the code or
finish a task that needs an edit. Pass the override through `agent.extraArgs`:

```yaml
agent:
  kind: codex
  extraArgs:
    - "-c"
    - 'windows.sandbox="unelevated"'
```

The same override applies when the agent runs with write access inside a case
worktree.

`agent.binary` may name the agent executable itself. A Codex desktop install
keeps its CLI inside a versioned package directory, and a store upgrade
replaces that directory: the path in `agent.binary` stops existing and every
run fails before the agent starts. `pc-mate doctor` reports the agent it will
use and fails when the file is gone. On Windows the current path is printed by

```powershell
Get-AppxPackage OpenAI.Codex | Select-Object -ExpandProperty InstallLocation
```

and the CLI inside it is `app/resources/codex.exe`. Leaving `agent.binary`
empty uses the `codex` on `PATH` instead, which a package install does not
always put there.

Stopping the daemon on Windows needs `CTRL_C_EVENT`, not `CTRL_BREAK_EVENT`.
The orderly path closes the Feishu stream and writes `stopped: shutdown
signal received` to the main log; `CTRL_BREAK_EVENT` is not the event the
runtime listens for, so the process is killed by the console's default
handler and the log stays silent. A daemon that was killed that way is not
broken: the next start recovers the queued messages and the unfinished work
items, which is what the recovery report in the log is for. `taskkill` cannot
stop the daemon at all, because a console process without a window has
nothing to close.

## Settings

See `settings.example.yaml`. The important switches are:

- `agent.kind`: `claude` or `codex`. `opencode` is only usable for the manual
  `run --write` command: the unattended paths either run read-only or run with
  write access in a worktree, and this runner cannot restrict its own tools.
- `agent.readOnlyTimeoutSeconds`: the budget for one read-only agent run.
  Default `600`. A triage of a real issue reads the repository and the docs
  before it answers, and on a Windows host with a local model this took
  165-195s per issue, so the earlier five-minute default failed on two of
  three real requests. The run is killed at the budget and its empty output
  used to be reported as a malformed verdict; the log now names the timeout
  and the configured budget.
- `triage.mode`: `observe`, `response`, or `auto`.
- `triage.intents` lists the intent names and descriptions shown to the
  classifier. Include `other` for messages outside the vocabulary. Custom
  intents retain their classified name in the record and follow `other`
  handling, which opens no work item; Feishu receives a polite reply.
  When upgrading a configuration that uses `triage.categories`, remove that
  key and define the desired intents by name and description in
  `triage.intents`. Omitting both keys uses the four defaults. A settings
  file that still contains `triage.categories` fails to load.
- `triage.autoLabel`: kept so an existing settings file still loads. The supervisor no longer
  queues a label, so this switch no longer has an effect.
- `github.writeMode`: `off` for M1; `approved` for M2.
- `github.issueAutoCreate`: when enabled, an explicitly addressed issue command
  from a member of a group in `feishu.taskChats` creates an issue in the
  configured repository without per-issue approval. It requires GitHub and
  Feishu to be enabled and `github.writeMode: approved`. Comment and label
  writes still require approval. This opt-in departs from the issue approval
  rule in RFC 2919; it is off by default. When it is off, the explicit issue
  command reports that automatic creation is disabled; ordinary triage does
  not create issue proposals unless `github.issueAutoTrack` is also enabled.
- `github.issueAutoTrack`: when enabled, an accepted bug or feature request
  explicitly addressed to the bot by a member of a `feishu.taskChats` group
  creates a tracking issue before implementation. The bot reports the issue and
  later reports the PR, whose description links the issue. This option is off
  by default and requires `github.issueAutoCreate`, `operator.enabled`,
  `operator.push`, and `github.pullRequest.enabled`. The issue uses a public
  summary from triage, not the raw chat. Common credential and connection
  patterns are refused before publication, but this is not a complete secret
  scanner. A missing or refused summary stops the task and asks for a clean
  request. A failed or indeterminate issue write also stops implementation;
  an indeterminate write is not automatically repeated. Existing work items
  accepted before this option was enabled do not acquire a tracking issue.
  An implementation request that specifies one existing open issue in the
  configured repository uses that issue instead of creating another; the bot
  reads it before triage, checks it again before implementation, and links it
  in the PR. An unavailable, closed, ambiguous, or out-of-repository target
  does not fall back to filing a new issue.
- `github.allowed` filters GitHub issue authors and comment authors by login.
- `feishu.allowed` filters Feishu senders by `open_id`.
- `github.maintainers`: GitHub logins allowed to resolve a case.
- `github.pullRequest.enabled`: when true a finished implementation opens a pull
  request of its own. `github.pullRequest.submitter` names the account that
  opens it, `github.pullRequest.submitterTokenEnv` the environment variable that
  holds that account's API token, `github.pullRequest.reviewers` lists the
  accounts to invite, and `github.pullRequest.maxReviewRounds` caps the
  total implementation rounds, including the initial run. Startup rejects the
  switch unless `github.enabled`, `operator.enabled` and `operator.push` are on,
  the submitter is named, `maxReviewRounds` is at least 1, and
  `reviewPollSeconds` is at least 30.
- `feishu.allGroupMembers`: receive mentions from any member of any Feishu group
  the bot has joined. Unlisted group members get inferred, answer-only authority;
  listed senders retain explicit authority. This option requires `observe` or
  `response` mode so that unlisted senders cannot initiate implementation. It
  does not enable direct messages or change GitHub community access.
- `feishu.taskChats`: list Feishu group chat IDs whose members may request
  implementation by explicitly mentioning the bot. Membership is checked by
  the source of each group message; it does not grant authority in other groups,
  direct messages, or permission to approve GitHub writes. Unmentioned topic
  follow-ups remain read-only. This setting works independently of
  `feishu.allGroupMembers` and defaults to an empty list.
- A group mention receives a best-effort raised-hand reaction as soon as it is accepted, before
  model work begins. Feishu replies mention the sender of the message being answered, including
  topic follow-ups. Reaction failure does not block the answer; the app needs the
  `im:message.reactions:write_only` permission or another permission accepted by the reaction API.
- `feishu.topicFollowups`: after the bot is mentioned in a Feishu topic, accept later
  participant messages in that topic without another mention. Follow-ups are read-only;
  explicit requests and participants have separate work-item identities. The application
  needs the `im:message.group_msg` permission to receive unmentioned group messages.
  Its context cache holds at most 20 messages per topic, for 30 days of inactivity;
  expired entries are cleaned up as messages arrive. Existing event and work-item records
  follow their own retention rules. Messages outside activated topics are not stored or sent
  to the model by this feature. After the context expires, a new mention starts it again.
  When Feishu supplies only a root message ID, an existing addressed reply chain can also
  continue under the same answer-only rules.
- With the Codex agent, images in an addressed Feishu message or an active topic
  are downloaded using the app's `im:resource` permission and attached to the model
  request. A later question in the same topic can use earlier images from the topic
  context. Up to four recent images are used, with a limit of 10 MiB each; PNG, JPEG,
  GIF and WebP are accepted. Temporary copies are removed after the agent run. If an
  image cannot be supplied, the model is told it is unavailable. In a regular group,
  include the question and image in the same rich-text message.
- A Feishu message containing only links receives a request for clarification; it
  cannot start implementation based on earlier topic messages or images. Include
  the question or intended action with the link to continue normally.
- Feishu answers follow the latest person's message language, or an explicitly requested
  response language. A clearly different writing system triggers one bounded read-only review
  before sending; code spans, code blocks, and URLs must be preserved. Ambiguous or same-script
  languages rely on the answer model, and the original answer is retained if review fails.
- `feishu.maintainers`: Feishu `open_id` values allowed to resolve or approve.
- `feishu.botName`: the bot display name, for example `ClawBot`. Some event
  transports flatten the callback and drop the structured `mentions` array. When
  this is set, a group message that addresses the bot by name is still accepted
  as an explicit `@` mention. The fallback is used only when the transport sent
  no structured mention at all, and the name has to stand alone: `@ClawBotHelper`
  is not a mention of `ClawBot`, and a structured mention of another user is
  never read as a mention of the bot. When the transport does send structured
  mentions, `bot_id` and `app_id` decide which mention is the bot's, so they
  have to be the bot's own ids.
- `feishu.approvalChat`: the private chat that receives exact write requests.
  Its messages are accepted without an `@` mention, so the approval command is
  not lost when the group does not address the bot.
- `supervisor.maxConcurrentAssessments`: how many assessments may run at once.
  Default `1`. `0` is rejected.
- `operator.maxConcurrentRuns`: how many implementation or answer runs may
  execute at once. Default `1`; excess work waits in FIFO order. `0` is
  rejected.
- `powercontext.scopeId`, `powercontext.tokenEnv`: the public read-only evidence Scope
  and the Principal token environment variable. Document search uses the knowledge-base plugin. Set
  `powercontext.includeDocuments: false` on installations that only provide built-in artifact families.
- `powercontext.memoryScopeId`, `powercontext.memoryTokenEnv`: the Scope pc-mate
  keeps its own memory in and the Principal that may contribute to it. Both are
  optional; when empty they reuse `scopeId` and `tokenEnv`, and that Principal
  then needs `scope.contribute` on the Scope.
- `proposal.enabled`: kept so an existing settings file still loads. The supervisor replaced
  the proposal stage, so this switch no longer has an effect; `operator.enabled` is the switch
  that stops the work before the write stage.
- `operator.enabled`: when true an accepted task is implemented in its own Git
  worktree instead of stopping at the read-only stage. `operator.branchPrefix` names
  the branch (`pc-mate/` by default) and `git.baseBranch` the commit the
  worktree branches from; `null` uses the checkout's current HEAD.
  `operator.push` (on by default) pushes the branch to `git.remote` before the
  worktree and the local branch are removed. A re-check of a work item that was
  pushed before branches from that work item's remote head, so its next push is
  a fast-forward.
- `supervisor.enabled`: when false nothing is assessed on its own.
  `supervisor.batchWindowSeconds` (45 by default) is the quiet period before
  one conversation's queued messages are assessed together.

### Who may start work

A non-empty `allowed` list limits intake to those accounts, except that
`feishu.allGroupMembers` admits mentions from unlisted group members for
answer-only work in `response` mode. An empty list disables the channel's sender
filter, and `triage.allowCommunity` controls other eligible unlisted traffic.
A listed Feishu sender who addresses the bot can make an explicit request.
An addressed message from a member of a group in `feishu.taskChats` is also an
explicit request in that group. Approvers remain the people in
`feishu.maintainers`.
GitHub reports and other eligible requests are inferred. Inferred requests can
receive replies in `response` mode and can start implementation in `auto` mode.

`maintainers` grants permission to resolve a case and, on Feishu, approve a
public write. With a non-empty Feishu allowlist, include maintainers who need
to send approval commands in `feishu.allowed` as well.

With `github.issueAutoCreate` on, a group member can mention the bot and send
the following command. The supplied title and body are published as written;
this command alone does not start implementation.

```text
创建 issue
标题：登录失败
内容：登录后页面显示错误，请检查登录流程。
```

The title is limited to 120 characters and the body to 12,000. An identical
title and body submitted through this path reuse the stored result, but this is
not semantic duplicate detection against existing GitHub issues. If the network
result is unknown or the process stops during a send, pc-mate does not retry;
check GitHub before submitting again. A definite failure can be retried by
sending a new request.

With `github.issueAutoTrack` also on, a group member can instead mention the bot
and describe a bug fix or feature to implement in ordinary language. Triage
answers questions, asks for missing requirements, and accepts a concrete task
for implementation. An accepted task creates its issue once per work item,
then implements and opens a linked PR. An off-topic Feishu message gets a
polite reply. A topic follow-up without a mention remains read-only; mention
the bot in a selected task group to start implementation. A duplicate, declined,
or insufficiently specified request does not create an issue or PR.

To implement an existing issue rather than create one, mention the bot and
explicitly ask it to implement the issue, providing its full GitHub issue URL,
`owner/repository#number`, or `#number` in that same message. The issue must be
open in the configured repository. A link on its own still asks for clarification;
multiple or unavailable issue targets require a new, unambiguous request.

`pc-mate worktree list` shows every case worktree, and
`pc-mate worktree remove <case-id>` removes one after saving whatever only it
holds. The local branch survives unless `--delete-branch` is given.

`doctor` checks the configured binaries, the GitHub App credentials when
`writeMode: approved`, the Feishu CLI and writable state.

### The pull request and the review loop

A finished implementation ends at a pushed branch by default. With
`github.pullRequest.enabled` on and `github.pullRequest.submitter` named, it
ends at a pull request instead:

- The branch was pushed before its worktree went away, so the pull request is
  one API call. The head names the account the branch lives under when that is
  another account than the repository's, so a branch pushed to a fork opens a
  pull request from that fork.
- GitHub takes the pull request author from the credential the API call is made
  with, so the submitter needs a credential of its own to be the author.
  `github.pullRequest.submitterTokenEnv` is the name of the environment
  variable that holds that token, not the token itself. Leave it empty to use
  the GitHub App installation token: then the pull request is the App bot's,
  `submitter` has to be `github.botLogin`, and the installation needs
  `pull_requests: write`.
- To open the pull request as a GitHub user instead, set `submitter` to that
  login and point `submitterTokenEnv` at an environment variable that holds the
  user's token with permission to create pull requests on the target
  repository. pc-mate reads the token from its own environment and uses it for
  PR metadata, review and inline-comment reads, including with `writeMode: off`,
  and for the issue list the poller reads. An anonymous read is limited to 60
  requests an hour, which one poll every minute reaches on its own.
  Settings validation requires a non-empty value when this variable is named,
  and it is checked at startup even when `github.pullRequest.enabled` is off,
  because the same credential reads the issues. When the PR is opened as the
  App bot, those reads use the installation token.
  GitHub.com generally allows 5,000 REST requests per hour for an authenticated
  user, shared with that user's other API clients. When a response gives a
  reset time or retry delay, polling honors it. Git authenticates the branch
  push separately.
- The poller revalidates the open-issue list with its `ETag`; an unchanged list
  answers `304` and costs no comment reads. A first-seen issue is assessed from
  its body when no human comment produced a trigger, so an issue whose only
  comments are a welcome or CLA bot is not skipped. One issue whose comment
  page cannot be read keeps its cursor and is retried next round; the other
  issues still go through. Cursors of issues that are no longer open are
  dropped.
- Set `github.pullRequest.reviewers` to a YAML list of GitHub logins, for
  example `[alice, bob]`. Each account must differ from the submitter.
  Existing `reviewer: alice` settings load as a one-account list. pc-mate
  uses the PR credential to send invitations with
  `POST /pulls/{n}/requested_reviewers`.
- Every `github.pullRequest.reviewPollSeconds`, pc-mate reads submitted reviews
  on the current PR commit from anyone other than the PR author. It collects
  the body of an effective `CHANGES_REQUESTED` review and the inline comments
  on effective `CHANGES_REQUESTED` and `COMMENTED` reviews, including those
  from outside the invitation list. A later approval or dismissal supersedes
  that reviewer's earlier feedback. The next successful poll drops findings
  that are no longer active, even when the PR head stays the same. pc-mate
  checks GitHub's review-thread resolution state and skips comments and replies
  on resolved threads. A separate review body still follows its review state.
- A background read-only agent checks feedback from outside the invitation
  list against the reviewed commit and the original task. Verified findings
  can start implementation within the existing work item's authority and
  round budget. When the reviewed commit is missing locally, pc-mate fetches
  the PR branch from `git.remote` and verifies the exact reviewed SHA.
  Each PR has at most **three** community-verification attempts, including
  failed attempts. The budget survives restarts and pushes. pc-mate reuses
  results for the same commit and feedback, including empty results. It waits
  for a human answer before spending another attempt and skips verification
  when the work item cannot write or has used all its implementation rounds.
  When automatic verification is unavailable, the supervisor can still apply
  the review decision based on the other reviews. An approval notice points
  back to unverified feedback on GitHub.
  Each configured account must approve the current commit. An approval counts
  only when its account is on the invitation list: with an empty list pc-mate
  skips invitations and keeps polling, because no account was asked for a
  verdict. Inline comments attached to an invited approval are relayed as
  advice with the approval notice; comments from outside the list still go
  through community verification.
- Another implementation round uses the same branch. A new push to an active
  or previously approved PR invites the configured reviewers again. This
  includes commits pushed by a scheduled `followupAfterSeconds` run.
  A failed or no-change run can retry within `github.pullRequest.maxReviewRounds`.
  Polling ends on approval, closure,
  merge, exhaustion of the round budget, or the 24-hour review deadline.
- The pull request is not a pending action. Comments and ordinary issue writes
  wait for a maintainer in `feishu.approvalChat`; an opt-in direct issue command
  and a pull request do not wait for individual approval.

## Testing and troubleshooting

### Automated gates

Run these from `pc-mate/`. They are the same commands the hosted
`pc-mate-validation / check` job runs on Linux with Rust `1.95.0`:

```bash
cargo fmt --all --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cargo build --locked
```

The workflow is `.github/workflows/pc-mate.yml`. `cargo test --locked` builds
every target under `pc-mate/tests/`, so adding a test file needs no workflow
change.

A green job means these held on that runner:

- `tests/settings_example.rs` parses `settings.example.yaml` with the real
  `Settings` type. An unknown key, a removed field or a mode spelling that
  exists only in the docs fails before a user copies the example.
- `tests/command_smoke.rs` runs the built binary: `init` writes
  `settings.yaml`, `state.db`, the readable records and the schema, and
  `status --json` reports empty collections instead of failing.
- Unit tests cover message parsing and dedupe, parsing the configured intents
  (including a fenced verdict), authority and mode gating, single delivery
  from the mailbox, the outcome-file parser, and worktree
  create/commit/patch/push/remove against throwaway local repositories.

They do not cover a real Feishu group, a real model, a real PowerContext
Server, a real GitHub App token or a push to a real remote. Those stay manual,
and the rest of this section is the playbook.

On Windows the tests that talk to a local HTTP server fail in a restricted
network: they cannot open their loopback listener (`os error 10060`) because
the host blocks a connection to a port the process itself just bound. This
checkout reports 282 of 296 library tests passing on Windows, with these
fourteen failing:

```text
channels::github::tests::a_new_issue_whose_only_comment_is_a_bots_is_triaged_from_its_body
channels::github::tests::a_read_that_lost_its_connection_is_tried_again
channels::github::tests::advisory_notes_come_from_invited_approvers_only
channels::github::tests::an_unchanged_issue_list_is_a_conditional_read
channels::github::tests::automatic_approval_requires_every_invited_account
channels::github::tests::current_approval_discards_superseded_findings_and_keeps_advisory_comments
channels::github::tests::feedback_from_uninvited_reviewers_is_returned_for_verification
channels::github::tests::issue_polling_reads_with_the_submitter_token
channels::github::tests::one_issues_unreadable_comments_do_not_cost_the_others_their_round
channels::github::tests::polling_a_changed_issue_keeps_unseen_human_comments_across_pages
channels::github::tests::public_pr_polling_uses_the_submitter_token_with_issue_writes_off
channels::github::tests::resolved_inline_threads_do_not_block_approval
powercontext::tests::a_probe_names_a_refused_credential
site::tests::a_site_that_failed_is_not_fetched_again_during_the_backoff
```

The seven that also exist on the base commit `bb7cedf2d` fail there the same
way, so they are the host and not this branch; the rest are new tests of the
same kind. Run the suite on Linux, allow loopback for the test process, or
accept the known failures; do not weaken the tests to make a Windows run
green. On Linux the same head reports the full library suite, 6 CLI tests and
the example-settings test, all passing. The Linux CI job is the authoritative
gate.

### Manual end-to-end test

Test against a disposable repository, never against the repository being
maintained. The sandbox has three parts: a normal checkout, a bare remote the
push can reach, and a state directory outside both.

```bash
mkdir -p ~/pc-mate-sandbox && cd ~/pc-mate-sandbox
git init repo
git -C repo config user.email mate@example.com
git -C repo config user.name "pc-mate test"
printf '# sandbox\n' > repo/README.md
git -C repo add README.md
git -C repo commit -m "test: seed sandbox"
git init --bare remote.git
git -C repo remote add origin ../remote.git
git -C repo push -u origin HEAD
```

Use a test-only settings file. The important parts are the absolute paths, the
reply mode, one listed tester, and a short quiet window:

```yaml
stateDir: /home/you/pc-mate-sandbox/state
checkout: /home/you/pc-mate-sandbox/repo

agent:
  kind: codex
  # Windows only: without this every exec_command is rejected.
  extraArgs: ["-c", 'windows.sandbox="unelevated"']

triage:
  mode: response

feishu:
  enabled: true
  chats:
    - chatId: oc_xxxxxxxxxxxxxxxx
      name: sandbox
  allowed: [ou_xxxxxxxxxxxxxxxx]     # restrict Feishu intake to this tester
  maintainers: [ou_xxxxxxxxxxxxxxxx]
  botName: ClawBot

powercontext:
  enabled: true
  baseUrl: http://127.0.0.1:8000
  scopeId: pc_xxxxxxxxxxxxxxxx
  tokenEnv: POWERCONTEXT_TOKEN

operator:
  enabled: true
  push: true

supervisor:
  enabled: true
  batchWindowSeconds: 10             # test speed only; the default is 45

git:
  remote: origin
```

Set `powercontext.enabled: false` to exercise the keynotes fallback without a
Server. Bind `lark-cli` to the app first and confirm the bot identity:

```bash
lark-cli auth status              # identities.bot.status must be "ready"
export LARK_APP_ID=...
export LARK_APP_SECRET=...
```

`pc-mate` starts `lark-cli event consume im.message.receive_v1 --as bot` and
sends replies as the bot. It passes only `LARK_*` and `FEISHU_*` from the
environment to the CLI, so the app credentials are the only Feishu secrets it
needs. Do not run `auth login` for the bot.

Start one poller and watch it:

```bash
./target/release/pc-mate doctor --settings ~/pc-mate-sandbox/settings.yaml
./target/release/pc-mate poll --settings ~/pc-mate-sandbox/settings.yaml
```

The binary holds `stateDir/poll.lock` for its whole lifetime, so exactly one
poller may run. Stop the previous one before starting a new build.

Send the matrix below from the listed tester. In `response` mode a message
that names the bot is an explicit request and may reach the write stage; a
message that does not name it is inferred and is only answered.

| Intent | Message | Expected result |
| --- | --- | --- |
| `question` | `@ClawBot how does the retry path work?` | A prose answer in the group. No worktree and no branch. |
| `bug_report` | `@ClawBot the parser rejects a fenced verdict` | A read-only answer, then a worktree write, one commit on the case branch, a saved patch, a push, and cleanup. |
| `feature_request` | `@ClawBot add a --dry-run flag to the poll command` | Same write path as a bug report. |
| `other` | `@ClawBot thanks, that helps` | No reply at all: the intent is noise, the decision is `ignore` and the message stays unanswered. No work item. |
| burst | Two messages about one problem, less than `batchWindowSeconds` apart | One assessment and one reply. `supervisor/threads/` has one entry for the person in the chat. |
| follow-up | An outcome with `followupAfterSeconds: 60` | A new delegation about a minute later; the branch is based on the pushed head. |

A person who writes into the group without naming the bot is inferred, not
addressed: the request is answered but it never reaches the write stage. The
same holds for the answer to a question the bot asked — the answer has to name
the bot again, or the bot cannot tell it apart from the rest of the group
traffic.

A message that arrives after the work item of that conversation ended is a new
request: the finished work item is not resumed, so the message is assessed on
its own and gets its own work item, branch and answer. Only a work item that
asked a question waits for the next message.

After each run, inspect the same evidence the controller used:

```bash
./target/release/pc-mate status --json
./target/release/pc-mate logs
./target/release/pc-mate logs <work-item-id> --tail 40
./target/release/pc-mate worktree list

git -C ~/pc-mate-sandbox/repo status --porcelain
git -C ~/pc-mate-sandbox/repo branch --list 'pc-mate/*'
git --git-dir ~/pc-mate-sandbox/remote.git log --oneline
ls ~/pc-mate-sandbox/state/cases/<case-id>/worktree.patch
```

The write path is complete when all of these are true:

- `worktree list` is empty and the local `pc-mate/*` branch is gone.
- The checkout's `git status --porcelain` is empty; the agent never wrote
  there.
- The bare remote has the case branch and its commits.
- `worktree.patch` exists under the case directory.
- `logs/main.log` and the work item log show one commit, one push and one
  cleanup, in that order.

The write stage reports with `.pc-mate/outcome.json` in its worktree. The
minimum object is:

```json
{
  "summary": "Added the flag and a test.",
  "state": "ready",
  "changedFiles": ["src/main.rs"],
  "verification": "cargo test --locked: 12 passed",
  "followupAfterSeconds": 0
}
```

A fenced JSON block is accepted. If the file is missing or malformed, the
controller falls back to the run's last prose paragraph, so the structured
fields — `changedFiles`, `question`, `lesson`, `followupAfterSeconds` — are
lost even though the commit may still happen. Check the work item log for
`implementation agent` lines before trusting a report.

### Pitfalls and how to avoid them

- **The agent says it can read the web but not the repository (Windows).**
  The Codex CLI is running under the managed sandbox with approval `never`.
  Add `-c 'windows.sandbox="unelevated"'` to `agent.extraArgs`. This applies to
  both the read-only and the write stage.
- **A run exits with "This thread is configured to ask a human for approval".**
  The runner passes `--ignore-user-config` so an MCP server cannot escape the
  sandbox, and that also drops the user's `approval_policy`. The runner now
  passes `-c approval_policy="never"` itself; keep that override and never
  replace it with a policy that asks, because a non-interactive `codex exec`
  rejects the request and aborts the turn. The work item log shows the shape:
  `implementation agent exit=Some(1)` followed by "no .pc-mate/outcome.json was
  written; the agent's last words were used as the report".
- **`triage.mode: reply` does not parse.** The public values are `observe`,
  `response` and `auto`. `reply` was an internal name in an older build; use
  `response` and confirm with `pc-mate triage` or `status --json`.
- **A listed person gets an answer but no branch.** In `response` mode an
  inferred request is only answered. To reach the write stage the tester must
  address the bot (`@ClawBot ...`), `operator.enabled` must be true, and the
  message must be a bug or feature request.
- **The bot ignores a group message.** Check four things in order: the chat is
  in `feishu.chats`; the sender is in `feishu.allowed` (a non-empty list drops
  everyone else); the event arrived (`state/supervisor/triggers/` and
  `logs/main.log`); and the mention is recognizable — a structured bot mention,
  or an exact `@<feishu.botName>` when the transport flattened `mentions`.
  `@ClawBotHelper` is not a mention of `ClawBot`.
- **Every message in a group becomes its own conversation.** This was a defect
  in an earlier build. On the current head the conversation is the person in
  the chat, so a burst produces one thread and one assessment. Verify with
  `state/supervisor/threads/` rather than the visible chat alone.
- **The same reply is sent again and again.** This was a mailbox defect in an
  earlier build: every round re-sent the whole history. The current head marks
  a response delivered once. If it recurs, keep `state/supervisor/mailbox/` and
  the matching `logs/main.log` before restarting, because a restart can hide
  the evidence.
- **Triage takes two to three minutes and later messages seem ignored.** The
  assessment now runs off the receive loop, so intake and typed commands keep
  working while one burst is assessed. If several bursts are due, they queue;
  `supervisor.maxConcurrentAssessments` controls how many run at once. Watch
  `supervisor:` and `delegation … finished` lines in `logs/main.log`.
- **A triage answers "unavailable" instead of answering.** The read-only run
  ran out of its budget, so the model produced nothing to parse. The log
  names it as `the triage agent produced no verdict: … timed out; timeout=Ns`.
  Raise `agent.readOnlyTimeoutSeconds` for a slower model or a bigger issue.
  The verdict that reaches the requester in this case is `unavailable`, not an
  answer, so a run of them is a budget problem and not a classifier problem.
- **`doctor` rejects the example file.** `checkout` is
  `/absolute/path/to/powercontext` in the example and must exist.
  `Settings::load` validates it, and the CI test therefore parses the example
  directly instead of loading it.
- **"another poller is running" or events stop after a restart.** A previous
  process still holds `stateDir/poll.lock`. Stop it first; the lock is held for
  the process lifetime, not per round.
- **The push fails and the worktree remains.** That is the designed order:
  patch, push, remove worktree, delete branch. Nothing is deleted after a
  failed push. Fix the remote name or credentials in the daemon's environment,
  then run `worktree remove <case-id>`. If the work item already finished, the
  next startup retries the whole cleanup; a live work item retries on its next
  run. A local bare remote avoids credential setup entirely.
- **A process was killed and a work item still says it is running.** The
  operator's queue lives in memory, so startup rebuilds it: a delegation that
  was running is ended as `host_restarted`, its untaken inputs stay queued, and
  a replacement delegation starts against the same worktree. A delegation that
  was still pending is queued again. Look for `recovery:` in `logs/main.log`
  and for `was running when the process stopped` in the work item log.
- **A killed process left a worktree behind.** On startup, a worktree whose
  work item has ended goes through the normal cleanup order (save the patch,
  push when `operator.push` is on, remove the worktree, delete the branch). A
  worktree with no work item belongs to `pc-mate run --write` and is reported
  and left in place; remove it with `pc-mate worktree remove <case-id>`. A
  worktree of a live work item is kept, because the restarted delegation
  continues in it.
- **PowerContext memory writes fail with 503.** Check the Server's provider
  quota: a chat call can return 402 and an embedding call 1008 when the
  subscription is exhausted. The run can still finish, but the lesson is not
  recorded. Top up and repeat the run if the memory write is part of the test.
- **The model returns prose where JSON was requested.** The controller keeps
  the prose and loses the structured fields. Ask for the outcome file
  explicitly in the task, keep the change small, and inspect the work item log
  after the first run rather than assuming `changedFiles` or `followup` were
  read.
- **A Feishu reply looks wrong although the raw text is right.** Feishu renders
  Markdown, and `_` starts italics, so `bug_report` can lose its underscore on
  screen. Read the raw response in `state/supervisor/mailbox/` or wrap
  identifiers in backticks in the reply.
- **`lark-cli` diagnostics are missing.** They are emitted with the
  `pc_mate::feishu` tracing target. Run the daemon with
  `RUST_LOG=pc_mate::feishu=debug` to see non-JSON event lines and stderr from
  the event consumer.
- **An agent run times out but its children keep running.** On Unix every run
  is its own process group; a timeout, or a direct child that exits while a
  descendant still holds the pipes, terminates the group. Windows uses
  `taskkill /T`; the process-tree guarantee is weaker there and is a known
  follow-up.
- **An agent prints a very large stream.** At most the last 8 MiB of each
  stream is kept, because the final result line is at the end. Forward the
  agent's log elsewhere if the full stream is needed for debugging.
- **SIGTERM stops the daemon.** `poll` handles it like Ctrl-C: it stops taking
  events, closes the Feishu stream and writes `stopped: shutdown signal
  received` to `logs/main.log`. A service manager should still allow the
  configured agent timeout for in-flight work.
- **`status` reports a lifecycle state, not the raw field.** `workItemStates`
  derives `triaged`, `proposed`, `implemented`, `failed` or `ended` from the
  work item's reports and delegations, so old records also show their real
  state.
- **`doctor` fails on `websiteUrls: []`.** It no longer does: an empty list is
  reported as `site disabled`. When PowerContext is enabled, `doctor` now also
  calls `/health/ready`, then performs one authenticated, one-result Memory
  search through every configured credential and scope. It fails with the URL
  and status when the Server is unreachable, and with the refusing credential
  when the public readiness endpoint is healthy but the token has no Scope read
  access.
- **A GitHub read returns 403 "API rate limit exceeded".** An unauthenticated
  read is limited to 60 requests an hour, and one poll every minute reaches
  that on its own. Name `github.pullRequest.submitterTokenEnv` and export the
  token in the daemon's environment; the same credential then reads the
  issues, the pull request and its reviews.
- **A read fails with "tls handshake eof" or "unexpected EOF".** On Windows
  the process has to reach api.github.com through the local proxy, so the
  daemon's environment needs `HTTP_PROXY` and `HTTPS_PROXY`
  (`http://127.0.0.1:7891` for Clash Verge). `git` may work without them
  because it reads the proxy from the git configuration, while the Rust HTTP
  client does not. A read that fails in the connection is tried again inside
  the same poll, so a tunnel that was closed on the way costs one attempt
  instead of one whole poll.
- **`-c 'http_headers={...}'` is rejected with "invalid type: string, expected
  a map".** The Codex CLI reads these as TOML, so an inline table uses `=`
  and not the JSON `:`:
  `-c 'model_providers.magpie.http_headers={x-openai-actor-authorization="magpie"}'`.
- **The review loop keeps running although the reviewer approved.** A
  GitHub Actions workflow cannot approve a pull request: the API answers
  `422 "GitHub Actions is not permitted to approve pull requests."`, so the
  pull request keeps its `CHANGES_REQUESTED` state and pc-mate keeps
  re-checking it until the round budget or the 24-hour deadline is used up.
  A reviewer account that is allowed to approve is needed to close the loop.

### CI coverage and manual-only checks

| Check | CI | Manual |
| --- | --- | --- |
| Format, clippy, build, unit and CLI tests | Yes | — |
| `settings.example.yaml` matches `Settings` | Yes | — |
| Worktree, patch and push against a local bare remote | Yes | — |
| Real Feishu event and reply | No | Yes |
| Real model run and PowerContext memory | No | Yes |
| Real GitHub App token, pending action and approval | No | Yes |
| Windows Codex sandbox and firewall behavior | No | Yes |

### Known limitations

- A process death is repaired on the next start, not by a watchdog: until a
  pc-mate process starts again, the worktree and the `running` delegation stay
  as they were.
- Windows does not have Unix process groups. A timed-out descendant tree is
  terminated with `taskkill /T`, but a descendant that survives the direct
  child and holds a pipe is only bounded by the one-second pipe drain.
- The default assessment and run concurrency is `1`, which keeps behaviour
  deterministic for small installations. Raise the caps only after checking the
  provider's rate and concurrency limits.
- The M2 GitHub write path and the approval chat are not exercised by CI. See
  [`docs/rfc-conformance.md`](docs/rfc-conformance.md) for the remaining gaps.
- An approval that a GitHub Actions workflow wants to give is refused by
  GitHub, so the review loop of a workflow-driven pull request ends on the
  round budget rather than on an approval.
