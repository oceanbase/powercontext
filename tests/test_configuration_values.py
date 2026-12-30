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

"""The configuration registry must round-trip PC's existing settings."""

import json
from collections import Counter

import pytest
from pydantic import ValidationError

from powercontext.server.configuration_seed import CONFIG_PARAMETERS, READONLY_PARAMETERS
from powercontext.server.configuration_store import MIRRORS, WRITABLE
from powercontext.server.configuration_values import parameter_value, resolve_settings


def test_registered_values_round_trip_without_importing_deployment_fields():
    names = [item.name for item in (*CONFIG_PARAMETERS, *READONLY_PARAMETERS)]
    assert len(names) == len(set(names))
    assert Counter((item.level, item.edit_level) for item in CONFIG_PARAMETERS) == {
        ("server", "dynamic"): 25,
        ("server", "static"): 16,
        ("global", "dynamic"): 36,
        ("global", "static"): 40,
    }
    assert set(MIRRORS) == {"database_kind", "artifact_processing_supervisor_mode", "artifact_processing_families"}
    assert {item.name for item in READONLY_PARAMETERS if item.read_mode == "direct"} == {
        "config_id",
        "embedding_profile",
        "artifact_processing_role",
    }
    base = resolve_settings({"runtime": {"schedule_seconds": None, "memory_max_workers": 1}}, {})
    stored = {name: parameter_value(base, item) for name, item in WRITABLE.items()}
    assert {name for name, v in stored.items() if v.explicit} == {"memory_schedule_seconds", "memory_max_workers"}
    fields = {name: json.loads(v.encoded) for name, v in stored.items()}
    assert fields["memory_schedule_seconds"] is None
    assert fields["generation_request_budget"] == {}
    assert fields["vector_backfill_batch_size"] is None
    loaded = resolve_settings({"runtime": {"schedule_seconds": -1}}, fields)
    assert loaded.inference.generation_request_budget.model_fields_set == set()
    for name, item in WRITABLE.items():
        saved = parameter_value(loaded, item, previous=stored[name], revision=2)
        assert saved.explicit
        assert saved.value_revision == 1
        assert saved.encoded == stored[name].encoded


def test_merged_configuration_reuses_runtime_validation():
    with pytest.raises(ValidationError):
        resolve_settings({"runtime": {"recall_fts_weight": 0}}, {"recall_vector_weight": 0})
    with pytest.raises(ValidationError):
        resolve_settings({}, {"memory_max_workers": False})
    with pytest.raises(KeyError):
        resolve_settings({}, {"generation_headers": {}})
