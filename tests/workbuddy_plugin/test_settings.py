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

"""The Server address and credential that the Hook and the scope resolver take from setup and the environment."""

from __future__ import annotations

import importlib
import json
import os
import shutil
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from powercontext.cli.authorization import credential_path, write_stored_authorization

HOOKS = Path(__file__).resolve().parents[2] / "integrations/workbuddy/plugins/powercontext/hooks"
SAVED_URL = "https://memory.example"
SAVED_AUTHORIZATION = "Bearer saved-token"


@pytest.fixture
def settings_module(plugin_imports: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    """Load the settings from where setup installs them."""

    hooks = tmp_path / "workbuddy" / "hooks"
    shutil.copytree(HOOKS, hooks, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.syspath_prepend(hooks)
    return importlib.import_module("workbuddy_settings")


@pytest.fixture
def credential(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Leave the address and credential where setup saves them.

    Only setup sees ``WORKBUDDY_HOME``: WorkBuddy does not define it, so the environment of a Hook may lack it.
    """

    (tmp_path / "clients.json").write_text(
        json.dumps({"version": 1, "hosts": {"workbuddy": {"server_url": SAVED_URL, "allow_insecure_http": False}}}),
        encoding="utf-8",
    )
    with monkeypatch.context() as setup:
        setup.setenv("WORKBUDDY_HOME", str(tmp_path / "workbuddy"))
        path = credential_path("workbuddy")
    write_stored_authorization(path, server_url=SAVED_URL, value=SAVED_AUTHORIZATION)
    return path


def _load(settings_module: ModuleType) -> Any:
    return settings_module.WorkBuddyPluginSettings.from_environment()


@pytest.mark.usefixtures("credential")
@pytest.mark.parametrize(
    ("environment", "server_url", "authorization"),
    [
        pytest.param({}, SAVED_URL, SAVED_AUTHORIZATION, id="setup-only"),
        pytest.param(
            {"POWERCONTEXT_CLIENT_SERVER_URL": "https://shared.example"},
            SAVED_URL,
            SAVED_AUTHORIZATION,
            id="shared-variable-does-not-move-the-hook-away-from-the-mcp-entry",
        ),
        pytest.param(
            {"POWERCONTEXT_WORKBUDDY_SERVER_URL": "https://other.example"},
            "https://other.example",
            None,
            id="credential-stays-with-its-server",
        ),
        pytest.param(
            {"POWERCONTEXT_WORKBUDDY_SERVER_URL": "https://MEMORY.example:443/mcp/"},
            "https://MEMORY.example:443",
            SAVED_AUTHORIZATION,
            id="same-server-written-differently",
        ),
        pytest.param(
            {"POWERCONTEXT_WORKBUDDY_AUTHORIZATION": "Bearer environment-token"},
            SAVED_URL,
            "Bearer environment-token",
            id="variable-overrides-the-saved-credential",
        ),
        pytest.param(
            {"POWERCONTEXT_WORKBUDDY_AUTHORIZATION": " "},
            SAVED_URL,
            SAVED_AUTHORIZATION,
            id="blank-variable",
        ),
    ],
)
def test_environment_overrides_what_setup_saved(
    settings_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str],
    server_url: str,
    authorization: str | None,
) -> None:
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    settings = _load(settings_module)

    assert (settings.server_url, settings.authorization) == (server_url, authorization)


def test_shared_address_applies_without_a_saved_one(
    settings_module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual installation has no saved connection."""

    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "https://shared.example")

    settings = _load(settings_module)

    assert (settings.server_url, settings.authorization) == ("https://shared.example", None)


@pytest.mark.parametrize(
    "record",
    [
        "not json",
        "[]",
        json.dumps({"version": 2, "server_url": SAVED_URL, "authorization": SAVED_AUTHORIZATION}),
        json.dumps({"version": 1, "authorization": SAVED_AUTHORIZATION}),
        json.dumps({"version": 1, "server_url": "not a url", "authorization": SAVED_AUTHORIZATION}),
        json.dumps({"version": 1, "server_url": SAVED_URL, "authorization": "Basic saved-token"}),
        json.dumps({"version": 1, "server_url": SAVED_URL, "authorization": "Bearer saved-token\n"}),
    ],
)
def test_invalid_credential_record_is_ignored(settings_module: ModuleType, credential: Path, record: str) -> None:
    credential.write_text(record, encoding="utf-8")

    assert _load(settings_module).authorization is None


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX file modes")
@pytest.mark.parametrize("mode", [0o640, 0o604])
def test_credential_that_other_users_can_read_is_ignored(
    settings_module: ModuleType, credential: Path, mode: int
) -> None:
    credential.chmod(mode)

    assert _load(settings_module).authorization is None


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks requires Windows privileges")
def test_symlinked_credential_is_ignored(settings_module: ModuleType, credential: Path) -> None:
    target = credential.replace(credential.with_name("elsewhere.json"))
    credential.symlink_to(target)

    assert _load(settings_module).authorization is None
