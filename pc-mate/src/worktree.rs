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

//! Per-case Git worktrees for the implementation stage.
//!
//! Triage and the read-only proposal run in the shared checkout. Once a task is accepted for
//! implementation, the controller gives it a worktree under `stateDir/work/<case>` and a branch off
//! the configured base. The agent runs with that directory as its cwd; it never receives the shared
//! checkout as a write target. The controller commits the resulting tree, saves a binary patch and
//! records the branch, base and head in `stateDir/cases/<case>/worktree.json`.
//!
//! The lifecycle of a worktree ends in one fixed order: what only the worktree holds
//! becomes a patch, the branch is pushed so the work is not lost with the directory, and then the
//! worktree and its local branch go away. A worktree is removed only when its recorded path is
//! inside the installation's own `stateDir/work` directory; the shared checkout is never a
//! cleanup target.

use std::collections::BTreeMap;
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

use crate::domain::short_hash;
use crate::runtime_state::{atomic_write, read_json};
use crate::util::{git_environment, run_command, slug, truncate_chars};

const GIT_TIMEOUT: Duration = Duration::from_secs(120);

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorktreeRecord {
    pub case_id: String,
    pub branch: String,
    pub directory: PathBuf,
    /// The commit the branch was cut from.
    pub base: String,
    /// The latest commit the controller observed after an implementation run.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub head: Option<String>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

#[derive(Debug, Clone)]
pub struct CommitOutcome {
    pub committed: bool,
    pub head: String,
    pub changed_files: Vec<String>,
    pub diffstat: String,
    /// The case's saved patch. It is left in place when a run produced no change, so a re-check
    /// never erases the patch an earlier round saved; it may not exist when the case never
    /// produced a change.
    pub patch: PathBuf,
}

#[derive(Debug, Clone)]
pub struct RemoveOutcome {
    pub saved_uncommitted_patch: Option<PathBuf>,
    pub deleted_branch: bool,
}

/// What a cleanup did.
#[derive(Debug, Clone)]
pub struct CleanupOutcome {
    /// Where the work that only the worktree held was saved, when there was any.
    pub saved_uncommitted_patch: Option<PathBuf>,
    /// Whether the branch was pushed to the remote.
    pub pushed: bool,
    /// Whether the local branch was deleted.
    pub deleted_branch: bool,
}

/// A short, git-safe branch name for a case.
///
/// The slug keeps the branch readable; the hash keeps two cases with the same title apart.
pub fn branch_name(prefix: &str, title: &str, case_id: &str) -> String {
    let slug = slug(title, 40);
    let slug = if slug.is_empty() {
        "task"
    } else {
        slug.as_str()
    };
    format!("{prefix}{slug}-{}", short_hash(case_id))
}

pub fn record_path(state_dir: &Path, case_id: &str) -> PathBuf {
    state_dir.join("cases").join(case_id).join("worktree.json")
}

fn patch_path(state_dir: &Path, case_id: &str) -> PathBuf {
    state_dir.join("cases").join(case_id).join("worktree.patch")
}

fn uncommitted_patch_path(state_dir: &Path, case_id: &str) -> PathBuf {
    state_dir
        .join("cases")
        .join(case_id)
        .join("worktree-uncommitted.patch")
}

fn work_root(state_dir: &Path) -> PathBuf {
    state_dir.join("work")
}

pub fn load(state_dir: &Path, case_id: &str) -> Result<Option<WorktreeRecord>> {
    let path = record_path(state_dir, case_id);
    if !path.is_file() {
        return Ok(None);
    }
    Ok(Some(read_json(&path)?))
}

pub fn list(state_dir: &Path) -> Result<Vec<WorktreeRecord>> {
    let dir = state_dir.join("cases");
    let mut records = Vec::new();
    let entries = match std::fs::read_dir(&dir) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(records),
        Err(error) => {
            return Err(error).with_context(|| format!("read {}", dir.display()));
        }
    };
    for entry in entries.flatten() {
        let path = entry.path().join("worktree.json");
        if !path.is_file() {
            continue;
        }
        if let Ok(record) = read_json::<WorktreeRecord>(&path) {
            records.push(record);
        }
    }
    records.sort_by_key(|record| std::cmp::Reverse(record.updated_at));
    Ok(records)
}

pub(crate) async fn inspect_commit<T, F>(
    checkout: &Path,
    state_dir: &Path,
    case_id: &str,
    remote_branch: (&str, &str),
    head: &str,
    inspect: impl FnOnce(PathBuf) -> F,
) -> Result<T>
where
    F: std::future::Future<Output = Result<T>>,
{
    validate_case_id(case_id)?;
    anyhow::ensure!(
        matches!(head.len(), 40 | 64) && head.bytes().all(|byte| byte.is_ascii_hexdigit()),
        "invalid reviewed commit"
    );
    let verify = ["cat-file".into(), "-t".into(), head.into()];
    let kind = match git_checked(checkout, &verify).await {
        Ok(kind) => kind,
        Err(_) => {
            let (remote, branch) = remote_branch;
            git_checked(
                checkout,
                &[
                    "fetch".into(),
                    "--no-tags".into(),
                    "--no-recurse-submodules".into(),
                    "--no-write-fetch-head".into(),
                    "--refmap=".into(),
                    "--".into(),
                    remote.into(),
                    format!("refs/heads/{branch}"),
                ],
            )
            .await?;
            git_checked(checkout, &verify).await?
        }
    };
    anyhow::ensure!(kind.trim() == "commit", "reviewed object is not a commit");
    let root = state_dir.join("review");
    std::fs::create_dir_all(&root).context("create the review snapshot directory")?;
    let directory = root.join(format!(
        "{case_id}-{}-{}",
        std::process::id(),
        Utc::now()
            .timestamp_nanos_opt()
            .context("read snapshot timestamp")?
    ));
    let path = directory.to_string_lossy().into_owned();
    git_checked(
        checkout,
        &[
            "worktree".into(),
            "add".into(),
            "--detach".into(),
            path.clone(),
            head.into(),
        ],
    )
    .await?;
    struct RemoveSnapshot {
        checkout: PathBuf,
        path: String,
        armed: bool,
    }
    impl Drop for RemoveSnapshot {
        fn drop(&mut self) {
            if !self.armed {
                return;
            }
            // `inspect` may have panicked. The review worktree is controller-owned and holds no
            // user work, so an unconditional forced removal is the safe unwind path.
            let _ = std::process::Command::new("git")
                .arg("-C")
                .arg(&self.checkout)
                .args(["worktree", "remove", "--force", &self.path])
                .output();
        }
    }
    let mut guard = RemoveSnapshot {
        checkout: checkout.to_path_buf(),
        path: path.clone(),
        armed: true,
    };
    let result = inspect(directory).await;
    let removal = git_checked(
        checkout,
        &["worktree".into(), "remove".into(), "--force".into(), path],
    )
    .await;
    if removal.is_ok() {
        guard.armed = false;
    }
    match (result, removal) {
        (Ok(value), Ok(_)) => Ok(value),
        (Err(error), _) => Err(error),
        (Ok(_), Err(error)) => Err(error),
    }
}

