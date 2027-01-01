#!/usr/bin/env python3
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

"""Reproduce the shared MySQL installation SQL from an empty embedded seekdb."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from alembic import command

from powercontext.builtin.persistence.migrations.bundle import ALEMBIC_CONTEXT_LOCK
from powercontext.builtin.persistence.migrations.deployment import deployment_runner
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.persistence.migrations.mysql_native import Table, capture, upgrade_operations
from powercontext.builtin.persistence.migrations.mysql_schema import _quote, execute_registered_ddl, mysql_inventory
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.server.settings import ServerSettings


def replay(runner: MySQLMigrationRunner) -> dict[str, Any]:
    """Replay the upgrade path independently of the generated fresh-install SQL."""
    schema = runner.schema
    bundle = runner.bundle

    def migrate(connection, identity, guard):
        database = connection.exec_driver_sql("SELECT DATABASE()").scalar_one()

        def upgrade(revision: str) -> None:
            guard()
            if revision in schema.native_resources:
                definitions = {}
                mysql_inventory(connection, definitions=definitions)
                for operation in upgrade_operations(schema, revision, definitions, database, start=0):
                    execute_registered_ddl(connection, operation.sql)
                    ddl = connection.exec_driver_sql("SHOW CREATE TABLE " + _quote(operation.table)).one()[1]
                    if Table.reflect(ddl, database).fingerprint() != operation.after:
                        message = f"Unexpected MySQL schema after applying {revision} to {operation.table}"
                        raise ValueError(message)
            else:
                for statement in schema.statements(revision):
                    schema.execute(connection, statement, runner.configuration, revision=revision)
            schema.verify(mysql_inventory(connection), revision)
            bundle.domains.apply(
                connection, revision, backend=identity.product, configuration=runner.configuration, guard=guard
            )
            schema.validate_data(connection, revision)
            bundle.domains.validate(connection, revision, backend=identity.product, configuration=runner.configuration)
            guard()

        config = runner._config(connection)
        config.attributes["execute_revision"] = upgrade
        connection.commit()
        with ALEMBIC_CONTEXT_LOCK:
            command.upgrade(config, bundle.head)
        connection.commit()
        definitions = {}
        schema.verify(mysql_inventory(connection, definitions=definitions), bundle.head)
        return capture(schema, definitions)

    return runner.connections.run(migrate, writable=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Replace the generated artifact of the unpublished 000")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="pc-mysql-initialize-") as directory:
        # The common artifact holds the logical layout. Initialization
        # adds the registered constraints for the default native profile.
        database = SeekDBConfig(path=Path(directory) / "db", foreign_keys="logical")
        runner = deployment_runner(ServerSettings(database=database))
        if not isinstance(runner, MySQLMigrationRunner):
            parser.error("The default schema must use native seekdb migrations")
        head = runner.bundle.head
        resource = runner.schema.native_resources.get(head, {}).get("initialize")
        if not resource:
            parser.error(f"The {head} revision has no registered initialization artifact")
        if args.write and (head != "000" or resource != "schemas/mysql-initialize-000.json"):
            parser.error("Only the unpublished 000 initialization artifact can be rewritten")
        path = runner.bundle.directory / resource
        generated = json.dumps(replay(runner), ensure_ascii=False, indent=2) + "\n"
        runner.bundle.assert_unchanged()
        if args.write:
            path.write_bytes(generated.encode("utf-8"))
            print(f"Generated {path.name}")
        elif generated.encode("utf-8") != path.read_bytes():
            parser.error(f"{path.name} differs from the database replay. Regenerate the draft with --write.")
        else:
            print(f"Verified {path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
