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

"""Profile wire compatibility and partial edit semantics."""

import pytest
from pydantic import ValidationError

from powercontext.http import (
    FlushProfileRequest,
    PatchProfileAttributesRequest,
    ProfileCandidateProposal,
    ProfilePolicyResponse,
    ProfileWriteContent,
    PutProfilePolicyRequest,
)

_TIME = "2026-12-15T09:03:00Z"


def test_profile_text_requests_preserve_absent_options_and_read_an_older_policy():
    assert FlushProfileRequest(scope_id="s").model_dump(mode="json") == {"scope_id": "s"}
    create = {"generation_enabled": True, "expected_version": 0}
    request = PutProfilePolicyRequest.model_validate(create)
    assert "attributes" not in request.model_dump(mode="json")
    assert PutProfilePolicyRequest.model_validate({**create, "attributes": False}).attributes is False
    assert (
        ProfilePolicyResponse.model_validate({
            "scope_id": "s",
            "generation_enabled": True,
            "activation_mode": "automatic",
            "pending_candidate_id": None,
            "version": 1,
            "updated_at": _TIME,
        }).attributes
        is False
    )
    with pytest.raises(ValidationError):
        PutProfilePolicyRequest.model_validate({**create, "attributes": None})
    with pytest.raises(ValidationError):
        FlushProfileRequest.model_validate({"scope_id": "s", "initial_sources": None})


def test_profile_manual_conflict_is_distinct_from_business_withdrawal():
    proposal = {
        "attribute_updates": {"budget": None},
        "evidence": {"budget": [{"source_type": "content", "source_id": "S1"}]},
    }
    edited = ProfileWriteContent.model_validate(proposal)
    assert edited.model_dump(mode="json", by_alias=True, exclude_unset=True) == proposal
    with pytest.raises(ValidationError):
        PatchProfileAttributesRequest.model_validate({"set": {"budget": None}})
    assert PatchProfileAttributesRequest(remove=["budget"]).model_dump() == {"remove": ["budget"]}


def test_dream_profile_candidates_retain_their_saved_policy_and_value_types():
    body = {
        "schema": "powercontext.profile-candidate.v1",
        "content": "Summary",
        "dream_run_id": "dream",
        "policy_snapshot": {"format_version": 1, "generation_enabled": True},
        "policy_digest": "saved",
        "generator_id": "generator",
        "generator_version": "1",
        "created_at": _TIME,
    }
    legacy = ProfileCandidateProposal.model_validate(body).model_dump(mode="json", by_alias=True)
    assert "attributes" not in legacy and "field_fingerprints" not in legacy["policy_snapshot"]
    fields = {"budget": "fingerprint"}
    current = ProfileCandidateProposal.model_validate({
        **body,
        "schema": "powercontext.profile-candidate.v2",
        "content": "",
        "attributes": {"budget": 0, "active": False, "occupation": None},
        "field_fingerprints": fields,
        "policy_snapshot": {"format_version": 1, "generation_enabled": True, "field_fingerprints": fields},
    }).model_dump(mode="json", by_alias=True)
    assert current["policy_snapshot"]["field_fingerprints"] == fields
    assert type(current["attributes"]["budget"]) is int
    assert current["attributes"]["active"] is False
    assert current["attributes"]["occupation"] is None
