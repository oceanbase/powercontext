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


"""仅通过现有 Dashboard 会话请求上下文预览。"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from powercontext.server.dashboard.api import DashboardAPI, ReadError

FAMILIES = ("memory", "experience", "profile", "topic-memory")


def preview_entry_limit(runtime: Any) -> int:
    # 自定义应用可能未声明内置 Runtime 的策略。保留原先的请求上限。
    return getattr(runtime, "context_assembly_max_entries", len(FAMILIES) + 1)


class PreviewRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    scope_id: str = Field(max_length=256, pattern=r"\S")
    query: str = Field(max_length=8192, pattern=r"\S")
    max_bytes: int = Field(ge=512, le=32768)
    families: list[Literal["memory", "experience", "profile", "topic-memory"]] = Field(min_length=1, max_length=4)

    @field_validator("families")
    @classmethod
    def unique_families(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("duplicate family")  # noqa: TRY003
        return values


def _receipt(receipt: dict[str, Any], request: PreviewRequest) -> dict[str, Any]:
    selected = [
        {
            "kind": item["kind"],
            "scope": item["artifact_address"]["scope_id"],
            "artifact": item["artifact_address"]["artifact"]["artifact_id"],
            "revision": item["artifact_address"]["artifact"]["revision"],
            "bytes": item["rendered_bytes"],
            "truncated": item["truncated"],
        }
        for item in receipt["selected"]
    ]
    omitted = receipt["omitted"]
    # 仅在所有请求类别均完成检索且明确报告未召回时才说明没有匹配。
    families = {"atomic-memory" if f == "memory" else f for f in request.families}
    searches = receipt.get("retrieval", {}).get("searches", [])
    no_matches = (
        not selected
        and {item["family"] for item in omitted} == families
        and all(item["reason"] == "not_retrieved" for item in omitted)
        and {item["family"] for item in searches} == families
        and all(item["outcome"] == "completed" for item in searches)
    )
    return {"selected": selected, "omitted": omitted, "no_matches": no_matches}


async def prepare_preview(api: DashboardAPI, preview: PreviewRequest) -> dict[str, Any]:
    cap = preview_entry_limit(api.app.state.application)
    if len(preview.families) > cap:
        raise ReadError(422, "preview_family_limit")
    memory_limit = 2 if len(preview.families) < cap else 1
    sections = [{"family": f, "limit": memory_limit if f == "memory" else 1} for f in FAMILIES if f in preview.families]
    result = await api.read(
        "/v1/context/prepare",
        {
            "scope_id": preview.scope_id,
            "query": preview.query,
            "max_bytes": preview.max_bytes,
            "include_receipt": True,
            "assembly": {"sections": sections},
        },
    )
    receipt = result.get("receipt")
    if not (
        (result.get("status") == "ready" and isinstance(result.get("content"), str))
        or (result.get("status") == "empty" and result.get("content") is None and "content" in result)
    ):
        raise ReadError(502, "service_unavailable")
    return {"content": result["content"], "receipt": _receipt(receipt, preview) if receipt is not None else None}
