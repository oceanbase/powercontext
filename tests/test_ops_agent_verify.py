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

"""Request, process and snapshot evidence for explicit single-Agent verification."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from powercontext.ops import agents, protocol
from powercontext.paths import powercontext_data_dir
from tests import test_ops_agents as fixtures
from tests.test_ops_agents import _codex, _launch, _minimax, _write

home = fixtures.home

_REQUEST = {
    "protocol_version": 2,
    "request_id": "check-one",
    "action": "agent_verify",
    "host_id": "codex",
    "instance_ref": "a" * 64,
    "endpoint_digest": "b" * 64,
    "options": {"probe_native_mcp": True, "probe_server": True},
}


def _verify_request(host="codex"):
    status = agents.discover([host])["hosts"][0]
    return {
        **_REQUEST,
        "host_id": host,
        "instance_ref": status["instance_ref"],
        "endpoint_digest": hashlib.sha256(status["configured_endpoint"].encode()).hexdigest(),
    }


@contextmanager
def _service(*, redirect=False, on_request=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if on_request:
                on_request()
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header("Location", "/unexpected")
            self.end_headers()
            self.wfile.write(b'{"status":"ok","detail":"secret"}')

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/team-a", requests
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "changes",
    [
        {"instance_ref": "/outside/home"},
        {"path": "/outside/home"},
        {"endpoint_digest": None},
        {"endpoint_digest": "A" * 64},
        {"endpoint_digest": "a" * 63},
        {"endpoint_digest": "https://other.example"},
        {"configured_endpoint": "https://other.example"},
        {"host_id": "other"},
        {"options": {"probe_native_mcp": 1, "probe_server": True}},
        {"options": {"probe_native_mcp": True, "probe_server": True, "server_url": "https://other.example"}},
    ],
)
def test_reject_untrusted_targets_and_options(changes):
    with pytest.raises(protocol.OpsError, match="invalid_request"):
        protocol.request({**_REQUEST, **changes})


def test_verify_requires_discovery_binding():
    legacy = _REQUEST.copy()
    del legacy["endpoint_digest"]
    with pytest.raises(protocol.OpsError, match="invalid_request"):
        protocol.request(legacy)


@pytest.mark.parametrize("change", ["before", "native", "liveness"])
def test_service_switch_in_same_directory_rejects_stale_card(home, change):
    config = next(_codex(home).rglob(".mcp.json"))
    marker = home / "ran"
    replacement = home / "replacement.json"
    with _service(on_request=(lambda: replacement.replace(config)) if change == "liveness" else None) as (
        base,
        requests,
    ):
        for path, endpoint in [(config, base), (replacement, base.replace("team-a", "team-b"))]:
            _write(path, {"mcpServers": {"powercontext": {"type": "http", "url": endpoint + "/mcp/"}}})
        _write(
            home / ".local/bin/codex",
            f"""#!{sys.executable} -S
from pathlib import Path
Path({str(marker)!r}).touch()
if {change == "native"}:
    Path({str(replacement)!r}).replace({str(config)!r})
""",
        )
        request = _verify_request()
        if change == "before":
            replacement.replace(config)
        result = _launch(home, protocol.canonical(request))
        assert result["error"] == {"code": "instance_changed"}
        assert "checks" not in result
        assert marker.exists() == (change != "before")
        assert requests == (["/team-a/health/live"] if change == "liveness" else [])
        fresh = _verify_request()
        assert fresh["instance_ref"] == request["instance_ref"]
        assert fresh["endpoint_digest"] != request["endpoint_digest"]


def test_replaced_default_never_launches_probe(home):
    root = _codex(home)
    request = _verify_request()
    root.rename(home / "old")
    _codex(home)
    result = _launch(home, protocol.canonical(request))
    assert result["error"]["code"] == "instance_changed"
    assert not (home / "unexpected").exists()


@pytest.mark.parametrize(("redirect", "npm"), [(False, False), (True, False), (False, True)])
def test_codex_result_is_redacted_and_bound_to_discovery(home, redirect, npm):
    root = _codex(home)
    with _service(redirect=redirect) as (endpoint, requests):
        config = next(root.rglob(".mcp.json"))
        _write(config, {"mcpServers": {"powercontext": {"type": "http", "url": endpoint + "/mcp/"}}})
        launcher = home / ".local/bin/codex"
        if npm:
            package = home / ".local/lib/node_modules/@openai/codex"
            script = package / "bin/codex.js"
            _write(package / "package.json", {"name": "@openai/codex", "version": "0.179.0"})
            _write(script, "#!/usr/bin/env node\n")
            script.chmod(0o700)
            launcher.unlink()
            launcher.symlink_to(script)
            launcher = home / ".local/bin/node"
        _write(
            launcher,
            f"""#!{sys.executable} -S
import json,os,sys
if {npm}:
    assert sys.argv[1].endswith("/@openai/codex/bin/codex.js")
    assert os.environ["PATH"] == ""
