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

import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError

import powercontext.http as http_models
from powercontext.http import (
    ActivateHandoffRequest,
    ArtifactReference,
    ArtifactRevision,
    CreateArtifactRequest,
    CreateBuiltinArtifactRequest,
    CreateMemoryArtifactContent,
    CreateMemoryArtifactEntry,
    CreateMemoryArtifactRequest,
    CreatePluginArtifactRequest,
    CreateSourceRequest,
    EntryChangeOperation,
    GatewayLifecycleError,
    GetMemoryCapacityRequest,
    GetMemoryEntryRequest,
    GetStatsRequest,
    HandoffRolloverReason,
    ListArtifactsRequest,
    ListMemoryEntriesRequest,
    PrepareHandoffRequest,
    ProposeExperienceRequest,
    ReviseCandidateRequest,
    SearchMemoryRequest,
    SearchTopicMemoryRequest,
    SkillProposal,
    SkillValidationItem,
    SourceRecord,
    SourceType,
    SourceTypeReference,
    StatsPeriod,
)
from powercontext.http._generated.models import PreparedContextRerankConfig
from powercontext.http._generated.operations import (
    ACKNOWLEDGE_HANDOFF,
    API_VERSION,
    CONTINUE_HANDOFF,
    CREATE_REMOTE_SKILL_TARGET,
    DOWNLOAD_REMOTE_SKILL_PACKAGE,
    DOWNLOAD_SKILL_PACKAGE,
    ENROLL_REMOTE_SKILL_TARGET,
    GET_EXPERIENCE,
    GET_MEMORY_CAPACITY,
    GET_MEMORY_ENTRY,
    GET_SKILL,
    GET_SKILL_PACKAGE_MANIFEST,
    LIST_MANAGED_SKILLS,
    LIST_MEMORY_ENTRIES,
    LIST_REMOTE_SKILL_TARGETS,
    PROPOSE_SKILL_PACKAGE,
    PUBLISH_ARTIFACT,
    PUBLISH_REMOTE_SKILL,
    RECONCILE_REMOTE_SKILLS,
    RECORD_REMOTE_SKILL_RECEIPT,
    RECORD_SKILL_USAGE,
    RENAME_REMOTE_SKILL_TARGET,
    REVOKE_REMOTE_SKILL_TARGET,
    SUBMIT_SOURCE_OBSERVATION,
    UNPUBLISH_REMOTE_SKILL,
    UPDATE_SKILL_LIFECYCLE,
)
from powercontext.server.app import create_app
from powercontext.server.factory import create_server_app
from powercontext.server.info import server_info
from powercontext.server.settings import HandoffReportConfig, ServerSettings


def test_http_star_import_resolves_every_public_export() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "from powercontext.http import *"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


CONTRACT_PATH = Path(__file__).resolve().parents[1] / "openapi" / "powercontext.yaml"
CONTRACT_TEXT = CONTRACT_PATH.read_text(encoding="utf-8")
CONTRACT = yaml.safe_load(CONTRACT_TEXT)


def test_contract_uses_the_namespaced_request_id_header() -> None:
    assert "X-PowerContext-Request-ID" in CONTRACT_TEXT
    assert "X-Request-ID" not in CONTRACT_TEXT


def test_server_info_contract_is_observable_and_forward_compatible() -> None:
    contract = CONTRACT

    assert contract["info"]["version"] == API_VERSION
    operation = contract["paths"]["/v1/server-info"]["get"]
    assert operation["operationId"] == "get_server_info"
    assert operation["x-powercontext-access"] == {
        "action": "server.observe",
        "resource": {"type": "server"},
    }
    schema = contract["components"]["schemas"]["ServerInfo"]
    assert "additionalProperties" not in schema


def test_server_info_feature_contracts_match_openapi_versions_and_membership() -> None:
    contract = CONTRACT
    expected = {
        name: {
            "version": version,
            "operations": [
                operation["operationId"]
                for path_item in contract["paths"].values()
                for operation in path_item.values()
                if name in operation.get("x-powercontext-feature-contracts", [])
            ],
        }
        for name, version in contract["x-powercontext-feature-contracts"].items()
    }
    assert {
        name: feature.model_dump() for name, feature in server_info("server-a").feature_contracts.items()
    } == expected


