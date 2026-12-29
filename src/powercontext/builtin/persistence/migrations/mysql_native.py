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

"""Plan native DDL from registered transitions and lossless SHOW CREATE definitions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from graphlib import TopologicalSorter
from typing import Any

from .models import MigrationError, digest
from .mysql_schema import (
    _CONTROL_TABLE,
    _LEXEME,
    MySQLSchema,
    _column,
    _foreign_key,
    _foreign_key_label,
    _literal,
    _parse_table,
    _quote,
    _table_options,
    _tokens,
    _without_native_defaults,
)


def _clauses(ddl: str) -> tuple[list[str], str]:
    """Split only outer commas. Quoted comments and defaults are single tokens."""
    parts = []
    depth = start = 0
    for match in _LEXEME.finditer(ddl):
        lexeme = match.group()
        if lexeme == "(":
            if depth == 0:
                start = match.end()
            depth += 1
        elif depth == 1 and lexeme in {",", ")"}:
            parts.append(ddl[start : match.start()].strip())
            start = match.end()
            if lexeme == ")":
                return parts, ddl[start:].strip()
        elif lexeme == ")":
            depth -= 1
    raise MigrationError("incompatible_schema", "Missing native table definition.")


def _string_option(tokens: list[str], option: str) -> str:
    if option not in tokens:
        return ""
    index = tokens.index(option) + 1
    if tokens[index] == "=":
        index += 1
    return _literal(tokens[index]) if tokens[index].startswith("'") else tokens[index]


def _comment(value: str) -> str:
    if not value.strip() or "\\" in value or "\0" in value:
        raise MigrationError("invalid_bundle", "Invalid native comment.")
    return "COMMENT '" + value.replace("'", "''") + "'"


@dataclass
class Table:
    layout: dict[str, Any]
    columns: dict[str, str]
    comments: dict[str, str]
    foreign_keys: dict[str, dict[str, Any]]
    mode: str
    defaults: dict[str, str | None]

    @classmethod
    def reflect(cls, ddl: str, database: str | None = None) -> Table:
        _, layout = _parse_table(ddl, database=database)
        parts, suffix = _clauses(ddl)
        options = _tokens(suffix)
        comments = {"": _string_option(options, "comment")}
        keys = {}
        columns = {}
        for part in parts:
            tokens = _tokens(part)
            if tokens[0] in layout["columns"] and tokens[0] not in columns:
                columns[tokens[0]] = part
                comments[tokens[0]] = _string_option(tokens[2:], "comment")
            elif tokens[0] == "constraint" and tokens[2:4] == ["foreign", "key"]:
                keys[tokens[1]] = _foreign_key(tokens[2:], database)
        if len(keys) != len(layout["foreign_keys"]) or columns.keys() != layout["columns"].keys():
            raise MigrationError("incompatible_schema", "Ambiguous column or foreign key identity.")
        return cls(
            layout, columns, comments, keys, _string_option(options, "table_mode").lower(), _table_options(options)[0]
        )

    def fingerprint(self) -> str:
        # Server-generated counters and implicit physical defaults can vary.
        layout = self.layout
        if layout.get("auto_increment_mode") == "order":
            layout = {key: value for key, value in layout.items() if key != "auto_increment_mode"}
        return digest([layout, self.comments, self.foreign_keys, self.mode])

    def annotate(self, name: str, catalog: dict[str, Any]) -> str | None:
        changes = []
        for column, value in catalog["columns"].items():
            if not self.comments[column]:
                # Restating a NOT NULL VECTOR in MODIFY can fail with 1138. Leave the
                # two existing Topic embeddings untouched, even when adding other comments.
                if (
                    column == "embedding"
                    and name in {"pc_topic_memory_vector_chunks", "pc_topic_memory_vector_topics"}
                    and self.layout["columns"][column]["type"][0] == "vector"
                    and not self.layout["columns"][column]["nullable"]
                ):
                    continue
                definition = self.columns[column]
                if "comment" in _tokens(definition)[2:]:
                    raise MigrationError("incompatible_schema", f"Remove the empty COMMENT clause on {name}.{column}.")
                changes.append(f"MODIFY COLUMN {definition} {_comment(value)}")
                self.comments[column] = value
        if not self.comments[""]:
            self.comments[""] = catalog["comment"]
            changes.append(_comment(catalog["comment"]))
        return f"ALTER TABLE {_quote(name)} " + ", ".join(changes) if changes else None


@dataclass(frozen=True)
class Operation:
    table: str
    sql: str
    before: str | None
    after: str

    @property
    def checksum(self) -> str:
        return digest([self.table, self.sql, self.before, self.after])


def _resource(schema: MySQLSchema, revision: str, kind: str) -> dict[str, Any]:
    path = schema.native_resources[revision][kind]
    data = json.loads((schema.bundle.snapshot_directory / path).read_text(encoding="utf-8"))
    if path not in schema.bundle.resources or data.get("format") != f"powercontext.mysql-{kind}.v1":
        raise MigrationError("invalid_bundle", "Missing or malformed native migration resource.")
    return data["tables"]


def _change_column(table: Table, name: str, statement: str) -> Operation:
    tokens = _tokens(statement)
    action, column = tokens[3], tokens[5]
    before = table.fingerprint()
    if action == "drop":
        del table.layout["columns"][column], table.columns[column], table.comments[column]
    else:
        if action == "add" and column in table.columns:
            raise MigrationError("extension_conflict", f"Rename the conflicting column {name}.{column}.")
        definition = _column(tokens[5:], table.defaults)
        comment = _string_option(tokens[6:], "comment")
        if definition["extra"] or not comment:
            raise MigrationError("invalid_bundle", f"Register a single complete, commented column for {name}.{column}.")
        if action == "modify" and table.comments.get(column):
            # A local annotation is independent of the managed column change.
            lexemes = [m for m in _LEXEME.finditer(statement) if not m.group().isspace()]
            value = lexemes[tokens.index("comment", 6) + 1]
            comment = table.comments[column]
            statement = (
                statement[: value.start()] + _comment(comment).removeprefix("COMMENT ") + statement[value.end() :]
            )
        table.layout["columns"][column] = definition
        table.comments[column] = comment
        table.columns[column] = statement.split(None, 5)[5]
    return Operation(name, statement, before, table.fingerprint())


def _change(
    schema: MySQLSchema,
    revision: str,
    position: int,
    tables: dict[str, Table],
    catalog: dict[str, Any],
    reviewed: str | None = None,
) -> Operation:
    source, target = schema.transition(revision, position)
    statement = schema.statements(revision)[position]
    tokens = _tokens(statement)
    if tokens[:2] == ["create", "table"]:
        name = tokens[2]
        if name in tables:
            raise MigrationError("extension_conflict", f"Rename the conflicting table {name}.")
        statement = _with_comments(name, statement, catalog[name]) if name in schema.optional_tables else statement
        if reviewed is not None:
            statement = _reviewed_create(name, statement, reviewed)
        table = Table.reflect(statement)
        if table.foreign_keys or not all(table.comments.get(column) for column in ["", *target[name]["columns"]]):
            raise MigrationError("invalid_bundle", f"A new table needs comments and logical references: {name}.")
        tables[name] = table
        return Operation(name, _without_native_defaults(statement), None, table.fingerprint())
    if tokens[:2] == ["alter", "table"] and tokens[3] in {"add", "modify", "drop"} and tokens[4] == "column":
        return _change_column(tables[tokens[2]], tokens[2], schema._column_encoding(statement, revision))
    if tokens[:2] == ["create", "index"]:
        index, name = tokens[2], tokens[4]
        table = tables[name]
        before = table.fingerprint()
        if index in table.layout["indexes"]:
            raise MigrationError("extension_conflict", f"Rename the conflicting local index {name}.{index}.")
        table.layout["indexes"][index] = target[name]["indexes"][index]
    elif tokens[:2] == ["alter", "table"] and tokens[3:6] == ["drop", "foreign", "key"]:
        name = tokens[2]
        table = tables[name]
        before = table.fingerprint()
        removed = [key for key in source[name]["foreign_keys"] if key not in target[name]["foreign_keys"]]
        matches = [label for label, key in table.foreign_keys.items() if key in removed]
        if len(matches) != 1 or len(removed) != 1:
            raise MigrationError("incompatible_schema", f"Missing or ambiguous foreign key on {name}.")
        table.layout["foreign_keys"].remove(table.foreign_keys.pop(matches[0]))
        statement = f"ALTER TABLE {_quote(name)} DROP FOREIGN KEY {_quote(matches[0])}"
    else:
        raise MigrationError("invalid_bundle", "Unknown native schema operation.")
    return Operation(name, statement, before, table.fingerprint())


def upgrade_operations(
    schema: MySQLSchema,
    revision: str,
    definitions: dict[str, str],
    database: str,
    start: int,
    *,
    reviewed: list[str] | None = None,
) -> list[Operation]:
    catalog = _resource(schema, revision, "comments")
    names = sorted([*schema.required(revision)["tables"], _CONTROL_TABLE])
    tables = {name: Table.reflect(definitions[name], database) for name in names if name in definitions}
    statements = schema.statements(revision)
    if reviewed is not None and len(reviewed) < len(statements) - start:
        raise MigrationError("invalid_review", "The reviewed upgrade is incomplete.")
    operations = [
        _change(schema, revision, i, tables, catalog, reviewed[i - start] if reviewed is not None else None)
        for i in range(start, len(statements))
    ]
    if set(names) != tables.keys():
        raise MigrationError("incompatible_schema", "The native transition does not cover the final layout.")
    for name in names:
        table = tables[name]
        before = table.fingerprint()
        if sql := table.annotate(name, catalog[name]):
            operations.append(Operation(name, sql, before, table.fingerprint()))
    _verify_review(reviewed, operations)
    return operations


def _verify_review(reviewed: list[str] | None, operations: list[Operation]) -> None:
    if reviewed is not None:
        if len(reviewed) != len(operations):
            raise MigrationError("invalid_review", "The number of reviewed operations changed.")
        for sql, op in zip(reviewed, operations, strict=True):
            if sql != op.sql and op.before is not None:
                raise MigrationError("invalid_review", "Only registered new business tables can be extended.")


def capture(schema: MySQLSchema, definitions: dict[str, str]) -> dict[str, Any]:
    """Export only a completed, uncustomized native replay. Never retain instance counters."""
    names = {*schema.required(schema.bundle.head)["tables"], _CONTROL_TABLE}
    if names != definitions.keys():
        raise MigrationError("incompatible_schema", "Unexpected objects in initialization database.")
    tables = {}
    for name in sorted(names):
        table = Table.reflect(definitions[name])
        if table.foreign_keys or not all(table.comments.values()):
            raise MigrationError("incompatible_schema", f"Unfinished initialization layout for {name}.")
        parts, suffix = _clauses(definitions[name])
        suffix = re.sub(r"\bAUTO_INCREMENT\s*=\s*\d+\s*", "", suffix, count=1, flags=re.I)
        sql = f"CREATE TABLE {_quote(name)} (\n  " + ",\n  ".join(parts) + "\n) " + suffix
        tables[name] = sql if "FULLTEXT KEY" in sql else _without_native_defaults(sql)
    return {"format": "powercontext.mysql-initialize.v1", "tables": tables}


def _with_comments(name: str, ddl: str, catalog: dict[str, Any]) -> str:
    parts, suffix = _clauses(ddl)
    if not suffix:
        suffix = "DEFAULT CHARSET = utf8mb4"
    for i, part in enumerate(parts):
        column = _tokens(part)[0]
        if column in catalog["columns"]:
            parts[i] += " " + _comment(catalog["columns"][column])
    return f"CREATE TABLE {_quote(name)} (" + ", ".join(parts) + ") " + suffix + " " + _comment(catalog["comment"])


def _native_tables(tables: dict[str, str], required: dict[str, Any]) -> dict[str, str]:
    """Restore the target's constraints on the generated logical layout.

    The lookup indexes exist only in the logical profile. Inline constraints
    must reference tables that already exist, except for self references.
    """
    order: TopologicalSorter[str] = TopologicalSorter()
    for name, ddl in tables.items():
        order.add(name)
        if name not in required or not required[name]["foreign_keys"]:
            continue
        target = required[name]
        parts, suffix = _clauses(ddl)
        parts = [part for part in parts if (tokens := _tokens(part))[0] != "key" or tokens[1] in target["indexes"]]
        # Keep CHECK constraints after the other keys, as in SHOW CREATE.
        end = next((i for i, part in enumerate(parts) if _tokens(part)[0] == "constraint"), len(parts))
        constraints = []
        for i, key in enumerate(target["foreign_keys"], start=1):
            parent = key["referred_table"]
            if parent != name:
                order.add(name, parent)
            local = ", ".join(map(_quote, key["columns"]))
            remote = ", ".join(map(_quote, key["referred_columns"]))
            # Give names to constraints so the DDL journal has stable
            # fingerprints across backends and interrupted initialization.
            label = _foreign_key_label(name, i)
            constraints.append(
                f"CONSTRAINT {label} FOREIGN KEY ({local}) REFERENCES {_quote(parent)} ({remote}) "
                f"ON UPDATE {key['onupdate'].upper()} ON DELETE {key['ondelete'].upper()}",
            )
        parts[end:end] = constraints
        tables[name] = f"CREATE TABLE {_quote(name)} (" + ", ".join(parts) + ") " + suffix
    return {name: tables[name] for name in order.static_order()}


def initialization_sql(schema: MySQLSchema) -> dict[str, str]:
    revision = schema.bundle.head
    tables = _resource(schema, revision, "initialize")
    catalog = _resource(schema, revision, "comments")
    required = schema.required(revision)["tables"]
    profile = schema.bundle.vector_profile
    if profile:
        vectors = profile.mysql_tables()
        atomic = "pc_atomic_memory_current"
        parts, suffix = _clauses(tables[atomic])
        extra = Table.reflect(vectors[atomic]).columns["embedding"]
        vector_parts, _ = _clauses(vectors[atomic])
        parts.extend(part for part in vector_parts if _tokens(part)[0] == "vector")
        parts = [
            extra + " " + _comment(catalog[atomic]["columns"]["embedding"]) if _tokens(part)[0] == "embedding" else part
            for part in parts
        ]
        tables[atomic] = f"CREATE TABLE {_quote(atomic)} (" + ", ".join(parts) + ") " + suffix
    for name, statement in schema.optional_tables.items():
        if name in required:
            tables[name] = _with_comments(name, statement, catalog[name])
    if tables.keys() != {*required, _CONTROL_TABLE}:
        raise MigrationError("invalid_bundle", "Native initialization does not cover the selected profile.")
    return tables if schema.logical_references else _native_tables(tables, required)


_EXTENSION = re.compile(
    r"(`?)([a-z][a-z0-9_]{0,63})\1\s+"
    r"(varchar\([1-9][0-9]{0,3}\)|datetime\(3\)|bigint|int)"
    r"(?:\s+(not null|null))?"
    r"(?:\s+default\s+(null|[0-9]+|current_timestamp\(3\)|'(?:[^'\\]|'')*'))?"
    r"(?:\s+comment\s+('(?:[^'\\]|'')+'))?",
    re.I | re.ASCII,
)


def _extension_column(text: str, names: set[str]) -> str:
    """Render a small allowlist of omittable columns, never an input SQL fragment."""
    match = _EXTENSION.fullmatch(text)
    if not match:
        raise MigrationError("invalid_review", "Unsupported audit column declaration.")
    _, name, kind, nullability, default, comment = match.groups()
    kind = kind.lower()
    required = (nullability or "").lower() == "not null"
    if name.lower() in names:
        raise MigrationError("extension_conflict", f"Column {name} already exists.")
    names.add(name.lower())
    result = _quote(name) + " " + kind.upper() + (" NOT NULL" if required else " NULL")
    if default is None or default.lower() == "null":
        if required:
            raise MigrationError("invalid_review", f"Column {name} requires a non-null default.")
    elif kind == "datetime(3)" and default.lower() == "current_timestamp(3)":
        result += " DEFAULT CURRENT_TIMESTAMP(3)"
    elif (
        kind in {"int", "bigint"}
        and default.isdigit()
        and len(default) <= 19
        and int(default) < 2 ** (31 if kind == "int" else 63)
    ):
        result += " DEFAULT " + str(int(default))
    elif kind.startswith("varchar") and default.startswith("'") and len(_literal(default)) <= int(kind[8:-1]):
        result += " DEFAULT '" + _literal(default).replace("'", "''") + "'"
    else:
        raise MigrationError("invalid_review", f"Unsupported default for {name}.")
    if comment:
        result += " " + _comment(_literal(comment))
    return result


def _reviewed_create(name: str, registered: str, reviewed: str) -> str:
    original = _without_native_defaults(registered)
    if original == reviewed:
        return registered
    if name == _CONTROL_TABLE:
        raise MigrationError("invalid_review", "The revision table cannot be extended.")
    _tokens(reviewed)
    parts, suffix = _clauses(original)
    additions, candidate_suffix = _clauses(reviewed)
    if (
        original.partition("(")[0] != reviewed.partition("(")[0]
        or suffix != candidate_suffix
        or additions[: len(parts)] != parts
        or len(additions) <= len(parts)
    ):
        raise MigrationError("invalid_review", f"Only new columns may be appended to {name}.")
    names = {column.lower() for column in Table.reflect(registered).columns}
    columns = [_extension_column(value, names) for value in additions[len(parts) :]]
    body, options = _clauses(registered)
    return f"CREATE TABLE {_quote(name)} (" + ", ".join(body + columns) + ") " + options


def sql_document(statements: tuple[str, ...]) -> str:
    return ";\n\n".join(statements) + ";\n"


def fresh_operations(schema: MySQLSchema, reviewed: str | None = None) -> list[Operation]:
    operations = []
    inventory: dict[str, Any] = {"tables": {}, "views": [], "triggers": []}
    tables = initialization_sql(schema)
    required = schema.required(schema.bundle.head)["tables"]
    if reviewed is not None:
        statements = reviewed.rstrip().removesuffix(";").split(";\n\n")
        if len(statements) != len(tables):
            raise MigrationError("invalid_review", "The review must contain the complete initialization SQL.")
        tables = {
            name: _reviewed_create(name, sql, statement)
            for (name, sql), statement in zip(tables.items(), statements, strict=True)
        }
    for name, sql in tables.items():
        table = Table.reflect(sql)
        managed = required[name]["columns"] if name in required else ("version_num",)
        if not all(table.comments.get(key) for key in ["", *managed]) or _tokens(sql)[2] != name:
            raise MigrationError("invalid_bundle", f"Invalid final definition for {name}.")
        inventory["tables"][name] = table.layout
        operations.append(Operation(name, _without_native_defaults(sql), None, table.fingerprint()))
    schema.verify(inventory, schema.bundle.head)
    return operations


def seed(connection, schema: MySQLSchema, configuration: dict[str, Any]) -> None:
    """Initialize only the target's domain state on a verified, entirely empty layout."""
    import runpy

    from sqlalchemy import text

    for name in [*schema.required(schema.bundle.head)["tables"], _CONTROL_TABLE]:
        if connection.exec_driver_sql("SELECT 1 FROM " + _quote(name) + " LIMIT 1").first():  # noqa: S608 -- registered, quoted table
            raise MigrationError("recovery_required", f"Unexpected rows in newly initialized {name}.")
    connection.execute(
        text(
            "INSERT INTO pc_artifact_processing_schema "
            "(singleton,schema_version,source_version,phase,migration_id,config_manifest) "
            "VALUES (1,1515,1515,'complete','fresh',:manifest)"
        ),
        {"manifest": json.dumps(configuration["processing_manifest"], sort_keys=True, separators=(",", ":"))},
    )
    connection.exec_driver_sql("INSERT INTO pc_atomic_memory_evidence_schema (schema_version) VALUES ('p0005')")
    module = "server_vector_domain.py" if schema.bundle.vector_profile else "server_domain.py"
    runpy.run_path(str(schema.bundle.snapshot_directory / module))["apply"](connection, configuration=configuration)
    if connection.exec_driver_sql("SELECT name,revision FROM pc_access_relationship_heads").all() != [
        ("authorization", 0)
    ]:
        raise MigrationError("data_integrity_error", "The authorization head was not initialized.")
