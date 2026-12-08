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

from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal, cast

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.memory import MemoryExtractionInput, MemoryExtractionOutput
from powercontext.builtin.artifacts.prompt import (
    Prompt,
    PromptContent,
    PromptError,
    PromptKey,
    PromptRegistry,
    SystemPromptEntry,
)
from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
from powercontext.builtin.artifacts.prompt.service import PromptService

KEY = "memory.extract"
BASELINE = "Deployment baseline for memory extraction."


def _registry(*, system_prompts: dict[str, SystemPromptEntry] | None = None) -> PromptRegistry:
    return PromptRegistry(builtin_prompt_definitions(), supported=frozenset({KEY}), system_prompts=system_prompts or {})


def _prompt(
    mode: Literal["auto", "custom"],
    instructions: str = "",
    *,
    system_prompt_id: str | None = None,
    revision: int = 1,
) -> Prompt:
    return Prompt(
        artifact_id=KEY,
        revision=revision,
        content=PromptContent(
            schema_version="powercontext.prompt.v2",
            mode=mode,
            instructions=instructions,
            demonstrations=(),
            system_prompt_id=system_prompt_id,
        ),
    )


def _baseline() -> dict[str, SystemPromptEntry]:
    return {"deployment-baseline": SystemPromptEntry(version=2, keys={KEY: BASELINE})}


def test_system_prompt_entry_normalizes_and_validates_text() -> None:
    entry = SystemPromptEntry(version=2, keys={KEY: "  Baseline text.  "})
    assert entry.keys[KEY] == "Baseline text."

    with pytest.raises(ValidationError):
        SystemPromptEntry(version=0, keys={KEY: "Baseline text."})
    with pytest.raises(ValidationError):
        SystemPromptEntry(version=1, keys={KEY: "   "})
    with pytest.raises(ValidationError):
        SystemPromptEntry(version=1, keys=cast(dict[PromptKey, str], {"not.a.prompt": "Baseline text."}))


def test_version_one_content_cannot_bind_and_stays_canonical() -> None:
    with pytest.raises(ValidationError):
        PromptContent(
            schema_version="powercontext.prompt.v1",
            mode="auto",
            instructions="",
            demonstrations=(),
            system_prompt_id="deployment-baseline",
        )

    content = PromptContent(schema_version="powercontext.prompt.v1", mode="auto", instructions="", demonstrations=())
    assert "system_prompt_id" not in content.model_dump(mode="json")
    assert "system_prompt_id" not in json.loads(content.model_dump_json())


def test_version_two_content_keeps_the_binding_field() -> None:
    content = _prompt("auto", system_prompt_id="deployment-baseline").content
    dumped = content.model_dump(mode="json")
    assert dumped["system_prompt_id"] == "deployment-baseline"
    assert PromptContent.model_validate_json(content.model_dump_json()) == content

    unbound = _prompt("auto").content
    assert unbound.model_dump(mode="json")["system_prompt_id"] is None


def test_registry_rejects_unknown_or_operation_scoped_identifiers() -> None:
    registry = _registry(system_prompts=_baseline())

    with pytest.raises(PromptError) as unknown:
        registry.validate(KEY, _prompt("auto", system_prompt_id="missing-baseline").content)
    assert unknown.value.code == "unknown_system_prompt_id"

    other_key = SystemPromptEntry(version=1, keys={"profile.generate": "Profile only."})
    with pytest.raises(PromptError) as scoped:
        _registry(system_prompts={"deployment-baseline": other_key}).validate(
            KEY, _prompt("auto", system_prompt_id="deployment-baseline").content
        )
    assert scoped.value.code == "unknown_system_prompt_id"

    _registry(system_prompts=_baseline()).validate(KEY, _prompt("auto", system_prompt_id="deployment-baseline").content)


def test_auto_binding_replaces_the_builtin_system_prompt() -> None:
    registry = _registry(system_prompts=_baseline())
    definition = registry.get(KEY)
    builtin = definition.resolve("scope-a", None, system_prompts=registry.system_prompts)

    bound = definition.resolve(
        "scope-a", _prompt("auto", system_prompt_id="deployment-baseline"), system_prompts=registry.system_prompts
    )
    assert bound.selection == "built_in"
    assert bound.compiled_instructions == BASELINE
    assert bound.instructions == ""
    assert bound.demonstrations == ()
    assert bound.artifact is None
    assert bound.system_prompt_id == "deployment-baseline"
    assert bound.selected_version == "deployment-baseline@2"
    assert bound.trace_attributes()["powercontext.prompt.system_prompt_id"] == "deployment-baseline"
    assert bound.compiled_digest != builtin.compiled_digest
    assert "system_prompt_id" not in builtin.trace_attributes()


def test_custom_binding_appends_scope_guidance_after_the_system_prompt() -> None:
    registry = _registry(system_prompts=_baseline())
    definition = registry.get(KEY)

    resolved = definition.resolve(
        "scope-a",
        _prompt("custom", "Keep scope-owned notes.", system_prompt_id="deployment-baseline"),
        system_prompts=registry.system_prompts,
    )
    prefix, _, guidance = resolved.compiled_instructions.partition("\n\nApply the following")
    assert prefix == BASELINE
    assert resolved.instructions == "Keep scope-owned notes."
    payload = json.loads(guidance.split(":\n", 1)[1])
    assert payload == {"instructions": "Keep scope-owned notes.", "demonstrations": []}
    assert resolved.selection == "artifact"
    assert resolved.system_prompt_id == "deployment-baseline"


def test_custom_without_binding_keeps_existing_compilation() -> None:
    registry = _registry()
    definition = registry.get(KEY)
    resolved = definition.resolve("scope-a", _prompt("custom", "Keep scope-owned notes."))
    assert resolved.compiled_instructions.startswith(definition.invariant_instructions)
    assert resolved.system_prompt_id is None
    assert resolved.artifact is not None
    assert resolved.selected_version == str(resolved.artifact.revision)