/// Create or reuse the case's worktree.
///
/// A record whose directory still exists is reused, so a redelivery continues on the same branch
/// instead of creating a second worktree. Any other existing path is refused rather than deleted:
/// it may hold someone else's work.
pub async fn prepare(
    checkout: &Path,
    state_dir: &Path,
    case_id: &str,
    title: &str,
    branch_prefix: &str,
    base_branch: Option<&str>,
    remote: &str,
) -> Result<WorktreeRecord> {
    validate_case_id(case_id)?;
    if branch_prefix.trim().is_empty() {
        bail!("operator.branchPrefix must not be empty");
    }

    if let Some(record) = load(state_dir, case_id)? {
        if record.directory.is_dir() {
            return Ok(record);
        }
        bail!(
            "worktree record for {case_id} points at {}, which does not exist; \
             run `pc-mate worktree remove {case_id}` to clear the record",
            record.directory.display()
        );
    }

    let directory = work_root(state_dir).join(case_id);
    if directory.exists() {
        bail!(
            "worktree directory {} already exists without a pc-mate record; refusing to reuse it",
            directory.display()
        );
    }

    let branch = branch_name(branch_prefix, title, case_id);
    // The branch name carries a hash of the case id, so it names this case alone. A removal that
    // kept the branch leaves it behind, and the case continues on it rather than being blocked.
    let reuse_branch = branch_exists(checkout, &branch).await?;
    if reuse_branch && branch_checked_out(checkout, &branch).await? {
        bail!("branch {branch} is checked out in another worktree; refusing to reuse it");
    }
    let base = if reuse_branch {
        let tip = branch_tip(checkout, &branch).await?;
        // A pull request branch can gain commits in the checkout's absence. `ls-remote` names the
        // new head, but the object only exists locally after an explicit fetch.
        match remote_head(checkout, remote, &branch).await? {
            Some(head) if head != tip => {
                fetch_branch(checkout, remote, &branch, None).await?;
                if is_ancestor(checkout, &tip, &head, None).await? {
                    // The remote contains every local commit, so moving the branch forward loses
                    // nothing and the round starts from the head the review was written against.
                    git_checked(
                        checkout,
                        &[
                            "branch".to_string(),
                            "-f".to_string(),
                            branch.clone(),
                            head.clone(),
                        ],
                    )
                    .await?;
                    head
                } else {
                    tip
                }
            }
            _ => tip,
        }
    } else {
        // A branch this installation pushed before belongs to the same work_item: a re-check of that
        // work_item continues from what it pushed, so the next push is a fast-forward and not a
        // second history of the same work.
        match remote_head(checkout, remote, &branch).await? {
            Some(head) => {
                // `worktree add` resolves the commit locally; a head that only exists on the
                // remote needs the objects fetched first.
                fetch_branch(checkout, remote, &branch, None).await?;
                head
            }
            None => resolve_base(checkout, base_branch).await?,
        }
    };

    if let Some(parent) = directory.parent() {
        std::fs::create_dir_all(parent).with_context(|| format!("create {}", parent.display()))?;
    }
    let add = if reuse_branch {
        vec![
            "worktree".to_string(),
            "add".to_string(),
            directory.to_string_lossy().into_owned(),
            branch.clone(),
        ]
    } else {
        vec![
            "worktree".to_string(),
            "add".to_string(),
            "-b".to_string(),
            branch.clone(),
            directory.to_string_lossy().into_owned(),
            base.clone(),
        ]
    };
    git_checked(checkout, &add).await.inspect_err(|_| {
        // A failed `worktree add` can leave a registration behind; prune it so a retry starts clean.
        let _ = std::process::Command::new("git")
            .arg("-C")
            .arg(checkout)
            .args(["worktree", "prune"])
            .output();
    })?;

    let now = Utc::now();
    let record = WorktreeRecord {
        case_id: case_id.to_string(),
        branch,
        directory,
        base,
        head: None,
        created_at: now,
        updated_at: now,
    };
    write_record(state_dir, &record)?;
    Ok(record)
}

/// Commit everything the agent left in the worktree and save the resulting patch.
///
/// The controller commits, not the agent: the same input produces the same commit boundary, and a
/// run that exits unsuccessfully still leaves an inspectable commit instead of a dirty directory.
pub async fn commit_all(
    checkout: &Path,
    record: &mut WorktreeRecord,
    state_dir: &Path,
    message: &str,
) -> Result<CommitOutcome> {
    verify_worktree(checkout, &record.directory)?;
    let status = git_checked(
        &record.directory,
        &[
            "status".to_string(),
            "--porcelain=v1".to_string(),
            "--untracked-files=all".to_string(),
        ],
    )
    .await?;
    let mut committed = false;
    if !status.trim().is_empty() {
        // `.pc-mate/` holds controller bookkeeping such as `outcome.json`; it is evidence for the
        // supervisor, not part of the change under review.
        let staged_bookkeeping = git_checked(
            &record.directory,
            &[
                "diff".into(),
                "--cached".into(),
                "--name-only".into(),
                "--".into(),
                ".pc-mate".into(),
            ],
        )
        .await?;
        if !staged_bookkeeping.trim().is_empty() {
            anyhow::bail!("refusing to commit staged controller bookkeeping in .pc-mate");
        }
        // Git can report an ignored directory named by a literal exclusion as an add error even
        // while staging the other files. Glob character classes avoid naming the ignored path
        // literally and exclude both the directory and a file with that name.
        git_checked(
            &record.directory,
            &[
                "add".to_string(),
                "-A".to_string(),
                "--".to_string(),
                ".".to_string(),
                ":(exclude,glob).pc-mat[e]".to_string(),
                ":(exclude,glob).pc-mat[e]/**".to_string(),
            ],
        )
        .await?;
        let staged = git_checked(
            &record.directory,
            &[
                "diff".to_string(),
                "--cached".to_string(),
                "--name-only".to_string(),
            ],
        )
        .await?;
        if !staged.trim().is_empty() {
            git_checked(
                &record.directory,
                &[
                    "-c".to_string(),
                    "user.name=pc-mate".to_string(),
                    "-c".to_string(),
                    "user.email=pc-mate@localhost".to_string(),
                    "commit".to_string(),
                    "--no-verify".to_string(),
                    "-m".to_string(),
                    single_line(message),
                ],
            )
            .await?;
            committed = true;
        }
    }

    let head = git_checked(
        &record.directory,
        &["rev-parse".to_string(), "HEAD".to_string()],
    )
    .await?
    .trim()
    .to_string();
    let range = format!("{}..{}", record.base, head);
    let changed = git_checked(
        &record.directory,
        &[
            "diff".to_string(),
            "--no-ext-diff".to_string(),
            "--no-textconv".to_string(),
            "--name-status".to_string(),
            range.clone(),
        ],
    )
    .await?;
    let diffstat = git_checked(
        &record.directory,
        &[
            "diff".to_string(),
            "--no-ext-diff".to_string(),
            "--no-textconv".to_string(),
            "--stat".to_string(),
            range.clone(),
        ],
    )
    .await?;
    let patch = git_bytes(
        &record.directory,
        &[
            "diff".to_string(),
            "--no-ext-diff".to_string(),
            "--no-textconv".to_string(),
            "--binary".to_string(),
            range.clone(),
        ],
    )
    .await?;

    let patch_file = patch_path(state_dir, &record.case_id);
    // A re-check that changed nothing must not erase the patch an earlier round saved: the file
    // records what the case changed, not the latest run's (possibly empty) diff.
    if patch.iter().any(|byte| !byte.is_ascii_whitespace()) {
        atomic_write(&patch_file, &patch)
            .with_context(|| format!("write {}", patch_file.display()))?;
    }

    let mut changed_files = Vec::new();
    for line in changed.lines() {
        let line = line.trim();
        if !line.is_empty() {
            changed_files.push(line.to_string());
        }
    }

    record.head = Some(head.clone());
    record.updated_at = Utc::now();
    write_record(state_dir, record)?;

    Ok(CommitOutcome {
        committed,
        head,
        changed_files,
        diffstat: diffstat.trim().to_string(),
        patch: patch_file,
    })
}

