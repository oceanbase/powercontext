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

"""Hide secrets in the JSON results ``pc`` commands print."""

from __future__ import annotations

from collections.abc import Callable


def redact_values(value: object, redact: Callable[[str], str]) -> object:
    """Redact every string inside a JSON-ready value, so field names and literals stay valid JSON.

    >>> redact_values({"schema_version": 1, "ok": True, "detail": "key 1"}, lambda text: text.replace("1", "***"))
    {'schema_version': 1, 'ok': True, 'detail': 'key ***'}
    """

    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {name: redact_values(item, redact) for name, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact_values(item, redact) for item in value]
    return value


__all__ = ["redact_values"]
