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

"""Cross-host workspace Scope binding resolution, legacy fallback, and dual-key clearing against a real Server."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import uvicorn
from typer.testing import CliRunner

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.cli.app import create_cli
from powercontext.client import PowerContextClient
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from tests.e2e.server_startup import wait_for_server_startup
from tests.git_worktree_support import make_git_layout

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CLAUDE_SCRIPT = PROJECT_ROOT / "integrations/claude-code/plugins/powercontext/scripts/workspace_scope.py"
CODEX_PLUGIN = PROJECT_ROOT / "integrations/codex/plugins/powercontext"
WORKBUDDY_SCRIPT = PROJECT_ROOT / "integrations/workbuddy/plugins/powercontext/scripts/workspace_scope.py"
ZCODE_PLUGIN = PROJECT_ROOT / "integrations/zcode/plugins/powercontext"
KIMI_PLUGIN = PROJECT_ROOT / "integrations/kimi-code/plugins/powercontext"
DSH_SCOPE = PROJECT_ROOT / "integrations/dsh/plugins/powercontext/src/scope.ts"
OPENCODE_SCOPE = PROJECT_ROOT / "integrations/opencode/plugins/powercontext/src/scope.ts"
PI_SCOPE = PROJECT_ROOT / "integrations/pi/plugins/powercontext/src/scope.ts"
HERMES_PACKAGE = PROJECT_ROOT / "integrations/hermes/plugins/powercontext"
BUB_SRC = PROJECT_ROOT / "integrations/bub/src"


def _load_package_module(package_name: str, package_dir: Path, module_name: str) -> Any:
    full_name = f"{package_name}.{module_name}"
    if package_name not in sys.modules:
        pkg_mod = types.ModuleType(package_name)
        pkg_mod.__path__ = [str(package_dir)]
        pkg_mod.__package__ = package_name
        sys.modules[package_name] = pkg_mod
    spec = importlib.util.spec_from_file_location(full_name, package_dir / f"{module_name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _resolve_ts_hosts(node: str, base_url: str, cwd: Path) -> dict[str, str]:
    script = """