def test_missing_configuration_falls_back_to_builtin_instructions(caplog: pytest.LogCaptureFixture) -> None:
    registry = _registry(system_prompts=_baseline())
    definition = registry.get(KEY)

    with caplog.at_level("ERROR"):
        resolved = definition.resolve(
            "scope-a", _prompt("auto", system_prompt_id="removed-baseline"), system_prompts=registry.system_prompts
        )
    assert resolved.selection == "built_in"
    assert resolved.compiled_instructions == definition.default_instructions
    assert resolved.system_prompt_id is None
    (record,) = caplog.records
    assert "Configured system prompt is unavailable" in record.message
    assert vars(record)["operation"] == KEY
    assert vars(record)["reason"] == "system_prompt_unconfigured"


def test_missing_configuration_falls_back_when_logging_raises() -> None:
    class FailingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise OSError

    definition = _registry().get(KEY)
    logger = logging.getLogger("powercontext.builtin.artifacts.prompt.definitions")
    handler = FailingHandler(level=logging.ERROR)
    logger.addHandler(handler)
    try:
        resolved = definition.resolve("scope-a", _prompt("auto", system_prompt_id="removed-baseline"))
    finally:
        logger.removeHandler(handler)
    assert resolved.compiled_instructions == definition.default_instructions
    assert resolved.system_prompt_id is None


def test_prompt_service_reads_and_resolves_with_deployment_configuration() -> None:
    async def scenario() -> None:
        head = _prompt("auto", system_prompt_id="deployment-baseline")
        registry = _registry(system_prompts=_baseline())

        async def read(scope: str, keys: tuple[str, ...]) -> dict[str, Prompt]:
            return dict.fromkeys(keys, head)

        service = PromptService(registry, read)
        configuration = await service.read_configuration("scope-a", KEY)
        assert configuration.system_prompt_id == "deployment-baseline"
        assert configuration.effective is None
        assert configuration.builtin is not None
        assert BASELINE not in configuration.model_dump_json()

        resolved = await service.resolve("scope-a", KEY)
        assert resolved is not None
        assert resolved.compiled_instructions == BASELINE
        assert resolved.selection == "built_in"

    asyncio.run(scenario())


def test_auto_binding_stays_compatible_with_handoff_generation_metadata() -> None:
    from powercontext.builtin.artifacts.handoff.generation_metadata import HandoffGenerationOrigin

    entry = SystemPromptEntry(version=1, keys={"handoff.generate": "Deployment handoff baseline."})
    registry = _registry(system_prompts={"deployment-handoff": entry})
    definition = registry.get("handoff.generate")
    resolved = definition.resolve(
        "scope-a",
        Prompt(
            artifact_id="handoff.generate",
            revision=1,
            content=PromptContent(
                schema_version="powercontext.prompt.v2",
                mode="auto",
                instructions="",
                demonstrations=(),
                system_prompt_id="deployment-handoff",
            ),
        ),
        system_prompts=registry.system_prompts,
    )
    origin = HandoffGenerationOrigin(
        scope_id=resolved.scope_id,
        prompt_key="handoff.generate",
        selection=resolved.selection,
        artifact=resolved.artifact,
        definition_version=resolved.definition_version,
        builtin_version=resolved.builtin_version,
        compiled_digest=resolved.compiled_digest,
        original_draft_digest="0" * 64,
    )
    assert origin.selection == "built_in"
    assert origin.artifact is None


def test_reconcile_binding_keeps_the_builtin_strategy_gate() -> None:
    reconcile_key = "atomic_memory.reconcile"
    baseline = {
        "deployment-baseline": SystemPromptEntry(
            version=3,
            keys={"atomic_memory.extract": "Extraction baseline.", reconcile_key: "Reconcile baseline."},
        )
    }
    registry = PromptRegistry(
        builtin_prompt_definitions(),
        supported=frozenset({"atomic_memory.extract", reconcile_key}),
        system_prompts=baseline,
    )

    for prompt_key in ("atomic_memory.extract", reconcile_key):
        resolved = registry.get(prompt_key).resolve(
            "scope-a",
            Prompt(
                artifact_id=prompt_key,
                revision=1,
                content=PromptContent(
                    schema_version="powercontext.prompt.v2",
                    mode="auto",
                    instructions="",
                    demonstrations=(),
                    system_prompt_id="deployment-baseline",
                ),
            ),
            system_prompts=registry.system_prompts,
        )
        # Auto bindings stay on the built-in selection so reconcile keeps its no-guidance strategy.
        assert resolved.selection == "built_in"
        assert resolved.instructions == ""

    custom = registry.get(reconcile_key).resolve(
        "scope-a",
        Prompt(
            artifact_id=reconcile_key,
            revision=2,
            content=PromptContent(
                schema_version="powercontext.prompt.v2",
                mode="custom",
                instructions="Scope reconcile guidance.",
                demonstrations=(),
                system_prompt_id="deployment-baseline",
            ),
        ),
        system_prompts=registry.system_prompts,
    )
    assert custom.selection == "artifact"
    assert custom.compiled_instructions.startswith("Reconcile baseline.\n\nApply the following")
    assert custom.instructions == "Scope reconcile guidance."


def test_definition_contract_is_unchanged_for_the_bound_prompt() -> None:
    registry = _registry(system_prompts=_baseline())
    definition = registry.get(KEY)
    assert definition.input_type is MemoryExtractionInput
    assert definition.output_type is MemoryExtractionOutput
    definition.validate(_prompt("auto", system_prompt_id="deployment-baseline").content)
