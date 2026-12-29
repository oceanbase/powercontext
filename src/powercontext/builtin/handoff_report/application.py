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

"""Read-only Handoff reports over a resolved Scope selection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime

from powercontext.artifacts import ArtifactAddress
from powercontext.builtin.handoff_report.canonical import finalize_digests
from powercontext.builtin.handoff_report.protocols import HandoffReadAdapter, ScopeSelectionResolver
from powercontext.builtin.handoff_report.report import HandoffReport, HandoffReportSummary, ScopeHandoffReport
from powercontext.builtin.scope.models import ScopeDescriptor, ScopeSelection


class HandoffReportApplication:
    """Build exact Handoff state without introducing another organization model."""

    def __init__(self, scopes: ScopeSelectionResolver, handoffs: HandoffReadAdapter, /) -> None:
        self._scopes = scopes
        self._handoffs = handoffs

    async def get_report(
        self,
        selection: ScopeSelection,
        /,
        *,
        generated_at: datetime | None = None,
        filter_scopes: Callable[[Sequence[ScopeDescriptor]], Awaitable[Sequence[ScopeDescriptor]]] | None = None,
    ) -> HandoffReport:
        """Resolve one common selection and freeze each Scope at an exact Handoff revision."""

        scopes = await self._scopes.resolve_selection(selection)
        if filter_scopes is not None:
            scopes = tuple(await filter_scopes(scopes))
        latest = await self._handoffs.latest_many(tuple(scope.scope_id for scope in scopes))
        projected: list[ScopeHandoffReport] = []
        for scope in scopes:
            handoff = latest.get(scope.scope_id)
            if handoff is None:
                projected.append(ScopeHandoffReport(scope=scope, status="no_handoff"))
                continue

            reference = handoff.as_ref()
            projected.append(
                ScopeHandoffReport(
                    scope=scope,
                    status=handoff.content.disposition,
                    handoff=ArtifactAddress(scope_id=scope.scope_id, artifact=reference),
                    content=handoff.content,
                )
            )

        entries = tuple(projected)
        report = HandoffReport(
            selection=selection,
            scope_ids=tuple(scope.scope_id for scope in scopes),
            generated_at=datetime.now(UTC) if generated_at is None else generated_at,
            summary=HandoffReportSummary(
                continuable_count=sum(entry.status == "continuable" for entry in entries),
                blocked_count=sum(entry.status == "blocked" for entry in entries),
                complete_count=sum(entry.status == "complete" for entry in entries),
                no_handoff_count=sum(entry.status == "no_handoff" for entry in entries),
            ),
            scopes=entries,
        )
        return finalize_digests(report)


__all__ = ["HandoffReportApplication"]
