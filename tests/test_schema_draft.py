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

"""Exercise the actual cumulative Server draft on the registered source paths."""

import json

import pytest

from tests.builtin.persistence.test_release140_server_migrations import _source


@pytest.mark.parametrize("release", ["1.3.0", "1.4.0"])
@pytest.mark.parametrize("vectors", [False, True])
def test_registered_source_replays_complete_cumulative_draft(tmp_path, release, vectors):
    _settings, _embedding, runner = _source(tmp_path, release=release, vectors=vectors)
    plan = runner.plan(backup_policy="skip")
    result = runner.apply(
        plan_id=plan.plan_id,
        backup_policy="skip",
        accepted=True,
        maintenance_confirmed=True,
        accept_no_backup=True,
    )
    assert result.revision == plan.target_revision
    assert runner.verify().state == "ready"
    assert not runner.apply().changed


def test_draft_without_schema_operation_registers_on_both_backends():
    from powercontext.builtin.persistence.migrations.deployment import server_bundle
    from powercontext.builtin.persistence.migrations.mysql_schema import MySQLSchema

    bundle = server_bundle()
    assert bundle.head == "000"
    # The draft owns derived data only, so neither backend may register a
    # schema operation for it and MySQL keeps the previous layout.
    assert json.loads((bundle.snapshot_directory / "schemas/sqlite-000.json").read_text())["statements"] == []
    schema = MySQLSchema(bundle)
    assert schema.statements("000") == ()
    assert schema.required("000") == schema.required("v1_6_0")