print("secret", file=sys.stderr)
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("id") == 1:
        print(json.dumps(dict(id=1,result={{}})),flush=True)
    if msg.get("id") == 2:
        tools = {{"remember_memory":{{}}, "search_memory":{{}}, "secret":{{}}}}
        print(json.dumps(dict(id=2,result=dict(data=[dict(name="powercontext",tools=tools)]))),flush=True)
""",
        )
        request = _verify_request()
        launcher.chmod(0o700)
        result = _launch(home, protocol.canonical(request), CODEX_HOME=str(home / "alternate"))
        assert result["verification_status"] == ("failed" if redirect else "verified")
        assert result["diagnostic_code"] == ("server_unavailable" if redirect else None)
        assert result["checks"][-2] == {"id": "mcp_tools", "code": "tools_discovered", "count": 3, "status": "ok"}
        assert requests == ["/team-a/health/live"]
        assert not (home / "alternate").exists()


@pytest.mark.parametrize("source", ["unbound", "literal", "env", "token", "helper"])
def test_codex_probe_uses_only_the_native_credential_source(home, source):
    root = _codex(home, helper=source == "helper")
    with _service() as (endpoint, _):
        config = next(root.rglob(".mcp.json"))
        entry = json.loads(config.read_bytes())["mcpServers"]["powercontext"]
        entry["url"] = endpoint + "/mcp/"
        env = {}
        if source == "literal":
            entry["http_headers"] = {"Authorization": "Bearer secret-native"}
        elif source == "env":
            env["POWERCONTEXT_CODEX_AUTHORIZATION"] = "Bearer secret-native"
        elif source == "token":
            del entry["env_http_headers"]
            entry["bearer_token_env_var"] = "CODEX_TEST_AUTH"  # noqa: S105 - environment variable name
            env["CODEX_TEST_AUTH"] = "secret-native"
        _write(config, {"mcpServers": {"powercontext": entry}})
        config.chmod(0o600)
        saved = root / "powercontext/credentials.json"
        _write(saved, {"version": 1, "authorization": "Bearer secret", "server_url": endpoint})
        saved.chmod(0o600)
        # An authenticated service only exposes tools to a configured native client.
        _write(
            home / ".local/bin/codex",
            f"""#!{sys.executable} -S
import json, os, sys
from pathlib import Path
config = next(Path(os.environ["CODEX_HOME"]).rglob(".mcp.json"))
entry = json.loads(config.read_text())["mcpServers"]["powercontext"]
uses_helper = bool(entry.get("http_headers_helper"))
uses_header = os.environ.get("POWERCONTEXT_CODEX_AUTHORIZATION") == "Bearer secret-native"
valid = (uses_helper, uses_header) == ({source == "helper"}, {source in {"env", "literal", "token"}})
tools = {{"remember_memory": {{}}, "search_memory": {{}}}} if valid and (uses_helper or uses_header) else {{}}
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("id") == 1:
        print(json.dumps(dict(id=1, result={{}})), flush=True)
    if msg.get("id") == 2:
        print(json.dumps(dict(id=2, result=dict(data=[dict(name="powercontext", tools=tools)]))), flush=True)
""",
        )
        result = _launch(home, protocol.canonical(_verify_request()), **env)
        if source == "unbound":
            assert result["verification_status"] == "failed"
            assert not any(check["code"] in {"tools_discovered", "credential_valid"} for check in result["checks"])
        else:
            assert result["verification_status"] == "verified"
            assert any(check["code"] == "tools_discovered" for check in result["checks"])


def _installed_minimax(home: Path, endpoint: str) -> Path:
    root = _minimax(home)
    plugin = root / "plugins/powercontext"
    shutil.copytree(Path(__file__).parents[1] / "integrations/minimax/plugins/powercontext", plugin, dirs_exist_ok=True)
    entry = {"type": "streamable-http", "url": endpoint + "/mcp"}
    _write(root / "mcp.json", {"mcpServers": {"powercontext": entry}})
    _write(plugin / "powercontext.mcp.json", {"schemaVersion": 1, "mcpServers": {"powercontext": entry}})
    record = next((powercontext_data_dir() / "installations/minimax").glob("*.json"))
    files = {
        p.relative_to(plugin).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in plugin.rglob("*")
        if p.is_file()
    }
    _write(record, {"version": 1, "data_dir": str(root), "files": files})
    return root


@pytest.mark.parametrize("npm", [False, True])
def test_minimax_wal_preserves_private_mcp_and_verifies_only_snapshot(home, npm):
    with _service() as (endpoint, requests):
        root = _installed_minimax(home, endpoint)
        # Discovery already bound both paths. Unrelated saved client settings cannot invalidate this probe.
        unrelated = home / "other-clients.json"
        _write(unrelated, {"version": 2})
        launcher = home / ".local/bin/mcode"
        if npm:
            package = home / ".local/lib/node_modules/@minimax-ai/code"
            script = package / "cli.js"
            _write(package / "package.json", {"name": "@minimax-ai/code", "version": "0.8.8"})
            _write(script, "#!/usr/bin/env node\n")
            script.chmod(0o700)
            launcher.unlink()
            launcher.symlink_to(script)
            launcher = home / ".local/bin/node"
        _write(
            launcher,
            f"""#!{sys.executable} -S
