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

"""Preserve independent Scopes when adding organization ownership after 1.6.4."""

import sqlite3
from contextlib import closing

import pytest

from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from tests.account_server import bearer, create_token, open_replicas
from tests.builtin.persistence.test_portable_storage_migration import apply, configuration, previous_bundle


def test_organization_upgrade_from_1_6_4_preserves_standalone_scopes(tmp_path):
    database = tmp_path / "standalone.db"
    previous = previous_bundle(tmp_path / "previous", None, through="v1_6_4")
    config = configuration(None)
    assert apply(SQLiteMigrationRunner(database, previous, configuration=config)).revision == "v1_6_4"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version) "
            "VALUES ('existing','Standalone','summary','existing','standalone','summary',1)"
        )

    upgraded = SQLiteMigrationRunner(database, server_bundle(), configuration=config)
    assert upgraded.plan().source_revision == "v1_6_4"
    assert apply(upgraded).revision == upgraded.bundle.head
    assert upgraded.verify().state == "ready"
    assert not apply(upgraded).changed
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT s.title, s.version, o.org_id FROM pc_scopes s "
            "LEFT JOIN pc_organization_scope_owners o ON s.scope_id = o.scope_id WHERE s.scope_id = 'existing'"
        ).fetchall() == [("Standalone", 1, None)]


@pytest.mark.anyio
@pytest.mark.parametrize("source_revision", ["v1_6_3", "v1_6_4"])
async def test_members_can_register_and_use_tokens_after_upgrade(tmp_path, source_revision):
    database = tmp_path / "passwords.db"
    previous = previous_bundle(tmp_path / "previous", None, through=source_revision)
    config = configuration(None)
    apply(SQLiteMigrationRunner(database, previous, configuration=config))
    apply(SQLiteMigrationRunner(database, server_bundle(), configuration=config))
    async with open_replicas(SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"), tmp_path) as replicas:
        browser, other, _, _, scope = replicas
        issued = await create_token(browser, scope)
        assert (await other.get(f"/v1/scopes/{scope}", headers=bearer(issued["token"]))).status_code == 200