def test_contract_declares_server_and_remote_target_bearer_boundaries() -> None:
    contract = CONTRACT

    assert contract["security"] == [{"BearerAuth": []}, {}]
    for scheme_name in ("BearerAuth", "TargetBearerAuth"):
        scheme = contract["components"]["securitySchemes"][scheme_name]
        assert scheme["type"] == "http"
        assert scheme["scheme"] == "bearer"
        assert scheme.get("description")
    public_paths = {"/health/live", "/health/ready", "/v1/skill/remote/target/enroll"}
    target_paths = {
        "/v1/skill/remote/reconcile",
        "/v1/skill/remote/package/download",
        "/v1/skill/remote/receipt",
    }
    for path, path_item in contract["paths"].items():
        operation = next(iter(path_item.values()))
        if path in public_paths:
            assert operation["security"] == []
        elif path in target_paths:
            assert operation["responses"]["401"] == {"$ref": "#/components/responses/Unauthorized"}
            assert operation["security"] == [{"TargetBearerAuth": []}]
        else:
            assert operation["responses"]["401"] == {"$ref": "#/components/responses/Unauthorized"}
            assert operation["responses"]["403"] == {"$ref": "#/components/responses/Forbidden"}
            assert "x-powercontext-access" in operation


def test_every_access_protected_operation_declares_the_unavailable_response() -> None:
    for path_item in CONTRACT["paths"].values():
        operation = next(iter(path_item.values()))
        if "x-powercontext-access" in operation:
            assert operation["responses"]["503"] == {"$ref": "#/components/responses/Unavailable"}


def test_source_ingestion_operations_preserve_the_access_boundary() -> None:
    expected = {
        "/v1/source-definitions/register": {
            "action": "server.admin",
            "resource": {"type": "server"},
        },
        "/v1/connector-checkpoints/get": {
            "action": "scope.contribute",
            "resource": {"type": "scope", "scope-id-from": "binding.scope_id"},
        },
        "/v1/source-observations": {
            "action": "scope.contribute",
            "resource": {"type": "scope", "scope-id-from": "scope_id"},
        },
        "/v1/connector-checkpoints/commit": {
            "action": "scope.contribute",
            "resource": {"type": "scope", "scope-id-from": "binding.scope_id"},
        },
    }

    for path, requirement in expected.items():
        operation = CONTRACT["paths"][path]["post"]
        assert operation["x-powercontext-access"] == requirement


def test_access_and_capability_boundaries_reject_removed_legacy_surfaces() -> None:
    paths = CONTRACT["paths"]
    schemas = CONTRACT["components"]["schemas"]

    assert "/v1/access/check-batch" not in paths
    assert "/v1/access/bindings/reassign-handoff-receiver" not in paths
    assert "CapabilityLimit" not in schemas
    assert "ProjectedSource" not in schemas
    assert "access.self" not in schemas["AccessAction"]["enum"]
    assert not {"memory", "mode", "selection"} & set(schemas["PreparedContext"]["properties"])
    assert not any("search-results" in path for path in paths)
    all_operation_ids = {operation["operationId"] for path_item in paths.values() for operation in path_item.values()}
    assert not ({"search_sources", "delete_artifact"} & all_operation_ids)
    assert SUBMIT_SOURCE_OBSERVATION.scope_mode == "none"


def test_topic_memory_search_rejects_retrieval_controls() -> None:
    with pytest.raises(ValidationError):
        SearchTopicMemoryRequest.model_validate({"scope_id": "scope-a", "query": "query", "mode": "fts"})


