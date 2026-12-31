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

"""Install the Dream history index, access relationship indexes, and optional Gateway and vector backfill state."""

import json
from pathlib import Path

from alembic import context, op

revision = "v1_6_5"
down_revision = "v1_6_4"


def upgrade():
    resource = Path(__file__).parents[1] / "schemas/sqlite-v1_6_5.json"
    payload = json.loads(resource.read_text(encoding="utf-8"))
    for statement in payload["statements"]:
        op.get_bind().exec_driver_sql(statement)
    if context.config.attributes.get("gateway_state"):
        for statement in payload["gateway_state"]:
            op.get_bind().exec_driver_sql(statement)
