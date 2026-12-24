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

"""Immutable seven-stage v3 reference extracted from the recorded Git base."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

BASE = "f5913309b69f0ca17f84c6cee75d658650a4b465"
BASELINE_SHA256 = "efe7a31129688341da2caf2e8a22280dbfa22b6ed7d254c67640cf16209ad999"


def baseline_prompts() -> dict[str, Any]:
    """Read the pinned reference, never a run directory's self-declared baseline."""
    data = Path(__file__).with_name("baseline-v3.json").read_bytes()
    if sha256(data).hexdigest() != BASELINE_SHA256:
        raise ValueError("pinned-baseline-snapshot-mismatch")
    return json.loads(data)