def test_standard_skill_operations_preserve_agent_and_receiver_scope_boundaries() -> None:
    agent_scoped = (
        LIST_MANAGED_SKILLS,
        UPDATE_SKILL_LIFECYCLE,
        GET_SKILL_PACKAGE_MANIFEST,
        DOWNLOAD_SKILL_PACKAGE,
        PROPOSE_SKILL_PACKAGE,
        RECORD_SKILL_USAGE,
        LIST_REMOTE_SKILL_TARGETS,
        CREATE_REMOTE_SKILL_TARGET,
        RENAME_REMOTE_SKILL_TARGET,
        REVOKE_REMOTE_SKILL_TARGET,
        PUBLISH_REMOTE_SKILL,
        UNPUBLISH_REMOTE_SKILL,
    )
    receiver_scoped = (
        ENROLL_REMOTE_SKILL_TARGET,
        RECONCILE_REMOTE_SKILLS,
        DOWNLOAD_REMOTE_SKILL_PACKAGE,
        RECORD_REMOTE_SKILL_RECEIPT,
    )

    assert {operation.scope_mode for operation in agent_scoped} == {"current"}
    assert {operation.scope_mode for operation in receiver_scoped} == {"none"}


def test_stats_request_defaults_to_thirty_day_period() -> None:
    assert GetStatsRequest.model_validate({"selection": {"mode": "all"}}).period is StatsPeriod.FIELD_30D


def test_handoff_and_artifact_access_metadata_uses_logical_resolvers() -> None:
    for operation, expected_resolver in (
        (CONTINUE_HANDOFF, "continue_handoff_access"),
        (ACKNOWLEDGE_HANDOFF, "acknowledge_handoff_access"),
        (GET_MEMORY_ENTRY, "exact_memory_access"),
        (GET_EXPERIENCE, "exact_experience_access"),
        (GET_SKILL, "exact_skill_access"),
        (PUBLISH_ARTIFACT, "publish_artifact_access"),
        (GET_MEMORY_CAPACITY, "atomic_memory_domain_access"),
    ):
        assert operation.access is not None
        assert operation.access.resolver == expected_resolver
    assert LIST_MEMORY_ENTRIES.access is not None
    assert LIST_MEMORY_ENTRIES.access.action == "scope.read"


def test_prepared_context_rerank_timeout_uses_openapi_30_exclusive_minimum() -> None:
    values = {
        "config_id": f"sha256:{'a' * 64}",
        "policy_id": "test",
        "model": None,
        "effective_settings": {"max_tokens": 512, "temperature": 0.0},
        "max_requests": 1,
        "config_digest": f"sha256:{'b' * 64}",
        "prompt": None,
        "non_deterministic": False,
    }

    config = PreparedContextRerankConfig.model_validate({**values, "timeout_seconds": 0.5})
    assert config.timeout_seconds == 0.5
    assert config.effective_settings == {"max_tokens": 512, "temperature": 0.0}
    with pytest.raises(ValidationError):
        PreparedContextRerankConfig.model_validate({**values, "timeout_seconds": 0.0})


def test_managed_skill_transport_rejects_untrimmed_projection_metadata() -> None:
    with pytest.raises(ValidationError):
        SkillProposal(
            name=" managed-skill ",
            description="Use for a bounded task.",
            instructions="Perform the bounded task.",
            validation=[SkillValidationItem("The expected result exists.")],
        )


def test_candidate_transport_rejects_combined_evidence_over_limit() -> None:
    source = {"name": "content", "source_id": "task-1"}
    artifact = {"family": "experience", "artifact_id": "exp-1", "revision": 1}
    proposal = {
        "situation": "OpenAPI changed.",
        "action": "Regenerate the Client.",
        "outcome": "Transport stays aligned.",
        "lesson": "Keep contract tests green.",
    }
    over_limit = {
        "scope_id": "project",
        "proposal": proposal,
        "source_refs": [source] * 20,
        "artifact_refs": [artifact] * 13,
    }

    with pytest.raises(ValidationError, match="together must not exceed 32"):
        ProposeExperienceRequest.model_validate(over_limit)
    with pytest.raises(ValidationError, match="together must not exceed 32"):
        ReviseCandidateRequest.model_validate({
            **over_limit,
            "candidate_id": "cand-1",
            "expected_version": 1,
        })


