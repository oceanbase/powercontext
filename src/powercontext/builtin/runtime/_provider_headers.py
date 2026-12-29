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

"""Resolve account headers consistently for model clients and dependency recovery."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic import SecretStr

_ACCOUNT_DEFAULTS = {
    "openai": {"OpenAI-Organization": "OPENAI_ORG_ID", "OpenAI-Project": "OPENAI_PROJECT_ID"},
    "anthropic": {"X-Api-Key": "ANTHROPIC_API_KEY"},
}


def provider_headers(provider: str, headers: Mapping[str, SecretStr]) -> dict[str, str]:
    """Explicit headers take precedence even when a gateway supplies separate authorization."""
    defaults = _ACCOUNT_DEFAULTS.get(provider, {})
    # Match the SDK's spelling before its case-sensitive default-header dictionary merge.
    names = {name.lower(): name for name in defaults}
    resolved = {names.get(name.lower(), name): value.get_secret_value() for name, value in headers.items()}
    for name, variable in defaults.items():
        if name not in resolved and (value := os.getenv(variable)):
            resolved[name] = value
    return resolved
