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

"""Explicit one-way embedding configuration preparation in the existing maintenance window."""

from __future__ import annotations

import json
import re
from typing import NotRequired

from pydantic import ConfigDict, with_config
from sqlalchemy import text
from typing_extensions import TypedDict

from powercontext.builtin.persistence.topic_memory_index import topic_memory_embedding_profile_fingerprint

from .bundle import MigrationBundle
from .models import MigrationError


@with_config(ConfigDict(extra="forbid"))
class EmbeddingEnablement(TypedDict):
    target_profile: dict[str, object]
    source_release_checksums: dict[str, str]
    completed: bool
    ddl_started: NotRequired[bool]


def full_text_bundle(target: MigrationBundle) -> MigrationBundle:
    return MigrationBundle(
        target.directory, source_directory=target.source_directory, gateway_state=target.gateway_state
    )


def source_configuration(configuration):
    result = dict(configuration)
    result.pop("embedding_profile", None)
    result["embedding_enabled"] = False
    return result


def verify_enablement_history(evidence, bundle):
    """Preserve and validate the original non-vector release history separately."""
    from .sqlite import verify_release_checksums

    transition = evidence.get("embedding_enablement")
    if transition is None:
        verify_release_checksums(evidence["release_checksums"], bundle.checksums)
        return
    target = bundle.vector_profile
    if target is None or transition["target_profile"] != target.profile.model_dump(mode="json"):
        raise MigrationError(
            "embedding_profile_mismatch", "The embedding enablement target differs from configuration."
        )
    source = full_text_bundle(bundle)
    verify_release_checksums(transition["source_release_checksums"], source.checksums)
    # Until completion, the original journal still records source checksums.
    expected = bundle.checksums if transition["completed"] else source.checksums
    verify_release_checksums(evidence["release_checksums"], expected)


def prepare_sqlite_vectors(connection, target: MigrationBundle):
    """DDL, profile declaration and retrieval shape publish in one SQLite transaction."""
    from .vector_profile import load_sqlite_vector_extension

    profile = target.vector_profile
    if profile is None:
        raise MigrationError("embedding_profile_mismatch", "Embedding enablement requires a target profile.")
    load_sqlite_vector_extension(connection)
    for revision in target.revisions:
        profile.sqlite_upgrade(connection, revision)
    publish_profile(connection, profile.profile)


def publish_profile(connection, profile):
    shape = connection.exec_driver_sql(
        "SELECT shape,profile_fingerprint FROM pc_topic_memory_retrieval_shape WHERE singleton=1"
    ).one_or_none()
    fingerprint = topic_memory_embedding_profile_fingerprint(profile)
    if shape is None:
        if connection.exec_driver_sql("SELECT 1 FROM pc_topic_memory_revision_publications LIMIT 1").first():
            raise MigrationError("incompatible_topic_shape", "Topic history has no retrieval shape declaration.")
        connection.execute(
            text(
                "INSERT INTO pc_topic_memory_retrieval_shape (singleton,shape,profile_fingerprint) VALUES (1,'hybrid',:profile)"
            ),
            {"profile": fingerprint},
        )
    elif tuple(shape) == ("fts", None):
        connection.execute(
            text(
                "UPDATE pc_topic_memory_retrieval_shape SET shape='hybrid',profile_fingerprint=:profile WHERE singleton=1"
            ),
            {"profile": fingerprint},
        )
    else:
        raise MigrationError("incompatible_topic_shape", "Only the declared full-text Topic shape may enable vectors.")
    connection.execute(
        text("INSERT INTO pc_server_storage_profile (singleton,embedding_profile) VALUES (1,:profile)"),
        {"profile": json.dumps(profile.model_dump(mode="json"), ensure_ascii=False)},
    )


