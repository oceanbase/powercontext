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

"""Map an explicit Dashboard preview to one authorized context preparation."""

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from powercontext.server.dashboard.api import DashboardAPI, ReadError

MAX_FAMILIES = 4


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope_id: str = Field(max_length=256, pattern=r"\S")
    query: str = Field(max_length=8192, pattern=r"\S")
    families: list[Literal["memory", "experience", "profile", "topic-memory"]] = Field(
        min_length=1, max_length=MAX_FAMILIES
    )
    max_bytes: int = Field(ge=512, le=32768)


def preview_limits(api: DashboardAPI) -> dict[int, int]:
    """Map each allowed selection size to the same per-type limit for the form and preparation."""
    max_entries = api.app.state.application.context_assembly_max_entries
    return {count: min(2, max_entries // count) for count in range(1, min(MAX_FAMILIES, max_entries) + 1)}


def _empty_message(receipt: dict[str, Any] | None, families: Sequence[str]) -> str:
    if not receipt:
        return "preview_empty"
    reasons = {group["reason"] for group in receipt["omitted"]}
    if reasons & {"below_min_bytes", "no_fitting_truncation"}:
        return "preview_no_space"

    # Search counts measure calls. Require zero-hit evidence for every requested family.
    requested = {"atomic-memory" if family == "memory" else family for family in families}
    searches = [s for s in receipt["retrieval"]["searches"] if s["family"] in requested]
    if (
        reasons == {"not_retrieved"}
        and {group["family"] for group in receipt["omitted"]} == requested
        and {search["family"] for search in searches} == requested
        and all(search["outcome"] == "completed" for search in searches)
    ):
        return "preview_no_matches"
    return "preview_empty"


async def prepare_preview(api: DashboardAPI, preview: PreviewRequest) -> dict[str, Any]:
    count = len(preview.families)
    limit = preview_limits(api).get(count)
    if limit is None or len(set(preview.families)) != count:
        raise ReadError(422, "invalid_request")
    result = await api.read(
        "/v1/context/prepare",
        {
            "scope_id": preview.scope_id,
            "query": preview.query,
            "max_bytes": preview.max_bytes,
            "include_receipt": True,
            "assembly": {"sections": [{"family": family, "limit": limit} for family in preview.families]},
        },
    )
    content = result["content"]
    receipt = result.get("receipt")
    if result["status"] == "empty" and content is None:
        message = _empty_message(receipt, preview.families)
    elif result["status"] == "ready" and isinstance(content, str) and content:
        message = None
    else:
        raise ReadError(502, "invalid_response")
    return {
        "content": content,
        "used_bytes": len(content.encode("utf-8")) if content is not None else 0,
        "budget": preview.max_bytes,
        "receipt": receipt,
        "empty_message": message,
    }
