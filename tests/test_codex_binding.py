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

"""The Codex grant marker is owned by setup; the rest of the user's file is not."""

import codecs
import sys
from pathlib import Path

import pytest

from powercontext.cli.codex_binding import BINDING_ENV, binding, binding_updates
from powercontext.cli.installation import PluginSource, SetupError, publish


def test_unsupported_codex_stops_before_marketplace_changes(tmp_path, monkeypatch):
    from powercontext.cli import system

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(system, "_codex_path_executable", lambda: sys.executable)
    monkeypatch.setattr(system, "which", lambda _name: sys.executable)
    monkeypatch.setattr(system, "_codex_command", lambda *_args: [sys.executable, "-c", "print('codex-cli 0.167.2')"])
    monkeypatch.setattr(system, "_run_codex_json", lambda *_args: pytest.fail("unexpected marketplace change"))
    with pytest.raises(SetupError, match=r"0\.174\.0"):
        system.CodexInstaller().install(PluginSource("oceanbase/powercontext"))
    assert not (tmp_path / "config.toml").exists()
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize("original", [b"", b"# user\nOTHER=keep", codecs.BOM_UTF8 + b"OTHER=keep\r\n# comment\r\n"])
def test_codex_grant_round_trip(tmp_path: Path, original: bytes) -> None:
    path = tmp_path / ".env"
    path.write_bytes(original)
    first = "https://EXAMPLE.test:443/path/"
    publish(writes=binding_updates(tmp_path, first))
    contents = path.read_bytes()
    assert contents.endswith(original.removeprefix(codecs.BOM_UTF8))
    assert contents.startswith(codecs.BOM_UTF8) == original.startswith(codecs.BOM_UTF8)
    expected = binding(tmp_path, "https://example.test/path")
    assert f"{BINDING_ENV}={expected}" in contents.decode("utf-8-sig").splitlines()
    assert expected != binding(tmp_path / "another", first)
    assert not binding_updates(tmp_path, first)

    second = "http://127.0.0.1:18080"
    publish(writes=binding_updates(tmp_path, second))
    assert expected not in path.read_text()
    assert binding(tmp_path, second) in path.read_text()
    publish(writes=binding_updates(tmp_path, None))
    assert path.read_bytes() == original
    assert not binding_updates(tmp_path, None)


@pytest.mark.parametrize("owned", [False, True])
def test_codex_grant_refuses_conflicting_assignments(tmp_path: Path, owned: bool) -> None:
    path = tmp_path / ".env"
    url = "http://127.0.0.1:17429"
    if owned:
        publish(writes=binding_updates(tmp_path, url))
    with path.open("ab") as stream:
        stream.write(f"  export {BINDING_ENV} = private-value\n".encode())
    original = path.read_bytes()
    for operation in (url, None):
        with pytest.raises(SetupError) as exc:
            binding_updates(tmp_path, operation)
        assert "private-value" not in str(exc.value)
        assert path.read_bytes() == original


def test_codex_grant_does_not_replace_special_files(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.mkdir()
    with pytest.raises(SetupError):
        binding_updates(tmp_path, "http://127.0.0.1:17429")
    path.rmdir()
    try:
        path.symlink_to(tmp_path / "missing-target")
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(SetupError):
        binding_updates(tmp_path, "http://127.0.0.1:17429")
    assert path.is_symlink()