class NativeVectorEnablement:
    """Recognize only ordered, recoverable DDL prefixes of first-time enablement."""

    def __init__(self, target: MigrationBundle, *, embedded_code=False):
        import copy

        from .mysql_schema import MySQLSchema, _parse_table

        self.target = target
        self.source_schema = MySQLSchema(full_text_bundle(target), embedded_code=embedded_code)
        self.target_schema = MySQLSchema(target, embedded_code=embedded_code)
        profile = target.vector_profile
        if profile is None:
            raise MigrationError("embedding_profile_mismatch", "Embedding enablement requires a target profile.")
        self.profile = profile.profile
        definitions = profile.mysql_tables()
        source = self.source_schema.required(target.head)
        destination = self.target_schema.required(target.head)
        state = copy.deepcopy(source)
        self.prefixes = [copy.deepcopy(state)]
        self.statements = []
        atomic = "pc_atomic_memory_current"
        constraint = "ck_pc_atomic_memory_current_embedding_metadata"
        self.embedding_check = state["tables"][atomic]["checks"].pop(constraint)
        self.statements.append(f"ALTER TABLE {atomic} DROP CHECK {constraint}")
        self.prefixes.append(copy.deepcopy(state))
        self.statements.append(f"ALTER TABLE {atomic} MODIFY COLUMN embedding VECTOR({profile.profile.dimension}) NULL")
        state["tables"][atomic]["columns"]["embedding"] = copy.deepcopy(
            destination["tables"][atomic]["columns"]["embedding"]
        )
        self.prefixes.append(copy.deepcopy(state))
        check = next(line.strip().rstrip(",") for line in definitions[atomic].splitlines() if constraint in line)
        self.statements.append(f"ALTER TABLE {atomic} ADD {check}")
        state["tables"][atomic]["checks"][constraint] = copy.deepcopy(self.embedding_check)
        self.prefixes.append(copy.deepcopy(state))
        # Native backends require CREATE VECTOR INDEX for an existing table.
        # Preserve the frozen profile's logical parameters, ignoring placement.
        index = next(line.strip() for line in definitions[atomic].splitlines() if "VECTOR KEY" in line)
        match = re.fullmatch(r"VECTOR KEY (`[^`]+`) (\([^)]*\)) WITH (\([^)]*\)).*", index)
        if match is None:
            raise MigrationError("invalid_bundle", "The registered vector index definition is not recognized.")
        self.vector_index_name = match[1].strip("`")
        self.statements.append(f"CREATE VECTOR INDEX {match[1]} ON {atomic} {match[2]} WITH {match[3]}")
        state["tables"][atomic]["indexes"] = copy.deepcopy(destination["tables"][atomic]["indexes"])
        self.prefixes.append(copy.deepcopy(state))
        definitions.update(self.target_schema.vector_tables)
        for name in (
            "pc_topic_memory_vector_topics",
            "pc_topic_memory_vector_chunks",
            *self.target_schema.vector_tables,
        ):
            self.statements.append(definitions[name])
            state["tables"][name] = copy.deepcopy(destination["tables"][name])
            self.prefixes.append(copy.deepcopy(state))
        declaration = profile.layout["mysql_profile_table"]
        name, layout = _parse_table(declaration)
        self.statements.append(declaration)
        state["tables"][name] = layout
        self.prefixes.append(copy.deepcopy(state))
        self.new_tables = set(destination["tables"]) - set(source["tables"])
        if state != destination:
            raise MigrationError("invalid_bundle", "Embedding enablement does not reach the registered vector layout.")

    def position(self, inventory):
        from .mysql_schema import _business_inventory

        actual = _business_inventory(inventory)
        for position in reversed(range(len(self.prefixes))):
            expected = self.prefixes[position]
            if any((name in actual["tables"]) != (name in expected["tables"]) for name in self.new_tables):
                continue
            observed_indexes = actual["tables"].get("pc_atomic_memory_current", {}).get("indexes", {})
            required_indexes = expected["tables"]["pc_atomic_memory_current"]["indexes"]
            if (self.vector_index_name in observed_indexes) != (self.vector_index_name in required_indexes):
                continue
            if self.target_schema._matches(actual, expected):
                return position
        raise MigrationError("recovery_required", "Vector storage is not an ordered enablement DDL prefix.")

    def require_unpopulated(self, connection, inventory):
        """A missing declaration never authorizes adopting existing vectors or task progress."""
        from .mysql_schema import _quote

        for name in (self.new_tables | {"pc_atomic_memory_current"}).intersection(inventory["tables"]):
            table = inventory["tables"][name]
            expected = self.prefixes[-1]["tables"][name]
            if any(
                column["type"][0] == "vector" and key not in expected["columns"]
                for key, column in table["columns"].items()
            ) or any(
                index.get("kind") == "vector" and key not in expected["indexes"]
                for key, index in table["indexes"].items()
            ):
                raise MigrationError("incompatible_schema", "Unregistered vector storage is present.")
        if connection.exec_driver_sql(
            "SELECT 1 FROM pc_topic_memory_retrieval_shape WHERE shape <> 'fts' OR profile_fingerprint IS NOT NULL LIMIT 1"
        ).first():
            raise MigrationError("embedding_profile_mismatch", "Topic vector storage has no profile declaration.")
        if connection.exec_driver_sql(
            "SELECT 1 FROM pc_atomic_memory_current WHERE embedding IS NOT NULL LIMIT 1"
        ).first():
            raise MigrationError("embedding_profile_mismatch", "Atomic vectors have no profile declaration.")
        for name in self.new_tables.intersection(inventory["tables"]):
            if connection.exec_driver_sql(f"SELECT 1 FROM {_quote(name)} LIMIT 1").first():  # noqa: S608
                raise MigrationError("embedding_profile_mismatch", "Vector storage has no profile declaration.")

    def prepare_layout(self, connection, guard):
        from .mysql_schema import mysql_inventory, verify_indexes

        position = self.position(mysql_inventory(connection))
        for expected_position in range(position, len(self.statements)):
            guard()
            statement = self.statements[expected_position]
            if expected_position == 0:
                # Adopted layouts may use another name for the same CHECK.
                checks = mysql_inventory(connection)["tables"]["pc_atomic_memory_current"]["checks"]
                names = [name for name, check in checks.items() if check == self.embedding_check]
                if len(names) != 1:
                    raise MigrationError("incompatible_schema", "The embedding CHECK is missing or ambiguous.")
                statement = "ALTER TABLE pc_atomic_memory_current DROP CHECK `" + names[0].replace("`", "``") + "`"
            connection.exec_driver_sql(statement)
            connection.commit()
            guard()
            if self.position(mysql_inventory(connection)) != expected_position + 1:
                raise MigrationError("verification_failed", "Vector enablement DDL postcondition differs.")
        # A resumed layout can already contain every definition while a build is still pending.
        guard()
        verify_indexes(connection, self.prefixes[-1], previous=self.prefixes[0], guard=guard)

    def apply(self, connection, guard):
        from .mysql_schema import mysql_inventory
        from .vector_profile import read_embedding_profile

        self.prepare_layout(connection, guard)
        stored_rows = connection.exec_driver_sql("SELECT embedding_profile FROM pc_server_storage_profile").all()
        if not stored_rows:
            connection.commit()
            connection.exec_driver_sql("START TRANSACTION")
            publish_profile(connection, self.profile)
            connection.commit()
        elif read_embedding_profile(connection) != self.profile:
            raise MigrationError("embedding_profile_mismatch", "The recorded enablement profile differs.")
        self.target_schema.verify(mysql_inventory(connection), self.target.head)
