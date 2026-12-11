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

"""A Pages retry must select its own upload even when older artifacts remain."""

import re
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize("workflow_name", ["deploy-docs.yml", "release.yml"])
def test_pages_retry_selects_only_current_artifact(workflow_name):
    workflow = yaml.safe_load(
        (Path(__file__).parents[1] / ".github/workflows" / workflow_name).read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["deploy-website"]["steps"]
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-pages-artifact@"))
    deploy = next(step for step in steps if step.get("uses", "").startswith("actions/deploy-pages@"))

    def render(value, context):
        return re.sub(r"\$\{\{\s*github\.(\w+)\s*\}\}", lambda match: context[match[1]], value)

    artifacts = []
    for attempt in (1, 2, 3):
        context = {"run_id": "48558174286", "run_attempt": str(attempt)}

        uploaded_name = render(upload.get("with", {}).get("name", "github-pages"), context)
        selected_name = render(deploy.get("with", {}).get("artifact_name", "github-pages"), context)
        artifacts.append({"id": attempt, "name": uploaded_name})
        selected = [artifact["id"] for artifact in artifacts if artifact["name"] == selected_name]
        assert selected == [attempt], "Pages must select exactly the current attempt's artifact"
