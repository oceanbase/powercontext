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

"""Admit prepared vector storage while Runtime owns historical computation."""

import runpy
from pathlib import Path

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.vector_backfill_admission import admit_pending_vectors, pending_vector_families

previous = runpy.run_path(str(Path(__file__).parent / "source_collection_readiness.py"))


def preflight(connection, *, configuration):
    pass


def apply(connection, *, configuration):
    # Migration prepares schema only. Task rows belong to Runtime.
    pass


def verify(connection, *, configuration):
    validate(connection, configuration=configuration)


def validate(connection, *, configuration):
    configured = configuration.get("embedding_profile")
    profile = None if configured is None else EmbeddingProfile.model_validate(configured)
    with admit_pending_vectors(pending_vector_families(connection, profile)):
        previous["validate"](connection, configuration=configuration)