/// Remove a worktree after preserving anything that exists only in it.
///
/// Uncommitted files become `worktree-uncommitted.patch`; the branch is kept unless the operator
/// explicitly asks to delete it. The recorded path must stay inside this installation's
/// `stateDir/work`; the shared checkout is never a cleanup target.
pub async fn remove(
    checkout: &Path,
    state_dir: &Path,
    case_id: &str,
    delete_branch: bool,
) -> Result<RemoveOutcome> {
    let outcome = cleanup(
        checkout,
        state_dir,
        case_id,
        &CleanupOptions {
            delete_branch,
            push: false,
            remote: "origin",
            env: None,
        },
    )
    .await?;
    Ok(RemoveOutcome {
        saved_uncommitted_patch: outcome.saved_uncommitted_patch,
        deleted_branch: outcome.deleted_branch,
    })
}

/// What a cleanup does with the worktree it ends.
pub struct CleanupOptions<'a> {
    /// Whether the local branch goes with the worktree.
    pub delete_branch: bool,
    /// Whether the branch is pushed to the remote before the worktree goes.
    pub push: bool,
    /// The remote the branch is pushed to.
    pub remote: &'a str,
    /// The agent's environment, so a push uses the agent's credentials.
    pub env: Option<&'a BTreeMap<OsString, OsString>>,
}

/// End a worktree's life in the fixed order: save what only it holds, publish the branch, and
/// then remove the worktree and the local branch.
///
/// The order matters. The patch is written before the push, so a push that fails leaves the work
/// on disk; the push happens before the removal, so the work is on the remote before the only
/// copy of it goes away; and the branch is deleted last, so a failure anywhere above leaves the
/// worktree and the branch for the next attempt.
pub async fn cleanup(
    checkout: &Path,
    state_dir: &Path,
    case_id: &str,
    options: &CleanupOptions<'_>,
) -> Result<CleanupOutcome> {
    let record =
        load(state_dir, case_id)?.with_context(|| format!("no worktree record for {case_id}"))?;
    let recorded = record.directory.clone();
    // A worktree whose directory was deleted by hand must still be removable: the documented
    // recovery (`pc-mate worktree remove <case>`) is the way to clear such a record, so failing
    // here would leave the case blocked with no way out. Canonicalization of a missing directory
    // fails, so the containment check falls back to the recorded path.
    let directory_missing = !recorded.exists();
    let canonical_directory = std::fs::canonicalize(&recorded).ok();
    let checkout_canonical = std::fs::canonicalize(checkout)
        .with_context(|| format!("resolve checkout {}", checkout.display()))?;
    let work_root_path = work_root(state_dir);
    let canonical_root = std::fs::canonicalize(&work_root_path).ok();
    let inside_work_root = match (&canonical_root, &canonical_directory) {
        (Some(root), Some(directory)) => directory.starts_with(root),
        _ => recorded.starts_with(&work_root_path),
    };
    let is_checkout = canonical_directory.as_deref() == Some(checkout_canonical.as_path())
        || recorded == checkout;
    if is_checkout || !inside_work_root {
        bail!(
            "refusing to remove {}: it is not under {}",
            recorded.display(),
            work_root_path.display()
        );
    }

    let saved_uncommitted_patch = if directory_missing {
        // There is no directory left to hold uncommitted work.
        None
    } else {
        save_uncommitted(checkout, &record, state_dir).await?
    };
    let pushed = if options.push {
        push_branch(
            checkout,
            options.remote,
            &record.branch,
            &record.base,
            options.env,
        )
        .await?
    } else {
        false
    };
    if !directory_missing {
        git_checked(
            checkout,
            &[
                "worktree".to_string(),
                "remove".to_string(),
                "--force".to_string(),
                recorded.to_string_lossy().into_owned(),
            ],
        )
        .await?;
    }
    // A directory that is gone leaves a registration behind; pruning it lets the case be
    // prepared again.
    git_checked(checkout, &["worktree".to_string(), "prune".to_string()]).await?;

    let mut deleted_branch = false;
    if options.delete_branch {
        // A branch that is already gone is not a failure: the worktree was removed after the
        // branch was deleted, and the cleanup that runs after a restart must not report the
        // second deletion as an error.
        if branch_exists(checkout, &record.branch).await? {
            git_checked(
                checkout,
                &[
                    "branch".to_string(),
                    "-D".to_string(),
                    record.branch.clone(),
                ],
            )
            .await?;
        }
        deleted_branch = true;
    }

    let record_file = record_path(state_dir, case_id);
    if record_file.is_file() {
        std::fs::remove_file(&record_file)
            .with_context(|| format!("remove {}", record_file.display()))?;
    }
    Ok(CleanupOutcome {
        saved_uncommitted_patch,
        pushed,
        deleted_branch,
    })
}

async fn save_uncommitted(
    checkout: &Path,
    record: &WorktreeRecord,
    state_dir: &Path,
) -> Result<Option<PathBuf>> {
    verify_worktree(checkout, &record.directory)?;
    let status = git_checked(
        &record.directory,
        &[
            "status".to_string(),
            "--porcelain=v1".to_string(),
            "--untracked-files=all".to_string(),
        ],
    )
    .await?;
    if status.trim().is_empty() {
        return Ok(None);
    }
    git_checked(&record.directory, &["add".to_string(), "-A".to_string()]).await?;
    let patch = git_checked(
        &record.directory,
        &[
            "diff".to_string(),
            "--cached".to_string(),
            "--no-ext-diff".to_string(),
            "--no-textconv".to_string(),
            "--binary".to_string(),
        ],
    )
    .await?;
    // Put the index back the way the agent left it; cleanup must not stage a change it did not make.
    let _ = git_checked(&record.directory, &["reset".to_string(), "-q".to_string()]).await;
    let path = uncommitted_patch_path(state_dir, &record.case_id);
    atomic_write(&path, patch.as_bytes()).with_context(|| format!("write {}", path.display()))?;
    Ok(Some(path))
}

/// The account a remote belongs to, when its URL names one.
///
/// A pull request names the account its branch lives under, so the branch that was pushed to
/// a fork has to say so. A remote that does not name an account has none.
pub async fn remote_owner(checkout: &Path, remote: &str) -> Option<String> {
    let output = run_command(
        "git",
        &[
            "remote".to_string(),
            "get-url".to_string(),
            remote.to_string(),
        ],
        checkout,
        None,
        None,
        GIT_TIMEOUT,
    )
    .await
    .ok()?;
    if !output.success() {
        return None;
    }
    owner_from_url(output.stdout.trim())
}

