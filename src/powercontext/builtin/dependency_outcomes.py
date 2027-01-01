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

"""Dependency classifications shared by Workers, the Supervisor and recovery Leases."""

from enum import StrEnum
from typing import Final, Literal


class DependencyFailureKind(StrEnum):
    """Observed failures. HTTP and OTHER retain the original error handling."""

    TRANSPORT = "transport"
    RATE_LIMIT = "429"
    SERVER_ERROR = "5xx"
    SHARED = "shared"
    DATABASE = "database"
    HTTP = "http"
    OTHER = "other"


class AdmissionDenial(StrEnum):
    """A denied permit supplies no new evidence about the model."""

    PAUSED = "paused"
    CONTROL_UNAVAILABLE = "control"


# Only ordinary rate limits and server errors require multi-node confirmation.
ObservationKind = Literal[DependencyFailureKind.RATE_LIMIT, DependencyFailureKind.SERVER_ERROR]
OBSERVATION_KINDS: Final = (DependencyFailureKind.RATE_LIMIT, DependencyFailureKind.SERVER_ERROR)
MODEL_INTERRUPTION_KINDS = frozenset({
    DependencyFailureKind.TRANSPORT,
    DependencyFailureKind.SHARED,
    *OBSERVATION_KINDS,
})
CallResult = DependencyFailureKind | Literal["success", "unused", "unknown"]