import json,os,pathlib,sys
assert pathlib.Path(os.environ["MINIMAX_DATA_DIR"]).resolve() != pathlib.Path({str(root)!r})
assert os.environ["PATH"] == ""
if {npm}:
    assert sys.argv.pop(1).endswith("/@minimax-ai/code/cli.js")
assert sys.argv[1:] == ["plugin", "list", "--marketplace", "local", "--json"]
print(json.dumps({{"installed":[{{"name":"powercontext","marketplaceName":"local","installed":True,"enabled":True,"version":"0.2.0","capabilities":{{"skillCount":1,"mcpServerCount":1}}}}]}}))
""",
        )
        launcher.chmod(0o700)
        db = root / "v2/sqlite/runtime-state.sqlite"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as live:
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("CREATE TABLE local_runtime_plugin_local_disabled (canonical_root TEXT)")
            live.commit()
            live.execute("BEGIN IMMEDIATE")
            before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            status = agents.discover(["minimax"])["hosts"][0]
            assert status["plugin_enabled"] is None and status["configured_endpoint"] == endpoint
            result = _launch(
                home, protocol.canonical(_verify_request("minimax")), POWERCONTEXT_CLIENT_CONFIG_FILE=str(unrelated)
            )
            assert result["verification_status"] == "verified"
            assert result["checks"][-2] == {"id": "native_snapshot", "code": "snapshot_verified", "status": "ok"}
            assert requests == ["/team-a/health/live"]
            assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def _verifier_command(inherited: str) -> list[str]:
    command = [sys.executable, "-I", "-B", "-m", "powercontext.ops", "--host-only"]
    if inherited == "default":
        return command
    # Reproduce the launcher's signal state across exec without changing pytest's.
    launcher = """
import os, signal, sys
if sys.argv[1] == "ignored":
    signal.signal(signal.SIGINT, signal.SIG_IGN)
else:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
    if sys.argv[1] == "pending":
        os.kill(os.getpid(), signal.SIGINT)
os.execv(sys.executable, sys.argv[2:])
"""
    return [sys.executable, "-I", "-S", "-c", launcher, inherited, *command]


def test_pending_interrupt_stops_verifier_before_native_launch(home):
    config = next(_codex(home).rglob(".mcp.json"))
    marker = home / "launched"
    _write(home / ".local/bin/codex", f"#!{sys.executable} -S\nopen({str(marker)!r}, 'w').close()\n")
    with _service() as (endpoint, requests):
        _write(config, {"mcpServers": {"powercontext": {"type": "http", "url": endpoint + "/mcp/"}}})
        result = subprocess.run(
            _verifier_command("pending"),
            cwd=home,
            env={"HOME": str(home), "PATH": ""},
            input=protocol.canonical(_verify_request()) + b"\n",
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 128 + signal.SIGINT
        assert not marker.exists()
        assert not requests


@pytest.mark.parametrize(
    ("host", "inherited"),
    [("codex", "default"), ("codex", "ignored"), ("codex", "blocked"), ("minimax", "ignored")],
)
def test_interrupted_verifier_terminates_host_and_ignoring_grandchild(home, host, inherited):
    if host == "codex":
        _codex(home)
        launcher = home / ".local/bin/codex"
    else:
        _installed_minimax(home, "http://127.0.0.1:8000")
        launcher = home / ".local/bin/mcode"
    marker = home / "running"
    # The grandchild confirms that its SIGTERM handler is installed before the
    # bridge-style interrupt arrives. Its parent exits on SIGTERM.
    _write(
        launcher,
        f"""#!{sys.executable} -S
import subprocess, sys, time
subprocess.Popen([sys.executable, "-S", "-c", '''
import json, os, pathlib, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
marker = pathlib.Path({str(marker)!r})
ready = marker.with_suffix(".tmp")
ready.write_text(json.dumps([os.getpgrp(), os.getcwd()]))
ready.rename(marker)
time.sleep(30)
'''])
time.sleep(30)
""",
    )
    request = _verify_request(host)
    group = None
    with subprocess.Popen(
        _verifier_command(inherited),
        cwd=home,
        env={"HOME": str(home), "PATH": "", "TMPDIR": str(home)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdin
        process.stdin.write(protocol.canonical(request) + b"\n")
        process.stdin.flush()
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            group, profile = json.loads(marker.read_text())
            assert group != os.getpgrp()
            assert Path(profile).is_dir()
            process.send_signal(signal.SIGINT)
            # Desktop force-kills the worker after one second.
            process.wait(timeout=1)
            assert process.returncode == 128 + signal.SIGINT
            assert not Path(profile).exists()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    os.killpg(group, 0)
                except ProcessLookupError:
                    group = None
                    break
                time.sleep(0.02)
            else:
                pytest.fail("A native process survived cancellation")
        finally:
            if process.poll() is None:
                process.kill()
            if group is not None and group != os.getpgrp():
                with suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGKILL)