/// The account in a git remote URL.
///
/// Both shapes are read: `https://github.com/owner/repo` and `git@github.com:owner/repo`.
pub fn owner_from_url(url: &str) -> Option<String> {
    let url = url.trim().trim_end_matches('/');
    let url = url.strip_suffix(".git").unwrap_or(url);
    let path = if let Some((_, rest)) = url.split_once("://") {
        // https://host/owner/repo or ssh://git@host/owner/repo
        let rest = rest.split_once('@').map(|(_, rest)| rest).unwrap_or(rest);
        rest.split_once('/').map(|(_, path)| path)?
    } else if let Some((account, rest)) = url.split_once(':') {
        // The ssh form carries the account before the colon: `git@host:owner/repo`. A local
        // path has a colon and no account, and names no owner.
        if !account.contains('@') {
            return None;
        }
        rest
    } else {
        return None;
    };
    let owner = path.split('/').next()?.trim();
    (!owner.is_empty()).then(|| owner.to_string())
}
async fn resolve_base(checkout: &Path, base_branch: Option<&str>) -> Result<String> {
    let reference = match base_branch.map(str::trim).filter(|value| !value.is_empty()) {
        Some(branch) => format!("{branch}^{{commit}}"),
        None => "HEAD^{commit}".to_string(),
    };
    let output = git_checked(
        checkout,
        &["rev-parse".to_string(), "--verify".to_string(), reference],
    )
    .await?;
    Ok(output.trim().to_string())
}

async fn branch_exists(checkout: &Path, branch: &str) -> Result<bool> {
    let output = run_command(
        "git",
        &[
            "rev-parse".to_string(),
            "--verify".to_string(),
            "--quiet".to_string(),
            format!("refs/heads/{branch}"),
        ],
        checkout,
        None,
        None,
        GIT_TIMEOUT,
    )
    .await
    .context("check local branch")?;
    Ok(output.success())
}

/// The commit a local branch points at.
async fn branch_tip(checkout: &Path, branch: &str) -> Result<String> {
    let output = git_checked(
        checkout,
        &["rev-parse".to_string(), format!("refs/heads/{branch}")],
    )
    .await?;
    Ok(output.trim().to_string())
}

/// Whether one of the repository's worktrees holds this branch.
async fn branch_checked_out(checkout: &Path, branch: &str) -> Result<bool> {
    let output = git_checked(
        checkout,
        &[
            "worktree".to_string(),
            "list".to_string(),
            "--porcelain".to_string(),
        ],
    )
    .await?;
    let expected = format!("branch refs/heads/{branch}");
    Ok(output.lines().any(|line| line.trim() == expected))
}

/// The commit a remote branch points at, when it has one.
///
/// A remote that cannot be reached has no branch to continue from, and neither has a checkout
/// without a remote.
async fn remote_head(checkout: &Path, remote: &str, branch: &str) -> Result<Option<String>> {
    let output = run_command(
        "git",
        &[
            "ls-remote".to_string(),
            "--heads".to_string(),
            remote.to_string(),
            branch.to_string(),
        ],
        checkout,
        None,
        None,
        GIT_TIMEOUT,
    )
    .await
    .context("read the remote branch")?;
    if !output.success() {
        return Ok(None);
    }
    Ok(output
        .stdout
        .split_whitespace()
        .next()
        .filter(|sha| !sha.is_empty())
        .map(str::to_string))
}

/// Download one remote branch without writing the shared `FETCH_HEAD`.
///
/// Concurrent workers prepare different branches in the same checkout; a shared `FETCH_HEAD`
/// would let one worker read the other's fetch.
async fn fetch_branch(
    checkout: &Path,
    remote: &str,
    branch: &str,
    env: Option<&BTreeMap<OsString, OsString>>,
) -> Result<()> {
    git_checked_with_env(
        checkout,
        env,
        &[
            "fetch".to_string(),
            "--quiet".to_string(),
            "--no-tags".to_string(),
            "--no-recurse-submodules".to_string(),
            "--no-write-fetch-head".to_string(),
            "--refmap=".to_string(),
            "--".to_string(),
            remote.to_string(),
            format!("refs/heads/{branch}"),
        ],
    )
    .await
    .with_context(|| format!("fetch {remote} refs/heads/{branch}"))?;
    Ok(())
}

/// Whether `ancestor` is reachable from `descendant`.
async fn is_ancestor(
    checkout: &Path,
    ancestor: &str,
    descendant: &str,
    env: Option<&BTreeMap<OsString, OsString>>,
) -> Result<bool> {
    let output = run_command(
        "git",
        &[
            "merge-base".to_string(),
            "--is-ancestor".to_string(),
            ancestor.to_string(),
            descendant.to_string(),
        ],
        checkout,
        env,
        None,
        GIT_TIMEOUT,
    )
    .await
    .context("compare the local and remote branch")?;
    if output.timed_out {
        bail!("git merge-base --is-ancestor timed out");
    }
    Ok(output.success())
}

async fn git_checked(cwd: &Path, command: &[String]) -> Result<String> {
    let mut args = git_hardening_args();
    args.extend(command.iter().cloned());
    let output = run_command(
        "git",
        &args,
        cwd,
        Some(&git_environment(None)),
        None,
        GIT_TIMEOUT,
    )
    .await
    .with_context(|| format!("run git {} in {}", command.join(" "), cwd.display()))?;
    if !output.success() {
        bail!(
            "git {} failed: {}",
            command.join(" "),
            truncate_chars(output.combined().trim(), 1000)
        );
    }
    Ok(output.stdout)
}

/// Run git and keep its stdout as bytes, so a binary patch survives unchanged.
async fn git_bytes(cwd: &Path, command: &[String]) -> Result<Vec<u8>> {
    let mut args = git_hardening_args();
    args.extend(command.iter().cloned());
    let output = tokio::process::Command::new("git")
        .args(&args)
        .current_dir(cwd)
        .env_clear()
        .envs(git_environment(None))
        .output()
        .await
        .with_context(|| format!("run git {} in {}", command.join(" "), cwd.display()))?;
    if !output.status.success() {
        bail!(
            "git {} failed: {}",
            command.join(" "),
            truncate_chars(&String::from_utf8_lossy(&output.stderr), 1000)
        );
    }
    Ok(output.stdout)
}

/// A controller-owned directory with no hooks.
fn empty_hooks_dir() -> &'static Path {
    static DIRECTORY: OnceLock<PathBuf> = OnceLock::new();
    DIRECTORY.get_or_init(|| {
        let path = std::env::temp_dir().join(format!(
            "pc-mate-git-hooks-{}-{}",
            std::process::id(),
            Utc::now()
                .timestamp_nanos_opt()
                .unwrap_or_default()
                .unsigned_abs()
        ));
        let _ = std::fs::create_dir(&path);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o700));
        }
        path
    })
}

/// Configuration every controller-side git call gets.
///
/// A worktree is writable by the agent, so repository settings reachable from it must not be able
/// to name a program for `status`, `commit` or `diff` to start.
fn git_hardening_args() -> Vec<String> {
    [
        "-c".to_string(),
        "core.fsmonitor=false".to_string(),
        "-c".to_string(),
        format!("core.hooksPath={}", empty_hooks_dir().display()),
        "-c".to_string(),
        "commit.gpgsign=false".to_string(),
        "-c".to_string(),
        "tag.gpgsign=false".to_string(),
        "-c".to_string(),
        "core.pager=cat".to_string(),
    ]
    .to_vec()
}

