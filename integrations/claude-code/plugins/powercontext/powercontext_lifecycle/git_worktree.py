# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Generated from src/powercontext_integration_lifecycle/git_worktree.py; do not edit.
# Edit the source and run `make integration-lifecycle` instead.

"""Find the paths whose workspace bindings apply to a directory, so a linked Git worktree falls back to its checkout.

integrations/lifecycle/git-worktree.ts applies the same rule for the TypeScript and JavaScript hosts.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from shutil import which

SHARED_WORKSPACE_INTEGRATION = "shared"
# --path-format applies to the options after it, so the top level stays exactly what --show-toplevel alone prints.
# It needs Git 2.31 or later.
_ARGUMENTS = ("rev-parse", "--show-toplevel", "--path-format=absolute", "--git-dir", "--git-common-dir")
# Older Git does not know --path-format and prints it back as an argument.
_UNKNOWN_FORMAT = "\n--path-format=absolute"
# Asked with --git-dir set to the common directory, because a linked worktree always reports itself as non-bare.
_BARE_ARGUMENTS = ("rev-parse", "--is-bare-repository")


def normalize_windows_real_path(path: str, *, windows: bool = os.name == "nt") -> str:
    """Normalize extended-length prefixes and drive-letter casing so Python and Node.js hash identical Windows paths."""

    if not windows:
        return path
    resolved = path
    if resolved[:8].upper() == "\\\\?\\UNC\\":
        resolved = "\\\\" + resolved[8:]
    elif (
        len(resolved) >= 6
        and resolved[:4] == "\\\\?\\"
        and resolved[4].isascii()
        and resolved[4].isalpha()
        and resolved[5] == ":"
    ):
        resolved = resolved[4:]
    if len(resolved) >= 2 and resolved[0].isascii() and resolved[0].isalpha() and resolved[1] == ":":
        resolved = resolved[0].upper() + resolved[1:]
    return resolved


def _darwin_canonical_path(path: str) -> str:
    if sys.platform != "darwin":
        return path
    import fcntl

    fd = os.open(path, os.O_RDONLY)
    try:
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\x00" * 1024)
    finally:
        os.close(fd)
    return os.fsdecode(raw.split(b"\x00", 1)[0])


def real_workspace_path(path: str) -> str | None:
    """Return the OS-canonical real path of an existing directory ``path``, or ``None`` when unavailable."""

    expanded = os.path.expanduser(path)
    if not expanded or not os.path.isdir(expanded):
        return None
    try:
        resolved = _darwin_canonical_path(os.path.realpath(expanded))
    except OSError:
        return None
    if not os.path.isdir(resolved):
        return None
    return normalize_windows_real_path(resolved)


def workspace_identity(path: str) -> str | None:
    """Return the lowercase hex SHA-256 of the UTF-8 canonical real path of existing directory ``path``."""

    canonical = real_workspace_path(path)
    if canonical is None:
        return None
    try:
        encoded = canonical.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return hashlib.sha256(encoded).hexdigest()


def _guarded_git_top(cwd: str, top: str | None) -> tuple[str | None, str]:
    if top is None:
        return None, "directory"
    top_real = real_workspace_path(top)
    if top_real is None:
        return None, "directory"
    cwd_real = real_workspace_path(cwd)
    if cwd_real is not None and cwd_real == top_real:
        return top, "git_root"
    if os.path.dirname(top_real) == top_real:
        return None, "home_guard"
    home_real = real_workspace_path("~")
    if home_real is not None:
        current = home_real
        while True:
            if current == top_real:
                return None, "home_guard"
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
    return top, "git_root"


def describe_workspace_root(cwd: str, *, timeout: float = 2.0) -> tuple[str | None, str]:
    """Return ``(canonical_root, root_source)`` for diagnostics and operator CLI output."""

    raw_top, _git_dir, _common = _git_paths(_git_output(cwd, _ARGUMENTS, timeout))
    effective_top, source = _guarded_git_top(cwd, raw_top)
    return real_workspace_path(effective_top or cwd), source


def workspace_locations(cwd: str, *, git_root: bool, timeout: float = 2.0) -> list[tuple[str, str | None]]:
    """Return ``(shared_root, host_path)`` pairs for ``cwd`` and, in a linked worktree, its main checkout.

    ``shared_root`` is always the Git top level when inside a work tree (unless guarded by home/filesystem-root rules),
    or ``cwd`` outside Git, so every host derives the same shared workspace key. ``host_path`` preserves each host's
    legacy path rule from the same Git invocation, or ``None`` when the main-checkout counterpart is unavailable or
    links back to ``cwd``.
    """

    deadline = time.monotonic() + timeout
    raw_top, git_dir, common = _git_paths(_git_output(cwd, _ARGUMENTS, timeout))
    top, _source = _guarded_git_top(cwd, raw_top)
    shared_own = top or cwd
    host_own = (raw_top or cwd) if git_root else cwd
    if top is None:
        return [(shared_own, host_own)]
    main_root = _main_worktree_root(top, git_dir, common)
    if main_root is None or common is None:
        return [(shared_own, host_own)]
    # An unknown answer leaves the second path out, as for a bare repository.
    bare = _git_output(cwd, ("--git-dir", common, *_BARE_ARGUMENTS), deadline - time.monotonic())
    if bare.strip() != "false":
        return [(shared_own, host_own)]
    host_main = main_root if git_root else _main_worktree_subdir(cwd, top, main_root)
    return [(shared_own, host_own), (main_root, host_main)]


def workspace_paths(cwd: str, *, git_root: bool, timeout: float = 2.0) -> list[str]:
    """Return the paths whose workspace bindings apply to ``cwd``, the worktree's own first.

    The first path is the one the host has always keyed: with ``git_root``, the Git top level as Git prints it, or
    ``cwd`` outside a work tree; otherwise ``cwd`` itself. In a linked worktree of a non-bare repository, a second path
    follows from the main worktree: its root with ``git_root``, otherwise the path at ``cwd``'s position in it. Each
    host keys both paths the way it keys the first, so the second matches a binding made in the main checkout, and
    resolves them in this order, so the worktree's own binding wins. Binding and clearing use only the first.

    A linked worktree's Git directory differs from the common directory, and its main worktree is the parent of the
    common directory when that directory is named ``.git`` and Git confirms that the repository is not bare. A main
    checkout, including one whose Git directory is separate, gets no second path, and neither do bare repositories,
    including one in a directory named ``.git``, and submodules. A linked worktree of a checkout with a separate Git
    directory falls back to the parent of that directory, since Git records no other main worktree. A second path that
    is the same directory as ``cwd`` is left out. Both Git calls together stay within ``timeout``.
    """

    return [
        host_path
        for _shared, host_path in workspace_locations(cwd, git_root=git_root, timeout=timeout)
        if host_path is not None
    ]


def _git_output(cwd: str, arguments: tuple[str, ...], timeout: float) -> str:
    """Return what Git prints for ``arguments`` in ``cwd``, or an empty string when it fails or time is up."""

    if timeout <= 0 or not cwd or not os.path.isdir(cwd):
        return ""
    executable = which("git")
    if executable is None:
        return ""
    try:
        completed = subprocess.run(  # noqa: S603 - git executable and arguments are integration-owned.
            [executable, *arguments],
            cwd=cwd,
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout


def _git_paths(stdout: str) -> tuple[str | None, str | None, str | None]:
    """Return the top level and the absolute Git and common directories in Git's output, when known."""

    rest, _, common = stdout.rstrip("\n").rpartition("\n")
    head, _, git_dir = rest.rpartition("\n")
    if head.endswith(_UNKNOWN_FORMAT):
        return head[: -len(_UNKNOWN_FORMAT)].strip() or None, None, None
    return head.strip() or None, git_dir or None, common or None


def _main_worktree_root(top: str | None, git_dir: str | None, common: str | None) -> str | None:
    if top is None or git_dir is None or common is None or not (os.path.isabs(git_dir) and os.path.isabs(common)):
        return None
    common_directory = os.path.realpath(common)
    if os.path.realpath(git_dir) == common_directory or os.path.basename(common_directory) != ".git":
        return None
    main_root = os.path.dirname(common_directory)
    worktree_root = os.path.realpath(top)
    return None if main_root == worktree_root else main_root


def _main_worktree_subdir(cwd: str, top: str | None, main_root: str) -> str | None:
    if top is None:
        return None
    worktree_root = os.path.realpath(top)
    try:
        position = os.path.relpath(os.path.realpath(cwd), worktree_root)
    except ValueError:
        # On Windows, a path on another drive has no relative form.
        return None
    if position == os.pardir or position.startswith(os.pardir + os.sep):
        return None
    main = os.path.normpath(os.path.join(main_root, position))
    # A symbolic link in the main checkout can lead back to the working directory itself.
    return None if os.path.realpath(main) == os.path.realpath(cwd) else main
