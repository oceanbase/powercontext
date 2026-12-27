// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};
use chrono::Utc;
use clap::{Args, Parser, Subcommand, ValueEnum};
use serde::Serialize;

use crate::agent_cli::check_binary;
use crate::app::App;
use crate::channels::GithubSource;
use crate::config::Settings;
use crate::domain::{short_hash, InboundEvent, IntentMode};
use crate::kernel::contracts::Storage as _;
use crate::keynotes::KeynotesManager;
use crate::runtime_state::StateStore;

#[derive(Parser, Debug)]
#[command(
    name = "pc-mate",
    version,
    about = "Always-on maintainer agent: triage, follow-ups and pull requests"
)]
struct Cli {
    #[arg(long, global = true, default_value = "settings.yaml")]
    settings: PathBuf,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand, Debug)]
enum Command {
    /// Create settings.yaml and the state directory.
    Init {
        #[arg(default_value = ".")]
        directory: PathBuf,
        #[arg(long)]
        force: bool,
    },
    /// Check configuration, credentials, binaries, and writable state.
    Doctor {
        #[arg(long)]
        json: bool,
    },
    /// Show work_items, triage records, keynotes, and poll state.
    Status {
        #[arg(long)]
        json: bool,
    },
    /// Triage a message without waiting for a source event.
    Triage(TriageArgs),
    /// Poll sources once or run continuously.
    Poll {
        #[arg(long)]
        once: bool,
    },
    /// Read or prune keynotes.
    Keynotes {
        #[command(subcommand)]
        command: KeynotesCommand,
    },
    /// Inspect or remove the per-case Git worktrees of the implementation stage.
    Worktree {
        #[command(subcommand)]
        command: WorktreeCommand,
    },
    /// Show the main log or one work_item log.
    Logs {
        work_item: Option<String>,
        #[arg(long, default_value_t = 80)]
        tail: usize,
    },
    /// Run the configured agent by hand.
    ///
    /// A read-only run stays in the checkout. A run with `--write` gets its own worktree, like the
    /// implementation stage does, so no agent writes to the shared checkout.
    Run {
        #[arg(short = 'p', long)]
        prompt: String,
        /// Allow the agent to write. Off by default; the write happens in a worktree.
        #[arg(long)]
        write: bool,
    },
}

#[derive(Args, Debug)]
struct TriageArgs {
    #[arg(long)]
    text: String,
    #[arg(long, default_value = "github")]
    source: String,
    #[arg(long, default_value = "manual")]
    actor: String,
    #[arg(long, default_value_t = 1)]
    number: u64,
    /// The mode the dry run is recorded under. The dry run classifies the message and stops; it
    /// never implements anything.
    #[arg(long, value_enum, default_value_t = ManualMode::Response)]
    mode: ManualMode,
    #[arg(long)]
    json: bool,
}

#[derive(Debug, Clone, Copy, ValueEnum)]
enum ManualMode {
    Observe,
    Response,
    Auto,
}

impl From<ManualMode> for IntentMode {
    fn from(value: ManualMode) -> Self {
        match value {
            ManualMode::Observe => IntentMode::Observe,
            ManualMode::Response => IntentMode::Response,
            ManualMode::Auto => IntentMode::Auto,
        }
    }
}

#[derive(Subcommand, Debug)]
enum WorktreeCommand {
    /// List the case worktrees and where they live.
    List {
        #[arg(long)]
        json: bool,
    },
    /// Remove a case worktree after saving whatever only it holds.
    Remove {
        /// The case id, for example CASE-1a2b3c4d5e6f.
        case_id: String,
        /// Also delete the local branch. Its commits are lost with it.
        #[arg(long)]
        delete_branch: bool,
    },
}

#[derive(Subcommand, Debug)]
enum KeynotesCommand {
    Stats {
        #[arg(long)]
        json: bool,
    },
    Add {
        #[arg(long)]
        rule: String,
        #[arg(long, default_value = "")]
        why: String,
        #[arg(long, default_value = "")]
        evidence: String,
        #[arg(long, default_value = "")]
        section: String,
    },
    Prune {
        #[arg(long)]
        dry_run: bool,
    },
}

