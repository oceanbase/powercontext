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

"""Stable public exports for PowerContext clients."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from powercontext.artifacts import (
        Artifact,
        ArtifactAddress,
        ArtifactCatalog,
        ArtifactDraft,
        ArtifactLineage,
        ArtifactRef,
        ArtifactStore,
    )
    from powercontext.context import Artifacts, PowerContext, Sources
    from powercontext.errors import (
        ArtifactError,
        ArtifactFamilyMismatchError,
        ArtifactNotFoundError,
        AtomicMemoryEvidenceError,
        ConnectorError,
        ConnectorSubmissionRejectedError,
        InvalidArtifactReferenceError,
        InvalidConnectorError,
        InvalidConnectorRunError,
        InvalidSourceAdapterError,
        InvalidSourceDefinitionError,
        InvalidSourceEntryError,
        InvalidSourceObservationError,
        InvalidSourceProjectionError,
        InvalidSourceReferenceError,
        InvalidSourceResultError,
        PowerContextError,
        RevisionConflictError,
        SourceAdapterNotFoundError,
        SourceConflictError,
        SourceDefinitionNotFoundError,
        SourceError,
        SourceNotFoundError,
        SourceProjectionNotFoundError,
    )
    from powercontext.sources import (
        AdapterSourceDefinition,
        MemoryEvidenceDeclaration,
        Source,
        SourceAdapter,
        SourceCatalog,
        SourceCatalogBackend,
        SourceDefinition,
        SourceDefinitionRegistry,
        SourceEvidence,
        SourceLineRangeLocator,
        SourceLocator,
        SourceMaterialization,
        SourceProjection,
        SourceProjectionKey,
        SourceRef,
        SourceSequenceLocator,
        SourceStore,
    )
    from powercontext.triggers import PolicyTransition, Trigger

__all__ = [
    "AdapterSourceDefinition",
    "Artifact",
    "ArtifactAddress",
    "ArtifactCatalog",
    "ArtifactDraft",
    "ArtifactError",
    "ArtifactFamilyMismatchError",
    "ArtifactLineage",
    "ArtifactNotFoundError",
    "ArtifactRef",
    "ArtifactStore",
    "Artifacts",
    "AtomicMemoryEvidenceError",
    "ConnectorError",
    "ConnectorSubmissionRejectedError",
    "InvalidArtifactReferenceError",
    "InvalidConnectorError",
    "InvalidConnectorRunError",
    "InvalidSourceAdapterError",
    "InvalidSourceDefinitionError",
    "InvalidSourceEntryError",
    "InvalidSourceObservationError",
    "InvalidSourceProjectionError",
    "InvalidSourceReferenceError",
    "InvalidSourceResultError",
    "MemoryEvidenceDeclaration",
    "PolicyTransition",
    "PowerContext",
    "PowerContextError",
    "RevisionConflictError",
    "Source",
    "SourceAdapter",
    "SourceAdapterNotFoundError",
    "SourceCatalog",
    "SourceCatalogBackend",
    "SourceConflictError",
    "SourceDefinition",
    "SourceDefinitionNotFoundError",
    "SourceDefinitionRegistry",
    "SourceError",
    "SourceEvidence",
    "SourceLineRangeLocator",
    "SourceLocator",
    "SourceMaterialization",
    "SourceNotFoundError",
    "SourceProjection",
    "SourceProjectionKey",
    "SourceProjectionNotFoundError",
    "SourceRef",
    "SourceSequenceLocator",
    "SourceStore",
    "Sources",
    "Trigger",
]


_PUBLIC_SUBMODULES = ("artifacts", "context", "errors", "sources", "triggers")


def __getattr__(name: str) -> object:
    # A short-lived Ops process should not construct the SDK model graph just to
    # inspect local files. Keep the same exports and cache their original objects.
    if name in _PUBLIC_SUBMODULES:
        from importlib import import_module

        return import_module(f".{name}", __name__)
    if name in __all__:
        from powercontext import artifacts, context, errors, sources, triggers

        for module in (artifacts, context, errors, sources, triggers):
            if hasattr(module, name):
                value = getattr(module, name)
                globals()[name] = value
                return value
    message = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(message)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | set(_PUBLIC_SUBMODULES))
