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

# Generated from src/powercontext_integration_lifecycle/scope_binding_errors.py; do not edit.
# Edit the source and run `make integration-lifecycle` instead.

"""Typed Scope binding failures that the Scope clients raise and the lifecycle flows classify."""

from __future__ import annotations


class ScopeBindingError(RuntimeError):
    """Raised when the integration cannot establish one current Scope."""


class ScopeBindingResponseError(ScopeBindingError):
    """A Scope response could not be decoded or did not contain a valid Scope ID."""


class ScopeBindingUnavailableError(ScopeBindingError):
    """Transport failure, timeout, exhausted budget, or HTTP 503, whose status it keeps."""

    def __init__(self, status: int | None = None) -> None:
        self.status = status
        super().__init__("PowerContext is unavailable" if status is None else f"PowerContext returned HTTP {status}")


class ScopeBindingRejectedError(ScopeBindingError):
    """The Server rejected the credential."""


class ScopeBindingStatusError(ScopeBindingError):
    """A non-successful HTTP status outside the fixed classifications, with the error code the Server sent."""

    def __init__(self, status: int, path: str, code: str | None = None) -> None:
        self.status = status
        self.path = path
        self.code = code
        super().__init__(f"PowerContext returned HTTP {status}")