/// Refuse to run git in a worktree whose `.git` file was redirected.
///
/// The file must resolve to this checkout's `worktrees` directory, carry a name derived from the
/// worktree directory, and point back at the `.git` file the controller wrote.
fn verify_worktree(checkout: &Path, directory: &Path) -> Result<()> {
    let dotgit = directory.join(".git");
    let metadata =
        std::fs::symlink_metadata(&dotgit).with_context(|| format!("read {}", dotgit.display()))?;
    anyhow::ensure!(
        metadata.file_type().is_file(),
        "{} is not a regular gitfile",
        dotgit.display()
    );
    let text =
        std::fs::read_to_string(&dotgit).with_context(|| format!("read {}", dotgit.display()))?;
    let target = text
        .strip_prefix("gitdir:")
        .map(str::trim)
        .filter(|target| !target.is_empty())
        .with_context(|| format!("{} has no gitdir", dotgit.display()))?;
    let target = Path::new(target);
    let target = if target.is_absolute() {
        target.to_path_buf()
    } else {
        directory.join(target)
    };
    let target = std::fs::canonicalize(&target)
        .with_context(|| format!("resolve the gitdir of {}", directory.display()))?;

    let worktrees = std::fs::canonicalize(checkout.join(".git").join("worktrees"))
        .with_context(|| format!("resolve {}/.git/worktrees", checkout.display()))?;
    anyhow::ensure!(
        target.parent() == Some(worktrees.as_path()),
        "{} points outside this checkout's worktrees",
        dotgit.display()
    );

    let name = directory
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .context("the worktree has no directory name")?;
    let recorded = target
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .context("the worktree gitdir has no name")?;
    let suffix = recorded
        .strip_prefix(&name)
        .with_context(|| format!("{recorded} is not a gitdir of {name}"))?;
    anyhow::ensure!(
        suffix.chars().all(|ch| ch.is_ascii_digit()),
        "{recorded} is not a gitdir of {name}"
    );

    let back = std::fs::read_to_string(target.join("gitdir"))
        .with_context(|| format!("read {}/gitdir", target.display()))?;
    let back = Path::new(back.trim());
    let back = if back.is_absolute() {
        back.to_path_buf()
    } else {
        target.join(back)
    };
    anyhow::ensure!(
        std::fs::canonicalize(&back).ok() == std::fs::canonicalize(&dotgit).ok(),
        "{} does not point back at {}",
        target.display(),
        dotgit.display()
    );
    Ok(())
}

/// Push the branch when the remote does not already have its commits.
///
/// A branch whose commits are all on some remote needs no push, even when that remote branch is
/// the request that was merged and deleted; the base then says whether this work added anything.
/// A checkout without a remote has nowhere to push, and its removal loses no remote work.
///
/// The agent's environment carries the agent's credentials: a private remote answers `ls-remote`
/// only with them.
pub async fn push_branch(
    checkout: &Path,
    remote: &str,
    branch: &str,
    base: &str,
    env: Option<&BTreeMap<OsString, OsString>>,
) -> Result<bool> {
    let env = push_environment(env);
    let env = Some(&env);
    let has_remote = run_command(
        "git",
        &[
            "remote".to_string(),
            "get-url".to_string(),
            remote.to_string(),
        ],
        checkout,
        env,
        None,
        GIT_TIMEOUT,
    )
    .await
    .context("check the git remote")?;
    if has_remote.timed_out {
        bail!("git remote get-url {remote} timed out");
    }
    let has_remote = has_remote.success();
    if !has_remote {
        return Ok(false);
    }
    let exists = run_command(
        "git",
        &[
            "rev-parse".to_string(),
            "--verify".to_string(),
            "--quiet".to_string(),
            format!("refs/heads/{branch}"),
        ],
        checkout,
        env,
        None,
        GIT_TIMEOUT,
    )
    .await
    .context("check the local branch")?;
    if exists.timed_out {
        bail!("git rev-parse {branch} timed out");
    }
    let exists = exists.success();
    if !exists {
        return Ok(false);
    }

    let unreachable = count_commits(
        checkout,
        env,
        &[
            branch.to_string(),
            "--not".to_string(),
            "--remotes".to_string(),
        ],
    )
    .await?;
    if unreachable == 0 {
        return Ok(false);
    }
    let added = count_commits(checkout, env, &[format!("{base}..{branch}")]).await?;
    if added == 0 {
        return Ok(false);
    }

    // The agent may have pushed its branch itself; a remote that already contains it needs no push.
    let remote_output = run_command(
        "git",
        &[
            "ls-remote".to_string(),
            "--heads".to_string(),
            remote.to_string(),
            branch.to_string(),
        ],
        checkout,
        env,
        None,
        GIT_TIMEOUT,
    )
    .await
    .context("read the remote branch before pushing")?;
    if remote_output.timed_out {
        bail!("git ls-remote timed out");
    }
    let remote_head = remote_output
        .stdout
        .split_whitespace()
        .next()
        .filter(|sha| !sha.is_empty())
        .map(str::to_string);
    if let Some(head) = remote_head {
        fetch_branch(checkout, remote, branch, env).await?;
        if is_ancestor(checkout, &format!("refs/heads/{branch}"), &head, env).await? {
            return Ok(false);
        }
    }

    git_checked_with_env(
        checkout,
        env,
        &[
            "push".to_string(),
            remote.to_string(),
            format!("refs/heads/{branch}:refs/heads/{branch}"),
        ],
    )
    .await?;
    Ok(true)
}

/// The environment a push runs with: the minimal git environment, plus the agent's allowlisted
/// variables.
///
/// The agent's variables carry the credentials a private remote asks for. The controller's other
/// secrets stay out even here.
fn push_environment(extra: Option<&BTreeMap<OsString, OsString>>) -> BTreeMap<OsString, OsString> {
    git_environment(extra)
}

async fn count_commits(
    checkout: &Path,
    env: Option<&BTreeMap<OsString, OsString>>,
    args: &[String],
) -> Result<u64> {
    let mut full = git_hardening_args();
    full.extend(["rev-list".to_string(), "--count".to_string()]);
    full.extend_from_slice(args);
    let output = run_command(
        "git",
        &full,
        checkout,
        Some(&git_environment(env)),
        None,
        GIT_TIMEOUT,
    )
    .await
    .with_context(|| format!("run git {}", full.join(" ")))?;
    if !output.success() {
        bail!(
            "git {} failed: {}",
            full.join(" "),
            crate::util::format_error(&output)
        );
    }
    output
        .stdout
        .trim()
        .parse::<u64>()
        .with_context(|| format!("parse the output of git {}", full.join(" ")))
}

async fn git_checked_with_env(
    cwd: &Path,
    env: Option<&BTreeMap<OsString, OsString>>,
    args: &[String],
) -> Result<String> {
    let mut full = git_hardening_args();
    full.extend(args.iter().cloned());
    let output = run_command(
        "git",
        &full,
        cwd,
        Some(&git_environment(env)),
        None,
        GIT_TIMEOUT,
    )
    .await
    .with_context(|| format!("run git {} in {}", args.join(" "), cwd.display()))?;
    if !output.success() {
        bail!(
            "git {} failed: {}",
            args.join(" "),
            truncate_chars(output.combined().trim(), 1000)
        );
    }
    Ok(output.stdout)
}

fn write_record(state_dir: &Path, record: &WorktreeRecord) -> Result<()> {
    let path = record_path(state_dir, &record.case_id);
    let bytes = serde_json::to_vec_pretty(record)?;
    atomic_write(&path, &bytes)
}