def test_handoff_prepare_and_activation_accept_advisory_rollover_reasons() -> None:
    citation = {
        "kind": "source",
        "source_ref": {"name": "content", "source_id": "turn-1"},
    }

    prepare = PrepareHandoffRequest.model_validate({
        "scope_id": "project",
        "objective": "Continue the current work in a fresh session.",
        "rollover_reasons": ["user_requested", "context_quality"],
        "evidence": [citation],
    })
    activation = ActivateHandoffRequest.model_validate({
        "scope_id": "project",
        "boundary_source": citation["source_ref"],
        "objective": "Continue the current work in a fresh session.",
        "rollover_reasons": ["host_context_budget"],
    })

    assert prepare.rollover_reasons == [HandoffRolloverReason.USER_REQUESTED, HandoffRolloverReason.CONTEXT_QUALITY]
    assert activation.rollover_reasons == [HandoffRolloverReason.HOST_CONTEXT_BUDGET]


def test_memory_transport_has_no_legacy_citation_shape() -> None:
    schemas = CONTRACT["components"]["schemas"]

    assert not {"MemoryReference", "MemoryCitation", "HandoffMemoryCitation"} & set(schemas)
    assert "memory_citations" not in CONTRACT_TEXT
    for name in ("GetMemoryEntryRequest", "ReviseMemoryEntryRequest", "RetireMemoryEntryRequest"):
        properties = schemas[name]["properties"]
        # The Server rejects an exact legacy citation as unsupported instead of decoding it.
        assert properties["citation"]["type"] == "object" and "properties" not in properties["citation"]
        assert "memory_id" not in properties
        assert "expected_revision" not in properties


def test_entry_list_hides_inactive_entries_unless_explicitly_requested() -> None:
    default_request = ListMemoryEntriesRequest(scope_id="scope")
    audit_request = ListMemoryEntriesRequest(scope_id="scope", include_inactive=True)

    assert default_request.include_inactive is False
    assert audit_request.include_inactive is True


@pytest.mark.parametrize(
    ("model", "value"),
    [
        (ArtifactReference, {"family": "memory", "artifact_id": "memory-1", "revision": 0}),
        (ArtifactReference, {"family": "memory", "artifact_id": "memory-1", "revision": "1"}),
        (ArtifactReference, {"family": "memory", "artifact_id": "memory with spaces", "revision": 1}),
        (SearchMemoryRequest, {"scope_id": "scope", "query": "query", "limit": True}),
        (ListMemoryEntriesRequest, {"scope_id": "scope", "include_inactive": 1}),
        (
            GetMemoryEntryRequest,
            {
                "scope_id": "scope",
                "citation": {"entry_id": "记忆"},
                "target": {"type": "memory_entry", "family": "memory", "artifact_id": "memory-1", "entry_id": "记忆"},
            },
        ),
    ],
)
def test_generated_transport_rejects_values_outside_openapi(
    model: type[BaseModel],
    value: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(value)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/tags"),
        ("put", "/v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/tags"),
        ("post", "/v1/scopes/{scope_id}/artifact-tags/query"),
        ("get", "/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/state"),
        ("get", "/v1/scopes/{scope_id}/artifacts/memory/{artifact_id}/entries/{entry_id}/tags"),
        ("put", "/v1/scopes/{scope_id}/artifacts/memory/{artifact_id}/entries/{entry_id}/tags"),
    ],
)
def test_tag_and_state_scope_contract_rejects_blank_ids(method: str, path: str) -> None:
    schema = next(
        parameter["schema"]
        for parameter in CONTRACT["paths"][path][method]["parameters"]
        if parameter["in"] == "path" and parameter["name"] == "scope_id"
    )
    validator = Draft202012Validator(schema)
    for scope_id in ("s", " scope-a ", "s" * 256):
        assert validator.is_valid(scope_id)
    for scope_id in ("", " ", "　", "s" * 257):
        assert not validator.is_valid(scope_id), repr(scope_id)


def test_readiness_503_contract_declares_dependency_failure_and_http_overload() -> None:
    response = CONTRACT["paths"]["/health/ready"]["get"]["responses"]["503"]
    schema = response["content"]["application/json"]["schema"]
    assert {variant["$ref"] for variant in schema["oneOf"]} == {
        "#/components/schemas/ReadinessResponse",
        "#/components/schemas/ErrorResponse",
    }
    assert "Retry-After" in response["headers"]