const [baseUrl, cwd, dshUri, opencodeUri, piUri] = process.argv.slice(1);
const client = {
  async request(operation, payload) {
    if (operation !== 'resolve_scope_binding') throw new Error(operation);
    const res = await fetch(baseUrl + '/v1/scope-bindings/resolve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    return { status: res.status, value: await res.json() };
  },
};
const dsh = await import(dshUri);
const opencode = await import(opencodeUri);
const pi = await import(piUri);
console.log(JSON.stringify({
  dsh: await dsh.resolveScopeId(client, cwd),
  opencode: await opencode.resolveScopeId(client, { cwd }),
  pi: await pi.resolveScopeId(client, cwd),
}));
"""
    completed = subprocess.run(
        [
            node,
            "--input-type=module",
            "-e",
            script,
            base_url,
            str(cwd),
            DSH_SCOPE.as_uri(),
            OPENCODE_SCOPE.as_uri(),
            PI_SCOPE.as_uri(),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(completed.stdout)


def _seed_all_legacy_bindings(http: httpx.Client, checkout: Path, subdir: Path) -> None:
    git_root_id = hashlib.sha256(os.fsencode(checkout.resolve())).hexdigest()
    zcode_root_id = hashlib.sha256(str(checkout.resolve()).encode("utf-8")).hexdigest()
    realpath_sub_id = hashlib.sha256(os.fsencode(subdir.resolve())).hexdigest()
    bub_sub_id = hashlib.sha256(str(subdir.resolve()).encode("utf-8")).hexdigest()
    kimi_sub_id = hashlib.sha256(os.path.realpath(subdir).encode("utf-8")).hexdigest()
    resolved_sub_id = hashlib.sha256(os.path.abspath(subdir).encode("utf-8")).hexdigest()
    legacy_seeds = {
        "claude-code": git_root_id,
        "codex": git_root_id,
        "workbuddy": git_root_id,
        "zcode": zcode_root_id,
        "hermes": realpath_sub_id,
        "bub": bub_sub_id,
        "kimi-code": kimi_sub_id,
        "dsh": resolved_sub_id,
        "opencode": resolved_sub_id,
        "pi": resolved_sub_id,
    }
    for host_name, ext_id in legacy_seeds.items():
        scope_resp = http.post(
            "/v1/scopes",
            json={
                "title": f"legacy-seed-{host_name}",
                "summary": "Legacy workspace binding seed",
                "idempotency_key": f"legacy-seed-{host_name}",
            },
        )
        scope_resp.raise_for_status()
        http.put(
            "/v1/scope-bindings",
            json={
                "key": {"integration": host_name, "kind": "workspace", "external_id": ext_id},
                "scope_id": scope_resp.json()["scope_id"],
            },
        ).raise_for_status()


def test_shared_workspace_binding_resolves_across_all_hosts_and_preserves_legacy_bindings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise JS and TS workspace Scope resolvers")

    layout = make_git_layout(tmp_path / "git", monkeypatch)
    subdir = layout.checkout / "packages" / "web"
    subdir.mkdir(parents=True)
    worktree_subdir = layout.worktree / "packages" / "web"
    worktree_subdir.mkdir(parents=True)
    symlink_root = tmp_path / "repo-link"
    symlink_root.symlink_to(layout.checkout, target_is_directory=True)
    symlink_subdir = symlink_root / "packages" / "web"

    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'shared-scope.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    host, port = listener.getsockname()
    base_url = f"http://{host}:{port}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()

    codex_copy = tmp_path / "codex-plugin"
    shutil.copytree(CODEX_PLUGIN, codex_copy)
    codex_mcp = json.loads((codex_copy / ".mcp.json").read_text(encoding="utf-8"))
    codex_mcp["mcpServers"]["powercontext"]["url"] = f"{base_url}/mcp"
    (codex_copy / ".mcp.json").write_text(json.dumps(codex_mcp), encoding="utf-8")
    codex_script = codex_copy / "scripts/scope_binding.py"

    kimi_copy = tmp_path / "kimi-plugin"
    shutil.copytree(KIMI_PLUGIN, kimi_copy)
    (kimi_copy / "powercontext.json").write_text(
        json.dumps({"server_url": base_url, "scope_id": None, "capture_prompts": True, "use_token": False}),
        encoding="utf-8",
    )

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("POWERCONTEXT_") and not key.upper().endswith("_PROXY")
    }
    env.update(
        NO_PROXY="127.0.0.1,localhost,::1",
        POWERCONTEXT_CLIENT_CONFIG_FILE=str(tmp_path / "clients.json"),
        CLAUDE_CONFIG_DIR=str(tmp_path / "claude-config"),
        CODEX_HOME=str(tmp_path / "codex-home"),
        WORKBUDDY_HOME=str(tmp_path / "workbuddy-home"),
        ZCODE_PLUGIN_DATA=str(tmp_path / "zcode-data"),
        POWERCONTEXT_CLAUDE_SERVER_URL=base_url,
        POWERCONTEXT_WORKBUDDY_SERVER_URL=base_url,
        POWERCONTEXT_ZCODE_SERVER_URL=base_url,
    )

    hermes_provider_mod = _load_package_module("_test_hermes_e2e_pkg", HERMES_PACKAGE, "provider")
    bub_scope_mod = _load_package_module("powercontext_bub", BUB_SRC / "powercontext_bub", "scope")

    def create_scope(http: httpx.Client, title: str) -> str:
        response = http.post(
            "/v1/scopes",
            json={"title": title, "summary": "Cross-host workspace binding test", "idempotency_key": title},
        )
        response.raise_for_status()
        return response.json()["scope_id"]

    def run_py_script(script: Path, *args: str) -> str:
        completed = subprocess.run(
            [sys.executable, str(script), *args],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        return completed.stdout.strip()

    def run_zcode_scope(action: str, cwd: Path, *extra: str) -> dict[str, Any]:
        completed = subprocess.run(
            [node, str(ZCODE_PLUGIN / "scripts/scope.mjs"), action, "--cwd", str(cwd), *extra],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        return json.loads(completed.stdout)

    def run_kimi_scope(action: str, cwd: Path, *extra: str) -> dict[str, Any]:
        completed = subprocess.run(
            [node, str(kimi_copy / "scripts/scope.mjs"), action, "--cwd", str(cwd), *extra],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        return json.loads(completed.stdout)

    def resolve_bub_and_hermes(cwd: Path) -> tuple[str, str]:
        async def _bub() -> str:
            async with PowerContextClient(base_url=base_url) as client:
                return await bub_scope_mod.resolve_scope_id(
                    client,
                    explicit_scope_id=None,
                    binding_keys=bub_scope_mod.workspace_binding_keys(cwd),
                )

        provider = hermes_provider_mod.PowerContextMemoryProvider(config={"base_url": base_url})
        provider.initialize(
            f"hermes-{uuid4().hex}",
            hermes_home=str(tmp_path / "hermes-home"),
            cwd=str(cwd),
        )
        hermes_scope = provider._scope_id
        assert isinstance(hermes_scope, str)
        return asyncio.run(_bub()), hermes_scope

    def resolve_all_hosts(cwd: Path) -> dict[str, str]:
        ts_results = _resolve_ts_hosts(node, base_url, cwd)
        bub_id, hermes_id = resolve_bub_and_hermes(cwd)
        cli_res = CliRunner().invoke(
            create_cli(),
            ["--server-url", base_url, "--json", "scope", "resolve", "--integration", "opencode", "--cwd", str(cwd)],
        )
        assert cli_res.exit_code == 0, cli_res.output
        cli_doc = json.loads(cli_res.output)
        return {
            "claude-code": run_py_script(CLAUDE_SCRIPT, "--cwd", str(cwd)),
            "codex": run_py_script(codex_script, "--cwd", str(cwd)),
            "workbuddy": run_py_script(WORKBUDDY_SCRIPT, "--cwd", str(cwd)),
            "zcode": run_zcode_scope("resolve", cwd)["scope_id"],
            "kimi-code": run_kimi_scope("resolve", cwd)["scope_id"],
            "bub": bub_id,
            "hermes": hermes_id,
            "cli-opencode": cli_doc["scope_id"],
            **ts_results,
        }

    try:
        wait_for_server_startup(server, thread)
        with httpx.Client(base_url=base_url, timeout=10) as http:
            default_scope = http.post("/v1/scope-bindings/resolve", json={"binding_keys": []}).json()["scope_id"]
            main_scope = create_scope(http, "shared-main")
            worktree_scope = create_scope(http, "shared-worktree")
            legacy_pi_scope = create_scope(http, "legacy-pi-subdir")
            legacy_claude_scope = create_scope(http, "legacy-claude-root")

            # 1. Seed pre-existing per-host legacy bindings and confirm backward compatibility.
            pi_legacy_id = hashlib.sha256(os.path.abspath(subdir).encode()).hexdigest()
            claude_legacy_id = hashlib.sha256(os.fsencode(layout.checkout.resolve())).hexdigest()
            http.put(
                "/v1/scope-bindings",
                json={
                    "key": {"integration": "pi", "kind": "workspace", "external_id": pi_legacy_id},
                    "scope_id": legacy_pi_scope,
                },
            ).raise_for_status()
            http.put(
                "/v1/scope-bindings",
                json={
                    "key": {"integration": "claude-code", "kind": "workspace", "external_id": claude_legacy_id},
                    "scope_id": legacy_claude_scope,
                },
            ).raise_for_status()

            assert _resolve_ts_hosts(node, base_url, subdir)["pi"] == legacy_pi_scope
            claude_diag_legacy = json.loads(run_py_script(CLAUDE_SCRIPT, "--cwd", str(subdir), "--diagnose"))
            assert claude_diag_legacy["scope_id"] == legacy_claude_scope
            assert claude_diag_legacy["matched_key"] == {
                "integration": "claude-code",
                "kind": "workspace",
                "external_id": claude_legacy_id,
            }

            # 2. Bind once via Codex from a symlinked subdirectory; every host resolves main_scope everywhere.
            assert run_py_script(codex_script, "--cwd", str(symlink_subdir), "--bind-scope", main_scope) == main_scope

            for target_dir in (layout.checkout, subdir, symlink_subdir, worktree_subdir):
                resolved = resolve_all_hosts(target_dir)
                assert set(resolved.values()) == {main_scope}, (target_dir, resolved)

            # Verify diagnostics report shared:workspace as the winning key.
            codex_diag = json.loads(run_py_script(codex_script, "--cwd", str(subdir), "--diagnose"))
            assert codex_diag["scope_id"] == main_scope
            assert codex_diag["source"] == "binding"
            assert codex_diag["matched_key"]["integration"] == "shared"

            zcode_doc = json.loads(
                subprocess.run(
                    [node, str(ZCODE_PLUGIN / "scripts/doctor.mjs")],
                    cwd=subdir,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                ).stdout
            )
            assert zcode_doc["checks"]["scope_probe"]["matched_key"] == "shared:workspace"
            assert zcode_doc["checks"]["scope_probe"]["root_source"] == "git_root"

            kimi_doc = json.loads(
                subprocess.run(
                    [node, str(kimi_copy / "scripts/doctor.mjs"), "--cwd", str(subdir)],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                ).stdout
            )
            assert kimi_doc["checks"]["scope"]["checks"]["matched_key"] == "shared:workspace"
            assert kimi_doc["checks"]["scope"]["checks"]["root_source"] == "git_root"

            # 3. A linked worktree's own shared binding overrides the main checkout across all hosts.
            assert run_zcode_scope("bind", worktree_subdir, "--scope-id", worktree_scope)["scope_id"] == worktree_scope
            assert set(resolve_all_hosts(worktree_subdir).values()) == {worktree_scope}
            assert set(resolve_all_hosts(subdir).values()) == {main_scope}

            # Removing the linked worktree directory from disk still lets offline CLI clear --cwd remove its binding.
            shutil.rmtree(layout.worktree)
            clear_deleted_wt = CliRunner().invoke(
                create_cli(),
                [
                    "--server-url",
                    base_url,
                    "--json",
                    "scope",
                    "binding",
                    "clear",
                    "--cwd",
                    str(layout.worktree),
                ],
            )
            assert clear_deleted_wt.exit_code == 0, clear_deleted_wt.output
            assert json.loads(clear_deleted_wt.output)["cleared"] is True

            # 4. Scoped clear (--integration claude-code) clears shared + claude-code while preserving Pi's subdir legacy key.
            clear_claude = CliRunner().invoke(
                create_cli(),
                [
                    "--server-url",
                    base_url,
                    "--json",
                    "scope",
                    "binding",
                    "clear",
                    "--integration",
                    "claude-code",
                    "--cwd",
                    str(subdir),
                ],
            )
            assert clear_claude.exit_code == 0, clear_claude.output
            assert json.loads(clear_claude.output)["cleared"] is True
            assert run_py_script(CLAUDE_SCRIPT, "--cwd", str(subdir)) == default_scope
            assert _resolve_ts_hosts(node, base_url, subdir)["pi"] == legacy_pi_scope

            # 5. Seed legacy bindings for all 10 workspace hosts and verify default clear --cwd sweeps every one.
            _seed_all_legacy_bindings(http, layout.checkout, subdir)
            seeded_resolved = resolve_all_hosts(subdir)
            assert default_scope not in set(seeded_resolved.values()), seeded_resolved

            clear_all_subdir = CliRunner().invoke(
                create_cli(),
                [
                    "--server-url",
                    base_url,
                    "--json",
                    "scope",
                    "binding",
                    "clear",
                    "--cwd",
                    str(subdir),
                ],
            )
            assert clear_all_subdir.exit_code == 0, clear_all_subdir.output
            assert json.loads(clear_all_subdir.output)["cleared"] is True
            swept_resolved = resolve_all_hosts(subdir)
            assert set(swept_resolved.values()) == {default_scope}, swept_resolved
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive()