#[derive(Debug, Serialize)]
struct Check {
    name: String,
    ok: bool,
    detail: String,
}

#[derive(Debug, Serialize)]
struct DoctorReport {
    ok: bool,
    checks: Vec<Check>,
}

pub fn run() -> Result<()> {
    init_tracing();
    let cli = Cli::parse();
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .context("build Tokio runtime")?;
    runtime.block_on(dispatch(cli))
}

/// Send `tracing` events to stderr.
///
/// `lark-cli` writes its diagnostics to stderr, and those lines are logged with the
/// `pc_mate::feishu` target. Without a subscriber they were dropped. `RUST_LOG` selects the
/// level, for example `RUST_LOG=pc_mate::feishu=debug`.
fn init_tracing() {
    use tracing_subscriber::EnvFilter;

    let filter =
        EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("pc_mate=info"));
    let _ = tracing_subscriber::fmt()
        .with_env_filter(filter)
        .with_writer(std::io::stderr)
        .try_init();
}

async fn dispatch(cli: Cli) -> Result<()> {
    match cli.command {
        Command::Init { directory, force } => init(&cli.settings, &directory, force),
        Command::Doctor { json } => doctor(&cli.settings, json).await,
        Command::Status { json } => status(&cli.settings, json),
        Command::Triage(args) => triage(&cli.settings, args).await,
        Command::Poll { once } => {
            let mut app = load_app(&cli.settings)?;
            if once {
                let summary = app.poll_once().await?;
                println!("{}", serde_json::to_string_pretty(&summary)?);
            } else {
                app.run_forever().await?;
            }
            Ok(())
        }
        Command::Keynotes { command } => keynotes(&cli.settings, command),
        Command::Worktree { command } => worktree(&cli.settings, command).await,
        Command::Logs { work_item, tail } => logs(&cli.settings, work_item.as_deref(), tail),
        Command::Run { prompt, write } => {
            let app = load_app(&cli.settings)?;
            if write {
                let (output, record) = app.run_agent_in_worktree(&prompt).await?;
                println!("{output}");
                eprintln!("worktree: {}", record.directory.display());
                eprintln!("branch: {}", record.branch);
                eprintln!(
                    "remove it with `pc-mate worktree remove {}`",
                    record.case_id
                );
            } else {
                let output = app.run_agent(&prompt).await?;
                println!("{output}");
            }
            Ok(())
        }
    }
}

fn init(settings_path: &Path, directory: &Path, force: bool) -> Result<()> {
    let directory = std::fs::canonicalize(directory)
        .with_context(|| format!("resolve init directory {}", directory.display()))?;
    let target = if settings_path == Path::new("settings.yaml") {
        directory.join("settings.yaml")
    } else if settings_path.is_absolute() {
        settings_path.to_path_buf()
    } else {
        directory.join(settings_path)
    };
    if target.exists() && !force {
        bail!(
            "{} already exists; use --force to replace it",
            target.display()
        );
    }
    let state_dir = directory.join(".pc-mate");
    let template = crate::config::template(&directory, &state_dir);
    if let Some(parent) = target.parent() {
        std::fs::create_dir_all(parent)?;
    }
    std::fs::write(&target, template).with_context(|| format!("write {}", target.display()))?;
    StateStore::open(&state_dir)?;
    // Apply the schema now rather than on the first poll: a zero-byte `state.db` looks like a
    // database and answers no query, which is worse than not existing.
    crate::store::Store::open(&state_dir.join("state.db"))?;
    let keynotes = state_dir.join("keynotes.md");
    if !keynotes.exists() {
        std::fs::write(
            &keynotes,
            "# Keynotes\n\nOperational rules learned from this repository's work.\n",
        )?;
    }
    println!("created {}", target.display());
    println!("state: {}", state_dir.display());
    Ok(())
}

