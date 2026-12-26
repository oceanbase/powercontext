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

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
WORKBUDDY_ROOT = REPOSITORY_ROOT / "integrations" / "workbuddy"
PLUGIN_ROOT = WORKBUDDY_ROOT / "plugins" / "powercontext"
_PLUGIN_MODULE_NAMES = (
    "git_worktree",
    "powercontext_client_config",
    "powercontext_scope_binding",
    "prepared_context",
    "prompt_privacy",
    "workbuddy_settings",
    "workspace_scope",
)


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


@pytest.fixture
def plugin_imports() -> Iterator[None]:
    previous_path = list(sys.path)
    previous_modules = {name: sys.modules.get(name) for name in _PLUGIN_MODULE_NAMES}
    for name in _PLUGIN_MODULE_NAMES:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        yield
    finally:
        sys.path[:] = previous_path
        for name in _PLUGIN_MODULE_NAMES:
            sys.modules.pop(name, None)
        for name, module in previous_modules.items():
            if module is not None:
                sys.modules[name] = module


@pytest.fixture
def scope_module(plugin_imports: None) -> ModuleType:
    return _load_module("powercontext_workbuddy_scope", PLUGIN_ROOT / "scripts" / "workspace_scope.py")


@pytest.fixture
def hook_module(plugin_imports: None) -> ModuleType:
    return _load_module(
        "powercontext_workbuddy_hook",
        PLUGIN_ROOT / "hooks" / "workbuddy_powercontext_hook.py",
    )


@pytest.fixture(autouse=True)
def _isolated_plugin_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the plugin defaults under test rather than the host's environment and saved connection."""

    for name in tuple(os.environ):
        if name.startswith("POWERCONTEXT_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