fn single_line(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn validate_case_id(case_id: &str) -> Result<()> {
    if case_id.is_empty()
        || !case_id
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '-' || ch == '_')
    {
        bail!("case id {case_id:?} is not a safe worktree directory name");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Command;

    fn git_available() -> bool {
        Command::new("git")
            .arg("--version")
            .output()
            .map(|output| output.status.success())
            .unwrap_or(false)
    }

    fn run_git(cwd: &Path, args: &[&str]) {
        let output = Command::new("git")
            .arg("-C")
            .arg(cwd)
            .args(args)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "git {} failed: {}",
            args.join(" "),
            String::from_utf8_lossy(&output.stderr)
        );
    }

    /// A repository and a state directory that are siblings.
    ///
    /// The state directory holds the worktrees, so it must stay outside the repository: a
    /// worktree inside the checkout would make the checkout dirty and hide exactly the property
    /// these tests assert.
    fn seed_repository() -> (tempfile::TempDir, PathBuf) {
        let temp = tempfile::tempdir().unwrap();
        let repo = temp.path().join("repo");
        std::fs::create_dir_all(&repo).unwrap();
        run_git(&repo, &["init", "--quiet"]);
        // The bytes a test writes are the bytes the worktree must hand back. A global
        // `core.autocrlf` would rewrite them on checkout and make the assertions depend on the
        // machine the test runs on.
        run_git(&repo, &["config", "core.autocrlf", "false"]);
        std::fs::write(repo.join("README.md"), "seed\n").unwrap();
        run_git(&repo, &["add", "-A"]);
        run_git(
            &repo,
            &[
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "seed",
            ],
        );
        (temp, repo)
    }

    #[test]
    fn a_branch_name_is_readable_and_case_specific() {
        let first = branch_name("pc-mate/", "Fix: startup crash / upgrade", "CASE-aaa");
        let second = branch_name("pc-mate/", "Fix: startup crash / upgrade", "CASE-bbb");
        assert!(first.starts_with("pc-mate/fix-startup-crash-upgrade-"));
        assert_ne!(first, second);
        // A non-Latin title still gets a usable branch name.
        let chinese = branch_name("pc-mate/", "中文标题", "CASE-ccc");
        assert!(chinese.starts_with("pc-mate/task-"));
    }

    #[tokio::test]
    async fn review_snapshot_fetches_a_commit_present_only_on_the_remote() {
        let (temp, repo) = seed_repository();
        let publisher = temp.path().join("publisher");
        run_git(temp.path(), &["clone", "--quiet", "repo", "publisher"]);
        std::fs::write(publisher.join("README.md"), "reviewed change\n").unwrap();
        run_git(
            &publisher,
            &[
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-am",
                "update from another checkout",
            ],
        );
        run_git(&publisher, &["branch", "reviewed-branch"]);
        run_git(
            &repo,
            &["remote", "add", "origin", publisher.to_str().unwrap()],
        );
        let head = git_checked(&publisher, &["rev-parse".into(), "HEAD".into()])
            .await
            .unwrap();
        let head = head.trim();
        assert!(
            git_checked(&repo, &["cat-file".into(), "-t".into(), head.into()])
                .await
                .is_err()
        );
        let state = temp.path().join("state");
        let reviewed = inspect_commit(
            &repo,
            &state,
            "CASE-remote",
            ("origin", "reviewed-branch"),
            head,
            |cwd| async move { Ok(std::fs::read_to_string(cwd.join("README.md"))?) },
        )
        .await
        .unwrap();
        assert_eq!(reviewed, "reviewed change\n");
        assert_eq!(
            std::fs::read_to_string(repo.join("README.md")).unwrap(),
            "seed\n"
        );
        assert!(std::fs::read_dir(state.join("review"))
            .unwrap()
            .next()
            .is_none());
    }

    #[tokio::test]
    async fn a_review_snapshot_is_removed_when_inspection_panics() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let head = git_checked(&repo, &["rev-parse".into(), "HEAD".into()])
            .await
            .unwrap()
            .trim()
            .to_string();
        let state = temp.path().join("state");
        let task_repo = repo.clone();
        let task_state = state.clone();
        let task = tokio::spawn(async move {
            inspect_commit(
                &task_repo,
                &task_state,
                "CASE-panic",
                ("origin", "main"),
                &head,
                |_cwd| async move {
                    panic!("inspection failed");
                    #[allow(unreachable_code)]
                    Ok::<(), anyhow::Error>(())
                },
            )
            .await
        });
        assert!(
            task.await.is_err(),
            "the inspection task should have panicked"
        );
        assert!(
            std::fs::read_dir(state.join("review"))
                .unwrap()
                .next()
                .is_none(),
            "a panicking inspection must not leave a review snapshot"
        );
        let registered = git_checked(
            &repo,
            &["worktree".into(), "list".into(), "--porcelain".into()],
        )
        .await
        .unwrap();
        assert!(
            !registered.contains("CASE-panic"),
            "review worktree registration survived: {registered}"
        );
    }

    #[tokio::test]
    async fn prepare_starts_from_a_remote_head_the_checkout_does_not_have() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        run_git(temp.path(), &["init", "--bare", "--quiet", "remote.git"]);
        run_git(
            &repo,
            &[
                "remote",
                "add",
                "origin",
                temp.path().join("remote.git").to_str().unwrap(),
            ],
        );
        run_git(
            &repo,
            &["push", "--quiet", "origin", "HEAD:refs/heads/main"],
        );
        let publisher = temp.path().join("publisher");
        run_git(
            temp.path(),
            &["clone", "--quiet", "remote.git", "publisher"],
        );
        let branch = branch_name("pc-mate/", "Remote start", "CASE-remote");
        run_git(&publisher, &["checkout", "--quiet", "-b", &branch]);
        std::fs::write(publisher.join("remote.txt"), "from the remote\n").unwrap();
        run_git(&publisher, &["add", "-A"]);
        run_git(
            &publisher,
            &[
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "advance the pull request branch",
            ],
        );
        let head = git_checked(&publisher, &["rev-parse".into(), "HEAD".into()])
            .await
            .unwrap()
            .trim()
            .to_string();
        run_git(&publisher, &["push", "--quiet", "origin", &branch]);
        assert!(
            git_checked(&repo, &["cat-file".into(), "-t".into(), head.clone()])
                .await
                .is_err(),
            "the checkout does not have the remote head"
        );

        let state = temp.path().join("state");
        let record = prepare(
            &repo,
            &state,
            "CASE-remote",
            "Remote start",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .expect("the worktree is prepared from the fetched head");
        assert_eq!(record.base, head);
        assert_eq!(
            std::fs::read_to_string(record.directory.join("remote.txt")).unwrap(),
            "from the remote\n"
        );
        assert!(
            !repo.join(".git").join("FETCH_HEAD").exists(),
            "a parallel prepare must not read another worker's FETCH_HEAD"
        );
    }

    #[tokio::test]
    async fn prepare_moves_a_reused_branch_to_the_newer_remote_head() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let remote = temp.path().join("remote.git");
        run_git(temp.path(), &["init", "--bare", "--quiet", "remote.git"]);
        run_git(
            &repo,
            &["remote", "add", "origin", remote.to_str().unwrap()],
        );

        let mut record = prepare(
            &repo,
            &state,
            "CASE-align",
            "Align branch",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        std::fs::write(record.directory.join("first.txt"), "first\n").unwrap();
        commit_all(&repo, &mut record, &state, "pc-mate: first round")
            .await
            .unwrap();
        assert!(
            push_branch(&repo, "origin", &record.branch, &record.base, None)
                .await
                .unwrap()
        );

        let publisher = temp.path().join("publisher");
        run_git(
            temp.path(),
            &["clone", "--quiet", "remote.git", "publisher"],
        );
        run_git(&publisher, &["checkout", "--quiet", &record.branch]);
        std::fs::write(publisher.join("second.txt"), "second\n").unwrap();
        run_git(&publisher, &["add", "-A"]);
        run_git(
            &publisher,
            &[
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "a person pushes to the pull request",
            ],
        );
        let advanced = git_checked(&publisher, &["rev-parse".into(), "HEAD".into()])
            .await
            .unwrap()
            .trim()
            .to_string();
        run_git(&publisher, &["push", "--quiet", "origin", &record.branch]);

        // A failed round keeps its branch but not its worktree.
        remove(&repo, &state, "CASE-align", false).await.unwrap();
        let prepared = prepare(
            &repo,
            &state,
            "CASE-align",
            "Align branch",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        assert_eq!(prepared.base, advanced, "the round starts from the PR head");
        assert_eq!(
            std::fs::read_to_string(prepared.directory.join("second.txt")).unwrap(),
            "second\n"
        );
    }

    #[tokio::test]
    async fn a_redirected_gitfile_is_refused_before_commit() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let mut record = prepare(
            &repo,
            &state,
            "CASE-gitfile",
            "Redirected gitfile",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        std::fs::write(record.directory.join("change.txt"), "change\n").unwrap();
        std::fs::write(
            record.directory.join(".git"),
            format!("gitdir: {}\n", repo.join(".git").display()),
        )
        .unwrap();

        let error = commit_all(&repo, &mut record, &state, "pc-mate: redirected")
            .await
            .expect_err("a redirected gitfile is not a worktree of this checkout");
        let error = format!("{error:#}");
        assert!(
            error.contains("worktrees") || error.contains("gitfile"),
            "{error}"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn repository_config_cannot_start_a_program_during_commit() {
        use std::os::unix::fs::PermissionsExt;

        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let marker = temp.path().join("marker");
        let script = |path: &Path| {
            std::fs::write(
                path,
                format!("#!/bin/sh\nprintf x >> '{}'\nexit 0\n", marker.display()),
            )
            .unwrap();
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
        };
        let hooks = temp.path().join("hooks");
        std::fs::create_dir_all(&hooks).unwrap();
        for name in [
            "pre-commit",
            "prepare-commit-msg",
            "commit-msg",
            "post-commit",
        ] {
            script(&hooks.join(name));
        }
        let fsmonitor = temp.path().join("fsmonitor.sh");
        let external = temp.path().join("external-diff.sh");
        script(&fsmonitor);
        script(&external);
        run_git(
            &repo,
            &["config", "core.fsmonitor", fsmonitor.to_str().unwrap()],
        );
        run_git(
            &repo,
            &["config", "core.hooksPath", hooks.to_str().unwrap()],
        );
        run_git(
            &repo,
            &["config", "diff.external", external.to_str().unwrap()],
        );

        let mut record = prepare(
            &repo,
            &state,
            "CASE-config",
            "Configured programs",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        std::fs::write(record.directory.join("change.txt"), "change\n").unwrap();
        commit_all(&repo, &mut record, &state, "pc-mate: configured programs")
            .await
            .expect("the controller commits with its own configuration");
        assert!(
            !marker.exists(),
            "status, commit and diff must not run an agent-named program"
        );
    }

    #[tokio::test]
    async fn two_cases_get_distinct_worktrees_and_the_shared_checkout_stays_clean() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let first = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        let second = prepare(
            &repo,
            &state,
            "CASE-bbb",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();

        assert_ne!(first.directory, second.directory);
        assert_ne!(first.branch, second.branch);
        assert!(first.directory.is_dir());
        assert!(second.directory.is_dir());
        assert_eq!(first.base, second.base);
        // The worktree registration lives in the shared repository, but the working tree does not.
        assert_eq!(
            stripped_status(&repo),
            "",
            "the shared checkout must stay unchanged"
        );

        remove(&repo, &state, "CASE-aaa", true).await.unwrap();
        remove(&repo, &state, "CASE-bbb", true).await.unwrap();
        assert!(!first.directory.exists());
        assert!(!second.directory.exists());
    }

    #[tokio::test]
    async fn the_controller_commits_the_agent_work_and_saves_the_patch() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let mut record = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();

        std::fs::write(record.directory.join("src.txt"), "fixed\n").unwrap();
        let outcome = commit_all(&repo, &mut record, &state, "pc-mate: fix startup")
            .await
            .unwrap();

        assert!(outcome.committed);
        assert_ne!(outcome.head, record.base);
        assert!(outcome
            .changed_files
            .iter()
            .any(|line| line.contains("src.txt")));
        assert!(outcome.patch.is_file());
        assert!(std::fs::read_to_string(&outcome.patch)
            .unwrap()
            .contains("src.txt"));
        // The checkout never received the agent's file.
        assert!(!repo.join("src.txt").exists());
        assert_eq!(stripped_status(&repo), "");
    }

    #[tokio::test]
    async fn controller_bookkeeping_is_never_committed() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let mut record = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();

        let bookkeeping = record.directory.join(".pc-mate");
        std::fs::create_dir_all(&bookkeeping).unwrap();
        std::fs::write(bookkeeping.join("outcome.json"), "{\"outcome\":\"done\"}\n").unwrap();
        std::fs::write(record.directory.join("src.txt"), "fixed\n").unwrap();
        let outcome = commit_all(&repo, &mut record, &state, "pc-mate: fix startup")
            .await
            .unwrap();
        assert!(outcome.committed);
        let names = git_checked(
            &record.directory,
            &[
                "show".into(),
                "--name-only".into(),
                "--pretty=format:".into(),
                "HEAD".into(),
            ],
        )
        .await
        .unwrap();
        assert!(
            !names.contains(".pc-mate"),
            "controller bookkeeping reached the commit: {names}"
        );
        assert!(bookkeeping.join("outcome.json").is_file());

        // Bookkeeping alone leaves the tree dirty but is not a change worth a commit.
        std::fs::write(
            bookkeeping.join("outcome.json"),
            "{\"outcome\":\"again\"}\n",
        )
        .unwrap();
        let again = commit_all(&repo, &mut record, &state, "pc-mate: check again")
            .await
            .unwrap();
        assert!(!again.committed);
        assert_eq!(again.head, outcome.head);
    }

    #[tokio::test]
    async fn ignored_controller_bookkeeping_does_not_block_a_commit() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let mut record = prepare(
            &repo,
            &state,
            "CASE-ignored",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        std::fs::write(record.directory.join(".gitignore"), ".pc-mate/\n").unwrap();
        let bookkeeping = record.directory.join(".pc-mate");
        std::fs::create_dir_all(&bookkeeping).unwrap();
        std::fs::write(bookkeeping.join("outcome.json"), "{}\n").unwrap();
        std::fs::write(record.directory.join("src.txt"), "fixed\n").unwrap();

        let outcome = commit_all(&repo, &mut record, &state, "pc-mate: fix startup")
            .await
            .unwrap();
        assert!(outcome.committed);
        assert!(outcome
            .changed_files
            .iter()
            .any(|name| name.contains("src.txt")));
        assert!(outcome
            .changed_files
            .iter()
            .all(|name| !name.contains(".pc-mate")));
        assert!(bookkeeping.join("outcome.json").is_file());
    }

    #[tokio::test]
    async fn staged_controller_bookkeeping_cannot_enter_a_commit() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let mut record = prepare(
            &repo,
            &state,
            "CASE-staged-bookkeeping",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        let bookkeeping = record.directory.join(".pc-mate");
        std::fs::create_dir_all(&bookkeeping).unwrap();
        std::fs::write(bookkeeping.join("outcome.json"), "{}\n").unwrap();
        std::fs::write(record.directory.join("src.txt"), "fixed\n").unwrap();
        run_git(&record.directory, &["add", "--", ".pc-mate/outcome.json"]);

        let error = commit_all(&repo, &mut record, &state, "pc-mate: fix startup")
            .await
            .unwrap_err();
        assert!(error.to_string().contains("staged controller bookkeeping"));
        assert_eq!(
            git_checked(&record.directory, &["rev-parse".into(), "HEAD".into()])
                .await
                .unwrap()
                .trim(),
            record.base
        );
        assert!(bookkeeping.join("outcome.json").is_file());
    }

    #[tokio::test]
    async fn a_run_that_changes_nothing_keeps_the_patch_an_earlier_round_saved() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let mut record = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();

        std::fs::write(record.directory.join("src.txt"), "fixed\n").unwrap();
        let first = commit_all(&repo, &mut record, &state, "pc-mate: fix startup")
            .await
            .unwrap();
        assert!(first.committed);
        let saved = std::fs::read_to_string(&first.patch).unwrap();
        assert!(saved.contains("src.txt"));

        // The scheduled re-check ran and left the tree as it was.
        let again = commit_all(&repo, &mut record, &state, "pc-mate: check again")
            .await
            .unwrap();
        assert!(!again.committed);
        assert_eq!(again.head, first.head);
        assert!(
            std::fs::read_to_string(&again.patch)
                .unwrap()
                .contains("src.txt"),
            "an empty diff must not overwrite the saved patch"
        );
    }

    #[tokio::test]
    async fn cleanup_saves_uncommitted_work_before_removing_the_worktree() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let record = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();

        std::fs::write(record.directory.join("draft.txt"), "not committed\n").unwrap();
        let outcome = remove(&repo, &state, "CASE-aaa", false).await.unwrap();
        let patch = outcome
            .saved_uncommitted_patch
            .expect("a dirty worktree has a saved patch");
        assert!(std::fs::read_to_string(&patch)
            .unwrap()
            .contains("draft.txt"));
        assert!(!record.directory.exists());
        assert!(!outcome.deleted_branch, "the branch is kept by default");
    }

    #[tokio::test]
    async fn cleanup_of_a_branch_that_is_already_gone_succeeds() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let record = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();

        // The worktree and its branch are both gone before the cleanup runs: a restart that
        // cleans up a case whose branch was already deleted must not report the second
        // deletion as a failure.
        git_checked(
            &repo,
            &[
                "worktree".to_string(),
                "remove".to_string(),
                "--force".to_string(),
                record.directory.to_string_lossy().into_owned(),
            ],
        )
        .await
        .unwrap();
        git_checked(
            &repo,
            &[
                "branch".to_string(),
                "-D".to_string(),
                record.branch.clone(),
            ],
        )
        .await
        .unwrap();

        let outcome = remove(&repo, &state, "CASE-aaa", true).await.unwrap();
        assert!(outcome.deleted_branch);
        assert!(!record.directory.exists());
    }

    #[tokio::test]
    async fn a_git_failure_in_the_push_check_is_not_read_as_nothing_to_push() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let remote = temp.path().join("remote.git");
        run_git(temp.path(), &["init", "--bare", "--quiet", "remote.git"]);
        run_git(
            &repo,
            &["remote", "add", "origin", remote.to_str().unwrap()],
        );
        let mut record = prepare(
            &repo,
            &state,
            "CASE-push",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        std::fs::write(record.directory.join("src.txt"), "fixed\n").unwrap();
        commit_all(&repo, &mut record, &state, "pc-mate: fix startup")
            .await
            .unwrap();

        // An unresolvable base makes `rev-list base..branch` fail. That must be an error, not a
        // zero that lets the cleanup delete the only copy.
        let failure = push_branch(&repo, "origin", &record.branch, "no-such-base", None).await;
        assert!(failure.is_err(), "a git failure must propagate");
        assert!(
            branch_exists(&repo, &record.branch).await.unwrap(),
            "the branch is still there"
        );
        assert!(
            count_commits(&repo, None, &["no-such-ref".to_string()])
                .await
                .is_err(),
            "a failed rev-list is not zero commits"
        );
    }

    #[tokio::test]
    async fn cleanup_refuses_a_recorded_path_outside_the_installation_work_directory() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let record = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        let mut forged = record.clone();
        forged.directory = repo.clone();
        write_record(&state, &forged).unwrap();

        let error = remove(&repo, &state, "CASE-aaa", false)
            .await
            .expect_err("the checkout is not cleanup's to remove");
        assert!(
            format!("{error:#}").contains("refusing to remove"),
            "{error:#}"
        );
    }

    #[tokio::test]
    async fn a_worktree_whose_directory_was_deleted_can_be_removed_and_prepared_again() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let record = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();

        // The directory is gone, but the registration and the record are not.
        std::fs::remove_dir_all(&record.directory).unwrap();

        let outcome = remove(&repo, &state, "CASE-aaa", false).await.unwrap();
        assert!(outcome.saved_uncommitted_patch.is_none());
        assert!(load(&state, "CASE-aaa").unwrap().is_none());

        // The case is not blocked any more: it can be prepared again on its own branch.
        let again = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        assert_eq!(again.branch, record.branch);
        assert!(again.directory.is_dir());
        assert_eq!(stripped_status(&repo), "");
    }

    #[tokio::test]
    async fn a_missing_directory_outside_the_installation_work_directory_is_still_refused() {
        if !git_available() {
            return;
        }
        let (temp, repo) = seed_repository();
        let state = temp.path().join("state");
        let record = prepare(
            &repo,
            &state,
            "CASE-aaa",
            "Fix startup",
            "pc-mate/",
            None,
            "origin",
        )
        .await
        .unwrap();
        let mut forged = record.clone();
        forged.directory = state.join("somewhere-else");
        write_record(&state, &forged).unwrap();

        let error = remove(&repo, &state, "CASE-aaa", false)
            .await
            .expect_err("a path outside the work directory is not cleanup's to remove");
        assert!(
            format!("{error:#}").contains("refusing to remove"),
            "{error:#}"
        );
    }

    fn stripped_status(repo: &Path) -> String {
        let output = Command::new("git")
            .arg("-C")
            .arg(repo)
            .args(["status", "--porcelain=v1", "--untracked-files=all"])
            .output()
            .unwrap();
        String::from_utf8_lossy(&output.stdout).trim().to_string()
    }
    #[test]
    fn the_owner_of_a_remote_url_is_read_in_both_shapes() {
        assert_eq!(
            owner_from_url("https://github.com/oceanbase/powercontext.git"),
            Some("oceanbase".to_string())
        );
        assert_eq!(
            owner_from_url("git@github.com:oceanbase/powercontext.git"),
            Some("oceanbase".to_string())
        );
        assert_eq!(
            owner_from_url("ssh://git@github.com/oceanbase/powercontext"),
            Some("oceanbase".to_string())
        );
        // A local path names no account.
        assert_eq!(owner_from_url("/tmp/remote.git"), None);
        assert_eq!(owner_from_url(r"C:\temp\remote.git"), None);
    }
}