async fn doctor(settings_path: &Path, json: bool) -> Result<()> {
    let settings = Settings::load(settings_path)?;
    let env = settings.agent.environment();
    let mut checks = Vec::new();
    checks.push(Check {
        name: "checkout".into(),
        ok: settings.checkout.is_dir(),
        detail: settings.checkout.display().to_string(),
    });
    // The implementation stage needs a Git work tree. Without one the failure would surface as a
    // failed run per task instead of a setup error the operator can see.
    let git_output = std::process::Command::new("git")
        .arg("-C")
        .arg(&settings.checkout)
        .args(["rev-parse", "--is-inside-work-tree"])
        .output();
    let git_ok = git_output
        .as_ref()
        .map(|output| output.status.success())
        .unwrap_or(false);
    checks.push(Check {
        name: "git-worktree".into(),
        ok: git_ok || !settings.operator.enabled,
        detail: if !settings.operator.enabled {
            "disabled".to_string()
        } else if git_ok {
            "the checkout can host case worktrees".to_string()
        } else {
            format!(
                "{} is not inside a git work tree",
                settings.checkout.display()
            )
        },
    });
    let state_ok =
        std::fs::create_dir_all(settings.state_path()).is_ok() && settings.state_path().is_dir();
    checks.push(Check {
        name: "stateDir".into(),
        ok: state_ok,
        detail: settings.state_path().display().to_string(),
    });
    let program = settings.agent.program();
    let agent_ok = check_binary(&program, &env).await;
    checks.push(Check {
        name: format!("agent:{}", settings.agent.kind.as_str()),
        ok: agent_ok,
        detail: program,
    });
    if settings.github.enabled {
        match GithubSource::from_settings(&settings).own_login().await {
            Ok(login) => checks.push(Check {
                name: "github".into(),
                ok: true,
                detail: format!("authenticated as {login}"),
            }),
            Err(error) => checks.push(Check {
                name: "github".into(),
                ok: false,
                detail: format!("{error:#}"),
            }),
        }
    } else {
        checks.push(Check {
            name: "github".into(),
            ok: true,
            detail: "disabled".into(),
        });
    }
    if settings.feishu.enabled {
        let cli_ok = check_binary(&settings.feishu.cli, &env).await;
        checks.push(Check {
            name: "feishu".into(),
            ok: cli_ok,
            detail: format!("{} event consume", settings.feishu.cli),
        });
        if settings.feishu.bot_id.trim().is_empty() && settings.feishu.app_id.trim().is_empty() {
            checks.push(Check {
                name: "feishu-bot-id".into(),
                ok: false,
                detail: "set botId or appId so group mentions and self-messages are identified"
                    .into(),
            });
        }
    } else {
        checks.push(Check {
            name: "feishu".into(),
            ok: true,
            detail: "disabled".into(),
        });
    }
    if settings.powercontext.enabled {
        match crate::powercontext::PowerContextClient::from_settings(&settings) {
            Ok(client) => match client.probe().await {
                Ok(()) => checks.push(Check {
                    name: "powercontext".into(),
                    ok: true,
                    detail: format!(
                        "{} -> {} (ready)",
                        settings.powercontext.base_url, settings.powercontext.scope_id
                    ),
                }),
                Err(error) => checks.push(Check {
                    name: "powercontext".into(),
                    ok: false,
                    detail: format!(
                        "{} -> {}: {error:#}",
                        settings.powercontext.base_url, settings.powercontext.scope_id
                    ),
                }),
            },
            Err(error) => checks.push(Check {
                name: "powercontext".into(),
                ok: false,
                detail: format!("{error:#}"),
            }),
        }
    } else {
        checks.push(Check {
            name: "powercontext".into(),
            ok: true,
            detail: "disabled".into(),
        });
    }
    let site_detail = if settings.triage.website_urls.is_empty() {
        "disabled (no websiteUrls)".to_string()
    } else {
        settings.triage.website_urls.join(", ")
    };
    checks.push(Check {
        name: "site".into(),
        ok: true,
        detail: site_detail,
    });
    checks.push(Check {
        name: "keynotes".into(),
        ok: settings.keynotes_path().parent().is_some(),
        detail: settings.keynotes_path().display().to_string(),
    });
    checks.push(Check {
        name: "promotion-target".into(),
        ok: settings.promote_path().parent().is_some(),
        detail: settings.promote_path().display().to_string(),
    });
    let report = DoctorReport {
        ok: checks.iter().all(|check| check.ok),
        checks,
    };
    if json {
        println!("{}", serde_json::to_string_pretty(&report)?);
    } else {
        for check in &report.checks {
            println!(
                "{} {:<18} {}",
                if check.ok { "OK  " } else { "FAIL" },
                check.name,
                check.detail
            );
        }
        println!(
            "\n{}",
            if report.ok {
                "doctor: ready"
            } else {
                "doctor: configuration is incomplete"
            }
        );
    }
    if !report.ok {
        bail!("doctor found failing checks");
    }
    Ok(())
}

