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

"""Resolve managed values against deployment inputs with the existing Server validators."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import TypeAdapter
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource
from typing_extensions import override

from powercontext.builtin.runtime.config import PROCESSING_ALIASES
from powercontext.server.configuration_seed import Parameter
from powercontext.server.configuration_store import WRITABLE, StoredValue
from powercontext.server.settings import ServerSettings

_JSON = TypeAdapter(Any)


class _ResolvedSettings(ServerSettings):
    """Do not re-read the process environment after the launcher's source selection."""

    @classmethod
    @override
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def resolve_settings(inputs: Mapping[str, Any], values: Mapping[str, Any]) -> ServerSettings:
    """Overlay flat managed fields before validating whole Runtime and Inference models."""
    combined = dict(inputs)
    for section in ("runtime", "inference", "logging", "http"):
        if section in combined:
            combined[section] = dict(combined[section])
    for old, current in PROCESSING_ALIASES:
        if current in values:
            combined.get("runtime", {}).pop(old, None)
    for name, value in values.items():
        item = WRITABLE[name]
        section, _, _ = item.source.rpartition(".")
        target = combined.setdefault(section, {}) if section else combined
        target[item.field] = value
    return _ResolvedSettings(**combined)


def encoded_value(value: object) -> str:
    # Omitting unset budget members preserves the original inference budget precedence.
    return json.dumps(
        _JSON.dump_python(value, mode="json", exclude_unset=True),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def parameter_value(
    settings: ServerSettings, item: Parameter, *, previous: StoredValue | None = None, revision: int = 1
) -> StoredValue:
    section, _, _ = item.source.rpartition(".")
    owner = getattr(settings, section) if section else settings
    raw = getattr(owner, item.field)
    if item.field.endswith("_base_url") and raw is not None:
        from powercontext.ops.model_configuration import normalize_endpoint

        # Apply the same credential-free URL policy to initial seeds and later writes.
        normalize_endpoint(str(raw))
    encoded = encoded_value(raw)
    explicit = previous is not None or item.field in owner.model_fields_set
    # Several float fields declare integral defaults. The validated values still compare equal.
    if previous is not None and json.loads(previous.encoded) == json.loads(encoded):
        return StoredValue(previous.encoded, explicit, previous.value_revision)
    return StoredValue(encoded, explicit, revision)
