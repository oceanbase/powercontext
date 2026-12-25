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

"""Estimate a bounded prefix of complete Sources before final request admission."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    from powercontext.builtin.inference.errors import InferenceBudgetExceededError
    from powercontext.builtin.inference.tokens import TokenEstimator


@cache
def _output_schema(output_type: type[BaseModel]) -> str:
    return json.dumps(output_type.model_json_schema(), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class SourceWindowBudget:
    """Selection uses the bound prompt and representation. The wire check remains authoritative."""

    estimator: TokenEstimator
    input_limit: int
    instructions: str
    prompt_key: str | None = None
    output_type: type[BaseModel] | None = None
    stage_limit: int | None = None
    renderer: Callable[[BaseModel], str] | None = None

    def fits(self, value: BaseModel) -> bool:
        instructions = self.instructions
        if self.prompt_key is not None:
            # Prompt definitions import the generation contracts which use this helper.
            from powercontext.builtin.artifacts.prompt.service import current_prompt

            prompt = current_prompt(self.prompt_key)
            if prompt is not None:
                instructions = prompt.compiled_instructions
        payload = value.model_dump_json() if self.renderer is None else self.renderer(value)
        if self.stage_limit is not None and self.estimator.estimate(f"{instructions}\n{payload}") > self.stage_limit:
            return False
        if self.output_type is not None:
            # Structured generation sends a schema and a JSON string inside the request body.
            instructions = f"{instructions}\n{_output_schema(self.output_type)}"
            payload = json.dumps(payload, ensure_ascii=False)
        return self.estimator.estimate(f"{instructions}\n{payload}") <= self.input_limit

    def fitting_prefix(self, count: int, request: Callable[[int], BaseModel | None]) -> int:
        """Keep the largest complete prefix, retaining a singleton for final admission.

        A compressed representation can shrink when another record introduces
        a repeated value. Binary-search the raw upper bound first, then only
        inspect individual prefixes inside the codec's bounded input range.
        """
        from powercontext.builtin.inference.input_encoding import MAX_INPUT_ENCODING_BYTES

        def fits(size: int, *, upper_bound: bool = False) -> bool:
            value = request(size)
            if value is None:
                return True
            if upper_bound and self.renderer is not None:
                raw = value.model_dump_json()
                if len(raw.encode("utf-8")) <= MAX_INPUT_ENCODING_BYTES:
                    return True
            return self.fits(value)

        if count <= 1 or fits(count):
            return count
        lower, upper = 1, count
        while upper - lower > 1:
            middle = (upper + lower) // 2
            if fits(middle, upper_bound=True):
                lower = middle
            else:
                upper = middle
        if self.renderer is not None:
            while lower > 1 and not fits(lower):
                lower -= 1
        return lower


def can_reduce_window(error: InferenceBudgetExceededError) -> bool:
    """Only retry an initial token rejection with no request sent."""
    return (
        error.requests_sent == 0
        and error.decision.phase in {"selection", "initial_dispatch"}
        and error.decision.dimension in {"input_tokens", "context_tokens"}
    )
