/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

// Generated from integrations/lifecycle/git-worktree.ts; do not edit.
// Edit the source and run `make integration-lifecycle` instead.

import { execFile, execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { realpathSync, statSync } from 'node:fs'
import { homedir } from 'node:os'
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path'
import { promisify } from 'node:util'

export const SHARED_WORKSPACE_INTEGRATION = 'shared'

// Find the paths whose workspace bindings apply to a directory, so a linked Git worktree falls back to its checkout.
// src/powercontext_integration_lifecycle/git_worktree.py applies the same rule for the Python hosts.
//
// --path-format applies to the options after it, so the top level stays exactly what --show-toplevel alone prints.
// It needs Git 2.31 or later.
const GIT_ARGUMENTS = ['rev-parse', '--show-toplevel', '--path-format=absolute', '--git-dir', '--git-common-dir']
// Older Git does not know --path-format and prints it back as an argument.
const UNKNOWN_FORMAT = '\n--path-format=absolute'
// Asked with --git-dir set to the common directory, because a linked worktree always reports itself as non-bare.
const BARE_ARGUMENTS = ['rev-parse', '--is-bare-repository']
const runGit = promisify(execFile)

/**
 * Return the paths whose workspace bindings apply to `directory`, the worktree's own first.
 *
 * The first path is the one the host has always keyed: with `gitRoot`, the Git top level as Git prints it, or
 * `directory` outside a work tree; otherwise `directory` itself. In a linked worktree of a non-bare repository, a
 * second path follows from the main worktree: its root with `gitRoot`, otherwise the path at `directory`'s position in
 * it. Each host keys both paths the way it keys the first, so the second matches a binding made in the main checkout,
 * and resolves them in this order, so the worktree's own binding wins. Binding and clearing use only the first.
 *
 * A linked worktree's Git directory differs from the common directory, and its main worktree is the parent of the
 * common directory when that directory is named `.git` and Git confirms that the repository is not bare. A main
 * checkout, including one whose Git directory is separate, gets no second path, and neither do bare repositories,
 * including one in a directory named `.git`, and submodules. A linked worktree of a checkout with a separate Git
 * directory falls back to the parent of that directory, since Git records no other main worktree. A second path that
 * is the same directory as `directory` is left out. Both Git calls together stay within `timeout`.
 */
/** Normalize Windows extended-length prefixes and drive-letter casing so Python and Node.js hash identical paths. */
export function normalizeWindowsRealPath(value: string, win32?: boolean): string {
  const active = win32 === undefined ? process.platform === 'win32' : win32
  if (!active) return value
  let resolved = value
  if (resolved.slice(0, 8).toUpperCase() === '\\\\?\\UNC\\') {
    resolved = '\\\\' + resolved.slice(8)
  } else if (resolved.slice(0, 4) === '\\\\?\\' && /^[A-Za-z]:/u.test(resolved.slice(4, 6))) {
    resolved = resolved.slice(4)
  }
  if (/^[a-z]:/u.test(resolved)) {
    resolved = resolved.slice(0, 1).toUpperCase() + resolved.slice(1)
  }
  return resolved
}

/** Return the OS-canonical real path of an existing `directory`, or `undefined` when unavailable. */
export function realWorkspacePath(directory: string): string | undefined {
  if (!directory) return undefined
  let expanded = directory
  if (expanded === '~' || expanded.startsWith('~/') || expanded.startsWith('~\\')) {
    const home = process.env.HOME || process.env.USERPROFILE || homedir()
    expanded = expanded === '~' ? home : join(home, expanded.slice(2))
  }
  const input = isAbsolute(expanded) ? expanded : process.cwd() + sep + expanded
  try {
    const resolved = realpathSync.native(input)
    if (!statSync(resolved).isDirectory()) return undefined
    return normalizeWindowsRealPath(resolved)
  } catch {
    return undefined
  }
}

/** Return the lowercase hex SHA-256 of the UTF-8 canonical real path of an existing `directory`. */
export function workspaceIdentity(directory: string): string | undefined {
  const canonical = realWorkspacePath(directory)
  if (canonical === undefined) return undefined
  if (/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u.test(canonical)) return undefined
  return createHash('sha256').update(canonical, 'utf8').digest('hex')
}

function guardedGitTop(directory: string, top: string): string[] {
  if (!top) return ['', 'directory']
  const topReal = realWorkspacePath(top)
  if (topReal === undefined) return ['', 'directory']
  const dirReal = realWorkspacePath(directory)
  if (dirReal !== undefined && dirReal === topReal) return [top, 'git_root']
  if (dirname(topReal) === topReal) return ['', 'home_guard']
  const homeReal = realWorkspacePath(process.env.HOME || process.env.USERPROFILE || homedir())
  if (homeReal !== undefined) {
    let current = homeReal
    while (true) {
      if (current === topReal) return ['', 'home_guard']
      const parent = dirname(current)
      if (parent === current) break
      current = parent
    }
  }
  return [top, 'git_root']
}

/** Return `[canonicalRootOrEmpty, rootSource]` for diagnostics. */
export async function describeWorkspaceRoot(directory: string, timeout: number): Promise<string[]> {
  const [rawTop = ''] = gitPaths(await gitOutput(directory, GIT_ARGUMENTS, timeout))
  const [top = '', source = 'directory'] = guardedGitTop(directory, rawTop)
  return [realWorkspacePath(top || directory) ?? '', source]
}

/** Synchronous counterpart of `describeWorkspaceRoot`. */
export function describeWorkspaceRootSync(directory: string, timeout: number): string[] {
  const [rawTop = ''] = gitPaths(gitOutputSync(directory, GIT_ARGUMENTS, timeout))
  const [top = '', source = 'directory'] = guardedGitTop(directory, rawTop)
  return [realWorkspacePath(top || directory) ?? '', source]
}

/**
 * Return `[sharedRoot, hostPath]` pairs for `directory` and, in a linked worktree, its main checkout.
 *
 * `sharedRoot` is always the Git top level inside a work tree (unless guarded by home/filesystem-root rules), or
 * `directory` outside Git. `hostPath` preserves the host's legacy rule from the same Git invocation, and is omitted
 * when the main-checkout counterpart is unavailable or links back to `directory`.
 */
export async function workspaceLocations(directory: string, gitRoot: boolean, timeout: number): Promise<string[][]> {
  const deadline = Date.now() + timeout
  const [rawTop = '', gitDir = '', common = ''] = gitPaths(await gitOutput(directory, GIT_ARGUMENTS, timeout))
  const [top = ''] = guardedGitTop(directory, rawTop)
  const sharedOwn = top || directory
  const hostOwn = gitRoot ? (rawTop || directory) : directory
  if (!top) return [[sharedOwn, hostOwn]]
  const mainRoot = mainWorktreeRoot(top, gitDir, common)
  if (mainRoot === undefined) return [[sharedOwn, hostOwn]]
  // An unknown answer leaves the second path out, as for a bare repository.
  const bare = await gitOutput(directory, ['--git-dir', common, ...BARE_ARGUMENTS], deadline - Date.now())
  if (bare.trim() !== 'false') return [[sharedOwn, hostOwn]]
  const hostMain = gitRoot ? mainRoot : mainWorktreeSubdir(directory, top, mainRoot)
  return hostMain === undefined ? [[sharedOwn, hostOwn], [mainRoot]] : [[sharedOwn, hostOwn], [mainRoot, hostMain]]
}

/** Return what `workspaceLocations` returns, for hosts whose hooks compute their keys synchronously. */
export function workspaceLocationsSync(directory: string, gitRoot: boolean, timeout: number): string[][] {
  const deadline = Date.now() + timeout
  const [rawTop = '', gitDir = '', common = ''] = gitPaths(gitOutputSync(directory, GIT_ARGUMENTS, timeout))
  const [top = ''] = guardedGitTop(directory, rawTop)
  const sharedOwn = top || directory
  const hostOwn = gitRoot ? (rawTop || directory) : directory
  if (!top) return [[sharedOwn, hostOwn]]
  const mainRoot = mainWorktreeRoot(top, gitDir, common)
  if (mainRoot === undefined) return [[sharedOwn, hostOwn]]
  const bare = gitOutputSync(directory, ['--git-dir', common, ...BARE_ARGUMENTS], deadline - Date.now())
  if (bare.trim() !== 'false') return [[sharedOwn, hostOwn]]
  const hostMain = gitRoot ? mainRoot : mainWorktreeSubdir(directory, top, mainRoot)
  return hostMain === undefined ? [[sharedOwn, hostOwn], [mainRoot]] : [[sharedOwn, hostOwn], [mainRoot, hostMain]]
}

export async function workspacePaths(directory: string, gitRoot: boolean, timeout: number): Promise<string[]> {
  const result = []
  for (const [, hostPath] of await workspaceLocations(directory, gitRoot, timeout)) {
    if (hostPath !== undefined) result.push(hostPath)
  }
  return result
}

/** Return what `workspacePaths` returns, for hosts whose hooks compute their keys synchronously. */
export function workspacePathsSync(directory: string, gitRoot: boolean, timeout: number): string[] {
  const result = []
  for (const [, hostPath] of workspaceLocationsSync(directory, gitRoot, timeout)) {
    if (hostPath !== undefined) result.push(hostPath)
  }
  return result
}

function existingDirectory(directory: string): boolean {
  if (!directory) return false
  try {
    return statSync(directory, { throwIfNoEntry: false })?.isDirectory() === true
  } catch {
    return false
  }
}

// Return what Git prints, or an empty string when it fails or time is up.
async function gitOutput(directory: string, args: string[], timeout: number): Promise<string> {
  if (timeout <= 0 || !existingDirectory(directory)) return ''
  try {
    return (await runGit('git', ['-C', directory, ...args], { encoding: 'utf8', timeout, windowsHide: true })).stdout
  } catch {
    return ''
  }
}

function gitOutputSync(directory: string, args: string[], timeout: number): string {
  if (timeout <= 0 || !existingDirectory(directory)) return ''
  try {
    return execFileSync('git', ['-C', directory, ...args], {
      encoding: 'utf8', timeout, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'],
    })
  } catch {
    return ''
  }
}

// Return the top level and the absolute Git and common directories in Git's output, each empty when unknown.
function gitPaths(output: string): string[] {
  const lines = output.replace(/\r\n/gu, '\n').replace(/\n+$/u, '')
  const commonSplit = lines.lastIndexOf('\n')
  const rest = commonSplit < 0 ? '' : lines.slice(0, commonSplit)
  const gitDirSplit = rest.lastIndexOf('\n')
  const head = gitDirSplit < 0 ? '' : rest.slice(0, gitDirSplit)
  if (head.endsWith(UNKNOWN_FORMAT)) return [head.slice(0, -UNKNOWN_FORMAT.length).trim(), '', '']
  return [head.trim(), rest.slice(gitDirSplit + 1), lines.slice(commonSplit + 1)]
}

function mainWorktreeRoot(top: string, gitDir: string, common: string): string | undefined {
  if (!top || !gitDir || !common || !isAbsolute(gitDir) || !isAbsolute(common)) return undefined
  const commonDirectory = realPath(common)
  if (realPath(gitDir) === commonDirectory || basename(commonDirectory) !== '.git') return undefined
  const mainRoot = dirname(commonDirectory)
  const worktreeRoot = realPath(top)
  return mainRoot === worktreeRoot ? undefined : mainRoot
}

function mainWorktreeSubdir(directory: string, top: string, mainRoot: string): string | undefined {
  if (!top) return undefined
  const worktreeRoot = realPath(top)
  const position = relative(worktreeRoot, realPath(directory))
  if (position === '..' || position.startsWith('..' + sep) || isAbsolute(position)) return undefined
  const main = join(mainRoot, position)
  // A symbolic link in the main checkout can lead back to the working directory itself.
  return realPath(main) === realPath(directory) ? undefined : main
}

function realPath(path: string): string {
  try {
    return realpathSync.native(path)
  } catch {
    return resolve(path)
  }
}