def test_scope_pagination_declares_cursor_failures() -> None:
    responses = CONTRACT["paths"]["/v1/scopes"]["get"]["responses"]

    assert responses["400"] == {"$ref": "#/components/responses/BadRequest"}
    assert responses["410"] == {"$ref": "#/components/responses/CursorExpired"}


def test_base_access_create_requests_leave_identity_generation_to_the_server() -> None:
    assert CreateSourceRequest(content="evidence").source_type == SourceType.CONTENT
    memory_request = CreateArtifactRequest(
        root=CreateBuiltinArtifactRequest(
            root=CreateMemoryArtifactRequest(
                family="memory",
                content=CreateMemoryArtifactContent(
                    entries=[CreateMemoryArtifactEntry(kind="preference", text="Use Chinese")]
                ),
            )
        )
    ).root
    assert isinstance(memory_request, CreateBuiltinArtifactRequest)
    assert memory_request.root.family == "memory"
    plugin_request = CreateArtifactRequest.model_validate({"family": "document", "content": {"title": "x"}})
    assert isinstance(plugin_request.root, CreatePluginArtifactRequest)
    assert (
        CreateMemoryArtifactEntry(kind="business_specific", text="Keep the caller's kind").kind == "business_specific"
    )
    for invalid_kind in (" ", "x" * 129):
        with pytest.raises(ValidationError):
            CreateMemoryArtifactEntry(kind=invalid_kind, text="invalid")
    for model, payload in (
        (CreateSourceRequest, {"scope_id": "scope", "content": "evidence"}),
        (CreateSourceRequest, {"source_id": "source", "content": "evidence"}),
        (CreateArtifactRequest, {"artifact_id": "artifact", "family": "memory", "content": {}}),
        # A built-in family name never falls through to the plugin branch.
        (CreateArtifactRequest, {"family": "memory", "content": {"title": "x"}}),
    ):
        with pytest.raises(ValidationError):
            model.model_validate(payload)


def test_artifact_collection_defaults_and_standard_artifact_reads() -> None:
    assert ListArtifactsRequest().model_dump() == {"limit": 50, "cursor": None, "tag": None, "tag_match": None}
    http_models.ArtifactReadFamily.model_validate("topic-memory")
    http_models.ArtifactReadFamily.model_validate("incident-report")
    item = http_models.ArtifactCollectionItem.model_validate({
        "scope_id": "scope-a",
        "family": "topic-memory",
        "artifact_id": "topic-1",
        "revision": 2,
        "sources": [],
        "artifacts": [],
        "content_digest": f"sha256:{'0' * 64}",
        "title": "A topic",
        "summary": "A summary",
        "published_at": "2026-09-10T00:00:00Z",
        "source_count": 2,
    })
    assert item.family == "topic-memory"
    assert item.source_count == 2


@pytest.mark.parametrize("model", [http_models.ArtifactCollectionItem, ArtifactRevision])
@pytest.mark.parametrize("family", ["atomic-memory", "incident-report"])
def test_artifact_read_family_remains_a_string_with_contract_validation(model, family):
    value = {
        "scope_id": "scope",
        "family": family,
        "artifact_id": "artifact",
        "revision": 1,
        "content": {},
        "sources": [],
        "artifacts": [],
        "content_digest": f"sha256:{'0' * 64}",
    }
    assert model.model_validate(value).family == family
    for invalid in ("", "INVALID", "x" * 129, 123):
        with pytest.raises(ValidationError):
            model.model_validate({**value, "family": invalid})


def test_source_type_reference_preserves_unicode_and_spaces() -> None:
    for source_type in ("content", "note"):
        for source_id in ("source", "用户偏好", "release notes"):
            reference = SourceTypeReference(source_type=source_type, source_id=source_id)
            assert reference.model_dump() == {"source_type": source_type, "source_id": source_id}


def test_generated_response_models_ignore_unknown_fields() -> None:
    response = SourceRecord.model_validate({
        "scope_id": "scope",
        "source_type": "content",
        "source_id": "source",
        "content": "evidence",
        "metadata": {},
        "created_at": "2026-09-02T12:00:00Z",
        "position": 1,
        "content_digest": f"sha256:{'0' * 64}",
        "future_optional_field": "ignored",
    })

    assert "future_optional_field" not in response.model_dump()


