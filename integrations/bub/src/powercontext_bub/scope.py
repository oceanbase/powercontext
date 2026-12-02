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

"""Resolve Bub workspaces to server-owned PowerContext Scopes."""

from __future__ import annotations

import hashlib
from pathlib import Path

from powercontext.client import PowerContextClient
from powercontext.http import ResolveScopeBindingRequest, ScopeBindingKey

from ._git_worktree import SHARED_WORKSPACE_INTEGRATION, workspace_identity, workspace_locations


def workspace_binding_key(workspace: str | Path | None) -> ScopeBindingKey | None:
    """Return an opaque binding key for the workspace identity exposed by Bub."""

    if workspace is None:
        return None
    return _legacy_workspace_key(workspace)


def shared_workspace_binding_key(workspace: str | Path | None) -> ScopeBindingKey | None:
    """Return the cross-host shared binding key for the checkout containing ``workspace``."""

    if workspace is None:
        return None
    shared_root, _host_path = workspace_locations(str(Path(workspace).expanduser()), git_root=False)[0]
    return _shared_workspace_key(shared_root)


def workspace_binding_keys(workspace: str | Path | None) -> list[ScopeBindingKey]:
    """Return the workspace keys that resolution tries in order.

    At both the current checkout and a linked Git worktree's main checkout, the shared checkout key precedes Bub's
    legacy directory key.
    """

    if workspace is None:
        return []
    keys: list[ScopeBindingKey] = []
    for shared_root, host_path in workspace_locations(str(Path(workspace).expanduser()), git_root=False):
        shared_key = _shared_workspace_key(shared_root)
        if shared_key is not None:
            keys.append(shared_key)
        if host_path is not None:
            keys.append(_legacy_workspace_key(host_path))
    return keys


def _shared_workspace_key(workspace: str | Path) -> ScopeBindingKey | None:
    identity = workspace_identity(str(Path(workspace).expanduser()))
    if identity is None:
        return None
    return ScopeBindingKey(
        integration=SHARED_WORKSPACE_INTEGRATION,
        kind="workspace",
        external_id=identity,
    )


def _legacy_workspace_key(workspace: str | Path) -> ScopeBindingKey:
    workspace_identity_str = str(Path(workspace).expanduser().resolve())
    return ScopeBindingKey(
        integration="bub",
        kind="workspace",
        external_id=hashlib.sha256(workspace_identity_str.encode()).hexdigest(),
    )


async def resolve_scope_id(
    client: PowerContextClient,
    *,
    explicit_scope_id: str | None,
    binding_keys: list[ScopeBindingKey],
) -> str:
    """Resolve an explicit Scope or workspace binding on the server."""

    scope = await client.resolve_scope_binding(
        ResolveScopeBindingRequest(
            explicit_scope_id=explicit_scope_id,
            binding_keys=binding_keys,
        )
    )
    return scope.scope_id