fn status(settings_path: &Path, json: bool) -> Result<()> {
    let settings = Settings::load(settings_path)?;
    let state = StateStore::open(settings.state_path())?;
    let triage = state.list_triage()?;
    // The supervisor owns the work_items now; the older mirror under `stateDir/work_items` is no
    // longer written.
    let work_items = crate::supervisor::storage::FileStorage::new(&settings.state_path())
        .work_item_list()
        .context("read the supervisor's work items")?;
    let keynotes = KeynotesManager::from_settings(&settings).stats(Utc::now())?;
    let last_github = state.read_meta::<serde_json::Value>("github")?;
    let store = crate::store::Store::open(&settings.state_path().join("state.db"))?;
    let case_states = store.case_states()?;
    let action_states = store.action_states()?;
    let mut work_item_states = BTreeMap::<String, usize>::new();
    for work_item in &work_items {
        *work_item_states
            .entry(
                serde_json::to_value(work_item.lifecycle_state())?
                    .as_str()
                    .unwrap_or("unknown")
                    .to_string(),
            )
            .or_default() += 1;
    }
    let value = serde_json::json!({
        "settings": settings_path.display().to_string(),
        "stateDir": settings.state_path().display().to_string(),
        "triageRecords": triage.len(),
        "workItems": work_items.len(),
        "workItemStates": work_item_states,
        "cases": case_states,
        "pendingActions": action_states,
        "keynotes": keynotes,
        "lastGithubPoll": last_github,
    });
    if json {
        println!("{}", serde_json::to_string_pretty(&value)?);
    } else {
        println!("stateDir: {}", settings.state_path().display());
        println!("triage records: {}", triage.len());
        println!("work items: {}", work_items.len());
        for (state, count) in &work_item_states {
            println!("  {state}: {count}");
        }
        let cases: u64 = case_states.iter().map(|(_, count)| count).sum();
        println!("cases: {cases}");
        for (case_state, count) in &case_states {
            println!("  {case_state}: {count}");
        }
        let actions: u64 = action_states.iter().map(|(_, count)| count).sum();
        println!("pending actions: {actions}");
        for (action_state, count) in &action_states {
            println!("  {action_state}: {count}");
        }
        println!(
            "keynotes: {} entries, {}/{} lines{}",
            keynotes.entry_count,
            keynotes.total_lines,
            keynotes.max_lines,
            if keynotes.over_budget {
                " (over budget)"
            } else {
                ""
            }
        );
        if !keynotes.promotion_candidates.is_empty() {
            println!(
                "promotion candidates: {}",
                keynotes.promotion_candidates.join(" | ")
            );
        }
    }
    Ok(())
}

