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

"""Shared identity limits that remain safe for utf8mb4 relational indexes."""

from dataclasses import dataclass

MAX_SCOPE_ID_LENGTH = 256
MAX_SCOPE_TITLE_LENGTH = 256
MAX_SCOPE_SUMMARY_LENGTH = 2_000
MAX_SCOPE_EXTERNAL_REFERENCE_KIND_LENGTH = 128
MAX_SCOPE_EXTERNAL_REFERENCE_VALUE_LENGTH = 2_000
MAX_SCOPE_IDEMPOTENCY_KEY_LENGTH = 256
MAX_SCOPE_BINDING_INTEGRATION_LENGTH = 128
MAX_SCOPE_BINDING_KIND_LENGTH = 64
MAX_SCOPE_BINDING_EXTERNAL_ID_LENGTH = 256
MAX_SOURCE_ID_LENGTH = 256
MAX_SOURCE_TYPE_LENGTH = 128
MAX_SOURCE_OBSERVATION_BYTES = 4 * 1024 * 1024
# Default effective limit on one Content Source body, in characters.
MAX_SOURCE_CONTENT_CHARS = 200_000
# Storage ceiling for the deployment setting: a MEDIUMBLOB payload can hold the
# JSON envelope even when every character escapes to six bytes.
MAX_SOURCE_CONTENT_CHARS_CEILING = 1_000_000
MAX_SOURCE_LOCATOR_LINES = 200
MAX_SOURCE_HEADING_PATH_LENGTH = 1_024
MAX_ARTIFACT_FAMILY_LENGTH = 128
MAX_ARTIFACT_ID_LENGTH = 128
MAX_ARTIFACT_REVISION_ACTOR_LENGTH = 2_048
MAX_BINDING_NAME_LENGTH = 128
MAX_EXTERNAL_SKILL_NAME_LENGTH = 128
MAX_EXTERNAL_SKILL_DESCRIPTION_LENGTH = 2_000
MAX_EXTERNAL_SKILL_HOST_ID_LENGTH = 128
MAX_EXTERNAL_SKILL_LOCATOR_LENGTH = 2_000
MAX_POLICY_REVISION_LENGTH = 64
MAX_ARTIFACT_HANDLE_KEY_LENGTH = 128
# Server admission limit and the shared HTTP / SDK ceiling for Memory search and context preparation.
MAX_RECALL_QUERY_CHARS = 8_192
MAX_RECALL_QUERY_CHARS_CEILING = 65_536
# Tag admission bounds. The defaults are the historical behaviour; a deployment may raise the effective
# limits up to these ceilings, which the contract and the generated clients also accept.
MAX_TARGET_TAGS = 32
MAX_TARGET_TAGS_CEILING = 256
MAX_QUERY_TAG_LABELS = 16
MAX_QUERY_TAG_LABELS_CEILING = 64


@dataclass(frozen=True, slots=True)
class TagLimits:
    """Effective tag admission policy for one runtime."""

    max_per_artifact: int = MAX_TARGET_TAGS
    max_query_labels: int = MAX_QUERY_TAG_LABELS
