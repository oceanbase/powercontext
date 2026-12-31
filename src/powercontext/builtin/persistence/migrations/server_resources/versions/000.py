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

"""Provision optional Gateway replay storage."""

from alembic import context, op

revision = "000"
down_revision = "v1_6_5"


def upgrade() -> None:
    for statement in context.config.attributes.get("gateway_replay", ()):
        op.get_bind().exec_driver_sql(statement)
