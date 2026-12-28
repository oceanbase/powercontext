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

"""Extraction candidates contain facts and evidence, without server-owned merge metadata."""

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryEvidence,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
    validated_candidates,
)
from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.sources import SourceRef


@pytest.mark.parametrize("citations", [{}, {"evidence_ids": []}])
def test_sole_source_recovery_still_requires_its_time_qualifier(citations):
    evidence = AtomicMemoryEvidence(
        evidence_id="source:7",
        source_ref=SourceRef(source_type="content", source_id="cedar"),
        journal_position=7,
        content={"statement": "Cedar uses gzip.", "effective_at": "2026-05-01"},
        source_metadata={},
    )
    request = AtomicMemoryExtractionInput(evidence=(evidence,))
    candidate = {"kind": "decision", "text": "Cedar uses gzip.", "description": "Cedar compression", **citations}
    with pytest.raises(InvalidInferenceOutputError, match="time qualifiers"):
        validated_candidates(request, {"candidates": [candidate]})

    candidate["text"] = "Cedar uses gzip from 2026-05-01."
    (recovered,) = validated_candidates(request, {"candidates": [candidate]})
    assert recovered.evidence_ids == ("source:7",)


@pytest.mark.parametrize("creation", [None, {"input_artifact_ids": ["art_existing_a", "art_existing_b"]}])
def test_extraction_rejects_model_supplied_creation(creation):
    with pytest.raises(ValidationError, match="extra_forbidden"):
        AtomicMemoryExtractionOutput.model_validate({
            "candidates": [
                {
                    "kind": "fact",
                    "text": "Use a reviewed rollout policy.",
                    "description": "Rollout policy",
                    "evidence_ids": ["source:1"],
                    "creation": creation,
                }
            ],
        })
