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


"""Field definitions shared by deployment settings, personal policy and Profile writes."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

AttributeKey = Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")]
NonBlank = Annotated[StrictStr, Field(pattern=r"\S")]


def _portable_scalar(value: str | bool | int | float):
    # Source and Artifact digests use RFC 8785. An unrepresentable integer
    # would make the committed revision impossible to return over HTTP.
    if type(value) is int and abs(value) >= 2**53:
        raise ValueError("integer outside the JSON interoperable range")  # noqa: TRY003
    return value


AttributeValue = Annotated[
    NonBlank | StrictBool | StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)],
    AfterValidator(_portable_scalar),
]


class AttributeDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    description: NonBlank
    type: Literal["string", "integer", "number", "boolean", "enum"] = "string"
    values: tuple[NonBlank, ...] | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)

    @model_validator(mode="before")
    @classmethod
    def expand_description(cls, value):
        return {"description": value} if isinstance(value, str) else value

    @model_validator(mode="after")
    def check_choices(self) -> Self:
        if (self.type == "enum") != ("values" in self.model_fields_set) or (
            self.type == "enum" and (not self.values or len(set(self.values)) != len(self.values))
        ):
            raise ValueError("only enums require a non-empty list of distinct values")  # noqa: TRY003
        return self

    def validate_value(self, value: object) -> AttributeValue:
        if self.type == "string" and isinstance(value, str) and value.strip():
            return value
        if self.type == "enum" and isinstance(value, str) and value in (self.values or ()):
            return value
        if self.type == "boolean" and isinstance(value, bool):
            return value
        if self.type == "integer" and type(value) is int and abs(value) < 2**53:
            return value
        if self.type == "number" and (type(value) is int or (isinstance(value, float) and math.isfinite(value))):
            return value
        raise ValueError(f"Expected a valid {self.type} value")  # noqa: TRY003


AttributeMap = dict[AttributeKey, AttributeDefinition]
AttributeSelection = StrictBool | Annotated[AttributeMap, Field(min_length=1)]


def _digest(payload: object) -> str:
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(data.encode()).hexdigest()


def field_fingerprints(fields: AttributeMap) -> dict[str, str]:
    return {key: _digest(field.model_dump(mode="json")) for key, field in fields.items()}


def _builtin_fields() -> AttributeMap:
    return {
        key: AttributeDefinition(description=description)
        for key, description in {
            "name": "The person's stated name.",
            "occupation": "The person's current occupation.",
            "location": "The person's stated location.",
            "language": "The person's preferred language.",
            "interests": "Interests explicitly mentioned by the person.",
            "communication_preference": "The person's stated preferences for how to communicate.",
        }.items()
    }


class ProfileDefaultPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    enabled: StrictBool = False
    attributes: AttributeSelection = True
    lock_on_set: StrictBool = True
    on_invalid_output: Literal["block", "skip"] = "block"

    @field_validator("attributes")
    @classmethod
    def require_definitions(cls, value: AttributeSelection) -> AttributeSelection:
        if value is False:
            raise ValueError("use enabled=false to suspend structured profiles")  # noqa: TRY003
        return value

    def fields_for(self, selection: AttributeSelection) -> AttributeMap:
        if not self.enabled or selection is False:
            return {}
        if isinstance(selection, dict):
            return selection
        return self.attributes if isinstance(self.attributes, dict) else _builtin_fields()

    @property
    def fingerprint(self) -> str:
        fields = self.attributes if isinstance(self.attributes, dict) else _builtin_fields()
        return _digest({**self.model_dump(exclude={"attributes"}), "fields": field_fingerprints(fields)})


class ProfileAttributeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    attributes: AttributeSelection
    subject_key: NonBlank | None = None


def decode_attribute_config(value: str | None) -> ProfileAttributeConfig:
    if value is None:
        return ProfileAttributeConfig(attributes=False)
    return ProfileAttributeConfig.model_validate_json(value)
