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

"""Run the setup-managed Codex credential helper without a plugin cache."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from powercontext.cli.authorization import write_stored_authorization
from powercontext.cli.codex_binding import BINDING_ENV, binding
from powercontext.cli.codex_headers import AUTH_ENV, helper_path


def _headers(home: Path, url: str | None, *, override: bool = False) -> subprocess.CompletedProcess[str]:
    env = {"CODEX_HOME": str(home), "PATH": os.environ["PATH"]}
    if url:
        env[BINDING_ENV] = binding(home, url)
    if override:
        env[AUTH_ENV] = "Bearer explicit"
    return subprocess.run(
        [str(helper_path())],
        cwd=home,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )


def test_codex_headers_use_the_selected_home_even_after_another_setup(tmp_path):
    clients = tmp_path / "clients.json"
    homes = {tmp_path / "first": "http://127.0.0.1:17429", tmp_path / "second": "https://example.test/base"}
    for home, url in homes.items():
        home.mkdir()
        (home / "config.toml").write_text(f'[mcp_servers.powercontext]\nurl = "{url}/mcp/"\n')
        clients.write_text(json.dumps({"version": 1, "hosts": {"codex": {"server_url": url}}}))
        write_stored_authorization(home / "powercontext/credentials.json", server_url=url, value=home.name)

    for home, url in homes.items():
        result = _headers(home, url)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"Authorization": f"Bearer {home.name}"}

    home = tmp_path / "first"
    for override in (False, True):
        revoked = _headers(home, None, override=override)
        assert revoked.returncode != 0
        assert not revoked.stdout and not revoked.stderr
    assert json.loads(_headers(home, homes[home], override=True).stdout) == {"Authorization": "Bearer explicit"}
    updated = "http://127.0.0.1:18080"
    (home / "config.toml").write_text(f'[mcp_servers.powercontext]\nurl = "{updated}/mcp/"\n')
    stale = _headers(home, homes[home])
    assert stale.returncode != 0
    assert not stale.stdout and not stale.stderr
    # A new setup may keep the old credential on disk even when the new Server allows anonymous access.
    current = _headers(home, updated)
    assert current.returncode == 0, current.stderr
    assert json.loads(current.stdout) == {}


@pytest.mark.parametrize("saved", ["http://one.test", "http://two.test"])
def test_codex_headers_require_consent_for_the_same_plaintext_server(tmp_path, saved):
    url = "http://one.test"
    (tmp_path / "powercontext").mkdir()
    (tmp_path / "powercontext/transport.json").write_text(
        json.dumps({
            "managed_by": "powercontext setup codex",
            "version": 1,
            "server_url": saved,
            "allow_insecure_http": True,
        })
    )
    (tmp_path / "config.toml").write_text(f'[mcp_servers.powercontext]\nurl = "{url}/mcp/"\n')
    write_stored_authorization(tmp_path / "powercontext/credentials.json", server_url=url, value="example")
    result = _headers(tmp_path, url)
    if saved == url:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"Authorization": "Bearer example"}
    else:
        assert result.returncode != 0
        assert not result.stdout and not result.stderr