async fn triage(settings_path: &Path, args: TriageArgs) -> Result<()> {
    let mut settings = Settings::load(settings_path)?;
    settings.triage.mode = args.mode.into();
    // Synthetic manual messages must never create production cases or contact a real channel.
    settings.state_dir = settings.state_path().join("manual");
    settings.github.write_mode = crate::config::GithubWriteMode::Off;
    settings.feishu.enabled = false;
    let mut app = App::new(settings)?;
    let now = Utc::now();
    let trigger = if args.source.eq_ignore_ascii_case("github") {
        let repository = if app.settings().github.repository.contains('/') {
            app.settings().github.repository.clone()
        } else {
            "local/placeholder".to_string()
        };
        InboundEvent::github(
            &repository,
            args.number,
            "Manual triage",
            &args.text,
            &args.actor,
            now,
            None,
            &now.to_rfc3339(),
            None,
            Some(args.text.clone()),
        )
    } else if args.source.eq_ignore_ascii_case("feishu") {
        InboundEvent::feishu(
            "manual-chat",
            &format!(
                "manual-{}-{}",
                short_hash(&args.text),
                now.timestamp_millis()
            ),
            &args.actor,
            &args.text,
            now,
            true,
            true,
            None,
            None,
            None,
        )
    } else {
        bail!("--source must be github or feishu");
    };
    let outcome = app.execute_triage(trigger).await?;
    if args.json {
        println!("{}", serde_json::to_string_pretty(&outcome.triage)?);
    } else {
        println!("category: {}", outcome.triage.verdict.category.as_str());
        println!("decision: {}", outcome.triage.verdict.decision.as_str());
        println!("confidence: {:.2}", outcome.triage.verdict.confidence);
        println!("replied: {}", outcome.triage.replied);
        if let Some(work_item) = &outcome.triage.work_item_id {
            println!("work_item: {work_item}");
        }
        if !outcome.triage.verdict.analysis.trim().is_empty() {
            println!("\n{}", outcome.triage.verdict.analysis.trim());
        }
    }
    Ok(())
}

fn keynotes(settings_path: &Path, command: KeynotesCommand) -> Result<()> {
    let settings = Settings::load(settings_path)?;
    let manager = KeynotesManager::from_settings(&settings);
    match command {
        KeynotesCommand::Stats { json } => {
            let stats = manager.stats(Utc::now())?;
            if json {
                println!("{}", serde_json::to_string_pretty(&stats)?);
            } else {
                println!("path: {}", stats.path);
                println!("lines: {} / {}", stats.total_lines, stats.max_lines);
                println!("entries: {}", stats.entry_count);
                println!("promotion candidates: {}", stats.promotion_candidates.len());
                println!("stale candidates: {}", stats.stale_candidates.len());
            }
        }
        KeynotesCommand::Add {
            rule,
            why,
            evidence,
            section,
        } => {
            let result = manager.record(&rule, &why, &evidence, &section, None)?;
            println!("{}", serde_json::to_string_pretty(&result)?);
        }
        KeynotesCommand::Prune { dry_run } => {
            let report = manager.prune(dry_run, Utc::now())?;
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
    }
    Ok(())
}

async fn worktree(settings_path: &Path, command: WorktreeCommand) -> Result<()> {
    let settings = Settings::load(settings_path)?;
    match command {
        WorktreeCommand::List { json } => {
            let records = crate::worktree::list(&settings.state_path())?;
            if json {
                println!("{}", serde_json::to_string_pretty(&records)?);
            } else if records.is_empty() {
                println!("no worktrees");
            } else {
                for record in &records {
                    println!(
                        "{} branch={} dir={} present={}",
                        record.case_id,
                        record.branch,
                        record.directory.display(),
                        record.directory.is_dir()
                    );
                }
            }
        }
        WorktreeCommand::Remove {
            case_id,
            delete_branch,
        } => {
            let outcome = crate::worktree::remove(
                &settings.checkout,
                &settings.state_path(),
                &case_id,
                delete_branch,
            )
            .await?;
            println!("removed the worktree of {case_id}");
            if let Some(patch) = outcome.saved_uncommitted_patch {
                println!("saved uncommitted work: {}", patch.display());
            }
            if outcome.deleted_branch {
                println!("deleted the local branch");
            }
        }
    }
    Ok(())
}

fn logs(settings_path: &Path, work_item: Option<&str>, tail: usize) -> Result<()> {
    let settings = Settings::load(settings_path)?;
    let state = StateStore::open(settings.state_path())?;
    let path = match work_item {
        Some(work_item) => state.work_item_log_path(work_item),
        None => settings.state_path().join("logs").join("main.log"),
    };
    let text =
        std::fs::read_to_string(&path).with_context(|| format!("read {}", path.display()))?;
    let lines = text.lines().collect::<Vec<_>>();
    let start = lines.len().saturating_sub(tail.max(1));
    for line in &lines[start..] {
        println!("{line}");
    }
    Ok(())
}

fn load_app(settings_path: &Path) -> Result<App> {
    let settings = Settings::load(settings_path)?;
    App::new(settings)
}
