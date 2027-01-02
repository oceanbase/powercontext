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

import importlib.util
import runpy
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_generator():
    spec = importlib.util.spec_from_file_location(
        "generate_api",
        REPO_ROOT / "scripts" / "generate_api.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _prepare_generator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    contract: dict[str, Any],
) -> Any:
    generator = _load_generator()
    contract_path = tmp_path / "contract.yaml"
    contract_path.write_text(yaml.safe_dump(contract, sort_keys=False))
    monkeypatch.setattr(generator, "CONTRACT_PATH", contract_path)
    return generator


def _load_generated_module(tmp_path: Path, filename: str, source: str) -> dict[str, Any]:
    module_path = tmp_path / filename
    module_path.write_text(source)
    return runpy.run_path(str(module_path))


def test_path_and_header_parameters_do_not_create_a_query_model_for_no_content_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = {
        "openapi": "3.0.3",
        "info": {"title": "Test API", "version": "1.0.0"},
        "paths": {
            "/widgets/{widget_id}": {
                "delete": {
                    "summary": "Delete a widget",
                    "operationId": "delete_widget",
                    "parameters": [
                        {
                            "name": "widget_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "If-Match",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                    ],
                    "responses": {"204": {"description": "Deleted."}},
                }
            }
        },
        "components": {"schemas": {"Widget": {"type": "object", "properties": {"id": {"type": "string"}}}}},
    }

    generator = _prepare_generator(tmp_path, monkeypatch, contract)
    sources = generator.generate_sources()
    operations = _load_generated_module(tmp_path, "operations.py", sources[generator.OPERATIONS_PATH])

    delete_widget = operations["DELETE_WIDGET"]
    assert delete_widget.method == "DELETE"
    assert delete_widget.path == "/widgets/{widget_id}"
    assert delete_widget.operation_id == "delete_widget"
    assert delete_widget.request_type is None
    assert delete_widget.request_location is None
    assert delete_widget.response_type is None
    assert delete_widget.path_parameters == ("widget_id",)
    assert delete_widget.success_status == 204


@pytest.mark.parametrize("exclusive", [True, False])
def test_openapi_30_exclusive_bounds_survive_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exclusive: bool,
) -> None:
    budget_schema = {
        "type": "object",
        "required": ["timeout_seconds"],
        "properties": {
            "timeout_seconds": {
                "type": "number",
                "minimum": 0,
                "exclusiveMinimum": exclusive,
                "maximum": 1,
                "exclusiveMaximum": exclusive,
            },
        },
        "example": {"minimum": 5, "exclusiveMinimum": True},
    }
    contract = {
        "openapi": "3.0.3",
        "info": {"title": "Test API", "version": "1.0.0"},
        "paths": {},
        "components": {"schemas": {"Budget": budget_schema}},
    }

    generator = _prepare_generator(tmp_path, monkeypatch, contract)
    sources = generator.generate_sources()
    budget = _load_generated_module(tmp_path, "models.py", sources[generator.MODELS_PATH])["Budget"]
    assert budget(timeout_seconds=0.5).timeout_seconds == 0.5
    for boundary in (0.0, 1.0):
        if exclusive:
            with pytest.raises(ValidationError):
                budget(timeout_seconds=boundary)
        else:
            assert budget(timeout_seconds=boundary).timeout_seconds == boundary
    for outside in (-0.1, 1.1):
        with pytest.raises(ValidationError):
            budget(timeout_seconds=outside)
    generated = _load_generated_module(tmp_path, "schema.py", sources[generator.SCHEMA_PATH])["OPENAPI_SCHEMA"]
    assert generated["components"]["schemas"]["Budget"] == budget_schema


@pytest.fixture
def feature_contract() -> dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {"title": "Test API", "version": "1.0.0"},
        "x-powercontext-feature-contracts": {
            "scope.selection": {"major": 1, "minor": 0},
            "memory.explicit": {"major": 1, "minor": 0},
        },
        "paths": {
            path: {
                "get": {
                    "summary": operation_id,
                    "operationId": operation_id,
                    "responses": {"204": {"description": "Done."}},
                    "x-powercontext-feature-contracts": [feature],
                }
            }
            for path, operation_id, feature in (
                ("/scopes", "list_scopes", "scope.selection"),
                ("/memory", "search_memory", "memory.explicit"),
            )
        },
        "components": {"schemas": {"Placeholder": {"type": "object"}}},
    }


def test_generation_projects_explicit_feature_versions_and_operation_membership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_contract: dict[str, Any],
) -> None:
    feature_contract["x-powercontext-feature-contracts"]["scope.selection"]["minor"] = 2
    feature_contract["paths"]["/memory"]["get"]["x-powercontext-feature-contracts"] = [
        "scope.selection",
        "memory.explicit",
    ]

    generator = _prepare_generator(tmp_path, monkeypatch, feature_contract)
    sources = generator.generate_sources()
    operations = _load_generated_module(tmp_path, "operations.py", sources[generator.OPERATIONS_PATH])

    assert operations["FEATURE_CONTRACTS"] == {
        "scope.selection": {"version": {"major": 1, "minor": 2}, "operations": ["list_scopes", "search_memory"]},
        "memory.explicit": {"version": {"major": 1, "minor": 0}, "operations": ["search_memory"]},
    }
    assert operations["LIST_SCOPES"].operation_id == "list_scopes"
    assert operations["SEARCH_MEMORY"].operation_id == "search_memory"


@pytest.mark.parametrize(
    ("invalid", "value"),
    [
        ("major", 0),
        ("major", -1),
        ("major", True),
        ("minor", -1),
        ("minor", True),
        ("membership", ["undefined.feature"]),
        ("membership", "scope.selection"),
        ("membership", ["scope.selection", "scope.selection"]),
        ("unused", {"major": 1, "minor": 0}),
    ],
)
def test_generation_rejects_invalid_feature_contract_declarations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_contract: dict[str, Any],
    invalid: str,
    value: object,
) -> None:
    if invalid in {"major", "minor"}:
        feature_contract["x-powercontext-feature-contracts"]["scope.selection"][invalid] = value
    elif invalid == "membership":
        feature_contract["paths"]["/scopes"]["get"]["x-powercontext-feature-contracts"] = value
    else:
        feature_contract["x-powercontext-feature-contracts"]["unused"] = value

    generator = _prepare_generator(tmp_path, monkeypatch, feature_contract)
    with pytest.raises(generator.ContractGenerationError, match="feature"):
        generator.generate_sources()
