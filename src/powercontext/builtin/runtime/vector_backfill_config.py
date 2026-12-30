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

"""Resolve backend-specific scanning, scheduling, and writeback controls."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from powercontext.builtin.dynamic import Values

if TYPE_CHECKING:
    from .config import RuntimeConfig


class VectorBackfillConfig(BaseModel):
    """Concrete limits consumed by one Server's backfill manager."""

    model_config = ConfigDict(frozen=True)

    batch_size: int = Field(default=20, ge=1, le=1000)
    concurrency: int = Field(default=1, ge=1, le=32)
    requests_per_second: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    commit_max_vectors: int = Field(default=5, ge=1, le=1000)
    write_pause_ms: int = Field(default=30, ge=0, le=10000)


_BACKEND_DEFAULTS = {
    "sqlite": VectorBackfillConfig(),
    "seekdb": VectorBackfillConfig(commit_max_vectors=20, write_pause_ms=10),
    "oceanbase": VectorBackfillConfig(commit_max_vectors=20, write_pause_ms=10),
}


def resolve_vector_backfill_config(
    database_kind: Literal["sqlite", "seekdb", "oceanbase"],
    runtime: RuntimeConfig,
    values_override: Values | None = None,
) -> VectorBackfillConfig:
    """Apply runtime overrides to the backend defaults."""

    if database_kind not in _BACKEND_DEFAULTS:
        raise ValueError("unknown vector backfill database kind")  # noqa: TRY003
    values = _BACKEND_DEFAULTS[database_kind].model_dump()
    for name in VectorBackfillConfig.model_fields:
        configured = getattr(runtime, f"vector_backfill_{name}")
        if values_override is not None:
            configured = values_override.get(f"vector_backfill_{name}", configured)
        if configured is not None:
            values[name] = configured
    return VectorBackfillConfig.model_validate(values)
