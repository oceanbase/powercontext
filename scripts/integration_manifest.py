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
# ruff: noqa: C901, RUF001, S603, S607, SIM102, TRY003, TRY004

"""Repository contract for PowerContext integration capabilities."""

from __future__ import annotations

import ast
import json
import re
import shlex
import subprocess
import tomllib
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class IntegrationKind(StrEnum):
    AGENT_HOST = "agent_host"
    FRAMEWORK_ADAPTER = "framework_adapter"
    EVALUATION_HARNESS = "evaluation_harness"


class IntegrationAvailability(StrEnum):
    RELEASED = "released"
    MASTER_ONLY = "master_only"
    EXPERIMENTAL = "experimental"
    PROPOSED = "proposed"
    UNSUPPORTED = "unsupported"


class IntegrationCapability(StrEnum):
    """A user-observable capability, never an authorization grant.

    candidate_review permits listing and reading candidates only. It does not
    imply approval, rejection, revision, or any other decision authority.
    """

    MEMORY_READ = "memory_read"
    MEMORY_WRITE = "memory_write"
    SOURCE_CAPTURE = "source_capture"
    CONTEXT_INJECTION = "context_injection"
    FLUSH_OR_CHECKPOINT = "flush_or_checkpoint"
    WORK_CONTRACT = "work_contract"
    HANDOFF = "handoff"
    ACKNOWLEDGE = "acknowledge"
    TASK_OUTCOME = "task_outcome"
    EXPERIENCE_READ_OR_GENERATE = "experience_read_or_generate"
    SKILL_READ_OR_GENERATE = "skill_read_or_generate"
    CANDIDATE_REVIEW = "candidate_review"
    TOPIC_MEMORY_READ = "topic_memory_read"
    EXTERNAL_SKILL = "external_skill"
    PRE_COMPACTION_CAPTURE = "pre_compaction_capture"
    SLASH_COMMAND = "slash_command"
    SCOPE_ORGANIZATION = "scope_organization"
    ARTIFACT_PUBLICATION = "artifact_publication"
    PERSISTENT_SCOPE_BINDING = "persistent_scope_binding"


class SupportProfile(StrEnum):
    MINIMAL = "minimal"
    RECOMMENDED = "recommended"
    FULL = "full"


class PreCompactionMode(StrEnum):
    UNSUPPORTED = "unsupported"
    BEST_EFFORT = "best_effort"
    REQUIRED_CAPABLE = "required_capable"


class ToolSurfaceProbe(StrEnum):
    SERVER_MCP = "server_mcp"
    JSON_PROMPT_HOOK = "json_prompt_hook"
    ANTIGRAVITY_PROMPT_HOOK = "antigravity_prompt_hook"
    ZCODE_PROMPT_HOOK = "zcode_prompt_hook"
    KIMI_CODE_MCP = "kimi_code_mcp"
    KIMI_CODE_PROMPT_HOOK = "kimi_code_prompt_hook"
    KIMI_CODE_SCOPE = "kimi_code_scope"
    DIFY_TOOLS = "dify_tools"
    DSH_MCP = "dsh_mcp"
    DSH_LIFECYCLE = "dsh_lifecycle"
    DSH_COMMANDS = "dsh_commands"
    HERMES_OPERATIONS = "hermes_operations"
    HERMES_COMMANDS = "hermes_commands"
    OPENCLAW_TOOLS = "openclaw_tools"
    OPENCLAW_LIFECYCLE = "openclaw_lifecycle"
    OPENCODE_TOOLS = "opencode_tools"
    OPENCODE_LIFECYCLE = "opencode_lifecycle"
    PI_TOOLS = "pi_tools"
    PI_COMMANDS = "pi_commands"
    PI_LIFECYCLE = "pi_lifecycle"
    PYDANTIC_AI_TOOLS = "pydantic_ai_tools"
    PYDANTIC_AI_LIFECYCLE = "pydantic_ai_lifecycle"
    LANGCHAIN_MIDDLEWARE = "langchain_middleware"
    DEEPAGENTS_ADAPTER = "deepagents_adapter"
    LANGGRAPH_TOOLS = "langgraph_tools"
    BUB_TOOLS = "bub_tools"
    BUB_LIFECYCLE = "bub_lifecycle"


MINIMAL_CAPABILITIES = frozenset({
    IntegrationCapability.MEMORY_READ,
    IntegrationCapability.MEMORY_WRITE,
    IntegrationCapability.SOURCE_CAPTURE,
    IntegrationCapability.CONTEXT_INJECTION,
})
RECOMMENDED_CAPABILITIES = MINIMAL_CAPABILITIES | frozenset({
    IntegrationCapability.WORK_CONTRACT,
    IntegrationCapability.HANDOFF,
    IntegrationCapability.ACKNOWLEDGE,
    IntegrationCapability.TASK_OUTCOME,
})
FULL_CAPABILITIES = RECOMMENDED_CAPABILITIES | frozenset({
    IntegrationCapability.EXPERIENCE_READ_OR_GENERATE,
    IntegrationCapability.SKILL_READ_OR_GENERATE,
    IntegrationCapability.CANDIDATE_REVIEW,
    IntegrationCapability.EXTERNAL_SKILL,
})
IMPLEMENTED_AVAILABILITY = frozenset({
    IntegrationAvailability.RELEASED,
    IntegrationAvailability.MASTER_ONLY,
    IntegrationAvailability.EXPERIMENTAL,
})


class IntegrationEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    implementation: tuple[str, ...] = ()
    documentation: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()

    @field_validator("implementation", "documentation", "tests")
    @classmethod
    def validate_relative_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        if len(paths) != len(set(paths)):
            raise ValueError("evidence paths must be unique")
        for value in paths:
            if not value.strip():
                raise ValueError("evidence paths must not be empty")
            path = Path(value)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("evidence paths must be repository-relative")
        return paths

    @property
    def is_complete(self) -> bool:
        return bool(self.implementation and self.documentation and self.tests)

    @property
    def has_any(self) -> bool:
        return bool(self.implementation or self.documentation or self.tests)


