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

"""The Python and TypeScript worktree helpers find the same workspace paths for every Git layout."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path

import pytest

from powercontext_integration_lifecycle.git_worktree import (
    normalize_windows_real_path,
    workspace_identity,
    workspace_locations,
    workspace_paths,
)
from tests.git_worktree_support import GitLayout, fake_old_git, make_git_layout

ROOT = Path(__file__).resolve().parents[1]
# The JavaScript copy is the TypeScript source with its types removed, so it runs the shared rule without a build.
JAVASCRIPT_HELPER = ROOT / "integrations/kimi-code/plugins/powercontext/shared/git-worktree.mjs"
_JAVASCRIPT = """
const [helper, directory, gitRoot] = process.argv.slice(1)
const { workspacePaths, workspacePathsSync } = await import(helper)
const paths = await workspacePaths(directory, gitRoot === 'true', 2000)
const sync = workspacePathsSync(directory, gitRoot === 'true', 2000)
if (JSON.stringify(paths) !== JSON.stringify(sync)) throw new Error('the sync and async paths differ')
console.log(JSON.stringify(paths))
"""

Helper = Callable[[Path, bool], list[str]]


def _python(directory: Path, git_root: bool) -> list[str]:
    return workspace_paths(str(directory), git_root=git_root)


def _javascript(directory: Path, git_root: bool) -> list[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    completed = subprocess.run(
        [
            node,
            "--input-type=module",
            "-e",
            _JAVASCRIPT,
            JAVASCRIPT_HELPER.as_uri(),
            str(directory),
            str(git_root).lower(),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return json.loads(completed.stdout)


@pytest.fixture(params=[_python, _javascript], ids=["python", "javascript"])
def helper(request: pytest.FixtureRequest) -> Helper:
    run: Helper = request.param
    # Git prints a Windows path with forward slashes, and every host resolves a path before keying it.
    return lambda directory, git_root: [os.path.normpath(path) for path in run(directory, git_root)]


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitLayout:
    return make_git_layout(tmp_path, monkeypatch)


def test_a_linked_worktree_adds_its_main_checkouts_root(helper: Helper, layout: GitLayout) -> None:
    assert helper(layout.worktree, True) == [str(layout.worktree), str(layout.checkout)]
    assert helper(layout.worktree_sub, True) == [str(layout.worktree), str(layout.checkout)]


def test_a_linked_worktree_keeps_the_working_directorys_position_in_the_main_checkout(
    helper: Helper, layout: GitLayout
) -> None:
    assert helper(layout.worktree, False) == [str(layout.worktree), str(layout.checkout)]
    assert helper(layout.worktree_sub, False) == [str(layout.worktree_sub), str(layout.checkout_sub)]


def test_the_main_checkout_gets_no_second_path(helper: Helper, layout: GitLayout) -> None:
    assert helper(layout.checkout, True) == [str(layout.checkout)]
    assert helper(layout.checkout_sub, True) == [str(layout.checkout)]
    assert helper(layout.checkout_sub, False) == [str(layout.checkout_sub)]


def test_a_worktree_of_a_bare_repository_gets_no_second_path(helper: Helper, layout: GitLayout) -> None:
    assert helper(layout.bare_worktree, True) == [str(layout.bare_worktree)]
    assert helper(layout.bare_worktree, False) == [str(layout.bare_worktree)]


def test_a_worktree_of_a_bare_repository_in_a_directory_named_git_gets_no_second_path(
    helper: Helper, layout: GitLayout
) -> None:
    assert helper(layout.dot_git_bare_worktree, True) == [str(layout.dot_git_bare_worktree)]
    assert helper(layout.dot_git_bare_worktree, False) == [str(layout.dot_git_bare_worktree)]


def test_a_checkout_with_a_separate_git_directory_gets_no_second_path(helper: Helper, layout: GitLayout) -> None:
    assert helper(layout.separate_checkout, True) == [str(layout.separate_checkout)]
    assert helper(layout.separate_checkout, False) == [str(layout.separate_checkout)]


def test_a_linked_worktree_of_a_checkout_with_a_separate_git_directory_falls_back_to_that_directorys_parent(
    helper: Helper, layout: GitLayout
) -> None:
    # Git records the parent of the separate Git directory as the main worktree, so that is the only path it offers.
    assert helper(layout.separate_worktree, True) == [str(layout.separate_worktree), str(layout.separate_store)]


@pytest.mark.skipif(os.name == "nt", reason="creating a symbolic link needs extra privileges on Windows")
def test_a_main_checkout_path_that_links_back_to_the_working_directory_is_left_out(
    helper: Helper, layout: GitLayout
) -> None:
    linked = layout.worktree / "linked"
    linked.mkdir()
    (layout.checkout / "linked").symlink_to(linked, target_is_directory=True)

    assert helper(linked, False) == [str(linked)]


def test_a_directory_outside_git_keeps_its_own_path(helper: Helper, layout: GitLayout) -> None:
    assert helper(layout.outside, True) == [str(layout.outside)]
    assert helper(layout.outside, False) == [str(layout.outside)]
    missing = layout.outside / "missing"
    assert helper(missing, True) == [str(missing)]


@pytest.mark.skipif(os.name == "nt", reason="the fake Git is a POSIX shell script")
def test_git_without_path_format_keeps_the_top_level_and_adds_nothing(
    helper: Helper, layout: GitLayout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = layout.checkout / ".git"
    fake_old_git(tmp_path / "bin", layout.worktree, common / "worktrees" / layout.worktree.name, common, monkeypatch)

    assert helper(layout.worktree_sub, True) == [str(layout.worktree)]
    assert helper(layout.worktree_sub, False) == [str(layout.worktree_sub)]


def _javascript_identity(directory: Path | str, *, env: dict[str, str] | None = None) -> str | None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    script = (
        "const [helper, directory] = process.argv.slice(1);"
        "const { workspaceIdentity } = await import(helper);"
        "console.log(JSON.stringify(workspaceIdentity(directory) ?? null));"
    )
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script, JAVASCRIPT_HELPER.as_uri(), str(directory)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return json.loads(completed.stdout.strip())


def test_python_and_javascript_derive_the_same_workspace_identity(layout: GitLayout, tmp_path: Path) -> None:
    unicode_dir = tmp_path / "中文仓库" / "子目录"
    unicode_dir.mkdir(parents=True)
    case_dir = tmp_path / "CaseRepo" / "sub"
    case_dir.mkdir(parents=True)
    nfd_dir = tmp_path / unicodedata.normalize("NFD", "café")
    nfd_dir.mkdir(exist_ok=True)
    file_path = tmp_path / "plain-file.txt"
    file_path.write_text("not a directory", encoding="utf-8")

    targets: list[Path | str] = [
        layout.checkout,
        layout.checkout_sub,
        layout.worktree,
        layout.worktree_sub,
        layout.outside,
        str(layout.outside) + os.sep,
        unicode_dir,
        case_dir,
        nfd_dir,
        tmp_path / unicodedata.normalize("NFC", "café"),
        layout.outside / "missing" / "nested",
        file_path,
    ]
    if sys.platform in {"darwin", "win32"}:
        targets.append(tmp_path / "caserepo" / "SUB")

    link = tmp_path / "checkout-link"
    sibling = tmp_path / "sibling-dir"
    sibling.mkdir()
    try:
        link.symlink_to(layout.checkout, target_is_directory=True)
        targets.extend([link, link / "sub", str(link) + os.sep + "..", link / "missing"])
    except OSError:
        if os.name != "nt":
            raise
    if os.name == "nt":
        import _winapi

        junction = tmp_path / "checkout-junction"
        _winapi.CreateJunction(str(layout.checkout), str(junction))
        targets.extend([junction, junction / "sub", str(junction) + os.sep + "..", junction / "missing"])

    for target in targets:
        py_id = workspace_identity(str(target))
        js_id = _javascript_identity(target)
        assert py_id == js_id, f"mismatch for {target}: {py_id} != {js_id}"

    assert workspace_identity(str(layout.outside / "missing" / "nested")) is None
    assert workspace_identity(str(file_path)) is None
    if sys.platform in {"darwin", "win32"} and (tmp_path / "caserepo" / "SUB").is_dir():
        assert workspace_identity(str(tmp_path / "caserepo" / "SUB")) == workspace_identity(str(case_dir))
    if sys.platform == "darwin":
        assert workspace_identity(str(tmp_path / unicodedata.normalize("NFC", "café"))) == workspace_identity(
            str(nfd_dir)
        )


def _norm_locations(pairs: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    # Git for Windows prints --show-toplevel with forward slashes while Path uses backslashes.
    return [
        (os.path.normpath(shared) if shared else "", os.path.normpath(host) if host is not None else None)
        for shared, host in pairs
    ]


def test_home_directory_git_repository_does_not_collapse_subdirectories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = shutil.which("git")
    assert git is not None
    fake_home = tmp_path / "fakehome"
    unrelated = fake_home / "projects" / "notes"
    unrelated.mkdir(parents=True)
    subprocess.run([git, "init", "-q", str(fake_home)], check=True, timeout=10)

    other_home = tmp_path / "msys-home"
    other_home.mkdir()
    if os.name == "nt":
        monkeypatch.setenv("HOME", str(other_home))
        monkeypatch.setenv("USERPROFILE", str(fake_home))
    else:
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("USERPROFILE", str(other_home))

    # Subdirectories under a git-initialized $HOME fall back to the directory itself for shared identity.
    assert _norm_locations(workspace_locations(str(unrelated), git_root=False)) == [(str(unrelated), str(unrelated))]
    assert _norm_locations(workspace_locations(str(unrelated), git_root=True)) == [(str(unrelated), str(fake_home))]
    assert _norm_locations(workspace_locations(str(fake_home), git_root=True)) == [(str(fake_home), str(fake_home))]

    node = shutil.which("node")
    if node is not None:
        env = {
            **os.environ,
            "HOME": str(other_home if os.name == "nt" else fake_home),
            "USERPROFILE": str(fake_home if os.name == "nt" else other_home),
        }
        script = (
            "const [helper, subDir, homeDir] = process.argv.slice(1);"
            "const m = await import(helper);"
            "console.log(JSON.stringify({"
            " subFalse: m.workspaceLocationsSync(subDir, false, 2000),"
            " subTrue: m.workspaceLocationsSync(subDir, true, 2000),"
            " homeTrue: m.workspaceLocationsSync(homeDir, true, 2000)"
            "}));"
        )
        out = json.loads(
            subprocess.check_output(
                [node, "--input-type=module", "-e", script, JAVASCRIPT_HELPER.as_uri(), str(unrelated), str(fake_home)],
                env=env,
                text=True,
                timeout=15,
            )
        )
        assert [[os.path.normpath(p) for p in pair] for pair in out["subFalse"]] == [[str(unrelated), str(unrelated)]]
        assert [[os.path.normpath(p) for p in pair] for pair in out["subTrue"]] == [[str(unrelated), str(fake_home)]]
        assert [[os.path.normpath(p) for p in pair] for pair in out["homeTrue"]] == [[str(fake_home), str(fake_home)]]


def test_python_and_javascript_normalize_windows_drive_and_extended_prefixes() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    vectors = [
        r"c:\Users\dev\repo",
        r"C:\Users\dev\repo",
        r"\\?\c:\Users\dev\repo",
        r"\\?\C:\Users\dev\repo",
        r"\\?\UNC\server\share\repo",
        r"\\?\unc\server\share\repo",
    ]
    script = (
        "const [helper, raw] = process.argv.slice(1);"
        "const { normalizeWindowsRealPath } = await import(helper);"
        "console.log(JSON.stringify(JSON.parse(raw).map(v => normalizeWindowsRealPath(v, true))));"
    )
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script, JAVASCRIPT_HELPER.as_uri(), json.dumps(vectors)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    js_values = json.loads(completed.stdout)
    py_values = [normalize_windows_real_path(v, windows=True) for v in vectors]
    assert (
        py_values
        == js_values
        == [
            r"C:\Users\dev\repo",
            r"C:\Users\dev\repo",
            r"C:\Users\dev\repo",
            r"C:\Users\dev\repo",
            r"\\server\share\repo",
            r"\\server\share\repo",
        ]
    )


def test_workspace_locations_pair_shared_roots_with_legacy_host_paths(layout: GitLayout) -> None:
    assert _norm_locations(workspace_locations(str(layout.worktree_sub), git_root=False)) == [
        (str(layout.worktree), str(layout.worktree_sub)),
        (str(layout.checkout), str(layout.checkout_sub)),
    ]
    assert _norm_locations(workspace_locations(str(layout.checkout_sub), git_root=False)) == [
        (str(layout.checkout), str(layout.checkout_sub)),
    ]


def test_home_guard_preserves_legacy_main_checkout_fallback_in_linked_worktree(
    layout: GitLayout, monkeypatch: pytest.MonkeyPatch
) -> None:
    other_home = layout.outside
    if os.name == "nt":
        monkeypatch.setenv("HOME", str(other_home))
        monkeypatch.setenv("USERPROFILE", str(layout.worktree))
    else:
        monkeypatch.setenv("HOME", str(layout.worktree))
        monkeypatch.setenv("USERPROFILE", str(other_home))

    assert _norm_locations(workspace_locations(str(layout.worktree_sub), git_root=True)) == [
        (str(layout.worktree_sub), str(layout.worktree)),
        ("", str(layout.checkout)),
    ]
    assert _norm_locations(workspace_locations(str(layout.worktree_sub), git_root=False)) == [
        (str(layout.worktree_sub), str(layout.worktree_sub)),
        ("", str(layout.checkout_sub)),
    ]
    assert [os.path.normpath(p) for p in workspace_paths(str(layout.worktree_sub), git_root=True)] == [
        str(layout.worktree),
        str(layout.checkout),
    ]
    assert [os.path.normpath(p) for p in workspace_paths(str(layout.worktree_sub), git_root=False)] == [
        str(layout.worktree_sub),
        str(layout.checkout_sub),
    ]

    node = shutil.which("node")
    if node is not None:
        env = {
            **os.environ,
            "HOME": str(other_home if os.name == "nt" else layout.worktree),
            "USERPROFILE": str(layout.worktree if os.name == "nt" else other_home),
        }
        script = (
            "const [helper, subDir] = process.argv.slice(1);"
            "const m = await import(helper);"
            "console.log(JSON.stringify({"
            " locTrue: await m.workspaceLocations(subDir, true, 2000),"
            " locTrueSync: m.workspaceLocationsSync(subDir, true, 2000),"
            " locFalse: await m.workspaceLocations(subDir, false, 2000),"
            " locFalseSync: m.workspaceLocationsSync(subDir, false, 2000),"
            " pathsTrue: await m.workspacePaths(subDir, true, 2000),"
            " pathsFalse: await m.workspacePaths(subDir, false, 2000)"
            "}));"
        )
        out = json.loads(
            subprocess.check_output(
                [node, "--input-type=module", "-e", script, JAVASCRIPT_HELPER.as_uri(), str(layout.worktree_sub)],
                env=env,
                text=True,
                timeout=15,
            )
        )

        def _norm(pairs: list[list[str]]) -> list[list[str]]:
            return [[os.path.normpath(p) if p else "" for p in pair] for pair in pairs]

        expected_true = [[str(layout.worktree_sub), str(layout.worktree)], ["", str(layout.checkout)]]
        expected_false = [[str(layout.worktree_sub), str(layout.worktree_sub)], ["", str(layout.checkout_sub)]]
        assert _norm(out["locTrue"]) == _norm(out["locTrueSync"]) == expected_true
        assert _norm(out["locFalse"]) == _norm(out["locFalseSync"]) == expected_false
        assert [os.path.normpath(p) for p in out["pathsTrue"]] == [str(layout.worktree), str(layout.checkout)]
        assert [os.path.normpath(p) for p in out["pathsFalse"]] == [
            str(layout.worktree_sub),
            str(layout.checkout_sub),
        ]


def test_legacy_worktree_fallback_preserves_case_spelling_after_case_only_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "darwin":
        pytest.skip("case-only directory rename check applies to case-insensitive macOS filesystems")
    git = shutil.which("git")
    assert git is not None
    root = tmp_path.resolve()
    upper = root / "Checkout"
    lower = root / "checkout"
    worktree = root / "Worktree"
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run([git, "init", "-q", str(upper)], check=True, env=env, timeout=10)
    subprocess.run(
        [git, "-C", str(upper), "commit", "-q", "--allow-empty", "-m", "init"], check=True, env=env, timeout=10
    )
    subprocess.run([git, "-C", str(upper), "worktree", "add", "-q", str(worktree)], check=True, env=env, timeout=10)
    (upper / "sub").mkdir()
    worktree_sub = worktree / "sub"
    worktree_sub.mkdir()
    upper.rename(root / "Checkout-tmp")
    (root / "Checkout-tmp").rename(lower)
    if not upper.exists():
        pytest.skip("filesystem is case-sensitive")

    expected_legacy = [str(worktree_sub), str(upper / "sub")]
    assert workspace_paths(str(worktree_sub), git_root=False) == expected_legacy
    node = shutil.which("node")
    if node is not None:
        assert _javascript(worktree_sub, False) == expected_legacy
        assert _javascript_identity(upper) == workspace_identity(str(lower))


def test_trailing_whitespace_checkout_keeps_shared_root_and_trimmed_legacy_path(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("Windows strips trailing spaces from directory names")
    git = shutil.which("git")
    assert git is not None
    root = tmp_path.resolve()
    checkout = root / "ws "
    trimmed = root / "ws"
    sub = checkout / "sub"
    subprocess.run([git, "init", "-q", str(checkout)], check=True, timeout=10)
    sub.mkdir()

    assert workspace_locations(str(sub), git_root=True) == [(str(checkout), str(trimmed))]
    assert workspace_paths(str(sub), git_root=True) == [str(trimmed)]
    assert workspace_identity(workspace_locations(str(sub), git_root=True)[0][0]) == workspace_identity(str(checkout))

    node = shutil.which("node")
    if node is not None:
        script = (
            "const [helper, dir] = process.argv.slice(1);"
            "const m = await import(helper);"
            "console.log(JSON.stringify({"
            " loc: await m.workspaceLocations(dir, true, 2000),"
            " locSync: m.workspaceLocationsSync(dir, true, 2000),"
            " paths: await m.workspacePaths(dir, true, 2000)"
            "}));"
        )
        out = json.loads(
            subprocess.check_output(
                [node, "--input-type=module", "-e", script, JAVASCRIPT_HELPER.as_uri(), str(sub)],
                text=True,
                timeout=15,
            )
        )
        assert out["loc"] == out["locSync"] == [[str(checkout), str(trimmed)]]
        assert out["paths"] == [str(trimmed)]


def test_execute_only_directory_falls_back_when_darwin_open_is_denied(tmp_path: Path) -> None:
    if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("POSIX execute-only directory permissions require a non-root POSIX user")
    locked = tmp_path.resolve() / "exec_only"
    locked.mkdir()
    locked.chmod(0o111)
    try:
        identity = workspace_identity(str(locked))
        assert identity is not None
        node = shutil.which("node")
        if node is not None:
            assert _javascript_identity(locked) == identity
    finally:
        locked.chmod(0o755)
