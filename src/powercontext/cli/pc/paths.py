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

"""Where ``pc`` keeps its configuration files.

Configuration lives beside the existing ``clients.json`` in ``~/.config/powercontext`` and can be moved with
``POWERCONTEXT_CONFIG_DIR``. Server data stays where :mod:`powercontext.paths` puts it, so the two never interact.
"""

from __future__ import annotations

import os
from pathlib import Path

from powercontext.paths import powercontext_data_dir

CONFIG_DIR_ENV = "POWERCONTEXT_CONFIG_DIR"
CORE_ENV_FILE = "core.env"
GATEWAY_ENV_FILE = "gateway.env"
LINKS_LEDGER_FILE = "links.json"


def config_dir() -> Path:
    """Return the ``pc`` configuration directory without creating it."""

    configured = os.environ.get(CONFIG_DIR_ENV)
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home() / ".config" / "powercontext"


def core_env_path() -> Path:
    """Return the environment file that ``pc`` passes to Core."""

    return config_dir() / CORE_ENV_FILE


def gateway_env_path() -> Path:
    """Return the environment file that holds only ``PC_GATEWAY_*`` settings."""

    return config_dir() / GATEWAY_ENV_FILE


def links_ledger_path() -> Path:
    """Return the ledger of everything ``pc link`` wrote, which ``pc unlink`` reads to undo exactly that."""

    return config_dir() / LINKS_LEDGER_FILE


def data_dir() -> Path:
    """Return the Server data directory, shared with ``powercontext service``."""

    return powercontext_data_dir()


__all__ = [
    "CONFIG_DIR_ENV",
    "CORE_ENV_FILE",
    "GATEWAY_ENV_FILE",
    "LINKS_LEDGER_FILE",
    "config_dir",
    "core_env_path",
    "data_dir",
    "gateway_env_path",
    "links_ledger_path",
]