class PreCompactionLifecycle(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: PreCompactionMode
    surface: str | None = Field(default=None, min_length=1, pattern=r"^[A-Za-z0-9_.:-]+$")
    required_mode_opt_in: str | None = Field(default=None, min_length=1, pattern=r"^[A-Za-z0-9_.:-]+$")
    evidence: IntegrationEvidence = Field(default_factory=IntegrationEvidence)

    @model_validator(mode="after")
    def validate_surface_and_evidence(self) -> PreCompactionLifecycle:
        if self.mode is PreCompactionMode.UNSUPPORTED:
            if self.surface is not None or self.required_mode_opt_in is not None or self.evidence.has_any:
                raise ValueError("unsupported pre-compaction lifecycle cannot declare a surface, opt-in, or evidence")
            return self
        if self.surface is None:
            raise ValueError(f"{self.mode.value} pre-compaction lifecycle requires a public surface")
        if self.mode is PreCompactionMode.REQUIRED_CAPABLE:
            if self.required_mode_opt_in is None:
                raise ValueError("required_capable pre-compaction lifecycle requires an explicit opt-in surface")
            if not self.evidence.is_complete:
                raise ValueError(
                    "required_capable pre-compaction lifecycle requires focused implementation, docs, and tests"
                )
        elif self.required_mode_opt_in is not None:
            raise ValueError("only required_capable pre-compaction lifecycle may declare a required-mode opt-in")
        return self


class IntegrationLifecycle(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pre_compaction: PreCompactionLifecycle


class AvailabilityDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    en: str = Field(min_length=1)
    zh: str = Field(min_length=1)


class ToolExposure(BaseModel):
    """A normalized host-visible tool, hook, command, or adapter surface."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[A-Za-z0-9_.:-]+$")
    capabilities: tuple[IntegrationCapability, ...] = ()
    non_profile_reason: str | None = None

    @field_validator("capabilities")
    @classmethod
    def validate_unique_capabilities(
        cls, values: tuple[IntegrationCapability, ...]
    ) -> tuple[IntegrationCapability, ...]:
        if len(values) != len(set(values)):
            raise ValueError("tool capabilities must not contain duplicates")
        return values

    @model_validator(mode="after")
    def validate_classification(self) -> ToolExposure:
        if self.capabilities and self.non_profile_reason is not None:
            raise ValueError("a tool is either capability-mapped or explicitly outside profiles")
        if not self.capabilities and not self.non_profile_reason:
            raise ValueError("a tool without capabilities needs a non_profile_reason")
        return self


class IntegrationToolset(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?$")
    probe: ToolSurfaceProbe
    tools: tuple[ToolExposure, ...] = Field(min_length=1)

    @field_validator("tools")
    @classmethod
    def validate_unique_tools(cls, tools: tuple[ToolExposure, ...]) -> tuple[ToolExposure, ...]:
        if len({tool.id for tool in tools}) != len(tools):
            raise ValueError("toolset tool ids must be unique")
        return tools


class IntegrationDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?$")
    kind: IntegrationKind
    availability: IntegrationAvailability
    capabilities: tuple[IntegrationCapability, ...] = ()
    profiles: tuple[SupportProfile, ...] = ()
    toolsets: tuple[str, ...] = ()
    lifecycle: IntegrationLifecycle | None = None
    evidence: IntegrationEvidence = Field(default_factory=IntegrationEvidence)
    release_tag: str | None = None
    proposal: str | None = None
    rationale: str | None = None

    @field_validator("id")
    @classmethod
    def reject_reserved_id(cls, value: str) -> str:
        if value == "shared":
            raise ValueError("'shared' is reserved for cross-host workspace Scope bindings")
        return value

    @field_validator("capabilities", "profiles", "toolsets")
    @classmethod
    def validate_unique_values(cls, values: tuple[StrEnum | str, ...]) -> tuple[StrEnum | str, ...]:
        if len(values) != len(set(values)):
            raise ValueError("capabilities, profiles, and toolsets must not contain duplicates")
        return values


class IntegrationManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = Field(ge=1)
    availability_definitions: dict[IntegrationAvailability, AvailabilityDefinition]
    toolsets: tuple[IntegrationToolset, ...] = ()
    integrations: tuple[IntegrationDeclaration, ...] = Field(min_length=1)
    directory_exclusions: dict[str, str] = Field(default_factory=dict)
    documentation_waivers: dict[IntegrationKind, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_declarations(self) -> IntegrationManifest:
        if self.schema_version != 2:
            raise ValueError(f"unsupported integration manifest schema version: {self.schema_version}")
        if set(self.availability_definitions) != set(IntegrationAvailability):
            raise ValueError("availability definitions must cover every availability state")
        if any(
            not description.strip()
            for definition in self.availability_definitions.values()
            for description in (definition.en, definition.zh)
        ):
            raise ValueError("availability definitions must not be empty")
        toolsets = {toolset.id: toolset for toolset in self.toolsets}
        if len(toolsets) != len(self.toolsets):
            raise ValueError("toolset ids must be unique")
        if len({integration.id for integration in self.integrations}) != len(self.integrations):
            raise ValueError("integration ids must be unique")
        for directory, rationale in self.directory_exclusions.items():
            if not re.fullmatch(r"[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?", directory) or not rationale.strip():
                raise ValueError("directory exclusions need a directory name and a non-empty rationale")
        if set(self.directory_exclusions) & {integration.id for integration in self.integrations}:
            raise ValueError("an integration cannot be both declared and excluded")
        if any(not rationale.strip() for rationale in self.documentation_waivers.values()):
            raise ValueError("documentation waivers need a non-empty rationale")
        used_toolsets: set[str] = set()
        for integration in self.integrations:
            unknown = set(integration.toolsets) - toolsets.keys()
            if unknown:
                raise ValueError(f"{integration.id}: unknown toolsets: {sorted(unknown)!r}")
            used_toolsets.update(integration.toolsets)
            if integration.availability in IMPLEMENTED_AVAILABILITY:
                if not integration.evidence.is_complete:
                    raise ValueError(f"{integration.id}: implemented integrations need implementation, docs, and tests")
                if not integration.toolsets:
                    raise ValueError(f"{integration.id}: implemented integrations need a tool surface assertion")
                if integration.availability is IntegrationAvailability.RELEASED and not integration.release_tag:
                    raise ValueError(f"{integration.id}: released integrations need a release_tag")
                if integration.proposal or integration.rationale:
                    raise ValueError(
                        f"{integration.id}: implemented integrations cannot use proposal or rationale evidence"
                    )
                if frozenset(integration.capabilities) != capabilities_from_toolsets(integration.toolsets, toolsets):
                    raise ValueError(f"{integration.id}: capabilities must equal its tool surface capabilities")
            elif integration.availability is IntegrationAvailability.PROPOSED:
                if not integration.proposal:
                    raise ValueError(f"{integration.id}: proposed integrations need a proposal pointer")
                if integration.toolsets or integration.profiles:
                    raise ValueError(f"{integration.id}: proposed integrations cannot claim current support")
                if integration.release_tag or integration.rationale:
                    raise ValueError(f"{integration.id}: proposed integrations need only proposal evidence")
            else:
                if not integration.rationale:
                    raise ValueError(f"{integration.id}: unsupported integrations need a rationale pointer")
                if (
                    integration.capabilities
                    or integration.profiles
                    or integration.toolsets
                    or integration.evidence.has_any
                ):
                    raise ValueError(f"{integration.id}: unsupported integrations cannot claim current support")
                if integration.release_tag or integration.proposal:
                    raise ValueError(f"{integration.id}: unsupported integrations need only rationale evidence")
            if integration.kind is not IntegrationKind.AGENT_HOST and integration.profiles:
                raise ValueError("only agent_host integrations may declare support profiles")
            if integration.kind is not IntegrationKind.AGENT_HOST and integration.lifecycle is not None:
                raise ValueError("only agent_host integrations may declare lifecycle conformance")
            if integration.kind is IntegrationKind.AGENT_HOST and integration.availability in IMPLEMENTED_AVAILABILITY:
                if frozenset(integration.profiles) != derived_profiles(integration.capabilities):
                    raise ValueError(f"agent_host {integration.id!r} profiles must equal its derived profiles")
            if integration.kind is IntegrationKind.AGENT_HOST:
                if integration.lifecycle is None:
                    if integration.availability in IMPLEMENTED_AVAILABILITY:
                        raise ValueError(
                            f"implemented agent_host {integration.id!r} must declare pre-compaction lifecycle conformance"
                        )
                    continue
                pre_compaction = integration.lifecycle.pre_compaction
                if pre_compaction.mode is PreCompactionMode.UNSUPPORTED:
                    if IntegrationCapability.PRE_COMPACTION_CAPTURE in integration.capabilities:
                        raise ValueError(
                            f"{integration.id}: unsupported pre-compaction lifecycle cannot claim "
                            "pre_compaction_capture"
                        )
                else:
                    required = {
                        IntegrationCapability.PRE_COMPACTION_CAPTURE,
                        IntegrationCapability.SOURCE_CAPTURE,
                        IntegrationCapability.FLUSH_OR_CHECKPOINT,
                    }
                    missing = required - set(integration.capabilities)
                    if missing:
                        values = sorted(capability.value for capability in missing)
                        raise ValueError(
                            f"{integration.id}: pre-compaction lifecycle is missing capabilities: {values!r}"
                        )
                    surfaces = {
                        tool.id
                        for toolset_id in integration.toolsets
                        for tool in toolsets[toolset_id].tools
                        if IntegrationCapability.PRE_COMPACTION_CAPTURE in tool.capabilities
                    }
                    if not any(
                        tool_id == pre_compaction.surface or tool_id.startswith(f"{pre_compaction.surface}:")
                        for tool_id in surfaces
                    ):
                        raise ValueError(
                            f"{integration.id}: pre-compaction surface {pre_compaction.surface!r} "
                            "is not exposed by its toolsets"
                        )
        unused = set(toolsets) - used_toolsets
        if unused:
            raise ValueError(f"toolsets must be referenced by an integration: {sorted(unused)!r}")
        return self


def capabilities_from_toolsets(
    toolset_ids: Iterable[str], toolsets: dict[str, IntegrationToolset]
) -> frozenset[IntegrationCapability]:
    return frozenset(
        capability
        for toolset_id in toolset_ids
        for tool in toolsets[toolset_id].tools
        for capability in tool.capabilities
    )


def derived_profiles(capabilities: Iterable[IntegrationCapability]) -> frozenset[SupportProfile]:
    declared = frozenset(capabilities)
    profiles: set[SupportProfile] = set()
    if declared >= MINIMAL_CAPABILITIES:
        profiles.add(SupportProfile.MINIMAL)
    if declared >= RECOMMENDED_CAPABILITIES:
        profiles.add(SupportProfile.RECOMMENDED)
    if declared >= FULL_CAPABILITIES:
        profiles.add(SupportProfile.FULL)
    return frozenset(profiles)


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPOSITORY_ROOT / "integrations" / "capabilities.toml"
DOCUMENTATION_PATHS = {
    "en": REPOSITORY_ROOT / "docs" / "en" / "docs" / "integrations" / "capabilities.md",
    "zh": REPOSITORY_ROOT / "docs" / "zh" / "docs" / "integrations" / "capabilities.md",
}


def load_integration_manifest(path: Path = MANIFEST_PATH) -> IntegrationManifest:
    with path.open("rb") as handle:
        return IntegrationManifest.model_validate(tomllib.load(handle))


def integration_directory_errors(
    manifest: IntegrationManifest, repository_root: Path = REPOSITORY_ROOT
) -> tuple[str, ...]:
    """Check both directions of directory coverage, including localized documentation."""
    root = repository_root / "integrations"
    if not root.is_dir():
        return ("missing integrations/ directory",)
    present = {path.name for path in root.iterdir() if path.is_dir()}
    declared = {integration.id for integration in manifest.integrations}
    excluded = set(manifest.directory_exclusions)
    errors = [f"integrations/{name}/: present but undeclared" for name in sorted(present - declared - excluded)]
    errors.extend(f"integrations/{name}/: declared but absent" for name in sorted(declared - present))
    errors.extend(f"integrations/{name}/: excluded but absent" for name in sorted(excluded - present))
    for integration in manifest.integrations:
        if integration.kind in manifest.documentation_waivers:
            continue
        for locale in ("en", "zh"):
            pointer = f"docs/{locale}/docs/integrations/{integration.id}.md"
            if not (repository_root / pointer).is_file():
                errors.append(f"{integration.id}: missing {locale} integration documentation: {pointer}")
            elif (
                integration.availability is not IntegrationAvailability.UNSUPPORTED
                and pointer not in integration.evidence.documentation
            ):
                errors.append(f"{integration.id}: undocumented {locale} evidence: {pointer}")
    return tuple(errors)


def evidence_path_errors(manifest: IntegrationManifest, repository_root: Path = REPOSITORY_ROOT) -> tuple[str, ...]:
    errors: list[str] = []
    for integration in manifest.integrations:
        if (
            integration.availability in IMPLEMENTED_AVAILABILITY
            or integration.availability is IntegrationAvailability.PROPOSED
        ):
            for category, paths in (
                ("implementation", integration.evidence.implementation),
                ("documentation", integration.evidence.documentation),
                ("tests", integration.evidence.tests),
            ):
                for pointer in paths:
                    resolved = (repository_root / pointer).resolve()
                    if not resolved.is_relative_to(repository_root.resolve()):
                        errors.append(f"{integration.id}: {category} escapes the repository: {pointer}")
                    elif not resolved.is_file():
                        errors.append(f"{integration.id}: missing {category} evidence: {pointer}")
            if integration.lifecycle is not None:
                lifecycle_evidence = integration.lifecycle.pre_compaction.evidence
                for category, paths in (
                    ("implementation", lifecycle_evidence.implementation),
                    ("documentation", lifecycle_evidence.documentation),
                    ("tests", lifecycle_evidence.tests),
                ):
                    for pointer in paths:
                        resolved = (repository_root / pointer).resolve()
                        if not resolved.is_relative_to(repository_root.resolve()):
                            errors.append(f"{integration.id}: lifecycle {category} escapes the repository: {pointer}")
                        elif not resolved.is_file():
                            errors.append(f"{integration.id}: missing lifecycle {category} evidence: {pointer}")
        if integration.availability is IntegrationAvailability.PROPOSED:
            errors.extend(_proposal_pointer_errors(integration.id, integration.proposal, repository_root))
        elif integration.availability is IntegrationAvailability.UNSUPPORTED:
            errors.extend(_rationale_pointer_errors(integration.id, integration.rationale, repository_root))
    return tuple(errors)


def _proposal_pointer_errors(integration_id: str, pointer: str | None, repository_root: Path) -> list[str]:
    if pointer is None:
        return [f"{integration_id}: missing proposal pointer"]
    if re.fullmatch(r"https://github\.com/[^/]+/[^/]+/(?:issues|pull)/\d+(?:#.*)?", pointer):
        return []
    path = Path(pointer)
    if (
        path.is_absolute()
        or ".." in path.parts
        or "rfcs" not in path.parts
        or path.suffix != ".md"
        or not (repository_root / path).is_file()
    ):
        return [f"{integration_id}: invalid proposal pointer: {pointer}"]
    return []


def _rationale_pointer_errors(integration_id: str, pointer: str | None, repository_root: Path) -> list[str]:
    if pointer is None:
        return [f"{integration_id}: missing rationale pointer"]
    path = Path(pointer)
    if (
        path.is_absolute()
        or ".." in path.parts
        or path.parts[:1] != ("docs",)
        or path.suffix != ".md"
        or not (repository_root / path).is_file()
    ):
        return [f"{integration_id}: invalid rationale pointer: {pointer}"]
    return []


def release_tag_errors(manifest: IntegrationManifest, repository_root: Path = REPOSITORY_ROOT) -> tuple[str, ...]:
    errors: list[str] = []
    for integration in manifest.integrations:
        if integration.availability is not IntegrationAvailability.RELEASED:
            continue
        result = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/tags/{integration.release_tag}"],
            cwd=repository_root,
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            errors.append(f"{integration.id}: release tag does not resolve: {integration.release_tag}")
    return tuple(errors)


def tool_surface_errors(manifest: IntegrationManifest, repository_root: Path = REPOSITORY_ROOT) -> tuple[str, ...]:
    errors: list[str] = []
    for toolset in manifest.toolsets:
        try:
            actual = _probe_toolset(toolset.probe, repository_root)
        except ValueError as error:
            errors.append(f"{toolset.id}: {error}")
            continue
        expected = {tool.id for tool in toolset.tools}
        if actual != expected:
            missing = sorted(expected - actual)
            unexpected = sorted(actual - expected)
            errors.append(f"{toolset.id}: tool surface drift (missing {missing!r}; unexpected {unexpected!r})")
    for integration in manifest.integrations:
        if "server-mcp" in integration.toolsets:
            errors.extend(_mcp_configuration_errors(integration.id, repository_root))
    return tuple(errors)


def _probe_toolset(probe: ToolSurfaceProbe, root: Path) -> set[str]:
    if probe is ToolSurfaceProbe.SERVER_MCP:
        from mcp_catalog import server_mcp_tools

        return {tool.name for tool in server_mcp_tools()}
    if probe is ToolSurfaceProbe.JSON_PROMPT_HOOK:
        return _prompt_hook_ids(root)
    if probe is ToolSurfaceProbe.KIMI_CODE_SCOPE:
        script = _read(root, "integrations/kimi-code/plugins/powercontext/scripts/scope.mjs")
        if not all(
            marker in script
            for marker in ("['resolve', 'bind', 'unbind'].includes(action)", "/v1/scope-bindings/clear", "resolveScope")
        ):
            raise ValueError("missing Kimi workspace binding commands")
        return {"kimi-code:scope:resolve", "kimi-code:scope:bind", "kimi-code:scope:unbind"}
    if probe in {ToolSurfaceProbe.KIMI_CODE_MCP, ToolSurfaceProbe.KIMI_CODE_PROMPT_HOOK}:
        plugin = root / "integrations/kimi-code/plugins/powercontext"
        manifest = json.loads((plugin / "kimi.plugin.json").read_text(encoding="utf-8"))
        hooks = []
        if probe is ToolSurfaceProbe.KIMI_CODE_MCP:
            entry = manifest["mcpServers"]["powercontext"]
            if entry.get("url") != "http://127.0.0.1:8000/mcp":
                raise ValueError("missing Kimi HTTP MCP endpoint")
            profiles = json.loads((plugin / "profiles.json").read_text(encoding="utf-8"))["profiles"]
            if entry["enabledTools"] != profiles["minimal"]:
                raise ValueError("Kimi default tools do not match its minimal profile")
            return set(profiles["full"])
        stop = (plugin / "hooks/stop.mjs").read_text(encoding="utf-8")
        pending = (plugin / "shared/pending.mjs").read_text(encoding="utf-8")
        if not all(marker in stop for marker in ("Stop", "stop_hook_active", "flushBoundary")):
            raise ValueError("incomplete Kimi Stop Hook")
        if not all(marker in pending for marker in ("trackReceipt", "/v1/memory/flush", "current_cursor")):
            raise ValueError("missing Kimi receipt tracking")
        hooks.append({"event": "Stop", "command": "node ./hooks/stop.mjs", "timeout": 2})
        script = (plugin / "hooks/user_prompt_submit.mjs").read_text(encoding="utf-8")
        expected = {"event": "UserPromptSubmit", "command": "node ./hooks/user_prompt_submit.mjs", "timeout": 5}
        hooks.append(expected)
        if not all(marker in script for marker in ("/v1/context/prepare", "/v1/sources/content", "message")):
            raise ValueError("missing Kimi prompt capture or context output")
        declared = manifest.get("hooks")
        if not isinstance(declared, list) or len(declared) != len(hooks) or not all(hook in declared for hook in hooks):
            raise ValueError("mismatched Kimi Hook declarations")
        return {f"kimi-code:{hook['event']}" for hook in hooks}
    if probe is ToolSurfaceProbe.ANTIGRAVITY_PROMPT_HOOK:
        return _antigravity_prompt_hook_ids(root)
    if probe is ToolSurfaceProbe.ZCODE_PROMPT_HOOK:
        return _zcode_prompt_hook_ids(root)
    if probe is ToolSurfaceProbe.DIFY_TOOLS:
        return _dify_operation_tools(root)
    if probe is ToolSurfaceProbe.DSH_MCP:
        source = _read(root, "integrations/dsh/plugins/powercontext/src/mcp.ts")
        if "@deepseek-ai/dsh-mcp-client" not in source or "mcpEndpoint" not in source:
            raise ValueError("DSH MCP bridge is incomplete")
        catalog = _read(root, "integrations/dsh/plugins/powercontext/src/mcp-operations.generated.ts")
        match = re.search(r"export const MCP_OPERATIONS = (\{[\s\S]*?\}) as const", catalog)
        if match is None:
            raise ValueError("DSH MCP catalog is missing")
        operations = json.loads(match[1])
        if not isinstance(operations, dict) or not operations:
            raise ValueError("DSH MCP catalog is empty")
        return {f"mcp__powercontext__{operation}" for operation in operations}
    if probe is ToolSurfaceProbe.DSH_LIFECYCLE:
        index = _read(root, "integrations/dsh/plugins/powercontext/src/index.ts")
        recall = _read(root, "integrations/dsh/plugins/powercontext/src/recall.ts")
        capture = _read(root, "integrations/dsh/plugins/powercontext/src/capture.ts")
        required = ("agent/pre-step", "runRecallPreStep", "prepare_context")
        capture_required = ("captureUserPrompt", "flushThrough", "flush_memory")
        return (
            {"agent:pre-step"}
            if all(marker in index or marker in recall for marker in required)
            and all(marker in capture for marker in capture_required)
            else set()
        )
    if probe is ToolSurfaceProbe.OPENCODE_TOOLS:
        return _typescript_operation_tools(
            root / "integrations/opencode/plugins/powercontext/src/index.ts", "operationTool"
        )
    if probe is ToolSurfaceProbe.OPENCODE_LIFECYCLE:
        return _opencode_lifecycle_ids(root)
    if probe is ToolSurfaceProbe.PI_TOOLS:
        return _typescript_operation_tools(
            root / "integrations/pi/plugins/powercontext/src/tools.ts", "registerOperationTool"
        )
    if probe is ToolSurfaceProbe.DSH_COMMANDS:
        return _command_id(root / "integrations/dsh/plugins/powercontext/src/commands.ts", "commands.register")
    if probe is ToolSurfaceProbe.PI_COMMANDS:
        return _command_id(root / "integrations/pi/plugins/powercontext/src/commands.ts", "pi.registerCommand")
    if probe is ToolSurfaceProbe.PI_LIFECYCLE:
        return _typescript_event_markers(
            root / "integrations/pi/plugins/powercontext/extensions/powercontext.ts",
            {"session_before_compact:flush_memory": "flushPending"},
        )
    if probe is ToolSurfaceProbe.HERMES_OPERATIONS:
        return _python_string_dict_keys(
            root / "integrations/hermes/plugins/powercontext/operations.py", "OPERATION_TOOL_MAP"
        )
    if probe is ToolSurfaceProbe.HERMES_COMMANDS:
        return _hermes_command_ids(root)
    if probe is ToolSurfaceProbe.OPENCLAW_TOOLS:
        return set(
            re.findall(
                r'POWERCONTEXT_MEMORY_[A-Z_]+_TOOL = "([^"]+)"',
                _read(root, "integrations/openclaw/plugins/memory-powercontext/src/tools.ts"),
            )
        )
    if probe is ToolSurfaceProbe.OPENCLAW_LIFECYCLE:
        return _typescript_event_markers(
            root / "integrations/openclaw/plugins/memory-powercontext/src/lifecycle.ts",
            {
                "before_prompt_build:prepare_context": "/v1/context/prepare",
                "before_compaction:flush_memory": "await flush(",
            },
        )
    if probe is ToolSurfaceProbe.PYDANTIC_AI_TOOLS:
        return _pydantic_ai_tool_ids(root)
    if probe is ToolSurfaceProbe.PYDANTIC_AI_LIFECYCLE:
        return _python_method_markers(
            root / "integrations/pydantic-ai/src/powercontext_pydantic_ai/capability.py",
            {
                "before_model_request:prepare_context": ("before_model_request", "_prepare_context("),
                "before_model_request:capture_content_source": ("before_model_request", "_capture_event("),
                "after_run:flush_memory": ("after_run", "_flush_locked("),
            },
        )
    if probe is ToolSurfaceProbe.LANGCHAIN_MIDDLEWARE:
        return _python_method_markers(
            root / "integrations/langchain/src/powercontext_langchain/middleware.py",
            {
                "wrap_model_call:prepare_context": ("wrap_model_call", "_prepare("),
                "after_agent:capture_content_source": ("after_agent", "_capture("),
            },
        )
    if probe is ToolSurfaceProbe.DEEPAGENTS_ADAPTER:
        return _python_method_markers(
            root / "integrations/deepagents/src/powercontext_deepagents/adapter.py",
            {
                "create_powercontext_deep_agent:agent_recall": (
                    "create_powercontext_deep_agent",
                    "powercontext_deep_agent_middleware(",
                ),
                "create_powercontext_deep_agent:capture_ownership": (
                    "create_powercontext_deep_agent",
                    "auto_capture=auto_capture",
                ),
                "powercontext_subagents:subagent_recall": ("powercontext_subagents", "_recall_only_subagent("),
            },
        )
    if probe is ToolSurfaceProbe.LANGGRAPH_TOOLS:
        return _python_decorator_tool_ids(root / "integrations/langgraph/src/powercontext_langgraph/tools.py")
    if probe is ToolSurfaceProbe.BUB_TOOLS:
        return _python_decorator_tool_ids(root / "integrations/bub/src/powercontext_bub/tools.py")
    if probe is ToolSurfaceProbe.BUB_LIFECYCLE:
        return _python_method_markers(
            root / "integrations/bub/src/powercontext_bub/plugin.py",
            {
                "before_llm_call:prepare_context": ("before_llm_call", "_prepare_context("),
                "before_llm_call:capture_content_source": ("before_llm_call", "_capture_event("),
                "save_state:flush_memory": ("save_state", "_flush_captured_sources("),
            },
        )
    raise ValueError(f"unimplemented tool surface probe: {probe}")


def _dify_operation_tools(root: Path) -> set[str]:
    plugin = root / "integrations/dify/plugin"
    provider = yaml.safe_load((plugin / "provider/powercontext.yaml").read_text(encoding="utf-8"))
    pairs: set[str] = set()
    for path in provider["tools"]:
        declaration = yaml.safe_load((plugin / path).read_text(encoding="utf-8"))
        source = plugin / declaration["extra"]["python"]["source"]
        operations = {
            node.value.value
            for definition in ast.parse(source.read_text(encoding="utf-8")).body
            if isinstance(definition, ast.ClassDef)
            for node in definition.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "operation" for target in node.targets)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        }
        if len(operations) != 1:
            raise ValueError(f"{path}: expected one operation binding")
        pair = f"{declaration['identity']['name']}:{operations.pop()}"
        if pair in pairs:
            raise ValueError(f"{path}: duplicate Dify tool registration")
        pairs.add(pair)
    return pairs


def _read(root: Path, relative_path: str) -> str:
    return (root / relative_path).read_text(encoding="utf-8")


def _typescript_operation_tools(path: Path, helper: str) -> set[str]:
    source = path.read_text(encoding="utf-8")
    registrations = list(
        re.finditer(
            rf"(?:name:\s*'(?P<name>pc_[a-z_]+)'|(?P<key>pc_[a-z_]+):\s*{helper})",
            source,
        )
    )
    pairs = set()
    for index, registration in enumerate(registrations):
        end = registrations[index + 1].start() if index + 1 < len(registrations) else len(source)
        # Descriptions have no fixed length; never borrow the following tool's operation.
        operation = re.search(r"(?:operationId:\s*'|run\(runtime, exec, ')([a-z_]+)'", source[registration.end() : end])
        if operation:
            pairs.add(f"{registration.group('name') or registration.group('key')}:{operation[1]}")
    if not pairs:
        raise ValueError(f"could not extract {helper} registrations")
    return pairs


def _command_id(path: Path, registration: str) -> set[str]:
    source = path.read_text(encoding="utf-8")
    if registration not in source:
        raise ValueError(f"missing {registration} registration")
    match = re.search(r"(?:name:\s*|registerCommand\()'([^']+)'", source)
    if match is None:
        raise ValueError("could not extract command name")
    return {match.group(1)}


def _python_string_dict_keys(path: Path, dictionary: str) -> set[str]:
    source = path.read_text(encoding="utf-8")
    match = re.search(rf"{dictionary}:.*?=\s*\{{(?P<body>[\s\S]*?)\n\}}", source)
    if match is None:
        raise ValueError(f"could not find {dictionary}")
    return set(re.findall(r'^\s*"([^"]+)"\s*:', match.group("body"), re.MULTILINE))


def _hermes_command_ids(root: Path) -> set[str]:
    source = _read(root, "integrations/hermes/plugins/powercontext/commands.py")
    if "POWERCONTEXT_SUBCOMMANDS" not in source or '"scope"' not in source:
        raise ValueError("Hermes command surface is incomplete")
    return {"pc", "powercontext"}


def _prompt_hook_ids(root: Path) -> set[str]:
    hooks = {
        "codex": (
            "integrations/codex/plugins/powercontext/hooks/hooks.json",
            {"${PLUGIN_ROOT}": Path("..")},
        ),
        "claude-code": (
            "integrations/claude-code/plugins/powercontext/hooks/hooks.json",
            {"${CLAUDE_PLUGIN_ROOT}": Path("..")},
        ),
        "workbuddy": (
            "integrations/workbuddy/plugins/powercontext/hooks/hooks.workbuddy.json",
            {"<WORKBUDDY_HOOKS_DIR>": Path(".")},
        ),
    }
    result: set[str] = set()
    for integration_id, (json_path, placeholder_roots) in hooks.items():
        payload = json.loads(_read(root, json_path))
        events = payload.get("hooks")
        if not isinstance(events, dict):
            raise ValueError(f"{integration_id} hook config has no hooks map")
        config_path = root / json_path
        for event, registrations in events.items():
            scripts = _registered_hook_scripts(
                integration_id,
                event,
                registrations,
                config_path,
                placeholder_roots,
            )
            if _is_complete_hook(integration_id, event, scripts):
                result.add(f"{integration_id}:{event}")
            else:
                result.add(f"{integration_id}:{event}:incomplete")
    return result


def _zcode_prompt_hook_ids(root: Path) -> set[str]:
    plugin = root / "integrations/zcode/plugins/powercontext"
    definitions = {
        "UserPromptSubmit": (
            "user_prompt_submit.mjs",
            ("/v1/context/prepare", "/v1/sources/content", "hookSpecificOutput"),
        ),
        "SessionStart": ("session_start.mjs", ("/v1/context/prepare", "SessionStart", "lifecycle_generic")),
        "Stop": ("stop.mjs", ("flushBoundary", "Stop", "stop_reentry")),
    }
    result = set()
    for event, (filename, markers) in definitions.items():
        try:
            hooks = json.loads((plugin / "hooks/hooks.json").read_text(encoding="utf-8"))
            script = (plugin / "hooks" / filename).read_text(encoding="utf-8")
            registered = any(
                hook.get("type") == "process"
                and hook.get("command") == "node"
                and f"${{ZCODE_PLUGIN_ROOT}}/hooks/{filename}" in hook.get("args", [])
                for matcher in hooks["hooks"][event]
                for hook in matcher.get("hooks", [])
            )
            complete = registered and all(marker in script for marker in markers)
            if event == "Stop":
                pending = (plugin / "shared/pending.mjs").read_text(encoding="utf-8")
                complete = complete and "/v1/memory/flush" in pending and "current_cursor" in pending
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            complete = False
        result.add(f"zcode:{event}" if complete else f"zcode:{event}:incomplete")
    return result


def _antigravity_prompt_hook_ids(root: Path) -> set[str]:
    plugin = root / "integrations/antigravity/plugins/powercontext"
    hook_script = plugin / "hooks/hook.py"
    bind_script = plugin / "hooks/bind_tools.py"
    try:
        hooks = json.loads((plugin / "hooks.json").read_text(encoding="utf-8")).get("powercontext", {})
        hook_source = hook_script.read_text(encoding="utf-8")
        lifecycle_submit = (plugin / "powercontext_lifecycle/user_prompt_submit.py").read_text(encoding="utf-8")
        combined_hook_source = hook_source + "\n" + lifecycle_submit
        bind_source = bind_script.read_text(encoding="utf-8")
    except (OSError, ValueError, TypeError, AttributeError):
        return {
            "antigravity:SessionStart:incomplete",
            "antigravity:PreInvocation:incomplete",
            "antigravity:PreToolUse:incomplete",
        }

    definitions = {
        "SessionStart": (
            "./hooks/hook.py session-start",
            hook_source,
            ("run_session_start", "injectSteps", "resolve_scope_id"),
        ),
        "PreInvocation": (
            "./hooks/hook.py pre-invocation",
            combined_hook_source,
            ("run_user_prompt_submit", "injectSteps", "/v1/sources/content", "/v1/context/prepare"),
        ),
        "PreToolUse": (
            "./hooks/bind_tools.py",
            bind_source,
            ("resolve_scope_id", "overwrite", "call_mcp_tool"),
        ),
    }
    result: set[str] = set()
    for event, (cmd_marker, source, markers) in definitions.items():
        entries = hooks.get(event) if isinstance(hooks, dict) else None
        registered = False
        if isinstance(entries, list) and entries:
            if event == "PreToolUse":
                registered = any(
                    isinstance(group, dict)
                    and any(
                        isinstance(item, dict) and cmd_marker in str(item.get("command", ""))
                        for item in group.get("hooks", [])
                    )
                    for group in entries
                )
            else:
                registered = any(
                    isinstance(item, dict) and cmd_marker in str(item.get("command", "")) for item in entries
                )
        complete = registered and all(marker in source for marker in markers)
        result.add(f"antigravity:{event}" if complete else f"antigravity:{event}:incomplete")
    return result


def _is_complete_hook(integration_id: str, event: str, scripts: set[Path]) -> bool:
    if event == "UserPromptSubmit":
        return any(_is_complete_prompt_hook(script) for script in scripts)
    expected_script = {
        ("codex", "SessionStart"): "session_binding.py",
        ("codex", "PreToolUse"): "bind_tools.py",
        ("codex", "Stop"): "token_savings.py",
        ("claude-code", "SessionStart"): "session_start.py",
    }.get((integration_id, event))
    return expected_script is not None and any(
        script.is_file() and script.name == expected_script for script in scripts
    )


def _registered_hook_scripts(
    integration_id: str,
    event: str,
    registrations: object,
    config_path: Path,
    placeholder_roots: dict[str, Path],
) -> set[Path]:
    if not isinstance(registrations, list):
        raise ValueError(f"{integration_id} {event} hook registrations must be a list")
    scripts: set[Path] = set()
    for registration in registrations:
        if not isinstance(registration, dict):
            raise ValueError(f"{integration_id} {event} hook registration must be an object")
        commands = registration.get("hooks")
        if not isinstance(commands, list):
            raise ValueError(f"{integration_id} {event} hook registration has no hooks list")
        for command in commands:
            script = _python_script_from_hook_command(
                integration_id,
                event,
                command,
                config_path,
                placeholder_roots,
            )
            if script is not None:
                scripts.add(script)
    return scripts


def _python_script_from_hook_command(
    integration_id: str,
    event: str,
    command: object,
    config_path: Path,
    placeholder_roots: dict[str, Path],
) -> Path | None:
    if not isinstance(command, dict) or command.get("type") != "command":
        return None
    executable = command.get("command")
    if not isinstance(executable, str):
        raise ValueError(f"{integration_id} {event} command hook has no command")
    try:
        tokens = shlex.split(executable)
    except ValueError as error:
        raise ValueError(f"{integration_id} {event} command hook cannot be parsed") from error
    arguments = command.get("args", [])
    if not isinstance(arguments, list):
        raise ValueError(f"{integration_id} {event} command hook args must be a string list")
    for argument in arguments:
        if not isinstance(argument, str):
            raise ValueError(f"{integration_id} {event} command hook args must be a string list")
        tokens.append(argument)
    invocation = _unwrap_uv_run(tokens)
    if len(invocation) < 2 or not _is_python_executable(invocation[0]):
        return None
    script = invocation[1]
    if not script.endswith(".py"):
        return None
    return _resolve_registered_hook_script(script, config_path, placeholder_roots)


def _unwrap_uv_run(tokens: list[str]) -> list[str]:
    if not tokens or Path(tokens[0]).name != "uv":
        return tokens
    if len(tokens) < 2 or tokens[1] != "run":
        return []
    index = 2
    while index < len(tokens):
        option = tokens[index]
        if option in {"--frozen", "--quiet"}:
            index += 1
        elif option == "--project" and index + 1 < len(tokens):
            index += 2
        else:
            break
    return tokens[index:]


def _is_python_executable(executable: str) -> bool:
    return (
        executable == "<POWERCONTEXT_PYTHON>"
        or re.fullmatch(r"python(?:3(?:\.\d+)*)?(?:\.exe)?", Path(executable).name) is not None
    )


def _resolve_registered_hook_script(
    token: str,
    config_path: Path,
    placeholder_roots: dict[str, Path],
) -> Path:
    for placeholder, relative_root in placeholder_roots.items():
        if token == placeholder or token.startswith(f"{placeholder}/"):
            relative_path = token.removeprefix(placeholder).lstrip("/")
            candidate = config_path.parent / relative_root / relative_path
            break
    else:
        candidate = Path(token)
        if not candidate.is_absolute():
            candidate = config_path.parent / candidate
    resolved = candidate.resolve()
    plugin_root = config_path.parent.parent.resolve()
    if not resolved.is_relative_to(plugin_root):
        raise ValueError(f"registered hook script escapes the plugin root: {token}")
    return resolved


def _is_complete_prompt_hook(script: Path) -> bool:
    if not script.is_file():
        return False
    source = script.read_text(encoding="utf-8")
    # The hooks put their plugin root on sys.path, so a hook can run the prompt flow from a plugin module. Only the
    # module that provides the flow counts: other hooks import its HTTP helpers without running the flow.
    modules = [
        script.parents[1].joinpath(*node.module.split(".")).with_suffix(".py")
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
        and node.level == 0
        and node.module is not None
        and any(alias.name == "run_user_prompt_submit" for alias in node.names)
    ]
    source = "\n".join([source, *(module.read_text(encoding="utf-8") for module in modules if module.is_file())])
    return all(marker in source for marker in ("/v1/context/prepare", "/v1/sources/content", "/v1/memory/flush"))


def _python_method_markers(path: Path, markers: dict[str, tuple[str, str]]) -> set[str]:
    source = path.read_text(encoding="utf-8")
    actual: set[str] = set()
    for identifier, (method, marker) in markers.items():
        method_match = re.search(
            rf"(?:async\s+)?def {method}\([^)]*\).*?(?=\n    (?:async\s+)?def |\Z)", source, re.DOTALL
        )
        if method_match is None or marker not in method_match.group(0):
            raise ValueError(f"missing {method} surface for {marker}")
        actual.add(identifier)
    return actual


def _typescript_event_markers(path: Path, markers: dict[str, str]) -> set[str]:
    source = path.read_text(encoding="utf-8")
    actual: set[str] = set()
    for identifier, marker in markers.items():
        event, _ = identifier.split(":", maxsplit=1)
        match = re.search(rf'(?:api|pi)\.on\(["\']{event}["\'][\s\S]*?(?=\n  (?:api|pi)\.on|\n\}}\n|\Z)', source)
        if match is None or marker not in match.group(0):
            raise ValueError(f"missing {event} surface for {marker}")
        actual.add(identifier)
    return actual


def _opencode_lifecycle_ids(root: Path) -> set[str]:
    source = _read(root, "integrations/opencode/plugins/powercontext/src/index.ts")

    def require(owner: str, end: str, *markers: str) -> None:
        match = re.search(rf"{re.escape(owner)}[\s\S]*?{end}", source)
        if match is None or not all(marker in match.group(0) for marker in markers):
            raise ValueError(f"missing {owner} surface for {', '.join(markers)}")

    # The prompt hook prepares and captures the turn; the transform hook adds the prepared context to the request.
    require("'chat.message': async", r"\n    \},\n", "prepareTurn(")
    require("'experimental.chat.messages.transform': async", r"\n    \},\n", "${CONTEXT_PREFIX}\\n")
    require("async function prepareTurn(", r"\n\}\n", "'prepare_context'", "capturePrompt(")
    require("async function capturePrompt(", r"\n\}\n", "'capture_content_source'", "flushThrough(")
    require("async function flushThrough(", r"\n\}\n", "'flush_memory'")
    return {"chat.message:prepare_context", "chat.message:capture_content_source", "chat.message:flush_memory"}


def _pydantic_ai_tool_ids(root: Path) -> set[str]:
    return set(
        re.findall(
            r"self\.add_function\(\s*self\.(powercontext_[a-z_]+)",
            _read(root, "integrations/pydantic-ai/src/powercontext_pydantic_ai/toolset.py"),
        )
    )


def _python_decorator_tool_ids(path: Path) -> set[str]:
    identifiers = set(re.findall(r'@tool\([^\n]*?(?:name=)?"([^"]+)"', path.read_text(encoding="utf-8")))
    if not identifiers:
        raise ValueError("could not extract decorated tools")
    return identifiers


def _mcp_configuration_errors(integration_id: str, root: Path) -> list[str]:
    paths = {
        "antigravity": "integrations/antigravity/plugins/powercontext/mcp_config.json",
        "codex": "integrations/codex/plugins/powercontext/.mcp.json",
        "claude-code": "integrations/claude-code/plugins/powercontext/.mcp.json",
        "workbuddy": "integrations/workbuddy/plugins/powercontext/.mcp.json",
        "zcode": "integrations/zcode/plugins/powercontext/.mcp.json",
    }
    path = paths.get(integration_id)
    if path is None:
        return []
    serialized = json.dumps(json.loads(_read(root, path)))
    return (
        []
        if "/mcp" in serialized and "powercontext" in serialized
        else [f"{integration_id}: missing PowerContext MCP config"]
    )


_KIND_LABELS = {
    "en": {
        IntegrationKind.AGENT_HOST: "Agent host",
        IntegrationKind.FRAMEWORK_ADAPTER: "Framework adapter",
        IntegrationKind.EVALUATION_HARNESS: "Evaluation harness",
    },
    "zh": {
        IntegrationKind.AGENT_HOST: "Agent 宿主",
        IntegrationKind.FRAMEWORK_ADAPTER: "框架适配器",
        IntegrationKind.EVALUATION_HARNESS: "评测 harness",
    },
}
_AVAILABILITY_LABELS = {
    "en": {
        IntegrationAvailability.RELEASED: "Released",
        IntegrationAvailability.MASTER_ONLY: "Master only",
        IntegrationAvailability.EXPERIMENTAL: "Experimental",
        IntegrationAvailability.PROPOSED: "Proposed",
        IntegrationAvailability.UNSUPPORTED: "Unsupported",
    },
    "zh": {
        IntegrationAvailability.RELEASED: "已发布",
        IntegrationAvailability.MASTER_ONLY: "仅 master",
        IntegrationAvailability.EXPERIMENTAL: "实验性",
        IntegrationAvailability.PROPOSED: "提议中",
        IntegrationAvailability.UNSUPPORTED: "不支持",
    },
}


def render_integration_capability_reference(manifest: IntegrationManifest, locale: str) -> str:
    """Render the concise, generated capability matrix for one documentation locale."""

    if locale not in {"en", "zh"}:
        raise ValueError(f"unsupported locale: {locale}")
    if locale == "en":
        front_matter = (
            "---\n"
            "title: Integration capability matrix\n"
            "description: Compare integration availability, support profiles, pre-compaction behavior, and declared capabilities.\n"
            "---\n\n# Integration capability matrix\n\n"
            "This generated matrix is a repository contract, not a public HTTP capability API.\n\n"
            "candidate_review permits listing and reading candidates only; it never grants decision authority.\n\n"
            "## Availability\n\n"
        )
        profile_heading = "## Support profiles\n\n"
        profile_lines = (
            "- **Minimal**: Memory read/write, Source capture, and Context injection.\n"
            "- **Recommended**: Minimal plus Work Contract, Handoff, acknowledgement, and Task Outcome.\n"
            "- **Full**: Recommended plus Experience, Skill, Candidate review, and External Skill.\n\n"
        )
        lifecycle_heading = "## Pre-compaction lifecycle\n\n"
        lifecycle_lines = (
            "- `unsupported`: no maintained public host pre-compaction boundary is available.\n"
            "- `best_effort`: the public boundary runs bounded checkpoint work, but failure does not stop compaction.\n"
            "- `required_capable`: an explicit required mode can stop host compaction until the captured Source position is acknowledged.\n\n"
        )
        matrix_heading = "## Current matrix\n\n"
    else:
        front_matter = (
            "---\ntitle: 集成能力矩阵\ndescription: 对照各项集成的可用状态、支持范围、压缩前行为和声明能力。\n"
            "---\n\n# 集成能力矩阵\n\n"
            "本矩阵由仓库 contract 生成，不是公开 HTTP capability API。\n\n"
            "candidate_review 仅可列举和读取候选材料，不授予决策权限。\n\n"
            "## 可用性\n\n"
        )
        profile_heading = "## 支持 Profile\n\n"
        profile_lines = (
            "- **Minimal**：Memory 读写、Source capture 和 Context injection。\n"
            "- **Recommended**：Minimal 加上 Work Contract、Handoff、acknowledgement 和 Task Outcome。\n"
            "- **Full**：Recommended 加上 Experience、Skill、Candidate review 和 External Skill。\n\n"
        )
        lifecycle_heading = "## 压缩前生命周期\n\n"
        lifecycle_lines = (
            "- `unsupported`：没有受维护的公开宿主压缩前边界。\n"
            "- `best_effort`：公开边界会执行有界 checkpoint 工作，但失败不会阻止压缩。\n"
            "- `required_capable`：显式启用 required 模式后，宿主可在捕获的 Source position 获得确认前停止压缩。\n\n"
        )
        matrix_heading = "## 当前矩阵\n\n"
    availability_lines = [
        f"- **{_AVAILABILITY_LABELS[locale][availability]}**: "
        f"{getattr(manifest.availability_definitions[availability], locale)}"
        for availability in IntegrationAvailability
    ]
    rows = [
        "| ID | Kind | Availability | Profiles | Pre-compaction mode | Public surface | Capabilities |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for integration in manifest.integrations:
        profiles = ", ".join(profile.value for profile in integration.profiles) or "—"
        capabilities = "<br>".join(capability.value for capability in integration.capabilities) or "—"
        pre_compaction = integration.lifecycle.pre_compaction if integration.lifecycle is not None else None
        lifecycle_mode = pre_compaction.mode.value if pre_compaction is not None else "—"
        lifecycle_surface = pre_compaction.surface if pre_compaction is not None and pre_compaction.surface else "—"
        rows.append(
            f"| {integration.id} | {_KIND_LABELS[locale][integration.kind]} | "
            f"{_AVAILABILITY_LABELS[locale][integration.availability]} | {profiles} | {lifecycle_mode} | "
            f"{lifecycle_surface} | {capabilities} |"
        )
    return (
        front_matter
        + "\n".join(availability_lines)
        + "\n\n"
        + profile_heading
        + profile_lines
        + lifecycle_heading
        + lifecycle_lines
        + matrix_heading
        + "\n".join(rows)
        + "\n"
    )


__all__ = [
    "DOCUMENTATION_PATHS",
    "FULL_CAPABILITIES",
    "IMPLEMENTED_AVAILABILITY",
    "MANIFEST_PATH",
    "MINIMAL_CAPABILITIES",
    "RECOMMENDED_CAPABILITIES",
    "AvailabilityDefinition",
    "IntegrationAvailability",
    "IntegrationCapability",
    "IntegrationDeclaration",
    "IntegrationEvidence",
    "IntegrationKind",
    "IntegrationLifecycle",
    "IntegrationManifest",
    "IntegrationToolset",
    "PreCompactionLifecycle",
    "PreCompactionMode",
    "SupportProfile",
    "ToolExposure",
    "ToolSurfaceProbe",
    "capabilities_from_toolsets",
    "derived_profiles",
    "evidence_path_errors",
    "integration_directory_errors",
    "load_integration_manifest",
    "release_tag_errors",
    "render_integration_capability_reference",
    "tool_surface_errors",
]
