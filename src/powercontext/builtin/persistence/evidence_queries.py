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

"""Exact, bounded Scope-qualified lookups for retained evidence."""

from sqlalchemy import and_, bindparam, column, text, tuple_

# Each identity binds three values. Leave room for the family on SQLite
# builds that limit a statement to 999 variables.
EVIDENCE_PAGE_SIZE = 300


def with_evidence_keys(statement, dialect, columns, keys):
    """Restrict a read to a non-empty page of distinct compound keys."""
    if len(keys) == 1:
        return statement.where(*(field == value for field, value in zip(columns, keys[0], strict=True)))
    if dialect != "sqlite":
        return statement.where(tuple_(*columns).in_(keys))
    # Older SQLite versions scan the table for tuple IN. Join a VALUES
    # relation instead. Expanding one tuple bind keeps the statement
    # cacheable even when the number of keys varies between pages.
    rows = (
        text("SELECT * FROM :keys")
        .bindparams(bindparam("keys", value=keys, expanding=True, type_=tuple_(*columns).type))
        .columns(*(column(field.name, field.type) for field in columns))
    )
    rows.name_cte_columns = True
    page = rows.cte("evidence_keys")
    return statement.join(page, and_(*(field == page.c[field.name] for field in columns)))
