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


"""Whole-policy selection, compatibility, and per-key ownership without a database."""

import json

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.profile.attributes import apply_patch
from powercontext.builtin.artifacts.profile.edits import require_safe_restore
from powercontext.builtin.artifacts.profile.models import ProfileAttributePatch, ProfileContent, ProfileEvidence
from powercontext.builtin.profile_config import ProfileAttributeConfig, ProfileDefaultPolicy
from powercontext.builtin.records import BaseValueConflictError
from powercontext.builtin.runtime.config import RuntimeConfig
from powercontext.server.configuration import ServerConfigurationError, server_settings_context

_KEY = "POWERCONTEXT_SERVER_RUNTIME_PROFILE_DEFAULT_POLICY"


def test_startup_selects_one_whole_policy_and_workers_inherit_it(monkeypatch, tmp_path):
    env = tmp_path / "settings.env"
    env.write_text(
        _KEY + """='{"enabled":true,"attributes":{"channel":"Contact"},"on_invalid_output":"skip"}'\n""",
        encoding="utf-8",
    )
    monkeypatch.setenv(_KEY, '{"enabled":true,"attributes":{"budget":"Budget"}}')
    with server_settings_context(env_file=env, process_environment_overrides=True) as settings:
        chosen = settings.runtime.profile_default_policy
        assert set(chosen.fields_for(True)) == {"budget"}
        assert chosen.on_invalid_output == "block"
        env.write_text(_KEY + "=invalid\n", encoding="utf-8")
        assert settings.runtime.profile_default_policy == chosen
        child = RuntimeConfig.model_validate_json(settings.runtime.model_dump_json())
        assert child.profile_default_policy.fingerprint == chosen.fingerprint
    with server_settings_context(env_file=env, process_environment_overrides=True) as settings:
        assert settings.runtime.profile_default_policy == chosen
    monkeypatch.delenv(_KEY)
    with server_settings_context() as settings:
        assert not settings.runtime.profile_default_policy.enabled
    with pytest.raises(ServerConfigurationError, match=_KEY), server_settings_context(env_file=env):
        pytest.fail("malformed selected policy admitted")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "null",
        "[]",
        "false",
        '{"enabled":0}',
        '{"attributes":false}',
        '{"attributes":{}}',
        '{"attributes":{"x":" "}}',
        '{"enabled":false,"attributes":{"x":{"description":"private text","type":"enum","values":["x","x"]}}}',
        '{"on_invalid_output":"private text"}',
        '{"enabled":true,"lock_on_set":null}',
    ],
)
def test_invalid_process_policy_fails_without_disclosing_input(tmp_path, monkeypatch, raw):
    env = tmp_path / "settings.env"
    env.write_text(_KEY + "='{}'\n", encoding="utf-8")
    monkeypatch.setenv(_KEY, raw)
    with (
        pytest.raises(ServerConfigurationError, match=_KEY) as caught,
        server_settings_context(env_file=env, process_environment_overrides=True),
    ):
        pytest.fail("invalid process policy fell back to the file")
    assert "private text" not in str(caught.value)


def test_effective_policy_fingerprint_and_field_precedence():
    policy = ProfileDefaultPolicy.model_validate({"enabled": True, "attributes": {"b": "B", "a": "A"}})
    same = ProfileDefaultPolicy.model_validate({
        "enabled": True,
        "attributes": {"a": {"description": "A", "type": "string"}, "b": "B"},
    })
    assert policy.fingerprint == same.fingerprint
    for changed in ({"enabled": False}, {"lock_on_set": False}, {"on_invalid_output": "skip"}, {"attributes": True}):
        assert policy.fingerprint != policy.model_copy(update=changed).fingerprint
    override = ProfileAttributeConfig.model_validate({"attributes": {"other": "C"}})
    assert set(policy.fields_for(override.attributes)) == {"other"}
    assert not ProfileDefaultPolicy().fields_for(override.attributes)
    assert not policy.fields_for(False)
    assert set(ProfileDefaultPolicy(enabled=True).fields_for(True)) == {
        "name",
        "occupation",
        "location",
        "language",
        "interests",
        "communication_preference",
    }


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"remove": ["x", "x"]},
        {"set": {"x": None}},
        {"set": {"x": 2**53}},
        {"set": {"x": []}},
        {"set": {"x": 1}, "remove": ["x"]},
        {"lock": ["x"], "unlock": ["x"]},
        {"set": {"x": " "}},
        {"lock": ["a-b"]},
    ],
)
def test_patch_rejects_ambiguous_operations(bad):
    with pytest.raises(ValidationError):
        ProfileAttributePatch.model_validate_json(json.dumps(bad))


def test_unlock_keeps_provenance_but_not_old_evidence_or_receipts():
    fields = ProfileDefaultPolicy(enabled=True).fields_for(True)

    def apply(current, high, **ops):
        receipt = ProfileEvidence(source_type="content", source_id=str(high), content_digest="sha256:" + "a" * 64)
        return apply_patch(
            current, ProfileAttributePatch.model_validate(ops), fields, receipt, high=high, lock_on_set=False
        )

    first = apply(None, 1, set={"name": "A"})
    assert first is not None
    detail = first.attribute_details["name"]
    assert not detail.locked and detail.evidence_after == 1
    assert apply(first, 2, set={"name": "A"}) is None
    locked = apply(first, 3, lock=["name"])
    assert locked is not None
    changed = apply(locked, 4, set={"name": "B"})
    assert changed is not None and changed.attribute_details["name"].locked
    unlocked = apply(changed, 5, unlock=["name"])
    assert unlocked is not None
    assert unlocked.attribute_details["name"].sources == changed.attribute_details["name"].sources
    assert unlocked.attribute_details["name"].evidence_after == 5
    assert apply(unlocked, 6, unlock=["name"]) is None
    again = apply(unlocked, 7, lock=["name"])
    assert again is not None
    with pytest.raises(BaseValueConflictError):
        require_safe_restore(again, changed)


def test_v1_evidence_encoding_survives_a_structured_reader():
    encoded = (
        '{"schema_":"powercontext.profile.v1","media_type":"text/markdown","content":"Summary\\n",'
        '"generation":{"mode":"manual_create","created_at":"2026-01-01T00:00:00Z","generator_id":null,'
        '"generator_version":null,"source_window":null,"dream_run_id":null,"restored_from_revision":null}}'
    )
    assert ProfileContent.model_validate_json(encoded).model_dump_json() == encoded
