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

"""Request-local ceilings for authenticated personal access tokens."""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass

from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.authz.models import AccessAction, AccessDecision, PrincipalRef, ResourceRef

# These are ceilings on Access decisions. Operations also need their own opt-in.
_READ = frozenset({
    AccessAction.SCOPE_READ,
    AccessAction.ARTIFACT_READ,
    AccessAction.HANDOFF_EVIDENCE_INSPECT,
    AccessAction.PROMPT_USE,
})
_CONTRIBUTE = _READ | {AccessAction.SCOPE_CONTRIBUTE, AccessAction.ARTIFACT_WRITE, AccessAction.HANDOFF_ACKNOWLEDGE}
# Review endpoints also reauthorize the evidence and any existing mutation target.
_REVIEW = frozenset({
    AccessAction.SCOPE_REVIEW,
    AccessAction.SCOPE_READ,
    AccessAction.ARTIFACT_READ,
    AccessAction.ARTIFACT_WRITE,
})
PROFILE_ACTIONS = {
    "read": _READ,
    "contribute": _CONTRIBUTE,
    "review": _REVIEW,
    "workspace": _CONTRIBUTE | _REVIEW,
}


@dataclass(frozen=True, slots=True)
class _Pat:
    principal: PrincipalRef
    credential_id: str
    profile: str
    actions: frozenset[AccessAction]
    # Only an explicit all_authorized token has no ceiling. An empty selection allows nothing.
    scope_ids: frozenset[str] | None

    def contains(self, scope_id: str | None) -> bool:
        return scope_id is not None and (self.scope_ids is None or scope_id in self.scope_ids)

    def restrict(
        self,
        actor: PrincipalRef,
        action: AccessAction,
        resource: ResourceRef,
        decision: AccessDecision,
        operation: str,
        *,
        background: PrincipalRef | None,
    ) -> AccessDecision:
        # Automatic review runs inside generation but acts on the service's
        # own grants. Its evidence must still be inside the submitted Scope.
        if (
            actor.type == "service"
            and actor == background
            and operation == "auto_approve_candidate"
            and action in {AccessAction.SCOPE_REVIEW, AccessAction.SCOPE_READ, AccessAction.ARTIFACT_READ}
            and self.contains(resource.scope_id)
        ):
            return decision
        # access.self is authentication only. The HTTP gate separately admits each operation.
        if actor == self.principal:
            if action is AccessAction.ACCESS_SELF:
                return decision
            # Never admit the host-binding fallback. A non-exact selection is
            # safe only for all_authorized, with per-Scope filtering before aggregation.
            if action is AccessAction.SERVER_OBSERVE and (
                operation
                in {"get_server_info", "get_capabilities", "get_source_limits", "list_scopes", "get_default_scope"}
                or (
                    self.scope_ids is None
                    and operation in {"resolve_scope_selection", "get_stats", "get_handoff_report"}
                )
            ):
                return decision
        if actor != self.principal or action not in self.actions or not self.contains(resource.scope_id):
            return AccessDecision(False, "credential-restricted", decision.policy_revision)
        return decision


current_pat: ContextVar[_Pat | None] = ContextVar("powercontext_pat", default=None)


PatToken = Token[_Pat | None]


def begin_pat(
    principal: PrincipalRef,
    *,
    credential_id: str,
    permission_profile: str | None,
    resource_mode: str | None,
    scope_ids: frozenset[str],
) -> PatToken:
    """Bind validated PAT metadata for a request, including any in-process delegation."""
    if permission_profile is None:
        raise AccessDeniedError
    actions = PROFILE_ACTIONS.get(permission_profile)
    if (
        principal.type != "user"
        or not credential_id.startswith("pat:")
        or len(credential_id) == 4
        or actions is None
        or resource_mode not in {"selected", "all_authorized"}
        or (resource_mode == "all_authorized" and scope_ids)
    ):
        raise AccessDeniedError
    selected = frozenset(scope_ids) if resource_mode == "selected" else None
    return current_pat.set(_Pat(principal, credential_id, permission_profile, actions, selected))


def reset_pat(token: PatToken) -> None:
    current_pat.reset(token)


def require_non_pat() -> None:
    if current_pat.get() is not None:
        raise AccessDeniedError


def require_pat_scope(scope_id: str | None) -> None:
    pat = current_pat.get()
    if pat is not None and not pat.contains(scope_id):
        raise AccessDeniedError
