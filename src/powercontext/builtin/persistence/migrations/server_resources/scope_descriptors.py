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

"""Cumulative 000 domain step for repairing blank or missing Scope descriptors."""

from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.scope_descriptors import (
    count_invalid_scope_descriptors,
    repair_scope_descriptors,
)


def preflight(connection, *, configuration):
    return


def apply(connection, *, configuration):
    repair_scope_descriptors(connection)


def verify(connection, *, configuration):
    if count_invalid_scope_descriptors(connection) > 0:
        raise MigrationError(
            "scope_descriptors_repair_failed",
            "Scope descriptors still contain blank or missing entries after repair.",
        )


def validate(connection, *, configuration):
    # Managed startup stays read-only and serves a read fallback for blank descriptors;
    # persistent repair is performed via db-migrate (000 or --bundle scope-descriptors).
    return
