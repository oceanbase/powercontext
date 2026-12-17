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

"""Native probe isolation at the subprocess and filesystem boundaries."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from powercontext.cli.minimax import MiniMaxInstaller
from powercontext.cli.probe_process import probe_process
from powercontext.cli.system import SetupError, _probe_codex_mcp_status


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = wintypes.HANDLE(kernel.OpenProcess(0x100000, False, pid))
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("exit_path", ["success", "failure", "cancel", "timeout"])
def test_native_tree_is_reaped_even_when_leader_exits(tmp_path, exit_path):
    # A grandchild ignores graceful termination and holds stdout open.
    child = "import time,signal,os; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpid(), flush=True); time.sleep(30)"
    parent = f"import sys,subprocess; subprocess.Popen([sys.executable, '-c', {child!r}]); "
    if exit_path in {"cancel", "timeout"}:
        parent += "import time; time.sleep(30)"
    elif exit_path == "failure":
        parent += "sys.exit(1)"
    process = pid = None
    try:
        with probe_process([sys.executable, "-c", parent], env=dict(os.environ), cwd=tmp_path) as process:
            assert process.stdout
            pid = int(process.stdout.readline())
            if exit_path == "cancel":
                raise KeyboardInterrupt  # noqa: TRY301 - simulate cancellation during a probe
            code = process.wait(timeout=0.1 if exit_path == "timeout" else 5)
            assert code == int(exit_path == "failure")
    except KeyboardInterrupt:
        assert exit_path == "cancel"
    except subprocess.TimeoutExpired:
        assert exit_path == "timeout"
    assert process is not None and pid is not None
    until = time.monotonic() + 3
    while _alive(pid) and time.monotonic() < until:
        time.sleep(0.02)
    assert not _alive(pid)
    assert not _alive(process.pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX test launcher")
@pytest.mark.parametrize("response", ["success", "malformed", "timeout"])
def test_codex_projects_only_selected_mcp(tmp_path, monkeypatch, response):
    home = tmp_path / "source"
    home.mkdir()
    config = home / "config.toml"
    config.write_text('[mcp_servers.unrelated]\ncommand = "slow"\n')
    monkeypatch.setenv("CODEX_HOME", str(home))
    launcher = tmp_path / "codex"
    launcher.write_text(f"""#!{sys.executable} -S
import json, os, pathlib, sys, time
home = pathlib.Path(os.environ["CODEX_HOME"])
assert home.resolve() == pathlib.Path.cwd() and home.stat().st_mode & 0o777 == 0o700
assert 'unrelated' not in (home / 'config.toml').read_text()
servers = json.loads(next(home.rglob('.mcp.json')).read_bytes())['mcpServers']
assert list(servers) == ['powercontext'] and servers['powercontext']['url'].endswith('/team-a/mcp/')
pathlib.Path({str(tmp_path / "seen")!r}).write_text(str(home))
print('private stderr', file=sys.stderr)
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get('id') == 1:
        print(json.dumps(dict(id=1,result={{}})), flush=True)
    if msg.get('id') == 2:
        if {response!r} == 'timeout':
            time.sleep(30)
        data = [dict(name='powercontext', tools={{}})] if {response!r} == 'success' else 'private stdout'
        print(json.dumps(dict(id=2,result=dict(data=data))), flush=True)
""")
    launcher.chmod(0o700)
    url = "http://127.0.0.1:8000/team-a/mcp/"
    if response == "success":
        assert _probe_codex_mcp_status(mcp_url=url, executable=str(launcher))["name"] == "powercontext"
    else:
        with pytest.raises(SetupError if response == "malformed" else TimeoutError) as error:
            _probe_codex_mcp_status(mcp_url=url, executable=str(launcher))
        assert "private" not in str(error.value)
    assert not Path((tmp_path / "seen").read_text()).exists()
    assert "unrelated" in config.read_text()


@pytest.mark.parametrize("disabled", [True, False])
def test_snapshot_reads_committed_wal_without_opening_live_database(tmp_path, monkeypatch, disabled):
    root = tmp_path / ".minimax"
    plugin = root / "plugins/powercontext"
    shutil.copytree(Path(__file__).parents[1] / "integrations/minimax/plugins/powercontext", plugin)
    database = root / "v2/sqlite/runtime-state.sqlite"
    database.parent.mkdir(parents=True)
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "pc"))
    installer = MiniMaxInstaller(minimax_data_dir=root, minimax_command=Path(sys.executable), read_only=True)
    operations = []

    def loader(args, *, env, **kwargs):
        assert Path(env["MINIMAX_DATA_DIR"]) != root
        operations.append(args[2])
        return subprocess.CompletedProcess(args, 0, json.dumps({"installed": []}))

    monkeypatch.setattr("powercontext.cli.minimax.probe_output", loader)
    with closing(sqlite3.connect(database)) as live:
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE local_runtime_plugin_local_disabled (canonical_root TEXT)")
        live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if disabled:
            live.execute("INSERT INTO local_runtime_plugin_local_disabled VALUES (?)", (str(plugin.resolve()),))
        else:
            live.execute("INSERT INTO local_runtime_plugin_local_disabled VALUES ('other')")
        live.commit()
        live.execute("BEGIN IMMEDIATE")
        before = {p: p.read_bytes() for p in database.parent.iterdir()}
        assert before[Path(str(database) + "-wal")]
        installer._native_snapshot()
        assert operations == (["disable", "list"] if disabled else ["list"])
        assert {p: p.read_bytes() for p in database.parent.iterdir()} == before


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin signals an unreaped group leader with EPERM")
def test_leader_exit_between_poll_and_signal_does_not_invalidate_probe(tmp_path, monkeypatch):
    import signal

    send = os.killpg

    def exit_before_signal(group, sig):
        if sig == signal.SIGTERM:
            # Let the process exit without reaping it, as when a native CLI
            # returns its last answer just before the caller begins cleanup.
            send(group, signal.SIGKILL)
            time.sleep(0.05)
        send(group, sig)

    monkeypatch.setattr(os, "killpg", exit_before_signal)
    with probe_process(
        [sys.executable, "-S", "-c", "print('ready',flush=True);input()"], env=dict(os.environ), cwd=tmp_path
    ) as process:
        assert process.stdout
        assert process.stdout.readline().strip() == "ready"
    assert not _alive(process.pid)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin-only exit race handling")
def test_live_group_permission_error_remains_visible(tmp_path, monkeypatch):
    def denied(_group, _sig):
        raise PermissionError("persistent denial")  # noqa: TRY003

    monkeypatch.setattr(os, "killpg", denied)
    with (
        pytest.raises(PermissionError, match="persistent denial"),
        probe_process(
            [sys.executable, "-S", "-c", "print('ready',flush=True);input()"], env=dict(os.environ), cwd=tmp_path
        ) as process,
    ):
        assert process.stdout
        assert process.stdout.readline().strip() == "ready"
