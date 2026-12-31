# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from powercontext.server.dashboard.api import DashboardAPI, ReadError

QUERY_LIMIT = 8192
Memory = dict[str, Any]


async def active_revision(api: DashboardAPI, scope: str, artifact: str, revision: int) -> Memory:
    memory = await api.atomic_memory_get(scope, artifact, revision)
    if memory["state"] != "active" or memory["artifact_id"] != artifact or memory["revision"] != revision:
        raise ReadError(404, "not_found")
    return memory


async def suggestions(api: DashboardAPI, scope: str, source: Memory) -> dict[str, Any]:
    text = source["text"]
    results = await api.read(
        "/v1/atomic-memory/search",
        {"scope_id": scope, "mode": "text", "query": text[:QUERY_LIMIT], "limit": 6},
    )
    seen = {source["artifact_id"]}
    memories = []
    for hit in results["hits"]:
        memory = hit["memory"]
        artifact = memory["artifact"]["artifact_id"]
        if memory["state"] != "active" or artifact in seen:
            continue
        seen.add(artifact)
        memories.append(memory)
        if len(memories) == 5:
            break
    return {"suggestions": memories, "shortened": len(text) > QUERY_LIMIT}


def text_changes(left: str, right: str) -> list[tuple[str, str, bool]]:
    if left == right:
        return [(left, right, False)]
    # 逐段保留空格、换行和标点。超长或高度重复的文本只比较公共前后缀, 避免二次复杂度。
    if len(left) + len(right) <= QUERY_LIMIT:
        pattern = r"[a-zA-Z]+|[0-9]+|[ \t]+|."
        a = re.findall(pattern, left, re.DOTALL)
        b = re.findall(pattern, right, re.DOTALL)
        if len(a) + len(b) <= 2048:
            return [
                ("".join(a[i:j]), "".join(b[k:m]), tag != "equal")
                for tag, i, j, k, m in SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
            ]
    start = 0
    limit = min(len(left), len(right))
    while start < limit and left[start] == right[start]:
        start += 1
    end = 0
    while start + end < limit and left[-end - 1] == right[-end - 1]:
        end += 1
    return [
        (left[:start], right[:start], False),
        (left[start : len(left) - end], right[start : len(right) - end], True),
        (left[len(left) - end :], right[len(right) - end :], False),
    ]
