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

"""Reserve dependency keys before the first write to a released lease table."""

from sqlalchemy import inspect

from powercontext.builtin.persistence.migrations.models import MigrationError


def preflight(connection, *, configuration):
    if (
        inspect(connection).has_table("pc_artifact_processing_leases")
        and connection.exec_driver_sql(
            "SELECT 1 FROM pc_artifact_processing_leases WHERE supervisor_group LIKE 'dep:%%' LIMIT 1"
        ).first()
    ):
        raise MigrationError("incompatible_schema", "A legacy supervisor occupies a reserved dependency key.")


def apply(connection, *, configuration):
    """Existing scheduling rows retain their generation and receive SQL NULL automatically."""


def verify(connection, *, configuration):
    validate(connection, configuration=configuration)


def validate(connection, *, configuration):
    if (
        connection.exec_driver_sql(
            "SELECT 1 FROM pc_artifact_processing_schema WHERE singleton=1 AND schema_version=1515 AND phase='complete'"
        ).first()
        is None
    ):
        raise MigrationError("incompatible_processing_configuration", "Processing initialization is incomplete.")