def test_server_publishes_the_canonical_openapi_schema() -> None:
    assert create_app(handoff_report_enabled=True).openapi() == CONTRACT
    assert (
        create_server_app(settings=ServerSettings(handoff_report=HandoffReportConfig(enabled=True))).openapi()
        == CONTRACT
    )


def test_memory_capacity_rejects_empty_budget_and_exposes_compact_change() -> None:
    assert EntryChangeOperation.COMPACT.value == "compact"
    with pytest.raises(ValidationError):
        GetMemoryCapacityRequest.model_validate({"scope_id": "scope", "budget": {}})


def test_gateway_lifecycle_error_keeps_stop_decision_separate_from_sending_facts() -> None:
    response = GatewayLifecycleError.model_validate({"decision": "request_cancelled", "model_send": "possibly_sent"})
    assert response.model_dump(mode="json") == {"decision": "request_cancelled", "model_send": "possibly_sent"}
    with pytest.raises(ValidationError):
        GatewayLifecycleError.model_validate({"decision": "allow", "model_send": "no_send"})
    with pytest.raises(ValidationError):
        GatewayLifecycleError.model_validate({"decision": "deadline_exceeded"})


def test_dream_operation_query_accepts_every_dashboard_operation() -> None:
    from powercontext.server.dashboard.operation_outcomes import FAMILY_OPERATIONS

    contract = yaml.safe_load(CONTRACT_PATH.read_text())
    parameters = contract["paths"]["/v1/scopes/{scope_id}/dream"]["get"]["parameters"]
    parameter = next(item for item in parameters if item["name"] == "operation")
    schema = parameter["schema"]
    if "$ref" in schema:
        schema = contract["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    dashboard_operations = {operation for operations in FAMILY_OPERATIONS.values() for operation in operations} | {
        "revise_tags"
    }
    assert dashboard_operations <= set(schema["enum"])
    assert schema["enum"] == contract["components"]["schemas"]["DreamOperation"]["enum"]


@pytest.mark.parametrize(
    "name",
    ["PrepareContextRequest", "CheckContextBeforeSend", "CheckContextBeforeRelease", "CaptureContentSourcesRequest"],
)
def test_gateway_identity_can_be_omitted_but_is_not_nullable(name: str) -> None:
    schemas = CONTRACT["components"]["schemas"]
    assert "expected_gateway_identity" not in schemas[name]["required"]
    assert schemas[name]["properties"]["expected_gateway_identity"] == {
        "$ref": "#/components/schemas/ExpectedGatewayIdentity",
    }
    assert not schemas["ExpectedGatewayIdentity"].get("nullable", False)


def test_gateway_readiness_is_not_a_core_operation_and_keeps_scope_diagnostic_separate() -> None:
    from powercontext.http import GatewayNotReady, GatewayReady

    assert "/readyz" not in CONTRACT["paths"]
    readiness = CONTRACT["x-powercontext-gateway-readiness"]["/readyz"]["get"]
    assert readiness["security"] == []
    for status, name in (("200", "GatewayReady"), ("503", "GatewayNotReady")):
        schema = readiness["responses"][status]["content"]["application/json"]["schema"]
        assert schema["$ref"] == f"#/components/schemas/{name}"
    ready = {
        "status": "ready",
        "restart_required": False,
        "default_scope": {"status": "not_ready", "reason": "scope_not_found"},
    }
    not_ready = {
        "status": "not_ready",
        "reason": "core_unavailable",
        "restart_required": True,
        "default_scope": {"status": "not_checked"},
    }
    assert GatewayReady.model_validate(ready).model_dump(mode="json") == ready
    unchecked = ready | {"default_scope": {"status": "not_checked"}}
    assert GatewayReady.model_validate(unchecked).model_dump(mode="json") == unchecked
    assert GatewayNotReady.model_validate(not_ready).model_dump(mode="json") == not_ready
    with pytest.raises(ValidationError):
        GatewayReady.model_validate(ready | {"reason": "core_unavailable"})
    with pytest.raises(ValidationError):
        GatewayNotReady.model_validate(not_ready | {"default_scope": {"status": "ready"}})
