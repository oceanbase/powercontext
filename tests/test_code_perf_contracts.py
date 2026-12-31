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

"""Contract and regression tests for CodeGraph capture, resolution, and storage optimizations."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from powercontext.builtin.code.capture import _suffix_lower, capture_repository, worktree_digests
from powercontext.builtin.code.errors import CodeError
from powercontext.builtin.code.extract import PythonExtractor
from powercontext.builtin.code.models import (
    CodeConfig,
    CodeQueryRequest,
    CodeQueryResult,
    CodeRepositoryConfig,
    SearchOperation,
)
from powercontext.builtin.code.resolve import PythonResolver
from powercontext.builtin.code.service import CodeService
from powercontext.builtin.code.store import _SCHEMA, path_clause


def _init_repo(root: Path, files: dict[str, str]) -> None:
    git = shutil.which("git")
    assert git is not None
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run([git, "init", "-q"], cwd=root, check=True)
    subprocess.run([git, "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run([git, "config", "user.name", "Test"], cwd=root, check=True)
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run([git, "add", "."], cwd=root, check=True)
    subprocess.run([git, "commit", "-q", "-m", "init"], cwd=root, check=True)


def test_suffix_lower_matches_path_suffix() -> None:
    cases = [
        "foo.py",
        "foo.PY",
        ".env",
        ".gitignore",
        "..a",
        "...",
        "a.",
        "a.b.ts",
        "Makefile",
        "foo..bar",
        ".a.b",
        "..",
        ".",
    ]
    for name in cases:
        assert _suffix_lower(name) == Path(name).suffix.lower()


def test_sqlite_path_clause_uses_index_search_and_matches_instr() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript(_SCHEMA)
    paths = [
        "src/a",
        "src/a/one.py",
        "src/a/sub/two.py",
        "src/a0/other.py",
        "src/a-b/other.py",
        "src/a_b/other.py",
        "src/a%b/other.py",
        "src/a%b/inside.py",
        "src/a.py",
    ]
    for idx, p in enumerate(paths):
        conn.execute(
            "INSERT INTO code_nodes VALUES (?, 'file', ?, NULL, NULL, ?, ?, 1, 1, '{}')",
            (f"id-{idx}", p, p.rsplit("/", 1)[-1], p),
        )
    for prefix in ("src/a", "src/a%b", "src/a_b"):
        clause, params = path_clause(prefix)
        plan = " ".join(
            str(row[3])
            for row in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT path FROM code_nodes WHERE {clause}",  # noqa: S608
                params,
            ).fetchall()
        )
        assert "SEARCH code_nodes USING" in plan
        got = {row[0] for row in conn.execute(f"SELECT path FROM code_nodes WHERE {clause}", params)}  # noqa: S608
        expected = {
            row[0]
            for row in conn.execute(
                "SELECT path FROM code_nodes WHERE path = ? OR instr(path, ?) = 1",
                (prefix, prefix + "/"),
            )
        }
        assert got == expected
    conn.close()


def test_stat_fast_path_preserves_identity_and_detects_all_mutations(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(
        repo,
        {
            "pkg/a.py": "def alpha():\n    return 111\n",
            "pkg/b.py": "def beta():\n    return 222\n",
            "outside.txt": "secret\n",
        },
    )
    # Age committed files by 2 seconds so they are strictly older than capture's racy-git boundary.
    old_ts = time.time() - 2.0
    for rel in ("pkg/a.py", "pkg/b.py"):
        os.utime(repo / rel, (old_ts, old_ts))

    config = CodeConfig(
        enabled=True,
        cache_dir=tmp_path / "cache",
        repositories={"scope-1": CodeRepositoryConfig(root=repo)},
    )
    service = CodeService(config)
    built = service.index("scope-1")

    # 1. Stat-cached capture produces bit-for-bit identical identity to uncached capture.
    repo_cfg = config.repositories["scope-1"]
    uncached = capture_repository(repo_cfg, config.limits, time.monotonic() + 10)
    cached = capture_repository(
        repo_cfg,
        config.limits,
        time.monotonic() + 10,
        stat_reference=uncached.stat_reference(),
    )
    assert cached.content_identity == uncached.content_identity
    assert cached.identity() == uncached.identity()

    # 2. Same-size overwrite + backdated mtime (utime) is still detected via ctime_ns.
    target = repo / "pkg/a.py"
    st_before = target.stat()
    target.write_text("def alpha():\n    return 999\n", encoding="utf-8")
    assert target.stat().st_size == st_before.st_size
    os.utime(target, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    with pytest.raises(CodeError) as exc_info:
        service.query("scope-1", CodeQueryRequest(operation=SearchOperation(kind="symbols", query="alpha")))
    assert exc_info.value.code == "code_changed"

    # Re-sync and test racy-git guard (mtime_ns >= captured_at_ns forces full read).
    synced = service.sync("scope-1")
    assert synced["fingerprint"] != built["fingerprint"]
    assert synced["extracted_files"] == 1

    # 3. Replacing a tracked file with a symlink is rejected by O_NOFOLLOW.
    target.unlink()
    target.symlink_to(repo / "outside.txt")
    with pytest.raises(CodeError) as exc_info:
        service.query("scope-1", CodeQueryRequest(operation=SearchOperation(kind="symbols", query="alpha")))
    assert exc_info.value.code == "code_changed"

    # 4. Restore regular file and verify chmod +x is detected.
    target.unlink()
    target.write_text("def alpha():\n    return 999\n", encoding="utf-8")
    service.sync("scope-1")
    os.chmod(target, 0o700)
    with pytest.raises(CodeError) as exc_info:
        service.query("scope-1", CodeQueryRequest(operation=SearchOperation(kind="symbols", query="alpha")))
    assert exc_info.value.code == "code_changed"


def test_worktree_digests_literal_pathspec_and_corrupt_source_recovery(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(
        repo,
        {
            "src/a.py": "def a():\n    return 1\n",
            "src/b.py": "def b():\n    return 2\n",
        },
    )
    config = CodeConfig(
        enabled=True,
        cache_dir=tmp_path / "cache",
        repositories={"scope-1": CodeRepositoryConfig(root=repo)},
    )
    service = CodeService(config)
    service.index("scope-1")

    digests = worktree_digests(
        config.repositories["scope-1"],
        config.limits,
        ("src/a.py", "src/missing.py", "../escape.py"),
        time.monotonic() + 10,
    )
    assert isinstance(digests["src/a.py"], str) and len(digests["src/a.py"]) == 64
    assert digests["src/missing.py"] is None
    assert digests["../escape.py"] is None

    # Corrupt a cached source file in previous generation, then edit another file and sync:
    # incremental sync must recover cleanly from the live worktree instead of failing.
    cache_dirs = list((tmp_path / "cache").glob("*/generation-*"))
    assert len(cache_dirs) == 1
    corrupted = cache_dirs[0] / "source" / digests["src/a.py"]
    corrupted.write_bytes(b"corrupted")
    (repo / "src/b.py").write_text("def b():\n    return 3\n", encoding="utf-8")
    res = service.sync("scope-1")
    assert res["status"] == "ready"
    q = service.query("scope-1", CodeQueryRequest(operation=SearchOperation(kind="symbols", query="a")))
    assert isinstance(q, CodeQueryResult)
    assert any(item["name"] == "a" for item in q.items)


def test_python_resolver_memoization_handles_cycles_and_repeated_lookups() -> None:
    ext = PythonExtractor()
    f1 = ext.extract("pkg/a.py", b"from pkg.b import B\ndef use():\n    return B(), B(), B()\n")
    f2 = ext.extract("pkg/b.py", b"from pkg.a import use\nclass B:\n    def run(self):\n        return use()\n")
    edges, diags = PythonResolver([f1, f2], (".",), time.monotonic() + 10).resolve()
    calls = [(e["source_id"], e["target_id"], e["line"]) for e in edges if e["kind"] == "calls"]
    assert len(calls) >= 4
    assert "pkg/a.py" in diags and "pkg/b.py" in diags


def test_publish_omits_capture_stats_when_manifest_exceeds_reader_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import powercontext.builtin.code.cache as code_cache

    repo = tmp_path / "repo"
    _init_repo(
        repo,
        {f"pkg/long_module_name_{i:03d}.py": f"def sym_{i:03d}():\n    return {i}\n" for i in range(25)},
    )
    probe_config = CodeConfig(
        enabled=True,
        cache_dir=tmp_path / "probe-cache",
        repositories={"scope-1": CodeRepositoryConfig(root=repo)},
    )
    CodeService(probe_config).index("scope-1")
    probe_manifests = list((tmp_path / "probe-cache").glob("*/generation-*/manifest.json"))
    assert len(probe_manifests) == 1
    full_bytes = probe_manifests[0].read_bytes()
    parsed = json.loads(full_bytes)
    assert "capture_stats" in parsed
    without_stats = {key: value for key, value in parsed.items() if key != "capture_stats"}
    stripped_len = len(code_cache.json_bytes(without_stats))
    assert stripped_len < len(full_bytes)

    # Set the reader limit strictly between the stripped manifest size and the full size.
    tight_limit = stripped_len + (len(full_bytes) - stripped_len) // 2
    monkeypatch.setattr(code_cache, "MAX_MANIFEST_BYTES", tight_limit)

    config = CodeConfig(
        enabled=True,
        cache_dir=tmp_path / "tight-cache",
        repositories={"scope-1": CodeRepositoryConfig(root=repo)},
    )
    service = CodeService(config)
    built = service.index("scope-1")
    assert built["status"] == "ready"

    published_manifests = list((tmp_path / "tight-cache").glob("*/generation-*/manifest.json"))
    assert len(published_manifests) == 1
    published_bytes = published_manifests[0].read_bytes()
    assert len(published_bytes) <= tight_limit
    assert "capture_stats" not in json.loads(published_bytes)

    # Status, query, and no-op sync must all succeed via the full-verification fallback.
    status = service.status("scope-1")
    assert status.status == "ready"
    assert status.freshness == "fresh"
    result = service.query("scope-1", CodeQueryRequest(operation=SearchOperation(kind="symbols", query="sym_010")))
    assert isinstance(result, CodeQueryResult)
    assert any(item["name"] == "sym_010" for item in result.items)
    synced = service.sync("scope-1")
    assert synced["status"] == "ready"
    assert synced["extracted_files"] == 0


def test_publish_fails_before_switching_current_when_manifest_still_exceeds_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import powercontext.builtin.code.cache as code_cache

    repo = tmp_path / "repo"
    _init_repo(repo, {"pkg/a.py": "def alpha():\n    return 1\n"})
    cache_dir = tmp_path / "cache"
    config = CodeConfig(
        enabled=True,
        cache_dir=cache_dir,
        repositories={"scope-1": CodeRepositoryConfig(root=repo)},
    )
    service = CodeService(config)
    first = service.index("scope-1")
    assert first["status"] == "ready"
    pointer_files = list(cache_dir.glob("*/current.json"))
    assert len(pointer_files) == 1
    original_pointer = json.loads(pointer_files[0].read_text(encoding="utf-8"))

    # Modify a tracked file and force a limit smaller than the manifest even without capture_stats.
    (repo / "pkg/a.py").write_text("def alpha():\n    return 2\n", encoding="utf-8")
    monkeypatch.setattr(code_cache, "MAX_MANIFEST_BYTES", 256)
    with pytest.raises(CodeError) as exc_info:
        service.sync("scope-1")
    assert exc_info.value.code == "code_cache_limit_exceeded"
    # Existing current pointer must remain untouched and no staging directories leaked.
    assert json.loads(pointer_files[0].read_text(encoding="utf-8")) == original_pointer
    assert not list(cache_dir.glob("*/staging-*"))

    # On a fresh cache, failing manifest size must never publish an unreadable current.json.
    fresh_cache = tmp_path / "fresh-cache"
    fresh_service = CodeService(
        CodeConfig(
            enabled=True,
            cache_dir=fresh_cache,
            repositories={"scope-1": CodeRepositoryConfig(root=repo)},
        )
    )
    with pytest.raises(CodeError) as exc_info:
        fresh_service.index("scope-1")
    assert exc_info.value.code == "code_cache_limit_exceeded"
    assert not list(fresh_cache.glob("*/current.json"))
    assert not list(fresh_cache.glob("*/staging-*"))
    assert fresh_service.status("scope-1").status == "missing"
