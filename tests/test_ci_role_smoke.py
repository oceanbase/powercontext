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

"""Installation smoke no longer treats the retired archive command as required."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def test_cli_role_smoke_omits_retired_archive_command() -> None:
    path = Path(__file__).parents[1] / "scripts/ci_role_smoke.py"
    spec = importlib.util.spec_from_file_location("ci_role_smoke", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert ("archive",) not in module.CLI_HELP_COMMANDS
    assert ("skill", "remote-sync") in module.CLI_HELP_COMMANDS
